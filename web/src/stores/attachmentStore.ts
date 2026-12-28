/**
 * Files waiting to go out with a session's next message: the attachment half of
 * its draft (`draftStore` holds the text).
 *
 * This lives outside the Composer and in localStorage for the same reason the text
 * does. Switching session, opening a tab, or a phone discarding the page while
 * another app is in front must not drop files that were already uploaded: the
 * message would go out without them and nobody would notice.
 *
 * Each file uploads on its own as soon as it is picked, so one failure never costs
 * the others. Uploads run one at a time: the gateway holds a whole file in memory
 * while storing it.
 */
import { create } from "zustand";
import { persist } from "zustand/middleware";
import { api, newIdempotencyKey } from "../transport/apiClient";
import type { StagedFile } from "../transport/rawApi";
import { useAuthStore } from "./authStore";

/** Mirrors the gateway's MAX_TURN_ATTACHMENTS. */
export const MAX_ATTACHMENTS = 10;

export interface Attachment {
  id: string;
  name: string;
  size: number;
  status: "uploading" | "ready" | "failed";
  /** The picked file. Gone after a reload; the uploaded copy is then the source. */
  file?: File;
  /** Repo-relative path, known once uploaded. */
  path?: string;
  stagedFile?: StagedFile;
  error?: string;
}

interface AttachmentState {
  bySession: Record<string, Attachment[]>;
  /** Start uploading files; returns how many were over the per-message limit. */
  add: (sessionId: string, files: File[]) => number;
  retry: (sessionId: string, id: string) => void;
  remove: (sessionId: string, id: string) => void;
  /** Take the files off the draft to send them. */
  take: (sessionId: string) => Attachment[];
  /** Put files back after a rejected send. */
  restore: (sessionId: string, taken: Attachment[]) => void;
}

/** Picked files by upload id, so a file just sent shows without downloading it back. */
const localFiles = new Map<string, File>();
export const localUpload = (fileId: string): File | undefined => localFiles.get(fileId);

let queue: Promise<void> = Promise.resolve();
/** One stalled upload must not block the ones behind it for good. */
const UPLOAD_DEADLINE_MS = 5 * 60 * 1000;
const running = new Map<string, AbortController>();

/** What survives a reload: a file still uploading is lost with the page. */
const persisted = ({ file: _file, ...rest }: Attachment): Attachment =>
  rest.status === "uploading"
    ? { ...rest, status: "failed", error: "Upload interrupted" }
    : rest;

export const useAttachmentStore = create<AttachmentState>()(
  persist(
    (set, get) => {
      const list = (sessionId: string) => get().bySession[sessionId] ?? [];
      const write = (sessionId: string, next: Attachment[]) =>
        set((s) => {
          const { [sessionId]: _previous, ...others } = s.bySession;
          return { bySession: next.length ? { ...others, [sessionId]: next } : others };
        });
      const patch = (sessionId: string, id: string, change: Partial<Attachment>) =>
        write(sessionId, list(sessionId).map((a) => (a.id === id ? { ...a, ...change } : a)));

      const enqueue = (sessionId: string, id: string, file: File) => {
        queue = queue.then(async () => {
          // Removed while it waited its turn.
          if (!list(sessionId).some((a) => a.id === id)) return;
          const controller = new AbortController();
          const deadline = setTimeout(
            () => controller.abort(new Error("Upload timed out")), UPLOAD_DEADLINE_MS,
          );
          running.set(id, controller);
          try {
            const res = await api.uploadFile(
              useAuthStore.getState().token, sessionId, file, controller.signal,
            );
            if (res.staged_file) localFiles.set(res.staged_file.file_id, file);
            patch(sessionId, id, { status: "ready", path: res.path, stagedFile: res.staged_file });
          } catch (err) {
            patch(sessionId, id, {
              status: "failed",
              error: err instanceof Error ? err.message : "Upload failed",
            });
          } finally {
            clearTimeout(deadline);
            running.delete(id);
          }
        });
      };

      return {
        bySession: {},
        add: (sessionId, files) => {
          const current = list(sessionId);
          const accepted = files.slice(0, Math.max(0, MAX_ATTACHMENTS - current.length));
          const added = accepted.map((file): Attachment => ({
            id: newIdempotencyKey(), name: file.name, size: file.size, status: "uploading", file,
          }));
          write(sessionId, [...current, ...added]);
          added.forEach((a, i) => enqueue(sessionId, a.id, accepted[i]));
          return files.length - accepted.length;
        },
        retry: (sessionId, id) => {
          const file = list(sessionId).find((a) => a.id === id)?.file;
          if (!file) return;
          patch(sessionId, id, { status: "uploading", error: undefined });
          enqueue(sessionId, id, file);
        },
        remove: (sessionId, id) => {
          write(sessionId, list(sessionId).filter((a) => a.id !== id));
          running.get(id)?.abort();
        },
        take: (sessionId) => {
          const taken = list(sessionId);
          write(sessionId, []);
          return taken;
        },
        restore: (sessionId, taken) => write(sessionId, [...taken, ...list(sessionId)]),
      };
    },
    {
      name: "ai-team-attachments",
      version: 1,
      partialize: (s) => ({
        bySession: Object.fromEntries(
          Object.entries(s.bySession).map(([sid, items]) => [sid, items.map(persisted)]),
        ),
      }),
    },
  ),
);
