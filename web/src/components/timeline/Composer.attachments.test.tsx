// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useDraftStore } from "../../stores/draftStore";
import { Composer } from "./Composer";

interface Pending {
  name: string;
  resolve: () => void;
  reject: (message: string) => void;
}
const mocks = vi.hoisted(() => ({ submit: vi.fn(), upload: vi.fn() }));
vi.mock("../../hooks/useSessionActions", () => ({
  useSubmitInstruction: () => ({ mutate: mocks.submit, isPending: false }),
  useStopSession: () => ({}),
  useUploadFile: () => ({ mutateAsync: mocks.upload }),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let uploads: Pending[];
let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  uploads = [];
  mocks.submit.mockReset();
  mocks.upload.mockReset().mockImplementation(({ file }: { file: File }) =>
    new Promise((resolve, reject) => {
      uploads.push({
        name: file.name,
        resolve: () => resolve({
          path: `uploads/${file.name}`,
          staged_file: { file_id: `id-${file.name}`, filename: file.name },
        }),
        reject: (message) => reject(new Error(message)),
      });
    }));
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  useDraftStore.setState({ bySession: {} });
});

const render = (sessionId = "s", running = false) =>
  act(async () => root.render(<Composer sessionId={sessionId} running={running} />));
const button = (label: string) =>
  container.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!;
const pick = (...names: string[]) => act(async () => {
  const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(input, "files", {
    configurable: true,
    value: names.map((name) => new File(["x"], name)),
  });
  input.dispatchEvent(new Event("change", { bubbles: true }));
});
const settle = (index: number, error?: string) => act(async () => {
  if (error) uploads[index].reject(error);
  else uploads[index].resolve();
});

it("keeps attaching available, in the same place, while the agent is working", async () => {
  await render("s", false);
  expect(container.querySelector("button")).toBe(button("Attach files"));
  await render("s", true);
  expect(container.querySelector("button")).toBe(button("Attach files"));
  expect(button("Stop running task")).not.toBeNull();
  expect(container.querySelector<HTMLInputElement>('input[type="file"]')!.multiple).toBe(true);
  await pick("a.png");
  expect(mocks.upload).toHaveBeenCalledOnce();
});

it("sends every picked file with one instruction, uploading one at a time", async () => {
  useDraftStore.getState().setDraft("s", "compare");
  await render("s", true);
  await pick("a.png", "b.md");
  expect(uploads.map((u) => u.name)).toEqual(["a.png"]);
  await settle(0);
  expect(uploads.map((u) => u.name)).toEqual(["a.png", "b.md"]);
  expect(button("Send").disabled).toBe(true);
  expect(mocks.submit).not.toHaveBeenCalled();
  await settle(1);
  await act(async () => button("Send").click());
  expect(mocks.submit).toHaveBeenCalledOnce();
  expect(mocks.submit.mock.calls[0][0]).toMatchObject({
    description: "compare\n\n📎 File: `uploads/a.png`\n📎 File: `uploads/b.md`",
    uploadAttachments: [
      { path: "uploads/a.png", stagedFile: { file_id: "id-a.png", filename: "a.png" } },
      { path: "uploads/b.md", stagedFile: { file_id: "id-b.md", filename: "b.md" } },
    ],
  });
  expect(container.querySelector('[aria-label="Attached files"]')).toBeNull();
});

it("holds the send for a failed file until it is retried or removed", async () => {
  useDraftStore.getState().setDraft("s", "go");
  await render();
  await pick("a.png", "b.png", "c.png");
  await settle(0, "file_too_large");
  await settle(1);
  await settle(2);
  expect(container.textContent).toContain("file_too_large");
  expect(button("Send").disabled).toBe(true);
  await act(async () => button("Retry a.png").click());
  await settle(3);
  await act(async () => button("Remove b.png").click());
  await act(async () => button("Send").click());
  const sent = mocks.submit.mock.calls[0][0].uploadAttachments as { path: string }[];
  expect(sent.map((a) => a.path)).toEqual(["uploads/a.png", "uploads/c.png"]);
});

it("restores the text and files when the send is refused", async () => {
  useDraftStore.getState().setDraft("s", "go");
  await render();
  await pick("a.png");
  await settle(0);
  await act(async () => button("Send").click());
  await act(async () => mocks.submit.mock.calls[0][1].onError());
  expect(container.querySelector("textarea")!.value).toBe("go");
  expect(button("Remove a.png")).not.toBeNull();
  expect(button("Send").disabled).toBe(false);
});

it("does not carry files, or uploads still queued, into another session", async () => {
  await render("s");
  await pick("a.png", "b.png");
  await render("other");
  await settle(0);
  expect(mocks.upload).toHaveBeenCalledOnce();
  expect(container.querySelector('[aria-label="Attached files"]')).toBeNull();
});

it("caps the files of one message and says how many were left out", async () => {
  await render();
  await pick(...Array.from({ length: 12 }, (_, i) => `${i}.txt`));
  expect(container.querySelectorAll("li")).toHaveLength(10);
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("2 not added");
  expect(button("Attach files").disabled).toBe(true);
});
