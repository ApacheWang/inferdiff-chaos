"""Cross-check the localhost server against the real inferdiff doctor."""

import contextlib
import email.parser
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

from inferdiff import canary

from inferdiff_chaos import __version__
from inferdiff_chaos.server import create_server


ROOT = Path(__file__).resolve().parents[1]
OPENAI_PROBES = tuple(f"C{number}" for number in range(1, 9))
PROVIDER_PROBES = tuple(probe for probe in ("C9", "C10") if probe in canary.PROBE_CATALOG)
PROBES = OPENAI_PROBES + PROVIDER_PROBES
NEW_SCENARIOS = {
    "c3-ignore-eos-early-stop", "http-503-overload", "http-429-rate-limit", "midstream-drop", "slow-ttft",
}
STREAM_PATHS = (
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1beta/models/inferdiff-chaos:streamGenerateContent?alt=sse",
)


class ChaosEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.http = build_opener(ProxyHandler({}))
        self.start_server()

    def start_server(self, **options):
        self.server = create_server(port=0, **options)
        self.addCleanup(self.server.server_close)
        self.worker = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}
        )
        self.worker.start()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

    def open_stream(self, path, **payload):
        request = Request(
            self.base_url + path,
            data=json.dumps({"stream": True, **payload}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        return self.http.open(request, timeout=5)

    def get_json(self, path, payload=None, *, headers=None):
        if payload is None:
            request = Request(self.base_url + path, headers=headers or {})
        else:
            request = Request(
                self.base_url + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", **(headers or {})},
            )
        with self.http.open(request, timeout=5) as response:
            return json.load(response)

    def switch_scenario(self, scenario, **options):
        try:
            self.get_json("/_chaos/scenario", {"scenario": scenario, **options})
        except HTTPError as rejected:
            with rejected:
                self.fail(f"Could not select {scenario!r}: HTTP {rejected.code} {rejected.read()!r}")
        self.assertEqual(self.get_json("/health"), {"status": "ok", "scenario": scenario})

    def doctor(self):
        options = {"only": PROBES} if PROVIDER_PROBES else {}
        return canary.run_doctor(
            base_url=self.base_url + "/v1",
            profile="full",
            api_key="local-test-key",
            timeout=5,
            strict=True,
            **options,
        )

    def assert_probe_statuses(self, report, expected):
        statuses = {probe: expected.get(probe, "PASS") for probe in PROBES}
        self.assertEqual(
            {result.probe_id: result.status for result in report.results},
            statuses,
            report.to_dict(),
        )
        self.assertEqual(report.error_count, 0)
        self.assertEqual(report.p0_count, sum(status == "FAIL" for status in expected.values()))
        self.assertEqual(report.warning_count, sum(status == "WARN" for status in expected.values()))
        return {result.probe_id: result for result in report.results}

    def assert_honest(self):
        report = self.doctor()
        self.assert_probe_statuses(report, {})
        self.assertEqual(report.grade, "A+")
        self.assertEqual(report.exit_code, 0)

    def test_honest_gets_top_grade(self):
        models = self.get_json("/v1/models")
        self.assertEqual(models["object"], "list")
        self.assertTrue(models["data"][0]["id"])
        self.assert_honest()

    def test_honest_gets_top_grade_from_doctor_cli(self):
        # Pass a trace directory so the real CLI leaves no artifacts in the project.
        with tempfile.TemporaryDirectory() as traces:
            result = subprocess.run(
                [sys.executable, "-W", "error", "-m", "inferdiff", "doctor", self.base_url,
                 "--api-key", "local-test-key", "--profile", "full", "--timeout", "5",
                 "--save-dir", traces, "--strict", "--json"],
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads(result.stdout)
        self.assertEqual(report["grade"], "A+", report)
        self.assertEqual(report["p0_count"], 0)

    def test_openai_faults_trigger_the_exact_canary(self):
        cases = (
            ("c1-responses-lie", "C1", "P0", "FAIL", "/v1/responses breach:"),
            ("c1-chat-lie", "C1", "P0", "FAIL", "json_valid=false"),
            ("c2-reasoning-starved", "C2", "P0", "FAIL", "empty visible content"),
            ("c4-missing-usage", "C4", "P1", "WARN", "trailing usage missing"),
            ("c5-tool-index-collision", "C5", "P0", "FAIL", "shared index"),
            ("c6-utf8-corruption", "C6", "P0", "FAIL", "U+FFFD replacement char"),
            ("c7-fake-stream", "C7", "P1", "WARN", "latency in TTFT"),
            ("c8-model-swap", "C8", "P2", "WARN", "system_fingerprint drifted"),
        )
        for scenario, probe, severity, status, evidence in cases:
            with self.subTest(scenario=scenario):
                self.switch_scenario(scenario)
                report = self.doctor()
                result = self.assert_probe_statuses(report, {probe: status})[probe]
                self.assertEqual((result.code, result.severity), (canary.PROBE_CATALOG[probe][0], severity))
                self.assertIn(evidence, result.summary)
                self.assertEqual(report.exit_code, {"P0": 2, "P1": 3, "P2": 0}[severity])

                if scenario == "c1-responses-lie":
                    chat_trace, responses_trace = result.traces
                    self.assertEqual(chat_trace.summary.assembled["finish_reason"], "length")
                    self.assertEqual(responses_trace.summary.assembled["terminal_status"], "completed")
                    self.assertEqual([finding.detector_id for finding in result.findings], ["D1"])
                    self.assertIn("missing response.function_call_arguments.done", result.findings[0].message)
                elif scenario == "c1-chat-lie":
                    (trace,) = result.traces
                    self.assertEqual(trace.summary.assembled["finish_reason"], "stop")
                    self.assertEqual([finding.detector_id for finding in result.findings], ["D1"])
                elif scenario == "c2-reasoning-starved":
                    self.assertEqual([finding.detector_id for finding in result.findings], ["D2"])
                elif scenario == "c5-tool-index-collision":
                    (trace,) = result.traces
                    tool_starts = [
                        tool
                        for frame in trace.frames
                        for tool in (frame.norm or {}).get("tool_deltas", [])
                        if tool.get("id")
                    ]
                    self.assertEqual([tool["index"] for tool in tool_starts], [0, 0])
                    self.assertNotEqual(tool_starts[0]["id"], tool_starts[1]["id"])
                    self.assertEqual({finding.detector_id for finding in result.findings}, {"D1"})

    def test_ignore_eos_early_stop_triggers_c3(self):
        self.switch_scenario("c3-ignore-eos-early-stop")
        report = self.doctor()
        result = self.assert_probe_statuses(report, {"C3": "WARN"})["C3"]
        self.assertEqual(report.exit_code, 3)
        self.assertEqual((result.code, result.severity), (canary.PROBE_CATALOG["C3"][0], "P1"))
        self.assertIn("ignore_eos=true clipped to 8/96 tokens (D3)", result.summary)
        self.assertEqual([finding.detector_id for finding in result.findings], ["D3"])
        (trace,) = result.traces
        self.assertEqual(trace.summary.assembled["reported_usage"]["completion_tokens"], 8)
        self.assertEqual(trace.summary.assembled["finish_reason"], "stop")

        chat = self.get_json("/v1/chat/completions", {"ignore_eos": True, "max_tokens": 4})
        self.assertEqual(chat["usage"]["completion_tokens"], 4)
        self.assertEqual(chat["choices"][0]["finish_reason"], "length")
        chat = self.get_json("/v1/chat/completions", {"ignore_eos": True, "max_tokens": 12, "stop": ["END"]})
        self.assertEqual(chat["usage"]["completion_tokens"], 12)
        self.assertEqual(chat["choices"][0]["finish_reason"], "length")

    def test_http_faults_send_json_before_any_stream(self):
        for scenario, code, retry_after in (
            ("http-503-overload", 503, None),
            ("http-429-rate-limit", 429, "1"),
        ):
            self.switch_scenario(scenario)
            for path in STREAM_PATHS:
                with self.subTest(scenario=scenario, path=path):
                    with self.assertRaises(HTTPError) as rejected:
                        with self.open_stream(path) as response:
                            response.read()
                    with rejected.exception as response:
                        self.assertEqual(response.status, code)
                        self.assertEqual(response.headers.get_content_type(), "application/json")
                        self.assertEqual(response.headers.get("Retry-After"), retry_after)
                        error = json.load(response)["error"]
                    self.assertTrue(error["message"])
                    self.assertTrue(error["type"])

    def test_midstream_drop_closes_after_two_nonterminal_sse_events(self):
        self.switch_scenario("midstream-drop")
        gemini_stream = STREAM_PATHS[-1]
        capped = {"generationConfig": {"maxOutputTokens": 1}}
        cases = [(path, {}) for path in STREAM_PATHS] + [(gemini_stream, capped)]
        for path, payload in cases:
            with self.subTest(path=path, payload=payload):
                with self.open_stream(path, **payload) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                    wire = response.read()
                self.assertTrue(wire.endswith(b"\n\n"))
                frames = wire.removesuffix(b"\n\n").split(b"\n\n")
                self.assertEqual(len(frames), 2)
                for frame in frames:
                    (data,) = [line[6:] for line in frame.splitlines() if line.startswith(b"data: ")]
                    chunk = json.loads(data)  # A [DONE] sentinel is not JSON.
                    if path == "/v1/chat/completions":
                        self.assertIsNone(chunk["choices"][0].get("finish_reason"))
                    elif path == "/v1/responses":
                        self.assertIn(chunk["type"], {"response.created", "response.in_progress"})
                    elif path == "/v1/messages":
                        self.assertIn(chunk["type"], {"message_start", "content_block_start"})
                    else:
                        self.assertNotIn("finishReason", chunk["candidates"][0])

        gemini_json = gemini_stream.partition("?")[0]
        (chunk,) = self.get_json(gemini_json, capped)
        self.assertEqual(chunk["candidates"][0]["finishReason"], "MAX_TOKENS")

    def test_slow_ttft_delays_first_event_by_default(self):
        self.switch_scenario("slow-ttft")
        started = time.monotonic()
        with self.open_stream("/v1/chat/completions") as response:
            self.assertTrue(response.readline().startswith(b"data: "))
            self.assertGreaterEqual(time.monotonic() - started, 0.40)
            self.assertTrue(response.read().endswith(b"data: [DONE]\n\n"))

    def test_slow_ttft_honors_custom_delay_and_paces_later_events(self):
        self.start_server(ttft_ms=700, token_delay_ms=75)
        self.switch_scenario("slow-ttft")
        started = time.monotonic()
        with self.open_stream("/v1/chat/completions") as response:
            self.assertTrue(response.readline().startswith(b"data: "))
            first = time.monotonic()
            self.assertGreaterEqual(first - started, 0.65)
            self.assertEqual(response.readline(), b"\n")
            self.assertTrue(response.readline().startswith(b"data: "))
            self.assertGreaterEqual(time.monotonic() - first, 0.04)
            self.assertTrue(response.read().endswith(b"data: [DONE]\n\n"))

    @unittest.skipUnless("C9" in PROVIDER_PROBES, "C9 requires inferdiff v0.2")
    def test_anthropic_lie_triggers_c9(self):
        self.switch_scenario("c9-anthropic-lie")
        report = self.doctor()
        result = self.assert_probe_statuses(report, {"C9": "FAIL"})["C9"]
        self.assertEqual(report.exit_code, 2)
        self.assertEqual((result.code, result.severity), ("anthropic_stream_contract", "P0"))
        self.assertEqual(result.details["stop_reason"], "end_turn")
        self.assertEqual(result.details["incomplete_tool_indices"], [0])
        self.assertIn("incomplete tool input JSON requires stop_reason=max_tokens", result.details["violations"])

    @unittest.skipUnless("C10" in PROVIDER_PROBES, "C10 requires inferdiff v0.2")
    def test_gemini_lie_triggers_c10(self):
        self.switch_scenario("c10-gemini-lie")
        report = self.doctor()
        result = self.assert_probe_statuses(report, {"C10": "FAIL"})["C10"]
        self.assertEqual(report.exit_code, 2)
        self.assertEqual((result.code, result.severity), ("gemini_stream_contract", "P0"))
        self.assertEqual(result.details["finish_reason"], "STOP")
        self.assertIn("Gemini output reached maxOutputTokens without finishReason=MAX_TOKENS", result.details["violations"])

    def test_dynamic_switch_recovers_without_restart(self):
        self.assert_honest()
        self.switch_scenario("c1-chat-lie")
        report = self.doctor()
        self.assert_probe_statuses(report, {"C1": "FAIL"})
        self.assertEqual(report.grade, "F")
        self.switch_scenario("honest")
        self.assert_honest()

    def test_fault_flags_compose_and_can_be_cleared(self):
        self.switch_scenario("honest", faults=["c4-missing-usage", "c6-utf8-corruption"])
        catalog = self.get_json("/_chaos/scenarios")
        self.assertEqual(catalog["active_faults"], ["c4-missing-usage", "c6-utf8-corruption"])
        self.assert_probe_statuses(self.doctor(), {"C4": "WARN", "C6": "FAIL"})
        self.switch_scenario("honest")
        self.assert_honest()

    def test_scenario_catalog_has_named_presets_and_descriptions(self):
        catalog = self.get_json("/_chaos/scenarios")
        scenarios = {entry["name"]: entry["description"] for entry in catalog["scenarios"]}
        self.assertEqual(
            set(scenarios),
            {"honest", "all-breaches", "c1-responses-lie", "c1-chat-lie", "c2-reasoning-starved",
             "c4-missing-usage", "c5-tool-index-collision", "c6-utf8-corruption", "c7-fake-stream",
             "c8-model-swap", "c9-anthropic-lie", "c10-gemini-lie"} | NEW_SCENARIOS,
        )
        self.assertTrue(all(scenarios.values()))

    def test_control_panel_is_served_on_both_paths_without_external_resources(self):
        csp = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'"
        for path in ("/_chaos/", "/_chaos"):
            with self.subTest(path=path):
                request = Request(self.base_url + path, headers={"Host": "untrusted.example"})
                with self.http.open(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get_content_type(), "text/html")
                    self.assertEqual(response.headers.get_content_charset(), "utf-8")
                    self.assertEqual(response.headers["Content-Security-Policy"], csp)
                    html = response.read().decode("utf-8")
                self.assertIn(f"inferdiff doctor {self.base_url}/v1", html)
                self.assertIn("中文", html)
                for scenario in NEW_SCENARIOS:
                    self.assertTrue(scenario in html, f"{scenario!r} is missing from the control panel")
                urls = re.findall(r"(?:https?://|(?<=[\"'(=])//)[^\s\"'<>)]*", html, re.IGNORECASE)
                for url in urls:
                    self.assertIn(url, {self.base_url, self.base_url + "/v1"})

    def test_control_panel_rejects_cross_origin_scenario_switches(self):
        attempts = (
            {"Origin": "https://evil.example"},
            {"Origin": "http://evil.example", "Host": "evil.example"},
            {"Origin": "http://127.0.0.1"},
            {"Origin": "null"},
            {"Origin": self.base_url + "/_chaos/"},
        )
        for headers in attempts:
            with self.subTest(headers=headers):
                with self.assertRaises(HTTPError) as rejected:
                    self.get_json("/_chaos/scenario", {"scenario": "c1-chat-lie"}, headers=headers)
                with rejected.exception as response:
                    self.assertEqual(response.status, 403)
        self.assertEqual(self.get_json("/health")["scenario"], "honest")

    def test_control_panel_switches_from_same_origin_and_cli(self):
        payload = {"scenario": "c1-chat-lie", "faults": ["c4-missing-usage"]}
        result = self.get_json("/_chaos/scenario", payload, headers={"Origin": self.base_url})
        self.assertEqual(result, {
            "status": "ok", "scenario": "c1-chat-lie", "faults": ["c1-chat-lie", "c4-missing-usage"],
        })
        catalog = self.get_json("/_chaos/scenarios")
        self.assertEqual(catalog["scenario"], result["scenario"])
        self.assertEqual(catalog["active_faults"], result["faults"])

        self.switch_scenario("honest")  # A CLI request sends no Origin header.
        self.assertEqual(self.get_json("/_chaos/scenarios")["active_faults"], [])

        port = self.server.server_port
        for host in ("localhost", "localhost.", "[::1]", "[::ffff:7f00:1]"):
            with self.subTest(host=host):
                authority = f"{host}:{port}"
                headers = {"Host": authority, "Origin": f"http://{authority}"}
                result = self.get_json("/_chaos/scenario", payload, headers=headers)
                self.assertEqual(result["scenario"], payload["scenario"])

    def test_control_panel_counts_only_inference_requests_across_scenarios(self):
        self.assertEqual(self.get_json("/_chaos/scenarios").get("request_count"), 0)
        with self.http.open(self.base_url + "/_chaos/", timeout=5) as response:
            response.read()
        self.get_json("/v1/models")
        self.get_json("/v1/chat/completions", {"seed": 42})
        self.switch_scenario("c4-missing-usage")
        self.get_json("/v1/responses", {})
        self.get_json("/v1/messages", {})
        self.get_json("/v1beta/models/inferdiff-chaos:generateContent", {})
        self.assertEqual(self.get_json("/_chaos/scenarios")["request_count"], 4)

    def test_all_breaches_exercises_multiple_contracts(self):
        self.switch_scenario("all-breaches")
        report = self.doctor()
        expected = {"C1": "FAIL", "C2": "FAIL", "C4": "WARN", "C5": "FAIL",
                    "C6": "FAIL", "C7": "WARN", "C8": "WARN"}
        expected.update(dict.fromkeys(PROVIDER_PROBES, "FAIL"))
        self.assert_probe_statuses(report, expected)
        self.assertEqual(report.grade, "F")

    def test_secret_headers_are_not_logged(self):
        tokens = {
            "Authorization": "Bearer local-openai-secret-example",
            "x-api-key": "local-anthropic-secret-example",
            "x-goog-api-key": "local-gemini-secret-example",
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.get_json("/v1/models", headers=tokens)
            with self.assertRaises(HTTPError) as rejected:
                self.get_json("/_chaos/scenario", {"scenario": "does-not-exist"}, headers=tokens)
            with rejected.exception as response:
                self.assertEqual(response.status, 400)
        logs = stdout.getvalue() + stderr.getvalue()
        for header, value in tokens.items():
            self.assertNotIn(header.casefold(), logs.casefold())
            self.assertNotIn(value.removeprefix("Bearer "), logs)


class PackagingEndToEndTests(unittest.TestCase):
    def test_offline_wheel_and_installed_cli_version(self):
        with tempfile.TemporaryDirectory() as temp:
            scratch = Path(temp)
            project = scratch / "project"
            shutil.copytree(
                ROOT / "src", project / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info")
            )
            for filename in ("LICENSE", "README.md", "pyproject.toml"):
                shutil.copy2(ROOT / filename, project / filename)
            wheel_dir = scratch / "dist"
            wheel_dir.mkdir()
            offline_env = os.environ | {"PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
            build = subprocess.run(
                [sys.executable, "-W", "error", "-c",
                 "import sys; from setuptools import build_meta; build_meta.build_wheel(sys.argv[1])",
                 str(wheel_dir)],
                cwd=project, env=offline_env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            (wheel,) = wheel_dir.glob("*.whl")
            self.assertTrue(wheel.name.endswith("-py3-none-any.whl"), wheel.name)
            with zipfile.ZipFile(wheel) as archive:
                (metadata_file,) = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
                metadata = email.parser.BytesParser().parsebytes(archive.read(metadata_file))
                self.assertEqual(metadata["Name"], "inferdiff-chaos")
                self.assertEqual(metadata["Version"], __version__)
                self.assertEqual(metadata["Requires-Python"], ">=3.11")
                self.assertEqual(metadata["License-Expression"], "MIT")
                self.assertEqual(metadata.get_all("License-File"), ["LICENSE"])
                self.assertIsNone(metadata["Requires-Dist"])
                self.assertIn(metadata_file.replace("METADATA", "licenses/LICENSE"), archive.namelist())
                self.assertIn("inferdiff_chaos/control_panel.html", archive.namelist())

            installed = scratch / "installed"
            install = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-deps", "--no-index",
                 "--target", str(installed), str(wheel)],
                cwd=scratch, env=offline_env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(install.returncode, 0, install.stdout + install.stderr)
            cli = installed / "bin" / ("inferdiff-chaos.exe" if os.name == "nt" else "inferdiff-chaos")
            version = subprocess.run(
                [str(cli), "--version"], cwd=scratch,
                env=offline_env | {"PYTHONPATH": str(installed), "PYTHONWARNINGS": "error"},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(version.returncode, 0, version.stderr)
            self.assertEqual(version.stdout.strip(), f"inferdiff-chaos {__version__}")


if __name__ == "__main__":
    unittest.main()
