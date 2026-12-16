"""Bounded llama-server requests and validation for private navigation metadata."""

import asyncio
import hashlib
import html
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

PROMPT_REVISION = "intent-v3"
PROMPT_SHA256 = "a53916f239504e16006268ef666cee7abdee63c9a36e4738fd1f04ccb67a84ce"
PROMPT_FILE_SHA256 = "2d31dcccd63b38ef26f3c7d74ba487b272b0d8d5be2b52003c943cedf7fd8790"
PROMPT_PATH = Path(__file__).resolve().parents[2] / "config/prompts/session-metadata/intent-v3.txt"
TARGETED_PROMPT_REVISION = "intent-v5"
TARGETED_PROMPT_SHA256 = "b6594fed4ebfa08754538a16cce4e8a45cb1f5763c39a9043739d62d1c4486cc"
TARGETED_PROMPT_FILE_SHA256 = "ff5dd02891a36383a9c65cc6b11dad7674015a28fe124a09168782ee52d6e21d"
CORRECTIVE_PROMPT_SHA256 = "a457fe5c6cab0ee18345586ef2ddf9f1ccb5dff295a6d2258dd8e1173651ec9b"
_CORRECTIVE_SUFFIX = (
    "\n\nFor this attempt, use the simplest complete sentence possible. "
    "Keep the summary under 95 characters by leaving out secondary work."
)
ORDINARY_PROMPT_SHA256 = "94d94e3d3c3d8e7b75f1a9dcc55304c3780c2a8b4de1dc0b35bc447a619ea27a"
ORDINARY_PROMPT_FILE_SHA256 = "c6463134c7b8673a4e556e604be7e0dbde89b388bf7852f6da7f272e67ddd26c"
ORDINARY_CORRECTIVE_SHA256 = "fa22f57abaa754d277f2743db390f8910b42390abc269c3f2c56d2847f768c8b"
_ORDINARY_CORRECTIVE_SUFFIX = "\n\nUse the shortest complete wording. Avoid all subordinate details and keep the summary under 95 characters."
GENERATION_POLICY = "intent-v7-v5-routing-1"
CONTEXT = 16384
OUTPUT_TOKENS = 192
MAX_SOURCE_BYTES = CONTEXT * 256
MAX_RESPONSE_BYTES = 512 * 1024
SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "summary": {"type": "string"}},
    "required": ["title", "summary"],
    "additionalProperties": False,
}
_SENSITIVE = re.compile(
    r"""(?ix)
    -----BEGIN\ [^-\n]*PRIVATE\ KEY-----[\s\S]*?(?:-----END\ [^-\n]*PRIVATE\ KEY-----|\Z)
    |\b(?:sk-[\w-]{10,}|gh[pousr]_[\w]{12,}|github_pat_[\w]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16})
    |\bPROMPT_SECRET_[A-Z0-9_]{8,}\b
    |\bBearer\s+[\w./+=-]{6,}
    |\b(?:api[_\ -]?key|access[_\ -]?token|password|secret(?:[_\ -]?(?:marker|value|key))?)
       ["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)
    |://[^/\s:@]+:[^/\s@]+@
    """
)
_MARKUP = re.compile(r"<\s*[/!?a-zA-Z][^>]*>")
_GENERIC_MANAGER = re.compile(
    r"manager (?:role activation|invocation|activation|role setup)", re.IGNORECASE
)


class Metadata(BaseModel):
    title: str
    summary: str


class MetadataFailure(Exception):
    def __init__(self, reason: str, *, transient: bool = False, corrective: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient
        self.corrective = corrective


def _checked_prompt(path: Path, file_hash: str, message_hash: str) -> str:
    raw = path.read_bytes()
    prompt = raw.decode("utf-8").strip()
    if (
        hashlib.sha256(raw).hexdigest() != file_hash
        or hashlib.sha256(prompt.encode()).hexdigest() != message_hash
    ):
        raise MetadataFailure("prompt_identity")
    return prompt


def prompt_text() -> str:
    return _checked_prompt(PROMPT_PATH, PROMPT_FILE_SHA256, PROMPT_SHA256)


def prompt_hash(*, targeted: bool, corrective: bool = False) -> str:
    if targeted:
        return CORRECTIVE_PROMPT_SHA256 if corrective else TARGETED_PROMPT_SHA256
    return ORDINARY_CORRECTIVE_SHA256 if corrective else ORDINARY_PROMPT_SHA256


def redact_source(source: str) -> str:
    source = _SENSITIVE.sub("[redacted]", source)
    return re.sub(r"<\|[^\s|<>]{1,60}\|>", "[template marker]", source)


def valid_display_text(value: str, limit: int) -> bool:
    return (
        0 < len(value) <= limit
        and any(ch.isalnum() for ch in value)
        and not any(unicodedata.category(ch).startswith("C") for ch in value)
        and not _MARKUP.search(html.unescape(value))
        and not _SENSITIVE.search(value)
    )


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def validate_completion(response: dict, model: str, *, manager_objective: bool) -> Metadata:
    if response.get("model") != model:
        raise MetadataFailure("unexpected_model", transient=True)
    try:
        choice = response["choices"][0]
        if choice["finish_reason"] != "stop" or choice["message"].get("reasoning_content"):
            raise MetadataFailure("incomplete_or_reasoning", corrective=True)
        data = json.loads(choice["message"]["content"], object_pairs_hook=_unique_fields)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
        raise MetadataFailure("invalid_json", corrective=True) from None
    if not isinstance(data, dict) or set(data) != {"title", "summary"}:
        raise MetadataFailure("invalid_fields", corrective=True)
    for field, limit in (("title", 60), ("summary", 160)):
        value = data[field]
        if not isinstance(value, str) or not valid_display_text(value.strip(" "), limit):
            raise MetadataFailure("invalid_display_text", corrective=True)
        data[field] = value.strip(" ")
    summary = data["summary"]
    if re.search(
        r"\b(?:and|or|but|without|with|for|to|by|the|of|including|while)$", summary, re.IGNORECASE
    ):
        raise MetadataFailure("incomplete_summary", corrective=True)
    if manager_objective and _GENERIC_MANAGER.fullmatch(data["title"]):
        raise MetadataFailure("suspected_semantic", corrective=True)
    return Metadata.model_validate(data)


class LlamaMetadataProvider:
    def __init__(self, base_url: str, model: str, key: str, timeout: float = 15) -> None:
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip("/") != "/v1"
            or not key
            or not model
            or not 1 <= timeout <= 120
        ):
            raise MetadataFailure("invalid_configuration")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._key = key
        self.timeout = timeout
        prompt_text()
        self.prompt = _checked_prompt(
            PROMPT_PATH.with_name("intent-v7.txt"),
            ORDINARY_PROMPT_FILE_SHA256,
            ORDINARY_PROMPT_SHA256,
        )
        self.targeted_prompt = _checked_prompt(
            PROMPT_PATH.with_name(f"{TARGETED_PROMPT_REVISION}.txt"),
            TARGETED_PROMPT_FILE_SHA256,
            TARGETED_PROMPT_SHA256,
        )
        self.corrective_prompt = self.targeted_prompt + _CORRECTIVE_SUFFIX
        self.ordinary_corrective_prompt = self.prompt + _ORDINARY_CORRECTIVE_SUFFIX
        for targeted, prompt in (
            (True, self.corrective_prompt),
            (False, self.ordinary_corrective_prompt),
        ):
            if hashlib.sha256(prompt.encode()).hexdigest() != prompt_hash(
                targeted=targeted, corrective=True
            ):
                raise MetadataFailure("prompt_identity")
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {key}"},
            follow_redirects=False,
            trust_env=False,
            timeout=timeout,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _request(self, path: str, payload: dict | None = None) -> dict:
        base = self.base_url if path in {"/models", "/chat/completions"} else self.base_url[:-3]
        try:
            async with asyncio.timeout(self.timeout):
                async with self.client.stream(
                    "GET" if payload is None else "POST",
                    base + path,
                    json=payload,
                    headers={"Accept-Encoding": "identity"},
                ) as response:
                    status = response.status_code
                    if status in {401, 403}:
                        raise MetadataFailure("authentication")
                    if status in {408, 429} or status >= 500:
                        raise MetadataFailure("provider_unavailable", transient=True)
                    if status != 200:
                        raise MetadataFailure("provider_contract")
                    body = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=8192):
                        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise MetadataFailure("response_too_large", corrective=True)
                        body.extend(chunk)
            decoded = json.loads(body)
        except (TimeoutError, httpx.TimeoutException):
            raise MetadataFailure("timeout", transient=True) from None
        except httpx.RequestError:
            raise MetadataFailure("provider_unavailable", transient=True) from None
        except (ValueError, RecursionError):
            raise MetadataFailure("invalid_provider_response", corrective=True) from None
        if not isinstance(decoded, dict):
            raise MetadataFailure("invalid_provider_response", corrective=True)
        return decoded

    def payload(
        self, source: str, *, corrective: bool = False, manager_objective: bool = False
    ) -> dict:
        system = self.targeted_prompt if manager_objective else self.prompt
        if corrective:
            system = (
                self.corrective_prompt if manager_objective else self.ordinary_corrective_prompt
            )
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": source},
            ],
            "temperature": 0,
            "seed": 42,
            "max_tokens": OUTPUT_TOKENS,
            "cache_prompt": False,
            "response_format": {"type": "json_object", "schema": SCHEMA},
        }

    def _model_meta(self, response: dict) -> dict | None:
        entries = response.get("data")
        if not isinstance(entries, list):
            raise MetadataFailure("provider_contract")
        entry = next(
            (item for item in entries if isinstance(item, dict) and item.get("id") == self.model),
            None,
        )
        if entry is None:
            raise MetadataFailure("unknown_model", transient=True)
        meta = entry.get("meta")
        if meta is not None and not isinstance(meta, dict):
            raise MetadataFailure("provider_contract")
        return meta

    def _verify_runtime(self, meta: dict) -> None:
        if meta.get("n_ctx") != CONTEXT:
            raise MetadataFailure("runtime_context")
        if self.model == "qwen35-4b" and (
            meta.get("ftype") != "Q4_K - Medium" or meta.get("n_params") != 4205751296
        ):
            raise MetadataFailure("model_configuration")

    async def generate(
        self, source: str, *, manager_objective: bool = False, corrective: bool = False
    ) -> Metadata:
        if len(source.encode()) > MAX_SOURCE_BYTES:
            raise MetadataFailure("capacity")
        models = await self._request("/models")
        meta = self._model_meta(models)
        if meta is not None:
            self._verify_runtime(meta)
        payload = self.payload(
            redact_source(source.replace(self._key, "[redacted]")),
            corrective=corrective,
            manager_objective=manager_objective,
        )
        template = await self._request(
            "/apply-template", {"model": self.model, "messages": payload["messages"]}
        )
        if meta is None:
            # Routers expose sleeping aliases before their model metadata is available.
            meta = self._model_meta(await self._request("/models"))
            if meta is None:
                raise MetadataFailure("provider_loading", transient=True)
            self._verify_runtime(meta)
        if not isinstance(template.get("prompt"), str):
            raise MetadataFailure("provider_contract")
        tokenization = await self._request(
            "/tokenize",
            {"model": self.model, "content": template["prompt"], "add_special": True},
        )
        tokens = tokenization.get("tokens")
        if (
            not isinstance(tokens, list)
            or not tokens
            or any(type(token) is not int for token in tokens)
        ):
            raise MetadataFailure("provider_contract")
        if len(tokens) + OUTPUT_TOKENS > CONTEXT:
            raise MetadataFailure("capacity")
        response = await self._request("/chat/completions", payload)
        usage = response.get("usage")
        if not isinstance(usage, dict) or usage.get("prompt_tokens") != len(tokens):
            raise MetadataFailure("token_count_mismatch")
        metadata = validate_completion(response, self.model, manager_objective=manager_objective)
        if self._key in metadata.title or self._key in metadata.summary:
            raise MetadataFailure("sensitive_output", corrective=True)
        return metadata
