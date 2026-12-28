// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useAttachmentStore } from "../../stores/attachmentStore";
import { useDraftStore } from "../../stores/draftStore";
import { useSentStore } from "../../stores/sentStore";
import { api } from "../../transport/apiClient";
import { Composer } from "./Composer";

interface Pending {
  name: string;
  resolve: () => void;
  reject: (message: string) => void;
}
const mocks = vi.hoisted(() => ({ submit: vi.fn() }));
const upload = vi.spyOn(api, "uploadFile");
vi.mock("../../hooks/useSessionActions", () => ({
  useSubmitInstruction: () => ({ mutate: mocks.submit, isPending: false }),
  useStopSession: () => ({}),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let uploads: Pending[];
let container: HTMLDivElement;
let root: Root;
const client = new QueryClient();
URL.createObjectURL = () => "blob:preview";
URL.revokeObjectURL = () => {};

beforeEach(() => {
  uploads = [];
  mocks.submit.mockReset();
  upload.mockReset().mockImplementation((_token, _session, file, signal) =>
    new Promise((resolve, reject) => {
      signal?.addEventListener("abort", () => reject(signal.reason));
      uploads.push({
        name: file.name,
        resolve: () => resolve({
          ok: true, filename: file.name, size: file.size,
          path: `uploads/${file.name}`,
          staged_file: { file_id: `id-${file.name}`, filename: file.name },
        }),
        reject: (message) => reject(new Error(message)),
      });
    }));
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(async () => {
  // Uploads share one queue: removing every file aborts what a test left running.
  const { bySession, remove } = useAttachmentStore.getState();
  await act(async () => Object.entries(bySession).forEach(([sid, items]) =>
    items.forEach((a) => remove(sid, a.id))));
  act(() => root.unmount());
  useDraftStore.setState({ bySession: {} });
  useAttachmentStore.setState({ bySession: {} });
  useSentStore.setState({ bySession: {} });
});

const render = (sessionId = "s", running = false) =>
  act(async () => root.render(
    <QueryClientProvider client={client}>
      <Composer sessionId={sessionId} running={running} />
    </QueryClientProvider>,
  ));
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
  expect(upload).toHaveBeenCalledOnce();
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

it("moves on to the next file when a stalled upload is removed", async () => {
  await render();
  await pick("stuck.png", "b.png");
  expect(uploads.map((u) => u.name)).toEqual(["stuck.png"]);
  await act(async () => button("Remove stuck.png").click());
  expect(uploads.map((u) => u.name)).toEqual(["stuck.png", "b.png"]);
});

it("sends files on their own, without any text", async () => {
  await render();
  await pick("a.png");
  await settle(0);
  await act(async () => button("Send").click());
  expect(mocks.submit.mock.calls[0][0].description).toBe("📎 File: `uploads/a.png`");
  expect(useSentStore.getState().bySession.s[0].attachments).toEqual([
    { name: "a.png", fileId: "id-a.png" },
  ]);
});

// Regression: the text came back after leaving the screen but the files did not, so
// the message went out without them.
it("keeps files and running uploads when the operator leaves the session and returns", async () => {
  await render("s");
  await pick("a.png", "b.png");
  await render("other");
  expect(container.querySelector('[aria-label="Attached files"]')).toBeNull();
  await settle(0);
  await settle(1);
  act(() => root.unmount());
  root = createRoot(container);
  await render("s");
  await act(async () => button("Send").click());
  const sent = mocks.submit.mock.calls[0][0].uploadAttachments as { path: string }[];
  expect(sent.map((a) => a.path)).toEqual(["uploads/a.png", "uploads/b.png"]);
});

it("restores uploaded files after a page reload and flags the one that was cut off", async () => {
  await render();
  await pick("a.png", "b.md");
  await settle(0);
  const saved = localStorage.getItem("ai-team-attachments")!;
  await settle(1); // let the "previous page" finish, then put its snapshot back
  localStorage.setItem("ai-team-attachments", saved);
  await act(async () => { await useAttachmentStore.persist.rehydrate(); });
  expect(button("Remove a.png")).not.toBeNull();
  expect(container.textContent).toContain("Upload interrupted");
  expect(button("Retry b.md")).toBeNull();
  expect(button("Send").disabled).toBe(true);
  await act(async () => button("Remove b.md").click());
  expect(button("Send").disabled).toBe(false);
});

it("attaches pasted images but leaves pasted text alone", async () => {
  await render();
  const paste = (types: string[]) => act(async () => {
    const event = Object.assign(new Event("paste", { bubbles: true, cancelable: true }), {
      clipboardData: { types, files: [new File(["x"], "image.png")] },
    });
    container.querySelector("textarea")!.dispatchEvent(event);
  });
  await paste(["text/plain", "Files"]);
  expect(upload).not.toHaveBeenCalled();
  await paste(["Files"]);
  expect(uploads.map((u) => u.name)).toEqual(["image.png"]);
  await settle(0);
});

it("caps the files of one message and says how many were left out", async () => {
  await render();
  await pick(...Array.from({ length: 12 }, (_, i) => `${i}.txt`));
  expect(container.querySelectorAll("li")).toHaveLength(10);
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("2 not added");
  expect(button("Attach files").disabled).toBe(true);
});
