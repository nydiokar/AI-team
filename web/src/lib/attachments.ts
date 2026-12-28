/**
 * How attached files are written into, and read back out of, a message.
 *
 * The agent gets each file as a trailing `📎 File: \`uploads/<name>\`` line (the
 * gateway and Telegram write the same line). The UI shows files as files, so every
 * surface that renders a user message splits those lines off here.
 */
import type { SentFile } from "../domain/models";
import type { StagedFile } from "../transport/rawApi";

const FILE_LINE = /^📎 File: `([^`]+)`$/u;

export function withAttachments(text: string, paths: string[]): string {
  if (paths.length === 0) return text;
  const lines = paths.map((path) => `📎 File: \`${path}\``).join("\n");
  return text ? `${text}\n\n${lines}` : lines;
}

/** Split a message into what was typed and the paths of its files. */
export function splitAttachments(message: string): { text: string; paths: string[] } {
  const lines = message.trimEnd().split("\n");
  const paths: string[] = [];
  while (lines.length > 0) {
    const path = FILE_LINE.exec(lines[lines.length - 1])?.[1];
    if (!path) break;
    paths.unshift(path);
    lines.pop();
  }
  return paths.length ? { text: lines.join("\n").trimEnd(), paths } : { text: message, paths };
}

const baseName = (path: string) => path.split("/").pop() || path;

/** The files a message names, paired with the copies the gateway stored. */
export function sentFiles(message: string, stored: StagedFile[] = []): SentFile[] {
  return splitAttachments(message).paths.map((path) => {
    const name = baseName(path);
    return { name, fileId: stored.find((s) => s.filename === name)?.file_id };
  });
}

const extension = (name: string) => /\.([^.]+)$/.exec(name)?.[1].toLowerCase() ?? "";

/** Formats every current browser can draw in an <img>. */
export const isImage = (name: string) =>
  /^(png|jpe?g|gif|webp|avif|bmp)$/.test(extension(name));

export type FileKind = "document" | "sheet" | "code" | "archive" | "media" | "file";

const KINDS: [FileKind, RegExp][] = [
  ["document", /^(pdf|docx?|odt|rtf|txt|md|pptx?|epub)$/],
  ["sheet", /^(xlsx?|csv|tsv|ods|parquet)$/],
  ["archive", /^(zip|gz|tgz|tar|7z|rar|xz|bz2)$/],
  ["media", /^(mp[34]|mov|webm|mkv|wav|ogg|m4a|flac|heic|heif|svg|tiff?)$/],
  ["code", /^(tsx?|jsx?|py|rs|go|java|kt|swift|c|h|cpp|cs|rb|php|sh|sql|json|ya?ml|toml|xml|html?|css|log|ipynb|diff|patch)$/],
];

export const fileKind = (name: string): FileKind =>
  KINDS.find(([, pattern]) => pattern.test(extension(name)))?.[0] ?? "file";

/** "PDF", "MD"… — the short type shown under a file name. */
export const fileType = (name: string) => extension(name).slice(0, 5).toUpperCase() || "File";

export const formatSize = (bytes: number) =>
  bytes < 1024 * 1024
    ? `${Math.max(1, Math.round(bytes / 1024))} KB`
    : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
