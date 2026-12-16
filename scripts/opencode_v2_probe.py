#!/usr/bin/env python3
"""Read-only OpenCode V2 discovery probe. Output contains only redacted facts."""

import argparse
import base64
import http.client
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

MAX_BODY_BYTES = 8 * 1024 * 1024
SERVICE_FILE_BYTES = 16 * 1024
REQUEST_SECONDS = 5
STARTUP_SECONDS = 12
_VERSION = re.compile(r"(?:opencode\s+)?v?(\d+\.\d+\.\d+)")
_FLAGS = ("hostname", "port", "service", "stdio")


class ProbeError(Exception):
    """A fixed diagnostic code safe to include in output."""


@contextmanager
def deadline(seconds: float) -> Iterator[None]:
    """Bound the entire synchronous operation, including DNS and slow headers."""

    def expire(_signum: int, _frame: object) -> None:
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _origin(raw: str) -> SplitResult:
    try:
        url = urlsplit(raw)
        if (
            len(raw) > 2048
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or url.path not in ("", "/")
        ):
            raise ValueError
        _ = url.port
        if url.scheme == "https":
            return url
        if url.scheme == "http" and ipaddress.ip_address(url.hostname).is_loopback:
            return url
    except ValueError:
        pass
    raise ProbeError("invalid_origin")


def _get(
    url: SplitResult,
    path: str,
    password: str | None,
    *,
    timeout: float = REQUEST_SECONDS,
) -> tuple[int, object]:
    connection = (
        http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    )
    conn = connection(url.hostname, url.port, timeout=timeout)
    headers = {"Accept": "application/json"}
    if password is not None:
        encoded = base64.b64encode(f"opencode:{password}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {encoded}"
    try:
        with deadline(timeout):
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    return response.status, None
                if response.length is not None and response.length > MAX_BODY_BYTES:
                    raise ProbeError("response_too_large")
                body = response.read(MAX_BODY_BYTES + 1)
                if len(body) > MAX_BODY_BYTES:
                    raise ProbeError("response_too_large")
                if response.length:
                    raise ProbeError("truncated_response")
                if response.headers.get_content_type() != "application/json":
                    raise ProbeError("unexpected_content_type")
                return response.status, json.loads(body)
    except TimeoutError:
        raise ProbeError("request_timeout") from None
    except (ValueError, UnicodeError, RecursionError):
        raise ProbeError("malformed_json") from None
    except (OSError, http.client.HTTPException):
        raise ProbeError("transport_failure") from None
    finally:
        conn.close()


def _safe_version(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = _VERSION.fullmatch(value.strip())
    return match[1] if match else None


def _cli(binary: str, *args: str) -> str:
    try:
        result = subprocess.run(
            [binary, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=REQUEST_SECONDS,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise ProbeError("cli_unavailable") from None
    return result.stdout


def _service_details(path: Path) -> tuple[str, str]:
    try:
        with deadline(REQUEST_SECONDS), path.open("rb") as stream:
            raw = stream.read(SERVICE_FILE_BYTES + 1)
        if len(raw) > SERVICE_FILE_BYTES:
            raise ValueError
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise TypeError
        url, password = document.get("url"), document.get("password")
        if not isinstance(url, str) or not isinstance(password, str) or not password:
            raise ValueError
        return url, password
    except (OSError, TypeError, ValueError, RecursionError):
        raise ProbeError("invalid_service_file") from None


@contextmanager
def _spawn(binary: str) -> Iterator[tuple[SplitResult, str]]:
    """Own only this temporary process group and discard its logs and state."""
    with tempfile.TemporaryDirectory(prefix="opencode-v2-probe-") as directory:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        password = secrets.token_urlsafe(32)
        env = {
            name: os.environ[name]
            for name in ("HOME", "PATH", "LANG", "LC_ALL")
            if name in os.environ
        }
        env.update(
            OPENCODE_PASSWORD=password,
            XDG_DATA_HOME=directory,
            XDG_STATE_HOME=directory,
            XDG_CACHE_HOME=directory,
            XDG_CONFIG_HOME=directory,
        )
        try:
            child = subprocess.Popen(
                [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=directory,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            raise ProbeError("spawn_failed") from None
        try:
            url = _origin(f"http://127.0.0.1:{port}")
            until = time.monotonic() + STARTUP_SECONDS
            while child.poll() is None and (remaining := until - time.monotonic()) > 0:
                try:
                    status, info = _get(
                        url, "/api/info", password, timeout=min(remaining, REQUEST_SECONDS)
                    )
                except ProbeError as exc:
                    if exc.args[0] not in ("transport_failure", "request_timeout"):
                        raise
                else:
                    if status == 200:
                        if not isinstance(info, dict) or info.get("pid") != child.pid:
                            raise ProbeError("standalone_identity_mismatch")
                        yield url, password
                        return
                time.sleep(0.1)
            raise ProbeError("standalone_unavailable")
        finally:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=2)


def probe(url: SplitResult, password: str) -> dict[str, object]:
    unauthenticated, _ = _get(url, "/api/info", None)
    if unauthenticated != 401:
        raise ProbeError("expected_auth_challenge")
    authenticated, info = _get(url, "/api/info", password)
    if authenticated != 200:
        raise ProbeError("authenticated_info_rejected")
    version = _safe_version(info.get("version")) if isinstance(info, dict) else None
    if version is None or not version.startswith("2."):
        raise ProbeError("unexpected_server_version")
    config_status, config = _get(url, "/api/config", password)
    if config_status != 200 or not isinstance(config, list):
        raise ProbeError("unexpected_config_response")
    normalized = False
    mcp_present = False
    for entry in config:
        if not isinstance(entry, dict) or entry.get("type") not in ("document", "directory"):
            raise ProbeError("unexpected_config_response")
        if entry["type"] == "document":
            document = entry.get("info")
            if not isinstance(document, dict):
                raise ProbeError("unexpected_config_response")
            mcp = document.get("mcp")
            mcp_present |= "mcp" in document
            normalized |= isinstance(mcp, dict) and isinstance(mcp.get("servers"), dict)
    provider_status, providers = _get(url, "/api/provider", password)
    if (
        provider_status != 200
        or not isinstance(providers, dict)
        or not isinstance(providers.get("data"), list)
        or not isinstance(providers.get("location"), dict)
    ):
        raise ProbeError("unexpected_provider_response")
    return {
        "server_version": version,
        "routes": {
            "/api/info": authenticated,
            "/api/config": config_status,
            "/api/provider": provider_status,
        },
        "unauthenticated_info": unauthenticated,
        "config_entries": len(config),
        "mcp_config_present": mcp_present,
        "mcp_servers_normalized": normalized,
        "provider_count": len(providers["data"]),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--url", help="API origin, HTTPS or numeric loopback HTTP. Password from OPENCODE_PASSWORD."
    )
    target.add_argument(
        "--spawn", action="store_true", help="Start an isolated temporary loopback V2 server."
    )
    parser.add_argument("--binary", default="opencode", help="OpenCode executable to check.")
    default_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    parser.add_argument(
        "--service-file",
        type=Path,
        default=default_state / "opencode/service.json",
        help="Read URL and password from this file when there is no --url or --spawn.",
    )
    args = parser.parse_args()
    summary: dict[str, object] = {
        "ok": False,
        "max_body_bytes": MAX_BODY_BYTES,
        "request_seconds": REQUEST_SECONDS,
    }
    try:
        version = _safe_version(_cli(args.binary, "--version"))
        if version is None or not version.startswith("2."):
            raise ProbeError("expected_v2_cli")
        help_text = _cli(args.binary, "serve", "--help")
        flags = {flag: bool(re.search(rf"(?m)^\s*--{flag}\b", help_text)) for flag in _FLAGS}
        summary.update(cli_version=version, serve_flags=flags)
        if not all(flags.values()):
            raise ProbeError("missing_serve_flags")
        if args.spawn:
            with _spawn(args.binary) as (url, password):
                summary.update(probe(url, password))
        else:
            if args.url:
                url_value = args.url
                password = os.environ.get("OPENCODE_PASSWORD", "")
                if not password:
                    raise ProbeError("missing_password")
            else:
                url_value, password = _service_details(args.service_file)
            summary.update(probe(_origin(url_value), password))
        summary["ok"] = True
    except ProbeError as exc:
        summary["error"] = exc.args[0]
    print(json.dumps(summary, sort_keys=True))
    print(
        "OpenCode V2 probe passed." if summary["ok"] else "OpenCode V2 probe failed.",
        file=sys.stderr,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
