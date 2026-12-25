# ADR-0190: A page of a database ends at its size in bytes
- Status: Accepted (P5-T1g). Amends ADR-0152 §6 (how a page is read) and ADR-0154 (pages by weight)
- Date: 2026-12-25
- Spec references: §5.6 (databases); found by P5-T5b4

## Context
A page of a table was as many rows as the rows before it said would come to 64 MiB, and was then taken into memory at
once. The first page, 1,000 rows of a table nobody has read yet, weighed whatever it weighed; so did a page of large
rows after small ones, 50,000 of them at the most. A table of 3,000 rows whose last thousand hold 500 KB each took 1,440
MB over what the process began with. The acquire worker reads for four clients at a time: one client's documents could
end the syncs of the others. A value above the cap (1 MiB, the panel's) lands as null, and so counted for nothing in the
next page's size, though the driver had held all of it.

P5-T5b4 found it when the agent, which reads the same tables, was made to end its pages by bytes (ADR-0187 §6).

## Decision
### 1. Rows are taken a few at a time and weighed
A page's statement asks for as many rows as before. Its answer is streamed: `PageSize.gather` fetches some rows, weighs
them as the driver gave them (the length of a text or of bytes, eight for a number or a date, a document by what is in
it) and ends the page at `Limits.page_bytes` (64 MiB). The next page goes on from its last row, as any page does, and is
asked for by the larger of the two weights: what the driver gave, what landed.

The first row of a table is fetched alone. After it, no more at a time than would fit were they all like the largest row
so far, and never more than the engine's `held_rows`: **what a page may be too large by**.

| Engine | Rows at a time | Why |
|---|---|---|
| MySQL, MariaDB, SQL Server | 10 | their servers send an answer as it is read: a few at a time cost nothing |
| PostgreSQL | 1,000, or 100 | each time is a question of its own, so many, unless the table keeps more than a page of large values apart (the size of its TOAST table), or nothing is known of it (a view, a table in parts) |
| Oracle | 500, or 50 | the driver asks for so many each time, and has to know before the statement; 50 with a large object or a `LONG` |

A table without a key is one statement, read the same way: its pages end by bytes, its statement goes on. BigQuery,
Snowflake and MongoDB ended their pages by bytes already.

### 2. An answer DCS reads no further is given up
`DatabaseConnector.abandon`: PostgreSQL, Oracle and SQL Server stop when the cursor is closed. MySQL sends an answer to
its end, whoever reads it, and its driver reads it to the end before it does anything else: 50,000 rows of a megabyte,
for nothing. There the connection is ended, and the next page begins on another, with everything a session begins with.
That costs a sign-in for a page that ended early; the pages after it are asked for by their weight and rarely do.

The same holds for a sync that is stopped in the middle of an answer: it no longer waits for the rest.

### 3. What goes wrong in the middle of an answer
Since rows now come after the statement was accepted, so may its errors. MySQL's connector told a refused sign-in from a
refused view, and a server out of reach from a statement past its time, by whether there was a statement: an error on
the way counts as one. A connection that broke is not rolled back again, which hid the reason.

## What was measured
The build server, a real PostgreSQL 16 and MySQL 8.4, 64 MiB a page:

| Table | Before | After |
|---|---|---|
| 300,000 small rows, PostgreSQL | 10.2 s, 108 MB | 7.8 s, 105 MB |
| 300,000 small rows, MySQL | 9.4 s, 103 MB | 8.8 s, 100 MB |
| 3,000 rows, the last 1,000 of 500 KB, PostgreSQL | 8.5 s, 1,439 MB | 7.7 s, 347 MB |
| the same, MySQL | 34.7 s, 1,436 MB | 32.6 s, 327 MB |

The times differ by no more than two runs of the same do. A page takes about five times its bytes while it is written
to landing and Bronze.

## Consequences
- The contract suite reads every database's table once more with pages that end at a row (`pages`), so an engine that
  loses its place there fails.
- **What is not bounded: one row.** The driver holds a row whole, up to what the server allows in one: 64 MB in MySQL
  and 16 MB in MariaDB unless their owner allows more, a gigabyte in PostgreSQL. SQL Server and Oracle cut or leave out
  a value above the cap themselves. PostgreSQL could be asked to (`octet_length`), at the price of statements that
  differ by the column's type, here and in the agent; no client is known to keep files that large in one. P5-Q17.
- An engine that is asked over a long way and keeps much in large values reads its first snapshot more slowly: 500
  questions for 50,000 rows, a few seconds a page over the internet.

## Alternatives considered
- **Fewer rows a page for tables with a column of text:** in PostgreSQL that is nearly every table.
- **Asking for the rows' sizes first:** a statement more for each page, and the server reads every value twice.
- **A page cut into several while its statement goes on**, for tables with a key too: MySQL ends a statement at the time
  limit from when it began, however fast it is read.
