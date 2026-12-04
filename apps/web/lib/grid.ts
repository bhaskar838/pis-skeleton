/**
 * Row windowing for the dataset explorer (D-02): with a fixed row height, only the rows in view (plus some overscan)
 * are rendered, and spacers above and below keep the scrollbar honest.
 */
export interface WindowInput {
  scrollTop: number;
  height: number; // viewport height in px
  rowHeight: number;
  count: number; // rows loaded
  overscan?: number;
}

export interface WindowRange {
  start: number; // first rendered index (inclusive)
  end: number; // last rendered index (exclusive)
  before: number; // spacer height above, px
  after: number; // spacer height below, px
}

export function windowRange({ scrollTop, height, rowHeight, count, overscan = 10 }: WindowInput): WindowRange {
  if (count <= 0 || rowHeight <= 0) return { start: 0, end: 0, before: 0, after: 0 };
  const first = Math.floor(Math.max(scrollTop, 0) / rowHeight);
  const visible = Math.ceil(Math.max(height, 0) / rowHeight) + 1;
  const start = Math.min(Math.max(first - overscan, 0), count);
  const end = Math.min(first + visible + overscan, count);
  return { start, end, before: start * rowHeight, after: (count - end) * rowHeight };
}

/** True when the rendered window is close enough to the end of what is loaded to fetch the next page. */
export function nearEnd(range: WindowRange, count: number, threshold = 50): boolean {
  return count - range.end <= threshold;
}
