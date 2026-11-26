"""Local HTTP transport for the mock inference APIs and scenario controls."""

import json
import math
import re
import socket
import threading
import time
from collections.abc import Iterable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote
from uuid import uuid4

from . import openai, providers
from .scenarios import FAULTS, SCENARIOS, Event, RequestContext, resolve_faults

DEFAULT_MODEL = "inferdiff-chaos"
DEFAULT_PORT = 8787
DEFAULT_TTFT_MS = 0
DEFAULT_TOKEN_DELAY_MS = 15

# Leave enough headroom for a coarse monotonic clock to count a final parsing tick.
_FAKE_STREAM_DELAY_MS = max(350, 26_000 * time.get_clock_info("monotonic").resolution)
_MAX_BODY_BYTES = 16 * 1024 * 1024
_GEMINI_PATH = re.compile(r"/v1(?:beta)?/models/([^/]+):(streamGenerateContent|generateContent)")


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")


def _sse_frame(event: Event) -> bytes:
    name, payload = event
    prefix = f"event: {name}\n".encode("ascii") if name else b""
    data = payload.encode("utf-8") if isinstance(payload, str) else _json_bytes(payload)
    return prefix + b"data: " + data + b"\n\n"


def _delay_ms(value: float, name: str) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite, non-negative number")
    return value


class ChaosServer(ThreadingHTTPServer):
    """Keep control changes atomic while inference requests run concurrently."""

    daemon_threads = True

    def __init__(
        self,
        host: str,
        port: int,
        *,
        scenario: str,
        faults: str | Iterable[str],
        model: str | None,
        ttft_ms: float,
        token_delay_ms: float,
    ) -> None:
        self._selection = (scenario, resolve_faults(scenario, faults))
        self._lock = threading.Lock()
        self._seeded_request_number = 0
        self.model = model
        self.ttft_ms = _delay_ms(ttft_ms, "ttft_ms")
        self.token_delay_ms = _delay_ms(token_delay_ms, "token_delay_ms")
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), ChaosHandler)

    def selection(self) -> tuple[str, frozenset[str]]:
        with self._lock:
            return self._selection

    def switch(self, scenario: str, faults: str | Iterable[str] = ()) -> frozenset[str]:
        active = resolve_faults(scenario, faults)
        with self._lock:
            self._selection = (scenario, active)
        return active

    def new_request(self, requested_model: object, *, seeded: bool = False) -> RequestContext:
        with self._lock:
            _, faults = self._selection
            if seeded:
                self._seeded_request_number += 1
            seeded_number = self._seeded_request_number if seeded else None
        model = requested_model if isinstance(requested_model, str) and requested_model else DEFAULT_MODEL
        return RequestContext(self.model or model, faults, int(time.time()), uuid4().hex, seeded_number)


class ChaosHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "inferdiff-chaos"
    sys_version = ""
    server: ChaosServer

    def log_message(self, format: str, *args: object) -> None:
        # Requests may include API keys in either headers or the URL.
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            # SDKs may close a stream before its terminal event.
            self.close_connection = True

    def _send_json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: HTTPStatus, message: str) -> None:
        self.close_connection = True
        self._send_json({"error": {"message": message, "type": "invalid_request_error"}}, status)

    def _read_payload(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= _MAX_BODY_BYTES:
            status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if length > _MAX_BODY_BYTES else HTTPStatus.BAD_REQUEST
            self._error(status, "Expected a JSON object with a valid Content-Length.")
            return None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            self._error(HTTPStatus.BAD_REQUEST, "Expected a UTF-8 JSON object.")
            return None
        return body

    def _stream(self, events: Iterable[Event], context: RequestContext) -> None:
        burst = b"".join(map(_sse_frame, events)) if "c7-fake-stream" in context.faults else None
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        if burst is not None:
            self.send_header("Content-Length", str(len(burst)))
        self.send_header("Connection", "close")
        self.end_headers()

        if burst is not None:
            time.sleep(max(self.server.ttft_ms, _FAKE_STREAM_DELAY_MS) / 1000)
            self.wfile.write(burst)
            return

        delay = self.server.ttft_ms / 1000
        for event in events:
            if delay:
                time.sleep(delay)
            self.wfile.write(_sse_frame(event))
            delay = self.server.token_delay_ms / 1000

    def do_GET(self) -> None:
        path = self.path.partition("?")[0].rstrip("/")
        model = self.server.model or DEFAULT_MODEL
        if path == "/health":
            scenario, _ = self.server.selection()
            self._send_json({"status": "ok", "scenario": scenario})
        elif path == "/_chaos/scenarios":
            scenario, active = self.server.selection()
            self._send_json({
                "scenario": scenario,
                "active_faults": sorted(active),
                "scenarios": [
                    {"name": name, "description": preset.description, "faults": sorted(preset.faults)}
                    for name, preset in SCENARIOS.items()
                ],
                "faults": dict(FAULTS),
            })
        elif path == "/v1/models":
            self._send_json({"object": "list", "data": [
                {"id": model, "object": "model", "created": 0, "owned_by": "inferdiff-chaos"}
            ]})
        elif path == "/v1beta/models":
            self._send_json({"models": [{
                "name": f"models/{model}",
                "displayName": model,
                "supportedGenerationMethods": ["generateContent", "streamGenerateContent"],
            }]})
        else:
            self._error(HTTPStatus.NOT_FOUND, "Unknown endpoint.")

    def _switch(self, payload: dict) -> None:
        scenario = payload.get("scenario")
        faults = payload.get("faults", [])
        if not isinstance(faults, (str, list)):
            self._error(HTTPStatus.BAD_REQUEST, "faults must be a list of strings or a CSV string.")
            return
        try:
            active = self.server.switch(scenario, faults)
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        self._send_json({"status": "ok", "scenario": scenario, "faults": sorted(active)})

    def do_POST(self) -> None:
        path, _, query = self.path.partition("?")
        path = path.rstrip("/")
        gemini_path = _GEMINI_PATH.fullmatch(path)
        if path not in ("/_chaos/scenario", "/v1/chat/completions", "/v1/responses", "/v1/messages") and not gemini_path:
            self._error(HTTPStatus.NOT_FOUND, "Unknown endpoint.")
            return

        payload = self._read_payload()
        if payload is None:
            return
        if path == "/_chaos/scenario":
            self._switch(payload)
            return
        if gemini_path:
            model, method = gemini_path.groups()
            context = self.server.new_request(unquote(model))
            if method == "generateContent":
                self._send_json(providers.gemini_result(payload, context))
            elif "sse" in parse_qs(query).get("alt", []):
                self._stream(providers.gemini(payload, context), context)
            else:
                self._send_json([data for _, data in providers.gemini(payload, context)])
            return

        seeded = path == "/v1/chat/completions" and payload.get("seed") is not None
        context = self.server.new_request(payload.get("model"), seeded=seeded)
        if path == "/v1/chat/completions":
            stream, result = openai.chat, openai.chat_result
        elif path == "/v1/responses":
            stream, result = openai.responses, openai.responses_result
        else:
            stream, result = providers.anthropic, providers.anthropic_result
        if payload.get("stream") is True:
            self._stream(stream(payload, context), context)
        else:
            self._send_json(result(payload, context))


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    scenario: str = "honest",
    faults: str | Iterable[str] = (),
    model: str | None = None,
    ttft_ms: float = DEFAULT_TTFT_MS,
    token_delay_ms: float = DEFAULT_TOKEN_DELAY_MS,
) -> ChaosServer:
    """Bind a mock server. Pass port=0 for an available ephemeral port."""
    return ChaosServer(
        host, port, scenario=scenario, faults=faults, model=model,
        ttft_ms=ttft_ms, token_delay_ms=token_delay_ms,
    )
