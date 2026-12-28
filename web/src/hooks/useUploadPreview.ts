import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { localUpload } from "../stores/attachmentStore";
import { useAuthStore } from "../stores/authStore";
import { api } from "../transport/apiClient";

function useObjectUrl(blob: Blob | undefined): string | undefined {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    if (!blob) return;
    const next = URL.createObjectURL(blob);
    setUrl(next);
    return () => {
      URL.revokeObjectURL(next);
      setUrl(undefined);
    };
  }, [blob]);
  return url;
}

/**
 * A displayable URL for an attached image. Uses the file picked in this tab when
 * there is one, otherwise the gateway's copy (the API needs a bearer header, so an
 * <img> cannot point at it directly).
 */
export function useUploadPreview(
  { file, fileId }: { file?: File; fileId?: string },
  enabled: boolean,
): { url?: string; unavailable: boolean } {
  const token = useAuthStore((s) => s.token);
  const local = file ?? (fileId ? localUpload(fileId) : undefined);
  const stored = useQuery({
    queryKey: ["upload", fileId],
    queryFn: () => api.upload(token, fileId!),
    enabled: enabled && Boolean(fileId) && !local,
    staleTime: Infinity,
    gcTime: 10 * 60 * 1000, // image bytes: do not hold them for the app-wide day
    retry: 1,
  });
  return {
    url: useObjectUrl(local ?? stored.data),
    unavailable: !local && (!fileId || stored.isError),
  };
}
