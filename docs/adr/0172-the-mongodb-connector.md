# ADR-0172: The MongoDB connector
- Status: Accepted (P5-T1e). Builds on ADR-0152 (the SDK's database layer), ADR-0153 (the database contract suite) and
  ADR-0166 (what a database's server is trusted by)
- Date: 2026-12-25
- Spec references: §5.6 (direct database connectors, their drivers and safety rules), §8.8 (SSRF), §13 Phase 5;
  Phase 5 plan D1, D2

## Context
MongoDB is what many small web shops and apps written in JavaScript keep their data in. It has no tables: a collection
holds documents of any shape, with lists and objects inside. No SQL, no session that is read-only, no catalog that says
which fields there are. Much of it runs at MongoDB Atlas, where an owner knows a cluster's name and not a server's.

What an owner is promised is the same as with Postgres: DCS can change nothing, loses no row without a word, and says
in plain words why it cannot read.

## Decision

### 1. A database connector without SQLAlchemy
`sql.connector` is split. `sql.base.TableConnector` holds what every engine shares (the source's tables, snapshots that
resume, increments with a lookback, the whole re-read, limits, reasons), `sql.reading` the words the two sides use, and
`DatabaseConnector` is `TableConnector` over SQLAlchemy. `connectors/mongodb` is a `TableConnector` of its own, with
PyMongo's synchronous client; §5.6 names Motor, which its makers have retired for that client's asynchronous twin.
`sql.tls` has the TLS context that MySQL's connector had: the public CAs, the owner's, or a pin.

### 2. What is sent
`find`, `getMore`, `count`, `listCollections` and `listIndexes`, and one `aggregate` that counts repeated keys
(`$group`, `$match`, `$limit`) where the owner names a key. Nothing takes text of the owner's: a filter is made of the
field names found in the collection and of values read from it, as values, never as JavaScript or operators.

MongoDB has no read-only session, so the user is the guard: the snippet makes one with the role `read` on one database.
The contract suite asks the server's profiler what an account that *may* write did while DCS read with it: nothing but
those commands (`Fixture.wrote`, for an engine whose session cannot say it).

DCS reads the one member it connected to (`directConnection`). The driver never looks for the others: it would connect
to them past the egress guard.

### 3. Connecting
- **A cluster's name.** A source may leave the port empty. Then the connector's service record is asked
  (`_mongodb._tcp.<host>`), as `mongodb+srv://` does. A member must be in the name's own domain, there may be twelve,
  each goes through the egress guard, and the first that takes a connection is read. No record: the usual port, 27017.
  Any connector may have a usual port and a service (`TableConnector.DEFAULT_PORT`, `SERVICE`; `egress.database_reach`).
- **TLS is for the name, the socket is for the address.** The driver connects to the checked address and would compare
  the certificate with that. The context it is given compares it with the host the owner typed, or the member's own
  name. PyMongo has no public place for such a context, so it goes into the client's pool options, which a test holds
  to: a release that renames them fails to connect, never connects unchecked.
- **Old servers.** The driver speaks to MongoDB 4.4 and later. An older one is `version_unsupported`, a new reason,
  whose words say what to do.

### 4. A document as rows
Bronze already makes columns of an object's fields and a table of a list, for APIs and JSON files (ADR-0022), so
documents go the same way: `customer.city` is a column, `orders.items` a table. This is unlike a Postgres `jsonb`, which
is one cell: there the table is the design and the JSON an exception; here the document is all there is.

- **A line's identity.** In Bronze a list's rows name their owner by its place in the batch, which is another in every
  sync. So each item is given `_key`, its owner's key with the list and its place (`65f0…/items/2`), and `_parent_key`,
  as Tally's lines have (ADR-0163); the manifest names `_key` as the table's key. Items that all have an `_id` of their
  own, as Mongoose gives them, are known by that, so taking one out does not rename the others. Two lines that are alike
  stay two lines. (`sql.nested`, for any engine whose rows hold lists.)
- **What stays one cell** of JSON text, counted as `value_as_text`: an object with more than 256 fields (its names are
  data: a price per product code), a list of more than 256 plain values (a model's vector), anything nested 32 deep.
- **A compound `_id`** is one cell too, for a key must be one, with its parts beside it: `_id`, `_id.shop`, `_id.day`.

| In MongoDB | Read as |
|---|---|
| `ObjectId`, UUID | its text |
| `Decimal128` | its exact text |
| a double that is whole | a whole number: JavaScript keeps every number above 32 bits so, times among them |
| a date | an instant in UTC; beyond the year 9999 in ISO 8601's longer years, never an error |
| binary | `\x` and hexadecimal |
| a regular expression, code, `MinKey`, `MaxKey` | its text |

### 5. An order across types
A collection may hold `_id`s of several types, and so may any field. MongoDB sorts one type after another, but `$gt`
finds only values of the same type: pages by `{_id: {$gt: last}}` end at the last number, without a word, and never
reach the first text. `documents.after` says "later in that order" in full: later in this type, or of a type that sorts
after it (`$type`), field by field for a key of several. An index serves it. A test pages one at a time through a
collection with thirty-four keys, of every type an `_id` may have, `NaN` and null among them.

Positions are kept as MongoDB's own exact JSON, so a sync that stopped goes on from the same value and the same type.

### 6. What is found, and how it is read
- Fields and their types come from fifty documents at each end of a collection, never from a scan.
- A cursor is a field of dates or numbers whose name says when a document changed (`updatedAt`); those an index serves
  are offered first. Increments read that type alone; documents where the field is
  missing or is something else are read by the regular whole re-read.
- A view or a time series has no key. It is read whole, within the panel's limit for such tables, or in pages when the
  owner names what tells its rows apart. That is checked first: a key that repeats would lose rows (`key_not_unique`).
- A collection whose name gives the same stream as another's is left out and counted, as in every engine.

### 7. Time limits
Every command carries `maxTimeMS`. MongoDB looks at it only between units of work: a view with a slow function in it can
hold a command past its time. The driver's own limit, thirty seconds more, then ends the connection.

## Consequences
- S-04 offers MongoDB wherever the catalog's entry is; it needed the snippet's quoting (JavaScript's), the reason's
  words and the optional port.
- **Lines and their orders are not linked yet.** `_parent_key` holds what the link needs; making it is P7's, with every
  other database's detail tables (P5-Q10). *Made since, from the list's own `_parent_key` (ADR-0193).*
- **What is deleted stays in core**, as with every source (P5-Q12): a document, and the last lines of a list that became
  shorter.
- An `ObjectId` and a text of the same 24 letters would be one key in core. Nobody has both in one collection.
- After a snapshot the first increment reads again what stands at the cursor: the same records, updated in place.
- The end-to-end test's helpers are shared (`tests/connector_templates/owner_database.py`): the next engine's needs its
  data and its expectations.

## Alternatives considered
- **Change streams**, which would show deletions: they need a replica set, a further privilege, and a reader that never
  sleeps longer than the server keeps its log. With them would come a way to take records out of core, which does not
  exist (P5-Q12).
- **Every document as one JSON cell**, as with `jsonb`: nothing downstream could read an order's total.
- **The driver's own view of a cluster** (`mongodb+srv://` given to PyMongo): it resolves names and connects by itself,
  outside the egress guard.
- **Reading `$natural` order**, the fastest: it cannot be resumed.
- **`_parent_row` as an API's child tables have it:** the first changed order of every sync would be parent 1.

## Tests
- `connectors/mongodb/tests/test_mongodb.py`: the driver against a stand-in server (`mongo_wire.py`: the protocol and
  its sign-in, with TLS): certificates, old servers, reasons, pages, positions, values, order.
- `test_mongodb_db.py`: the contract suite on MongoDB 8.0 (`DCS_TEST_MONGODB_IMAGE` for another), every type of key,
  users that may read some or nothing, views, time series, the snippet run by `mongosh`.
- `dcs_connector_sdk/tests/test_sql_base.py`, `test_sql_tls.py`, `test_sql_nested.py`; `services/acquire_worker/tests/`
  `test_egress.py`: clusters.
- `tests/connector_templates/test_mongodb.py`: a shop's documents through every worker into core, and the next sync.
