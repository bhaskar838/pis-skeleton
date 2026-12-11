"use client";

/**
 * The Workbench's canvas (plan D11: React Flow): the dataset's columns on the left, the mapping's fields on the right,
 * a line for every column a field's expression reads. Dragging a column onto a field makes the field read that column
 * (`col("…")`); clicking a field opens its expression. The lines come from the expressions, so the canvas and the
 * editor never disagree.
 */
import {
  Background,
  Controls,
  type Connection,
  type Edge,
  Handle,
  type Node,
  type NodeProps,
  Position,
  ReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useMemo } from "react";

import { confidenceText, confidenceTone, type FieldRow, type Link, type Tone } from "@/lib/mapping";

const ROW = 44;
const FIELD_X = 420;

type ColumnData = { label: string; used: boolean };
type FieldData = { label: string; entity: string; confidence: number | null; selected: boolean };

const CHIP: Record<Tone, string> = {
  success: "text-success",
  warning: "text-warning",
  danger: "text-destructive",
  neutral: "text-muted-foreground",
};

function ColumnNode({ data }: NodeProps<Node<ColumnData>>) {
  return (
    <div className={`w-56 truncate rounded-md border bg-card px-3 py-2 text-sm ${data.used ? "border-border" : "border-dashed border-border text-muted-foreground"}`}>
      {data.label}
      <Handle type="source" position={Position.Right} />
    </div>
  );
}

function FieldNode({ data }: NodeProps<Node<FieldData>>) {
  return (
    <div className={`flex w-64 items-center justify-between gap-2 rounded-md border bg-card px-3 py-2 text-sm ${data.selected ? "border-primary ring-1 ring-primary" : "border-border"}`}>
      <Handle type="target" position={Position.Left} />
      <span className="truncate">{data.label}</span>
      <span className={`shrink-0 text-xs ${CHIP[confidenceTone(data.confidence)]}`}>{confidenceText(data.confidence)}</span>
    </div>
  );
}

const NODE_TYPES = { column: ColumnNode, field: FieldNode };

export interface LinkCanvasProps {
  columns: readonly string[];
  rows: readonly FieldRow[];
  links: readonly Link[];
  selected: string | null;
  target: string;
  readOnly?: boolean;
  onSelect: (path: string) => void;
  onLink: (column: string, path: string) => void;
}

/** Nodes and edges for the canvas: a column node per column, a field node per expression, an edge per link. */
export function graph(props: Pick<LinkCanvasProps, "columns" | "rows" | "links" | "selected" | "target">): {
  nodes: Node[];
  edges: Edge[];
} {
  const used = new Set(props.links.map((l) => l.column));
  const nodes: Node[] = [
    ...props.columns.map((c, i) => ({
      id: `c:${c}`,
      type: "column",
      position: { x: 0, y: i * ROW },
      data: { label: c, used: used.has(c) },
      draggable: false,
    })),
    ...props.rows.map((r, i) => ({
      id: `f:${r.path}`,
      type: "field",
      position: { x: FIELD_X, y: i * ROW },
      data: {
        label: r.path === "source_pk" ? "Source key" : r.entity === props.target ? r.field : `${r.entity} · ${r.field}`,
        entity: r.entity,
        confidence: r.confidence,
        selected: r.path === props.selected,
      },
      draggable: false,
    })),
  ];
  const edges: Edge[] = props.links.map((l) => ({
    id: `${l.column}→${l.path}`,
    source: `c:${l.column}`,
    target: `f:${l.path}`,
    animated: l.path === props.selected,
  }));
  return { nodes, edges };
}

export function LinkCanvas(props: LinkCanvasProps) {
  const { columns, rows, links, selected, target, readOnly, onSelect, onLink } = props;
  const { nodes, edges } = useMemo(() => graph({ columns, rows, links, selected, target }), [columns, rows, links, selected, target]);
  const height = Math.max(columns.length, rows.length, 4) * ROW + 40;
  return (
    <div style={{ height: Math.min(height, 640) }} className="rounded-md border border-border" aria-label="Column to field links">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        fitView
        nodesConnectable={!readOnly}
        nodesDraggable={false}
        elementsSelectable
        onNodeClick={(_e, node) => {
          if (node.id.startsWith("f:")) onSelect(node.id.slice(2));
        }}
        onConnect={(c: Connection) => {
          if (c.source?.startsWith("c:") && c.target?.startsWith("f:")) onLink(c.source.slice(2), c.target.slice(2));
        }}
      >
        <Background gap={16} />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  );
}
