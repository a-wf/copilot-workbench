"""Launcher/reporting boundaries with real wrapper logic and only fake tools."""
import json
from pathlib import Path
import subprocess
import sys
from unittest import mock

import test_copilot_session_report as fixture


FAKE_COPILOT = r"""
import json, os, pathlib, sys
args = sys.argv[1:]
home = pathlib.Path(os.environ["HOME"])
(home / "captured.json").write_text(json.dumps({"args": args,
    "env": {k: v for k, v in os.environ.items()
            if k.startswith(("COPILOT_OTEL_", "COPILOT_S_"))}}))
sid = "wrapper-session"
for index, arg in enumerate(args):
    if arg.startswith("--resume="):
        sid = arg.split("=", 1)[1]
    if arg == "--session-id" and index + 1 < len(args):
        sid = args[index + 1]
directory = home / ".copilot/session-state" / sid
directory.mkdir(parents=True, exist_ok=True)
workspace = directory / "workspace.yaml"
if not workspace.exists():
    workspace.write_text("cwd: " + os.getcwd() + "\nname: Fixture\n")
path = pathlib.Path(os.environ["COPILOT_OTEL_FILE_EXPORTER_PATH"])
path.write_text(json.dumps({"type": "span", "name": "chat gpt-6-luna",
    "traceId": "actual-trace", "spanId": "actual-span", "attributes": {
        "gen_ai.conversation.id": sid, "gen_ai.response.model": "gpt-6-luna",
        "gen_ai.usage.input_tokens": 10, "gen_ai.usage.output_tokens": 1}}) + "\n")
if "--usage-output-file" in args:
    index = args.index("--usage-output-file")
    if "--" not in args or index < args.index("--"):
        pathlib.Path(args[index + 1]).write_text('{"totalUserRequests":1}')
sys.exit(int(os.environ.get("TEST_COPILOT_EXIT", "0")))
"""

REPORTER_STUB = r"""
import os, runpy, sys
command = sys.argv[1]
with open(os.environ["TEST_HELPER_LOG"], "a") as log:
    log.write(command + "\n")
mode = os.environ.get("TEST_HELPER_MODE")
if command == "start" and mode == "start-fail":
    print("synthetic start failure", file=sys.stderr)
    sys.exit(7)
if command == "start" and mode == "empty-run-dir":
    print("USAGE_FILE\t" + os.path.join(os.environ["HOME"], "unused-usage.json"))
    sys.exit(0)
if command == "finish" and mode == "finish-fail":
    print("synthetic finish failure", file=sys.stderr)
    sys.exit(9)
runpy.run_path(os.environ["TEST_REAL_REPORT_HELPER"], run_name="__main__")
"""


class TestSessionReportingLauncher(fixture.ReportHome):
    def setUp(self):
        super().setUp()
        fixture.write(self.bin / "copilot", "#!%s\n%s" % (sys.executable, FAKE_COPILOT), True)
        source = fixture.LAUNCHER.read_text()
        self.assertTrue(source.rstrip().endswith('main "$@"'))
        self.functions = fixture.write(self.home / "launcher-functions.sh",
                                       source.rsplit('main "$@"', 1)[0])
        self.helper_log = self.home / "reporter-calls"
        reporter = fixture.write(self.home / "observed-session-report.py", REPORTER_STUB)
        self.env.update(COPILOT_SESSION_REPORT_HELPER=str(reporter),
                        TEST_REAL_REPORT_HELPER=str(fixture.HELPER),
                        TEST_HELPER_LOG=str(self.helper_log))

    def launch(self, *args, expected=0, interactive_stub=True, resume=""):
        # Stub UI/task accounting only; preserve option parsing, telemetry,
        # normal reporter lifecycle, Copilot argv/environment and attribution.
        if interactive_stub:
            script = r'''
source "$1"; shift
prompt_read() { printf -v "$1" '%s' ""; }
flush_stdin() { :; }
resolve_task_id() { echo TEST-1; }
ensure_task_install_marker() { :; }
post_session() { finalize_run_report; }
list_sessions() { return 1; }
empty_session_menu() {
  run_copilot "$TEST_RESUME" "$@"
}
main "$@"
'''
            argv = ["-c", script, "launcher-test", str(self.functions), *args]
        else:
            argv = [str(fixture.LAUNCHER), *args]
        result = subprocess.run(["/bin/bash", *argv], env=dict(self.env, TEST_RESUME=resume),
                                cwd=self.cwd, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def captured(self):
        return json.loads((self.home / "captured.json").read_text())

    def records(self):
        return [json.loads(p.read_text()) for p in
                (self.home / ".copilot/session-reports/runs").glob("*/run.json")]

    def test_real_bash_help_version_and_session_report_do_not_set_up_launch(self):
        self.finish(self.start(otel=self.otel(fixture.span())))
        for args, message in ((("--help",), "Usage"), (("--version",), "copilot-s "),
                              (("--session-report", "session-a"), "[normal] runs: 1")):
            with self.subTest(args=args):
                # This fast path can use the real reader; no observer log.
                with mock.patch.dict(self.env, COPILOT_SESSION_REPORT_HELPER=str(fixture.HELPER)):
                    before = self.snapshot()
                    result = self.launch(*args, interactive_stub=False)
                    self.assertIn(message, result.stdout)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(self.snapshot(), before)

    def test_operands_and_double_dash_do_not_activate_wrapper_options(self):
        for args in (["--prompt", "--help"], ["--prompt", "--version"], ["-i", "--session-report"],
                     ["--prompt=--help"], ["--", "--help", "--version", "--session-report", "not-a-session"]):
            with self.subTest(args=args):
                self.launch("--name", "Fixture", *args)
                argv = self.captured()["args"]
                self.assertNotIn("--plugin-dir", argv)
                self.assertEqual(argv[2:2 + len(args)] if args[0] != "--" else argv[-len(args):], args)
                self.assertTrue(all(r["mode"] == "normal" for r in self.records()))

    def test_normal_lifecycle_writes_only_session_state_telemetry_and_reports(self):
        external = fixture.write(self.home / ".copilot/external-viewer/runs/old.json", "do not publish or rewrite")
        before = self.snapshot()
        self.launch("--model=ignored", "--auto-tier", "ignored", "--name", "Fixture")
        first = self.captured()
        self.assertEqual(first["args"][:6], ["--name", "Fixture", "--model", "auto", "--auto-tier", "balance"])
        self.assertEqual(first["args"].count("--usage-output-file"), 1)
        record = self.records()[0]
        self.assertEqual((record["mode"], record["state"]), ("normal", "completed"))
        sid = first["args"][first["args"].index("--session-id") + 1]
        self.assertRegex(sid, r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
        self.assertEqual(record["session"]["id"], sid)
        self.assertEqual(record["native_usage"]["totalUserRequests"], 1)
        self.assertNotIn("--plugin-dir", first["args"])
        path = first["env"]["COPILOT_OTEL_FILE_EXPORTER_PATH"]
        self.assertRegex(Path(path).name, r"^copilot-otel-\d{8}-\d{6}-[a-f0-9-]{36}\.jsonl$")
        self.assertTrue(Path(path).is_file())

        self.env["TEST_COPILOT_EXIT"] = "7"
        self.launch("--name", "Fixture", resume=sid)
        second = self.captured()
        self.assertEqual(second["args"][0], "--resume=" + sid)
        self.assertNotEqual(second["env"]["COPILOT_OTEL_FILE_EXPORTER_PATH"], path)
        self.assertEqual({r["state"] for r in self.records() if r["mode"] == "normal"},
                         {"completed", "copilot-error"})
        self.assertEqual(self.helper_log.read_text().splitlines(), ["start", "finish", "start", "finish"])
        self.assertEqual({p.name for p in (self.home / ".copilot").iterdir()},
                         {"external-viewer", "session-reports", "session-state", "otel"})
        after = self.snapshot()
        self.assertEqual({k: v for k, v in after.items() if k.startswith(".copilot/external-viewer")},
                         {k: v for k, v in before.items() if k.startswith(".copilot/external-viewer")})
        self.assertEqual(external.read_text(), "do not publish or rewrite")

    def test_explicit_usage_file_preserved_without_duplicate_and_not_read(self):
        caller = self.home / "caller-usage.json"
        for args in (["--usage-output-file", str(caller)], ["--usage-output-file=" + str(caller)]):
            with self.subTest(args=args):
                self.launch("--name", "Fixture", *args)
                argv = self.captured()["args"]
                self.assertEqual(sum(a.startswith("--usage-output-file") for a in argv), 1)
                self.assertEqual(argv[2:2 + len(args)], args)
                self.assertTrue(all(r["capabilities"]["native_usage_file"] == "caller"
                                    and r["native_usage"]["availability"] == "unavailable"
                                    for r in self.records()))

    def test_helper_degradation_in_normal_mode_does_not_prevent_launch(self):
        for mode, warning in (("missing", "helper not found"), ("start-fail", "not started"),
                              ("empty-run-dir", "no run folder"), ("finish-fail", "finalization had problems")):
            with self.subTest(mode=mode), mock.patch.dict(self.env, TEST_HELPER_MODE=mode):
                if mode == "missing":
                    self.env["COPILOT_SESSION_REPORT_HELPER"] = str(self.home / "missing-helper")
                self.helper_log.unlink(missing_ok=True)
                (self.home / "captured.json").unlink(missing_ok=True)
                result = self.launch("--name", "Degraded fixture", "--model=discarded")
                self.assertIn("Warning", result.stderr)
                self.assertIn(warning, result.stderr)
                self.assertEqual(self.captured()["args"][:6],
                                 ["--name", "Degraded fixture", "--model", "auto", "--auto-tier", "balance"])
                if mode == "finish-fail":
                    self.assertEqual(self.helper_log.read_text().splitlines(), ["start", "finish"])
