import { test, expect, type Page } from "@playwright/test";

// Offline browser coverage only: every API request is intercepted. No agent or
// paid-provider endpoint is contacted, and fixtures never ship in the UI.
test.use({ baseURL: "http://127.0.0.1:5187", viewport: { width: 390, height: 844 } });

type Upload = { name: string; bytes: Buffer };
interface Gateway {
  uploads: Map<string, Upload>;
  turns: Record<string, unknown>[];
  sent: { description: string; upload_attachments: { staged_file: { file_id: string } }[] | null }[];
  failNext: boolean;
}

async function gateway(page: Page): Promise<Gateway> {
  const state: Gateway = { uploads: new Map(), turns: [], sent: [], failNext: false };
  await page.addInitScript(() => localStorage.setItem("ai_team_dash_token", "offline-browser-fixture"));
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const reply = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/api/events/stream") return route.fulfill({ status: 200, contentType: "text/event-stream", body: ": fixture\n\n" });
    if (path.endsWith("/upload")) {
      if (state.failNext) {
        state.failNext = false;
        return reply({ detail: { ok: false, reason: "file_too_large", detail: "Over the 20 MB limit" } }, 413);
      }
      const raw = request.postDataBuffer()!;
      const name = /filename="([^"]+)"/.exec(raw.toString("latin1"))![1];
      const start = raw.indexOf("\r\n\r\n") + 4;
      const fileId = `file${state.uploads.size + 1}`;
      state.uploads.set(fileId, { name, bytes: raw.subarray(start, raw.lastIndexOf("\r\n--")) });
      return reply({ ok: true, filename: name, size: 1, path: `uploads/${name}`, delivery: "pending_instruction", staged_file: { file_id: fileId, filename: name } });
    }
    if (path.startsWith("/api/uploads/")) {
      const file = state.uploads.get(path.split("/").pop()!);
      if (!file) return reply({ detail: { ok: false, reason: "upload_not_found" } }, 404);
      return route.fulfill({ status: 200, contentType: "application/octet-stream", body: file.bytes });
    }
    if (path === "/api/instructions") {
      const body = request.postDataJSON();
      state.sent.push(body);
      const taskId = `task${state.sent.length}`;
      state.turns.push({
        task_id: taskId, timestamp: "2026-12-28T12:00:00Z", success: true, status: "completed",
        instruction: body.description, result: "Got it.", file_count: 0, usage: null,
        attachments: body.upload_attachments?.map((a: { staged_file: unknown }) => a.staged_file),
      });
      return reply({ ok: true, task_id: taskId, session: null });
    }
    if (path.endsWith("/messages")) return reply({ messages: state.turns });
    const session = {
      session_id: "s1", backend: "claude", repo_path: "/workspace/app", status: "awaiting_input", machine_id: "node",
      created_at: "2026-12-28T11:00:00Z", updated_at: "2026-12-28T12:00:00Z",
    };
    if (path === "/api/sessions") return reply({ sessions: [session] });
    if (path === "/api/sessions/s1") return reply({ session });
    return reply({ ok: true, events: [], alerts: [], sessions: [], nodes: [], turns: [], jobs: [], approvals: [], affiliations: [] });
  });
  return state;
}

/** A recognisable phone screenshot. */
async function picture(page: Page, name: string, color: string) {
  const canvas = await page.context().newPage();
  await canvas.setViewportSize({ width: 360, height: 800 });
  await canvas.setContent(`<body style="margin:0;background:${color};color:#fff;font:700 64px sans-serif;display:grid;place-items:center">${name}</body>`);
  const buffer = await canvas.screenshot();
  await canvas.close();
  return { name: `${name}.png`, mimeType: "image/png", buffer };
}
const doc = (name: string) => ({ name, mimeType: "application/octet-stream", buffer: Buffer.from("content") });
const composerImages = (page: Page) => page.getByRole("list", { name: "Attached files" }).getByRole("img");

/** True once the browser has actually decoded the picture. */
const drawn = (page: Page, selector: string) =>
  expect.poll(() => page.locator(selector).evaluateAll((imgs) =>
    imgs.length > 0 && imgs.every((img) => (img as HTMLImageElement).naturalWidth > 0))).toBe(true);

test("files survive a reload, go out with the message and stay visible in the chat", async ({ page }) => {
  const api = await gateway(page);
  await page.goto("/sessions/s1");
  await page.getByLabel("Instruction text").fill("Compare these screens");
  await page.locator('input[type="file"]').setInputFiles([
    await picture(page, "one", "#0ea5e9"), await picture(page, "two", "#f97316"),
    await picture(page, "three", "#22c55e"), doc("Quarterly report final version.pdf"), doc("data.csv"),
  ]);
  await expect(page.getByLabel("Uploading")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Send" })).toBeEnabled();
  await page.screenshot({ path: "/tmp/attach-1-composer.png" });

  // What a phone does when it discards the page behind another app.
  await page.reload();
  await expect(page.getByLabel("Instruction text")).toHaveValue("Compare these screens");
  await expect(composerImages(page)).toHaveCount(3);
  await drawn(page, '[aria-label="Attached files"] img');
  await page.screenshot({ path: "/tmp/attach-2-after-reload.png" });

  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByText("Got it.")).toBeVisible();
  expect(api.sent[0].upload_attachments).toHaveLength(5);
  await expect(page.getByRole("list", { name: "Attached files" })).toHaveCount(0);
  await expect(page.getByText("📎 File")).toHaveCount(0);
  await drawn(page, '[role="feed"] img');
  await page.screenshot({ path: "/tmp/attach-3-sent.png" });

  await page.reload();
  await drawn(page, '[role="feed"] img');
  await page.getByRole("button", { name: "Open two.png" }).click();
  await expect(page.getByRole("dialog")).toContainText("2 / 3");
  await drawn(page, '[role="dialog"] img');
  await page.screenshot({ path: "/tmp/attach-4-viewer.png" });
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("dialog")).toContainText("three.png");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);

  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download data.csv" }).click();
  expect((await download).suggestedFilename()).toBe("data.csv");
});

test("one picture and no text; a failed file says why; an expired one degrades", async ({ page }) => {
  const api = await gateway(page);
  await page.goto("/sessions/s1");
  const input = page.locator('input[type="file"]');
  api.failNext = true;
  await input.setInputFiles([await picture(page, "big", "#a855f7"), doc("notes.md")]);
  await expect(page.getByText("Over the 20 MB limit")).toBeVisible();
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  await page.screenshot({ path: "/tmp/attach-5-failed.png" });
  await page.getByRole("button", { name: "Retry big.png" }).click();
  await page.getByRole("button", { name: "Remove notes.md" }).click();
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByRole("button", { name: "Open big.png" })).toBeVisible();
  await page.screenshot({ path: "/tmp/attach-6-single.png" });

  api.uploads.clear();
  await page.reload();
  await expect(page.getByRole("button", { name: "big.png is no longer available" })).toBeVisible();
  await page.screenshot({ path: "/tmp/attach-7-expired.png" });
});

for (const width of [320, 390, 1280]) {
  test(`ten files fit at ${width}px, and dropping files attaches them`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    await gateway(page);
    await page.goto("/sessions/s1");
    await page.locator('input[type="file"]').setInputFiles([
      ...(await Promise.all(["a", "b", "c", "d"].map((n) => picture(page, n, "#334155")))),
      ...["a.zip", "b.ts", "c.xlsx", "d.mp4", "a-very-long-file-name-that-never-ends-".repeat(4) + ".pdf"].map(doc),
    ]);
    await expect(page.getByLabel(/Uploading|Loading/)).toHaveCount(0);
    const transfer = await page.evaluateHandle(() => {
      const data = new DataTransfer();
      data.items.add(new File(["x"], "dropped.bin"));
      return data;
    });
    await page.dispatchEvent("body", "dragover", { dataTransfer: transfer });
    await expect(page.getByText("Drop files to attach them")).toBeVisible();
    await page.dispatchEvent("body", "drop", { dataTransfer: transfer });
    await expect(page.getByRole("button", { name: "Remove dropped.bin" })).toBeAttached();
    await expect(page.getByRole("button", { name: "Attach files" })).toBeDisabled();
    await page.getByRole("button", { name: "Send" }).click();
    await expect(page.getByText("Got it.")).toBeVisible();
    await drawn(page, '[role="feed"] img');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    const feed = await page.getByRole("feed").evaluate((el) => [el.scrollWidth, el.clientWidth]);
    expect(feed[0]).toBeLessThanOrEqual(feed[1]);
    await page.screenshot({ path: `/tmp/attach-8-${width}.png` });
  });
}
