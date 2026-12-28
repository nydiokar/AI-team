import * as Dialog from "@radix-ui/react-dialog";
import { ChevronLeft, ChevronRight, Download, LoaderCircle, X } from "lucide-react";
import { useUploadPreview } from "../../hooks/useUploadPreview";
import type { SentFile } from "../../domain/models";

const CONTROL =
  "flex size-11 shrink-0 items-center justify-center rounded-full bg-black/50 text-white hover:bg-black/70";

/** Full-screen view of a message's images. Tap outside, X or Escape closes. */
export function ImageViewer({
  images,
  index,
  onIndex,
  onClose,
}: {
  images: SentFile[];
  index: number;
  onIndex: (index: number) => void;
  onClose: () => void;
}) {
  const image = images[index];
  const { url } = useUploadPreview({ fileId: image.fileId }, true);
  const step = (by: number) => {
    if (images[index + by]) onIndex(index + by);
  };

  return (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/90" />
        <Dialog.Content
          aria-describedby={undefined}
          onKeyDown={(e) => {
            if (e.key === "ArrowLeft") step(-1);
            if (e.key === "ArrowRight") step(1);
          }}
          className="fixed inset-0 z-50 flex flex-col text-white outline-none"
          style={{
            paddingTop: "env(safe-area-inset-top)",
            paddingBottom: "env(safe-area-inset-bottom)",
          }}
        >
          <div className="flex items-center gap-2 p-2">
            <Dialog.Close aria-label="Close image" className={CONTROL}><X className="size-5" /></Dialog.Close>
            <Dialog.Title className="min-w-0 flex-1 truncate text-center text-[13px]">
              {image.name}
              {images.length > 1 && (
                <span className="ml-2 text-white/60">{index + 1} / {images.length}</span>
              )}
            </Dialog.Title>
            <a href={url} download={image.name} aria-label="Download image" className={CONTROL}>
              <Download className="size-5" />
            </a>
          </div>
          <div
            className="relative flex min-h-0 flex-1 items-center justify-center p-2"
            onClick={(e) => e.target === e.currentTarget && onClose()}
          >
            {url ? (
              <img src={url} alt={image.name} className="max-h-full max-w-full rounded-lg object-contain" />
            ) : (
              <LoaderCircle className="size-8 animate-spin text-white/70" aria-label="Loading" />
            )}
            {index > 0 && (
              <button type="button" aria-label="Previous image" onClick={() => step(-1)}
                className={`${CONTROL} absolute left-2`}><ChevronLeft className="size-6" /></button>
            )}
            {index < images.length - 1 && (
              <button type="button" aria-label="Next image" onClick={() => step(1)}
                className={`${CONTROL} absolute right-2`}><ChevronRight className="size-6" /></button>
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
