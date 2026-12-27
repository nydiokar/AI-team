/**
 * Files waiting to ride on the next instruction of a session.
 *
 * Each picked file uploads immediately and on its own, so one failure never
 * costs the others and can be retried alone. Uploads run one at a time: the
 * gateway holds a whole file in memory while storing it.
 */
import { useEffect, useRef, useState } from "react";
import { newIdempotencyKey } from "../transport/apiClient";
import type { StagedFile } from "../transport/rawApi";
import { useUploadFile } from "./useSessionActions";

/** Mirrors the gateway's MAX_TURN_ATTACHMENTS. */
export const MAX_ATTACHMENTS = 10;

export interface Attachment {
  id: string;
  file: File;
  status: "uploading" | "ready" | "failed";
  /** Repo-relative path, known once uploaded. */
  path?: string;
  stagedFile?: StagedFile;
  error?: string;
}

export function useAttachments(sessionId: string) {
  const upload = useUploadFile();
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  // Async uploads outlive the render that started them, so they read this ref.
  const latest = useRef<Attachment[]>([]);
  const activeSession = useRef(sessionId);
  const queue = useRef<Promise<void>>(Promise.resolve());

  const update = (next: Attachment[]) => {
    latest.current = next;
    setAttachments(next);
  };
  const patch = (id: string, change: Partial<Attachment>) =>
    update(latest.current.map((a) => (a.id === id ? { ...a, ...change } : a)));

  // Attachments belong to one session: drop them (and any upload still waiting
  // in the queue) when the composer switches session or unmounts.
  useEffect(() => {
    activeSession.current = sessionId;
    return () => update([]);
  }, [sessionId]);

  const enqueue = ({ id, file }: Attachment) => {
    queue.current = queue.current.then(async () => {
      if (!latest.current.some((a) => a.id === id)) return;
      try {
        const res = await upload.mutateAsync({ sessionId, file });
        patch(id, { status: "ready", path: res.path, stagedFile: res.staged_file });
      } catch (err) {
        patch(id, {
          status: "failed",
          error: err instanceof Error ? err.message : "Upload failed",
        });
      }
    });
  };

  /** Start uploading files; returns how many were over the per-message limit. */
  const add = (files: File[]): number => {
    const accepted = files
      .slice(0, Math.max(0, MAX_ATTACHMENTS - latest.current.length))
      .map((file): Attachment => ({ id: newIdempotencyKey(), file, status: "uploading" }));
    update([...latest.current, ...accepted]);
    accepted.forEach(enqueue);
    return files.length - accepted.length;
  };

  const retry = (attachment: Attachment) => {
    patch(attachment.id, { status: "uploading", error: undefined });
    enqueue(attachment);
  };

  const remove = (id: string) => update(latest.current.filter((a) => a.id !== id));

  /** Take the uploaded files off the composer to send them. */
  const take = (): Attachment[] => {
    const taken = latest.current;
    update([]);
    return taken;
  };

  /** Put files back after a rejected send, unless the operator changed session. */
  const restore = (taken: Attachment[]) => {
    if (activeSession.current === sessionId) update([...taken, ...latest.current]);
  };

  return { attachments, add, retry, remove, take, restore };
}
