"""Exercise CLI replay with traces written in inferdiff's capture format."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from inferdiff.recorder import record_stream
from inferdiff.schema import TraceDocument, TraceFrame, TraceHeader, TraceSummary, write_trace

from inferdiff_chaos.server import create_server


ROOT = Path(__file__).resolve().parents[1]
CHAT = "/v1/chat/completions"
GEMINI = "/v1beta/models/recorded-model:streamGenerateContent?alt=sse"
TRACE_SECRET = "fixture-trace-bearer-credential"
QUERY_SECRET = "fixture-query-credential"
RESPONSE_HEADER_SECRET = "fixture-response-header-credential"
CLIENT_SECRET = "fixture-replay-client-credential"


class ReplayEndToEndTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.http = build_opener(ProxyHandler({}))

    def write_capture(self, path, dialect, frames, *, delays=None, header_field="headers_redacted",
                      credential=TRACE_SECRET):
        trace = self.directory / "capture.trace.jsonl"
        separator = "&" if "?" in path else "?"
        url = f"https://recorded.example{path}{separator}key={QUERY_SECRET}"
        header = TraceHeader(
            trace_id="test-capture", label="local fixture", recorded_at_utc="2026-01-01T00:00:00Z",
            dialect=dialect,
            request={
                "method": "POST", "url": url,
                header_field: {"Authorization": f"Bearer {credential}"},
                "body": {"stream": True},
            },
            response_meta={
                "status_code": 200, "content_type": "text/event-stream",
                "headers_redacted": {"Set-Cookie": f"session={RESPONSE_HEADER_SECRET}"},
            },
        )
        # Large gaps make the HTTP timeout catch any sleeps in --speed 0 mode.
        if delays is None:
            delays = [30_000.0] * len(frames)
        elapsed = 0.0
        rows = []
        for seq, (raw, delay) in enumerate(zip(frames, delays, strict=True)):
            elapsed += delay
            rows.append(TraceFrame(
                seq=seq, t_rel_ms=elapsed, dt_ms=delay, sse_event=None,
                raw_wire=raw.decode("utf-8", "surrogateescape"), is_done_sentinel=b"[DONE]" in raw,
                parse_error=None, norm={},
            ))
        write_trace(trace, TraceDocument(header, rows, TraceSummary(True, len(rows), {}, {})))
        return trace

    def replay_command(self, trace, speed):
        return [sys.executable, "-W", "error", "-m", "inferdiff_chaos", "--port", "0",
                "--replay", str(trace), "--speed", str(speed)]

    @contextmanager
    def run_replay(self, trace, *, speed=0):
        output = self.directory / "server.log"
        with output.open("wb") as log, subprocess.Popen(
            self.replay_command(trace, speed), cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
        ) as process:
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    lines = output.read_text(encoding="utf-8").splitlines()
                    for line in lines:
                        if line.startswith("inferdiff-chaos listening on "):
                            yield line.split()[3]
                            return
                    if process.poll() is not None:
                        break
                    time.sleep(0.02)
                self.fail(f"Replay server did not start:\n{output.read_text(encoding='utf-8')}")
            finally:
                if process.poll() is None:
                    process.terminate()
        self.assert_no_credentials(output.read_bytes())

    def open_stream(self, base_url, path):
        return self.http.open(Request(
            base_url + path, data=b'{"stream":true}',
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {CLIENT_SECRET}"},
        ), timeout=3)

    def assert_no_credentials(self, raw):
        for secret in (TRACE_SECRET, QUERY_SECRET, RESPONSE_HEADER_SECRET, CLIENT_SECRET):
            self.assertNotIn(secret.encode("ascii"), raw)

    def test_cli_replays_raw_frames_at_matching_provider_endpoints(self):
        cases = (
            (CHAT, "openai-chat", (
                b': heartbeat\r\nid: 3\r\ndata: {"choices": []}\r\n\r\n',
                b"data: [DONE]\n\n",
            )),
            ("/v1/responses", "openai-responses", (
                b'event: response.output_text.delta\r\ndata: {"delta":"\xe4\xb8\xad"}\r\n\r\n',
                b'event: response.completed\ndata: {"type":"response.completed"}\n\n',
            )),
            ("/v1/messages", "anthropic-messages", (
                b'event: content_block_delta\n'
                b'data: {"type":"content_block_delta",\n'
                b'data: "delta":{"text":"hello"}}\n\n',
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            )),
            (GEMINI, "gemini-sse", (b'data:{"candidates": []}\r\r', b'data: {"truncated":"\xff')),
        )
        for path, dialect, frames in cases:
            with self.subTest(path=path):
                trace = self.write_capture(path, dialect, frames)
                with self.run_replay(trace) as base_url:
                    with self.open_stream(base_url, path) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                        wire = response.read()
                        self.assertEqual(wire, b"".join(frames))
                        self.assert_no_credentials(wire + response.headers.as_bytes())

                    wrong_endpoint = "/v1/messages" if path == CHAT else CHAT
                    mismatches = [wrong_endpoint]
                    if path == GEMINI:
                        mismatches.extend((path.replace("recorded-model", "other-model"), path.partition("?")[0]))
                    for mismatch in mismatches:
                        with self.assertRaises(HTTPError) as rejected:
                            self.open_stream(base_url, mismatch)
                        with rejected.exception as response:
                            self.assertEqual(response.status, 404)
                            self.assert_no_credentials(response.read() + response.headers.as_bytes())

                    with self.http.open(base_url + "/health", timeout=3) as response:
                        self.assertEqual(json.load(response)["status"], "ok")

    def test_cli_replays_a_live_inferdiff_capture(self):
        trace = self.directory / "recorded.trace.jsonl"
        with create_server(token_delay_ms=0) as origin:
            worker = threading.Thread(target=origin.serve_forever, kwargs={"poll_interval": 0.02})
            worker.start()
            try:
                host, port = origin.server_address
                document = record_stream(
                    url=f"http://{host}:{port}{CHAT}",
                    request_body={"stream": True, "messages": [{"role": "user", "content": "Hello"}]},
                    headers={"Authorization": f"Bearer {TRACE_SECRET}"},
                    out_path=trace, timeout=3,
                )
            finally:
                origin.shutdown()
                worker.join()
        wire = "".join(frame.raw_wire for frame in document.frames).encode("utf-8")
        self.assertTrue(wire.endswith(b"data: [DONE]\n\n"))
        with self.run_replay(trace) as base_url, self.open_stream(base_url, CHAT) as response:
            self.assertEqual(response.read(), wire)

    def test_cli_scales_recorded_inter_frame_delay(self):
        first, second = b"data: {}\n\n", b"data: [DONE]\n\n"
        trace = self.write_capture(CHAT, "openai-chat", (first, second), delays=[0.0, 6_400.0])
        with self.run_replay(trace, speed=8) as base_url:
            with self.open_stream(base_url, CHAT) as response:
                self.assertEqual(response.read(len(first)), first)
                start = time.monotonic()
                self.assertEqual(response.read(), second)
                self.assertGreaterEqual(time.monotonic() - start, 0.25)

    def test_cli_rejects_a_trace_with_reflected_credentials(self):
        cases = (
            ("headers_redacted", TRACE_SECRET, TRACE_SECRET),
            ("headers", "test / credential", "test%20%2F%20credential"),
            ("headers", "abc", "prefixabcsuffix"),
        )
        for header_field, credential, reflected in cases:
            with self.subTest(header_field=header_field, reflected=reflected):
                frame = f'data: {{"unredacted":"{reflected}"}}\n\n'.encode("ascii")
                trace = self.write_capture(CHAT, "openai-chat", (frame,), header_field=header_field,
                                           credential=credential)
                result = subprocess.run(self.replay_command(trace, 0), cwd=ROOT, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(b"reflected request credential", result.stderr)
                self.assert_no_credentials(result.stdout + result.stderr)
                self.assertNotIn(credential.encode("ascii"), result.stdout + result.stderr)
