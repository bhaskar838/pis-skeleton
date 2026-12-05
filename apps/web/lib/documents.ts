/**
 * Documents (P1-T7e, ADR-0029): names, origins and search snippets for the documents store.
 */
import { memberLocation } from "./ingest";

/** Search snippets mark matched words between U+0002 and U+0003 (never markup, so nothing is trusted). */
const MARK_START = "\u0002";
const MARK_END = "\u0003";

export interface SnippetPart {
  text: string;
  mark: boolean;
}

export function snippetParts(snippet: string): SnippetPart[] {
  const parts: SnippetPart[] = [];
  let mark = false;
  let text = "";
  const flush = () => {
    if (text) parts.push({ text, mark });
    text = "";
  };
  for (const ch of snippet) {
    if (ch === MARK_START || ch === MARK_END) {
      flush();
      mark = ch === MARK_START;
    } else {
      text += ch;
    }
  }
  flush();
  return parts;
}

interface Named {
  title?: string | null;
  file?: string | null;
  archive_member?: string | null;
}

/** The document's title, else the name of the file it came from. */
export function documentName(d: Named): string {
  if (d.title?.trim()) return d.title.trim();
  const member = d.archive_member?.split("!/").pop()?.split("/").pop();
  return member || d.file || "Untitled document";
}

/** Where the document came from: "memo.docx in memos.zip", or the file name. */
export function documentOrigin(d: Named): string | undefined {
  if (d.archive_member) return memberLocation(d.archive_member, d.file ?? undefined);
  return d.file ?? undefined;
}

export function placeLabel(unit: string | null | undefined, page: number | null | undefined): string | undefined {
  if (!unit || page === null || page === undefined) return undefined;
  return `${unit === "slide" ? "Slide" : "Page"} ${page}`;
}

export function pageCount(unit: string | null | undefined, pages: number | null | undefined): string | undefined {
  if (!unit || !pages) return undefined;
  const word = unit === "slide" ? "slide" : "page";
  return `${pages} ${word}${pages === 1 ? "" : "s"}`;
}

/** Opens the document a little before the hit, scrolled to it. */
export function hitHref(hit: { document_id: string; ordinal: number }): string {
  return `/studio/documents/${hit.document_id}?after=${Math.max(0, hit.ordinal - 3)}#c-${hit.ordinal}`;
}
