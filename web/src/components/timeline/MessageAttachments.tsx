import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { ImageOff } from "lucide-react";
import { useInView } from "../../hooks/useInView";
import { useUploadPreview } from "../../hooks/useUploadPreview";
import type { SentFile } from "../../domain/models";
import { fileType, isImage } from "../../lib/attachments";
import { cn } from "../../lib/cn";
import { useAuthStore } from "../../stores/authStore";
import { api } from "../../transport/apiClient";
import { FileCard } from "./FileCard";
import { ImageViewer } from "./ImageViewer";

/** Fixed-size cell, so an image arriving late never moves the conversation. */
function SentImage({ image, alone, onOpen }: { image: SentFile; alone: boolean; onOpen: () => void }) {
  const { ref, seen } = useInView<HTMLButtonElement>();
  const { url, unavailable } = useUploadPreview({ fileId: image.fileId }, seen);
  return (
    <button
      ref={ref}
      type="button"
      onClick={onOpen}
      disabled={!url}
      aria-label={unavailable ? `${image.name} is no longer available` : `Open ${image.name}`}
      title={image.name}
      className={cn(
        "flex aspect-square items-center justify-center overflow-hidden rounded-2xl bg-surface-2 ring-1 ring-inset ring-hairline",
        alone ? "w-56" : "w-full",
        !url && !unavailable && "animate-pulse",
      )}
    >
      {url ? (
        <img src={url} alt="" decoding="async" className="size-full object-cover" />
      ) : unavailable ? (
        <span className="flex min-w-0 flex-col items-center gap-1 px-2 text-ink-muted">
          <ImageOff className="size-5" aria-hidden />
          <span className="max-w-full truncate text-[11px]">{image.name}</span>
        </span>
      ) : null}
    </button>
  );
}

function SentDocument({ file }: { file: SentFile }) {
  const token = useAuthStore((s) => s.token);
  const download = useMutation({
    mutationFn: async (fileId: string) => {
      const url = URL.createObjectURL(await api.upload(token, fileId));
      const link = document.createElement("a");
      link.href = url;
      link.download = file.name;
      link.click();
      // The browser reads the URL after this task; release it once it has.
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
    },
  });
  const card = (
    <FileCard
      name={file.name}
      detail={download.isError ? "No longer available" : fileType(file.name)}
      busy={download.isPending}
      className="w-64 max-w-full"
    />
  );
  const { fileId } = file;
  if (!fileId) return card;
  return (
    <button type="button" aria-label={`Download ${file.name}`} disabled={download.isPending}
      onClick={() => download.mutate(fileId)} className="max-w-full rounded-2xl hover:brightness-110">
      {card}
    </button>
  );
}

/** The files a message was sent with, shown above its text. */
export function MessageAttachments({ files, align = "end" }: { files: SentFile[]; align?: "start" | "end" }) {
  const [open, setOpen] = useState<number | null>(null);
  const images = files.filter((f) => isImage(f.name));
  const documents = files.filter((f) => !isImage(f.name));
  const columns = images.length === 2 || images.length === 4 ? "w-60 grid-cols-2" : "w-72 grid-cols-3";
  return (
    <div className={cn("flex max-w-full flex-col gap-1.5", align === "end" ? "items-end" : "items-start")}>
      {images.length > 0 && (
        <div className={cn("grid max-w-full gap-1.5", images.length === 1 ? "grid-cols-1" : columns)}>
          {images.map((image, i) => (
            <SentImage key={image.name} image={image} alone={images.length === 1} onOpen={() => setOpen(i)} />
          ))}
        </div>
      )}
      {documents.map((file) => <SentDocument key={file.name} file={file} />)}
      {open !== null && <ImageViewer images={images} index={open} onIndex={setOpen} onClose={() => setOpen(null)} />}
    </div>
  );
}
