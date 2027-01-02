import type { Session } from "../domain/models";

/** The project name: the last part of a POSIX or Windows path. */
export function projectName(path: string): string {
  return path.split(/[/\\]/).filter(Boolean).pop() || path;
}

/** The path with the user's home directory shown as "~". */
export function shortPath(path: string): string {
  return path.replace(/^(?:\/home\/[^/]+|\/Users\/[^/]+|[A-Za-z]:[\\/]Users[\\/][^\\/]+)(?=[\\/]|$)/, "~");
}

/** Names a stored model the catalog lacks and what runs instead, else null. */
export function replacedModelLabel(session: Pick<Session, "model" | "modelReplacement">): string | null {
  if (!session.model || !session.modelReplacement) return null;
  return `${session.model} (unknown, runs ${session.modelReplacement})`;
}

/** "codex · gpt-6", or only the model when its id already names the backend. */
export function modelLabel(
  session: Pick<Session, "backend" | "model" | "defaultModel" | "modelReplacement">,
): string {
  const replaced = replacedModelLabel(session);
  if (replaced) return `${session.backend} · ${replaced}`;
  const model = session.model ?? session.defaultModel;
  if (!model) return session.backend;
  const provider = model.split("/")[0];
  return session.backend.startsWith(provider) ? model : `${session.backend} · ${model}`;
}

/** Relative time label — "just now", "5m ago", "2h ago", "Jun 24". */
export function relativeTime(iso: string, now = Date.now()): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const sec = Math.floor((now - d.getTime()) / 1000);
  if (sec < 60) return "just now";
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ago`;
  const sameYear = d.getFullYear() === new Date(now).getFullYear();
  return d.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    ...(sameYear ? {} : { year: "numeric" }),
  });
}
