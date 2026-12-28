import { describe, expect, it } from "vitest";
import { sentFiles, splitAttachments, withAttachments } from "./attachments";

describe("attachment lines", () => {
  it.each([["look at this", ["uploads/a.png", "uploads/b.md"]], ["", ["uploads/a.png"]], ["plain", []]])(
    "reads back what it wrote: %j %j",
    (text, paths) => expect(splitAttachments(withAttachments(text, paths))).toEqual({ text, paths }),
  );

  it("leaves a file line inside the text alone", () => {
    const message = "📎 File: `uploads/a.png`\nwhat does that line mean?";
    expect(splitAttachments(message)).toEqual({ text: message, paths: [] });
  });

  it("links files to stored copies by name, and still lists those without one", () => {
    const message = withAttachments("x", ["uploads/a.png", "uploads/old.pdf"]);
    expect(sentFiles(message, [{ file_id: "f1", filename: "a.png" }])).toEqual([
      { name: "a.png", fileId: "f1" },
      { name: "old.pdf", fileId: undefined },
    ]);
  });
});
