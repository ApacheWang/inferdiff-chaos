"""Load recorded SSE wire frames without retaining trace request metadata.

Replay restores what the recorder saved. Bytes the recorder omitted (such as
standalone heartbeats) or redacted cannot be recovered from the trace.
"""

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from threading import TIMEOUT_MAX
from urllib.parse import SplitResult, parse_qsl, quote, quote_plus, unquote, urlsplit

_SCHEMA_VERSION = "inferdiff.trace.v1"
_ENDPOINTS = {
    "/chat/completions": "/v1/chat/completions",
    "/responses": "/v1/responses",
    "/messages": "/v1/messages",
}
_GEMINI_SSE = re.compile(r"/v1(?:beta)?/models/[^/]+:streamGenerateContent\Z")
_SENSITIVE_HEADER = re.compile(r"auth|api[-_]?key|token|secret|cookie|password|passwd|credential")
_REDACTED = re.compile(r"(?:[\w-]+ )?(?:\$?REDACTED_sha256:[a-f0-9]{8}|\[redacted\])\Z", re.I)
_SAFE_QUERY_KEYS = {"api-version", "version", "alt", "stream"}


@dataclass(frozen=True, slots=True)
class Replay:
    path: str
    frames: tuple[tuple[float, bytes], ...]  # (delay in seconds, original wire bytes)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON object keys.")
    return obj


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite, non-negative number.")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field} must be a finite, non-negative number.")
    return number


def _endpoint(path: str) -> str:
    path = path.rstrip("/")
    for suffix, endpoint in _ENDPOINTS.items():
        if path.endswith(suffix):
            return endpoint
    gemini = _GEMINI_SSE.search(path)
    if gemini:
        return gemini[0]
    raise ValueError("Replay trace must target a supported SSE inference endpoint.")


def _secret_pattern(request: dict, url: SplitResult) -> re.Pattern[str] | None:
    secrets = {unquote(value) for value in (url.username, url.password) if value}
    secrets.update(value for key, value in parse_qsl(url.query) if key.lower() not in _SAFE_QUERY_KEYS)
    for field in ("headers", "headers_redacted"):
        headers = request.get(field)
        if not isinstance(headers, dict):
            continue
        for name, value in headers.items():
            name = name.strip().lower()
            if not isinstance(value, str) or not _SENSITIVE_HEADER.search(name):
                continue
            value = value.strip()
            if _REDACTED.fullmatch(value):
                continue
            secrets.add(value)
            if "authorization" in name:
                secrets.update(value.split(maxsplit=1)[1:])
            if name in {"cookie", "set-cookie"}:
                cookies = value.split(";") if name == "cookie" else [value.split(";", 1)[0]]
                secrets.update(cookie.partition("=")[2].strip().strip('"') for cookie in cookies)

    variants = set()
    for secret in secrets:
        if secret and not _REDACTED.fullmatch(secret):
            variants.update((
                secret,
                quote(secret, errors="surrogatepass"),
                quote(secret, safe="", errors="surrogatepass"),
                quote_plus(secret, errors="surrogatepass"),
            ))
            variants.update(json.dumps(secret, ensure_ascii=ascii_only)[1:-1] for ascii_only in (True, False))
    if not variants:
        return None
    return re.compile("|".join(map(re.escape, variants)))


def _read_header(record: dict) -> tuple[str, re.Pattern[str] | None]:
    if record.get("type") != "header" or record.get("schema_version") != _SCHEMA_VERSION:
        raise ValueError("Replay trace must start with an inferdiff.trace.v1 header.")
    request = record.get("request")
    if not isinstance(request, dict) or request.get("method") != "POST" or not isinstance(request.get("url"), str):
        raise ValueError("Replay trace header must contain a POST request URL.")
    if record.get("dialect") == "ollama-ndjson":
        raise ValueError("Replay trace must contain SSE frames.")
    try:
        url = urlsplit(request["url"])
    except ValueError:
        raise ValueError("Replay trace has an invalid request URL.") from None
    return _endpoint(url.path), _secret_pattern(request, url)


def load_replay(trace_path: str | Path, speed: float = 1.0) -> Replay:
    """Read one complete inferdiff JSONL capture and scale its frame delays."""
    speed = _number(speed, "Replay speed")
    endpoint = None
    secret_pattern = None
    frames = []
    complete = False
    try:
        with Path(trace_path).open("rb") as trace:
            for lineno, line in enumerate(trace, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object)
                except (ValueError, RecursionError):
                    raise ValueError(f"Replay trace line {lineno} is not valid UTF-8 JSON.") from None
                if not isinstance(record, dict) or complete:
                    raise ValueError(f"Unexpected replay trace record on line {lineno}.")
                if endpoint is None:
                    endpoint, secret_pattern = _read_header(record)
                elif record.get("type") == "summary":
                    count = record.get("total_frames")
                    if type(count) is not int or count != len(frames):
                        raise ValueError("Replay trace frame count does not match its summary.")
                    complete = True
                elif record.get("type") == "frame" and isinstance(record.get("raw_wire"), str):
                    wire = record["raw_wire"]
                    if secret_pattern is not None and secret_pattern.search(wire):
                        raise ValueError(f"Replay trace line {lineno} contains a reflected request credential.")
                    try:
                        wire_bytes = wire.encode("utf-8", errors="surrogateescape")
                    except UnicodeEncodeError:
                        raise ValueError(f"Replay trace line {lineno} cannot be restored to wire bytes.") from None
                    delay_ms = _number(record.get("dt_ms"), f"Replay trace line {lineno} delay")
                    delay = (delay_ms / 1000) / speed if speed else 0.0
                    if delay >= TIMEOUT_MAX:
                        raise ValueError(f"Replay trace line {lineno} delay is too large at this speed.")
                    frames.append((delay, wire_bytes))
                else:
                    raise ValueError(f"Expected a replay trace frame with raw_wire on line {lineno}.")
    except OSError:
        raise ValueError("Could not read the replay trace file.") from None

    if endpoint is None or not complete:
        raise ValueError("Replay trace must include a header and a final summary.")
    return Replay(endpoint, tuple(frames))
