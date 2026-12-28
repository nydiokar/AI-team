import { ImageOff, LoaderCircle, RotateCw, X } from "lucide-react";
import type { Attachment } from "../../stores/attachmentStore";
import { useUploadPreview } from "../../hooks/useUploadPreview";
import { fileType, formatSize, isImage } from "../../lib/attachments";
import { cn } from "../../lib/cn";
import { FileCard } from "./FileCard";

/** Small corner button; the ::before gives it a finger-sized hit area. */
function RemoveButton({ name, onClick, className }: { name: string; onClick: () => void; className?: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={`Remove ${name}`}
      className={cn(
        "relative flex size-6 shrink-0 items-center justify-center rounded-full bg-base/80 text-ink ring-1 ring-white/15 before:absolute before:-inset-2 hover:bg-base",
        className,
      )}
    >
      <X className="size-3.5" strokeWidth={2.5} />
    </button>
  );
}

function RetryButton({ name, onClick, className }: { name: string; onClick: () => void; className?: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={`Retry ${name}`}
      className={cn("flex size-9 shrink-0 items-center justify-center rounded-full text-bad hover:bg-bad/15", className)}
    >
      <RotateCw className="size-4" />
    </button>
  );
}

function ImageTile({ attachment: a, onRetry, onRemove }: {
  attachment: Attachment;
  onRetry: () => void;
  onRemove: () => void;
}) {
  const { url } = useUploadPreview({ file: a.file, fileId: a.stagedFile?.file_id }, true);
  const failed = a.status === "failed";
  return (
    <span
      title={a.error ?? a.name}
      className={cn(
        "relative flex size-16 items-center justify-center overflow-hidden rounded-2xl bg-surface-3 ring-1 ring-inset",
        failed ? "ring-bad/60" : "ring-hairline",
      )}
    >
      {url && (
        <img src={url} alt={a.name} decoding="async"
          className={cn("size-full object-cover", a.status !== "ready" && "opacity-40")} />
      )}
      {a.status === "uploading" && (
        <LoaderCircle className="absolute size-6 animate-spin text-white" aria-label="Uploading" />
      )}
      {failed && (a.file
        ? <RetryButton name={a.name} onClick={onRetry} className="absolute bg-base/70" />
        : <ImageOff className="absolute size-5 text-bad" aria-hidden />)}
      <RemoveButton name={a.name} onClick={onRemove} className="absolute right-1 top-1 size-5" />
    </span>
  );
}

/** The files that will go out with the next message, inside the input box. */
export function AttachmentList({
  attachments,
  onRetry,
  onRemove,
}: {
  attachments: Attachment[];
  onRetry: (id: string) => void;
  onRemove: (id: string) => void;
}) {
  if (attachments.length === 0) return null;
  return (
    <ul aria-label="Attached files" className="flex gap-2 overflow-x-auto overscroll-x-contain rounded-t-3xl px-3 pt-3">
      {attachments.map((a) => {
        const retry = () => onRetry(a.id);
        const remove = () => onRemove(a.id);
        return (
          <li key={a.id} className="shrink-0">
            {isImage(a.name) ? (
              <ImageTile attachment={a} onRetry={retry} onRemove={remove} />
            ) : (
              <FileCard
                name={a.name}
                detail={a.error ?? `${fileType(a.name)} · ${formatSize(a.size)}`}
                busy={a.status === "uploading"}
                failed={a.status === "failed"}
                className="w-60"
              >
                {a.status === "failed" && a.file && <RetryButton name={a.name} onClick={retry} />}
                <RemoveButton name={a.name} onClick={remove} className="self-start" />
              </FileCard>
            )}
          </li>
        );
      })}
    </ul>
  );
}
