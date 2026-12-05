# ADR-0022: Structured data parsing: JSON, NDJSON, YAML and XML as related tables
- Status: Accepted (P1-T4c)
- Date: 2026-12-04
- Spec references: §2 P1 ("unknown in, known out"), P12 ("fail visible"), §5.7 (Structured data row: flatten to
  the root array, child tables for nested arrays with a parent_id, XPath record-path inference, very large files
  streamed), §8 (malicious files), §15 P1 tests (golden corpus); plan D2 (parse sandbox), D8 (Bronze keeps values
  as received); ADR-0013, ADR-0019 (parse-time quarantine), ADR-0020

## Context
A JSON, YAML or XML file is a tree, and Bronze holds tables. The same order export arrives as a JSON list, an API
response that wraps the list in `{"meta": …, "data": […]}`, NDJSON, or XML with the order lines as repeated
elements. Each order has nested objects (a customer with an address) and nested lists (lines, tags). Floor 2 has
to map all of these to the CBM, so it needs the tree as tables it can join, with every row traceable to its place
in the file. The files can be large (API dumps of several GB), and the parser runs in the sandbox with a 1.25 GB
memory limit.

## Decision
### 1. One flattening engine, one reader per format
`formats/structured.py` has one engine: a `Sink` collects rows of many tables, and a `Walker` turns JSON-shaped
values into rows. Each format only says where values, objects and lists are:
- **JSON**: `ijson` with the yajl2 C backend (BSD), streamed.
- **NDJSON**: one `json.loads` per line.
- **YAML**: PyYAML's event stream with the safe loader (MIT). Nothing is constructed, so tags never create objects.
- **XML**: `defusedxml`'s `iterparse` (expat). The DTD is allowed, but entity declarations and external
  references are refused.

### 2. Tables
- **Rows.** Every object in a list is a row of that list's table. The items of a top-level list, and NDJSON lines,
  are rows of `data`. A document whose top value is an object is the one row of `document`, or one row per document
  in a YAML stream. A top-level object that holds nothing but lists (`{"orders": […]}`) has no columns, so no
  `document` table is made.
- **Columns.** Nested objects are flattened into their row as `customer.address.city`. Columns are kept in the
  order they are first seen across all rows. A list of plain values gives rows with a single column, `value`. A
  list that is itself an item of a list (`[[1, 2], [3, 4]]`, or an NDJSON line that is a list) is one row, with
  columns `1`, `2`, ….
- **Child tables.** A list inside a row becomes a child table, named by its path (`orders.lines`). Its first column
  is `_parent_row`: the parent row's `__dcs_row_number`. Rows are numbered when they open, and rows of one table
  close in the order they opened, so the number is exact (checked against the Bronze writer in the tests).
  `_parent_row` is left out when the parent table has no columns. The spec's "parent_id" is this row number. The
  leading underscore keeps the column clear of the common business key `parent_id`.
- **Names.** Table names are the key paths. Duplicate names get ` (2)`, as sheet names do (ADR-0020). Each table's
  locator gives its generic `path` (`$.orders[*].lines[*]`, `/orders/order/line`) and its `parent` table.

### 3. XML: which elements are records
XML has no list syntax. A list is a run of sibling elements with the same name. A first pass reads the file once
and records every element path (`orders/order/line`) that occurs **more than once under one parent anywhere in the
file**. In the second pass, those paths are tables and every other element is flattened into its row. Deciding
for the whole file means an order with a single `<line>` and an order with three put their lines in the same
table. This is the spec's "XPath record-path inference".

XML columns are relative XPaths:
- `@id` is an attribute;
- `customer/name` is a nested element;
- `amount/@currency` is an attribute of a nested element;
- `text()` is the row element's own text.

Namespaces are reduced to local names. A leaf element keeps its text exactly, including surrounding spaces, and
`<a/>` gives empty text. In an element with children, whitespace between elements is formatting, not a value.
Mixed content keeps its text runs, joined.

### 4. Values as received (plan D8)
- **JSON:** strings are unchanged and numbers are as written. Exponents are normalised by `Decimal` (`1e5` →
  `1E+5`), which is how ijson and `json.loads(parse_float=Decimal)` give them. Booleans are `true`/`false`, and
  null stays null.
- **YAML:** scalars keep their source text (`yes`, `007`, `1.50`, `2024-01-01`). Plain `~`, `null` and empty
  values are null; quoted `"null"` is text. Anchors and aliases are expanded, and `<<` merge keys are merged. An
  explicit key wins over a merged one, and an earlier mapping in a merge list wins over a later one.
- **Repeated keys:** a key that appears twice in one object keeps its last value, and a warning counts it.
- **Empty values:** empty lists and objects hold no values; a warning counts them.

### 5. Row locators
Each row locator is a path into the document:
- JSON: `path=$.customers[3].addresses[0]` (JSONPath, indices from 0).
- NDJSON and YAML: `line=17`, or `line=17,path=$.items[2]`, where the line is where the row starts.
- XML: `path=/orders/order[17]/line[2]` (XPath, positions from 1). There is a position only where the element
  repeats.

The upload pages show these as "Line 17, path $.items[2]".

### 6. Streaming and memory
Rows of all tables are collected while the document is read, because tables interleave in a tree and the Bronze
writer takes one table at a time. Up to 500,000 values (or 32 MiB of text) are held in memory. Beyond that, rows
are pickled to per-table spill files in the job directory. The spill files are read back with an unpickler that
refuses every class and function, so even a tampered file cannot run code.

- JSON is streamed as events in constant memory. One exception: a top-level list in a UTF-8 file of up to
  **64 MiB** is read item by item with `ijson.items` (each item built in C, then flattened), which is about twice
  as fast. Above 64 MiB the event path is used, because a single item may be most of a large file. A property test
  checks that both paths give the same tables for random documents.
- NDJSON holds one line at a time, and XML one element per open level. Each finished child is detached from the
  tree.
- YAML keeps the events of anchored nodes, for at most 1,000,000 events.

Throughput on the development machine:

| Format | Throughput |
|---|---|
| JSON (top-level list) | ~3 MB/s |
| NDJSON | ~3 MB/s |
| XML (both passes) | ~1.4 MB/s |
| YAML | ~0.8 MB/s |

The one-hour job timeout therefore allows roughly 10 GB of JSON and 5 GB of XML. YAML is meant for
configuration-sized files.

### 7. Limits and failures
- **Nesting** deeper than 64 levels, more than 1,000 tables, more than 50,000 distinct XML element paths, YAML
  aliases expanding to more than 2,000,000 events ("billion laughs"), or aliases nested more than 32 deep:
  `STRUCTURE_TOO_COMPLEX` (new).
- **Width:** more than 16,384 columns in one table gives `TOO_MANY_COLUMNS`.
- **XML safety:** XML that declares entities or uses external references gives `UNSAFE_XML` (new).
- **XML encodings:** multi-byte declared encodings (Shift_JIS and others, which expat cannot read) give
  `UNKNOWN_ENCODING`. UTF-8, UTF-16 and single-byte code pages work.
- **Broken files:** broken JSON, YAML or XML gives `CORRUPT_FILE`. The detail names a line or column, never a value.
  ijson's own messages quote the file, so they are dropped.
- **Bad NDJSON lines:** a line that is not JSON goes to `quarantined rows` (reason `invalid_json`, the line's text),
  as ADR-0019 does for delimited text. Undecodable bytes become U+FFFD and are counted.

### 8. Routing
`structured/1` claims these formats with these scores:

| Format | Score |
|---|---|
| `json` | 0.9 |
| `ndjson` | 0.9 |
| `yaml` | 0.9 |
| `xml` | 0.8 |
| `tally-xml` | 0.3 |
| `tally-json` | 0.3 |
| `camt053` | 0.3 |

The dedicated Tally (P1-T6b, ADR-0026) and CAMT.053 (P1-T6c, ADR-0027) parsers score higher. Until a dedicated parser
exists, its files are read generically instead of being quarantined. A `tally-json` file is always read as one JSON
document, whatever its extension.

Sniffing changed in one way: a file whose first line is a whole JSON object, with most of its first lines valid
JSON, is NDJSON even if one line is broken. That line is quarantined instead of failing the file. A `.jsonl`,
`.ndjson` or `.ldjson` file is read line by line even when its start looks like one document.

## Consequences
- `.json`, `.jsonl`/`.ndjson`, `.yaml`/`.yml` and `.xml` (and Tally XML and CAMT.053, generically) now route to
  `structured` instead of `UNSUPPORTED_FORMAT`.
- New dependencies in the parse worker: `ijson` and `pyyaml`. Both are pure wheels with C speed-ups, in the parse
  image.
- New reason codes `STRUCTURE_TOO_COMPLEX` and `UNSAFE_XML`. The upload pages explain both. D-02 shows `path=`
  locators, and the dataset header shows a child table's parent.
- The corpus (`services/parse_worker/tests/corpus/structured/`) has:
  - an API-style JSON with an envelope;
  - NDJSON with a broken line, a blank line and repeated keys;
  - YAML with anchors and merges, and a YAML stream of documents;
  - namespaced XML with CDATA and mixed content;
  - a UTF-16 JSON list;
  - a split-orient matrix.

  `.gitattributes` keeps these inputs byte for byte; only their snapshots are text.
- **Not done, and why:**
  - **Objects used as maps** (`{"u1": {...}, "u2": {...}}`, keyed by ID or date) become one wide row, not a table
    of entries. Detecting them needs a shape pass for JSON as well. Left for later; the column limit protects the
    worst case.
  - **SpreadsheetML (Excel 2003 XML)** is sniffed separately and stays `UNSUPPORTED_FORMAT`. calamine does not
    read it.
  - **Multi-byte XML encodings** are not read, as above.
- Golden snapshots pin the behaviour. A change that alters output for the same bytes must bump the parser version.
