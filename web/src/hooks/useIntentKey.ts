import { useRef } from "react";
import { ApiError, newIdempotencyKey } from "../transport/apiClient";

/**
 * One Idempotency-Key per intended action: sending the same arguments again after a
 * lost answer or a server error reuses it, so the gateway does not act twice. `settle`
 * drops it after success and after a 4xx: the gateway has then answered, and for an
 * unfinished request told the user to look before sending anew.
 */
export function useIntentKey() {
  const intent = useRef<{ args: string; key: string } | null>(null);
  return {
    keyFor(args: object): string {
      const serialized = JSON.stringify(args);
      if (intent.current?.args !== serialized) {
        intent.current = { args: serialized, key: newIdempotencyKey() };
      }
      return intent.current.key;
    },
    settle(error?: unknown): void {
      const answered = error instanceof ApiError && error.status >= 400 && error.status < 500;
      if (!error || answered) intent.current = null;
    },
  };
}
