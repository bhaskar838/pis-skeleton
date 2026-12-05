import type { DocumentChunk } from "@dcs/api-client";
import { cn } from "@dcs/ui";

import { placeLabel } from "@/lib/documents";

/**
 * A document's text in reading order, shaped by each block's kind: titles and headings as headings, list items as
 * a list, the rest as paragraphs. A line marks where each page or slide starts. Each chunk has the anchor
 * `c-<ordinal>`, so a search hit can open the document at its place.
 */
export function DocumentText({ chunks, unit }: { chunks: DocumentChunk[]; unit: string | null | undefined }) {
  let page: number | null | undefined;
  return (
    <div className="space-y-2 leading-relaxed">
      {chunks.map((c) => {
        const marker = c.page !== page && c.page !== null ? placeLabel(unit, c.page) : undefined;
        page = c.page;
        return (
          <div key={c.ordinal} id={`c-${c.ordinal}`} className="scroll-mt-20 target:rounded target:bg-accent/40">
            {marker ? (
              <p className="mb-2 mt-6 border-b border-border pb-1 text-xs uppercase tracking-wide text-muted-foreground">{marker}</p>
            ) : null}
            <Block chunk={c} />
          </div>
        );
      })}
    </div>
  );
}

function Block({ chunk }: { chunk: DocumentChunk }) {
  if (chunk.kind === "title") return <h3 className="text-xl font-semibold">{chunk.text}</h3>;
  if (chunk.kind === "section_header") {
    const size = (chunk.level ?? 1) <= 1 ? "text-lg" : "text-base";
    return <h4 className={cn("font-semibold", size)}>{chunk.text}</h4>;
  }
  if (chunk.kind === "list_item") return <p className="pl-5 before:-ml-4 before:mr-2 before:content-['•']">{chunk.text}</p>;
  if (chunk.kind === "caption" || chunk.kind === "footnote") return <p className="text-sm text-muted-foreground">{chunk.text}</p>;
  if (chunk.kind === "code" || chunk.kind === "formula") return <pre className="whitespace-pre-wrap font-mono text-sm">{chunk.text}</pre>;
  return <p className="whitespace-pre-line">{chunk.text}</p>;
}
