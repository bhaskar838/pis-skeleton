import { describe, expect, it } from "vitest";

import { documentName, documentOrigin, hitHref, pageCount, placeLabel, snippetParts } from "./documents";

describe("documents", () => {
  it("splits a snippet into marked and plain parts", () => {
    expect(snippetParts("Sales grew in the \u0002north\u0003 … \u0002धन्यवाद\u0003!")).toEqual([
      { text: "Sales grew in the ", mark: false },
      { text: "north", mark: true },
      { text: " … ", mark: false },
      { text: "धन्यवाद", mark: true },
      { text: "!", mark: false },
    ]);
    expect(snippetParts("no marks")).toEqual([{ text: "no marks", mark: false }]);
    expect(snippetParts("")).toEqual([]);
    expect(snippetParts("<b>not markup</b>")).toEqual([{ text: "<b>not markup</b>", mark: false }]);
  });

  it("names a document by its title, else its file", () => {
    expect(documentName({ title: "  Quarterly report ", file: "q.pdf" })).toBe("Quarterly report");
    expect(documentName({ title: null, file: "memos.zip", archive_member: "inner.zip!/2024/memo.docx" })).toBe("memo.docx");
    expect(documentName({ title: "", file: "report.pdf" })).toBe("report.pdf");
    expect(documentName({})).toBe("Untitled document");
  });

  it("says where a document came from and where a hit is", () => {
    expect(documentOrigin({ file: "memos.zip", archive_member: "2024/memo.docx" })).toBe("2024/memo.docx in memos.zip");
    expect(documentOrigin({ file: "report.pdf" })).toBe("report.pdf");
    expect(documentOrigin({})).toBeUndefined();
    expect(placeLabel("page", 4)).toBe("Page 4");
    expect(placeLabel("slide", 2)).toBe("Slide 2");
    expect(placeLabel(null, 3)).toBeUndefined();
    expect(placeLabel("page", null)).toBeUndefined();
    expect(pageCount("page", 1)).toBe("1 page");
    expect(pageCount("slide", 12)).toBe("12 slides");
    expect(pageCount(null, 3)).toBeUndefined();
    expect(pageCount("page", 0)).toBeUndefined();
    expect(hitHref({ document_id: "d1", ordinal: 7 })).toBe("/studio/documents/d1?after=4#c-7");
    expect(hitHref({ document_id: "d1", ordinal: 2 })).toBe("/studio/documents/d1?after=0#c-2");
  });
});
