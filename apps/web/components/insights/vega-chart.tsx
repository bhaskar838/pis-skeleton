"use client";

/**
 * A chart drawn by vega-embed (BSD-3, plan D10) from a spec in the contract's subset (`lib/insights.ts` builds it).
 *
 * - Vega's expressions run through `vega-interpreter` (`ast: true`): the app's CSP has no `unsafe-eval`, and a
 *   tool's spec never becomes code.
 * - The loader refuses everything: data is inline, and nothing in a spec may fetch, open or link.
 * - No export menu, SVG only. vega-embed's tooltips escape what they show.
 * The library is loaded in the browser only, when a chart is on the page.
 */
import { Notice } from "@dcs/ui";
import { useEffect, useMemo, useRef, useState } from "react";

import type { VegaLiteSpec } from "@/lib/insights";

const refuse = async (): Promise<never> => {
  throw new Error("charts load nothing");
};

/** A vega loader that loads, sanitises and fetches nothing. */
export const REFUSING_LOADER = { load: refuse, sanitize: refuse, http: refuse, file: refuse };

export function VegaChart({ spec, label }: { spec: VegaLiteSpec; label: string }) {
  const host = useRef<HTMLDivElement>(null);
  const [failed, setFailed] = useState(false);
  const key = useMemo(() => JSON.stringify(spec), [spec]);

  useEffect(() => {
    let cancelled = false;
    let finalize: (() => void) | undefined;
    void (async () => {
      try {
        const [{ default: embed }, { expressionInterpreter }] = await Promise.all([
          import("vega-embed"),
          import("vega-interpreter"),
        ]);
        if (cancelled || !host.current) return;
        const result = await embed(host.current, JSON.parse(key) as never, {
          actions: false,
          renderer: "svg",
          ast: true,
          expr: expressionInterpreter,
          loader: REFUSING_LOADER as never,
          config: { background: "transparent", font: "inherit" },
        });
        if (cancelled) result.finalize();
        else finalize = () => result.finalize();
      } catch {
        if (!cancelled) setFailed(true);
      }
    })();
    return () => {
      cancelled = true;
      finalize?.();
    };
  }, [key]);

  if (failed) return <Notice tone="warning">This chart cannot be drawn.</Notice>;
  return <div ref={host} role="img" aria-label={label} className="w-full min-h-[120px]" data-testid="vega-chart" />;
}
