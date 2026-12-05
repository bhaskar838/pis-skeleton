# ADR-0027: Bank statements (OFX, QIF, MT940, CAMT.053)
- Status: Accepted (P1-T6c)
- Date: 2026-12-05
- Spec references: §5.7 (format registry, "Bank & finance": `.ofx .qfx .qif .mt940 .camt.053` → transactions table,
  "ofxparse, mt940 lib, camt XML parser"; "Accounting exports": QuickBooks `.qbo`); plan D8 (Bronze keeps text as
  received); ADR-0019, ADR-0022 (the row engine and XML columns), ADR-0026 (`.qbo` moved here)

## Context
Bank and card statements come in four standards:
- **OFX:** US and Canadian banks, Quicken `.qfx`, QuickBooks Web Connect `.qbo`. OFX 1.x is SGML, where value end
  tags are usually left out; OFX 2.x is XML.
- **QIF:** Quicken's older line format, still exported by banks and personal-finance software.
- **SWIFT MT940:** European and Indian banks' end-of-day statements, with or without the SWIFT envelope.
- **ISO 20022 CAMT.053:** the XML successor to MT940.

SPEC §5.7 names the libraries `ofxparse` and an MT940 library. Both convert as they read: amounts become `Decimal`,
dates become date objects, and signs are applied. Plan D8 keeps every value as received, so that re-typing never
needs a re-parse. Neither library bounds its input: ofxparse builds a whole-document soup. So the libraries would
have to be undone afterwards, and they would read hostile files unbounded.

## Decision
### 1. Own readers, one parser (`bank/1`)
`formats/bank.py` routes `ofx`, `qif`, `mt940` and `camt053` to four bounded readers: `formats/ofx.py`, `qif.py`,
`mt940.py` and `camt.py`. There is no new dependency. CAMT uses defusedxml, as all XML does.

This departs from SPEC's library names. It keeps SPEC's intent: a dedicated parser per format, and a transactions
table.

Every format gives:
- a `statements` table;
- a `transactions` table, whose rows start with `_parent_row`, their statement;
- more tables where the format has more.

Each format keeps its own vocabulary and every value as written. No amount is re-signed, no date is re-written, and
no code is translated. Where the values are, for Floor 2's mapping templates:

| | OFX | QIF | MT940 | CAMT.053 |
|---|---|---|---|---|
| Date | `DTPOSTED` (`DTUSER`) | `date` | `value date` (`entry date`) | `BookgDt/Dt` (`ValDt/Dt`) |
| Amount and sign | `TRNAMT` (signed) | `amount` (signed) | `amount` + `mark` (C, D, RC, RD) | `Amt` + `CdtDbtInd` (CRDT, DBIT) |
| Currency | statement `CURDEF` | — | statement `opening balance currency` | `Amt/@Ccy` |
| Description | `NAME`, `MEMO`, `PAYEE/…` | `payee`, `memo` | `information`, `supplementary details` | `AddtlNtryInf`; details `RmtInf/Ustrd`, `RltdPties/…/Nm` |
| Reference | `FITID`, `CHECKNUM`, `REFNUM` | `number` | `reference`, `bank reference` | `AcctSvcrRef`, `NtryRef`; details `Refs/EndToEndId` |
| Account | statement `BANKACCTFROM/ACCTID`, `CCACCTFROM/ACCTID` | `accounts` | statement `account` | statement `Acct/Id/IBAN` |
| Balances | statement `LEDGERBAL/BALAMT`, `AVAILBAL/BALAMT` | `accounts` `balance` | statement `opening balance …`, `closing balance …` | `balances` |

### 2. OFX (`.ofx`, `.qfx`, `.qbo`)
- **One reader for SGML and XML.** It is a streaming tokenizer that reads 1 MiB at a time.
  - A tag followed by text is a value; its end tag may follow, or not.
  - A tag followed by another tag opens an aggregate, closed by its end tag.
  - An aggregate left open when an ancestor closes was an empty element (`<MEMO>` with nothing after it). What was
    read inside it belongs to its parent.
  - An end tag that matches nothing is ignored and counted.
- **Tables:**
  - `statements`: one per `STMTTRNRS`, `CCSTMTTRNRS` or `INVSTMTTRNRS`, or a bare `STMTRS`. A statement row holds
    the statement and the reply around it (`TRNUID`, `STATUS/CODE`). The response's own tag (`STMTRS`) is left out
    of the paths.
  - `transactions` (`BANKTRANLIST`), `balances` (`BALLIST`), `investment transactions` (`INVTRANLIST`),
    `positions` (`INVPOSLIST`) and `open orders` (`INVOOLIST`), all under their statement.
  - `securities` (`SECLIST`).
  - `sign-on` (`SONRS`: the institution's `FI/ORG`, `FI/FID`, `INTU.BID`).
  - Rows of lists that hold several record kinds keep the kind in `_type` (`BUYSTOCK`, `INCOME`, `POSMF`, …).
- **Columns** are the tags, with the aggregates between the row and the value (`PAYEE/CITY`,
  `BANKTRANLIST/DTSTART`). A tag repeated in one row keeps every value, one per line.
- **Values.** Entities are decoded: the five XML ones, `&nbsp;` and numeric references; an unknown one is kept as
  written. The spaces and line breaks around a value are SGML formatting, not data.
- **Values outside the tables** are counted in a warning. These are message sets that are not statements: bill
  pay, account information, profile.
- **Encoding.**
  - A byte-order mark decides.
  - Otherwise, UTF-8 when the bytes are UTF-8. Banks label UTF-8 files `CHARSET:1252`.
  - Otherwise, the header's character set (`CHARSET:1252`; `ISO-8859-1` is read as Windows-1252, as browsers do) or
    the XML declaration. An unknown character set is `UNKNOWN_ENCODING`.
  - Otherwise, detected.
- **Rows locate as** `line=N`, the row's start tag.

### 3. QIF
- **Tables:**
  - `transactions`: Bank, Cash, CCard, Oth A, Oth L and Invoice blocks. `_type` keeps the block's type as written.
  - `transaction splits`: `S`, `E`, `$`, `%`. A category line, or a field the current split already has, starts a
    new split.
  - `investment transactions` (Invst) and `memorized transactions`, with their splits.
  - `accounts` (`!Account`), `categories`, `classes` and `securities`.
  - `prices`: each line is `symbol, price, date`, CSV-quoted.
  - Another type is named after itself, in lowercase.
- **Columns** are the names the QIF documentation gives each field code: `date`, `amount`, `payee`, `memo`,
  `number`, `cleared`, `category`, and `address`, its lines one per line.
  - Each block type has its own names: `N` is the cheque number in a bank block and the action in an investment
    block.
  - A code with no name is `field X`.
  - A flag (a category's `I`, `E` and `T`, a transaction's `F`) has no value; its letter is its value.
- **Accounts.** After an `!Account` record, the transactions that follow hang from it, through `_parent_row` to
  `accounts`. Inside an `!Option:AutoSwitch` … `!Clear:AutoSwitch` account list, the records are a list, not the
  current account.
- **Nothing is dropped.** A line before any header goes to `quarantined rows`, and the lines are counted. A last
  record without its `^` is kept.
- **Rows locate as** `line=N`, the record's or split's first line.

### 4. MT940
- **Messages.**
  - A message is recognised with or without SWIFT blocks. `{1:…}{2:…}{3:…}` open a message, `{4:` starts its
    fields, `-}` ends them, and `{5:…}` is its trailer. The blocks are kept as `basic header`, `application header`,
    `user header` and `trailer`.
  - Without blocks, a `-` line or a new `:20:` ends a message.
  - Lines before a message's first field are its `preamble` (ABN AMRO writes `ABNANL2A` / `940` there).
  - A line that does not start a field continues the field before it.
- **Tables:**
  - `statements`: one per message.
  - `transactions`: one per `:61:`, with the `:86:` that follows it. An `:86:` anywhere else belongs to the
    statement.
- **Columns** are SWIFT's field names: `transaction reference`, `related reference`, `account`, `statement number`,
  `information`.
  - **Balances** (`:60F:`, `:60M:`, `:62F:`, `:62M:`, `:64:`, `:65:`) split into `… mark`, `date`, `currency` and
    `amount`, as in `opening balance …` or `intermediate opening balance …`. A repeated `:65:` keeps every value,
    one per line.
  - **A statement line** splits into `value date`, `entry date`, `mark`, `funds code`, `amount`,
    `transaction type`, `reference`, `bank reference` and `supplementary details`.
  - The parts are cut from the field, never converted. A field without SWIFT's layout is kept whole
    (`statement line`, `opening balance`) and counted.
  - Another tag is `tag 13D`.
- **Rows locate as** `line=N`, where the message or statement line starts.

### 5. CAMT.053
- **Tables:**
  - `statements` (`Stmt`).
  - `balances` (`Bal`) and `transactions` (`Ntry`, the booked entries), under their statement.
  - `transaction details` (`NtryDtls/TxDtls`, the transactions of a batch entry), under their entry.
  - `group header` (`GrpHdr`).
- **Columns** are element paths below the row, without namespaces, as for other XML (ADR-0022): `Amt`,
  `Amt/@Ccy`, `BookgDt/Dt`, `NtryDtls/Btch/NbOfTxs`. A repeated path keeps every value, one per line. Any
  `camt.053.001.xx` version reads the same.
- **Streaming.** The file is streamed with one entry in memory at a time.
  - Values outside the statements and the group header are counted.
  - Entity declarations and external references are `UNSAFE_XML`.
  - A file that is not well-formed is `CORRUPT_FILE`.
- **Rows locate as** `path=/Document/BkToCstmrStmt[1]/Stmt[1]/Ntry[3]`, as ADR-0022's XML locators do.

### 6. Shared rules
- **Text files.** `formats/textio.py` handles QIF and MT940 text:
  - the sniffed encoding, else UTF-8 or the detected code page;
  - undecodable bytes become U+FFFD and are counted in a warning;
  - CR, LF and CRLF line breaks;
  - a byte-order mark is not part of the first line.
- **Limits.**
  - A line, OFX value or tag longer than 1 MiB is `CORRUPT_FILE`.
  - More than 1,000,000 values in one row, or nesting deeper than 64 levels, is `STRUCTURE_TOO_COMPLEX`.
  - ADR-0022's table and column limits apply.
- **Empty files.** A file with nothing to read is `NO_TABLES_FOUND`, for example "the OFX file holds no statements".
- **Routing.**
  - Sniffing is unchanged. `.qfx` and `.qbo` sniff as `ofx` by their content.
  - `bank` claims all four formats at 0.9.
  - `structured` stays the 0.3 fallback for CAMT.053 (ADR-0022 §8).

### 7. Fixtures and tests
`scripts/corpus/bank/build.py` writes seven files byte for byte, as their producers write them. They follow the
OFX 2.1.1 specification, the Quicken QIF documentation, SWIFT's MT940 field specifications and ISO 20022
camt.053.001.02. All names, accounts and amounts are invented.
- **`statement.ofx`:** OFX 1.02 SGML, Windows-1252, CRLF. A checking statement (a payee aggregate, an empty memo,
  entities) and a credit-card statement.
- **`investments.qfx`:** OFX 2.11 XML. A trade, a bank transaction, a position, a balance list and a security.
- **`webconnect.qbo`:** closed value tags, UTF-8, INR, Hindi names and ₹.
- **`quicken.qif`:** Windows-1252. Categories with flags, an AutoSwitch account list, splits, address lines, an
  investment and a price.
- **`statement.sta`:** MT940 with SWIFT blocks and German `:86:` subfields.
- **`abnamro.940`:** a plain export with a preamble and `-` separators.
- **`camt053.xml`:** balances, a card payment, a batch entry with two details, and a reversal.

## Consequences
- **Web:** the parser label "Bank statement".
- **QBO:** the QuickBooks Web Connect format, moved here from P1-T6b, is read as OFX.
- **Not done, and why:**
  - **Bank-statement PDFs** go to the document pipeline (P1-T7a) and its templates.
  - **camt.052, camt.054, MT942 and MT950** have the same structure but are not sniffed yet. Adding them is a
    sniffing rule and a table name each.
  - **MT940 `:86:` subfields** (German `?20`–`?29`, Dutch `/TRTP/…/NAME/…`) are kept as one value. Splitting them
    depends on the bank, so it is mapping work.
  - **QIF dates** are ambiguous (`3/ 5'24`, day-month or month-day). They are kept as written, and the
    `!Option:MDY` line is not stored.
  - **The OFX 1.x header** (version, security) is transport metadata and is not stored. An OFX comment or CDATA
    section that contains `<` would be misread; banks do not write them.
  - **Real exports.** The fixtures follow the standards' documentation. They have not been checked against files
    from real banks.
