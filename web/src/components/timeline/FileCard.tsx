import {
  File as FileIcon, FileArchive, FileCode2, FileSpreadsheet, FileText, FileVideo2, LoaderCircle,
  type LucideIcon,
} from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "../../lib/cn";
import { fileKind, type FileKind } from "../../lib/attachments";

const KIND: Record<FileKind, { icon: LucideIcon; tone: string }> = {
  document: { icon: FileText, tone: "bg-rose-500" },
  sheet: { icon: FileSpreadsheet, tone: "bg-emerald-600" },
  code: { icon: FileCode2, tone: "bg-sky-600" },
  archive: { icon: FileArchive, tone: "bg-amber-600" },
  media: { icon: FileVideo2, tone: "bg-violet-500" },
  file: { icon: FileIcon, tone: "bg-slate-500" },
};

/** A file as a card: coloured type icon, name, one line of detail. */
export function FileCard({
  name,
  detail,
  busy = false,
  failed = false,
  className,
  children,
}: {
  name: string;
  detail: string;
  busy?: boolean;
  failed?: boolean;
  className?: string;
  /** Extra controls, laid out after the text. */
  children?: ReactNode;
}) {
  const { icon: Icon, tone } = KIND[fileKind(name)];
  return (
    <span
      className={cn(
        "flex h-16 min-w-0 items-center gap-2.5 rounded-2xl border bg-surface-1 p-2.5 text-left",
        failed ? "border-bad/50" : "border-hairline",
        className,
      )}
    >
      <span className={cn("flex size-11 shrink-0 items-center justify-center rounded-xl text-white", tone)}>
        {busy ? (
          <LoaderCircle className="size-5 animate-spin" aria-label="Loading" />
        ) : (
          <Icon className="size-5" aria-hidden />
        )}
      </span>
      <span className="min-w-0 flex-1">
        <span className="block truncate text-[13px] font-medium text-ink" title={name}>{name}</span>
        <span className={cn("block truncate text-[12px]", failed ? "text-bad" : "text-ink-soft")} title={detail}>
          {detail}
        </span>
      </span>
      {children}
    </span>
  );
}
