import { useState } from "react";
import {
  CircleDot,
  Circle,
  ShieldQuestion,
  FileCode2,
  CheckCircle2,
  AlertCircle,
  Info,
  Loader2,
  Coins,
  Copy,
  Check,
} from "lucide-react";
import type { TimelineItem, TokenUsage, MessageDelivery } from "../../fixtures/timeline";
import type { ApprovalRequest, SentFile } from "../../domain/models";
import { splitAttachments } from "../../lib/attachments";
import { TaskStatusChip } from "../ui/StatusChip";
import { Button } from "../ui/Button";
import { cn } from "../../lib/cn";
import { useResolveApproval } from "../../hooks/useSessionActions";
import { MessageAttachments } from "./MessageAttachments";
import { RichText } from "./RichText";
import { copyTextToClipboard } from "../../lib/clipboard";

/** DOM id for a user message bubble — shared with SessionDetailScreen so the
 *  "jump to message" controls can scroll straight to it. */
export function userAnchorId(messageId: string): string {
  return `user-msg-${messageId}`;
}

/** [Session-fork] Message multi-select wiring. When `active`, bubbles show a
 *  leading checkbox and a tap toggles selection. Select mode is entered
 *  DELIBERATELY from the session ⋮ menu ("Fork from messages"), never from a
 *  long-press — so the native OS text-selection gesture is never intercepted.
 *  Absent ⇒ the timeline is read-only as before. */
export interface MessageSelection {
  active: boolean;
  selectedIds: Set<string>;
  onToggle: (messageId: string) => void;
}

/** "3:41 PM", or "Mar 5, 3:41 PM" when `at` isn't today — bubbles from an
 *  earlier day in the same session keep their date visible. */
function timeLabel(at: string): string {
  if (!at) return "";
  const d = new Date(at);
  if (Number.isNaN(d.getTime())) return at.slice(11, 16) || "";
  const time = d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === new Date().toDateString()) return time;
  const date = d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return `${date}, ${time}`;
}

const NOTICE_ICON = {
  info: Info,
  success: CheckCircle2,
  warning: AlertCircle,
  error: AlertCircle,
};
const NOTICE_TONE: Record<string, string> = {
  info: "text-ink-muted",
  success: "text-ok",
  warning: "text-warn",
  error: "text-bad",
};
const RISK_TONE: Record<string, string> = {
  low: "text-ink-soft",
  medium: "text-warn",
  high: "text-bad",
};

function ApprovalCard({ approval, at }: { approval: ApprovalRequest; at: string }) {
  const resolve = useResolveApproval();
  const decide = (decision: "approved" | "rejected") =>
    resolve.mutate({ approvalId: approval.id, decision });

  return (
    <div className="card-elev attention-glow mx-4 my-3 rounded-xl p-4">
      <div className="flex items-center gap-2">
        <ShieldQuestion className="size-4 text-warn" />
        <span className="text-[13px] font-semibold tracking-tight text-warn">
          Approval required
        </span>
        <span className="ml-auto text-[10px] text-ink-muted">{timeLabel(at)}</span>
      </div>
      <p className="mt-2.5 text-[14px] text-ink">{approval.action}</p>
      <div className="mt-2 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs">
        <span className={RISK_TONE[approval.risk]}>{approval.risk} risk</span>
        <span className="text-ink-muted">·</span>
        <span className="text-ink-muted">
          {approval.reversible ? "reversible" : "irreversible"}
        </span>
        {approval.stale && <span className="ml-auto text-warn">state may be stale</span>}
      </div>
      {resolve.isError && (
        <p className="mt-2 text-[11px] text-bad">
          Couldn't resolve: {String(resolve.error?.message ?? "unknown")}.
        </p>
      )}
      <div className="mt-3 flex gap-2">
        <Button
          size="sm"
          variant="outline"
          className="flex-1"
          disabled={resolve.isPending}
          onClick={() => decide("rejected")}
        >
          Reject
        </Button>
        <Button
          size="sm"
          className="flex-1"
          disabled={resolve.isPending}
          onClick={() => decide("approved")}
        >
          Approve
        </Button>
      </div>
    </div>
  );
}

function fmtTokens(n: number | undefined): string {
  if (n == null) return "0";
  if (n < 1000) return String(n);
  return `${(n / 1000).toFixed(n < 10000 ? 1 : 0)}k`;
}

/**
 * Subtle token-usage badge: a quiet count next to the timestamp; tap to reveal
 * the full input/cached/output breakdown. Hidden entirely when no usage.
 */
function TokenBadge({ usage }: { usage: TokenUsage }) {
  const [open, setOpen] = useState(false);
  const total = (usage.inputTokens ?? 0) + (usage.outputTokens ?? 0);
  if (total === 0) return null;
  return (
    <button
      onClick={() => setOpen((v) => !v)}
      className="inline-flex items-center gap-1 rounded-full px-1.5 py-0.5 text-[10px] text-ink-muted transition-colors hover:bg-surface-2 hover:text-ink-soft"
      aria-label="Token usage"
    >
      <Coins className="size-3 opacity-60" />
      {open ? (
        <span className="tabular-nums">
          in {fmtTokens(usage.inputTokens)}
          {usage.cachedInputTokens ? ` (cached ${fmtTokens(usage.cachedInputTokens)})` : ""} · out{" "}
          {fmtTokens(usage.outputTokens)}
          {usage.reasoningOutputTokens ? ` · reasoning ${fmtTokens(usage.reasoningOutputTokens)}` : ""}
        </span>
      ) : (
        <span className="tabular-nums">{fmtTokens(total)} tok</span>
      )}
    </button>
  );
}

/** Char threshold past which an agent reply is collapsed to a preview. Long
 *  replies (including salvaged context-overflow progress) never flood the thread;
 *  the full text is one tap away. */
const REPLY_COLLAPSE_CHARS = 1200;

/**
 * Agent reply text that collapses when long. Shows a preview + "Show full reply"
 * toggle. Short replies render as-is with no chrome. This is the in-chat
 * summary→full affordance: the whole message is always present client-side
 * (nothing is dropped), just visually collapsed until expanded.
 */
function ExpandableRichText({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > REPLY_COLLAPSE_CHARS;
  if (!long) return <RichText text={text} />;

  // Snap the preview to a paragraph/line boundary so it doesn't cut mid-sentence.
  const slice = text.slice(0, REPLY_COLLAPSE_CHARS);
  const cut = Math.max(slice.lastIndexOf("\n\n"), slice.lastIndexOf("\n"));
  const preview = cut > REPLY_COLLAPSE_CHARS / 2 ? slice.slice(0, cut) : slice;

  return (
    <div>
      <RichText text={open ? text : preview.trimEnd()} />
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="mt-2 text-[12px] font-medium text-accent hover:underline"
      >
        {open
          ? "Show less"
          : `Show full reply (${(text.length / 1000).toFixed(1)}k chars)`}
      </button>
    </div>
  );
}

/**
 * Grouped message bubble. When consecutive messages share a role we tighten
 * vertical spacing and suppress the role label on all but the first. The
 * timestamp only shows on the last bubble in a group (cleaner, less noise).
 *
 * Text is fully selectable — native OS selection + copy works with zero
 * interference. The copy-all action lives in the meta row (below the bubble,
 * same line as the timestamp) so it never overlaps the text content.
 * On desktop it fades in on hover; on touch it is always softly visible.
 */
/** Quiet per-message delivery indicator (sending → sent → failed). Deliberately
 *  subtle: one small line under the bubble so the operator is never left staring
 *  at a frozen screen wondering if their message was received. */
function DeliveryChip({ delivery }: { delivery: MessageDelivery }) {
  if (delivery === "sending") {
    return (
      <span className="flex items-center gap-1 text-[10px] text-ink-muted" aria-live="polite">
        <Loader2 className="size-2.5 animate-spin" />
        Sending…
      </span>
    );
  }
  if (delivery === "rejected") {
    return (
      <span className="flex items-center gap-1 text-[10px] text-bad" aria-live="polite">
        <AlertCircle className="size-2.5" />
        Not delivered
      </span>
    );
  }
  // acknowledged
  return (
    <span className="flex items-center gap-1 text-[10px] text-ink-muted" aria-live="polite">
      <Check className="size-2.5" />
      Sent
    </span>
  );
}

function MessageBubble({
  id,
  messageId,
  role,
  text: message,
  files = [],
  at,
  isFirst,
  isLast,
  usage,
  delivery,
  selection,
}: {
  id?: string;
  messageId: string;
  role: "user" | "assistant";
  text: string;
  files?: SentFile[];
  at: string;
  isFirst: boolean;
  isLast: boolean;
  usage?: TokenUsage | null;
  delivery?: MessageDelivery;
  selection?: MessageSelection;
}) {
  const mine = role === "user";
  // The agent reads its files as lines of the prompt; people see them as files.
  const text = files.length ? splitAttachments(message).text : message;
  const [copied, setCopied] = useState(false);

  const handleCopy = (e: React.MouseEvent) => {
    e.stopPropagation();
    void copyTextToClipboard(text || files.map((f) => f.name).join("\n"));
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  const selectMode = selection?.active ?? false;
  const isSelected = selection?.selectedIds.has(messageId) ?? false;

  // Select mode is entered deliberately from the ⋮ menu, so a bubble intercepts NO
  // press/long-press gesture — native OS text selection works untouched. In select
  // mode a plain tap toggles this message; outside it the bubble is inert.
  const onBubbleClick = () => {
    if (selectMode) selection?.onToggle(messageId);
  };

  return (
    // `group` scoped here so hover-reveal targets only this bubble's meta row.
    <div
      id={id}
      className={cn(
        "group flex flex-col px-4 scroll-mt-16",
        mine ? "items-end" : "items-start",
        isFirst ? "mt-3" : "mt-0.5",
      )}
    >
      {/* Role label — only on first in a group */}
      {isFirst && (
        <span
          className={cn(
            "mb-1 text-[11px] font-medium",
            mine ? "text-user-label" : "text-ink-muted",
          )}
        >
          {mine ? "You" : "Agent"}
        </span>
      )}

      {/* Bubble row — a leading select indicator appears in select mode. No
          absolute children inside the bubble, so text selection stays
          unobstructed from the first character to the last. */}
      <div
        className={cn(
          "flex max-w-[90%] items-center gap-2",
          mine && "flex-row-reverse",
          selectMode && "cursor-pointer",
        )}
        role={selectMode ? "checkbox" : undefined}
        tabIndex={selectMode ? 0 : undefined}
        aria-checked={selectMode ? isSelected : undefined}
        aria-label={selectMode ? `Select ${mine ? "your" : "agent"} message: ${(text || files.map((f) => f.name).join(", ")).slice(0, 120)}` : undefined}
        onClick={onBubbleClick}
        onKeyDown={(event) => {
          if (selectMode && (event.key === " " || event.key === "Enter")) {
            event.preventDefault();
            selection?.onToggle(messageId);
          }
        }}
      >
        {selectMode && (
          <span className="shrink-0" aria-hidden>
            {isSelected ? (
              <CheckCircle2 className="size-5 text-accent" />
            ) : (
              <Circle className="size-5 text-ink-muted" />
            )}
          </span>
        )}
        <div className={cn("flex min-w-0 flex-col gap-1.5", mine ? "items-end" : "items-start")}>
          {files.length > 0 && (
            // In select mode a tap picks the message instead of opening its file.
            <div className={cn("max-w-full", selectMode && "pointer-events-none", isSelected && "rounded-2xl ring-2 ring-accent/60")}>
              <MessageAttachments files={files} />
            </div>
          )}
          {(text || files.length === 0) && (
            <div
              className={cn(
                // min-w-0 lets this flex child shrink below its intrinsic content width
                // so long unbreakable runs (URLs, file paths, code lines) WRAP inside the
                // bubble instead of forcing it past max-w-[90%] and off-screen; overflow
                // clips any residual so a bubble can never exceed the viewport.
                "min-w-0 max-w-full overflow-hidden px-4 py-3 text-[15px] leading-relaxed",
                selectMode ? "select-none" : "select-text",
                isSelected && "ring-2 ring-accent/60",
                mine
                  ? cn(
                      "bg-user-bubble text-user-text border-r-[3px] border-r-user-border",
                      isFirst ? "rounded-2xl rounded-tr-md" : "rounded-2xl",
                    )
                  : cn(
                      "bg-surface-2 text-ink border-l-[3px] border-l-accent/50",
                      isFirst ? "rounded-2xl rounded-tl-md" : "rounded-2xl",
                    ),
              )}
            >
              {/* Agent output gets rich formatting; user message echoed verbatim.
                  Long agent replies collapse to a preview with an inline toggle. */}
              {mine ? (
                <p className="whitespace-pre-wrap break-words">{text}</p>
              ) : (
                <ExpandableRichText text={text} />
              )}
            </div>
          )}
        </div>
      </div>

      {/* Meta row — timestamp, token badge, and copy-all button live here,
          completely below the bubble so they never block text selection.
          The entire row is shown on the last bubble of a group only; the
          copy button is always part of this row (not the bubble itself). */}
      {isLast && (
        <div
          className={cn(
            "mt-1 flex items-center gap-1.5",
            mine ? "flex-row-reverse" : "flex-row",
          )}
        >
          {/* Copy-all: fades in on hover (pointer devices); softly visible on touch */}
          <button
            type="button"
            onClick={handleCopy}
            aria-label={copied ? "Copied!" : "Copy full message"}
            title={copied ? "Copied!" : "Copy full message"}
            className={cn(
              "flex items-center gap-1 rounded-full px-1.5 py-0.5",
              "text-[10px] transition-all duration-150",
              "border border-transparent",
              // Hover devices: invisible until the bubble group is hovered
              "opacity-0 group-hover:opacity-100 group-hover:border-hairline group-hover:bg-surface-2",
              // Touch-only devices: always softly visible
              "[@media(hover:none)]:opacity-40 [@media(hover:none)]:group-active:opacity-100",
              copied && "!opacity-100 border-hairline bg-surface-2 text-ok",
              !copied && "text-ink-muted hover:text-ink-soft",
            )}
          >
            {copied ? (
              <>
                <Check className="size-3" />
                <span>Copied</span>
              </>
            ) : (
              <>
                <Copy className="size-3" />
                <span>Copy all</span>
              </>
            )}
          </button>

          {/* Timestamp + token badge */}
          <span className="flex items-center gap-1.5 text-[10px] text-ink-muted">
            {at && timeLabel(at)}
            {usage && <TokenBadge usage={usage} />}
          </span>

          {/* Delivery status — a quiet, single-line reassurance for a just-sent
              message that the system received it (sending → sent → failed). Only
              present on optimistic user bubbles; transcript bubbles omit it. */}
          {mine && delivery && <DeliveryChip delivery={delivery} />}
        </div>
      )}
    </div>
  );
}

/** Stable identity for a timeline item, so React keeps DOM nodes pinned to the
 *  same message across 4s polls (index keys made bubbles shuffle/collapse). */
function keyFor(item: TimelineItem, i: number): string {
  switch (item.kind) {
    case "message":
      return `m:${item.message.id}`;
    case "approval":
      return `ap:${item.approval.id}`;
    case "task_state":
      return `ts:${item.taskId}`;
    case "notice":
      return `n:${item.notice.id}`;
    case "artifact":
      return `af:${item.artifact.id}`;
    default:
      return `i:${i}:${item.at}`;
  }
}

export function SessionTimeline({
  items,
  liveActivity,
  selection,
}: {
  items: TimelineItem[];
  /** Real-time agent activity label from the SDK stream (e.g. "Using Bash").
   *  When provided, replaces the static "Working…" on the running pill. */
  liveActivity?: string | null;
  /** [Session-fork] Optional message multi-select wiring for the fork gesture. */
  selection?: MessageSelection;
}) {
  return (
    <div role="feed" aria-label="Session timeline" className="pb-4 pt-2">
      {items.map((item, i) => {
        const key = keyFor(item, i);
        // For message items, determine grouping context. We group ONLY within
        // the same turn (same role AND same task), so two adjacent turns never
        // merge into one bubble group and each turn keeps its own timestamp.
        // The message id is `${task_id}-u` / `${task_id}-a`; the turn is the
        // part before the trailing role suffix.
        if (item.kind === "message") {
          const turnOf = (m: TimelineItem) =>
            m.kind === "message" ? m.message.id.replace(/-[ua]$/, "") : null;
          const prev = i > 0 ? items[i - 1] : null;
          const next = i < items.length - 1 ? items[i + 1] : null;
          const turn = turnOf(item);
          const sameGroup = (other: TimelineItem | null) =>
            other?.kind === "message" &&
            other.message.role === item.message.role &&
            turnOf(other) === turn;
          return (
            <MessageBubble
              key={key}
              id={item.message.role === "user" ? userAnchorId(item.message.id) : undefined}
              messageId={item.message.id}
              role={item.message.role}
              text={item.message.text}
              files={item.message.attachments}
              at={item.at}
              isFirst={!sameGroup(prev)}
              isLast={!sameGroup(next)}
              usage={item.usage}
              delivery={item.delivery}
              selection={selection}
            />
          );
        }

        if (item.kind === "task_state") {
          return (
            <div
              key={key}
              className="mx-4 my-3 flex items-center gap-2.5 rounded-xl border border-hairline bg-surface-1/60 px-3.5 py-2.5"
            >
              {item.state === "running" ? (
                <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" />
              ) : (
                <CircleDot className="size-3.5 shrink-0 text-accent opacity-70" />
              )}
              <span className="min-w-0 flex-1 truncate text-[12.5px] text-ink-soft">
                {item.state === "running" && !item.stopping && liveActivity
                  ? liveActivity
                  : item.objective}
              </span>
              <TaskStatusChip state={item.state} stopping={item.stopping} />
            </div>
          );
        }

        if (item.kind === "notice") {
          const Icon = NOTICE_ICON[item.notice.severity];
          const failedTurn = item.notice.kind === "turn_failure";
          return (
            <div
              key={key}
              className="mx-4 my-1 flex items-center gap-2 px-1 py-0.5"
            >
              <Icon
                className={cn("size-3 shrink-0", NOTICE_TONE[item.notice.severity])}
              />
              <span className="text-[11px] font-medium text-ink-muted">
                {failedTurn ? "Turn failed" : item.notice.kind}
              </span>
              <span className={cn("min-w-0 flex-1 text-[12.5px] text-ink-muted",
                failedTurn ? "break-words" : "truncate")}>
                {item.notice.text}
              </span>
              <span className="shrink-0 text-[10px] text-ink-muted">
                {timeLabel(item.at)}
              </span>
            </div>
          );
        }

        if (item.kind === "approval") {
          return <ApprovalCard key={key} approval={item.approval} at={item.at} />;
        }

        if (item.kind === "artifact") {
          return (
            <div
              key={key}
              className="mx-4 my-2 flex items-center gap-2.5 rounded-xl border border-hairline bg-surface-1/60 px-3.5 py-2.5"
            >
              <FileCode2 className="size-3.5 shrink-0 text-accent opacity-70" />
              <span className="truncate font-mono text-[12.5px] text-ink-soft">
                {item.artifact.path}
              </span>
            </div>
          );
        }

        if (item.kind === "error") {
          return (
            <div
              key={key}
              className="mx-4 my-2 flex items-center gap-2 rounded-xl border border-bad/30 bg-bad/5 px-3.5 py-2.5 text-[13px] text-bad"
            >
              <AlertCircle className="size-4 shrink-0" />
              <span className="min-w-0 flex-1">{item.text}</span>
            </div>
          );
        }

        return null;
      })}
    </div>
  );
}
