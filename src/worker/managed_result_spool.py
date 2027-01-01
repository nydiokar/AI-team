"""A82 Stage 3 — managed (protocol-1) result spool for the carrier/worker.

Design §6 / packet §7: a managed turn's result is a **completed delivery
obligation**, not queued execution intent. It must be persisted to a bounded,
carrier-local store BEFORE the result POST, replayed on boot and after transient
failures, and removed ONLY on a durable accepted/stale **receipt that matches the
task AND claim token** — never merely because an HTTP timeout elapsed or any 2xx
arrived. A result over the envelope cap is delivered CUT only after its complete
copy is durably kept as an artifact, and every cut field says so: never without
the full copy kept and the cut shown. When that copy or the cut envelope cannot be
written, and on any other disk failure, a VISIBLE recovery obligation remains.

Initial bounds (design §6):
  * 8 MiB serialized envelope per result;
  * 128 MiB retained envelopes per carrier;
  * 2 concurrent result-delivery requests (enforced by the caller's semaphore).

Storage: under carrier state (``<state_dir>/managed_result_spool``), each envelope
a file ``<task_id>.<claim_token>.json`` written 0600 via atomic temp+replace. Only
VALIDATED task/token identifiers are used for paths (never client-supplied paths).

This module is deliberately transport-free: it knows nothing about HTTP. The
worker reserves an envelope allowance before start, spools before POST, and calls
:meth:`prune_on_receipt` only with a receipt it has independently parsed.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.services.result_text import extract_usage_from_ndjson

logger = logging.getLogger("worker.managed_result_spool")

# --- bounds (design §6) --------------------------------------------------- #
MAX_ENVELOPE_BYTES = 8 * 1024 * 1024  # 8 MiB per serialized result
MAX_RETAINED_BYTES = 128 * 1024 * 1024  # 128 MiB retained per carrier
MAX_CONCURRENT_DELIVERIES = 2  # informational; caller enforces
MAX_DEAD_LETTERS = 256  # m3: bounded dead-letter count
MAX_OVERSIZE_ARTIFACT_BYTES = 128 * 1024 * 1024
# The server's own limit on this field (``ManagedResultPayload``), in characters.
RAW_STDERR_MAX_CHARS = 1024 * 1024
RESOLVED_SUFFIX = ".resolved"

# Validated identifier syntax for spool paths — reject anything that could
# escape the spool dir or collide. Task/token ids are server-minted opaque
# strings; a defensive whitelist is cheap insurance against a poisoned payload.
_SAFE_ID = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")


class ResultSpoolError(RuntimeError):
    """A spool operation could not be completed durably (disk full, oversize,
    invalid id). NEVER swallowed into a false 'accepted' — the caller must hold
    the ownership obligation visible for recovery."""


class OversizeResultError(ResultSpoolError):
    """The serialized result exceeds the transport envelope byte cap."""


@dataclass(frozen=True)
class SpoolReservation:
    """An allowance to spool exactly one result envelope of up to ``nbytes``.

    Reserved BEFORE the backend turn starts (design §6: "reserve one envelope
    allowance before start; if reservation is unavailable, leave pending rather
    than run and discard"). Holds no OS resource — it is a byte-budget grant the
    caller redeems with :meth:`ManagedResultSpool.commit`.
    """

    task_id: str
    claim_token: str
    nbytes: int


def wire_json(body: Any) -> bytes:
    """The bytes a carrier sends, and measures, for a request body: UTF-8 JSON.

    A lone surrogate has no UTF-8 form: a split pair is joined and a lone one
    becomes U+FFFD. Valid text is unchanged."""
    text: str = json.dumps(body, ensure_ascii=False)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        joined: str = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        return joined.encode("utf-8")


def _file_bytes(text: str) -> bytes:
    """JSON text for a state file, lossless: a surrogate stays a JSON escape."""
    return text.encode("utf-8", "backslashreplace")


def _fitting_text(text: str, marker: str, allow: int, *, tail: bool = False) -> str:
    """The most of ``text`` (its head, or its ``tail``) that encodes within
    ``allow`` bytes together with ``marker``. Cuts between characters."""

    def cut(n: int) -> str:
        if tail:
            return f"{marker}\n{text[len(text) - n :]}"
        return f"{text[:n]}\n\n{marker}"

    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if len(wire_json(cut(mid))) <= allow:
            low = mid
        else:
            high = mid - 1
    return cut(low)


def _without_result_text(line: str) -> str | None:
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or "result" not in event:
        return None
    del event["result"]
    return json.dumps(event, ensure_ascii=False)


def _fitting_ndjson(text: str, marker: str, allow: int) -> str:
    """Whole NDJSON lines of ``text`` within ``allow`` encoded bytes, after a
    marker line. The last line (the terminal record) is taken first, then error
    and rate-limit events, then the newest. A record too large for what is left
    keeps its fields without the reply text."""
    lines: list[str] = [line for line in text.split("\n") if line.strip()]
    head: str = json.dumps({"type": "ai_team_truncated", "message": marker}, ensure_ascii=False)
    left: int = allow - len(wire_json(head))
    errors = ('"rate_limit_event"', '"is_error": true', '"is_error":true', '"error"')
    order: list[int] = sorted(
        range(len(lines)),
        key=lambda i: (i != len(lines) - 1, not any(m in lines[i] for m in errors), -i),
    )
    kept: dict[int, str] = {}
    for index in order:
        line: str | None = lines[index]
        # One encoded line plus the escaped newline before it.
        if len(wire_json(line)) > left:
            line = _without_result_text(lines[index])
        if line is not None and len(wire_json(line)) <= left:
            kept[index] = line
            left -= len(wire_json(line))
    return "\n".join([head, *(kept[i] for i in sorted(kept))])


def _fitting_items(items: list[str], marker: str, allow: int) -> list[str]:
    left: int = allow - len(wire_json([marker]))
    kept: list[str] = []
    for item in items:
        cost: int = len(wire_json(item)) + 2
        if cost > left:
            if not kept:
                kept.append(_fitting_text(item, "[cut]", left - 2))
            break
        kept.append(item)
        left -= cost
    return [*kept, marker]


def bound_envelope(
    envelope: dict[str, Any], *, max_bytes: int, node_id: str, artifact_name: str
) -> dict[str, Any]:
    """A copy of ``envelope`` that fits ``max_bytes`` on the wire, for a result
    whose complete copy is already kept. Raw diagnostics are cut before the reply,
    each cut field names the original size, the node and the artifact, and the
    success state is untouched. Raises :class:`OversizeResultError` if it still
    does not fit."""
    out: dict[str, Any] = json.loads(wire_json(envelope))
    # The server reads usage from raw_stdout when the envelope has none.
    if not out.get("usage"):
        usage = extract_usage_from_ndjson(str(out.get("raw_stdout") or ""))
        if usage:
            out["usage"] = usage
    original: dict[str, Any] = dict(out)

    def marker(field: str) -> str:
        value: Any = original[field]
        unit: str = "chars" if isinstance(value, str) else "items"
        return (
            f"[{field} cut to fit the result limit: original {len(value)} {unit}, "
            f"{len(wire_json(value))} bytes; full copy on node {node_id}, "
            f"artifact {artifact_name}]"
        )

    stderr: str = out.get("raw_stderr") or ""
    if len(stderr) > RAW_STDERR_MAX_CHARS:
        note: str = marker("raw_stderr")
        keep: int = RAW_STDERR_MAX_CHARS - len(note) - 1
        out["raw_stderr"] = f"{note}\n{stderr[-keep:]}"
    for field in ("raw_stderr", "raw_stdout", "files_modified", "errors", "output"):
        excess: int = len(wire_json(out)) - max_bytes
        if excess <= 0:
            break
        value: Any = out.get(field)
        if not value:
            continue
        allow: int = len(wire_json(value)) - excess
        cut: Any
        if field == "raw_stderr":
            cut = _fitting_text(value, marker(field), allow, tail=True)
        elif field == "raw_stdout":
            cut = _fitting_ndjson(value, marker(field), allow)
        elif field == "output":
            cut = _fitting_text(value, marker(field), allow)
        else:
            cut = _fitting_items(value, marker(field), allow)
        if len(wire_json(cut)) < len(wire_json(value)):
            out[field] = cut
    size: int = len(wire_json(out))
    if size > max_bytes:
        raise OversizeResultError(f"bounded result envelope {size}B still exceeds {max_bytes}B")
    return out


def _fsync_dir(path: Path) -> None:
    """fsync a directory so a completed rename survives power loss (m4)."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(dir_path: Path, final: Path, body: dict[str, Any]) -> None:
    """0600 temp + fsync + atomic replace + dir fsync."""
    dir_path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dir_path, 0o700)
    except OSError:
        pass
    data = _file_bytes(json.dumps(body, ensure_ascii=False, separators=(",", ":")))
    fd, tmp = tempfile.mkstemp(dir=str(dir_path), prefix=".spool-", suffix=".tmp")
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, final)
    _fsync_dir(dir_path)


def _clean_orphan_tmps(dir_path: Path) -> int:
    """Remove ``.spool-*.tmp`` left by a crash mid-write (never a committed
    envelope — those are only visible after the atomic rename). Returns count."""
    n = 0
    if not dir_path.exists():
        return 0
    for p in dir_path.glob(".spool-*.tmp"):
        try:
            p.unlink()
            n += 1
        except OSError:
            pass
    return n


def _rotate(paths: list[Path], after: str | None) -> list[Path]:
    """[M2] Start AFTER the given id (task id prefix of the file name) and wrap
    around — bounded batches then cycle through every record, so a stuck head
    can never starve later ones."""
    if not after:
        return paths
    split = next((i for i, p in enumerate(paths) if p.name.split(".", 1)[0] > after), len(paths))
    return paths[split:] + paths[:split]


def _validate_id(kind: str, value: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.match(value):
        raise ResultSpoolError(f"invalid {kind} for spool path: {value!r}")
    return value


class ManagedResultSpool:
    """Bounded carrier-local spool of managed result envelopes.

    Thread-affinity: intended to be driven from the worker's asyncio loop thread;
    file operations are synchronous and cheap. It keeps no in-memory copy of
    envelope bodies beyond the current operation (design §8: worker spool contents
    are not all loaded in memory).
    """

    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        *,
        max_envelope_bytes: int = MAX_ENVELOPE_BYTES,
        max_retained_bytes: int = MAX_RETAINED_BYTES,
    ) -> None:
        self.dir = Path(state_dir) / "managed_result_spool"
        self.max_envelope_bytes = int(max_envelope_bytes)
        self.max_retained_bytes = int(max_retained_bytes)
        # [A82 Stage 3 rework, M2] Outstanding pre-start reservations, keyed by
        # (task_id, claim_token). Counted against the retained budget so N
        # concurrent turns cannot each pass the check and then overrun it.
        self._reserved: dict[tuple[str, str], int] = {}

    # --- filesystem helpers ---------------------------------------------- #
    def _ensure_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass

    def _path(self, task_id: str, claim_token: str) -> Path:
        return (
            self.dir
            / f"{_validate_id('task_id', task_id)}.{_validate_id('claim_token', claim_token)}.json"
        )

    @property
    def dead_dir(self) -> Path:
        return self.dir.parent / "managed_result_dead"

    def _retained_bytes(self) -> int:
        total = 0
        for d in (self.dir, self.dead_dir):
            if not d.exists():
                continue
            for p in d.glob("*.json"):
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def clean_orphan_tmps(self) -> int:
        """Boot hygiene (m4): drop crash-orphaned temp files; returns count."""
        return _clean_orphan_tmps(self.dir)

    def discard(self, task_id: str, claim_token: str) -> None:
        """Drop a spooled envelope whose attempt the server definitively refused
        and whose recovery hold is acknowledged (it backs no obligation)."""
        try:
            self._path(task_id, claim_token).unlink(missing_ok=True)
            _fsync_dir(self.dir)
        except OSError:
            logger.warning("event=managed_spool_discard_failed task_id=%s", task_id)

    def retire_dead_letter(self, task_id: str, claim_token: str) -> None:
        """[M2] Exit for a dead letter: once the server has ACKNOWLEDGED the
        attempt's recovery hold, the refused envelope no longer backs any
        obligation — delete it (it leaves the retained budget). The small
        ``.reason`` record stays as the audit trace, itself bounded."""
        try:
            (self.dead_dir / self._path(task_id, claim_token).name).unlink(missing_ok=True)
            reasons = sorted(self.dead_dir.glob("*.json.reason"), key=lambda p: p.stat().st_mtime)
            for old in reasons[:-MAX_DEAD_LETTERS]:
                old.unlink(missing_ok=True)
        except OSError:
            logger.warning("event=managed_dead_letter_retire_failed task_id=%s", task_id)

    def dead_letter(self, task_id: str, claim_token: str, reason: str) -> bool:
        """[m3] Move an envelope the server DEFINITIVELY refused (4xx) out of the
        replay queue into a bounded dead-letter dir (it still counts against the
        retained budget, so a pile-up stops new managed claims rather than
        growing without bound). Returns False if the dead-letter dir is full
        (the envelope then stays in the spool — never deleted)."""
        src = self._path(task_id, claim_token)
        if not src.exists():
            return True
        try:
            self.dead_dir.mkdir(parents=True, exist_ok=True)
            if len(list(self.dead_dir.glob("*.json"))) >= MAX_DEAD_LETTERS:
                logger.error("event=managed_dead_letter_full task_id=%s", task_id)
                return False
            os.replace(src, self.dead_dir / src.name)
            _atomic_write_json(
                self.dead_dir,
                self.dead_dir / (src.name + ".reason"),
                {"task_id": task_id, "reason": (reason or "")[:500]},
            )
            _fsync_dir(self.dir)
        except OSError:
            logger.warning("event=managed_dead_letter_failed task_id=%s", task_id, exc_info=True)
            return False
        return True

    # --- reservation (design §6: reserve BEFORE start) ------------------- #
    def reserve(self, task_id: str, claim_token: str, nbytes: int) -> SpoolReservation | None:
        """Reserve a single-envelope allowance, or ``None`` if unavailable.

        Returns ``None`` (leave the turn PENDING, do not run) when either the
        estimated size exceeds the per-envelope cap or the retained budget cannot
        fit it. Never raises for a full spool — a missing reservation is a normal
        back-pressure signal, not an error.
        """
        _validate_id("task_id", task_id)
        _validate_id("claim_token", claim_token)
        nbytes = max(0, int(nbytes))
        if nbytes > self.max_envelope_bytes:
            return None
        key = (task_id, claim_token)
        if key in self._reserved:
            # Idempotent for the same attempt (a repeated start of one claim).
            return SpoolReservation(
                task_id=task_id, claim_token=claim_token, nbytes=self._reserved[key]
            )
        # Reserve against the retained footprint PLUS every outstanding
        # reservation plus this envelope.
        outstanding = sum(self._reserved.values())
        if self._retained_bytes() + outstanding + max(nbytes, 1) > self.max_retained_bytes:
            return None
        self._reserved[key] = max(nbytes, 1)
        return SpoolReservation(task_id=task_id, claim_token=claim_token, nbytes=nbytes)

    def release_reservation(self, task_id: str, claim_token: str) -> None:
        """Return an unused reservation (the turn never started / was released)."""
        self._reserved.pop((task_id, claim_token), None)

    def reserved_bytes(self) -> int:
        return sum(self._reserved.values())

    # --- commit (spool BEFORE the result POST) --------------------------- #
    def commit(self, task_id: str, claim_token: str, envelope: dict[str, Any]) -> Path:
        """Durably write the result envelope 0600 via atomic temp+replace.

        Raises :class:`OversizeResultError` if the serialized envelope exceeds the
        per-envelope cap (the caller preserves the full artifact elsewhere and
        holds the recovery obligation), or :class:`ResultSpoolError` on a disk
        write failure (a visible recovery obligation — never a false ack).
        """
        body = {
            "task_id": _validate_id("task_id", task_id),
            "claim_token": _validate_id("claim_token", claim_token),
            "envelope": envelope,
        }
        # m3: size with the SAME serialization the carrier puts on the wire
        # (`_HTTP.post` = `wire_json`), so an envelope that fits here also fits
        # the server's byte cap.
        wire_bytes = len(wire_json(envelope))
        if wire_bytes > self.max_envelope_bytes:
            raise OversizeResultError(
                f"managed result envelope {wire_bytes}B exceeds cap "
                f"{self.max_envelope_bytes}B (task={task_id})"
            )
        if len(envelope.get("raw_stderr") or "") > RAW_STDERR_MAX_CHARS:
            raise OversizeResultError(
                f"managed result raw_stderr exceeds {RAW_STDERR_MAX_CHARS} chars (task={task_id})"
            )
        data = _file_bytes(json.dumps(body, ensure_ascii=False))
        try:
            self._ensure_dir()
        except OSError as e:
            raise ResultSpoolError(f"failed to create spool dir for {task_id}: {e}") from e
        final = self._path(task_id, claim_token)
        try:
            fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix=".spool-", suffix=".tmp")
            # The stream writes all of ``data`` or raises; a bare write may not.
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)  # atomic on POSIX
            _fsync_dir(self.dir)  # m4: make the rename itself durable
            # The envelope now occupies retained bytes; drop its reservation.
            self._reserved.pop((task_id, claim_token), None)
        except OSError as e:
            # Disk-write failure leaves a visible recovery obligation; it CANNOT
            # produce a successful ack (design §6).
            raise ResultSpoolError(f"failed to spool managed result for {task_id}: {e}") from e
        return final

    def preserve_oversize(
        self,
        task_id: str,
        claim_token: str,
        envelope: dict[str, Any],
    ) -> Path:
        """Keep the complete result for the operator when it is too large to POST.

        It bars new managed claims until it is resolved: at once when a cut
        envelope is spooled, by the operator otherwise. The file is
        separate from replayable envelopes so boot replay cannot send it through
        the bounded result route. Its name contains no raw claim credential.
        """
        final: Path = self.oversize_artifact_path(task_id, claim_token)
        artifact_dir: Path = final.parent
        tmp: str | None = None
        try:
            artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(artifact_dir, 0o700)
            # Unresolved artifacts are never evicted; resolved ones are (below).
            retained: int = sum(p.stat().st_size for p in artifact_dir.glob("*.json"))
            available: int = MAX_OVERSIZE_ARTIFACT_BYTES - retained
            if available <= 0:
                raise ResultSpoolError("oversize recovery artifact budget exhausted")
            # The existing boot cleanup scans root .spool-*.tmp files. Keeping
            # the temporary file there also bounds crash leftovers on restart.
            self._ensure_dir()
            fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix=".spool-", suffix=".tmp")
            with os.fdopen(fd, "wb") as stream:
                written: int = 0
                for part in json.JSONEncoder(ensure_ascii=False).iterencode(envelope):
                    data: bytes = _file_bytes(part)
                    written += len(data)
                    if written > available:
                        raise ResultSpoolError("oversize recovery artifact exceeds carrier budget")
                    stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)
            _fsync_dir(artifact_dir)
            _fsync_dir(self.dir)  # the oversize directory may be new
            self._evict_resolved_oversize(artifact_dir)
            return final
        except (OSError, TypeError, ValueError) as exc:
            raise ResultSpoolError(
                f"failed to preserve oversize result for {task_id}: {exc}"
            ) from exc
        finally:
            if tmp is not None and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def oversize_artifact_path(self, task_id: str, claim_token: str) -> Path:
        """Deterministic artifact path for one attempt (recorded in the claim
        record BEFORE the write, so a crash mid-write still leaves a held,
        operator-visible obligation). Contains no raw claim credential."""
        _validate_id("task_id", task_id)
        _validate_id("claim_token", claim_token)
        digest: str = hashlib.sha256(claim_token.encode("utf-8")).hexdigest()[:24]
        return self.dir / "oversize" / f"{task_id}.{digest}.json"

    def resolve_oversize(self, artifact: Path) -> bool:
        """The attempt was resolved (operator / server-terminal), or its cut
        result is durably spooled: the artifact
        stops barring claims but is RETAINED (``*.resolved``) until a later
        artifact needs its budget. Returns True iff an artifact was resolved."""
        path: Path = Path(artifact)
        if path.parent != self.dir / "oversize" or path.suffix != ".json":
            return False
        try:
            os.replace(path, path.with_name(path.name + RESOLVED_SUFFIX))
            _fsync_dir(path.parent)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ResultSpoolError(
                f"failed to resolve oversize artifact {path.name}: {exc}"
            ) from exc
        return True

    def _evict_resolved_oversize(self, artifact_dir: Path) -> None:
        """Keep the whole oversize dir within ``MAX_OVERSIZE_ARTIFACT_BYTES`` by
        dropping RESOLVED artifacts oldest-first (unresolved ones never)."""
        resolved: list[Path] = sorted(
            artifact_dir.glob("*.json.resolved"),
            key=lambda p: p.stat().st_mtime,
        )
        total: int = sum(p.stat().st_size for p in artifact_dir.iterdir() if p.is_file())
        for old in resolved:
            if total <= MAX_OVERSIZE_ARTIFACT_BYTES:
                break
            size: int = old.stat().st_size
            total -= size
            old.unlink()
            logger.warning(
                "event=managed_oversize_artifact_evicted name=%s bytes=%d", old.name, size
            )

    def has_oversize_artifacts(self) -> bool:
        """An unresolved recovery file survives restart and bars new claims."""
        return any((self.dir / "oversize").glob("*.json"))

    # --- receipt-matched pruning (NEVER on bare timeout/2xx) ------------- #
    @staticmethod
    def receipt_matches(receipt: Any, task_id: str, claim_token: str) -> bool:
        """True iff ``receipt`` is a durable accepted/stale receipt that matches
        BOTH the task id and the claim token (design §6).

        A bare HTTP timeout, a 2xx with no body, or a receipt for a different
        task/token does NOT match — the spooled envelope survives for replay.
        """
        if not isinstance(receipt, dict):
            return False
        status = str(receipt.get("status", "")).lower()
        if status not in ("accepted", "accepted (stale)", "stale", "acknowledged"):
            return False
        if str(receipt.get("task_id", "")) != str(task_id):
            return False
        # Token match is mandatory: a receipt must prove it acknowledged THIS
        # attempt, not merely that the task id is terminal from another attempt.
        return str(receipt.get("claim_token", "")) == str(claim_token)

    def prune_on_receipt(self, task_id: str, claim_token: str, receipt: Any) -> bool:
        """Remove the spooled envelope ONLY if ``receipt`` matches task+token.

        Returns True if a matching receipt pruned the envelope; False otherwise
        (the envelope is retained for replay). Idempotent — a missing file is a
        no-op success once the receipt matched.
        """
        if not self.receipt_matches(receipt, task_id, claim_token):
            return False
        try:
            self._path(task_id, claim_token).unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "event=managed_spool_prune_failed task_id=%s (retained for replay)",
                task_id,
            )
            return False
        return True

    # --- boot / transient-failure replay --------------------------------- #
    def list_spooled(
        self, limit: int | None = None, after: str | None = None
    ) -> list[tuple[str, str, dict[str, Any]]]:
        """Return ``(task_id, claim_token, envelope)`` for every retained result.

        Reads one envelope at a time (bounded replay batches — the caller iterates
        and delivers). A malformed/foreign file is skipped, not fatal.
        """
        out: list[tuple[str, str, dict[str, Any]]] = []
        for item in self.iter_spooled(after):
            if limit is not None and len(out) >= limit:
                break
            out.append(item)
        return out

    def iter_spooled(self, after: str | None = None) -> Iterator[tuple[str, str, dict[str, Any]]]:
        """[A82 Stage 7] Lazily yield ``(task_id, claim_token, envelope)``, one
        file read per step — a full pass (boot replay) holds one envelope at a
        time, never the whole retained budget."""
        if not self.dir.exists():
            return
        for p in _rotate(sorted(self.dir.glob("*.json")), after):
            try:
                body = json.loads(p.read_text(encoding="utf-8"))
                tid = str(body["task_id"])
                tok = str(body["claim_token"])
                env = body["envelope"]
            except Exception:
                logger.warning("event=managed_spool_unreadable path=%s (skipped)", p.name)
                continue
            yield (tid, tok, env)


class ManagedClaimStore:
    """[A82 Stage 3 rework, B2] Durable record of every managed attempt this
    carrier holds, written AT CLAIM TIME (before start) under carrier state
    (``<state_dir>/managed_claims/<task_id>.json``, 0600, atomic + dir fsync)
    and removed ONLY on a durable receipt / acknowledged release / resolved
    recovery. It survives a crash so a restarted carrier can always move every
    held row (no token lives only in memory).

    ``invoked`` is a WRITE-AHEAD flag: set durably BEFORE the backend is
    called, so ``invoked == False`` is proof the backend never ran for that
    attempt."""

    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.dir = Path(state_dir) / "managed_claims"

    def _path(self, task_id: str) -> Path:
        return self.dir / f"{_validate_id('task_id', task_id)}.json"

    def put(self, task_id: str, record: dict[str, Any]) -> None:
        _validate_id("claim_token", str(record.get("claim_token", "")))
        try:
            _atomic_write_json(self.dir, self._path(task_id), {**record, "task_id": task_id})
        except OSError as e:
            raise ResultSpoolError(f"failed to persist managed claim {task_id}: {e}") from e

    def update(self, task_id: str, **fields: Any) -> dict[str, Any]:
        rec = self.get(task_id) or {}
        rec.update(fields)
        self.put(task_id, rec)
        return rec

    def get(self, task_id: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._path(task_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def remove(self, task_id: str) -> None:
        try:
            self._path(task_id).unlink(missing_ok=True)
            _fsync_dir(self.dir)
        except OSError:
            logger.warning("event=managed_claim_remove_failed task_id=%s", task_id)

    def list(
        self, limit: int | None = None, after: str | None = None
    ) -> builtins.list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.dir.exists():
            return out
        for p in _rotate(sorted(self.dir.glob("*.json")), after):
            if limit is not None and len(out) >= limit:
                break
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                logger.warning("event=managed_claim_unreadable path=%s", p.name)
        return out

    def clean_orphan_tmps(self) -> int:
        return _clean_orphan_tmps(self.dir)
