import { useId, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import {
  Box,
  Briefcase,
  ChevronDown,
  Clock,
  Code2,
  Cpu,
  FileText,
  Folder,
  GitFork,
  Pencil,
  Pin,
} from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import type { Session } from "../../domain/models";
import type { SessionAffiliation } from "../../domain/work";
import { reasonSublabel, SessionStatusChip } from "../ui/StatusChip";
import { api } from "../../transport/apiClient";
import { useAuthStore } from "../../stores/authStore";
import { useAttachmentStore } from "../../stores/attachmentStore";
import { useDraftStore } from "../../stores/draftStore";
import { isClosedCaseStatus, roleLabel } from "../../lib/workPresentation";
import { modelLabel, projectName, relativeTime, replacedModelLabel, shortPath } from "../../lib/sessionPresentation";
import { cn } from "../../lib/cn";

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-ink-muted">{label}</dt>
      <dd className="min-w-0 break-words text-ink-soft [overflow-wrap:anywhere]">{children}</dd>
    </>
  );
}

/**
 * One session. The title link is stretched over the whole card, so the card is a
 * single navigation target while the pin and details buttons stay separate controls.
 */
export function SessionRow({
  session,
  affiliation,
  onKeep,
  showStatus = true,
}: {
  session: Session;
  /** Authoritative case membership from the Work read model; undefined ⇒ shown
   *  as standalone (no chip). Never inferred client-side. */
  affiliation?: SessionAffiliation;
  /** Open the keep sheet for this session. */
  onKeep: (session: Session) => void;
  /** Off where the section header already states the status. */
  showStatus?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const closed = session.lifecycle === "closed";
  const running = !closed && session.opState === "running";
  const project = projectName(session.workspace.path);
  const title = session.navigation?.title ?? project;
  const summary =
    session.navigation?.summary ??
    (session.navigation ? "Original request unavailable" : session.lastSummary || "No activity yet");
  const age = relativeTime(session.updatedAt);
  const model = modelLabel(session);
  const files = session.lastFilesModified.length;
  const fileLabel = `${files} ${files === 1 ? "file" : "files"}`;
  // "Running" already says that work is in flight.
  const reason =
    closed || (running && session.reason?.kind === "work_in_flight")
      ? null
      : reasonSublabel(session.reason);

  const qc = useQueryClient();
  const token = useAuthStore((s) => s.token);
  // An unsent instruction still sitting in this session's composer. Surfaced in
  // the overview (Telegram-style) so you know there's text waiting before you
  // open it — the whole point of persisting the draft.
  const draftText = useDraftStore((s) => s.bySession[session.id]);
  const draftFiles = useAttachmentStore((s) => s.bySession[session.id]?.length ?? 0);
  const draft =
    draftText || (draftFiles > 0 ? `${draftFiles} attached ${draftFiles === 1 ? "file" : "files"}` : "");

  // Warm the conversation before navigation so the detail screen renders the
  // chat immediately instead of flashing a spinner. Fires on pointerdown (before
  // the click that navigates); matches the useSessionMessages query key exactly.
  const prefetch = () => {
    if (!token) return;
    qc.prefetchQuery({
      queryKey: ["session-messages", session.id],
      queryFn: () => api.sessionMessages(token, session.id),
    });
  };

  return (
    <article
      className={cn(
        "card-elev relative flex h-full min-w-0 flex-col overflow-hidden rounded-2xl px-4 pb-1 pt-3 transition-transform",
        "has-[a:active]:scale-[0.99] has-[a:focus-visible]:outline-2 has-[a:focus-visible]:outline-accent",
      )}
    >
      {running && <span aria-hidden className="absolute inset-y-0 left-0 w-1 bg-running" />}

      <div className="flex items-start gap-2">
        <h3
          className={cn(
            "min-w-0 flex-1 text-[15px] font-semibold leading-5 tracking-tight [overflow-wrap:anywhere]",
            closed ? "text-ink-soft" : "text-ink",
          )}
        >
          <Link
            to={`/sessions/${session.id}`}
            onPointerDown={prefetch}
            className="line-clamp-2 outline-none! after:absolute after:inset-0 max-[360px]:line-clamp-3"
          >
            {title}
          </Link>
        </h3>
        {showStatus && (
          <span className="-mt-0.5 shrink-0">
            <SessionStatusChip state={session.opState} closed={closed} showReason={false} />
          </span>
        )}
        <button
          type="button"
          onClick={() => onKeep(session)}
          className={cn(
            "relative z-10 -mb-3 -mr-3 -mt-3 flex size-11 shrink-0 items-center justify-center rounded-full transition-colors",
            session.keepPinned ? "text-accent" : "text-ink-muted hover:text-ink",
          )}
          aria-label={session.keepPinned ? "Edit keep note" : "Keep session"}
          aria-pressed={session.keepPinned}
          title={session.keepPinned ? "Edit keep note" : "Keep session"}
        >
          <Pin className={cn("size-4", session.keepPinned && "fill-current")} />
        </button>
      </div>

      <p className="mt-0.5 line-clamp-2 text-[13px] leading-[18px] text-ink-soft [overflow-wrap:anywhere]">
        {summary}
      </p>

      {/* Present only when it says something: reason, draft, note, Case, lineage. */}
      {reason && <p className="mt-1.5 truncate text-[12px] text-warn">{reason}</p>}
      {draft && (
        <p className="mt-1.5 flex min-w-0 items-center gap-1 text-[12px] text-ink-soft">
          <Pencil className="size-3 shrink-0 text-accent" />
          <span className="shrink-0 font-medium text-accent">Draft:</span>
          <span className="truncate">{draft}</span>
        </p>
      )}
      {session.keepPinned && session.keepNote && (
        <p className="mt-1.5 flex min-w-0 items-center gap-1 text-[12px] text-accent">
          <Pin className="size-3 shrink-0 fill-current" />
          <span className="truncate">{session.keepNote}</span>
        </p>
      )}
      {affiliation && (
        <p
          className={cn(
            "mt-1.5 flex min-w-0 items-center gap-1 text-[12px]",
            isClosedCaseStatus(affiliation.caseStatus) ? "text-ink-muted" : "text-accent",
          )}
        >
          <Briefcase className="size-3 shrink-0" />
          <span className="shrink-0 font-medium">{roleLabel(affiliation.role)}</span>
          <span className="truncate">· {affiliation.caseTitle}</span>
        </p>
      )}

      <div className="mt-2 flex min-w-0 items-center gap-1.5 text-[12px]">
        <Folder className="size-3.5 shrink-0 text-accent" />
        <span className="max-w-[55%] shrink-0 truncate font-medium text-ink">{project}</span>
        <Code2 className="ml-1 size-3.5 shrink-0 text-ink-muted" />
        {/* Truncate at the start: the end of a path identifies it. */}
        <span dir="rtl" className="min-w-0 truncate text-left text-ink-muted">
          <bdi dir="ltr">{shortPath(session.workspace.path)}</bdi>
        </span>
        {session.continuedFrom && (
          <span className="ml-auto inline-flex shrink-0 items-center gap-1 pl-1 text-ink-muted">
            <GitFork className="size-3" />
            Forked
          </span>
        )}
      </div>

      <div className="mt-auto pt-2">
        {/* One line when it fits. Long ids push activity to a second line before
            they are cut, so the node and the model stay recognizable. */}
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 border-t border-hairline/70 text-[12px] text-ink-muted">
          <span className="flex min-w-0 max-w-full items-center gap-3 py-2">
            <span className="inline-flex min-w-0 max-w-[50%] shrink-0 items-center gap-1">
              <Cpu className="size-3.5 shrink-0" />
              <span className="truncate">
                <span className="max-[440px]:sr-only">node: </span>
                {session.workspace.targetId || "unassigned"}
              </span>
            </span>
            <span className="inline-flex min-w-0 items-center gap-1">
              <Box className="size-3.5 shrink-0" />
              <span className="truncate">
                <span className="max-[440px]:sr-only">model: </span>
                {model}
              </span>
            </span>
          </span>
          <span className="ml-auto flex shrink-0 items-center gap-3">
            {files > 0 && (
              <span className="inline-flex shrink-0 items-center gap-1">
                <FileText className="size-3.5" />
                {files}
                <span className="max-[440px]:sr-only">{files === 1 ? "file" : "files"}</span>
              </span>
            )}
            {age && (
              <span className="inline-flex shrink-0 items-center gap-1">
                <Clock className="size-3.5" />
                {age}
              </span>
            )}
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              aria-expanded={expanded}
              aria-controls={detailsId}
              aria-label="Session details"
              className="relative z-10 -ml-3 -mr-3 flex h-9 w-11 shrink-0 items-center justify-center rounded-full hover:text-ink"
            >
              <ChevronDown className={cn("size-4 transition-transform", expanded && "rotate-180")} />
            </button>
          </span>
        </div>
        {/* Above the stretched link, so the full values can be selected and copied. */}
        <dl
          id={detailsId}
          hidden={!expanded}
          className={cn(
            "relative z-10 grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 pb-3 pt-1 text-[12px]",
            expanded && "grid",
          )}
        >
          <Detail label="Title">{title}</Detail>
          <Detail label="Path">{session.workspace.path}</Detail>
          <Detail label="Node">{session.workspace.targetId || "unassigned"}</Detail>
          <Detail label="Backend">{session.backend}</Detail>
          <Detail label="Model">{replacedModelLabel(session) ?? session.model ?? (session.defaultModel ? `${session.defaultModel} (default)` : "backend default")}</Detail>
          <Detail label="Activity">{new Date(session.updatedAt).toLocaleString()}</Detail>
          {files > 0 && <Detail label="Changed">{fileLabel}</Detail>}
          {affiliation && <Detail label="Case">{affiliation.caseTitle}</Detail>}
          {session.continuedFrom && (
            <Detail label="Forked from">
              <Link className="text-accent underline" to={`/sessions/${session.continuedFrom}`}>
                {session.continuedFrom}
              </Link>
            </Detail>
          )}
          <Detail label="Session">{session.id}</Detail>
        </dl>
      </div>
    </article>
  );
}
