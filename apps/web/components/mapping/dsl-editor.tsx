"use client";

/**
 * The Workbench's DSL editor (plan D11: CodeMirror 6). Completions come from the API at the cursor
 * (`POST /v1/dsl/validate` with `at`, ADR-0071): function names, columns, lookups, locales, zones. After each pause
 * in typing the expression is typed against the field it fills, and the problem, if any, is shown under it.
 */
import { autocompletion, type Completion, type CompletionContext, type CompletionResult } from "@codemirror/autocomplete";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { EditorState } from "@codemirror/state";
import { EditorView, keymap, placeholder } from "@codemirror/view";
import type { DslCompletion, DslValidateOut } from "@dcs/api-client";
import { useEffect, useRef, useState } from "react";

export interface ExprCheck {
  /** Types `expr`; with `at`, also offers completions at that cursor (UTF-16 units, as CodeMirror counts). */
  (expr: string, at?: number): Promise<DslValidateOut | null>;
}

const KIND: Record<DslCompletion["kind"], Completion["type"]> = {
  function: "function",
  keyword: "keyword",
  column: "property",
  lookup: "variable",
  type: "type",
  locale: "constant",
  region: "constant",
  zone: "constant",
  unit: "constant",
};

/** CodeMirror's completion result for the API's completions. */
export function completionResult(check: DslValidateOut | null): CompletionResult | null {
  const found = check?.completions;
  if (!found || found.items.length === 0) return null;
  return {
    from: found.start,
    options: found.items.map((i) => ({ label: i.label, apply: i.insert, detail: i.detail, type: KIND[i.kind] })),
    validFor: /^[\w.]*$/,
  };
}

/** What the person reads under the editor: the problem, or what the expression gives against what the field needs. */
export function checkText(check: DslValidateOut | null): { tone: "ok" | "problem"; text: string } | null {
  if (!check) return null;
  if (check.problem) {
    const where = check.problem.line > 0 ? ` (line ${check.problem.line}, column ${check.problem.column})` : "";
    return { tone: "problem", text: `${check.problem.message}${where}` };
  }
  if (!check.valid) return { tone: "problem", text: "This expression cannot be used here." };
  const gives = check.type ? `Gives ${check.type.toLowerCase()}` : "Valid";
  return { tone: "ok", text: check.expected ? `${gives}; the field needs ${check.expected.toLowerCase()}.` : `${gives}.` };
}

export interface DslEditorProps {
  value: string;
  label: string;
  readOnly?: boolean;
  check: ExprCheck;
  onChange: (expr: string) => void;
  /** Milliseconds of quiet before the expression is typed. */
  delay?: number;
}

export function DslEditor({ value, label, readOnly = false, check, onChange, delay = 400 }: DslEditorProps) {
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView | null>(null);
  const latest = useRef({ check, onChange });
  latest.current = { check, onChange };
  const [result, setResult] = useState<DslValidateOut | null>(null);
  const [doc, setDoc] = useState(value);

  // One editor per field: the parent gives each field's editor its own key.
  useEffect(() => {
    if (!host.current) return;
    const source = async (ctx: CompletionContext): Promise<CompletionResult | null> => {
      if (!ctx.explicit && !ctx.matchBefore(/[\w.("]$/)) return null;
      return completionResult(await latest.current.check(ctx.state.doc.toString(), ctx.pos));
    };
    view.current = new EditorView({
      parent: host.current,
      state: EditorState.create({
        doc: value,
        extensions: [
          history(),
          keymap.of([...defaultKeymap, ...historyKeymap]),
          autocompletion({ override: [source], activateOnTyping: true }),
          placeholder('For example: trim(col("name"))'),
          EditorView.lineWrapping,
          EditorState.readOnly.of(readOnly),
          EditorView.contentAttributes.of({ "aria-label": label }),
          EditorView.updateListener.of((u) => {
            if (!u.docChanged) return;
            const text = u.state.doc.toString();
            setDoc(text);
            latest.current.onChange(text);
          }),
        ],
      }),
    });
    return () => view.current?.destroy();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the editor owns its text after it is made
  }, []);

  useEffect(() => {
    let live = true;
    const timer = setTimeout(async () => {
      const checked = doc.trim() ? await latest.current.check(doc) : null;
      if (live) setResult(checked);
    }, delay);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [doc, delay]);

  const shown = checkText(result);
  return (
    <div className="flex flex-col gap-1">
      <div ref={host} className="min-h-16 rounded-md border border-border bg-background font-mono text-sm" data-testid="dsl-editor" />
      {shown ? (
        <p role="status" className={shown.tone === "problem" ? "text-sm text-destructive" : "text-sm text-muted-foreground"}>
          {shown.text}
        </p>
      ) : null}
    </div>
  );
}
