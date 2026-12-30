import { describe, it, expect } from "vitest";
import { dedupeRawEvents } from "./eventDedupe";
import type { RawEvent } from "./rawApi";

const at = (n: number): string => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
const heartbeat = (n: number): RawEvent => ({ event: "node_heartbeat", timestamp: at(n) });

describe("eventDedupe — bounded identity retention", () => {
  it("does not keep a key for every ignored event", () => {
    const seen = new Set<string>();
    for (let n = 0; n < 10_000; n++) dedupeRawEvents([heartbeat(n)], seen);
    expect(seen.size).toBeLessThanOrEqual(1000);
  });

  it("still drops the replayed tail after many ignored events", () => {
    const seen = new Set<string>();
    const all = Array.from({ length: 10_000 }, (_, n) => heartbeat(n));
    dedupeRawEvents(all, seen);
    // The server replays at most its last 100 events on a cold reconnect.
    expect(dedupeRawEvents(all.slice(-100), seen)).toEqual([]);
  });
});
