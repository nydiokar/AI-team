import { File as FileIcon, LoaderCircle, RotateCw, X } from "lucide-react";
import type { Attachment } from "../../hooks/useAttachments";
import { cn } from "../../lib/cn";

const formatSize = (bytes: number) =>
  bytes < 1024 * 1024
    ? `${Math.max(1, Math.round(bytes / 1024))} KB`
    : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;

/** The files that will go out with the next instruction. */
export function AttachmentList({
  attachments,
  onRetry,
  onRemove,
}: {
  attachments: Attachment[];
  onRetry: (attachment: Attachment) => void;
  onRemove: (id: string) => void;
}) {
  if (attachments.length === 0) return null;
  return (
    <ul aria-label="Attached files" className="mb-2 flex max-h-32 flex-wrap gap-1.5 overflow-y-auto">
      {attachments.map((a) => (
        <li
          key={a.id}
          className={cn(
            "flex h-9 max-w-full items-center gap-1.5 rounded-full border pl-3 text-[12px]",
            a.status === "failed" ? "border-bad/50 text-bad" : "border-hairline text-ink-soft",
          )}
        >
          {a.status === "uploading" ? (
            <LoaderCircle className="size-3.5 shrink-0 animate-spin" aria-label="Uploading" />
          ) : (
            <FileIcon className="size-3.5 shrink-0" aria-hidden />
          )}
          <span className="max-w-40 truncate" title={a.path ?? a.file.name}>
            {a.file.name}
          </span>
          <span className="max-w-40 shrink-0 truncate text-[11px] opacity-70" title={a.error}>
            {a.status === "failed" ? a.error : formatSize(a.file.size)}
          </span>
          {a.status === "failed" && (
            <button
              onClick={() => onRetry(a)}
              className="flex size-9 shrink-0 items-center justify-center rounded-full hover:bg-bad/10"
              aria-label={`Retry ${a.file.name}`}
            >
              <RotateCw className="size-3.5" />
            </button>
          )}
          <button
            onClick={() => onRemove(a.id)}
            className="flex size-9 shrink-0 items-center justify-center rounded-full hover:bg-surface-2"
            aria-label={`Remove ${a.file.name}`}
          >
            <X className="size-3.5" />
          </button>
        </li>
      ))}
    </ul>
  );
}
