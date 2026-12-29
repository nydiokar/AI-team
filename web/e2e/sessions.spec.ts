import { test, expect, type Page } from "@playwright/test";

// Offline browser coverage only: every API request is intercepted. No agent or
// paid-provider endpoint is contacted, and fixtures never ship in the UI.
test.use({ baseURL: "http://127.0.0.1:5187" });

const base = {
  backend: "claude", machine_id: "workstation", model: "opus", default_model: null, keep_pinned: false, keep_note: "",
  last_files_modified: [], last_summary: "", updated_at: "2026-12-06T12:00:00Z", repo_path: "/home/me/dev/storefront",
};
const nav = (title: string, summary: string) => ({ title, summary, manual: false, editable: true });
// The worst real shapes: a 60-character title, a 160-character summary, an 80-character
// Windows path, long node and model ids, and one unbroken word.
const SESSIONS = [
  { ...base, session_id: "run", section: "active", status: "paused_pinned_node_offline", last_files_modified: ["a.ts", "b.ts"],
    navigation_metadata: nav("Checkout validation", "Confirm that an empty basket cannot reach payment.") },
  { ...base, session_id: "long", section: "waiting", status: "awaiting_input", backend: "opencode-server",
    model: "opencode/north-mini-code-free-preview-2026-12", machine_id: "Workshop-codex-20261122-canary",
    repo_path: "C:\\Users\\Workshop\\Projects\\inventory_ingest\\.claude\\worktrees\\ledger-timing-salvage",
    last_files_modified: Array.from({ length: 128 }, (_, i) => `f${i}`), continued_from: "run",
    reason: { kind: "open_case_idle", confidence: "high" },
    navigation_metadata: nav("Autonomous inventory reconciliation and nightly ledger audit",
      "Reconcile the warehouse ledger with supplier invoices, explain every difference, and prepare the corrected import for review before the nightly job starts again.") },
  { ...base, session_id: "word", section: "waiting", status: "error", backend: "codex", model: "gpt-6.2-sol",
    navigation_metadata: nav("Supercalifragilisticexpialidocious_configuration_loader_test", "x".repeat(160)) },
  { ...base, session_id: "kept", section: "kept", status: "closed", keep_pinned: true, keep_note: "Reference for the retry policy",
    navigation_metadata: nav("Payment retry policy", "Compare retry strategies for failed card payments.") },
  { ...base, session_id: "closed", section: "closed", status: "closed", machine_id: "laptop",
    navigation_metadata: nav("Supplier import cleanup", "Remove duplicate suppliers from the import.") },
];
const COUNTS = { active: 1, waiting: 2, kept: 1, idle: 0, closed: 2286 };

async function gateway(page: Page) {
  await page.addInitScript(() => localStorage.setItem("ai_team_dash_token", "offline-browser-fixture"));
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const reply = (body: unknown) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    if (url.pathname === "/api/events/stream") return route.fulfill({ status: 200, contentType: "text/event-stream", body: ": fixture\n\n" });
    if (url.pathname === "/api/sessions/search") {
      const status = url.searchParams.getAll("status");
      const q = url.searchParams.get("q")?.toLowerCase();
      const found = SESSIONS.filter((s) =>
        (!status.length || status.includes(s.section)) &&
        (!q || JSON.stringify(s.navigation_metadata).toLowerCase().includes(q)));
      return reply({
        sessions: found, total: q || status.length ? found.length : 2290, next_cursor: null, indexing: 0,
        counts: { all: 2290, ...COUNTS, closed: 2287 }, section_counts: COUNTS,
        projects: [{ name: "storefront", count: 1530 }, { name: "ledger-timing-salvage", count: 1 }],
        backends: [{ name: "claude", count: 1833 }, { name: "opencode-server", count: 88 }],
      });
    }
    if (url.pathname.startsWith("/api/sessions/") && !url.pathname.slice(14).includes("/")) {
      return reply({ session: SESSIONS.find((s) => s.session_id === url.pathname.split("/").pop()) });
    }
    return reply({ ok: true, events: [], alerts: [], sessions: [], nodes: [], turns: [], jobs: [], approvals: [],
      messages: [], items: [], affiliations: [{ session_id: "long", flow_run_id: "case-1", role: "worker", case_status: "open",
        case_title: "Reconcile every supplier ledger before the end-of-year stock audit begins" }] });
  });
  await page.goto("/sessions");
  await expect(page.getByRole("article")).toHaveCount(SESSIONS.length);
}

for (const [name, width, height] of [["narrow", 320, 700], ["mobile", 390, 844], ["mock", 431, 912], ["desktop", 1440, 900]] as const) {
  test(`cards stay readable without overflow (${name})`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await gateway(page);
    await page.getByRole("button", { name: "Session details" }).nth(1).click();
    await page.getByRole("button", { name: "Project and backend filters" }).click();

    const problems = await page.evaluate(() => {
      const found: string[] = [];
      const main = document.querySelector("main")!;
      if (main.scrollWidth > main.clientWidth) found.push(`page scrolls sideways by ${main.scrollWidth - main.clientWidth}`);
      const box = (e: Element) => e.getBoundingClientRect();
      const apart = (a: DOMRect, b: DOMRect) =>
        a.right <= b.left + 0.5 || b.right <= a.left + 0.5 || a.bottom <= b.top + 0.5 || b.bottom <= a.top + 0.5;
      for (const card of document.querySelectorAll("article")) {
        const title = card.querySelector("h3")!;
        const id = title.textContent!;
        const outer = box(card);
        for (const child of card.querySelectorAll("h3, p, button, dl, svg")) {
          const inner = box(child);
          if (inner.width && (inner.left < outer.left - 0.5 || inner.right > outer.right + 0.5)) found.push(`${id}: ${child.tagName} leaves the card`);
        }
        const pin = card.querySelector("button[aria-pressed]")!;
        if (box(pin).width < 44 || box(pin).height < 44) found.push(`${id}: pin target is too small`);
        const status = title.nextElementSibling!;
        if (!apart(box(title), box(status)) || !apart(box(title), box(pin))) found.push(`${id}: title overlaps a control`);
        // A title keeps at least a third of the card, whatever the metadata is.
        if (box(title).width < outer.width / 3) found.push(`${id}: title is squeezed to ${box(title).width}`);
        const project = card.querySelector(".text-accent + .font-medium.text-ink")!;
        if (box(project).width < 40) found.push(`${id}: project is hidden`);
        for (const icon of ["cpu", "box"]) {
          const value = card.querySelector(`.lucide-${icon} + span`)!;
          if (box(value).width < Math.min(60, value.scrollWidth)) found.push(`${id}: ${icon} value is squeezed to ${box(value).width}`);
        }
      }
      return found;
    });
    expect(problems).toEqual([]);
    if (process.env.SESSIONS_SHOTS) await page.screenshot({ path: `${process.env.SESSIONS_SHOTS}/after-${name}.png` });
  });
}

test("the card opens the session while its controls stay on the page", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await gateway(page);
  const card = page.getByRole("article").first();
  await card.getByRole("button", { name: "Keep session" }).click();
  await expect(page.getByPlaceholder(/reference implementation/)).toBeFocused();
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await card.getByRole("button", { name: "Session details" }).click();
  await expect(card.getByText("/home/me/dev/storefront", { exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/sessions$/);
  // The summary is not a link itself: the whole card is the target.
  await card.getByText("Confirm that an empty basket").click({ force: true });
  await expect(page).toHaveURL(/\/sessions\/run$/);
});

test("search and filters survive opening a result and going back", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await gateway(page);
  await page.getByRole("button", { name: /^Kept/ }).click();
  await page.getByRole("textbox", { name: "Search all sessions" }).fill("retry");
  await expect(page.getByRole("heading", { name: "Results" })).toBeVisible();
  await expect(page.getByRole("article")).toHaveCount(1);
  await page.getByRole("link", { name: "Payment retry policy" }).click();
  await expect(page).toHaveURL(/\/sessions\/kept$/);
  await page.goBack();
  await expect(page.getByRole("textbox", { name: "Search all sessions" })).toHaveValue("retry");
  await expect(page.getByRole("button", { name: /^Kept/ })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("article")).toHaveCount(1);
});
