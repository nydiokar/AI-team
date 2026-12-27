import { useState, useRef, useEffect, useLayoutEffect } from "react";
import { ArrowUp, Square, Paperclip } from "lucide-react";
import { Button } from "../ui/Button";
import { ApiError, newIdempotencyKey } from "../../transport/apiClient";
import { MAX_ATTACHMENTS, useAttachments } from "../../hooks/useAttachments";
import { useSubmitInstruction, useStopSession } from "../../hooks/useSessionActions";
import { useSentStore } from "../../stores/sentStore";
import { useDraftStore } from "../../stores/draftStore";
import { useForkStore } from "../../stores/forkStore";
import { AttachmentList } from "./AttachmentList";

export function Composer({
  sessionId,
  running,
  stopping = false,
  activeTurnId,
}: {
  sessionId: string;
  running: boolean;
  stopping?: boolean;
  activeTurnId?: string | null;
}) {
  // Seed from any persisted draft for this session so a half-typed instruction
  // survives navigating away and back (and full reloads / PWA restarts).
  const setDraft = useDraftStore((s) => s.setDraft);
  const clearDraft = useDraftStore((s) => s.clearDraft);
  const [text, setText] = useState(
    () => useDraftStore.getState().bySession[sessionId] ?? "",
  );
  const { attachments, add, retry, remove, take, restore } = useAttachments(sessionId);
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
  const failed = attachments.filter((a) => a.status === "failed").length;
  const canSend = !!text.trim() && !submit.isPending && !uploading && !failed;

  const send = () => {
    if (!canSend) return;
    const instruction = text.trim();
    const files = take();
    const body = files.length
      ? `${instruction}\n\n${files.map((f) => `📎 File: \`${f.path}\``).join("\n")}`
      : instruction;
    setOverLimit(0);
    const id = newIdempotencyKey();
    const carry = useForkStore.getState().bySession[sessionId];
    addSent({
      id,
      sessionId,
      text: body,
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
          restore(files);
        },
      },
    );
  };

  const handleFiles = (e: React.ChangeEvent<HTMLInputElement>) => {
    // Copy first: clearing the input (so the same file can be picked again)
    // also empties its live FileList.
    const files = Array.from(e.target.files ?? []);
    e.target.value = "";
    if (files.length) setOverLimit(add(files));
  };

  const attachmentHint = failed
    ? "Retry or remove the failed file to send."
    : uploading
      ? `Uploading ${uploading} ${uploading === 1 ? "file" : "files"}…`
      : attachments.length && !text.trim()
        ? "Type an instruction to send with the attached files."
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
      <AttachmentList attachments={attachments} onRetry={retry} onRemove={remove} />
      {attachmentHint && (
        <p aria-live="polite" className="mb-1.5 px-1 text-[11px] text-ink-soft">{attachmentHint}</p>
      )}
      {overLimit > 0 && (
        <p role="alert" className="mb-1.5 px-1 text-[11px] text-warn">
          Up to {MAX_ATTACHMENTS} files per message — {overLimit} not added.
        </p>
      )}
      {(stopPending || stopRequested) && (
        <p role="status" className="mb-1.5 px-1 text-[11px] text-ink-soft">
          {stopPending ? "Requesting stop…" : "Stop requested — waiting for the agent to confirm. Queued messages are paused."}
        </p>
      )}
      {stop.isError && stop.variables === sessionId && (
        <p role="alert" className="mb-1.5 px-1 text-[11px] text-bad">
          Could not confirm the stop request. The agent may still be running — retry Stop.
        </p>
      )}
      {!running && stop.isSuccess && stop.variables === sessionId && !stop.data?.cancelled && (
        <p role="status" className="mb-1.5 px-1 text-[11px] text-ink-soft">No active turn to stop.</p>
      )}
      {rejected && (
        <p className="mb-1.5 px-1 text-[11px] text-bad">
          {blockedMessage ?? "Send failed — tap send to retry."}
        </p>
      )}
      <div className="flex items-end gap-2">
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
          className="flex size-11 shrink-0 items-center justify-center rounded-full border border-hairline text-ink-muted hover:bg-surface-2 disabled:opacity-50"
          aria-label="Attach files"
        >
          <Paperclip className="size-5" />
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
          placeholder={stopRequested ? "Waiting for stop confirmation…" : running ? "Task running…" : "Send an instruction…"}
          rows={1}
          className="min-h-[44px] max-h-[160px] flex-1 resize-none overflow-y-auto rounded-2xl bg-surface-2 px-4 py-3 text-[15px] text-ink outline-none ring-1 ring-inset ring-transparent transition-shadow placeholder:text-ink-muted focus:ring-accent/50"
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
  );
}
