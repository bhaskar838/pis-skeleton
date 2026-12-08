# ADR-0055: Masking prompt values and the prompt scanner
- Status: Accepted (P2-T3b1)
- Date: 2026-12-09
- Spec references: §6.4 (what the LLM sees: at most 20 sample values per column, masked), §8.6 (PII classes),
  plan D3 (the gateway is the one place for masking) and D6 (masking before any prompt, a scanner test);
  ADR-0048 (the Model Gateway), ADR-0053 (semantic types and the PII class)

## Context
Until now `map_fields@v1` showed the model metadata only: column names, types, counts and the rule draft. §6.4
says the model should also see up to 20 values per column, masked. Plan D6 says how:
- columns profiled as personal get format-preserving tokens made with a keyed HMAC per tenant;
- sensitive columns (PAN, Aadhaar, bank accounts) send no values;
- a scanner checks prompts for raw values.

Since P2-T1b1 the profile gives every column a semantic type and a PII class, and P2-T1a its 20 most frequent values.
The mapping worker can now send values, so they must be masked first.

## Decision
### 1. Values reach the gateway as `Samples`, never as prompt text
- `Ask.samples` maps each column to a `Samples`: its PII class, its semantic type and its values.
- A prompt that shows values declares a `samples` input. Only the gateway fills it, with the masked values as JSON
  (column → values). `<` and `>` are escaped, as for the other inputs.
- The gateway refuses with a `PromptError`:
  - values put in `inputs` under that name;
  - a prompt that shows values asked without `Ask.samples` or the key;
  - `Ask.samples` given to a prompt that shows none.
- `Ask.samples`, `Ask.mask_key`, `Samples.values` and the raw values kept for the scanner are left out of `repr`, so a
  log line or a traceback of one never prints a value.

### 2. Masking by PII class (`dcs_model_gateway.masking`)
| Class | What the model sees |
|---|---|
| `sensitive_pii` | `withheld: sensitive personal data`, no value at all |
| `pii` | a token for every value, in the shape of its semantic type |
| `none` | the value, with any personal data found inside it replaced |

**Tokens for `pii` columns.** The tag is the first four hex digits of HMAC-SHA256(key, semantic type, value).
| Semantic type | Token |
|---|---|
| e-mail | `email_7f3a@example.invalid` (RFC 2606: never a real address) |
| phone | its layout, digits as `X`: `+91 XXXXX X4821` |
| date of birth | its layout, digits as `9`: `9999-99-99` |
| person name, address, GSTIN, IP address | `name_7f3a`, `address_7f3a`, `gstin_7f3a`, `ip_7f3a` |
| anything else (free text, say) | `text_7f3a` |

Details:
- A phone number keeps the two digits after a leading `+` (the country code). Its last four digits come from the
  key, not from the number. D6's example `+91XXXXXX1234` kept the real last four. Four real digits and the country
  code narrow a number down too far for a value that only shows the model a column's shape.
- A phone number or date of birth with letters in it is a `text_` token, since its letters could be a name.
- Equal values give the same token for one tenant. So the model sees repeats, and the response cache (T3b2) can hit
  for equal inputs. Another tenant's key gives other tokens.

**Inside the values of `none` columns**, these are replaced, in this order:
- e-mail addresses, GSTINs, PANs, phone numbers, Aadhaar numbers (Verhoeff check) and IPv4 addresses;
  - PANs and Aadhaar numbers become `[pan]` and `[aadhaar]`: nothing derived from a sensitive value is sent;
- any value of a personal or sensitive column (three characters or more, any case), with its token or
  `[withheld]`. A note that names a member is masked like the member's name.
  - A value equal to a column's header is not used this way: it is a header row repeated in the data.

**Cutting.** A value is cut to 80 characters after masking, never inside a token.

**The masking key.**
- `Vault.derive(tenant_key, "prompt-masking")` gives it: HKDF-SHA256 over the tenant's DEK, with the tenant and the
  purpose in its `info`. It is 32 bytes.
- The mapping worker reads the tenant key with `TenantRw.tenant_key`. Its Control DB role could already read it.
- The DEK never leaves the vault.
- A DEK rotation changes the tokens; that costs only cache hits.
- Deleting the tenant's key makes the tokens unlinkable to anything.

### 3. The scanner, on every prompt
The gateway scans every rendered prompt, system and user text, before calling the provider. It looks for:
- the patterns above (an e-mail address at `example.invalid` is a token, not a finding);
- the raw values of the personal and sensitive columns (four characters or more, as written, standing on their own),
  except values equal to a header.

A finding raises `PromptLeakError`:
- nothing is sent, and nothing is metered, because no provider was called;
- its message and the warning log name only the kinds found (`email`, `known_value` ...);
- the mapping worker uses the rule draft, with the note `the model was not asked: the prompt would carry personal
  data (…)`.

Masking makes the samples pass the scanner. A finding therefore means another input carries personal data, such as a
pivoted sheet whose headers are customers' e-mail addresses.

**Platform text must pass too.** The scanner reads the whole prompt, so the prompt files and the CBM must not look
like personal data. Two CBM field descriptions gave an example phone number (`+919812345678`); they now describe
the E.164 form in words. The generated field dictionary and `@dcs/cbm` changed with them; there is no schema change,
so the CBM version stays 0.6. `test_no_platform_text_looks_like_personal_data` renders the prompt with every entity
and scans it.

### 4. `map_fields@v2`
- **New:** each column's semantic type and PII class, and a `samples` section; the system text explains the tokens
  and says never to put one in an expression.
- **v1 is unchanged:** a released prompt never changes, and its `llm_call` rows name it. The worker asks v2, the
  latest.
- **How many values:** the panel's `fuel_lines.prompt_sample_values` (default 20, 0 to 20; 0 sends none).
  - The worker shows fewer per column while the sample text would pass 24,000 characters (about 6,000 tokens).
- **Profiles without a class:** values from a profile made before `full-2` have no PII class and are withheld, as if
  sensitive.

### 5. Tests (D6)
- The gateway: tokens, each class, values inside values, cutting, the scanner, and the refusals.
- The mapping worker, with the fake model's recorded requests:
  - the members fixture has names, phones, e-mail addresses and a note naming a member;
  - no raw value is in the prompt, and the scanner finds nothing, given those values as known;
  - a header that is an e-mail address stops the call.
- The integration test profiles a real members sheet and scans the request the dev model received.
- The benchmark (P2-T14) will scan its recorded prompts against the corpus's values the same way.

## Consequences
- Masking happens in one place. No caller can send a cell value except through it, and nothing reaches a provider
  unscanned.
- A false finding costs the model's help for that dataset, never a leak. The note in the version says why.
- T3b2 adds the OpenAI-compatible adapter, the response cache (keyed by the masked prompt, per tenant) and the
  per-tenant monthly budget.

## Alternatives considered
- **Masking in the mapping worker**, with the gateway only scanning. Rejected by D3: every future caller would have to
  mask, and the gateway could not hold the line.
- **Random tokens per call.** They leak less across calls, but the model would lose repeats and the cache could not
  hit. A keyed HMAC per tenant gives both, and the key never leaves the tenant's vault.
- **Scanning only the inputs that may hold tenant data.** That would need each prompt to declare which inputs those
  are, and a mistake there would go unscanned. Keeping platform text clean is cheaper, and a test checks it.
