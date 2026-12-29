import { useState, useRef, useEffect, useLayoutEffect } from "react";
import { createPortal } from "react-dom";
import { ArrowUp, Plus, Square } from "lucide-react";
import { Button } from "../ui/Button";
import { ApiError, newIdempotencyKey } from "../../transport/apiClient";
import { useFileDrop } from "../../hooks/useFileDrop";
import { useSubmitInstruction, useStopSession } from "../../hooks/useSessionActions";
import { sentFiles, withAttachments } from "../../lib/attachments";
import { MAX_ATTACHMENTS, useAttachmentStore, type Attachment } from "../../stores/attachmentStore";
import { useSentStore } from "../../stores/sentStore";
import { useDraftStore } from "../../stores/draftStore";
import { useForkStore } from "../../stores/forkStore";
import { AttachmentList } from "./AttachmentList";

const NO_ATTACHMENTS: Attachment[] = [];

export function Composer({
  sessionId,
  running,
  stopping = false,
  activeTurnId,
  stopPausesQueue = true,
}: {
  sessionId: string;
  running: boolean;
  stopping?: boolean;
  activeTurnId?: string | null;
  stopPausesQueue?: boolean;
}) {
  // Seed from any persisted draft for this session so a half-typed instruction
  // survives navigating away and back (and full reloads / PWA restarts).
  const setDraft = useDraftStore((s) => s.setDraft);
  const clearDraft = useDraftStore((s) => s.clearDraft);
  const [text, setText] = useState(
    () => useDraftStore.getState().bySession[sessionId] ?? "",
  );
  // The files are a draft too: they live in a store and survive the same things.
  const attachments = useAttachmentStore((s) => s.bySession[sessionId]) ?? NO_ATTACHMENTS;
  const { add, retry, remove, take, restore } = useAttachmentStore.getState();
  const [overLimit, setOverLimit] = useState(0);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // When the Composer is reused for a different session (route param change
  // without a remount), swap in that session's draft instead of leaking this
  // session's text into it.
  const lastSessionRef = useRef(sessionId);
  useEffect(() => {
    if (lastSessionRef.current !== sessionId) {
      lastSessionRef.current = sessionId;
      setText(useDraftStore.getState().bySession[sessionId] ?? "");
      setOverLimit(0);
    }
  }, [sessionId]);

  // Single writer for the input: keeps the visible text and the persisted draft
  // in lockstep so every code path (typing, send, upload, error-restore) stays
  // consistent without repeating the store call.
  const updateText = (value: string) => {
    setText(value);
    setDraft(sessionId, value);
  };

  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = el.scrollHeight + "px";
  }, [text]);

  const submit = useSubmitInstruction();
  const stop = useStopSession();
  // An HTTP acknowledgement is not confirmation that the native turn ended.
  // The session's durable operator-stop hold survives navigation/reload.
  const stopRequested = stopping || (running && stop.isSuccess && stop.variables === sessionId
    && stop.data?.cancelled && (!activeTurnId || stop.data.task_id === activeTurnId));
  const stopPending = stop.isPending && stop.variables === sessionId;
  const addSent = useSentStore((s) => s.add);
  const updateSent = useSentStore((s) => s.update);
  // [Session-fork] Any carry-over stashed for THIS (forked) session rides in on the
  // first send only. Read on demand at send time so a stale render never re-attaches
  // it, and clear on success so subsequent turns are normal.
  const clearCarry = useForkStore((s) => s.clearCarry);

  const uploading = attachments.filter((a) => a.status === "uploading").length;
  const failed = attachments.find((a) => a.status === "failed");
  const canSend = !!(text.trim() || attachments.length) && !submit.isPending && !uploading && !failed;

  const send = () => {
    if (!canSend) return;
    const instruction = text.trim();
    const files = take(sessionId);
    const body = withAttachments(instruction, files.map((f) => f.path!));
    setOverLimit(0);
    const id = newIdempotencyKey();
    const carry = useForkStore.getState().bySession[sessionId];
    addSent({
      id,
      sessionId,
      text: body,
      attachments: sentFiles(body, files.flatMap((f) => f.stagedFile ?? [])),
      createdAt: new Date().toISOString(),
      delivery: "sending",
      taskId: null,
    });
    // Sent → the draft's job is done. Clear both the input and the persisted
    // draft; restore them together if the submit is rejected.
    setText("");
    clearDraft(sessionId);
    submit.mutate(
      {
        description: body,
        sessionId,
        idempotencyKey: id,
        uploadAttachments: files.length
          ? files.map((f) => ({ path: f.path!, stagedFile: f.stagedFile }))
          : undefined,
        // A fork carries ONLY the marked-message digest onto its first turn. Fork is
        // a pure session action (session→session lineage via `continued_from`), so it
        // never joins a Case here — Case membership is the Manager/Worker axis, kept
        // entirely separate.
        continueInline: carry?.continueInline,
      },
      {
        onSuccess: (res) => {
          updateSent(id, { delivery: "acknowledged", taskId: res.task_id });
          // The fork context has been delivered — never attach it again.
          if (carry) clearCarry(sessionId);
        },
        onError: () => {
          updateSent(id, { delivery: "rejected" });
          updateText(instruction);
          restore(sessionId, files);
        },
      },
    );
  };

  const attach = (files: File[]) => {
    if (files.length) setOverLimit(add(sessionId, files));
  };
  const dragging = useFileDrop(attach);

  const handlePaste = (e: React.ClipboardEvent) => {
    // Office apps put a picture of the text next to the text: keep the text.
    if (e.clipboardData.types.includes("text/plain")) return;
    const files = Array.from(e.clipboardData.files);
    if (files.length) e.preventDefault();
    attach(files);
  };

  const handleFiles = (e: React.ChangeEvent<HTMLInputElement>) => {
    // Copy first: clearing the input (so the same file can be picked again)
    // also empties its live FileList.
    const files = Array.from(e.target.files ?? []);
    e.target.value = "";
    attach(files);
  };

  const attachmentHint = failed
    ? `Could not attach ${failed.name}: ${failed.error}. Retry it, or remove it to send.`
    : null;

  const rejected = submit.isError;
  // A 409 from the Level-3 admission gate is terminal for this send — retrying
  // will not help; it needs operator approval. Surface the backend's human copy
  // instead of the generic "tap send to retry" (which would be misleading here).
  const blockedMessage =
    submit.error instanceof ApiError && submit.error.status === 409
      ? submit.error.message
      : null;

  const sendOnEnter = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      send();
    }
  };

  return (
    <div
      className="border-t border-hairline bg-surface-1/95 px-3 py-2.5 backdrop-blur-xl"
      style={{ paddingBottom: "max(0.625rem, env(safe-area-inset-bottom))" }}
    >
      {dragging && createPortal(
        <div className="pointer-events-none fixed inset-0 z-50 flex items-center justify-center bg-base/80 backdrop-blur-sm">
          <p className="rounded-3xl border-2 border-dashed border-accent/60 px-10 py-8 text-[15px] font-medium text-ink">
            Drop files to attach them
          </p>
        </div>,
        document.body,
      )}
      {attachmentHint && (
        <p aria-live="polite" className="mb-1.5 px-1 text-[11px] text-bad">{attachmentHint}</p>
      )}
      {overLimit > 0 && (
        <p role="alert" className="mb-1.5 px-1 text-[11px] text-warn">
          Up to {MAX_ATTACHMENTS} files per message — {overLimit} not added.
        </p>
      )}
      {(stopPending || stopRequested) && (
        <p role="status" className="mb-1.5 px-1 text-[11px] text-ink-soft">
          {stopPending ? "Requesting stop…" : "Stop requested, waiting for the agent to confirm."}
          {!stopPending && stopPausesQueue && " Queued messages are paused."}
        </p>
      )}
      {stop.isError && stop.variables === sessionId && (
        <p role="alert" className="mb-1.5 px-1 text-[11px] text-bad">
          Could not confirm the stop request. The agent may still be running — retry Stop.
        </p>
      )}
      {!stopPending && stop.isSuccess && stop.variables === sessionId && !stop.data?.cancelled && (
        <p role="status" className="mb-1.5 px-1 text-[11px] text-ink-soft">No active turn to stop.</p>
      )}
      {rejected && (
        <p className="mb-1.5 px-1 text-[11px] text-bad">
          {blockedMessage ?? "Send failed — tap send to retry."}
        </p>
      )}
      <div className="rounded-3xl bg-surface-2 ring-1 ring-inset ring-hairline transition-shadow focus-within:ring-accent/50">
        <AttachmentList
          attachments={attachments}
          onRetry={(id) => retry(sessionId, id)}
          onRemove={(id) => remove(sessionId, id)}
        />
        <div className="flex items-end gap-1 p-1">
          {/* The attach button never moves or disappears: a turn starting must not
              put Stop under a finger that was reaching for it. */}
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={handleFiles}
            aria-hidden
          />
          <button
            onClick={() => fileInputRef.current?.click()}
            disabled={attachments.length >= MAX_ATTACHMENTS}
            className="flex size-11 shrink-0 items-center justify-center rounded-full text-ink-soft hover:bg-surface-3 hover:text-ink disabled:opacity-50"
            aria-label="Attach files"
          >
            <Plus className="size-6" />
          </button>
          {running && (
            <button
              onClick={() => stop.mutate(sessionId)}
              disabled={stopPending}
              className="flex size-11 shrink-0 items-center justify-center rounded-full border border-bad/50 text-bad hover:bg-bad/10 disabled:opacity-50"
              aria-label={stopRequested ? "Retry stop request" : "Stop running task"}
            >
              <Square className="size-4" fill="currentColor" />
            </button>
          )}
          <textarea
            ref={textareaRef}
            value={text}
            aria-label="Instruction text"
            onChange={(e) => updateText(e.target.value)}
            onKeyDown={sendOnEnter}
            onPaste={handlePaste}
            placeholder={stopRequested ? "Waiting for stop confirmation…" : running ? "Task running…" : "Send an instruction…"}
            rows={1}
            className="min-h-[44px] max-h-[160px] min-w-0 flex-1 resize-none overflow-y-auto bg-transparent px-2 py-[11px] text-[15px] text-ink outline-none placeholder:text-ink-muted"
          />
          <Button
            size="icon"
            aria-label="Send"
            disabled={!canSend}
            onClick={send}
          >
            <ArrowUp className="size-5" />
          </Button>
        </div>
      </div>
    </div>
  );
}
