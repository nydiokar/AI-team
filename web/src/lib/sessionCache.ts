/**
 * The shapes cached under the ["sessions", …] key prefix: plain lists, search pages and
 * single sessions. Code that reads or patches "every cached copy of a session" goes
 * through here, so a new shape cannot be missed in one place.
 */
import type { InfiniteData, QueryClient } from "@tanstack/react-query";
import type { Session } from "../domain/models";
import type { RawSessionSearchResponse, SessionSection } from "../transport/rawApi";

export interface SessionHit {
  session: Session;
  section: SessionSection;
}

export type SessionSearchPage = Omit<RawSessionSearchResponse, "sessions"> & {
  hits: SessionHit[];
  /** The searched text. It can differ from the field while new results load. */
  query: string;
};

type CachedSessions = Session[] | Session | InfiniteData<SessionSearchPage>;

function sessionsIn(data: CachedSessions): Session[] {
  if (Array.isArray(data)) return data;
  if ("pages" in data) return data.pages.flatMap((page) => page.hits.map((hit) => hit.session));
  return [data];
}

/** The newest cached copy of a session, whichever query loaded it. */
export function cachedSession(client: QueryClient, id: string): Session | undefined {
  let newest: Session | undefined;
  for (const [, data] of client.getQueriesData<CachedSessions>({ queryKey: ["sessions"] })) {
    if (!data) continue;
    const found = sessionsIn(data).find((session) => session.id === id);
    if (found && (!newest || found.updatedAt > newest.updatedAt)) newest = found;
  }
  return newest;
}

/** Apply a change to one session in any cached shape. Order and sections stay as loaded. */
export function patchSession(
  data: CachedSessions | undefined,
  id: string,
  change: Partial<Session>,
): CachedSessions | undefined {
  if (!data) return data;
  const patch = (session: Session) => (session.id === id ? { ...session, ...change } : session);
  if (Array.isArray(data)) return data.map(patch);
  if ("pages" in data) {
    return {
      ...data,
      pages: data.pages.map((page) => ({
        ...page,
        hits: page.hits.map((hit) => ({ ...hit, session: patch(hit.session) })),
      })),
    };
  }
  return patch(data);
}
