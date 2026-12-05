# ADR-0028: Documents in the parse-docs image (PDF, Word, ODT, RTF, PowerPoint, HTML)
- Status: Accepted (P1-T7a)
- Date: 2026-12-05
- Spec references: §3 (file parsing stack: pdfplumber, Docling, Tesseract), §5.7 ("Documents": `.pdf .docx .doc .rtf
  .odt .pptx .html` → Docling with a pdfplumber fallback, Tesseract for scans, tables → datasets, free text →
  `documents` store); plan D3; ADR-0011 §3 (deployment-owned values), ADR-0013 §2 (the documents image), ADR-0019
  (quarantine reasons), ADR-0024 (archives), plan D8 (Bronze keeps text as received)

## Context
Documents mix tables with flowing text:
- **Tables** need their header rows found, merged cells resolved, and tables split over pages joined again.
- **Text** needs its reading order, and the kind of each block (title, heading, list item).
- **Scanned PDFs** have no text layer and need OCR.
- **Legacy formats** (`.doc`, `.rtf`, `.ppt`) need LibreOffice.

Docling does layout analysis and table structure with two models, on PyTorch. The models and PyTorch add about 3 GB.
Plan D3 keeps them out of the main sandbox image: documents get their own image and their own task queue, under the
same sandbox rules (ADR-0013).

## Decision
### 1. One image, one queue, one parser (`documents/1`)
**Package `services/parse_docs`:**
- `parser.py`: the `documents` parser;
- `engine.py`: Docling. It is imported only where Docling is installed;
- `plumber.py`: the pdfplumber fallback;
- `output.py`: a read document as Bronze tables;
- `model.py`: what the readers return.

**Image `infra/docker/parse-docs.Dockerfile`** (`dcs-pis/parse-docs:local`, about 3.3 GB):
- Docling 2.156.0 (`docling-slim` with the PDF, Office, HTML and OpenDocument extras);
- CPU-only PyTorch, from the PyTorch CPU index;
- `opencv-python-headless`. TableFormer imports `cv2` without declaring it;
- the layout model (`docling-layout-heron`) and TableFormer (`docling-models`), downloaded at build time into
  `/opt/docling-models`. Their ONNX copies are removed. Nothing is downloaded at run time (`HF_HUB_OFFLINE`);
- Tesseract with English and Hindi;
- LibreOffice Writer and Impress (no GUI), and DejaVu fonts.

The image runs `python -m parse_sandbox` with `DCS_SANDBOX_REGISTRY=parse_docs.registry:registry`. That is the same
server, protocol, isolation and job limits as the main sandbox, with a registry that holds only `documents`.

**Routing:**
- The main registry holds `DocumentsRoute`. It claims `pdf`, `docx`, `doc`, `rtf`, `odt`, `pptx`, `ppt` and `html`
  (confidence 0.9), and its `queue` is `parse-docs`.
- `route_decision` copies the queue into `RouteResult.queue`. The field is new, optional, and `None` for every
  other parser.
- The ingest workflow runs `ingest.parse` on that queue, with a 24-hour schedule-to-start timeout. A document waits
  while no parse-docs worker runs. Past 24 hours the activity fails without retry, and the run ends as `failed`
  (`INTERNAL_ERROR`), like any activity that keeps failing.
- `parse_worker.docs_worker` polls `parse-docs` with the parse activities only. It talks to the parse-docs sandbox's
  socket.
- Should a document job reach the main sandbox, `DocumentsRoute` refuses it with `UNSUPPORTED_FORMAT`.

**What gets Docling:** the workspace and the main images never install the `docling` extra. Workspace tests run the
parser with the pdfplumber fallback and with stand-in engines. Docling, Tesseract and LibreOffice run only in the
image tests.

**Two formats beyond SPEC's list:**
- `.ppt` is read through LibreOffice, as `.doc` is.
- HTML is routed by its content, so an HTML page named `.csv` is read as a document.

### 2. What comes out
**Tables.** Each table is one dataset:
- **Names:** `page 4 table 2` in PDFs, `slide 3 table 1` in decks, `table 7` in flowing documents (Word, ODT, RTF,
  HTML). Docling does not paginate those, so their tables are numbered through the document.
- **Locators:** a table's locator is `{"page": 4, "table": 2}`, with `last_page` when the table continues over
  pages. A row's locator is `page=4,table=2,row=5`. The row number is the row as printed in the table, header rows
  included, so a person can find it on the page.
- **Header rows:**
  - Docling's TableFormer flags column-header cells. A row is a header row if every filled cell outside a first
    label column is flagged, or if a flagged cell from a row above reaches into it.
  - Without flags (the fallback), the delimited parser's header heuristic decides.
  - At most three rows are header rows. A table that would be all header is read as data.
- **Column names:** several header rows flatten into `Parent / Child` names. A spanning cell's text appears once.
  Without a header row, columns are numbered and a warning says so.
- **Merged cells:** each position a merged cell covers repeats its text. A warning counts them.
- **Tables continued over pages** become one dataset when all of these hold:
  - the table is the first on its page;
  - it follows the previous page's last table;
  - it has the same width and the same header rows.
  A warning gives the page count. Each row keeps the page it is printed on.
- **Values:** empty cells are null. Text is kept as written, except that line breaks inside a cell become spaces.
  Nothing is converted (D8).

**Text.** One more dataset, `text`, holds every text block in reading order:
- **Columns:** `page` (`slide` in decks, none in flowing documents), `kind`, `level` and `text`.
- `kind` is Docling's label: `title`, `section_header`, `text`, `list_item`, `caption`, `footnote`, `formula`,
  `code`. `level` is a section header's depth.
- **Locators:** the table's is `{"content": "text"}`. A row's is `page=2,block=3`, counted within the page, or
  `block=n` in flowing documents.
- **Left out:** page headers and footers (Docling's "furniture"), and text inside pictures.
- The `text` dataset is a Bronze table like any other. SPEC's searchable `documents` store is filled from it
  (P1-T7e, ADR-0029).

**Nothing found.** A document with no text and no tables is quarantined as `NO_TABLES_FOUND`. The detail gives the
document's warnings, such as scanned pages that could not be read.

Document warnings go on the first dataset. They say:
- that the engine read only part of the file;
- that the fallback was used, and why;
- how many pages had no text layer.

### 3. Reading
**PDFs are checked with PDFium first:**
- a PDF that needs a password is `ENCRYPTED_FILE` ("the PDF needs a password to open");
- a PDF that cannot be opened is `CORRUPT_FILE`. That includes a truncated file and a PDF with no pages.

**Docling settings:**
- the layout model;
- TableFormer in accurate mode;
- Tesseract OCR (English and Hindi) on bitmaps and scanned pages;
- CPU only, two threads (`DCS_DOCS_THREADS`).

**Partial success:** when Docling reads only part of a file, what it read is kept, with a warning that counts the
errors.

**The fallback (PDFs only).** It is used when Docling fails on a PDF, or is not installed:
- pdfplumber finds ruled tables (`find_tables`);
- the text outside them is joined into paragraphs;
- pages without a text layer are counted in a warning. The fallback has no OCR;
- its warning names the reason ("the layout model could not read the file (…)" or "no layout model in this
  sandbox"), and says that only ruled tables were found.

**Other formats.** When Docling fails on any other format, the file is `CORRUPT_FILE`. The detail names the engine's
error type, never its message, which can quote the file.

### 4. Sandbox settings for heavy engines
These are deployment-owned (ADR-0013, ADR-0011 §3).
- **`DCS_SANDBOX_JOB_ENV`:** a comma-separated list of the environment variables passed to the job process. The
  default is none. parse-docs passes the offline flags, the model path and the thread counts. Everything else is
  still stripped.
- **`TMPDIR` and `HOME`:** every job gets both inside its own job directory, on the scratch volume. They go when the
  job does. LibreOffice keeps a profile under `HOME`, and PyTorch and Docling write temporary files. The container's
  `/tmp` stays a small tmpfs.
- **`DCS_SANDBOX_JOB_OPEN_FILES`** (`RLIMIT_NOFILE`): default 256. parse-docs uses 1024, because PyTorch and
  LibreOffice open many files.
- **parse-docs limits:**
  - one job at a time;
  - a job address space of 6 GiB. PyTorch reserves virtual memory well beyond what it uses; the container's 4 GB
    memory cap is the real limit;
  - a job timeout of 3600 s;
  - for the container: 4 GB of memory, 512 PIDs and 2 CPUs.

### 5. Compose and dev
- `parse-docs` and `parse-docs-worker` are in the compose profile `heavy`. `make dev-heavy` starts them.
- Plain `make dev` does not build the 3.3 GB image. Without it, a document upload waits on the queue (§1).
- `parse-docs-worker` handles one activity at a time, with its own working volume (`docs-work`).

### 6. Documents inside archives, for now
*Superseded by ADR-0031 (P1-T7f): document and image members are handed over to the parse-docs workers.*

The archive activity (ADR-0024) runs on parse-worker against the main sandbox, and cannot reach the parse-docs
queue. Until P1-T7f:
- a document member is quarantined `UNSUPPORTED_FORMAT`;
- it is counted under `unsupported` by format, so it reaches the concierge queue like any unsupported file
  (P1-T8b);
- the main sandbox never receives it.

### 7. Corpus
`scripts/corpus/documents/build.py` runs inside the image. It writes `services/parse_docs/tests/corpus/`:
- one HTML report, converted by LibreOffice to PDF, DOCX, ODT, DOC and RTF;
- a PowerPoint deck with a title slide and a table slide (`python-pptx`);
- an encrypted PDF, a truncated PDF, and a ruled table continued over two pages;
- a scanned page with English and Hindi text, drawn with the Lohit Devanagari font.

Each file has a snapshot, `<file>.json`. `DCS_UPDATE_GOLDEN=1` rewrites the snapshots.

## Consequences
- **Tests:**
  - output rules, the parser, the fallback and routing, run in the workspace;
  - corpus snapshots inside the image, with no network;
  - the parse-docs image under the compose isolation (uid 10001, no network, read-only root, no capabilities, the
    job limits). It parses a PDF through the models, a scan through Tesseract and a `.doc` through LibreOffice;
  - the workflow sends a document to the parse-docs queue;
  - an archive's document member is held for the concierge;
  - the sandbox passes only named variables, and gives each job its own temporary directory and open-file limit.
- **Web:**
  - parser label "Document";
  - table locations "page 4, table 2, last page 5" and "the text of the document";
  - row locations "Page 4, table 2, row 3".
- **Licences:**
  - Docling: MIT;
  - layout model: Apache-2.0;
  - TableFormer models: CDLA-Permissive-2.0;
  - PyTorch: BSD-3-Clause;
  - pdfplumber: MIT;
  - pypdfium2: Apache-2.0 / BSD-3-Clause;
  - Tesseract: Apache-2.0;
  - LibreOffice: MPL-2.0.
- **Image cost:** the parse-docs image is about 3.3 GB. A document takes seconds to minutes on two CPU threads.
- **Not done, and why:**
  - **Devanagari in PDF text layers comes out garbled.** Vowel signs split off. OCR reads the same text correctly.
    The remedy, to detect broken Indic text and OCR those pages, comes later.
  - **Language packs:** only English and Hindi. SPEC's regional language packs come later.
  - **Size bounds:** there are no page caps and no Docling `document_timeout`. A long document is bounded only by
    the job timeout and the memory cap.
  - **The `documents` store and search:** built in P1-T7e (ADR-0029).
  - **Document members of archives:** P1-T7f (ADR-0031).
  - **Images:** P1-T7b (ADR-0030).
  - **Content left out:** text in pictures, page headers and footers, form fields, comments, tracked changes and
    speaker notes.
  - **Passwords:** there is no way to supply one.
  - **GPUs:** not used.
