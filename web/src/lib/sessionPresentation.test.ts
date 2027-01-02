import { expect, it } from "vitest";
import { modelLabel, projectName, relativeTime, shortPath } from "./sessionPresentation";

it("names the project from POSIX and Windows paths", () => {
  expect(projectName("/home/me/dev/AI-team/")).toBe("AI-team");
  expect(projectName("C:\\Users\\me\\Projects\\ingest")).toBe("ingest");
  expect(projectName("/")).toBe("/");
});

it("shortens only the home directory", () => {
  expect(shortPath("/home/me/dev/AI-team")).toBe("~/dev/AI-team");
  expect(shortPath("/Users/me")).toBe("~");
  expect(shortPath("C:\\Users\\me\\Projects\\x")).toBe("~\\Projects\\x");
  expect(shortPath("/homes/me/x")).toBe("/homes/me/x");
  expect(shortPath("/srv/app")).toBe("/srv/app");
});

it("shows the backend once", () => {
  const label = (backend: string, model: string | null, defaultModel: string | null = null) =>
    modelLabel({ backend, model, defaultModel });
  expect(label("codex", "gpt-6")).toBe("codex · gpt-6");
  expect(label("claude", null, "opus")).toBe("claude · opus");
  expect(label("opencode-server", "opencode/big-pickle")).toBe("opencode/big-pickle");
  expect(label("codex", null)).toBe("codex");
});

it("names a stored model that is replaced", () => {
  const replaced = { backend: "claude", model: "claude-sonnet-5-6", defaultModel: "sonnet", modelReplacement: "sonnet" };
  expect(modelLabel(replaced)).toBe("claude · claude-sonnet-5-6 (unknown, runs sonnet)");
  expect(modelLabel({ ...replaced, model: "opus", modelReplacement: null })).toBe("claude · opus");
});

it("adds the year only to another year's date", () => {
  const now = new Date("2026-12-29T12:00:00").getTime();
  expect(relativeTime("2026-12-29T11:55:00", now)).toBe("5m ago");
  expect(relativeTime("2026-06-24T12:00:00", now)).not.toContain("2026");
  expect(relativeTime("2025-06-24T12:00:00", now)).toContain("2025");
  expect(relativeTime("not a date", now)).toBe("");
});
