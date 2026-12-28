/**
 * Real session timeline — the conversation, honestly.
 *
 * REWRITTEN after live review found the old version showed no actual messages
 * (only optimistic-typed text + raw SSE operational events rendered as chat, with
 * stale "Running" pills). The conversation now comes from the server-reconstructed
 * transcript (GET /api/sessions/{id}/messages): each turn → a USER instruction
 * bubble + an ASSISTANT result bubble. That is the ChatGPT-style thread.
 *
 * Sources, in render order:
 *   1. Transcript turns (real history)        — user instruction → assistant result.
 *   2. Optimistic user messages not yet in the transcript (just-typed, no backend
 *      echo yet) — so a send shows instantly, then de-dupes once the turn lands.
 *   3. Pending approvals for this session (Move H) — actionable cards.
 *   4. A SINGLE live "running" indicator, ONLY when session.opState === "running"
 *      RIGHT NOW. We no longer splice the rolling SSE buffer into the chat — that
 *      was the source of stale/false "Running" rows and operational bloat. The raw
 *      event feed lives on the System screen (UI-5), not in the conversation.
 */
import { useMemo } from "react";
import type { TimelineItem } from "../fixtures/timeline";
import type { Session, ApprovalRequest } from "../domain/models";
import type { RawTranscriptTurn } from "../transport/rawApi";
import { sentFiles } from "../lib/attachments";
import { useSentStore } from "../stores/sentStore";
import { useManagerBootStore } from "../stores/managerBootStore";

export function useSessionTimeline(
  sessionId: string | undefined,
  session: Session | undefined,
  turns: RawTranscriptTurn[] = [],
  approvals: ApprovalRequest[] = [],
  queueIds: ReadonlySet<string> = new Set(),
): TimelineItem[] {
  const sent = useSentStore((s) =>
    sessionId ? s.bySession[sessionId] : undefined,
  );
  // [Manager-fork] Optimistic boot assignment (goal + any forked prior context),
  // rendered only until the real boot turn lands in the transcript.
  const boot = useManagerBootStore((s) =>
    sessionId ? s.bySession[sessionId] : undefined,
  );

  return useMemo(() => {
    if (!sessionId) return [];
    const items: TimelineItem[] = [];

    // 0 — optimistic Manager boot bubble. A forked/invoked Manager's assignment is
    //     delivered server-side and only appears in the transcript once the (long)
    //     boot turn completes. Until the transcript has a real turn, show the goal
    //     the operator gave — and note that the prior conversation is attached — so
    //     they aren't blind while it works. As soon as ANY real turn lands we stop
    //     rendering this, letting the full server-rendered assignment take over
    //     (the detail screen also clears the stash then), so there is no duplicate.
    if (boot && turns.length === 0) {
      const note = boot.hasPriorContext
        ? "\n\n(Forked from a prior conversation — that context is attached to the Manager's first turn.)"
        : "";
      items.push({
        kind: "message",
        at: boot.createdAt,
        message: {
          id: `${sessionId}-manager-boot`,
          sessionId,
          role: "user",
          text: `Manager objective: ${boot.objective}${note}`,
          createdAt: boot.createdAt,
        },
      });
    }

    // 1 — real conversation turns. Each task is one exchange.
    const seenInstructions = new Set<string>();
    for (const t of turns) {
      if (t.kind === "system_notice") {
        items.push({
          kind: "notice", at: t.timestamp,
          notice: {
            id: t.task_id, sessionId, taskId: t.task_id, kind: "watched_job",
            text: t.result, timestamp: t.timestamp,
            severity: t.success ? "success" : "warning",
          },
        });
        continue;
      }
      // [A82 Stage 6] The queue card owns a managed request (by durable id)
      // until there is a finished exchange; a starting/working prompt is shown
      // on its card, never twice. (Waiting/withdrawn prompts never reach the
      // transcript at all — the backend filters them.)
      if (queueIds.has(t.task_id) && !t.result && !t.failure) continue;
      // Distinct anchors: the USER bubble is stamped when the turn STARTED (when
      // the message was sent); the ASSISTANT bubble when the reply LANDED (start +
      // time spent working). Older turns without the split fall back to the single
      // coarse `timestamp` so nothing renders blank.
      const startedAt = t.started_at || t.timestamp || "";
      const completedAt = t.completed_at || t.timestamp || "";
      if (t.instruction) {
        seenInstructions.add(t.instruction.trim());
        items.push({
          kind: "message",
          at: startedAt,
          message: {
            id: `${t.task_id}-u`,
            sessionId,
            role: "user",
            text: t.instruction,
            attachments: sentFiles(t.instruction, t.attachments),
            createdAt: startedAt,
          },
        });
      }
      if (t.result && (!t.failure || t.failure.has_reply)) {
        const u = t.usage;
        items.push({
          kind: "message",
          at: completedAt,
          message: {
            id: `${t.task_id}-a`,
            sessionId,
            role: "assistant",
            text: t.result,
            createdAt: completedAt,
          },
          usage: u
            ? {
                inputTokens: u.input_tokens,
                cachedInputTokens: u.cached_input_tokens,
                outputTokens: u.output_tokens,
                reasoningOutputTokens: u.reasoning_output_tokens,
              }
            : null,
        });
      }
      if (t.failure) {
        items.push({
          kind: "notice", at: completedAt,
          notice: {
            id: `${t.task_id}-failure`, sessionId, taskId: t.task_id, kind: "turn_failure",
            text: t.failure.message, timestamp: completedAt, severity: "error",
          },
        });
      }
    }

    // 2 — optimistic user messages not yet reflected in the transcript. Once
    //     acknowledged, a message is matched to its turn by task id. Before that
    //     only its text can be compared. That match is truncation-tolerant
    //     in BOTH directions: an artifact's instruction can be a truncated prefix
    //     of the full optimistic text (task.title cap), or — with the summary
    //     overlay — an exact match. So treat them as the same turn if either is a
    //     prefix of the other (after trimming any trailing ellipsis).
    const norm = (s: string) => s.trim().replace(/[.…]+$/, "").trim();
    const seen = [...seenInstructions].map(norm);
    const isDup = (text: string) => {
      const t = norm(text);
      return seen.some((s) => s.startsWith(t) || t.startsWith(s));
    };
    const turnIds = new Set(turns.map((t) => t.task_id));
    for (const m of sent ?? []) {
      // [A82 Stage 6] An acknowledged managed send is reconciled by durable id
      // into its queue card ("Next up") — never a second optimistic bubble.
      if (m.taskId && queueIds.has(m.taskId)) continue;
      if (m.taskId ? turnIds.has(m.taskId) : isDup(m.text)) continue;
      items.push({
        kind: "message",
        at: m.createdAt,
        message: {
          id: m.id,
          sessionId,
          role: "user",
          text: m.text,
          attachments: m.attachments,
          createdAt: m.createdAt,
        },
        // Carry the optimistic delivery state so the bubble can tell the operator
        // their message is being processed (sending → sent → failed). "idle" is
        // never surfaced. Only reaches here in the send→ack window — once the
        // managed request is queued it's skipped above and the queue card owns it.
        delivery: m.delivery === "idle" ? undefined : m.delivery,
      });
    }

    // 3 — pending approvals (durable, round-trip via the card buttons). Splice
    //     each into its chronological slot WITHOUT re-sorting the message stream:
    //     insert before the first message whose `at` is later than the approval.
    for (const appr of approvals) {
      if (appr.sessionId !== sessionId) continue;
      const card: TimelineItem = { kind: "approval", at: appr.createdAt, approval: appr };
      const idx = items.findIndex((it) => it.at && appr.createdAt && it.at > appr.createdAt);
      if (idx === -1) items.push(card);
      else items.splice(idx, 0, card);
    }

    // NOTE: we deliberately do NOT sort the message stream by `at`. The turns
    // arrive from the backend already oldest→newest, and each turn's user +
    // assistant bubble share ONE coarse artifact timestamp — so sorting by `at`
    // would (a) be a no-op at best and (b) actively scramble order whenever a
    // newly-sent message's wall-clock `createdAt` disagrees with the artifact's
    // server timestamp (clock skew / tz), flipping the answer above the question
    // and collapsing turns. Insertion order IS the chronology. Below we only
    // *splice in* approvals at their chronological spot, preserving message order.

    // 4 — ONE live running indicator, only if the session is actually running
    //     now (honest state from the live snapshot — never a buffered event).
    if (session?.opState === "running") {
      items.push({
        kind: "task_state",
        at: session.updatedAt,
        taskId: session.turnQueue?.activeTurnId ?? session.lastTaskId ?? "current",
        state: "running",
        stopping: session.turnQueue?.hold === "operator_stop",
        objective: session.turnQueue?.hold === "operator_stop"
          ? "Stop requested — waiting for the agent to confirm…"
          : "Working…",
      });
    }

    return items;
  }, [sessionId, session, turns, sent, approvals, boot, queueIds]);
}
