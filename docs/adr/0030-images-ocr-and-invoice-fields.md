# ADR-0030: Images by OCR, and invoice and receipt fields by rules
- Status: Accepted (P1-T7b)
- Date: 2026-12-05
- Spec references: §5.7 ("Images": `.png .jpg .jpeg .tiff .heic .webp` → OCR; invoice/receipt template detection →
  key-value extraction; LLM-assisted extraction is a proposal checked against arithmetic rules), §3 (Tesseract),
  plan D3 (heavy parsers in their own image), plan D8 (Bronze keeps values as received); ADR-0013 (sandbox),
  ADR-0019 (quarantine reasons), ADR-0028 (the parse-docs image and the documents parser), ADR-0029 (the documents
  store)

## Context
Customers send photos and scans: invoices and receipts photographed on a phone, multi-page TIFFs from office
scanners, screenshots. The parse-docs image (ADR-0028) already reads scanned PDF pages with Docling's layout model,
TableFormer and Tesseract (English and Hindi).

SPEC asks for key-value extraction from invoices and receipts, and allows an LLM to *propose* values that arithmetic
then checks. Phase 1 has no model (the Bedrock model comes in Phase 2), and the rules say an LLM never computes
business figures. Phase 1 therefore finds fields by rules, and checks them in code.

Images bring their own hazards:
- **Decompression bombs:** a small file whose header claims billions of pixels.
- **Orientation:** phones store a photo sideways and record the turn in EXIF.
- **Transparency, 16-bit greys, palettes, CMYK:** Tesseract wants opaque grey or RGB.
- **Ruling lines:** in the first corpus runs, Tesseract with English and Hindi read a table's vertical lines as a
  danda (।) or a vowel sign. The cells beside them came out as Devanagari noise ("Oil 8 96" became "fol ि ि िओ").
  English alone read them correctly.

## Decision
### 1. Routing: `images/1` in the parse-docs sandbox
- The main registry holds `ImagesRoute`. It claims `png`, `jpeg`, `tiff`, `webp`, `heic`, `bmp` and `gif`
  (confidence 0.9), with queue `parse-docs`, like `DocumentsRoute`.
- The parse-docs registry holds `DocumentsParser` and `ImagesParser`. The main sandbox refuses an image job with
  `UNSUPPORTED_FORMAT`.
- **Beyond SPEC's list:** BMP and GIF. Pillow reads them with no extra library.
- **Not claimed:** AVIF. `pi-heif` cannot decode it, so an AVIF file still goes to the concierge queue.
- **Archives:** an image inside an archive is handed over to the parse-docs workers, like a document member
  (ADR-0031).

### 2. Opening the image
- Pillow opens the file with the decoder of the sniffed format only. A PNG named `.jpg` is read as PNG, and a file
  that only looks like an image never reaches another decoder.
- **HEIC:** `pi-heif` registers a decoder. It decodes only, and its wheels carry libheif and libde265. `pillow-heif`
  would also bring the x265 encoder, which is GPL.
- **Bombs:** sizes come from the headers, before any pixel is decoded. `IMAGE_TOO_LARGE` (new reason) when:
  - a frame has more than 100 million pixels (an A3 page at 600 dpi has 70 million; a 48 MP phone photo 48 million);
  - a TIFF has more than 50 pages.

  Pillow's own bomb check is set to the same limit for the image, and its warning is treated as the error.
- **Damaged files:** an image the decoder cannot read, a truncated one included, is `CORRUPT_FILE`. The detail names
  the error type only.
- **No engine:** without Docling in the sandbox, `CORRUPT_FILE` ("no OCR engine in this sandbox"); without the HEIC
  decoder, `CORRUPT_FILE` ("no HEIC decoder in this sandbox").

### 3. Pages
- A TIFF's frames are its pages. Other formats' extra frames (an animated GIF, a HEIC burst) are not pages: the first
  frame is read, and a warning says how many were left.
- Each page is prepared for OCR:
  - turned upright by its EXIF orientation;
  - flattened onto white when transparent;
  - converted to grey or RGB. 16-bit greys are scaled to 8 bits, so mid-grey stays mid-grey;
  - scaled down when its longer side exceeds 4,500 pixels. A large JPEG is decoded at a half or a quarter first;
  - written at 108 dpi instead of 216 when its longer side is under 1,000 pixels, so it is read at double size;
  - **vertical rulings painted out:** ink taller than a twelfth of the page (at least 80 pixels) and at most
    8 pixels wide (wider on large pages). Letters are never that tall. A logo, a filled box or a dark background
    is too wide, and stays. Horizontal lines stay too: TableFormer uses them.
- The pages become one PDF, one page at a time, so one frame is in memory at once. At 216 dpi, Docling's rendering
  (3 × 72 dpi) gives Tesseract one image pixel per pixel. Docling reads the PDF as it reads a scan (ADR-0028 §3).
- Temporary files live in the job's `TMPDIR` and go with the job.

### 4. OCR noise
Ruling lines also read as `|`. Only at the edges of a cell or a text block are these removed:
- `|` and `¦`;
- an unmatched `[` at the start or `]` at the end.

Nothing else is changed (D8). A block that was only noise is dropped.

### 5. Output
Datasets come in this order: the tables, then `fields` (when there are fields), then `text`. They are named and
located as for a PDF (`page 1 table 2`, `page=1,block=3`).

An image with no text is `NO_TABLES_FOUND` ("no text was found in the image").

### 6. The `fields` dataset (`parse_docs.fields`)
**Columns:**
- `field`;
- `value`, as the OCR read it;
- `evidence`, the line it was read from;
- `check`, what arithmetic says about it.

**Locators:**
- the table's is `{"content": "fields"}`;
- a row's is where the value was read: `page=1,line=4` (lines numbered per page, among the lines outside tables), or
  `page=1,table=2,row=3`.

**The first warning always says** "candidate values found by rules in the OCR text: check them before use".

**Lines.** Text blocks are grouped into the lines a reader sees: blocks whose middles lie within each other's
height. The layout model splits `Invoice No:` from `INV-2026-0042`; on one line they read as one.
- A wide gap (8% of the page) cuts a line into segments, which are columns.
- A table row is a line too, placed where TableFormer says it is printed. The engine now keeps each table's and each
  row's position. A totals table whose labels the layout model kept as text ("Total" | "440.00") thus reads as one
  line.

**Document type.** The first line that names one decides:
- "invoice", "tax invoice", "bill of supply", "proforma", "बीजक" → invoice;
- "receipt", "cash memo", "cash bill", "रसीद" → receipt;
- a text naming neither, but with a total and another money field or a number → bill;
- anything else gives no `fields` dataset.

**Fields.** Each rule is a label and the kind of value after it on the same line, up to the next label:

| Field | Labels (English and Hindi) | Value |
|---|---|---|
| `invoice_number` | invoice/bill/receipt/voucher no., number, #; बीजक संख्या | an identifier with a digit |
| `invoice_date` | date, invoice date, dated; दिनांक, तारीख | a date as written |
| `due_date` | due date, payment due | a date |
| `buyer` | bill to, buyer, customer, sold to, ship to, consignee | a name, within its column |
| `pan` | PAN, PAN no. | ten characters in PAN form |
| `phone` | phone, mobile, tel, contact | a phone number |
| `subtotal` | sub total, taxable value, gross amount | the last amount |
| `discount`, `cgst`, `sgst` (UTGST), `igst`, `cess`, `vat` | their names | the last amount; a rate (`@ 9%`) is not one |
| `tax_total` | total tax, total GST, tax amount | the last amount |
| `round_off` | round off | the last amount |
| `total` | grand total, total amount, invoice/bill/net total, कुल, total (not "sub total", "total tax", "total qty") | the last amount |
| `amount_due` | amount due, balance due, amount payable | the last amount |

- Without labels: `seller` (the first name on the first page that is not a label), every GSTIN, and the first e-mail
  address.
- For the money fields, the last occurrence counts (a grand total under a table's total row). For the others, the
  first.
- Amounts are kept with misread digits (`1,18O.00`), so the check can say "not a number as read". A value is never
  corrected.

**Checks** are computed in code with decimals, to the paisa:
- **Total:** subtotal + taxes − discount + round-off = total. CGST, SGST, IGST, cess and VAT are the taxes, or the tax
  total when no part is read. A subtotal printed under its discount may already be net of it, so the sum without
  the discount is also accepted then. When nothing but a subtotal is read beside the total, no check is made: the
  difference is taxes that were not found.
- **Tax total:** its parts add up to it.
- **Line items:**
  - **The items table:** the first table with an amount column (amount, total, value) whose filled cells all read
    as amounts. Rows without an amount (a description on a second line) and totals rows are skipped. A receipt's
    table without a header counts when it has no labels and its last column's amounts all have two decimals.
  - **Their sum** is checked against the subtotal, else the total. Lines printed with their tax add up to the total.
  - **On each line,** quantity × rate = amount.
- **GSTIN:** its check character (weighted sum base 36).

A failed check is also a warning on the dataset, so the upload page shows it: the line locators where quantity × rate
fails, and the totals that do not add up.

### 7. Indexing and the document page
- The documents store (ADR-0029) indexes an image's `text` dataset like a document's. The indexer and the document
  detail select parsers by family, `documents` or `images`.
- The document detail lists the `fields` dataset among the tables. The web app names its location "invoice or
  receipt fields found in the text", and labels the parser "Image (OCR)".

### 8. Corpus
`scripts/corpus/images/build.py` draws nine files in the parse-docs image. It adds a Devanagari font, and
`pillow-heif` to write the HEIC, for the build only:
- a 200 dpi tax invoice (a ruled table, GST totals that add up, Hindi);
- a till receipt;
- a bill stored sideways with EXIF orientation 6, whose total ignores its discount;
- a two-page delivery note as TIFF (not an invoice);
- a HEIC photo of a sign;
- a transparent WebP;
- a blank PNG;
- a PNG header claiming 12,000 × 12,000 pixels;
- a truncated JPEG.

Names, GSTINs and phone numbers are made up; the GSTINs carry valid check characters.

## Consequences
- **Tests:**
  - lines, document types, label rules, values as read and every check, in the workspace;
  - page preparation, with a stand-in engine that renders the PDF: resolution, orientation, transparency, 16-bit
    greys, rulings, frames, limits, damaged files, temporary files;
  - routing;
  - the corpus snapshots in the image;
  - an invoice and a HEIC through the isolated sandbox;
  - indexing an image's text, and the document detail with its fields.
- **Dependencies of `parse_docs`:**
  - Pillow (MIT-CMU);
  - NumPy (BSD-3-Clause);
  - `pi-heif` (BSD-3-Clause; libheif and libde265 are LGPL-3.0, loaded as shared libraries, unmodified).
- **Reasons:** `IMAGE_TOO_LARGE` joins the quarantine reasons, with web text. It is a parser reason in
  `parse_worker.contracts`, not a contract under `/contracts`.
- **Not done, and why:**
  - **LLM-proposed fields:** Phase 2, with the Bedrock model. A proposal will go through the same checks.
  - **Skewed photos:** pages are not deskewed. A slanted ruling is not painted out, and lines group less well.
  - **Handwriting:** Tesseract reads print only.
  - **Fields over several lines** (a buyer's address under "Bill To") and values printed under their labels: one
    line only.
  - **More languages and templates:** labels in English and Hindi only; vendor-specific templates later.
  - **Other values:** HSN codes, place of supply and bank details are in the text and tables, not in `fields`.
  - **Images inside archives:** P1-T7f (ADR-0031).
