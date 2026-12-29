import { expect, it } from "vitest";
import type { Session } from "../domain/models";
import { patchSession } from "./sessionCache";

const session = (id: string) => ({ id, keepPinned: false }) as Session;

it("patches a session in every cached shape and leaves others alone", () => {
  const change = { keepPinned: true };
  expect(patchSession([session("a"), session("b")], "a", change)).toEqual([
    { id: "a", keepPinned: true },
    { id: "b", keepPinned: false },
  ]);
  expect(patchSession(session("a"), "a", change)).toEqual({ id: "a", keepPinned: true });
  const search = {
    pageParams: [null],
    pages: [{ total: 2, hits: [
      { session: session("a"), section: "idle" },
      { session: session("b"), section: "closed" },
    ] }],
  };
  expect(patchSession(search as never, "a", change)).toMatchObject({
    pages: [{ total: 2, hits: [
      { session: { id: "a", keepPinned: true }, section: "idle" },
      { session: { id: "b", keepPinned: false }, section: "closed" },
    ] }],
  });
  expect(patchSession(undefined, "a", change)).toBeUndefined();
});
