/**
 * A narrative block: CommonMark from the tool, as text (plan D10: remark, then rehype-sanitize). Raw HTML is
 * skipped, images are dropped, and a link survives only when it stays in the app (a path such as `/studio/model`);
 * any other link is shown as its words alone.
 */
import Link from "next/link";
import ReactMarkdown, { type Components } from "react-markdown";
import rehypeSanitize from "rehype-sanitize";

/** Paths inside the app only: never another site, a protocol, or `//host`. */
export function inApp(url: string): boolean {
  return url.startsWith("/") && !url.startsWith("//") && !url.includes("\\");
}

const components: Components = {
  img: () => null,
  a: ({ href, children }) =>
    href && inApp(href) ? (
      <Link href={href} className="text-primary underline">
        {children}
      </Link>
    ) : (
      <span>{children}</span>
    ),
  h1: ({ children }) => <h3 className="text-base font-semibold">{children}</h3>,
  h2: ({ children }) => <h3 className="text-base font-semibold">{children}</h3>,
  h3: ({ children }) => <h4 className="text-sm font-semibold">{children}</h4>,
};

export function Narrative({ markdown }: { markdown: string }) {
  return (
    <div className="space-y-2 text-sm leading-6 [&_ol]:list-decimal [&_ol]:pl-5 [&_ul]:list-disc [&_ul]:pl-5">
      <ReactMarkdown
        skipHtml
        disallowedElements={["img"]}
        rehypePlugins={[rehypeSanitize]}
        urlTransform={(url) => (inApp(url) ? url : "")}
        components={components}
      >
        {markdown}
      </ReactMarkdown>
    </div>
  );
}
