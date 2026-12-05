import { snippetParts } from "@/lib/documents";

/** A search hit's snippet with the matched words highlighted (text only; nothing in it is markup). */
export function Snippet({ text }: { text: string }) {
  return (
    <p className="text-sm text-muted-foreground">
      {snippetParts(text).map((part, i) =>
        part.mark ? (
          <mark key={i} className="rounded-sm bg-accent px-0.5 font-medium text-foreground">
            {part.text}
          </mark>
        ) : (
          <span key={i}>{part.text}</span>
        ),
      )}
    </p>
  );
}
