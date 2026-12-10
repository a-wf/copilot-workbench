#!/usr/bin/env python3
"""
Focused regression tests for bin/copilot-s, covering the reviewer findings
fixed in this pass:

  1. copilot-task-report.py helper resolution must follow copilot-s's own
     (symlink-resolved) install location — correct for both the default
     symlink install and `--copy`, and for any custom `--prefix` — with a
     COPILOT_TASK_REPORT_HELPER env override taking priority, and a
     sensible ~/.local/bin fallback.
  2. `copilot-s --help` (and `--version`) must print and exit immediately:
     no prompting, no session listing, no launching of `copilot`.
  5. `scripts/install.sh --help` / `scripts/uninstall.sh --help` must print
     their full header comment, not a truncated fixed line range.

These tests drive the real scripts via subprocess against scratch HOME
directories (never the real ~), mirroring the installer smoke tests in
.github/workflows/ci.yml but as reusable, individually-diagnosable unit
tests. Self-contained: stdlib-only (unittest), no network, no writes
outside per-test temp directories.
"""

import datetime
import fcntl
import json
import os
import pty
import re
import select
import signal
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import termios
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COPILOT_S = os.path.join(REPO_ROOT, "bin", "copilot-s")
TASK_HELPER = os.path.join(REPO_ROOT, "bin", "copilot-task-report.py")
SESSION_REPORT_HELPER = os.path.join(REPO_ROOT, "bin", "copilot-session-report.py")
CLEANUP_HELPER = os.path.join(REPO_ROOT, "bin", "copilot-session-cleanup.py")
INSTALL_SH = os.path.join(REPO_ROOT, "scripts", "install.sh")
UNINSTALL_SH = os.path.join(REPO_ROOT, "scripts", "uninstall.sh")


def run(cmd, env=None, timeout=15, **kwargs):
    return subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        **kwargs,
    )


def without_generated_usage_file(case, args, home):
    """Keep legacy argv assertions focused while validating the new native
    usage argument. Caller-owned usage paths must never be stripped."""
    args = list(args)
    if "--usage-output-file" in args:
        index = args.index("--usage-output-file")
        path = args[index + 1]
        root = os.path.join(home, ".copilot", "session-reports", "runs") + os.sep
        if path.startswith(root):
            case.assertTrue(path.endswith("/raw/copilot-usage.json"), path)
            case.assertEqual(args.count("--usage-output-file"), 1)
            del args[index:index + 2]
    return args


class BaseHomeTestCase(unittest.TestCase):
    physical_home = False

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="copilot-s-test-home-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        if self.physical_home:
            self.home = os.path.realpath(self.home)
        environment = mock.patch.dict(os.environ, self.env(), clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def env(self, extra=None):
        e = {"HOME": self.home, "TMPDIR": self.home,
             "XDG_CONFIG_HOME": os.path.join(self.home, "xdg-config"),
             "XDG_DATA_HOME": os.path.join(self.home, "xdg-data"),
             "LANG": "en_US.UTF-8", "TERM": "dumb"}
        # Any real task-report helper reached by a shell subprocess must
        # remain network-free, even if the ambient environment enables
        # automatic official-price refreshes.
        e["COPILOT_TASK_REPORT_PRICING_FETCH"] = "0"
        e["PYTHONDONTWRITEBYTECODE"] = "1"
        # Never let a real Copilot CLI be found/launched from these tests.
        e["PATH"] = "/usr/bin:/bin"
        if extra:
            e.update(extra)
        return e


class TestHelpAndVersionAreSafe(BaseHomeTestCase):
    """--help/--version must exit(0) immediately: no prompting, no launch
    of `copilot`, no session-manager side effects requiring a tty."""

    def test_help_exits_zero_and_prints_usage(self):
        result = run([COPILOT_S, "--help"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("copilot-s", result.stdout)
        self.assertIn("Usage:", result.stdout)
        self.assertIn("--report", result.stdout)
        self.assertIn("Copilot launches use Auto with the Balance tier", result.stdout)

    def test_short_help_flag_behaves_the_same(self):
        result = run([COPILOT_S, "-h"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage:", result.stdout)

    def test_help_distinguishes_list_location_from_working_directory_and_cleanup_scope(self):
        result = run([COPILOT_S, "--help"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("list location for a session (menu `m`)", result.stdout)
        self.assertIn("the working directory, history, and cleanup scope do not", result.stdout)
        self.assertIn("by recorded working directory", result.stdout)

    def test_help_takes_priority_over_other_flags(self):
        # --help anywhere in argv must win, even combined with other flags.
        result = run(
            [COPILOT_S, "--all", "--help"], env=self.env(), stdin=subprocess.DEVNULL
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage:", result.stdout)

    def test_version_exits_zero_and_prints_version(self):
        result = run([COPILOT_S, "--version"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout.strip(), r"^copilot-s \d+\.\d+\.\d+$")

    def test_help_does_not_touch_session_or_marker_state(self):
        result = run([COPILOT_S, "--help"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(
            os.path.exists(os.path.join(self.home, ".copilot-sessions")),
            "--help must not create/list session state",
        )

    def test_help_has_no_otel_filesystem_side_effects(self):
        # --help/--version must not create ~/.copilot/otel (deferred until
        # a real session-manager invocation via setup_otel()).
        result = run([COPILOT_S, "--help"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(
            os.path.exists(os.path.join(self.home, ".copilot", "otel")),
            "--help must not create the OTEL export directory",
        )

    def test_version_has_no_otel_filesystem_side_effects(self):
        result = run([COPILOT_S, "--version"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(
            os.path.exists(os.path.join(self.home, ".copilot", "otel")),
            "--version must not create the OTEL export directory",
        )

    def test_report_flag_sets_up_otel_for_real_invocation(self):
        # A real (non-informational) invocation must still get OTEL telemetry
        # set up, even though it exits early via the --report path.
        os.makedirs(os.path.join(self.home, ".copilot", "task-reports"), exist_ok=True)
        result = run(
            [COPILOT_S, "--report", "ABC-123"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertTrue(
            os.path.isdir(os.path.join(self.home, ".copilot", "otel")),
            "a real invocation must still create the OTEL export directory",
        )

    def test_task_flag_is_an_alias_for_report_flag(self):
        # --task TASK_ID must behave identically to --report TASK_ID.
        os.makedirs(os.path.join(self.home, ".copilot", "task-reports"), exist_ok=True)
        result = run(
            [COPILOT_S, "--task", "ABC-123"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertTrue(
            os.path.isdir(os.path.join(self.home, ".copilot", "otel")),
            "--task must set up OTEL just like --report",
        )

    def test_task_equals_form_is_accepted(self):
        os.makedirs(os.path.join(self.home, ".copilot", "task-reports"), exist_ok=True)
        result = run(
            [COPILOT_S, "--task=ABC-123"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertTrue(
            os.path.isdir(os.path.join(self.home, ".copilot", "otel")),
            "--task=ID must be parsed the same as --task ID",
        )

    def test_help_mentions_task_alias(self):
        result = run([COPILOT_S, "--help"], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--task", result.stdout)

    def test_task_flag_does_not_swallow_a_following_flag_as_its_value(self):
        # `copilot-s --task --all` must not silently treat "--all" as the
        # task ID (and thereby drop it): a real task ID can never start
        # with '-', so the next token must only be consumed as the value
        # when it doesn't itself look like a flag.
        os.makedirs(os.path.join(self.home, ".copilot", "task-reports"), exist_ok=True)
        result = run(
            [COPILOT_S, "--task", "--all"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        # No value was supplied (the next token was rejected as a value),
        # so this must behave like a bare/missing task ID: a clear usage
        # error, not a silent swallow-and-continue.
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Usage", result.stderr)


class TestHelperResolution(BaseHomeTestCase):
    """copilot-task-report.py must be found relative to copilot-s's own
    resolved location, regardless of symlink vs --copy install mode or
    --prefix, with an env override taking priority."""

    def _resolved_helper_path(self, copilot_s_path, extra_env=None, variable="TASK_REPORT_HELPER"):
        # `--version` exits before any task-report work, so use `bash -x`
        # to observe the TASK_REPORT_HELPER assignment without needing a
        # tty or a real `copilot` binary on PATH.
        result = run(
            ["bash", "-x", copilot_s_path, "--version"],
            env=self.env(extra_env),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for line in result.stderr.splitlines():
            line = line.strip()
            if line.startswith("+ " + variable + "="):
                return line.split("=", 1)[1]
        self.fail(f"{variable} assignment not observed in:\n{result.stderr}")

    def test_symlink_install_resolves_helper_next_to_repo(self):
        run([INSTALL_SH], env=self.env(), check=True)
        installed = os.path.join(self.home, ".local", "bin", "copilot-s")
        self.assertTrue(os.path.islink(installed))
        resolved = self._resolved_helper_path(installed)
        self.assertEqual(resolved, TASK_HELPER)

    def test_copy_install_resolves_helper_as_sibling_copy(self):
        run([INSTALL_SH, "--copy"], env=self.env(), check=True)
        installed = os.path.join(self.home, ".local", "bin", "copilot-s")
        self.assertFalse(os.path.islink(installed))
        resolved = self._resolved_helper_path(installed)
        expected = os.path.realpath(
            os.path.join(self.home, ".local", "bin", "copilot-task-report.py")
        )
        self.assertEqual(os.path.realpath(resolved), expected)
        self.assertTrue(os.path.exists(resolved))

    def test_custom_prefix_resolves_helper_alongside_it(self):
        custom_prefix = os.path.join(self.home, "custom", "tools")
        run([INSTALL_SH, "--prefix", custom_prefix], env=self.env(), check=True)
        installed = os.path.join(custom_prefix, "copilot-s")
        self.assertTrue(os.path.islink(installed))
        resolved = self._resolved_helper_path(installed)
        self.assertEqual(resolved, TASK_HELPER)

    def test_env_override_wins_over_sibling_resolution(self):
        run([INSTALL_SH], env=self.env(), check=True)
        installed = os.path.join(self.home, ".local", "bin", "copilot-s")
        override = "/tmp/some-other-copilot-task-report.py"
        resolved = self._resolved_helper_path(
            installed, extra_env={"COPILOT_TASK_REPORT_HELPER": override}
        )
        self.assertEqual(resolved, override)

    def test_fallback_to_local_bin_when_no_sibling_helper(self):
        # Run copilot-s directly from the repo checkout's bin/ dir, but
        # with a decoy helper only present at ~/.local/bin — since the
        # repo bin/ *does* have a real helper next to it, simulate the
        # "no sibling helper" case by invoking a standalone copy placed
        # somewhere with no copilot-task-report.py alongside it.
        standalone_dir = os.path.join(self.home, "standalone")
        os.makedirs(standalone_dir)
        standalone_copilot_s = os.path.join(standalone_dir, "copilot-s")
        shutil.copyfile(COPILOT_S, standalone_copilot_s)
        os.chmod(standalone_copilot_s, os.stat(standalone_copilot_s).st_mode | stat.S_IEXEC)

        fallback_dir = os.path.join(self.home, ".local", "bin")
        os.makedirs(fallback_dir)
        fallback_helper = os.path.join(fallback_dir, "copilot-task-report.py")
        with open(fallback_helper, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env python3\n")

        resolved = self._resolved_helper_path(standalone_copilot_s)
        self.assertEqual(resolved, fallback_helper)


class TestCleanupHelperDistribution(BaseHomeTestCase):
    # Successful uninstall requires a HOME without symlinked ancestors.
    physical_home = True
    _resolved_helper_path = TestHelperResolution._resolved_helper_path

    def test_cleanup_helper_install_modes_and_uninstall_preserve_quarantine(self):
        quarantine = os.path.join(self.home, ".copilot-s-quarantine")
        os.makedirs(quarantine, mode=0o700)
        sentinel = os.path.join(quarantine, "recoverable-session")
        with open(sentinel, "wb") as handle:
            handle.write(b"recoverable data")
        registry = os.path.join(self.home, ".copilot-sessions")
        with open(registry, "w", encoding="utf-8") as handle:
            handle.write("existing|Preserve me|timestamp|/worktree\n")
        for copy_mode, custom in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(copy=copy_mode, custom_prefix=custom):
                prefix = os.path.join(self.home, "custom", "bin") if custom else os.path.join(
                    self.home, ".local", "bin"
                )
                arguments = ["--copy"] if copy_mode else []
                if custom:
                    arguments += ["--prefix", prefix]
                result = run([INSTALL_SH, *arguments], env=self.env())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                installed = os.path.join(prefix, "copilot-session-cleanup.py")
                launcher = os.path.join(prefix, "copilot-s")
                self.assertEqual(os.path.islink(installed), not copy_mode)
                self.assertTrue(os.access(installed, os.X_OK))
                resolved = self._resolved_helper_path(
                    launcher, variable="SESSION_CLEANUP_HELPER"
                )
                expected = installed if copy_mode else CLEANUP_HELPER
                self.assertEqual(os.path.realpath(resolved), os.path.realpath(expected))
                override = os.path.join(self.home, "override-cleanup.py")
                self.assertEqual(
                    self._resolved_helper_path(
                        launcher, {"COPILOT_SESSION_CLEANUP_HELPER": override},
                        variable="SESSION_CLEANUP_HELPER",
                    ), override,
                )
                smoke = run([sys.executable, installed, "list"], env=self.env())
                self.assertEqual(smoke.returncode, 0, smoke.stdout + smoke.stderr)
                manifest = os.path.join(self.home, ".copilot-cli-toolkit", "install-manifest.txt")
                with open(manifest, encoding="utf-8") as handle:
                    self.assertIn(installed, handle.read().splitlines())
                removed = run([UNINSTALL_SH], env=self.env())
                self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
                self.assertFalse(os.path.lexists(installed))
                with open(sentinel, "rb") as handle:
                    self.assertEqual(handle.read(), b"recoverable data")
                with open(registry, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), "existing|Preserve me|timestamp|/worktree\n")


class TestMissingHelperIsVisibleNotSilent(BaseHomeTestCase):
    """A missing task report helper must never silently disable reporting:
    it must warn (session-exit/marker paths) or clearly error (--report)."""

    def _funcs_only_script(self):
        # bin/copilot-s ends with a bare `main "$@"` call; strip that so the
        # functions can be sourced and exercised directly without running
        # the interactive session manager.
        with open(COPILOT_S, encoding="utf-8") as f:
            lines = f.readlines()
        funcs_path = os.path.join(self.home, "copilot-s-funcs.sh")
        with open(funcs_path, "w", encoding="utf-8") as f:
            f.writelines(lines[:-1])
        return funcs_path

    def test_report_flag_gives_clear_error_for_missing_helper(self):
        # Use a standalone copy of copilot-s with no sibling helper and no
        # ~/.local/bin fallback present, so helper resolution genuinely
        # fails (running the real repo script directly would always find
        # the real helper next to it in bin/).
        standalone_dir = os.path.join(self.home, "standalone")
        os.makedirs(standalone_dir)
        standalone_copilot_s = os.path.join(standalone_dir, "copilot-s")
        shutil.copyfile(COPILOT_S, standalone_copilot_s)
        os.chmod(standalone_copilot_s, os.stat(standalone_copilot_s).st_mode | stat.S_IEXEC)

        result = run(
            [standalone_copilot_s, "--report", "ABC-123"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not found", result.stderr)
        self.assertIn("copilot-task-report.py", result.stderr)

    def test_ensure_marker_warns_instead_of_silently_returning(self):
        funcs_path = self._funcs_only_script()
        script = (
            f'source "{funcs_path}"; '
            'TASK_REPORT_HELPER="/nonexistent/copilot-task-report.py"; '
            "ensure_task_install_marker"
        )
        result = run(["bash", "-c", script], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)  # never fails hard
        self.assertIn("Warning", result.stderr)
        self.assertIn("not found", result.stderr)

    def test_update_task_report_warns_instead_of_silently_returning(self):
        funcs_path = self._funcs_only_script()
        script = (
            f'source "{funcs_path}"; '
            'TASK_REPORT_HELPER="/nonexistent/copilot-task-report.py"; '
            'update_task_report "sess-1" "ABC-1"'
        )
        result = run(["bash", "-c", script], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)  # never fails hard
        self.assertIn("Warning", result.stderr)
        self.assertIn("not found", result.stderr)


class TestUpdateTaskReportSurfacesWarningsOnSuccess(BaseHomeTestCase):
    """update_task_report() must not silently discard stderr just because
    the underlying ingest call succeeded (exit 0) — e.g. a legacy-
    migration warning printed alongside a normal successful ingest must
    still reach the user, while a genuinely clean/quiet success must
    print nothing extra (no noise on the common path)."""

    def _funcs_only_script(self):
        with open(COPILOT_S, encoding="utf-8") as f:
            lines = f.readlines()
        funcs_path = os.path.join(self.home, "copilot-s-funcs.sh")
        with open(funcs_path, "w", encoding="utf-8") as f:
            f.writelines(lines[:-1])
        return funcs_path

    def _fake_helper(self, body):
        path = os.path.join(self.home, "fake-helper.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env python3\n" + body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        return path

    def test_stderr_is_surfaced_when_ingest_succeeds_but_warns(self):
        helper = self._fake_helper(
            "import sys\n"
            "sys.stderr.write('warning: legacy migration found a conflict, both copies kept\\n')\n"
            "sys.exit(0)\n"
        )
        funcs_path = self._funcs_only_script()
        script = (
            f'source "{funcs_path}"; '
            f'TASK_REPORT_HELPER="{helper}"; '
            'update_task_report "sess-1" "ABC-1"'
        )
        result = run(["bash", "-c", script], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        self.assertIn("legacy migration found a conflict", result.stderr)

    def test_stderr_stays_quiet_when_ingest_succeeds_cleanly(self):
        helper = self._fake_helper("import sys\nsys.exit(0)\n")
        funcs_path = self._funcs_only_script()
        script = (
            f'source "{funcs_path}"; '
            f'TASK_REPORT_HELPER="{helper}"; '
            'update_task_report "sess-1" "ABC-1"'
        )
        result = run(["bash", "-c", script], env=self.env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")


class TestSessionNameEventsPathIsSafe(BaseHomeTestCase):
    """get_session_name must pass the events.jsonl path as argv, not
    interpolate it into Python source, so paths with quotes/`$()`/spaces
    can never break out of the string literal or inject code."""

    def _funcs_only_script(self):
        with open(COPILOT_S, encoding="utf-8") as f:
            lines = f.readlines()
        funcs_path = os.path.join(self.home, "copilot-s-funcs.sh")
        with open(funcs_path, "w", encoding="utf-8") as f:
            f.writelines(lines[:-1])
        return funcs_path

    def test_get_session_name_handles_adversarial_path(self):
        funcs_path = self._funcs_only_script()
        weird_dir = os.path.join(self.home, "state", "it's_weird_$(touch pwned)")
        os.makedirs(weird_dir)
        with open(os.path.join(weird_dir, "events.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"type":"user.message","data":{"content":"Hello world"}}\n')

        script = f'source "{funcs_path}"; get_session_name "$1"'
        result = run(
            ["bash", "-c", script, "_", weird_dir],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "Hello world")
        # The path must never have been executed as code.
        self.assertFalse(os.path.exists(os.path.join(self.home, "pwned")))
        self.assertFalse(os.path.exists("pwned"))


class TestInstallerHelpNotTruncated(BaseHomeTestCase):
    """install.sh/uninstall.sh --help must print the *entire* header
    comment block, not a brittle fixed line range that silently truncates
    when the header grows."""

    def _header_comment_lines(self, script_path):
        lines = []
        with open(script_path, encoding="utf-8") as f:
            all_lines = f.readlines()
        for line in all_lines[1:]:  # skip shebang
            if line.startswith("#"):
                lines.append(line)
            else:
                break
        return lines

    def test_install_help_prints_full_header(self):
        result = run([INSTALL_SH, "--help"], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        header_lines = self._header_comment_lines(INSTALL_SH)
        # Every non-trivial line of the header comment must appear in the
        # rendered help output (this catches any fixed-range truncation).
        for line in header_lines:
            text = line.lstrip("#").strip()
            if text:
                self.assertIn(text, result.stdout, f"missing header line: {text!r}")

    def test_uninstall_help_prints_full_header(self):
        result = run([UNINSTALL_SH, "--help"], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        header_lines = self._header_comment_lines(UNINSTALL_SH)
        for line in header_lines:
            text = line.lstrip("#").strip()
            if text:
                self.assertIn(text, result.stdout, f"missing header line: {text!r}")


class TestInstallerPrefixArgValidation(BaseHomeTestCase):
    """`--prefix` with no following value must fail fast with a clear
    error/usage and a nonzero exit code — not an `unbound variable` crash
    (install.sh runs under `set -euo pipefail`)."""

    def test_prefix_without_value_errors_cleanly(self):
        result = run(
            [INSTALL_SH, "--prefix"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unbound variable", result.stderr)
        self.assertIn("--prefix", result.stderr)

    def test_prefix_without_value_does_not_crash_with_set_u(self):
        # Specifically guard against the `$2: unbound variable` failure
        # mode from `set -u` when --prefix is the last argument.
        result = run(
            [INSTALL_SH, "--dry-run", "--prefix"],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unbound variable", result.stderr)

    def test_prefix_with_value_still_works(self):
        custom_prefix = os.path.join(self.home, "custom-bin")
        result = run(
            [INSTALL_SH, "--prefix", custom_prefix],
            env=self.env(),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.exists(os.path.join(custom_prefix, "copilot-s")))


class TestContextMetricsSessionManager(BaseHomeTestCase):
    """Drive copilot-s through a PTY with a fake Copilot CLI and helper to
    check native naming, conservative enrollment, and stop-time handling."""

    CONTEXT_SUMMARY = (
        "Context: 73.2% (732/1,000 tokens) last observed before compaction "
        "· Compactions: 2 successful"
    )
    EMPTY_LOCAL_PROMPT = "Show all sessions [a]"

    def setUp(self):
        BaseHomeTestCase.setUp(self)
        self.cwd = os.path.realpath(os.path.join(self.home, "worktree"))
        os.makedirs(self.cwd)
        subprocess.run(["git", "init", "-q", self.cwd], check=True)
        subprocess.run(
            ["git", "-C", self.cwd, "symbolic-ref", "HEAD", "refs/heads/ABC-123"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", self.cwd, "-c", "user.name=Tester", "-c",
             "user.email=test@example.com", "commit", "--allow-empty", "-m", "fixture"],
            check=True, stdout=subprocess.DEVNULL,
        )
        self.state_dir = os.path.join(self.home, ".copilot", "session-state")
        os.makedirs(self.state_dir, exist_ok=True)
        self.sessions_file = os.path.join(self.home, ".copilot-sessions")
        self.fake_bin = os.path.join(self.home, "fake-bin")
        os.makedirs(self.fake_bin)
        self.helper_log = os.path.join(self.home, "helper.jsonl")
        self.copilot_log = os.path.join(self.home, "copilot.json")
        self.helper = os.path.join(self.home, "fake-task-report.py")
        with open(self.helper, "w", encoding="utf-8") as f:
            f.write(
                "#!%s\n"
                "import json, os, sys\n"
                "with open(os.environ['HELPER_LOG'], 'a', encoding='utf-8') as log:\n"
                "    log.write(json.dumps({'command': sys.argv[1], 'args': sys.argv[2:]}) + '\\n')\n"
                "command = sys.argv[1]\n"
                "if command == 'context-list':\n"
                "    labels = json.loads(os.environ.get('FAKE_CONTEXT_LABELS', '{}'))\n"
                "    for session_id in sys.stdin.read().splitlines():\n"
                "        print(labels.get(session_id, ''))\n"
                "elif command == 'context-update':\n"
                "    if os.environ.get('FAIL_CONTEXT_UPDATE') == '1':\n"
                "        print('simulated context update failure', file=sys.stderr)\n"
                "        sys.exit(7)\n"
                "    if os.environ.get('CONTEXT_UPDATE_EXIT'):\n"
                "        print('simulated context enrollment verification warning', file=sys.stderr)\n"
                "        sys.exit(int(os.environ['CONTEXT_UPDATE_EXIT']))\n"
                "    print(%r)\n"
                % (sys.executable, self.CONTEXT_SUMMARY)
            )
        os.chmod(self.helper, os.stat(self.helper).st_mode | stat.S_IEXEC)

        copilot = os.path.join(self.fake_bin, "copilot")
        with open(copilot, "w", encoding="utf-8") as f:
            f.write(
                "#!%s\n"
                "import datetime, json, os, pathlib, shutil, sys\n"
                "with open(os.environ['COPILOT_LOG'], 'w', encoding='utf-8') as log:\n"
                "    json.dump(sys.argv[1:], log)\n"
                "def option_value(long_flag, short_flag=None):\n"
                "    args = iter(sys.argv[1:])\n"
                "    for arg in args:\n"
                "        if arg == '--':\n"
                "            break\n"
                "        if arg == long_flag or (short_flag and arg == short_flag):\n"
                "            value = next(args, None)\n"
                "            if value is not None and not value.startswith('-'):\n"
                "                return value\n"
                "            if value == '--':\n"
                "                break\n"
                "        elif arg.startswith(long_flag + '='):\n"
                "            return arg.split('=', 1)[1]\n"
                "        elif short_flag and arg.startswith(short_flag) and arg != short_flag:\n"
                "            return arg[len(short_flag):]\n"
                "        # Only the required-value options exercised by these fixtures.\n"
                "        elif arg in ('-p', '--prompt', '-i', '--interactive', '--agent',\n"
                "                     '--model', '--auto-tier', '-n', '--name', '--session-id'):\n"
                "            if next(args, None) == '--':\n"
                "                break\n"
                "    return None\n"
                "name = option_value('--name', '-n')\n"
                "root = pathlib.Path(os.environ['HOME']) / '.copilot' / 'session-state'\n"
                "mode = os.environ.get('FAKE_COPILOT_MODE', 'idle')\n"
                "launched_directory = None\n"
                "if mode in ('new', 'multiple'):\n"
                "    session_ids = os.environ.get('FAKE_SESSION_IDS', 'fresh-session').split(',')\n"
                "    assigned = option_value('--session-id')\n"
                "    if assigned:\n"
                "        session_ids[0] = assigned\n"
                "    for index, session_id in enumerate(session_ids):\n"
                "        directory = root / session_id\n"
                "        if directory.is_file():\n"
                "            directory.unlink()\n"
                "        directory.mkdir(parents=True, exist_ok=True)\n"
                "        created = datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')\n"
                "        created = os.environ.get('FAKE_QUIT_CREATED_AT', created)\n"
                "        cwd = os.environ.get('FAKE_SESSION_CWD', os.getcwd())\n"
                "        if index == 0:\n"
                "            cwd = os.environ.get('FAKE_FIRST_SESSION_CWD', cwd)\n"
                "        title = (name if name is not None else 'Fake session') if index == 0 else 'Concurrent session'\n"
                "        (directory / 'workspace.yaml').write_text(\n"
                "            ('created_at: ' + created + '\\n' if created else '') + 'cwd: ' + cwd + '\\n' + 'name: ' + title + '\\n',\n"
                "            encoding='utf-8')\n"
                "        if index == 0:\n"
                "            launched_directory = directory\n"
                "else:\n"
                "    session_id = (os.environ.get('FAKE_RESUMED_SESSION') or\n"
                "                  option_value('--resume', '-r') or option_value('--session-id'))\n"
                "    if session_id:\n"
                "        launched_directory = root / session_id\n"
                "def set_title(directory, title):\n"
                "    workspace = directory / 'workspace.yaml'\n"
                "    lines = [line for line in workspace.read_text(encoding='utf-8').splitlines()\n"
                "             if not line.startswith('name:')]\n"
                "    workspace.write_text('\\n'.join(lines) + '\\nname: ' + title + '\\n', encoding='utf-8')\n"
                "if launched_directory is not None and not os.environ.get('FAKE_NO_TOUCH'):\n"
                "    if name is not None:\n"
                "        set_title(launched_directory, name)\n"
                "    title = next(line[6:] for line in (launched_directory / 'workspace.yaml').read_text(\n"
                "        encoding='utf-8').splitlines() if line.startswith('name: '))\n"
                "    print('FAKE_COPILOT_TITLE: ' + json.dumps(title), flush=True)\n"
                "    if 'FAKE_RENAME_TO' in os.environ:\n"
                "        set_title(launched_directory, os.environ['FAKE_RENAME_TO'])\n"
                "    if os.environ.get('FAKE_REPLACE_WORKSPACE'):\n"
                "        workspace = launched_directory / 'workspace.yaml'\n"
                "        replacement = launched_directory / 'workspace.replacement'\n"
                "        replacement.write_bytes(workspace.read_bytes())\n"
                "        replacement.replace(workspace)\n"
                "    if 'FAKE_FIRST_MESSAGE' in os.environ:\n"
                "        workspace = launched_directory / 'workspace.yaml'\n"
                "        workspace.write_text(''.join(line for line in workspace.read_text().splitlines(True)\n"
                "                                     if not line.startswith('name:')))\n"
                "        event = {'type': 'user.message', 'data': {'content': os.environ['FAKE_FIRST_MESSAGE']}}\n"
                "        (launched_directory / 'events.jsonl').write_text(json.dumps(event) + '\\n')\n"
                "    if os.environ.get('FAKE_QUIT_TELEMETRY') == '1':\n"
                "        now = datetime.datetime.now(datetime.timezone.utc)\n"
                "        events = [\n"
                "            {'type': 'session.compaction_start', 'data': {'currentTokens': 30, 'tokenLimit': 100}},\n"
                "            {'type': 'session.compaction_complete', 'data': {'success': True}},\n"
                "        ]\n"
                "        (launched_directory / 'events.jsonl').write_text(''.join(\n"
                "            json.dumps(dict(event, timestamp=now.isoformat())) + '\\n' for event in events))\n"
                "        span = {'type': 'span', 'name': 'chat gpt-6-luna', 'traceId': 'fixture-trace',\n"
                "                'spanId': 'fixture-span', 'startTime': [int(now.timestamp()), now.microsecond * 1000],\n"
                "                'endTime': [int(now.timestamp()) + 1, now.microsecond * 1000],\n"
                "                'attributes': {'gen_ai.conversation.id': launched_directory.name,\n"
                "                               'gen_ai.response.model': 'gpt-6-luna',\n"
                "                               'gen_ai.usage.input_tokens': 47, 'gen_ai.usage.output_tokens': 3}}\n"
                "        pathlib.Path(os.environ['COPILOT_OTEL_FILE_EXPORTER_PATH']).write_text(json.dumps(span) + '\\n')\n"
                "if os.environ.get('FAKE_SWITCH_SESSION'):\n"
                "    print('FAKE_ACTIVE_AFTER_RESUME: ' + os.environ['FAKE_SWITCH_SESSION'], flush=True)\n"
                "if os.environ.get('FAKE_HIDE_BEFORE_EXIT') and launched_directory is not None:\n"
                "    launched_directory.rename(pathlib.Path(os.environ['HOME']) / 'moved-before-exit')\n"
                "if os.environ.get('FAKE_SWAP_WITH') and launched_directory is not None:\n"
                "    launched_directory.rename(pathlib.Path(os.environ['HOME']) / 'launch-original')\n"
                "    shutil.copytree(root / os.environ['FAKE_SWAP_WITH'], launched_directory)\n"
                "sys.exit(int(os.environ.get('FAKE_COPILOT_EXIT', '0')))\n"
                % sys.executable
            )
        os.chmod(copilot, os.stat(copilot).st_mode | stat.S_IEXEC)

    def _env(self, extra=None):
        additions = {
            "PATH": os.pathsep.join(
                [self.fake_bin, os.path.dirname(sys.executable), "/usr/bin", "/bin"]
            ),
            "COPILOT_TASK_REPORT_HELPER": self.helper,
            "HELPER_LOG": self.helper_log,
            "COPILOT_LOG": self.copilot_log,
            "PWD": self.cwd,
        }
        if extra:
            additions.update(extra)
        return self.env(additions)

    def _run_tty(
        self, env, actions=(), timeout=20, copilot_s_args=(), input_burst=None,
        *, cwd=None, on_hangup=None, after_group_signal=None,
    ):
        """Run the real script with a controlling terminal and answer prompts
        only when they appear, so flush_stdin cannot consume later answers.

        ``input_burst`` is a (prompt marker, text) pair used to simulate
        multiple lines pasted together while the first prompt is displayed.
        An action response may be a callable returning text, for changes
        synchronized with a real prompt (such as acquiring a test flock).
        A None response closes this run's PTY master to cause a hangup;
        on_hangup, if supplied, runs after the close (e.g. to release a gate).
        A signal.Signals response sends a signal to the isolated PTY process
        group; after_group_signal, if supplied, runs only after delivery is requested.
        Each action consumes its prompt marker, so a repeated action waits
        for the next menu rather than matching the one already answered.
        Set ``cwd`` to exercise a different directory or logical PWD.

        These existing session-launch tests acknowledge the new empty-list
        menu once, separately from their legacy name/save action counts.
        Model-refresh/menu tests below use a separate strictly scripted driver:
        they never auto-acknowledge this prompt and verify p cannot launch.
        """
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(cwd if cwd is not None else self.cwd)
            if cwd is not None:
                env = {**env, "PWD": cwd}
            os.execve(
                "/bin/bash",
                ["/bin/bash", COPILOT_S, *copilot_s_args],
                {**env, "QUIT_TEST_LAUNCHER_PID": str(os.getpid())},
            )
        output = bytearray()
        actions = list(actions)
        action_index = 0
        action_offset = 0
        input_burst_sent = False
        empty_menu_acknowledged = False
        status = None
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if master is None and status is not None:
                    break
                readable, _, _ = select.select([] if master is None else [master], [], [], 0.1)
                if readable:
                    try:
                        chunk = os.read(master, 8192)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        os.close(master)
                        master = None
                        continue
                    output.extend(chunk)
                    if (
                        not empty_menu_acknowledged
                        and b"Start a new session? [Enter/n = new, p, r, q]:" in output
                    ):
                        os.write(master, b"\n")
                        empty_menu_acknowledged = True
                    if (
                        input_burst is not None
                        and not input_burst_sent
                        and input_burst[0].encode() in output
                    ):
                        os.write(master, input_burst[1].encode())
                        input_burst_sent = True
                    while action_index < len(actions):
                        marker, response = actions[action_index]
                        marker = marker.encode()
                        match = output.find(marker, action_offset)
                        if match < 0:
                            break
                        action_offset = match + len(marker)
                        if callable(response):
                            response = response()
                        action_index += 1
                        if response is None:
                            os.close(master)
                            master = None
                            if on_hangup is not None:
                                on_hangup()
                            break
                        if isinstance(response, signal.Signals):
                            self.assertEqual(os.getpgid(pid), pid)
                            self.assertNotEqual(os.getpgrp(), pid)
                            os.killpg(pid, response)
                            if after_group_signal is not None:
                                after_group_signal()
                        else:
                            os.write(master, response.encode())
                if status is None:
                    waited, child_status = os.waitpid(pid, os.WNOHANG)
                    if waited == pid:
                        status = os.waitstatus_to_exitcode(child_status)
                elif not readable:
                    break
            else:
                raise AssertionError(
                    "copilot-s PTY run timed out:\n%s"
                    % output.decode("utf-8", errors="replace")
                )
        finally:
            if status is None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            if master is not None:
                os.close(master)
        return (
            status,
            output.decode("utf-8", errors="replace"),
            action_index + int(input_burst_sent),
        )

    def _helper_calls(self):
        if not os.path.exists(self.helper_log):
            return []
        with open(self.helper_log, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def _session(self, session_id, *, sidecar=False, name=None, cwd=None):
        directory = os.path.join(self.state_dir, session_id)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "workspace.yaml"), "w", encoding="utf-8") as f:
            f.write(
                "created_at: 2026-10-13T10:00:00Z\n"
                "cwd: %s\n"
                "branch: ABC-123\n"
                "name: %s\n"
                % (cwd or self.cwd, name or session_id)
            )
        if sidecar:
            with open(os.path.join(directory, "copilot-s-context.json"), "w", encoding="utf-8") as f:
                f.write("{}\n")
        return directory

    def _commands(self, name):
        return [call for call in self._helper_calls() if call["command"] == name]

    def _copilot_args(self):
        with open(self.copilot_log, encoding="utf-8") as f:
            args = without_generated_usage_file(self, json.load(f), self.home)
        # Older naming/forwarding assertions do not concern the generated ID.
        # Dedicated identity tests assert the unmodified argv and actual path.
        if "--session-id" in args:
            i = args.index("--session-id")
            if i + 1 < len(args) and re.fullmatch(
                r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", args[i + 1]
            ):
                del args[i:i + 2]
        return args

    def _assigned_id(self):
        with open(self.copilot_log, encoding="utf-8") as f:
            args = json.load(f)
        if "--session-id" not in args:
            return None
        i = args.index("--session-id")
        return args[i + 1] if i + 1 < len(args) else None

    def _native_name(self, session_id):
        with open(
            os.path.join(self.state_dir, session_id, "workspace.yaml"),
            encoding="utf-8",
        ) as f:
            return next(line[6:].rstrip("\n") for line in f if line.startswith("name: "))

    def _session_rows(self):
        with open(self.sessions_file, encoding="utf-8") as f:
            return [line.rstrip("\n").split("|") for line in f if line.strip()]

    def _run_record(self):
        runs = list(Path(self.home, ".copilot", "session-reports", "runs").glob("*/run.json"))
        self.assertEqual(len(runs), 1, runs)
        return json.loads(runs[0].read_text(encoding="utf-8"))

    def _quit_task_report_path(self):
        return Path(self.home, ".copilot", "task-reports", "tasks", "ABC-123.json")

    def _assert_quit_reports_persisted(self, sid, *, context=False):
        report_path = self._quit_task_report_path()
        self.assertTrue(report_path.is_file(), report_path)
        task = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(task["totals"]["prompt_tokens"], 47)
        self.assertEqual(task["totals"]["call_count"], 1)
        record = self._run_record()
        self.assertEqual(record["state"], "completed")
        self.assertEqual(record["session"]["id"], sid)
        self.assertEqual(record["usage"]["input_tokens"], 47)
        if context:
            sidecar = Path(self.state_dir, sid, "copilot-s-context.json")
            self.assertTrue(sidecar.is_file(), sidecar)
            metrics = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(metrics["successful_compactions"], 1)
        self.assertEqual(list(Path(self.home).glob("copilot-s-stop.*")), [])
        return record

    @contextmanager
    def _quit_report_gates(self, *commands, fail="", interrupt_after_finish=False,
                           interrupt_every_finish=False):
        """Wrap the real reporters; the test controls when each can proceed."""
        observer = Path(self.home, "gated-report.py")
        observer.write_text(
            """\
import fcntl, os, pathlib, runpy, signal, subprocess, sys

command = sys.argv[1]
home = pathlib.Path(os.environ["HOME"])
with (home / "quit-helper-calls").open("a") as log:
    log.write(command + "\\n")
gate = home / ("hold-" + command)
if gate.is_file():
    try:
        with gate.open() as holder:
            # The launcher captures the helper's output; signal on its TTY instead.
            with open("/dev/tty", "w") as terminal:
                print("Reporting gate: " + command, file=terminal)
            fcntl.flock(holder, fcntl.LOCK_EX)
    except KeyboardInterrupt:
        sys.exit(130)
if command == os.environ["QUIT_TEST_FAIL"]:
    print("simulated " + command + " failure", file=sys.stderr)
    sys.exit(7)
real_helper = "QUIT_TEST_SESSION_REPORT" if command in ("start", "finish") else "QUIT_TEST_TASK_REPORT"
try:
    runpy.run_path(os.environ[real_helper], run_name="__main__")
except SystemExit as result:
    if result.code not in (None, 0):
        raise
checkpoint = home / "first-finalized-run.json"
if command == "finish" and (os.environ["QUIT_TEST_INTERRUPT_FINISH"] == "always" or
                            (os.environ["QUIT_TEST_INTERRUPT_FINISH"] == "1" and not checkpoint.exists())):
    # Kill only the report worker, after the real writer has returned.
    launcher = int(os.environ["QUIT_TEST_LAUNCHER_PID"])
    assert os.getpgid(0) == launcher
    worker = os.getppid()
    while worker > 1 and worker != launcher:
        parent = int(subprocess.check_output(["/bin/ps", "-o", "ppid=", "-p", str(worker)]))
        if parent == launcher:
            break
        worker = parent
    assert worker > 1 and worker != launcher and os.getpgid(worker) == launcher
    [record] = (home / ".copilot/session-reports/runs").glob("*/run.json")
    if not checkpoint.exists():
        checkpoint.write_bytes(record.read_bytes())
    os.kill(worker, signal.SIGKILL)
""",
            encoding="utf-8",
        )
        with ExitStack() as stack:
            gates = {}
            for command in commands:
                gate = stack.enter_context(Path(self.home, "hold-" + command).open("w"))
                fcntl.flock(gate, fcntl.LOCK_EX)
                gates[command] = gate

            def release(command):
                fcntl.flock(gates[command], fcntl.LOCK_UN)
                return ""

            yield {
                "COPILOT_TASK_REPORT_HELPER": str(observer),
                "COPILOT_SESSION_REPORT_HELPER": str(observer),
                "QUIT_TEST_TASK_REPORT": TASK_HELPER,
                "QUIT_TEST_SESSION_REPORT": SESSION_REPORT_HELPER,
                "QUIT_TEST_FAIL": fail,
                "QUIT_TEST_INTERRUPT_FINISH": (
                    "always" if interrupt_every_finish else str(int(interrupt_after_finish))
                ),
            }, release

    def _gate_quit_shell_command(self, utility, stage, argv_prefix, *, after_launch=False):
        """Block only the matching invocation; pass all others through."""
        shim = Path(self.fake_bin, utility)
        real = shutil.which(utility, path="/usr/bin:/bin")
        self.assertIsNotNone(real)
        shim.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, pathlib, sys\n"
            f"prefix = {argv_prefix!r}\n"
            f"after_launch = {after_launch!r}\n"
            "if sys.argv[1:1 + len(prefix)] == prefix and (not after_launch or pathlib.Path(os.environ['COPILOT_LOG']).exists()):\n"
            f"    gate = pathlib.Path(os.environ['HOME'], 'hold-' + {stage!r})\n"
            "    with gate.open() as holder:\n"
            "        with open('/dev/tty', 'w') as terminal:\n"
            f"            print('Shell gate: ' + {stage!r}, file=terminal)\n"
            "        fcntl.flock(holder, fcntl.LOCK_EX)\n"
            f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)

    def _gate_staged_delete(self):
        """Pause the staged deletion at its first unlink, without touching real sessions."""
        shim = Path(self.fake_bin, "python3")
        shim.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, pathlib, sys\n"
            "if len(sys.argv) > 2 and sys.argv[1] == '-c' and 'def empty_bound_dir(fd):' in sys.argv[2]:\n"
            "    code = sys.argv[2]\n"
            "    original_unlink = os.unlink\n"
            "    gated = False\n"
            "    def gated_unlink(*args, **kwargs):\n"
            "        global gated\n"
            "        if not gated:\n"
            "            gated = True\n"
            "            gate = pathlib.Path(os.environ['HOME'], 'hold-delete')\n"
            "            with gate.open() as holder:\n"
            "                with open('/dev/tty', 'w') as terminal:\n"
            "                    print('Python gate: delete', file=terminal)\n"
            "                fcntl.flock(holder, fcntl.LOCK_EX)\n"
            "        return original_unlink(*args, **kwargs)\n"
            "    os.unlink = gated_unlink\n"
            "    sys.argv = ['-c', *sys.argv[3:]]\n"
            "    exec(compile(code, '<string>', 'exec'), {'__name__': '__main__'})\n"
            "    sys.exit(0)\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)

    def _gate_post_report_registry_lock(self):
        shim = Path(self.fake_bin, "python3")
        shim.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, pathlib, sys\n"
            "if (len(sys.argv) > 2 and sys.argv[1] == '-c' and 'fcntl.flock(9,' in sys.argv[2]\n"
            "        and pathlib.Path(os.environ['COPILOT_LOG']).exists()):\n"
            "    with pathlib.Path(os.environ['HOME'], 'hold-save').open() as holder:\n"
            "        with open('/dev/tty', 'w') as terminal:\n"
            "            print('Python gate: save', file=terminal)\n"
            "        fcntl.flock(holder, fcntl.LOCK_EX)\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)

    def _fail_staged_delete(self, successful_unlinks):
        shim = Path(self.fake_bin, "python3")
        shim.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "if len(sys.argv) > 2 and sys.argv[1] == '-c' and 'def empty_bound_dir(fd):' in sys.argv[2]:\n"
            "    code = sys.argv[2]\n"
            "    original = os.unlink\n"
            "    count = 0\n"
            "    def fail_unlink(*args, **kwargs):\n"
            "        global count\n"
            f"        if count >= {successful_unlinks}:\n"
            "            raise OSError('injected staged deletion failure')\n"
            "        count += 1\n"
            "        return original(*args, **kwargs)\n"
            "    os.unlink = fail_unlink\n"
            "    sys.argv = ['-c', *sys.argv[3:]]\n"
            "    exec(compile(code, '<string>', 'exec'), {'__name__': '__main__'})\n"
            "    sys.exit(0)\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)

    def _checked_tty(self, actions, *, env=None, cwd=None, args=()):
        status, output, answered = self._run_tty(
            env if env is not None else self._env(), actions=actions,
            cwd=cwd, copilot_s_args=args,
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(answered, len(actions), output)
        return output

    def _reclassify_actions(self, destination, *, confirm="yes\n", quit_prompt="Select session to resume"):
        return [
            ("Select session to resume", "m\n"),
            ("Session number", "1\n"),
            ("Destination directory", os.fspath(destination) + "\n"),
            ("Type yes to confirm", confirm),
            (quit_prompt, "q\n"),
        ]

    def test_all_sessions_hides_internal_workspaces_without_skipping_index_import(self):
        internal = Path(self.home, ".copilot")
        # A recorded workspace need not still exist.
        descendant = internal / "retired project" / "nested"
        prefix_neighbor = Path(self.home, ".copilot-project")
        prefix_neighbor.mkdir()
        fixtures = (
            ("internal-root", "Exact internal root", internal),
            ("internal-descendant", "Nested internal workspace", descendant),
            ("prefix-neighbor", "Similar prefix project", prefix_neighbor),
        )
        original_files = {}
        for session_id, title, cwd in fixtures:
            directory = Path(self._session(session_id, name=title, cwd=str(cwd)))
            (directory / "events.jsonl").write_bytes(
                b'{"type":"user.message","data":{"content":"Retained history"}}\n'
            )
            original_files[directory] = {p.name: p.read_bytes() for p in directory.iterdir()}

        quit_menu = [("Select session to resume", "q\n")]
        output = self._checked_tty(quit_menu, args=["--all"])
        self.assertIn("All Sessions", output)
        self.assertIn("Similar prefix project", output)
        self.assertNotIn("Exact internal root", output)
        self.assertNotIn("Nested internal workspace", output)
        self.assertCountEqual(
            self._session_rows(),
            [[session_id, title, "2026-10-13T10:00:00Z", str(cwd)]
             for session_id, title, cwd in fixtures],
        )
        index = Path(self.sessions_file)
        imported = index.read_bytes()

        output = self._checked_tty(quit_menu, cwd=str(internal))
        self.assertIn("No sessions for current directory. Showing all.", output)
        self.assertNotIn("Exact internal root", output)
        output = self._checked_tty(quit_menu, cwd=str(prefix_neighbor))
        self.assertIn("Similar prefix project", output)
        self.assertEqual(index.read_bytes(), imported)
        for directory, files in original_files.items():
            self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, files)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_session_lists_normalize_home_and_workspace_aliases(self):
        home = Path(self.home).resolve()
        internal = home / ".copilot"
        home_alias = home / "home alias"
        home_alias.symlink_to(home, target_is_directory=True)
        inward = home / "internal alias"
        inward.symlink_to(internal, target_is_directory=True)
        outward = home_alias / ".copilot" / "external alias"
        outward.symlink_to(self.cwd, target_is_directory=True)

        # Both alias targets exist, but the previously recorded workspace
        # suffixes no longer do. The external alias must stay visible.
        fixtures = (
            ("physical-home-root", "Physical Copilot root", internal, False),
            ("alias-to-internal", "Alias to removed internal workspace", inward / "old tools", False),
            ("alias-to-external", "Alias to removed external workspace", outward / "old project", True),
            ("ordinary-project", "Ordinary local workspace", self.cwd, True),
        )
        index = Path(self.sessions_file)
        original_index = "".join(
            f"{session_id}|{title}|2026-10-13T10:00:00Z|{self.cwd}\n"
            for session_id, title, _, _ in fixtures
        ).encode()
        index.write_bytes(original_index)
        original_workspaces = {}
        for session_id, title, cwd, _ in fixtures:
            path = Path(self._session(session_id, name=title, cwd=str(cwd)), "workspace.yaml")
            original_workspaces[path] = path.read_bytes()

        quit_menu = [("Select session to resume", "q\n")]
        for args in ((), ("--all",)):
            output = self._checked_tty(quit_menu, env=self._env({"HOME": str(home_alias)}), args=args)
            for session_id, title, _, visible in fixtures:
                with self.subTest(args=args, session=session_id):
                    self.assertEqual(title in output, visible, output)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual({p: p.read_bytes() for p in original_workspaces}, original_workspaces)

    def test_all_sessions_hides_single_and_double_quoted_internal_workspaces(self):
        internal = Path(self.home, ".copilot")
        single_path = str(internal / "retired user's tools")
        double_path = str(internal / 'retired "tool cache"')
        fixtures = (
            ("single-quoted", "Single-quoted internal workspace", "'" + single_path.replace("'", "''") + "'"),
            ("double-quoted", "Double-quoted internal workspace", json.dumps(double_path)),
        )
        for session_id, title, yaml_scalar in fixtures:
            self._session(session_id, name=title, cwd=yaml_scalar)
        self._session("quoted-external", name="Double-quoted external workspace", cwd=json.dumps(self.cwd))

        output = self._checked_tty([("Select session to resume", "q\n")], args=["--all"])
        self.assertIn("Double-quoted external workspace", output)
        indexed_ids = {row[0] for row in self._session_rows()}
        for session_id, title, _ in fixtures:
            with self.subTest(session=session_id):
                self.assertIn(session_id, indexed_ids)
                self.assertNotIn(title, output)

    def test_session_lists_decode_yaml_cwd_escapes_and_keep_malformed_rows(self):
        internal = Path(self.home, ".copilot")
        alias = Path(self.home, "copilot alias")
        alias.symlink_to(internal, target_is_directory=True)
        unicode_alias = Path(self.home, "copilot \U0001f680")
        unicode_alias.symlink_to(internal, target_is_directory=True)
        # A valid escape must decode to reach the symlink. A malformed
        # scalar must stay visible even when its prefix looks internal.
        linked_path = json.dumps(str(alias / "retired project"))
        internal_path = json.dumps(str(internal / "retired project"))
        fixtures = (
            ("bad-hex", "Truncated YAML hex escape",
             internal_path.replace("retired project", r"retired\x2"), True),
            ("valid-hex", "Valid YAML hex escape",
             linked_path.replace(alias.name, r"copilot\x20alias"), False),
            ("valid-long", "Valid long YAML Unicode escape",
             linked_path.replace(alias.name, r"copilot\U00000020alias"), False),
            ("escaped-break", "Valid escaped line continuation",
             linked_path.replace(alias.name, "copi\\\n    lot alias"), False),
            ("surrogate-pair", "Valid JSON surrogate pair",
             json.dumps(str(unicode_alias / "retired project"), ensure_ascii=True), False),
            ("bad-unknown", "Unknown YAML escape",
             internal_path.replace("retired project", r"retired\qproject"), True),
            ("lone-high", "Lone high surrogate",
             internal_path.replace("retired project", r"retired\uD83D"), True),
            ("lone-low", "Lone low surrogate",
             internal_path.replace("retired project", r"retired\uDE80"), True),
            ("mismatched-pair", "Mismatched surrogate pair",
             internal_path.replace("retired project", r"retired\uD83D\u0041"), True),
        )
        index = Path(self.sessions_file)
        original_index = "".join(
            f"{session_id}|{title}|2026-10-13T10:00:00Z|{self.cwd}\n"
            for session_id, title, _, _ in fixtures
        ).encode()
        index.write_bytes(original_index)
        original_workspaces = {}
        for session_id, title, scalar, _ in fixtures:
            path = Path(self._session(session_id, name=title, cwd=scalar), "workspace.yaml")
            original_workspaces[path] = path.read_bytes()

        quit_menu = [("Select session to resume", "q\n")]
        for args in ((), ("--all",)):
            output = self._checked_tty(quit_menu, args=args)
            for session_id, title, _, visible in fixtures:
                with self.subTest(args=args, session=session_id):
                    self.assertEqual(title in output, visible, output)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual({p: p.read_bytes() for p in original_workspaces}, original_workspaces)

    def test_session_lists_follow_recorded_workspace_in_both_reclassification_directions(self):
        internal = Path(self.home, ".copilot")
        hidden = Path(self._session(
            "moved-out", name="Internal workspace listed outside", cwd=str(internal / "tools"),
        ), "workspace.yaml")
        visible = Path(self._session(
            "move-in", name="External project listed inside",
        ), "workspace.yaml")
        original_workspaces = {p: p.read_bytes() for p in (hidden, visible)}
        index = Path(self.sessions_file)
        # An internal session moved out before this filter was introduced.
        moved_out = f"moved-out|Internal workspace listed outside|2026-10-13T10:00:00Z|{self.cwd}\n"
        move_in = "move-in|External project listed inside|2026-10-13T10:00:00Z|"
        index.write_text(moved_out + move_in + self.cwd + "\n", encoding="utf-8")

        quit_menu = [("Select session to resume", "q\n")]
        output = self._checked_tty(quit_menu)
        self.assertIn("External project listed inside", output)
        self.assertNotIn("Internal workspace listed outside", output)

        output = self._checked_tty(
            self._reclassify_actions("~/.copilot", quit_prompt=self.EMPTY_LOCAL_PROMPT),
        )
        self.assertIn(f"New list location:      {internal}", output)
        self.assertNotIn("Internal workspace listed outside", output)
        moved_index = (moved_out + move_in + str(internal) + "\n").encode()
        self.assertEqual(index.read_bytes(), moved_index)

        for cwd, args in ((str(internal), ()), (self.cwd, ("--all",))):
            with self.subTest(cwd=cwd, args=args):
                output = self._checked_tty(quit_menu, cwd=cwd, args=args)
                self.assertIn("External project listed inside", output)
                self.assertNotIn("Internal workspace listed outside", output)
        self.assertEqual(index.read_bytes(), moved_index)
        self.assertEqual({p: p.read_bytes() for p in original_workspaces}, original_workspaces)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_session_lists_keep_indexed_sessions_when_workspace_is_unknown(self):
        internal = Path(self.home, ".copilot")
        index = Path(self.sessions_file)
        original_row = f"unknown-workspace|Unknown workspace|2026-10-13T10:00:00Z|{internal}\n".encode()
        quit_menu = [("Select session to resume", "q\n")]
        for metadata in ("missing file", "missing cwd", "unreadable file"):
            with self.subTest(metadata=metadata):
                workspace = Path(self._session("unknown-workspace", cwd=str(internal)), "workspace.yaml")
                index.write_bytes(original_row)
                if metadata == "missing file":
                    workspace.unlink()
                elif metadata == "missing cwd":
                    workspace.write_text("name: Unknown workspace\n", encoding="utf-8")
                else:
                    workspace.chmod(0)
                    self.addCleanup(workspace.chmod, 0o600)
                    if os.access(workspace, os.R_OK):
                        self.skipTest("the test process can read mode-000 metadata")

                for args in ((), ("--all",)):
                    output = self._checked_tty(quit_menu, cwd=str(internal), args=args)
                    self.assertIn("Unknown workspace", output)
                self.assertEqual(index.read_bytes(), original_row)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_changes_only_one_list_row_and_filters_exactly(self):
        destination = Path(self.cwd, "list destination with spaces")
        child = destination / "nested"
        child.mkdir(parents=True)
        selected = Path(self._session("move-me", name="Original title"))
        workspace = selected / "workspace.yaml"
        history = selected / "events.jsonl"
        history.write_bytes(b'{"type":"user.message","data":{"content":"Keep this history"}}\n')
        original_workspace = workspace.read_bytes()
        original_history = history.read_bytes()
        self._session("move-me-too", name="Source neighbor")
        self._session("destination-neighbor", name="Destination neighbor", cwd=str(destination))
        self._session("child-neighbor", name="Nested neighbor", cwd=str(child))
        index = Path(self.sessions_file)
        target_prefix = b"move-me|Selected wrapper alias|2026-10-12T10:00:00Z|"
        source_row = target_prefix + os.fsencode(self.cwd)
        other_rows = (
            f"move-me-too|Source neighbor|2026-10-13T10:00:00Z|{self.cwd}\n\n"
            f"destination-neighbor|Destination neighbor|2026-10-13T10:00:00Z|{destination}\n"
            f"child-neighbor|Nested neighbor|2026-10-13T10:00:00Z|{child}"
        ).encode()
        index.write_bytes(source_row + b"\n" + other_rows)

        output = self._checked_tty(self._reclassify_actions(destination.name + "/."))
        self.assertIn(f"Previous list location: {self.cwd}", output)
        self.assertIn(f"New list location:      {destination}", output)
        self.assertIn("Only the copilot-s list changes", output)
        self.assertIn("working directory, files, history, and cleanup scope stay", output)
        redisplay = output.split(f"Session now appears in the copilot-s list for {destination}", 1)[1]
        self.assertNotIn("Selected wrapper alias", redisplay)
        self.assertIn("Source neighbor", redisplay)
        self.assertEqual(index.read_bytes(), target_prefix + os.fsencode(destination) + b"\n" + other_rows)

        quit_menu = [("Select session to resume", "q\n")]
        for cwd, visible, selected_visible in (
            (self.cwd, "Source neighbor", False),
            (str(destination), "Destination neighbor", True),
            (str(child), "Nested neighbor", False),
        ):
            with self.subTest(cwd=cwd):
                output = self._checked_tty(quit_menu, cwd=cwd)
                self.assertIn(visible, output)
                self.assertEqual("Selected wrapper alias" in output, selected_visible, output)
                self.assertNotIn("All Sessions", output)

        output = self._checked_tty(self._reclassify_actions(self.cwd), args=["--all"])
        self.assertIn("All Sessions", output)
        self.assertIn("Destination neighbor", output)
        self.assertIn(f"Session now appears in the copilot-s list for {self.cwd}", output)
        self.assertEqual(index.read_bytes(), source_row + b"\n" + other_rows)
        self.assertEqual(workspace.read_bytes(), original_workspace)
        self.assertEqual(history.read_bytes(), original_history)
        self.assertEqual(set(selected.iterdir()), {workspace, history})
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_expands_home_and_keeps_logical_path_literal(self):
        self._session("list-move", name="Move through a link")
        destination = Path(self.home, "physical project")
        destination.mkdir()
        alias = Path(self.home, r"linked project\tools")
        alias.symlink_to(destination, target_is_directory=True)
        self._session("physical-neighbor", name="Physical neighbor", cwd=str(destination.resolve()))

        output = self._checked_tty(
            self._reclassify_actions(f"~/{alias.name}", quit_prompt=self.EMPTY_LOCAL_PROMPT),
        )
        self.assertIn("Still in local view", output)
        self.assertNotIn("All Sessions", output)
        self.assertNotIn("Physical neighbor", output)
        self.assertIn(f"Session now appears in the copilot-s list for {alias}", output)
        self.assertIn(f"~/{alias.name}", output)
        self.assertEqual(self._session_rows()[0][3], str(alias))
        quit_menu = [("Select session to resume", "q\n")]
        output = self._checked_tty(quit_menu, cwd=str(alias))
        self.assertIn("Move through a link", output)
        self.assertNotIn("All Sessions", output)
        self.assertNotIn("Physical neighbor", output)
        output = self._checked_tty(quit_menu, cwd=str(destination.resolve()))
        self.assertIn("Physical neighbor", output)
        self.assertNotIn("Move through a link", output)

        self._checked_tty(
            self._reclassify_actions("~", quit_prompt=self.EMPTY_LOCAL_PROMPT), cwd=str(alias),
        )
        self.assertEqual(self._session_rows()[0][3], self.home)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_import_appends_to_unterminated_index_and_normalizes_piped_title(self):
        self._session("preserved-session", name="Native title")
        self._session("import-a", name="Plan|Review|Ship")
        self._session("import-b", name="Second imported session")
        index = Path(self.sessions_file)
        original = f"\npreserved-session|Existing wrapper alias|2026-10-13T10:00:00Z|{self.cwd}".encode()
        index.write_bytes(original)

        output = self._checked_tty([("Select session to resume", "q\n")])

        self.assertEqual(index.read_bytes(), original + (
            f"\nimport-a|Plan Review Ship|2026-10-13T10:00:00Z|{self.cwd}\n"
            f"import-b|Second imported session|2026-10-13T10:00:00Z|{self.cwd}\n"
        ).encode())
        self.assertIn("Existing wrapper alias", output)
        self.assertIn("Plan Review Ship", output)
        self.assertIn("Second imported session", output)
        self.assertEqual(self._native_name("import-a"), "Plan|Review|Ship")
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_legacy_piped_title_is_repaired_and_can_be_reclassified(self):
        workspace = Path(self._session("legacy-import", name="Legacy|piped title"), "workspace.yaml")
        native_before = workspace.read_bytes()
        destination = Path(self.cwd, "destination")
        destination.mkdir()
        index = Path(self.sessions_file)
        index.write_bytes(f"legacy-import|Legacy|piped title|2026-10-13T10:00:00Z|{self.cwd}".encode())

        output = self._checked_tty(self._reclassify_actions(destination), args=["--all"])

        self.assertIn("Legacy piped title", output)
        self.assertIn(f"Previous list location: {self.cwd}", output)
        self.assertIn(f"Session now appears in the copilot-s list for {destination}", output)
        self.assertEqual(
            index.read_bytes(),
            f"legacy-import|Legacy piped title|2026-10-13T10:00:00Z|{destination}\n".encode(),
        )
        self.assertEqual(workspace.read_bytes(), native_before)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_refuses_piped_row_that_does_not_match_workspace(self):
        self._session("ambiguous-import", name="Legacy|piped title")
        other = Path(self.cwd, "other")
        other.mkdir()
        index = Path(self.sessions_file)
        # Matching title but a different recorded directory is not enough
        # to reconstruct the old import or guess which fields were intended.
        original = f"ambiguous-import|Legacy|piped title|2026-10-13T10:00:00Z|{other}".encode()
        index.write_bytes(original)

        output = self._checked_tty([
            ("Select session to resume", "m\n"),
            ("Session number", "1\n"),
            ("Select session to resume", "q\n"),
        ], args=["--all"])

        self.assertIn("ambiguous fields and was left unchanged", output)
        self.assertNotIn("Destination directory", output)
        self.assertNotIn("Type yes to confirm", output)
        self.assertEqual(index.read_bytes(), original)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_rejects_bad_selection_and_unsafe_or_missing_paths(self):
        self._session("move-me")
        index = Path(self.sessions_file)
        original = f"move-me|Keep me here|2026-10-13T10:00:00Z|{self.cwd}\n".encode()
        index.write_bytes(original)
        Path(self.cwd, "not a directory").touch()
        for name in ("bad|path", "bad\tpath"):
            Path(self.cwd, name).mkdir()
        start = [("Select session to resume", "m\n")]
        quit_menu = [("Select session to resume", "q\n")]

        for number in ("1-2", "99"):
            with self.subTest(number=number):
                output = self._checked_tty(start + [("Session number", number + "\n")] + quit_menu)
                self.assertNotIn("Destination directory", output)
                self.assertEqual(index.read_bytes(), original)
        for path in ("missing directory", "not a directory", "bad|path", "bad\tpath", "."):
            with self.subTest(path=path):
                output = self._checked_tty(start + [
                    ("Session number", "1\n"),
                    ("Destination directory", path + "\n"),
                ] + quit_menu)
                message = "already this session's list location" if path == "." else "existing, accessible directory"
                self.assertIn(message, output)
                self.assertNotIn("Type yes to confirm", output)
                self.assertEqual(index.read_bytes(), original)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_cancels_and_requires_exact_yes(self):
        self._session("stay-here")
        index = Path(self.sessions_file)
        original = f"stay-here|Keep me here|2026-10-13T10:00:00Z|{self.cwd}\n".encode()
        index.write_bytes(original)
        destination = Path(self.cwd, "destination")
        destination.mkdir()
        move = self._reclassify_actions(destination)
        for actions in (
            move[:1] + [("Session number", "\n"), move[-1]],
            move[:2] + [("Destination directory", "\n"), move[-1]],
            *(self._reclassify_actions(destination, confirm=answer)
              for answer in ("\n", "Yes\n", "yes \n", "\x04")),
        ):
            with self.subTest(response=actions[-2]):
                output = self._checked_tty(actions)
                self.assertIn("Cancelled.", output)
                self.assertIn("Bye!", output)
                self.assertNotIn("Session now appears", output)
                self.assertEqual(index.read_bytes(), original)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_rejects_stale_or_duplicate_selection(self):
        self._session("stale-target")
        self._session("other-session")
        index = Path(self.sessions_file)
        row = f"stale-target|Selected title|2026-10-13T10:00:00Z|{self.cwd}\n".encode()
        other = f"other-session|Second title|2026-10-13T10:00:00Z|{self.cwd}\n".encode()
        destination = Path(self.cwd, "destination")
        destination.mkdir()
        lock_path = index.with_suffix(".lock")
        for label, concurrent in (
            ("renamed", row.replace(b"Selected title", b"Concurrent rename") + other),
            ("removed", other),
            ("duplicate", row + other + row),
        ):
            with self.subTest(change=label):
                index.write_bytes(row + other)

                def change_at_confirmation():
                    # Mimic a second index writer after the displayed selection
                    # was captured, using the real shared lock and atomic replace.
                    with lock_path.open("a") as holder:
                        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        staged = index.with_suffix(".test-replacement")
                        staged.write_bytes(concurrent)
                        staged.replace(index)
                    return "yes\n"

                output = self._checked_tty(self._reclassify_actions(destination, confirm=change_at_confirmation))
                self.assertIn("Select it again", output)
                self.assertIn("List location was not changed", output)
                self.assertNotIn("Session now appears", output)
                self.assertEqual(index.read_bytes(), concurrent)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassification_reports_lock_contention_without_writing(self):
        self._session("busy-target")
        index = Path(self.sessions_file)
        original = f"busy-target|Keep me here|2026-10-13T10:00:00Z|{self.cwd}\n".encode()
        index.write_bytes(original)
        destination = Path(self.cwd, "destination")
        destination.mkdir()
        with index.with_suffix(".lock").open("a") as holder:
            def hold_at_confirmation():
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return "yes\n"

            output = self._checked_tty(self._reclassify_actions(destination, confirm=hold_at_confirmation))
        self.assertIn("session list is busy", output)
        self.assertIn("List location was not changed", output)
        self.assertIn("Bye!", output)
        self.assertNotIn("Session now appears", output)
        self.assertEqual(index.read_bytes(), original)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_reclassified_location_survives_refresh_keep_and_concurrent_move_on_rename(self):
        session_id = "resumable-target"
        directory = Path(self._session(session_id, name="unnamed"))
        workspace = directory / "workspace.yaml"
        destination = Path(self.cwd, "destination")
        destination.mkdir()
        concurrent_destination = Path(self.cwd, "another list location")
        concurrent_destination.mkdir()
        self._checked_tty(self._reclassify_actions(destination, quit_prompt=self.EMPTY_LOCAL_PROMPT))
        refreshed_workspace = workspace.read_bytes().replace(b"name: unnamed\n", b"name: Refreshed title\n")
        workspace.write_bytes(refreshed_workspace)

        actions = [("Select session to resume", "1\n"), ("[K/r/d]:", "k\n")]
        output = self._checked_tty(actions, cwd=str(destination))
        self.assertRegex(output, r"1\)(?:\x1b\[[0-9;]*m)? Refreshed title")
        self.assertIn("Session kept:", output)
        self.assertEqual(
            self._session_rows(),
            [[session_id, "Refreshed title", "2026-10-13T10:00:00Z", str(destination)]],
        )
        self.assertIn(f"--resume={session_id}", self._copilot_args())
        self.assertNotIn("-C", self._copilot_args())

        def reclassify_before_rename_is_saved():
            moved = self._checked_tty(self._reclassify_actions(concurrent_destination), args=["--all"])
            self.assertIn(f"Session now appears in the copilot-s list for {concurrent_destination}", moved)
            return "Updated list alias\n"

        output = self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", "r\n"),
            ("New name:", reclassify_before_rename_is_saved),
        ], cwd=str(destination))
        self.assertIn("Session saved:", output)
        self.assertEqual(
            self._session_rows(),
            [[session_id, "Updated list alias", "2026-10-13T10:00:00Z", str(concurrent_destination)]],
        )
        self.assertEqual(workspace.read_bytes(), refreshed_workspace)

    def test_reclassified_empty_session_cleanup_uses_recorded_working_directory(self):
        destination = Path(self.cwd, "other")
        destination.mkdir()
        empty_id, empty_directory = self._cleanup_fixture(1)
        self._session("local-anchor", name="Local active session")
        env = self._cleanup_env()
        self._checked_tty(self._reclassify_actions(destination), env=env)

        cleanup = [
            ("Select session to resume", "c\n"),
            ("Also include recent empty sessions", "\n"),
        ]
        output = self._checked_tty(
            cleanup + [("Select session to resume", "q\n")], env=env, cwd=str(destination),
        )
        self.assertIn("No empty sessions are eligible", output)
        self.assertTrue(os.path.isdir(empty_directory))
        self.assertEqual(next(row[3] for row in self._session_rows() if row[0] == empty_id), str(destination))

        output = self._checked_tty(cleanup + [
            ("Type 'yes' to move 1 session(s)", "yes\n"),
            ("Select session to resume", "q\n"),
        ], env=env)
        self.assertIn(f"- {empty_id}  created", output)
        self.assertIn("Moved: 1", output)
        self.assertFalse(os.path.exists(empty_directory))
        self.assertEqual([row[0] for row in self._session_rows()], ["local-anchor"])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_moving_last_local_session_requires_explicit_all_for_wider_cleanup(self):
        destination = Path(self.cwd, "destination")
        destination.mkdir()
        self._session("local-anchor", name="Local active session")
        foreign, foreign_dir = self._cleanup_fixture(1, cwd=str(destination))
        cleanup = [
            ("Select session to resume", "c\n"),
            ("Also include recent empty sessions", "\n"),
        ]
        output = self._checked_tty(
            cleanup + self._reclassify_actions(destination)[:-1] + [
                (self.EMPTY_LOCAL_PROMPT, "c\n"),
                (self.EMPTY_LOCAL_PROMPT, "a\n"),
            ] + cleanup + [
                ("Type 'yes' to move 1 session(s)", "\n"),
                ("Select session to resume", "q\n"),
            ],
            env=self._cleanup_env(),
        )

        moved = f"Session now appears in the copilot-s list for {destination}"
        self.assertIn(moved, output)
        self.assertIn("All Sessions", output)
        before_move, after_move = output.split(moved, 1)
        local_view, all_view = after_move.split("All Sessions", 1)
        self.assertIn("No empty sessions are eligible", before_move)
        self.assertNotIn(foreign, before_move)
        self.assertIn("Still in local view", local_view)
        self.assertNotIn("Also include recent empty sessions", local_view)
        self.assertNotIn(foreign, local_view)
        self.assertIn(f"- {foreign}  created", all_view)
        self.assertIn("Cancelled. Nothing was changed.", all_view)
        self.assertTrue(Path(foreign_dir).is_dir())
        self.assertFalse(Path(self.home, ".copilot-s-quarantine").exists())
        self.assertFalse(os.path.exists(self.copilot_log))

    def _cleanup_fixture(self, number, cwd=None):
        session_id = "12345678-1234-1234-abcd-%012x" % number
        directory = os.path.join(self.state_dir, session_id)
        os.makedirs(directory)
        with open(os.path.join(directory, "workspace.yaml"), "w", encoding="utf-8") as handle:
            handle.write(
                "id: %s\ncwd: %s\nuser_named: false\n"
                "created_at: 2020-01-01T00:00:00Z\nupdated_at: 2020-01-01T00:00:00Z\n"
                % (session_id, cwd or self.cwd)
            )
        os.utime(os.path.join(directory, "workspace.yaml"), (1577836800, 1577836800))
        os.utime(directory, (1577836800, 1577836800))
        return session_id, directory

    def _cleanup_env(self):
        # The launcher invokes the real helper through a test-only import
        # wrapper patching time, never eligibility or the activity probe.
        wrapper = os.path.join(self.home, "cleanup-clock-fixture.py")
        with open(wrapper, "w", encoding="utf-8") as handle:
            handle.write(
                "import importlib.util, sys, time\n"
                "from unittest import mock\n"
                "spec = importlib.util.spec_from_file_location('cleanup', %r)\n"
                "cleanup = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(cleanup)\n"
                "with mock.patch.object(cleanup, 'now_epoch', return_value=time.time() + 172800):\n"
                "    sys.exit(cleanup.main())\n" % CLEANUP_HELPER
            )
        lsof = os.path.join(self.fake_bin, "lsof")
        with open(lsof, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 1\n")
        os.chmod(lsof, 0o755)
        return self._env({"COPILOT_SESSION_CLEANUP_HELPER": wrapper})

    def _cleanup_recent_fixture(self, number):
        session_id, directory = self._cleanup_fixture(number)
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        with open(os.path.join(directory, "workspace.yaml"), "w", encoding="utf-8") as handle:
            handle.write(
                "id: %s\ncwd: %s\nuser_named: false\ncreated_at: %s\nupdated_at: %s\n"
                % (session_id, self.cwd, stamp, stamp)
            )
        return session_id, directory

    def _cleanup_recording_env(self):
        # Log argv, but run the real helper with its real clock, stat and rename.
        wrapper = os.path.join(self.home, "cleanup-recording-fixture.py")
        log_path = os.path.join(self.home, "cleanup-options.jsonl")
        with open(log_path, "w", encoding="utf-8") as handle:
            handle.write("")
        with open(wrapper, "w", encoding="utf-8") as handle:
            handle.write(
                "import json, os, subprocess, sys\n"
                "with open(os.environ['CLEANUP_LOG'], 'a', encoding='utf-8') as log:\n"
                "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "sys.exit(subprocess.run([sys.executable, %r, *sys.argv[1:]]).returncode)\n"
                % CLEANUP_HELPER
            )
        lsof = os.path.join(self.fake_bin, "lsof")
        with open(lsof, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 1\n")
        os.chmod(lsof, 0o755)
        return self._env({
            "COPILOT_SESSION_CLEANUP_HELPER": wrapper, "CLEANUP_LOG": log_path,
        })

    def _cleanup_calls(self):
        with open(os.path.join(self.home, "cleanup-options.jsonl"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_cleanup_current_scope_leaves_foreign_and_named_sessions_usable(self):
        local, local_dir = self._cleanup_fixture(1)
        foreign, foreign_dir = self._cleanup_fixture(2, cwd=os.path.join(self.home, "other"))
        kept_dir = self._session("named-kept", name="Keep this named session")
        status, output, actions = self._run_tty(
            self._cleanup_env(),
            actions=[
                ("Select session to resume", "c\n"),
                ("Also include recent empty sessions", "\n"),
                ("Type 'yes' to move 1 session(s)", "yes\n"),
                ("Moved: 1", "q\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 4, output)
        self.assertFalse(os.path.exists(local_dir), output)
        self.assertTrue(os.path.isdir(foreign_dir))
        self.assertTrue(os.path.isdir(kept_dir))
        self.assertNotIn(local, [row[0] for row in self._session_rows()])
        self.assertIn(foreign, [row[0] for row in self._session_rows()])
        self.assertFalse(os.path.exists(self.copilot_log), output)
        self.assertIn("Bye!", output)

    def test_cleanup_all_final_empty_list_never_auto_launches_copilot(self):
        _, first_dir = self._cleanup_fixture(1)
        _, second_dir = self._cleanup_fixture(2, cwd=os.path.join(self.home, "other"))
        status, output, actions = self._run_tty(
            self._cleanup_env(), copilot_s_args=["--all"],
            actions=[
                ("Select session to resume", "c\n"),
                ("Also include recent empty sessions", "\n"),
                ("Type 'yes' to move 2 session(s)", "yes\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 3, output)
        self.assertIn("Moved: 2", output)
        self.assertIn("No sessions left. Run copilot-s again", output)
        self.assertFalse(os.path.exists(first_dir))
        self.assertFalse(os.path.exists(second_dir))
        self.assertFalse(os.path.exists(self.copilot_log), output)
        quarantine = os.path.join(self.home, ".copilot-s-quarantine")
        self.assertEqual(len(os.listdir(quarantine)), 1)

    def test_cleanup_confirmation_cancels_padded_yes_enter_and_terminal_eof(self):
        _, directory = self._cleanup_fixture(1)
        environment = self._cleanup_env()
        for answer in ("Yes\n", " yes\n", "yes \n", "\n", "\x04"):
            with self.subTest(answer=answer):
                status, output, actions = self._run_tty(
                    environment,
                    actions=[
                        ("Select session to resume", "c\n"),
                        ("Also include recent empty sessions", "\n"),
                        ("Type 'yes' to move 1 session(s)", answer),
                        ("Cancelled. Nothing was changed.", "q\n"),
                    ],
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 4, output)
                self.assertTrue(os.path.isdir(directory))
                self.assertFalse(os.path.exists(os.path.join(self.home, ".copilot-s-quarantine")))
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_missing_cleanup_helper_and_preview_error_leave_normal_menu_usable(self):
        self._session("cleanup-visible", name="Still usable")
        failing = os.path.join(self.home, "failing-cleanup.py")
        with open(failing, "w", encoding="utf-8") as handle:
            handle.write("import sys\nprint('fixture preview error', file=sys.stderr)\nsys.exit(7)\n")
        for helper, marker in (
            (os.path.join(self.home, "missing.py"), "Session cleanup helper not found"),
            (failing, "Cleanup preview failed (exit 7)"),
        ):
            with self.subTest(helper=helper):
                responses = [("Select session to resume", "c\n")]
                if helper == failing:
                    responses.append(("Also include recent empty sessions", "\n"))
                responses.append((marker, "q\n"))
                status, output, actions = self._run_tty(
                    self._env({"COPILOT_SESSION_CLEANUP_HELPER": helper}),
                    actions=responses,
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, len(responses), output)
                self.assertIn("Still usable", output)
                self.assertIn("Bye!", output)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_cleanup_recent_optin_spellings_use_same_policy_for_preview_and_apply(self):
        for number, answer in enumerate(("y\n", "Y\n", "yes\n", "Yes\n", "YES\n"), 1):
            with self.subTest(answer=answer):
                sid, directory = self._cleanup_recent_fixture(number)
                environment = self._cleanup_recording_env()
                all_scope = number % 2 == 0
                def confirm_move():
                    self.assertTrue(os.path.isdir(directory), "opt-in alone must not move")
                    self.assertEqual(len(self._cleanup_calls()), 1, "only preview before exact yes")
                    return "yes\n"
                status, output, actions = self._run_tty(
                    environment, copilot_s_args=["--all"] if all_scope else [],
                    actions=[
                        ("Select session to resume", "c\n"),
                        ("Also include recent empty sessions", answer),
                        ("Type 'yes' to move 1 session(s)", confirm_move),
                    ],
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 3, output)
                self.assertIn("Recent sessions included. Warning:", output)
                self.assertIn("Moved: 1   Skipped: 0   Failed: 0", output)
                self.assertFalse(os.path.exists(directory), output)
                calls = self._cleanup_calls()
                self.assertEqual(len(calls), 2)
                self.assertIn("preview", calls[0])
                self.assertIn("apply", calls[1])
                for call in calls:
                    self.assertEqual(call.count("--include-recent"), 1)
                    if all_scope:
                        self.assertIn("--all", call)
                        self.assertNotIn("--cwd", call)
                    else:
                        self.assertEqual(call[call.index("--cwd") + 1], self.cwd)
                self.assertNotIn(sid, [row[0] for row in self._session_rows()])
                self.assertFalse(os.path.exists(self.copilot_log), output)

    def test_cleanup_recent_default_enter_no_eof_and_other_answers_keep_recent(self):
        _, directory = self._cleanup_recent_fixture(1)
        for answer in ("\n", "n\n", "\x04", "No\n", "yEs\n", " yes\n", "yes \n", "other\n"):
            with self.subTest(answer=answer):
                status, output, actions = self._run_tty(
                    self._cleanup_recording_env(),
                    actions=[
                        ("Select session to resume", "c\n"),
                        ("Also include recent empty sessions", answer),
                        ("No empty sessions are eligible for quarantine.", "q\n"),
                    ],
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 3, output)
                self.assertIn("[y/N]", output)
                self.assertIn("within the last 24h", output)
                self.assertNotIn("Recent sessions included. Warning:", output)
                self.assertNotIn("Type 'yes' to move", output)
                calls = self._cleanup_calls()
                self.assertEqual(len(calls), 1)
                self.assertIn("preview", calls[0])
                self.assertNotIn("--include-recent", calls[0])
                self.assertTrue(os.path.isdir(directory))
                self.assertFalse(os.path.exists(os.path.join(self.home, ".copilot-s-quarantine")))
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_cleanup_recent_optin_still_requires_separate_exact_yes_confirmation(self):
        _, directory = self._cleanup_recent_fixture(1)
        for answer in ("Yes\n", " yes\n", "yes \n", "\n", "\x04"):
            with self.subTest(answer=answer):
                status, output, actions = self._run_tty(
                    self._cleanup_recording_env(),
                    actions=[
                        ("Select session to resume", "c\n"),
                        ("Also include recent empty sessions", "y\n"),
                        ("Type 'yes' to move 1 session(s)", answer),
                        ("Cancelled. Nothing was changed.", "q\n"),
                    ],
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 4, output)
                self.assertTrue(os.path.isdir(directory))
                calls = self._cleanup_calls()
                self.assertEqual(len(calls), 1, "cancellation must never invoke apply")
                self.assertIn("--include-recent", calls[0])
                self.assertFalse(os.path.exists(os.path.join(self.home, ".copilot-s-quarantine")))
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_fresh_session_enrolls_exact_id_and_prints_metrics_after_keep_prompt(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "fresh-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        sid = self._assigned_id()
        self.assertLess(output.index("[K/r/d]:"), output.index(self.CONTEXT_SUMMARY))
        self.assertLess(output.index(self.CONTEXT_SUMMARY), output.index("Session kept:"))
        calls = self._commands("context-update")
        self.assertEqual(len(calls), 1)
        args = calls[0]["args"]
        self.assertIn("--session-id", args)
        self.assertEqual(args[args.index("--session-id") + 1], sid)
        self.assertIn("--enroll", args)
        self.assertEqual(args[args.index("--expect-cwd") + 1], self.cwd)
        started_after = float(args[args.index("--started-after") + 1])
        self.assertLessEqual(started_after, time.time())
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "other-session",
                                                     "copilot-s-context.json")))
        with open(self.sessions_file, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("|") for line in f if line.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], sid)
        self.assertEqual(len(rows[0]), 4)  # preserve the legacy index format

    def test_delete_waits_for_gated_ingest_finalize_and_context_and_preserves_reports(self):
        sid = "delete-after-reporting"
        other = Path(self._session("keep-other-session"))
        task_path = self._quit_task_report_path()
        stages = ("ingest", "finish", "context-update")
        with self._quit_report_gates(*stages) as (hooks, release):
            def check_gate(stage):
                directory = Path(self.state_dir, self._assigned_id())
                self.assertTrue((directory / "events.jsonl").is_file(), stage)
                self.assertEqual(task_path.exists(), stage != "ingest", stage)
                self.assertEqual(self._run_record()["state"] == "completed",
                                 stage == "context-update", stage)
                return release(stage)

            output = self._checked_tty([
                ("Select session to resume", "n\n"),
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "d\n"),
                *((f"Reporting gate: {stage}", lambda stage=stage: check_gate(stage)) for stage in stages),
            ], env=self._env({
                **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                "FAKE_QUIT_TELEMETRY": "1",
            }))

        markers = ["[K/r/d]:", *(f"Reporting gate: {stage}" for stage in stages),
                   "Context: 30.0%", "Session deleted."]
        sid = self._assigned_id()
        directory = Path(self.state_dir, sid)
        offsets = [output.index(marker) for marker in markers]
        self.assertEqual(offsets, sorted(offsets), output)
        self.assertFalse(directory.exists())
        self.assertTrue(other.is_dir())
        self.assertEqual([row[0] for row in self._session_rows()], [other.name])
        record = self._assert_quit_reports_persisted(sid)
        self.assertEqual(record["session"]["basis"], "unique-new-session-dir")

    def test_ingest_failure_still_finalizes_and_applies_delete(self):
        sid = "delete-after-ingest-error"
        with self._quit_report_gates(fail="ingest") as (hooks, _):
            output = self._checked_tty([
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "d\n"),
            ], env=self._env({**hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid}))
        self.assertIn("task usage report update failed", output)
        self.assertIn("simulated ingest failure", output)
        self.assertIn("Session deleted.", output)
        sid = self._assigned_id()
        self.assertFalse(Path(self.state_dir, sid).exists())
        record = self._run_record()
        self.assertEqual(record["state"], "completed")
        self.assertEqual(record["session"]["id"], sid)

    def test_created_at_precheck_warns_once_before_stop_prompt(self):
        sid = "unverified-creation-time"
        with self._quit_report_gates() as (hooks, _):
            def keep_after_precheck():
                sidecar = Path(self.state_dir, self._assigned_id(), "copilot-s-context.json")
                self.assertFalse(sidecar.exists())
                self.assertFalse(self._quit_task_report_path().exists())
                self.assertNotEqual(self._run_record()["state"], "completed")
                return "k\n"

            output = self._checked_tty([
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", keep_after_precheck),
            ], env=self._env({
                **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                "FAKE_QUIT_TELEMETRY": "1", "FAKE_QUIT_CREATED_AT": "",
            }))
        warning = "no readable created_at in workspace.yaml"
        sid = self._assigned_id()
        sidecar = Path(self.state_dir, sid, "copilot-s-context.json")
        self.assertEqual(output.count(warning), 1, output)
        self.assertLess(output.index(warning), output.index("[K/r/d]:"), output)
        calls = Path(self.home, "quit-helper-calls").read_text().splitlines()
        self.assertEqual(calls.count("context-check"), 1, calls)
        self.assertNotIn("context-update", calls)
        self.assertFalse(sidecar.exists())
        self.assertEqual([row[0] for row in self._session_rows()], [sid])
        self._assert_quit_reports_persisted(sid)

    def test_report_worker_retry_does_not_recount_usage_or_rewrite_finalized_record(self):
        sid = "retry-report-worker"
        with self._quit_report_gates(interrupt_after_finish=True) as (hooks, _):
            output = self._checked_tty([
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "k\n"),
            ], env=self._env({
                **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                "FAKE_QUIT_TELEMETRY": "1",
            }))
        calls = Path(self.home, "quit-helper-calls").read_text().splitlines()
        sid = self._assigned_id()
        self.assertEqual([cmd for cmd in calls if cmd in ("ingest", "finish", "context-update")],
                         ["ingest", "finish", "ingest", "finish", "context-update"], output)
        self.assertNotIn("session reports did not complete", output)
        self.assertIn("Session kept:", output)
        self.assertEqual([row[0] for row in self._session_rows()], [sid])
        self._assert_quit_reports_persisted(sid, context=True)
        [record] = Path(self.home, ".copilot/session-reports/runs").glob("*/run.json")
        self.assertEqual(record.read_bytes(), Path(self.home, "first-finalized-run.json").read_bytes())

    def _assert_group_sigterm_during_reports(self, stage):
        sid = "term-during-" + stage
        with self._quit_report_gates(stage) as (hooks, release):
            def release_after_signal():
                directory = Path(self.state_dir, self._assigned_id())
                self.assertTrue((directory / "events.jsonl").is_file())
                self.assertEqual(self._quit_task_report_path().exists(), stage == "finish")
                self.assertNotEqual(self._run_record()["state"], "completed")
                return release(stage)

            status, output, answered = self._run_tty(
                self._env({
                    **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                    "FAKE_QUIT_TELEMETRY": "1",
                }),
                actions=[
                    ("Session name (Enter for automatic):", "\n"),
                    ("[K/r/d]:", "d\n"),
                    (f"Reporting gate: {stage}", signal.SIGTERM),
                    ("Interrupted — still finishing session reports", release_after_signal),
                ],
            )
        self.assertEqual(status, 143, output)
        self.assertEqual(answered, 4, output)
        self.assertNotIn("Session deleted.", output)
        sid = self._assigned_id()
        directory = Path(self.state_dir, sid)
        self.assertTrue((directory / "events.jsonl").is_file())
        self._assert_quit_reports_persisted(sid, context=True)

    def test_group_sigterm_during_blocked_ingest_preserves_reports_and_session(self):
        self._assert_group_sigterm_during_reports("ingest")

    def test_group_sigterm_during_blocked_finalize_preserves_reports_and_session(self):
        self._assert_group_sigterm_during_reports("finish")

    def test_group_sigterm_after_cli_exit_still_reports_without_prompt(self):
        sid = "term-during-session-detection"
        self._gate_quit_shell_command("date", "after-exit", ["+%s"], after_launch=True)
        with self._quit_report_gates("after-exit") as (hooks, release):
            status, output, answered = self._run_tty(
                self._env({
                    **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                    "FAKE_QUIT_TELEMETRY": "1",
                }),
                actions=[
                    ("Session name (Enter for automatic):", "\n"),
                    ("Shell gate: after-exit", signal.SIGTERM),
                ],
                after_group_signal=lambda: release("after-exit"),
            )
        self.assertEqual(status, 143, output)
        self.assertEqual(answered, 2, output)
        self.assertNotIn("[K/r/d]:", output)
        sid = self._assigned_id()
        self.assertTrue(Path(self.state_dir, sid, "events.jsonl").is_file())
        self._assert_quit_reports_persisted(sid, context=True)

    def test_group_sigterm_after_delete_commit_cannot_leave_partial_delete(self):
        sid = "term-during-delete"
        directory = Path(self._session(sid))
        self._gate_staged_delete()
        with self._quit_report_gates("delete") as (hooks, release):
            def release_delete():
                # Deletion is committed and staged; registry cleanup follows it.
                self.assertEqual([row[0] for row in self._session_rows()], [sid])
                self.assertFalse(directory.exists())
                staged = list(Path(self.state_dir).glob(".copilot-s-delete-*/target"))
                self.assertEqual(len(staged), 1)
                self.assertTrue(staged[0].is_dir())
                self._assert_quit_reports_persisted(sid)
                release("delete")

            status, output, answered = self._run_tty(
                self._env({**hooks, "FAKE_QUIT_TELEMETRY": "1"}),
                actions=[
                    ("Select session to resume", "1\n"),
                    ("[K/r/d]:", "d\n"),
                    ("Python gate: delete", signal.SIGTERM),
                ],
                after_group_signal=release_delete,
            )
        self.assertEqual(status, 0, output)
        self.assertEqual(answered, 3, output)
        self.assertIn("Session deleted.", output)
        self.assertEqual(self._session_rows(), [])
        self.assertFalse(directory.exists())
        self._assert_quit_reports_persisted(sid)

    def test_interrupt_at_rename_prompt_cancels_choice_but_finishes_reports(self):
        sid = "cancel-rename"
        directory = Path(self._session(sid, name="Original title"))
        status, output, answered = self._run_tty(
            self._env(),
            actions=[
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "r\n"),
                ("New name:", "\x03"),
            ],
        )
        self.assertEqual(status, 130, output)
        self.assertEqual(answered, 3, output)
        self.assertNotIn("Session saved:", output)
        self.assertTrue(directory.is_dir())
        self.assertEqual(self._session_rows()[0][1], "Original title")
        self.assertEqual(len(self._commands("ingest")), 1)
        self.assertEqual(self._run_record()["state"], "completed")

    def test_interrupt_while_ingest_is_blocked_does_not_apply_pending_delete(self):
        sid = "cancel-pending-delete"
        directory = Path(self._session(sid))
        with self._quit_report_gates("ingest") as (hooks, release):
            def release_after_interrupt():
                # The launcher saw Ctrl-C but is still waiting for the ingest.
                self.assertFalse(self._quit_task_report_path().exists())
                self.assertTrue(directory.is_dir())
                return release("ingest")

            status, output, answered = self._run_tty(
                self._env({**hooks, "FAKE_QUIT_TELEMETRY": "1"}),
                actions=[
                    ("Select session to resume", "1\n"),
                    ("[K/r/d]:", "d\n"),
                    ("Reporting gate: ingest", "\x03"),
                    ("Interrupted — still finishing session reports", release_after_interrupt),
                ],
            )
        self.assertEqual(status, 130, output)
        self.assertEqual(answered, 4, output)
        self.assertNotIn("Session deleted.", output)
        self.assertTrue((directory / "workspace.yaml").is_file())
        self.assertEqual([row[0] for row in self._session_rows()], [sid])
        self._assert_quit_reports_persisted(sid)

    def test_interrupt_while_finalize_is_blocked_finishes_both_reports_and_context(self):
        sid = "interrupt-gated-finalize"
        with self._quit_report_gates("finish") as (hooks, release):
            def release_after_interrupt():
                directory = Path(self.state_dir, self._assigned_id())
                self.assertTrue(self._quit_task_report_path().is_file())
                self.assertNotEqual(self._run_record()["state"], "completed")
                self.assertTrue(directory.is_dir())
                return release("finish")

            status, output, answered = self._run_tty(
                self._env({
                    **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                    "FAKE_QUIT_TELEMETRY": "1",
                }),
                actions=[
                    ("Session name (Enter for automatic):", "\n"),
                    ("[K/r/d]:", "d\n"),
                    ("Reporting gate: finish", "\x03"),
                    ("Interrupted — still finishing session reports", release_after_interrupt),
                ],
            )
        self.assertEqual(status, 130, output)
        self.assertEqual(answered, 4, output)
        self.assertNotIn("Session deleted.", output)
        sid = self._assigned_id()
        directory = Path(self.state_dir, sid)
        self.assertLess(output.index("Interrupted — still finishing"), output.index("Context: 30.0%"))
        self.assertTrue((directory / "events.jsonl").is_file())
        self._assert_quit_reports_persisted(sid, context=True)

    def test_hangup_at_stop_prompt_finishes_reports_without_applying_choice(self):
        sid = "hangup-at-prompt"
        with self._quit_report_gates() as (hooks, _):
            status, output, answered = self._run_tty(
                self._env({
                    **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                    "FAKE_QUIT_TELEMETRY": "1",
                }),
                actions=[
                    ("Session name (Enter for automatic):", "\n"),
                    ("[K/r/d]:", None),
                ],
            )
        self.assertEqual(status, 129, output)
        self.assertEqual(answered, 2, output)
        sid = self._assigned_id()
        self.assertTrue(Path(self.state_dir, sid, "events.jsonl").is_file())
        self.assertFalse(Path(self.sessions_file).exists(), "hangup must not apply default Keep")
        self._assert_quit_reports_persisted(sid, context=True)

    def test_hangup_during_reporting_finishes_reports_without_applying_delete(self):
        sid = "hangup-during-reporting"
        with self._quit_report_gates("finish") as (hooks, release):
            def after_hangup():
                directory = Path(self.state_dir, self._assigned_id())
                self.assertTrue(self._quit_task_report_path().is_file())
                self.assertNotEqual(self._run_record()["state"], "completed")
                self.assertTrue(directory.is_dir())
                release("finish")

            status, output, answered = self._run_tty(
                self._env({
                    **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid,
                    "FAKE_QUIT_TELEMETRY": "1",
                }),
                actions=[
                    ("Session name (Enter for automatic):", "\n"),
                    ("[K/r/d]:", "d\n"),
                    ("Reporting gate: finish", None),
                ],
                on_hangup=after_hangup,
            )
        self.assertEqual(status, 129, output)
        self.assertEqual(answered, 3, output)
        sid = self._assigned_id()
        directory = Path(self.state_dir, sid)
        self.assertTrue((directory / "events.jsonl").is_file())
        self._assert_quit_reports_persisted(sid, context=True)

    def test_unnamed_stop_prompt_defers_first_message_fallback_until_keep(self):
        sid = "message-name-fallback"
        title = "Use the first message for the saved name"
        output = self._checked_tty([
            ("Session name (Enter for automatic):", "\n"),
            ("[K/r/d]:", "\n"),
        ], env=self._env({
            "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": sid, "FAKE_FIRST_MESSAGE": title,
        }))
        sid = self._assigned_id()
        session_line = next(line for line in output.splitlines() if "Launch target:" in line)
        self.assertIn("unnamed", session_line)
        self.assertNotIn(title, output[:output.index("[K/r/d]:")])
        self.assertIn(title, output[output.index("Session kept:"):])
        self.assertEqual(self._session_rows()[0][:2], [sid, title])

    def test_assigned_id_ignores_unrelated_existing_entries_and_new_sessions(self):
        ordinary_old = Path(self._session("00-existing-session"))
        for index in range(100):
            Path(self.state_dir, f"old-{index:03d}").mkdir()
        Path(self.state_dir, "old directory\twith\nunusual [name]").mkdir()
        replaced = Path(self.state_dir, "01-replaced-file")
        replaced.write_text("this entry existed before launch", encoding="utf-8")
        sid = "z-new-session"

        output = self._checked_tty([
            ("Select session to resume", "n\n"),
            ("Session name (Enter for automatic):", "\n"),
            ("[K/r/d]:", "k\n"),
        ], env=self._env({
            "FAKE_COPILOT_MODE": "multiple",
            "FAKE_SESSION_IDS": f"{replaced.name},{sid},.hidden-session",
        }))

        assigned = self._assigned_id()
        self.assertNotIn("could not unambiguously identify", output)
        [context] = self._commands("context-update")
        self.assertEqual(context["args"][context["args"].index("--session-id") + 1], assigned)
        self.assertIn("--enroll", context["args"])
        self.assertEqual({row[0] for row in self._session_rows()}, {ordinary_old.name, assigned})
        self.assertTrue(replaced.is_file())
        self.assertTrue(Path(self.state_dir, sid, "workspace.yaml").is_file())
        self.assertEqual(self._run_record()["session"]["id"], assigned)

    def test_assigned_id_not_concurrent_same_cwd_on_copilot_error(self):
        sid = "b-matching-session"
        output = self._checked_tty([
            ("Session name (Enter for automatic):", "\n"),
            ("[K/r/d]:", "k\n"),
        ], env=self._env({
            "FAKE_COPILOT_MODE": "multiple",
            "FAKE_SESSION_IDS": f"a-foreign-session,{sid},z-extra \tentry\n[.]",
            "FAKE_COPILOT_EXIT": "7",
        }))
        assigned = self._assigned_id()
        self.assertIn("[" + assigned + "]", output)
        self.assertEqual([row[0] for row in self._session_rows()], [assigned])
        [ingest] = self._commands("ingest")
        self.assertEqual(ingest["args"][ingest["args"].index("--session-id") + 1], assigned)
        record = self._run_record()
        self.assertEqual((record["state"], record["exit_code"]), ("copilot-error", 7))
        self.assertEqual(record["session"]["id"], assigned)

    def test_new_launch_without_new_directories_still_finalizes_without_warning(self):
        output = self._checked_tty([], args=("--continue",))
        self.assertNotIn("[K/r/d]:", output)
        self.assertNotIn("could not unambiguously identify", output)
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._commands("context-update"), [])
        record = self._run_record()
        self.assertEqual(record["state"], "completed")
        self.assertEqual(record["session"]["status"], "unknown")

    def test_new_launch_forces_auto_and_preserves_non_model_arguments(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "new-auto-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", "\n"),
            ],
            copilot_s_args=[
                "--model", "caller-model",
                "--auto-tier", "caller-tier",
                "--custom-option", "kept-value",
                "--model=other-caller-model",
                "--auto-tier=other-caller-tier",
                "--another-option=value",
                "positional-argument",
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 1, output)
        self.assertNotIn("[K/r/d]:", output)
        with open(self.copilot_log, encoding="utf-8") as f:
            copilot_args = without_generated_usage_file(self, json.load(f), self.home)
        self.assertEqual(
            copilot_args,
            [
                "--custom-option", "kept-value",
                "--another-option=value",
                "positional-argument",
                "--model", "auto",
                "--auto-tier", "balance",
            ],
        )

    def test_new_session_passes_prompted_name_at_launch_and_persists_native_title(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "named-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", "Planning notes\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        sid = self._assigned_id()
        self.assertLess(
            output.index("Session name (Enter for automatic):"),
            output.index("Starting copilot..."),
            "the name must be requested before Copilot launches",
        )
        copilot_args = self._copilot_args()
        self.assertEqual(
            copilot_args,
            ["--model", "auto", "--auto-tier", "balance", "--name=Planning notes"],
        )
        self.assertIn('FAKE_COPILOT_TITLE: "Planning notes"', output)
        self.assertEqual(self._native_name(sid), "Planning notes")
        with open(self.sessions_file, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("|") for line in f if line.strip()]
        named_rows = [row for row in rows if row[0] == sid]
        self.assertEqual(len(named_rows), 1)
        self.assertEqual(named_rows[0][1], "Planning notes")

    def test_dash_leading_prompted_name_is_one_native_name_argument(self):
        title = "-n native --continue --model"
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "dash-named-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", title + "\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertEqual(
            self._copilot_args(),
            ["--model", "auto", "--auto-tier", "balance", "--name=" + title],
        )
        self.assertIn("FAKE_COPILOT_TITLE: " + json.dumps(title), output)
        self.assertEqual(self._native_name(self._assigned_id()), title)
        self.assertEqual(self._session_rows()[0][1], title)

    def test_native_value_operands_are_not_names_selectors_or_model_options(self):
        cases = [
            ["-p", "-n foo"],
            ["--prompt", "--continue"],
            ["-i", "--model"],
        ]
        title = "Prompted native title"
        for index, caller_args in enumerate(cases):
            with self.subTest(args=caller_args):
                session_id = "native-operand-%s" % index
                actions = [
                    ("Session name (Enter for automatic):", title + "\n"),
                ]
                if index == 2:
                    actions.append(("[K/r/d]:", "k\n"))
                if index:
                    actions.insert(0, ("Select session to resume", "n\n"))
                status, output, answered = self._run_tty(
                    self._env({
                        "FAKE_COPILOT_MODE": "new",
                        "FAKE_SESSION_IDS": session_id,
                    }),
                    actions=actions,
                    copilot_s_args=caller_args,
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(answered, len(actions), output)
                self.assertEqual(
                    self._copilot_args(),
                    caller_args + [
                        "--model", "auto", "--auto-tier", "balance", "--name=" + title,
                    ],
                )
                self.assertIn("FAKE_COPILOT_TITLE: " + json.dumps(title), output)
                self.assertEqual(self._native_name(self._assigned_id() or session_id), title)

    def test_wrapper_flags_as_native_operands_do_not_trigger_wrapper_actions(self):
        self._session("local-session", name="Visible local session")
        self._session(
            "foreign-session",
            name="Foreign session must remain hidden",
            cwd=os.path.join(self.home, "another-worktree"),
        )
        cases = [
            ["-p", "--report"],
            ["--prompt", "--task=ABC-999"],
            ["-i", "--all"],
            ["--interactive", "-a"],
            ["--agent", "--help"],
            ["--agent", "--version"],
        ]
        title = "Operand-safe title"
        for index, caller_args in enumerate(cases):
            with self.subTest(args=caller_args):
                session_id = "wrapper-operand-%s" % index
                status, output, actions = self._run_tty(
                    self._env({
                        "FAKE_COPILOT_MODE": "new",
                        "FAKE_SESSION_IDS": session_id,
                    }),
                    actions=[
                        ("Select session to resume", "n\n"),
                        ("Session name (Enter for automatic):", title + "\n"),
                    ] + ([] if caller_args[0] in ("-p", "--prompt") else [("[K/r/d]:", "k\n")]),
                    copilot_s_args=caller_args,
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 2 if caller_args[0] in ("-p", "--prompt") else 3, output)
                self.assertIn("Visible local session", output)
                self.assertNotIn("Foreign session must remain hidden", output)
                self.assertNotIn("Usage:", output)
                self.assertEqual(self._commands("report"), [])
                self.assertEqual(
                    self._copilot_args(),
                    caller_args + [
                        "--model", "auto", "--auto-tier", "balance", "--name=" + title,
                    ],
                )
                self.assertIn("FAKE_COPILOT_TITLE: " + json.dumps(title), output)
                self.assertEqual(self._native_name(self._assigned_id() or session_id), title)

    def test_double_dash_remainder_is_exact_and_forced_options_precede_it(self):
        self._session("local-session", name="Visible local session")
        self._session(
            "foreign-session",
            name="Foreign session must remain hidden",
            cwd=os.path.join(self.home, "another-worktree"),
        )
        remainder = [
            "--",
            "--name", "Remainder title", "--name=Other remainder title", "-nattached",
            "--resume", "not-a-session", "-rattached", "--continue",
            "--session-id=remainder-id", "--connect=unreachable",
            "--model", "remainder-model", "--auto-tier=remainder-tier",
            "--report", "ABC-999", "--task=ABC-999",
            "--all", "-a", "--help", "-h", "--version", "-v",
            "", "  spaced remainder  ", "first line\nsecond line", "--",
        ]
        for index, title in enumerate(("Before-boundary title", "")):
            with self.subTest(prompted_title=title):
                session_id = "boundary-session-%s" % index
                status, output, actions = self._run_tty(
                    self._env({
                        "FAKE_COPILOT_MODE": "new",
                        "FAKE_SESSION_IDS": session_id,
                    }),
                    actions=[
                        ("Select session to resume", "n\n"),
                        ("Session name (Enter for automatic):", title + "\n"),
                    ],
                    copilot_s_args=[
                        "--model", "caller-model", "--auto-tier=caller-tier",
                        "--prompt", "Prompt before boundary", *remainder,
                    ],
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 2, output)
                expected_prefix = [
                    "--prompt", "Prompt before boundary",
                    "--model", "auto", "--auto-tier", "balance",
                ]
                if title:
                    expected_prefix.append("--name=" + title)
                self.assertEqual(self._copilot_args(), expected_prefix + remainder)
                self.assertNotIn("Foreign session must remain hidden", output)
                self.assertNotIn("Usage:", output)
                self.assertEqual(self._commands("report"), [])
                native_title = title or "Fake session"
                self.assertIn("FAKE_COPILOT_TITLE: " + json.dumps(native_title), output)
                self.assertEqual(self._native_name(session_id), native_title)
                self.assertNotIn(session_id, [row[0] for row in self._session_rows()])

    def test_missing_native_operand_does_not_consume_double_dash(self):
        # Assert forwarding only. The native CLI, not this fake or wrapper,
        # is responsible for rejecting these incomplete required options.
        remainder = ["--", "--report", "ABC-999", "--name=Positional title", ""]
        for option in ("--prompt", "--name", "--session-id"):
            with self.subTest(option=option):
                actions = (
                    [("Session name (Enter for automatic):", "\n")]
                    if option == "--prompt" else []
                )
                status, output, answered = self._run_tty(
                    self._env({"FAKE_COPILOT_MODE": "idle"}),
                    actions=actions,
                    copilot_s_args=[option, *remainder],
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(answered, len(actions), output)
                self.assertEqual(
                    self._copilot_args(),
                    [option, "--model", "auto", "--auto-tier", "balance"] + remainder,
                )
                self.assertEqual(self._commands("report"), [])

    def test_blank_new_session_name_uses_automatic_name(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "automatic-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertEqual(
            self._copilot_args(), ["--model", "auto", "--auto-tier", "balance"]
        )
        self.assertIn('FAKE_COPILOT_TITLE: "Fake session"', output)
        sid = self._assigned_id()
        self.assertEqual(self._native_name(sid), "Fake session")
        with open(self.sessions_file, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("|") for line in f if line.strip()]
        automatic_rows = [row for row in rows if row[0] == sid]
        self.assertEqual(len(automatic_rows), 1)
        self.assertEqual(automatic_rows[0][1], "Fake session")

    def test_whitespace_only_new_session_name_uses_automatic_name(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "whitespace-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", "   \t  \n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertEqual(
            self._copilot_args(), ["--model", "auto", "--auto-tier", "balance"]
        )
        sid = self._assigned_id()
        self.assertEqual(self._native_name(sid), "Fake session")
        with open(self.sessions_file, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("|") for line in f if line.strip()]
        whitespace_rows = [row for row in rows if row[0] == sid]
        self.assertEqual(len(whitespace_rows), 1)
        self.assertEqual(whitespace_rows[0][1], "Fake session")

    def test_concurrent_session_cannot_receive_another_launches_prompted_name(self):
        chosen_name = "Owned launch title"
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "multiple",
                # The unrelated directory sorts first; it is never selected.
                "FAKE_SESSION_IDS": "z-owned-session,a-concurrent-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", chosen_name + "\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        copilot_args = self._copilot_args()
        self.assertEqual(
            copilot_args,
            ["--model", "auto", "--auto-tier", "balance", "--name=" + chosen_name],
        )
        self.assertIn("FAKE_COPILOT_TITLE: " + json.dumps(chosen_name), output)
        sid = self._assigned_id()
        self.assertEqual(self._native_name(sid), chosen_name)
        self.assertEqual(self._native_name("a-concurrent-session"), "Concurrent session")
        concurrent_rows = [
            row for row in self._session_rows() if row[0] == "a-concurrent-session"
        ]
        self.assertEqual(concurrent_rows, [])
        self.assertEqual([row[0] for row in self._session_rows()], [sid])
        self.assertIn("[" + sid + "]", output)
        [context] = self._commands("context-update")
        self.assertEqual(context["args"][context["args"].index("--session-id") + 1], sid)

    def test_caller_name_spellings_skip_prompt_and_pass_through_unchanged(self):
        title = "  Caller|native title  "
        spellings = [
            ["--name", title],
            ["--name=" + title],
            ["-n", title],
            ["-n" + title],
        ]
        for index, name_args in enumerate(spellings):
            with self.subTest(args=name_args):
                session_id = "caller-named-%s" % index
                actions = []
                if index:
                    actions.insert(0, ("Select session to resume", "n\n"))
                caller_args = ["--custom-option", "kept", *name_args, "positional"]
                status, output, answered = self._run_tty(
                    self._env({
                        "FAKE_COPILOT_MODE": "new",
                        "FAKE_SESSION_IDS": session_id,
                    }),
                    actions=actions,
                    copilot_s_args=caller_args,
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(answered, len(actions), output)
                self.assertNotIn("Session name (Enter for automatic):", output)
                self.assertEqual(
                    self._copilot_args(),
                    caller_args + ["--model", "auto", "--auto-tier", "balance"],
                )
                self.assertIn("FAKE_COPILOT_TITLE: " + json.dumps(title), output)
                self.assertEqual(self._native_name(session_id), title)
                self.assertNotIn("[K/r/d]:", output)

    def test_caller_session_selectors_skip_prompt_without_clobbering_title(self):
        directory = self._session("selected-session", name="Existing native title")
        workspace = os.path.join(directory, "workspace.yaml")
        with open(workspace, "rb") as f:
            original_workspace = f.read()
        selectors = [
            ["--resume", "selected-session"],
            ["--resume=selected-session"],
            ["--resume"],
            ["-r", "selected-session"],
            ["-rselected-session"],
            ["-r"],
            ["--continue"],
            ["--session-id", "selected-session"],
            ["--session-id=selected-session"],
            ["--connect", "https://example.invalid/session"],
            ["--connect=https://example.invalid/session"],
        ]
        for selector in selectors:
            with self.subTest(args=selector):
                status, output, actions = self._run_tty(
                    self._env({
                        "FAKE_COPILOT_MODE": "idle",
                        "FAKE_RESUMED_SESSION": "selected-session",
                    }),
                    # Exercise caller selection with no wrapper-selected ID.
                    actions=[("Select session to resume", "n\n")],
                    copilot_s_args=selector,
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(actions, 1, output)
                self.assertNotIn("Session name (Enter for automatic):", output)
                self.assertEqual(
                    self._copilot_args(),
                    selector + ["--model", "auto", "--auto-tier", "balance"],
                )
                self.assertIn('FAKE_COPILOT_TITLE: "Existing native title"', output)
                self.assertNotIn("[K/r/d]:", output)
                self.assertEqual(self._commands("ingest"), [])
                with open(workspace, "rb") as f:
                    self.assertEqual(f.read(), original_workspace)
                self.assertEqual(self._session_rows()[0][1], "Existing native title")

    def test_in_session_resume_labels_the_original_not_final_active_session(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        b = "00000000-0000-4000-8000-000000000000"
        self._session(a, name="Initial session")
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", "k\n"),
        ], env=self._env({
            "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": b,
            "FAKE_SWITCH_SESSION": b,
        }))
        self.assertIn("FAKE_ACTIVE_AFTER_RESUME: " + b, output)
        stop_text = output[output.index("Launch target:"):]
        self.assertIn("[" + a + "]", stop_text)
        self.assertNotIn("[" + b + "]", stop_text)
        self.assertIn("not necessarily the final active session", stop_text)
        self.assertEqual(self._run_record()["session"]["id"], a)

    def test_in_session_rename_is_not_replaced_by_prompted_name_after_exit(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "renamed-session",
                "FAKE_RENAME_TO": "Renamed during session",
            }),
            actions=[
                ("Session name (Enter for automatic):", "Initial title\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertIn('FAKE_COPILOT_TITLE: "Initial title"', output)
        self.assertEqual(self._native_name(self._assigned_id()), "Renamed during session")
        self.assertEqual(self._session_rows()[0][1], "Renamed during session")
        self.assertIn("Session kept:", output)
        self.assertNotIn("Session kept:\x1b[0m Initial title", output)

    def test_exit_menu_rename_remains_wrapper_alias_only(self):
        with self._quit_report_gates("ingest") as (hooks, release):
            output = self._checked_tty([
                ("Session name (Enter for automatic):", "Native title\n"),
                ("[K/r/d]:", "r\n"),
                ("New name:", "  Wrapper|alias  \n"),
                ("Reporting gate: ingest", lambda: release("ingest")),
            ], env=self._env({
                **hooks, "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": "aliased-session",
            }))
        self.assertLess(output.index("[K/r/d]:"), output.index("New name:"))
        self.assertLess(output.index("New name:"), output.index("Reporting gate: ingest"))
        self.assertLess(output.index("Reporting gate: ingest"), output.index("Session saved:"))
        self.assertEqual(self._native_name(self._assigned_id()), "Native title")
        self.assertEqual(self._session_rows()[0][1], "Wrapper alias")

    def _assert_post_session_save_is_honest_under_held_flock(self, rename):
        session_id = "busy-save-session"
        directory = self._session(session_id, name="Native title")
        original = "%s|Original wrapper alias|2026-10-13T10:00:00Z|%s\n" % (
            session_id, self.cwd,
        )
        with open(self.sessions_file, "w", encoding="utf-8") as handle:
            handle.write(original)
        lock_path = self.sessions_file + ".lock"
        with open(lock_path, "a", encoding="utf-8") as holder:
            def hold_at_prompt():
                # Initial listing must finish normally before contention.
                fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return "r\n" if rename else "k\n"
            actions = [
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", hold_at_prompt),
            ]
            if rename:
                actions.append(("New name:", "Unsaved new alias\n"))
            status, output, answered = self._run_tty(
                self._env({"FAKE_COPILOT_MODE": "idle"}), actions=actions,
            )
        self.assertEqual(status, 0, output)
        self.assertEqual(answered, len(actions), output)
        self.assertIn("NOT saved" if rename else "NOT updated", output)
        self.assertIn("session list is busy", output)
        self.assertNotIn("Session saved:", output)
        self.assertNotIn("Session kept:", output)
        with open(self.sessions_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), original)
        self.assertTrue(os.path.isdir(directory))
        self.assertEqual(self._native_name(session_id), "Native title")

    def test_exit_menu_rename_under_held_flock_does_not_claim_save(self):
        self._assert_post_session_save_is_honest_under_held_flock(rename=True)

    def test_exit_menu_keep_under_held_flock_does_not_claim_update(self):
        self._assert_post_session_save_is_honest_under_held_flock(rename=False)

    def test_pipe_in_new_session_name_does_not_corrupt_session_fields(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "pipe-session",
            }),
            actions=[
                ("Session name (Enter for automatic):", " \t Planning|notes \t \n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        copilot_args = self._copilot_args()
        self.assertEqual(
            copilot_args,
            ["--model", "auto", "--auto-tier", "balance", "--name=Planning notes"],
        )
        self.assertIn('FAKE_COPILOT_TITLE: "Planning notes"', output)
        sid = self._assigned_id()
        self.assertEqual(self._native_name(sid), "Planning notes")
        with open(self.sessions_file, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("|") for line in f if line.strip()]
        pipe_rows = [row for row in rows if row[0] == sid]
        self.assertEqual(len(pipe_rows), 1)
        self.assertEqual(len(pipe_rows[0]), 4)
        self.assertEqual(pipe_rows[0][1], "Planning notes")
        self.assertEqual(pipe_rows[0][3], self.cwd)

    def test_task_id_prompt_still_accepts_input_for_a_new_session(self):
        subprocess.run(
            [
                "git", "-C", self.cwd, "symbolic-ref", "HEAD",
                "refs/heads/feature/ordinary-work",
            ],
            check=True,
        )
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "tasked-session",
            }),
            actions=[
                ("[K/r/d]:", "k\n"),
            ],
            input_burst=(
                "Session name (Enter for automatic):",
                "Tasked session\nABC-456\n",
            ),
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertLess(
            output.index("Session name (Enter for automatic):"),
            output.index("No task ID detected on this branch."),
        )
        self.assertLess(
            output.index("No task ID detected on this branch."),
            output.index("Starting copilot..."),
        )
        ingest_calls = self._commands("ingest")
        self.assertEqual(len(ingest_calls), 1)
        self.assertIn("--task=ABC-456", ingest_calls[0]["args"])
        with open(self.sessions_file, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("|") for line in f if line.strip()]
        tasked_rows = [row for row in rows if row[0] == self._assigned_id()]
        self.assertEqual(len(tasked_rows), 1)
        self.assertEqual(tasked_rows[0][1], "Tasked session")

    def test_new_session_with_cwd_mismatch_warns_and_is_not_enrolled(self):
        with self._quit_report_gates() as (hooks, _):
            output = self._checked_tty([
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "k\n"),
            ], env=self._env({
                **hooks,
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "wrong-cwd-session",
                "FAKE_SESSION_CWD": os.path.join(self.home, "different-directory"),
            }))
        self.assertIn("Launch target", output)
        self.assertIn("recorded cwd does not match", output)
        self.assertNotIn("context-update", Path(self.home, "quit-helper-calls").read_text().splitlines())
        self.assertFalse(os.path.exists(os.path.join(
            self.state_dir, self._assigned_id(), "copilot-s-context.json"
        )))

    def test_multiple_new_sessions_enroll_only_assigned_launch_id(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "multiple",
                "FAKE_SESSION_IDS": "new-one,new-two",
            }),
            actions=[
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        sid = self._assigned_id()
        self.assertIn("[" + sid + "]", output)
        [context] = self._commands("context-update")
        self.assertEqual(context["args"][context["args"].index("--session-id") + 1], sid)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "new-two",
                                                     "copilot-s-context.json")))

    def test_legacy_resume_does_not_call_context_helper_or_create_sidecar(self):
        directory = self._session("legacy-session", name="Existing native title")
        workspace = os.path.join(directory, "workspace.yaml")
        with open(workspace, "rb") as f:
            original_workspace = f.read()
        with open(self.sessions_file, "w", encoding="utf-8") as f:
            f.write("legacy-session|Wrapper alias|2026-10-13T10:00:00Z|%s\n" % self.cwd)
        status, output, actions = self._run_tty(
            self._env({"FAKE_COPILOT_MODE": "idle"}),
            actions=[
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertNotIn("Session name (Enter for automatic):", output)
        with open(self.copilot_log, encoding="utf-8") as f:
            copilot_args = without_generated_usage_file(self, json.load(f), self.home)
        self.assertIn("--resume=legacy-session", copilot_args)
        self.assertEqual(
            copilot_args,
            ["--resume=legacy-session", "--model", "auto", "--auto-tier", "balance"],
        )
        self.assertEqual(self._session_rows()[0][1], "Wrapper alias")
        with open(workspace, "rb") as f:
            self.assertEqual(f.read(), original_workspace)
        commands = [call["command"] for call in self._helper_calls()]
        self.assertIn("ingest", commands)
        self.assertNotIn("context-list", commands)
        self.assertNotIn("context-update", commands)
        self.assertFalse(os.path.exists(os.path.join(
            self.state_dir, "legacy-session", "copilot-s-context.json"
        )))
        record = self._run_record()
        self.assertEqual(record["session"]["id"], "legacy-session")
        self.assertEqual(record["session"]["basis"], "launcher-selected-resume")

    def test_menu_resume_targets_selected_session_not_concurrent_local_session(self):
        resumed_id = "menu-resume"
        new_id = "new-during-resume"
        self._session(resumed_id)
        self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", "k\n"),
        ], env=self._env({"FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": new_id}))
        self.assertIn("--resume=" + resumed_id, self._copilot_args())
        [ingest] = self._commands("ingest")
        self.assertEqual(ingest["args"][ingest["args"].index("--session-id") + 1], resumed_id)
        self.assertEqual(self._commands("context-update"), [])
        self.assertEqual({row[0] for row in self._session_rows()}, {resumed_id})
        self.assertEqual(self._run_record()["session"]["id"], resumed_id)

    def test_resumed_launch_forces_auto_and_preserves_non_model_arguments(self):
        self._session("resumed-auto-session")
        status, output, actions = self._run_tty(
            self._env({"FAKE_COPILOT_MODE": "idle"}),
            actions=[
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "k\n"),
            ],
            copilot_s_args=[
                "--model", "caller-model",
                "--auto-tier", "caller-tier",
                "--custom-option", "kept-value",
                "--model=other-caller-model",
                "--auto-tier=other-caller-tier",
                "--another-option=value",
                "positional-argument",
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        with open(self.copilot_log, encoding="utf-8") as f:
            copilot_args = without_generated_usage_file(self, json.load(f), self.home)
        self.assertEqual(
            copilot_args,
            [
                "--resume=resumed-auto-session",
                "--custom-option", "kept-value",
                "--another-option=value",
                "positional-argument",
                "--model", "auto",
                "--auto-tier", "balance",
            ],
        )

    def test_resumed_launch_keeps_native_title_and_exact_double_dash_remainder(self):
        directory = self._session("boundary-resume", name="Existing native title")
        workspace = os.path.join(directory, "workspace.yaml")
        with open(workspace, "rb") as f:
            original_workspace = f.read()
        remainder = [
            "--", "--name=Positional title", "--continue", "--model", "positional-model",
            "--auto-tier=positional-tier", "--report", "ABC-999", "--all", "--help",
            "", "  spaced remainder  ", "first line\nsecond line",
        ]
        status, output, actions = self._run_tty(
            self._env({"FAKE_COPILOT_MODE": "idle"}),
            actions=[
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "k\n"),
            ],
            copilot_s_args=["--model=caller-model", "--auto-tier", "caller-tier", *remainder],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertNotIn("Session name (Enter for automatic):", output)
        self.assertEqual(
            self._copilot_args(),
            ["--resume=boundary-resume", "--model", "auto", "--auto-tier", "balance"]
            + remainder,
        )
        self.assertIn('FAKE_COPILOT_TITLE: "Existing native title"', output)
        self.assertEqual(self._commands("report"), [])
        with open(workspace, "rb") as f:
            self.assertEqual(f.read(), original_workspace)
        self.assertEqual(self._session_rows()[0][1], "Existing native title")

    def test_enrolled_resume_refreshes_without_enrolling_again(self):
        self._session("enrolled-session", sidecar=True)
        status, output, actions = self._run_tty(
            self._env({"FAKE_COPILOT_MODE": "idle"}),
            actions=[
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertLess(output.index("[K/r/d]:"), output.index(self.CONTEXT_SUMMARY))
        self.assertLess(output.index(self.CONTEXT_SUMMARY), output.index("Session kept:"))
        calls = self._commands("context-update")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--enroll", calls[0]["args"])
        self.assertEqual(calls[0]["args"][calls[0]["args"].index("--session-id") + 1],
                         "enrolled-session")

    def test_context_update_failure_is_visible_but_keep_flow_continues(self):
        self._session("enrolled-failure", sidecar=True)
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "idle",
                "FAIL_CONTEXT_UPDATE": "1",
            }),
            actions=[
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertIn("context metrics update failed", output)
        self.assertIn("session handling continues normally", output)
        self.assertIn("Session kept", output)

    def test_enrollment_verification_rejection_does_not_block_new_session_flow(self):
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "new",
                "FAKE_SESSION_IDS": "unverified-session",
                "CONTEXT_UPDATE_EXIT": "3",
            }),
            actions=[
                ("Session name (Enter for automatic):", "\n"),
                ("[K/r/d]:", "k\n"),
            ],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 2, output)
        self.assertIn("simulated context enrollment verification warning", output)
        self.assertIn("context metrics update failed (exit 3)", output)
        self.assertIn("session handling continues normally", output)
        self.assertIn("Session kept", output)
        calls = self._commands("context-update")
        self.assertEqual(len(calls), 1)
        self.assertIn("--enroll", calls[0]["args"])
        self.assertIn("--started-after", calls[0]["args"])
        self.assertFalse(os.path.exists(os.path.join(
            self.state_dir, self._assigned_id(), "copilot-s-context.json"
        )))

    def _assert_resume_with_concurrent_session(self, action):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        b = "00000000-0000-4000-8000-000000000000"
        a_dir = Path(self._session(a, name="Original A"))
        original_a = (a_dir / "workspace.yaml").read_bytes()
        actions = [("Select session to resume", "1\n"), ("[K/r/d]:", action + "\n")]
        if action == "r":
            actions.append(("New name:", "Alias A\n"))
        output = self._checked_tty(actions, env=self._env({
            "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": b,
        }))
        b_dir = Path(self.state_dir, b)
        self.assertTrue(b_dir.is_dir())
        self.assertEqual(self._native_name(b), "Fake session")
        self.assertEqual(self._copilot_args(),
                         ["--resume=" + a, "--model", "auto", "--auto-tier", "balance"])
        self.assertIn("Launch target:", output)
        self.assertIn("[" + a + "]", output)
        self.assertIn("not necessarily the final active session", output)
        self.assertNotIn("[" + b + "]", output[output.index("Launch target:"):])
        [ingest] = self._commands("ingest")
        self.assertEqual(ingest["args"][ingest["args"].index("--session-id") + 1], a)
        self.assertEqual(self._run_record()["session"]["id"], a)
        rows = self._session_rows()
        self.assertNotIn(b, [row[0] for row in rows])
        if action == "d":
            self.assertFalse(a_dir.exists())
            self.assertEqual(rows, [])
        else:
            self.assertEqual((a_dir / "workspace.yaml").read_bytes(), original_a)
            self.assertEqual(rows[0][:2], [a, "Alias A"])

    def test_resume_delete_never_deletes_concurrent_same_cwd_session(self):
        self._assert_resume_with_concurrent_session("d")

    def test_resume_rename_never_renames_concurrent_same_cwd_session(self):
        self._assert_resume_with_concurrent_session("r")

    def test_new_assigned_uuid_is_actual_path_and_not_concurrent_session(self):
        concurrent = "00000000-0000-4000-8000-000000000000"
        output = self._checked_tty([
            ("Session name (Enter for automatic):", "New title\n"),
            ("[K/r/d]:", "d\n"),
        ], env=self._env({
            "FAKE_COPILOT_MODE": "multiple",
            "FAKE_SESSION_IDS": "placeholder," + concurrent,
        }))
        with open(self.copilot_log, encoding="utf-8") as f:
            raw = without_generated_usage_file(self, json.load(f), self.home)
        self.assertEqual(raw[:5], ["--model", "auto", "--auto-tier", "balance", "--name=New title"])
        self.assertEqual(raw[5], "--session-id")
        self.assertEqual(len(raw), 7)
        sid = raw[6]
        self.assertRegex(sid, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertIn("[" + sid + "]", output)
        self.assertFalse(Path(self.state_dir, sid).exists())
        self.assertEqual(self._native_name(concurrent), "Concurrent session")
        self.assertEqual(self._run_record()["session"]["id"], sid)

    def test_failed_uuid_generation_never_selects_an_unrelated_session(self):
        od = Path(self.fake_bin, "od")
        od.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        od.chmod(0o700)
        output = self._checked_tty([
            ("Session name (Enter for automatic):", "\n"),
        ], env=self._env({"FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": "other"}))
        with open(self.copilot_log, encoding="utf-8") as f:
            argv = json.load(f)
        self.assertEqual(argv, ["--model", "auto", "--auto-tier", "balance"])
        self.assertNotIn("[K/r/d]:", output)
        self.assertTrue(Path(self.state_dir, "other", "workspace.yaml").is_file())
        self.assertEqual(self._commands("ingest"), [])
        self.assertFalse(Path(self.sessions_file).exists())

    def test_trust_folder_is_forwarded_without_id_or_guessed_target(self):
        other = "unrelated-session"
        output = self._checked_tty([
            ("Session name (Enter for automatic):", "\n"),
        ], env=self._env({"FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": other}),
            args=("--trust-folder",))
        with open(self.copilot_log, encoding="utf-8") as f:
            argv = without_generated_usage_file(self, json.load(f), self.home)
        self.assertEqual(argv, ["--trust-folder", "--model", "auto", "--auto-tier", "balance"])
        self.assertNotIn("[K/r/d]:", output)
        self.assertTrue(Path(self.state_dir, other, "workspace.yaml").is_file())
        self.assertFalse(Path(self.sessions_file).exists())
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._commands("context-update"), [])
        self.assertEqual(self._run_record()["session"]["status"], "unknown")

    def test_trust_folder_with_caller_selectors_overrides_menu_without_guessing(self):
        a, b, a_dir, b_dir = self._two_safety_sessions()
        original_a = (a_dir / "workspace.yaml").read_bytes()
        original_b = (b_dir / "workspace.yaml").read_bytes()
        index = Path(self.sessions_file).read_bytes()
        selectors = [
            ["--resume=" + b],
            ["--continue"],
            ["--connect", "https://example.invalid/session"],
        ]
        for selector in selectors:
            with self.subTest(selector=selector):
                caller = ["--trust-folder", *selector]
                output = self._checked_tty([
                    ("Select session to resume", "1\n"),
                ], env=self._env({"FAKE_NO_TOUCH": "1"}), args=caller)
                with open(self.copilot_log, encoding="utf-8") as f:
                    argv = without_generated_usage_file(self, json.load(f), self.home)
                self.assertEqual(argv, caller + ["--model", "auto", "--auto-tier", "balance"])
                self.assertNotIn("--resume=" + a, argv)
                self.assertNotIn("[K/r/d]:", output)
                self.assertEqual((a_dir / "workspace.yaml").read_bytes(), original_a)
                self.assertEqual((b_dir / "workspace.yaml").read_bytes(), original_b)
                self.assertEqual(Path(self.sessions_file).read_bytes(), index)
        records = [json.loads(p.read_text()) for p in
                   Path(self.home, ".copilot", "session-reports", "runs").glob("*/run.json")]
        self.assertEqual(len(records), len(selectors))
        self.assertTrue(all(record["session"]["status"] == "unknown" for record in records))
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._commands("context-update"), [])

    def test_trust_folder_with_caller_session_id_rejects_incompatible_launch(self):
        a, b, a_dir, b_dir = self._two_safety_sessions()
        original_a = (a_dir / "workspace.yaml").read_bytes()
        original_b = (b_dir / "workspace.yaml").read_bytes()
        index = Path(self.sessions_file).read_bytes()
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
        ], env=self._env({"FAKE_NO_TOUCH": "1"}), args=("--trust-folder", "--session-id", b))
        self.assertFalse(Path(self.copilot_log).exists(), output)
        self.assertNotIn("[K/r/d]:", output)
        self.assertEqual((a_dir / "workspace.yaml").read_bytes(), original_a)
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), original_b)
        self.assertEqual(Path(self.sessions_file).read_bytes(), index)
        self.assertEqual(self._commands("ingest"), [])

    def test_generated_uuid_collision_never_targets_existing_session(self):
        sid = "00000000-0000-4000-8000-000000000000"
        existing = Path(self._session(sid, name="Existing"))
        original = (existing / "workspace.yaml").read_bytes()
        od = Path(self.fake_bin, "od")
        od.write_text("#!/bin/sh\nprintf '%s\\n' 00000000000000000000000000000000\n")
        od.chmod(0o700)
        output = self._checked_tty([
            ("Select session to resume", "n\n"),
            ("Session name (Enter for automatic):", "\n"),
        ], env=self._env({"FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": "other"}))
        with open(self.copilot_log, encoding="utf-8") as f:
            argv = json.load(f)
        self.assertNotIn("--session-id", argv)
        self.assertNotIn("[K/r/d]:", output)
        self.assertEqual((existing / "workspace.yaml").read_bytes(), original)
        self.assertTrue(Path(self.state_dir, "other", "workspace.yaml").is_file())
        self.assertEqual(self._commands("ingest"), [])

    def test_caller_selector_overrides_menu_resume_without_guessing_target(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        directory = Path(self._session(a, name="Original A"))
        original = (directory / "workspace.yaml").read_bytes()
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
        ], env=self._env({"FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": b}),
            args=("--session-id", b))
        with open(self.copilot_log, encoding="utf-8") as f:
            args = without_generated_usage_file(self, json.load(f), self.home)
        self.assertEqual(args, ["--session-id", b, "--model", "auto", "--auto-tier", "balance"])
        self.assertNotIn("[K/r/d]:", output)
        self.assertEqual((directory / "workspace.yaml").read_bytes(), original)
        self.assertTrue(Path(self.state_dir, b, "workspace.yaml").is_file())
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._run_record()["session"]["status"], "unknown")

    def _two_safety_sessions(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        a_dir = Path(self._session(a, name="Original A"))
        b_dir = Path(self._session(b, name="Original B"))
        Path(self.sessions_file).write_text(
            "".join(f"{sid}|Original {label}|2026-10-13T10:00:00Z|{self.cwd}\n"
                    for sid, label in ((a, "A"), (b, "B"))),
            encoding="utf-8",
        )
        return a, b, a_dir, b_dir

    def test_resume_replaced_during_cli_is_not_attributed_or_offered(self):
        a, b, a_dir, b_dir = self._two_safety_sessions()
        original_b = (b_dir / "workspace.yaml").read_bytes()
        original_index = Path(self.sessions_file).read_bytes()
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
        ], env=self._env({"FAKE_SWAP_WITH": b}))
        self.assertIn("--resume=" + a, self._copilot_args())
        self.assertNotIn("[K/r/d]:", output)
        self.assertTrue(Path(self.home, "launch-original", "workspace.yaml").is_file())
        self.assertEqual((a_dir / "workspace.yaml").read_bytes(), original_b)
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), original_b)
        self.assertEqual(Path(self.sessions_file).read_bytes(), original_index)
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._commands("context-update"), [])
        self.assertNotEqual(self._run_record()["state"], "completed")

    def test_resume_allows_workspace_rewrite_in_same_pinned_directory(self):
        a, _, a_dir, b_dir = self._two_safety_sessions()
        original = (a_dir / "workspace.yaml").read_bytes()
        other = (b_dir / "workspace.yaml").read_bytes()
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", "k\n"),
        ], env=self._env({"FAKE_REPLACE_WORKSPACE": "1"}))
        self.assertIn("[" + a + "]", output)
        self.assertIn("Session kept:", output)
        self.assertEqual((a_dir / "workspace.yaml").read_bytes(), original)
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), other)
        self.assertEqual(self._run_record()["session"]["id"], a)
        [ingest] = self._commands("ingest")
        self.assertEqual(ingest["args"][ingest["args"].index("--session-id") + 1], a)

    def _assert_symlinked_launch_target_is_rejected(self, workspace_only):
        a, _, a_dir, b_dir = self._two_safety_sessions()
        original_b = (b_dir / "workspace.yaml").read_bytes()
        original_index = Path(self.sessions_file).read_bytes()
        backup = Path(self.home, "pre-symlink-original")

        def substitute_symlink():
            path = a_dir / "workspace.yaml" if workspace_only else a_dir
            destination = b_dir / "workspace.yaml" if workspace_only else b_dir
            path.rename(backup)
            path.symlink_to(destination, target_is_directory=not workspace_only)
            return "1\n"

        output = self._checked_tty([
            ("Select session to resume", substitute_symlink),
        ], env=self._env({"FAKE_NO_TOUCH": "1"}))
        self.assertIn("--resume=" + a, self._copilot_args())
        self.assertNotIn("[K/r/d]:", output)
        self.assertTrue((a_dir / "workspace.yaml" if workspace_only else a_dir).is_symlink())
        self.assertTrue(backup.exists())
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), original_b)
        self.assertEqual(Path(self.sessions_file).read_bytes(), original_index)
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._commands("context-update"), [])
        self.assertNotEqual(self._run_record()["state"], "completed")

    def test_symlinked_session_directory_is_never_an_action_target(self):
        self._assert_symlinked_launch_target_is_rejected(False)

    def test_symlinked_workspace_is_never_an_action_target(self):
        self._assert_symlinked_launch_target_is_rejected(True)

    def _assert_unreadable_launch_target_is_rejected(self, workspace_only):
        if os.geteuid() == 0:
            self.skipTest("root can read files regardless of mode")
        a, _, a_dir, b_dir = self._two_safety_sessions()
        path = a_dir / "workspace.yaml" if workspace_only else a_dir
        original_b = (b_dir / "workspace.yaml").read_bytes()
        original_index = Path(self.sessions_file).read_bytes()
        self.addCleanup(os.chmod, path, 0o600 if workspace_only else 0o700)

        def make_unreadable():
            path.chmod(0)
            self.assertFalse(os.access(path, os.R_OK if workspace_only else os.X_OK))
            return "1\n"

        output = self._checked_tty([
            ("Select session to resume", make_unreadable),
        ], env=self._env({"FAKE_NO_TOUCH": "1"}))
        self.assertIn("--resume=" + a, self._copilot_args())
        self.assertNotIn("[K/r/d]:", output)
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), original_b)
        self.assertEqual(Path(self.sessions_file).read_bytes(), original_index)
        self.assertEqual(self._commands("ingest"), [])
        self.assertEqual(self._commands("context-update"), [])
        self.assertNotEqual(self._run_record()["state"], "completed")

    def test_unreadable_workspace_is_not_used_for_actions_or_reporting(self):
        self._assert_unreadable_launch_target_is_rejected(True)

    def test_unreadable_session_directory_is_not_used_for_actions_or_reporting(self):
        self._assert_unreadable_launch_target_is_rejected(False)

    def _assert_replacement_while_waiting_for_save_lock(self, rename):
        a, _, a_dir, b_dir = self._two_safety_sessions()
        backup = Path(self.home, "before-save-replacement")
        other = (b_dir / "workspace.yaml").read_bytes()
        index = Path(self.sessions_file).read_bytes()
        self._gate_post_report_registry_lock()
        with self._quit_report_gates("save") as (hooks, release):
            def replace_and_release():
                a_dir.rename(backup)
                shutil.copytree(b_dir, a_dir)
                return release("save")

            actions = [
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "r\n" if rename else "k\n"),
            ]
            if rename:
                actions.append(("New name:", "Wrong alias\n"))
            actions.append(("Python gate: save", replace_and_release))
            output = self._checked_tty(actions, env=self._env(hooks))
        self.assertIn("Launch target changed; no action applied", output)
        self.assertNotIn("Session saved:", output)
        self.assertNotIn("Session kept:", output)
        self.assertEqual(Path(self.sessions_file).read_bytes(), index)
        self.assertEqual((a_dir / "workspace.yaml").read_bytes(), other)
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), other)
        self.assertTrue((backup / "workspace.yaml").is_file())
        self.assertEqual(self._run_record()["session"]["id"], a)

    def test_rename_revalidates_target_after_acquiring_registry_lock(self):
        self._assert_replacement_while_waiting_for_save_lock(True)

    def test_keep_revalidates_target_after_acquiring_registry_lock(self):
        self._assert_replacement_while_waiting_for_save_lock(False)

    def _assert_staged_delete_failure_preserves_other_session(self, successful_unlinks):
        a, b, a_dir, b_dir = self._two_safety_sessions()
        (a_dir / "extra-1").write_text("one")
        (a_dir / "extra-2").write_text("two")
        before = {p.name for p in a_dir.iterdir()}
        other = (b_dir / "workspace.yaml").read_bytes()
        index = Path(self.sessions_file).read_bytes()
        self._fail_staged_delete(successful_unlinks)
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", "d\n"),
        ])
        self.assertIn("injected staged deletion failure", output)
        self.assertIn("deletion began; session contents may already have been deleted", output)
        self.assertIn("Session not deleted:", output)
        self.assertNotIn("Session deleted.", output)
        self.assertTrue(a_dir.is_dir())
        self.assertEqual(len(before - {p.name for p in a_dir.iterdir()}), successful_unlinks)
        self.assertEqual((b_dir / "workspace.yaml").read_bytes(), other)
        self.assertEqual(Path(self.sessions_file).read_bytes(), index)
        self.assertEqual([row[0] for row in self._session_rows()], [a, b])
        self.assertEqual(list(Path(self.state_dir).glob(".copilot-s-delete-*")), [])

    def test_staged_delete_first_unlink_failure_preserves_other_session(self):
        self._assert_staged_delete_failure_preserves_other_session(0)

    def test_staged_delete_partial_failure_warns_and_preserves_other_session(self):
        self._assert_staged_delete_failure_preserves_other_session(1)

    def test_target_replaced_at_delete_prompt_is_not_deleted(self):
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        directory = Path(self._session(sid, name="Original"))
        backup = Path(self.home, "original-session")

        def replace_before_delete():
            directory.rename(backup)
            directory.mkdir()
            (directory / "workspace.yaml").write_text(
                "cwd: " + self.cwd + "\nname: Replacement\n", encoding="utf-8")
            return "d\n"

        output = self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", replace_before_delete),
        ])
        self.assertTrue((directory / "workspace.yaml").is_file(), output)
        self.assertEqual(self._native_name(sid), "Replacement")
        self.assertTrue((backup / "workspace.yaml").is_file())
        self.assertNotIn("Session deleted.", output)
        self.assertEqual(self._commands("ingest"), [])

    def test_missing_target_at_delete_prompt_does_not_select_another_session(self):
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        directory = Path(self._session(sid))
        backup = Path(self.home, "moved-session")
        other = Path(self.state_dir, "unrelated")

        def remove_before_delete():
            directory.rename(backup)
            other.mkdir()
            (other / "workspace.yaml").write_text("cwd: " + self.cwd + "\nname: Other\n")
            return "d\n"

        output = self._checked_tty([
            ("Select session to resume", "1\n"),
            ("[K/r/d]:", remove_before_delete),
        ])
        self.assertTrue((backup / "workspace.yaml").is_file())
        self.assertTrue((other / "workspace.yaml").is_file())
        self.assertNotIn("Session deleted.", output)
        self.assertEqual(self._commands("ingest"), [])
        self.assertNotEqual(self._run_record()["state"], "completed")

    def test_target_missing_before_exit_has_no_choice_or_targeted_report(self):
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        self._session(sid)
        output = self._checked_tty([
            ("Select session to resume", "1\n"),
        ], env=self._env({"FAKE_HIDE_BEFORE_EXIT": "1"}))
        self.assertNotIn("[K/r/d]:", output)
        self.assertTrue(Path(self.home, "moved-before-exit", "workspace.yaml").is_file())
        self.assertEqual(self._commands("ingest"), [])
        self.assertNotEqual(self._run_record()["state"], "completed")

    def test_conflicting_native_selectors_are_rejected_without_launch(self):
        a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        directory = Path(self._session(a))
        workspace = (directory / "workspace.yaml").read_bytes()
        output = self._checked_tty([
            ("Select session to resume", "n\n"),
        ], args=("--resume=" + a, "--continue"))
        self.assertFalse(Path(self.copilot_log).exists(), output)
        self.assertEqual((directory / "workspace.yaml").read_bytes(), workspace)
        self.assertNotIn("[K/r/d]:", output)

    def test_conflicting_selectors_with_menu_and_trust_folder_do_not_launch(self):
        a, b, a_dir, b_dir = self._two_safety_sessions()
        original_a = (a_dir / "workspace.yaml").read_bytes()
        original_b = (b_dir / "workspace.yaml").read_bytes()
        index = Path(self.sessions_file).read_bytes()
        conflicts = [
            ("--trust-folder", "--resume=" + a, "--continue"),
            ("--session-id", a, "--resume=" + b),
            ("--session-id", "--continue"),
            ("--connect=https://example.invalid", "--continue"),
        ]
        for args in conflicts:
            with self.subTest(args=args):
                output = self._checked_tty([
                    ("Select session to resume", "1\n"),
                ], env=self._env({"FAKE_NO_TOUCH": "1"}), args=args)
                self.assertIn("Conflicting session selectors", output)
                self.assertFalse(Path(self.copilot_log).exists())
                self.assertNotIn("[K/r/d]:", output)
                self.assertEqual((a_dir / "workspace.yaml").read_bytes(), original_a)
                self.assertEqual((b_dir / "workspace.yaml").read_bytes(), original_b)
                self.assertEqual(Path(self.sessions_file).read_bytes(), index)

    def test_finish_failure_is_nonblocking_even_when_delete_was_selected(self):
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        directory = Path(self._session(sid))
        with self._quit_report_gates(fail="finish") as (hooks, _):
            output = self._checked_tty([
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "d\n"),
            ], env=self._env(hooks))
        self.assertIn("simulated finish failure", output)
        self.assertIn("Session deleted.", output)
        self.assertFalse(directory.exists())

    def test_report_worker_repeated_kill_preserves_session(self):
        sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        directory = Path(self._session(sid))
        with self._quit_report_gates(interrupt_every_finish=True) as (hooks, _):
            output = self._checked_tty([
                ("Select session to resume", "1\n"),
                ("[K/r/d]:", "d\n"),
            ], env=self._env(hooks))
        self.assertIn("session reports did not complete", output)
        self.assertIn("No keep/rename/delete choice was applied", output)
        self.assertTrue(directory.is_dir())

    def test_session_list_aligns_labels_without_changing_index_columns(self):
        ids = ["listed-first", "listed-legacy", "listed-third"]
        self._session(ids[0], sidecar=True, name="First")
        self._session(ids[1], name="Legacy")
        self._session(ids[2], sidecar=True, name="Third")
        with open(self.sessions_file, "w", encoding="utf-8") as f:
            for session_id, name in zip(ids, ("First", "Legacy", "Third")):
                f.write("%s|%s|2026-10-13T10:00:00Z|%s\n" % (session_id, name, self.cwd))
        labels = {
            ids[0]: "ctx 25.0% first-session-label",
            ids[2]: "ctx 150.0% third-session-label",
        }
        status, output, actions = self._run_tty(
            self._env({
                "FAKE_COPILOT_MODE": "idle",
                "FAKE_CONTEXT_LABELS": json.dumps(labels),
            }),
            actions=[("Select session to resume", "q\n")],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 1, output)
        import re
        plain_output = re.sub(r"\x1b\[[0-9;]*m", "", output)
        first = plain_output.index("1) First")
        legacy = plain_output.index("2) Legacy")
        third = plain_output.index("3) Third")
        self.assertLess(first, legacy)
        self.assertLess(legacy, third)
        self.assertIn("ctx 25.0% first-session-label", plain_output[first:legacy])
        self.assertNotIn("ctx ", plain_output[legacy:third])
        self.assertIn("ctx 150.0% third-session-label", plain_output[third:])
        calls = self._commands("context-list")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"], ["--session-state-dir", self.state_dir])
        with open(self.sessions_file, encoding="utf-8") as f:
            self.assertTrue(all(len(line.rstrip("\n").split("|")) == 4
                                for line in f if line.strip()))

    def test_q_still_exits_without_launching_or_updating_a_session(self):
        self._session("quit-session")
        with open(self.sessions_file, "w", encoding="utf-8") as f:
            f.write("quit-session|Quit me|2026-10-13T10:00:00Z|%s\n" % self.cwd)
        status, output, actions = self._run_tty(
            self._env({"FAKE_COPILOT_MODE": "idle"}),
            actions=[("Select session to resume", "q\n")],
        )
        self.assertEqual(status, 0, output)
        self.assertEqual(actions, 1, output)
        self.assertIn("Bye!", output)
        self.assertFalse(os.path.exists(self.copilot_log))
        self.assertEqual(self._commands("context-update"), [])


class TestModelRefreshMenu(BaseHomeTestCase):
    """Explicit legacy cost-led PTY scripts; balanced drafts covered below."""

    setUp = TestContextMetricsSessionManager.setUp
    CONTEXT_SUMMARY = TestContextMetricsSessionManager.CONTEXT_SUMMARY
    _env = TestContextMetricsSessionManager._env
    _session = TestContextMetricsSessionManager._session

    EMPTY_PROMPT = "Start a new session? [Enter/n = new, p, r, q]:"
    SELECT_PROMPT = "Select session to resume"
    CONFIRM = "anything else cancels):"
    PAUSE = "Press Enter to return to the menu..."
    OPTIONS = "Enter = none:"
    PROPOSAL_ID = "0123456789abcdef"
    AVAILABLE = "Are all these proposed models available in /model? [y/N]:"
    UNAVAILABLE = "Enter cancels):"
    REVIEW_ID = "1111111111111111"
    LEGACY_PROPOSE = ["propose", "--review", "--cost-led"]
    REFRESH_POLICY = "cost-led"

    def _refresh_env(self, extra=None):
        helper = os.path.join(self.home, "fake-refresh.py")
        self.refresh_log = os.path.join(self.home, "refresh.jsonl")
        with open(helper, "w", encoding="utf-8") as handle:
            handle.write(
                "import json,os,runpy,sys\n"
                "args=sys.argv[1:]\n"
                "with open(os.environ['REFRESH_LOG'],'a') as f: f.write(json.dumps(args)+'\\n')\n"
                "if os.environ.get('REFRESH_RENDER_LOG'):\n"
                " with open(os.environ['REFRESH_RENDER_LOG'],'a') as f: f.write(json.dumps({'args':args,'color':os.environ.get('COPILOT_MODEL_REFRESH_COLOR'),'columns':os.environ.get('COLUMNS')})+'\\n')\n"
                "def real_helper():\n"
                " os.environ['COPILOT_TASK_REPORT_HELPER']=os.environ['REAL_REPORT_HELPER']\n"
                " runpy.run_path(os.environ['REAL_REFRESH_HELPER'],run_name='__main__')\n"
                "if args[0] in ('propose','review','select','draft') and os.environ.get('REFRESH_STEPS'):\n"
                " with open(os.environ['REFRESH_LOG']) as f: calls=[json.loads(line) for line in f]\n"
                " index=sum(c[0] in ('propose','review','select','draft') for c in calls)-1\n"
                " steps=json.loads(os.environ['REFRESH_STEPS'])\n"
                " if index>=len(steps): print('unexpected extra review command'); sys.exit(9)\n"
                " step=steps[index]\n"
                " print('\\n'.join(step['lines']))\n"
                " sys.exit(step.get('rc',0))\n"
                "if args[0]=='propose':\n"
                " if os.environ.get('REAL_PROPOSE')=='1': real_helper()\n"
                " print('Routes current -> proposed; 15/75/5/5 assumption; categorical fit NOT measured quality')\n"
                " rc=int(os.environ.get('REFRESH_RC','0'))\n"
                " alts=os.environ.get('REFRESH_ALTS')=='1'\n"
                " if alts:\n"
                "  print('ALTERNATIVE\\t1\\ttester\\tgpt-6.2-sol')\n"
                "  print('ALTERNATIVE\\t2\\tcoder\\tfixture-premium')\n"
                " if os.environ.get('REFRESH_VERIFY')=='1' and not os.path.exists(os.path.join(os.environ['HOME'],'.copilot/model-refresh/verified-models.json')): print('VERIFY\\tneeded')\n"
                " print('REVIEW\\tcomplete')\n"
                " print('SELECTED\\t0')\n"
                " if rc==0 or (rc==3 and alts): print('PROPOSAL\\t'+os.environ.get('REFRESH_ID','0123456789abcdef'))\n"
                " elif rc==3: print('Final effective routing (kept): eleven routes')\n"
                " else: print('fixture propose failed before a final table')\n"
                " sys.exit(rc)\n"
                "if args[0]=='select':\n"
                " rc=int(os.environ.get('SELECT_RC','0'))\n"
                " print('You selected OPTIONAL alternatives; blended $/1M 10.00 -> 12.00 (+$2.00/1M, +20%)')\n"
                " print('REVIEW\\tcomplete')\n"
                " print('SELECTED\\t'+str(len(args[-1].split(','))))\n"
                " if rc==0: print('PROPOSAL\\t'+os.environ.get('SELECT_ID','fedcba9876543210'))\n"
                " sys.exit(rc)\n"
                "if args[0]=='record-verified':\n"
                " if os.environ.get('REAL_RECORD')=='1': real_helper()\n"
                " sys.exit(int(os.environ.get('RECORD_RC','3')))\n"
                "if args[0]=='apply':\n"
                " rc=int(os.environ.get('APPLY_RC','0'))\n"
                " print('Final effective routing: eleven routes' if rc==0 else 'fixture apply refused before write')\n"
                " sys.exit(rc)\n"
                "if args[0]=='discard': print('Cancelled; Final effective routing (kept): eleven routes')\n"
                "if args[0]=='details': print('Details view: cached synthetic fixture, no fetch or writes'); sys.exit(0)\n"
                "if args[0]=='status':\n"
                " rc=int(os.environ.get('STATUS_RC','0'))\n"
                " if rc: print('fixture status could not read routing'); sys.exit(rc)\n"
                " if os.environ.get('REAL_STATUS')=='1': real_helper()\n"
                " print('Current effective routing: eleven routes')\n"
            )
        additions = {
            "COPILOT_MODEL_REFRESH_HELPER": helper, "REFRESH_LOG": self.refresh_log,
            "COPILOT_MODEL_REFRESH_POLICY": self.REFRESH_POLICY,
            "REAL_REFRESH_HELPER": os.path.join(REPO_ROOT, "bin", "copilot-model-refresh.py"),
            "REAL_REPORT_HELPER": TASK_HELPER,
        }
        if extra:
            additions.update(extra)
        return self._env(additions)

    def _review_reply(self, proposal_id=PROPOSAL_ID, checks=(), levels=(),
                      alternatives=(), selected=0, rc=0):
        lines = ["MAPPING TABLE: current -> proposed; proposed IDs " + ", ".join(checks)]
        lines += ["CHECK\t%s\ttester" % mid for mid in checks]
        lines += ["LEVEL\t%s\t%s" % (mid, effort) for mid, effort in levels]
        lines += ["REVIEW\t" + ("pending" if checks or levels else "complete"),
                  "SELECTED\t%d" % selected]
        lines += ["ALTERNATIVE\t%s\ttester\tfixture-premium" % n for n in alternatives]
        if proposal_id:
            lines.append("PROPOSAL\t" + proposal_id)
        else:
            lines.append("Final effective routing (kept): eleven routes")
        return {"lines": lines, "rc": rc}

    def _review_env(self, steps):
        if os.path.exists(os.path.join(self.home, "refresh.jsonl")):
            os.unlink(os.path.join(self.home, "refresh.jsonl"))
        return self._refresh_env({"REFRESH_STEPS": json.dumps(steps)})

    def _routing_snapshot(self):
        paths = [
            ".copilot/settings.json", ".copilot/model-refresh/state.json",
            ".copilot/model-refresh/effective-routing.json",
            ".copilot/model-refresh/verified-models.json",
            ".copilot/model-refresh/user-config.json",
        ]
        paths += [os.path.relpath(os.path.join(directory, name), self.home)
                  for directory, _, files in os.walk(os.path.join(self.home, ".copilot", "instructions"))
                  for name in files]
        snapshot = {}
        for relative in paths:
            path = os.path.join(self.home, relative)
            if os.path.exists(path):
                with open(path, "rb") as handle:
                    snapshot[relative] = handle.read()
            else:
                snapshot[relative] = None
        return snapshot

    def _calls(self):
        if not os.path.exists(self.refresh_log):
            return []
        with open(self.refresh_log, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def _native_status_settings(self, malformed=False):
        path = os.path.join(self.home, ".copilot", "settings.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"subagents": invalid}' if malformed else json.dumps({
                "theme": "user-theme", "subagents": {"agents": {
                    "coder": {"model": "native-status-choice"}}}}))

    def _assert_final_eleven_route_table(self, output):
        section = output.rsplit("Current effective routing:", 1)[1].split(self.PAUSE, 1)[0]
        labels = ("discovery", "planner", "coder", "coder (small/casual)", "intermediate-coder", "senior-coder",
                  "reviewer (default)", "reviewer (stronger override)", "tester", "test-reviewer",
                  "task (built-in)")
        rows = [line.strip() for line in section.splitlines()
                if any(line.lstrip().startswith(label + "  ") for label in labels)]
        self.assertEqual(len(rows), 11, section)
        for label in labels:
            self.assertEqual(sum(row.startswith(label + "  ") for row in rows), 1, section)
        self.assertIn("native-status-choice", section)

    def _scripted_tty(self, env, actions, args=(), timeout=12, forbidden=(), columns=None):
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(self.cwd)
            os.execve("/bin/bash", ["/bin/bash", COPILOT_S, *args], env)
        if columns:
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
        output = bytearray()
        cursor = answered = 0
        status = None
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                readable, _, _ = select.select([master], [], [], 0.1)
                if readable:
                    try:
                        chunk = os.read(master, 8192)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                    # Older routing scripts exercise the Enter branch. Answer
                    # the newly introduced choice only when the test has not
                    # explicitly specified its own response.
                    choice = b"Model routing [Enter/r], advisory Fusion pools [w], cancel [q]:"
                    found_choice = output.find(choice, cursor)
                    if (found_choice >= 0 and
                            (answered >= len(actions) or
                             actions[answered][0].encode() != choice)):
                        cursor = found_choice + len(choice)
                        os.write(master, b"\n")
                    while answered < len(actions):
                        marker, response = actions[answered]
                        found = output.find(marker.encode(), cursor)
                        if found < 0:
                            break
                        cursor = found + len(marker.encode())
                        if callable(response):
                            response = response()
                        os.write(master, response.encode())
                        answered += 1
                    for marker in forbidden:
                        if marker.encode() in output[cursor:]:
                            self.fail("Unexpected model-review prompt: " + marker + "\n"
                                      + output.decode(errors="replace"))
                waited, child_status = os.waitpid(pid, os.WNOHANG)
                if waited == pid:
                    status = os.waitstatus_to_exitcode(child_status)
                    break
            else:
                self.fail("Model menu timed out:\n" + output.decode(errors="replace"))
            if status is None:
                _, child_status = os.waitpid(pid, 0)
                status = os.waitstatus_to_exitcode(child_status)
        finally:
            if status is None:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            os.close(master)
        text = output.decode(errors="replace")
        self.assertEqual(answered, len(actions), text)
        return status, text

    def _assert_no_launch_at_pause(self):
        self.assertFalse(os.path.exists(self.copilot_log), "p must never launch Copilot")
        return "\n"

    def test_p_w_real_helper_previews_and_updates_only_selected_checkout_and_local(self):
        home = Path(os.path.realpath(self.home))
        checkout = home / "checkout"
        (checkout / "bin").mkdir(parents=True)
        (checkout / "config").mkdir()
        project = checkout / "config" / "fusion-pools.json"
        project.write_bytes((Path(REPO_ROOT) / "config" / "fusion-pools.json").read_bytes())
        for marker in ("copilot-s", "copilot-model-refresh.py"):
            (checkout / "bin" / marker).write_text("fixture\n")
        subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(checkout), "add", "bin/copilot-s",
                        "bin/copilot-model-refresh.py"], check=True, capture_output=True)
        copilot = home / "isolated-copilot"
        state = copilot / "model-refresh"
        state.mkdir(parents=True)
        local = state / "fusion-pools.json"
        local.write_bytes(project.read_bytes())
        settings = copilot / "settings.json"
        pins = state / "user-config.json"
        settings.write_text('{"subagents":{"agents":{"coder":{"model":"native-pin"}}}}\n')
        pins.write_text('{"pins":{"tester":{"model":"user-pin"}}}\n')
        before = {p: p.read_bytes() for p in (project, local, settings, pins)}
        doc = json.loads(project.read_text())
        routes = list(doc["routes"])
        choices = [(route, model) for route in routes
                   for model in sorted(doc["routes"][route]["models"])]
        number = choices.index(("coder", "gpt-6.1-sol")) + 1
        env = self._env({
            "COPILOT_HOME": str(copilot),
            "COPILOT_MODEL_REFRESH_HELPER": os.path.join(REPO_ROOT, "bin", "copilot-model-refresh.py"),
            "COPILOT_TASK_REPORT_HELPER": TASK_HELPER,
            "COPILOT_MODEL_REFRESH_DOCS_FETCH": "0",
            "COPILOT_MODEL_REFRESH_BENCHMARKS_FETCH": "0",
        })
        choice = "Model routing [Enter/r], advisory Fusion pools [w], cancel [q]:"
        root_prompt = "Absolute toolkit checkout root (Enter cancels):"
        select_prompt = "Select numbers separated by commas (Enter cancels):"
        confirm = "Type 'yes' to update BOTH paths exactly as shown (anything else cancels):"

        def verify_before_yes():
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            return "yes\n"

        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (choice, "w\n"),
            (root_prompt, str(checkout) + "\n"), (select_prompt, str(number) + "\n"),
            (confirm, "YES\n"), (self.PAUSE, "\n"),
            (self.EMPTY_PROMPT, "p\n"), (choice, "w\n"),
            (root_prompt, str(checkout) + "\n"), (select_prompt, str(number) + "\n"),
            (confirm, verify_before_yes), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ], timeout=30)
        self.assertEqual(status, 0, out)
        self.assertIn("not an enforced whitelist", out)
        self.assertIn("remove coder / gpt-6.1-sol", out)
        for p in (project, local):
            self.assertIn("--- " + str(p), out)
            self.assertNotIn("gpt-6.1-sol", json.loads(p.read_text())["routes"]["coder"]["models"])
        self.assertEqual(settings.read_bytes(), before[settings])
        self.assertEqual(pins.read_bytes(), before[pins])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_p_choice_cancel_does_not_invoke_refresh(self):
        status, out = self._scripted_tty(self._refresh_env(), [
            (self.EMPTY_PROMPT, "p\n"),
            ("Model routing [Enter/r], advisory Fusion pools [w], cancel [q]:", "q\n"),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertIn("Cancelled", out)
        self.assertEqual(self._calls(), [])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_empty_list_p_applies_only_exact_yes_pauses_and_returns_without_launch(self):
        status, out = self._scripted_tty(self._refresh_env(), [
            (self.EMPTY_PROMPT, "p\n"), (self.CONFIRM, "yes\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE, ["apply", "--proposal-id", self.PROPOSAL_ID]])
        self.assertIn("Final effective routing", out)
        self.assertNotIn("PROPOSAL\t", out, "machine marker must not leak into display")
        self.assertNotIn("Session name (Enter for automatic):", out)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_populated_list_p_returns_to_select_without_launch(self):
        self._session("existing", name="Saved session")
        status, out = self._scripted_tty(self._refresh_env(), [
            (self.SELECT_PROMPT, "P\n"), (self.CONFIRM, "yes\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.SELECT_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertIn("Saved session", out)
        self.assertEqual(self._calls()[-1], ["apply", "--proposal-id", self.PROPOSAL_ID])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_default_no_nonexact_yes_and_terminal_eof_discard(self):
        for answer in ("\n", "y\n", "YES\n", " yes\n", "yes \n", "no\n", "\x04"):
            with self.subTest(answer=repr(answer)):
                env = self._refresh_env()
                if os.path.exists(self.refresh_log):
                    os.unlink(self.refresh_log)
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.CONFIRM, answer),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [
                    self.LEGACY_PROPOSE, ["discard", "--proposal-id", self.PROPOSAL_ID]])
                self.assertIn("Cancelled", out)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_no_changes_fetch_failure_refusal_interrupt_and_invalid_id_never_apply(self):
        for rc, proposal_id in ((3, self.PROPOSAL_ID), (2, self.PROPOSAL_ID),
                                (4, self.PROPOSAL_ID), (130, self.PROPOSAL_ID),
                                (0, "bad-marker")):
            with self.subTest(rc=rc, proposal_id=proposal_id):
                env = self._refresh_env({"REFRESH_RC": str(rc), "REFRESH_ID": proposal_id})
                if os.path.exists(self.refresh_log):
                    os.unlink(self.refresh_log)
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [self.LEGACY_PROPOSE] + ([] if rc == 3 else [["status"]]))
                self.assertNotIn("Type 'yes'", out)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_apply_refusal_shows_status_then_returns_to_menu(self):
        self._native_status_settings()
        status, out = self._scripted_tty(self._refresh_env({"APPLY_RC": "4", "REAL_STATUS": "1"}), [
            (self.EMPTY_PROMPT, "p\n"), (self.CONFIRM, "yes\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertIn("Apply did not complete (exit 4)", out)
        self.assertEqual(self._calls()[-1], ["status"])
        self._assert_final_eleven_route_table(out)

    def test_failed_or_malformed_propose_uses_real_status_for_complete_final_table(self):
        self._native_status_settings()
        for name, additions in (
            ("no-pricing", {"REAL_PROPOSE": "1"}),
            ("error", {"REFRESH_RC": "2"}),
            ("refused", {"REFRESH_RC": "4"}),
            ("malformed-proposal", {"REFRESH_ID": "invalid"}),
        ):
            with self.subTest(case=name):
                env = self._refresh_env(dict(additions, REAL_STATUS="1"))
                if os.path.exists(self.refresh_log):
                    os.unlink(self.refresh_log)
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.PAUSE, self._assert_no_launch_at_pause),
                    (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [self.LEGACY_PROPOSE, ["status"]])
                self._assert_final_eleven_route_table(out)
                self.assertNotIn("Type 'yes'", out)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_failed_final_status_is_explicitly_unavailable_instead_of_guessed_table(self):
        for failure, additions in (
            ("propose-error", {"REFRESH_RC": "2"}),
            ("propose-refused", {"REFRESH_RC": "4"}),
            ("malformed-proposal", {"REFRESH_ID": "invalid"}),
            ("apply-refused", {"APPLY_RC": "4"}),
        ):
            for unavailable in ("malformed-settings", "status-error"):
                with self.subTest(failure=failure, unavailable=unavailable):
                    self._native_status_settings(malformed=unavailable == "malformed-settings")
                    env = self._refresh_env(dict(
                        additions, REAL_STATUS="1", STATUS_RC="2" if unavailable == "status-error" else "0"))
                    if os.path.exists(self.refresh_log):
                        os.unlink(self.refresh_log)
                    actions = [(self.EMPTY_PROMPT, "p\n")]
                    if failure == "apply-refused":
                        actions.append((self.CONFIRM, "yes\n"))
                    actions += [
                        (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n")]
                    status, out = self._scripted_tty(env, actions)
                    self.assertEqual(status, 0, out)
                    self.assertEqual(self._calls()[-1], ["status"])
                    self.assertIn("Current effective routing is unavailable", out)
                    self.assertIn("no table is shown rather than a guessed one", out)
                    self.assertNotIn("Current effective routing:", out)
                    self.assertFalse(os.path.exists(self.copilot_log))

    def test_missing_helper_is_visible_and_returns_to_empty_menu(self):
        status, out = self._scripted_tty(self._refresh_env({
            "COPILOT_MODEL_REFRESH_HELPER": os.path.join(self.home, "missing.py")}), [
            (self.EMPTY_PROMPT, "p\n"), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertIn("helper not found", out)
        self.assertEqual(self._calls(), [])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_empty_menu_n_still_launches_auto_balance_after_explicit_selection(self):
        status, out = self._scripted_tty(self._refresh_env({
            "FAKE_COPILOT_MODE": "new", "FAKE_SESSION_IDS": "empty-n-session"}), [
            (self.EMPTY_PROMPT, "n\n"), ("Session name (Enter for automatic):", "\n"),
            ("[K/r/d]:", "k\n"),
        ])
        self.assertEqual(status, 0, out)
        with open(self.copilot_log, encoding="utf-8") as handle:
            args = without_generated_usage_file(self, json.load(handle), self.home)
        self.assertEqual(args[:5], ["--model", "auto", "--auto-tier", "balance", "--session-id"])
        self.assertRegex(args[5], r"^[0-9a-f-]{36}$")
        self.assertEqual(self._calls(), [])

    def test_help_never_calls_refresh_or_copilot(self):
        result = run([COPILOT_S, "--help"], env=self._refresh_env(), stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Refresh subagent models", result.stdout)
        self.assertEqual(self._calls(), [])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_numbered_premium_requires_selection_and_final_exact_yes(self):
        selected_id = "fedcba9876543210"
        for confirm, command in (("yes\n", "apply"), ("YES\n", "discard"), ("\n", "discard")):
            with self.subTest(confirm=confirm):
                env = self._refresh_env({"REFRESH_ALTS": "1"})
                if os.path.exists(self.refresh_log):
                    os.unlink(self.refresh_log)
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "1\n"),
                    (self.CONFIRM, confirm), (self.PAUSE, self._assert_no_launch_at_pause),
                    (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [
                    self.LEGACY_PROPOSE, ["select", "--proposal-id", self.PROPOSAL_ID, "--choose", "1"],
                    [command, "--proposal-id", selected_id]])
                self.assertIn("+$2.00/1M, +20%", out)
                self.assertNotIn("PROPOSAL\t", out)
                self.assertNotIn("ALTERNATIVE\t", out)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_optional_only_decline_eof_or_invalid_number_discards_noop_without_confirmation(self):
        for selection in ("\n", "\x04", "999\n"):
            with self.subTest(selection=repr(selection)):
                env = self._refresh_env({"REFRESH_ALTS": "1", "REFRESH_RC": "3"})
                if os.path.exists(self.refresh_log):
                    os.unlink(self.refresh_log)
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, selection),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [
                    self.LEGACY_PROPOSE, ["discard", "--proposal-id", self.PROPOSAL_ID]])
                self.assertNotIn("Type 'yes' to apply", out)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_select_failure_or_bad_new_id_never_applies_and_shows_current_routing(self):
        for additions in ({"SELECT_RC": "4"}, {"SELECT_ID": "invalid"}):
            with self.subTest(additions=additions):
                env = self._refresh_env(dict(additions, REFRESH_ALTS="1"))
                if os.path.exists(self.refresh_log):
                    os.unlink(self.refresh_log)
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "1,2\n"),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [
                    self.LEGACY_PROPOSE, ["select", "--proposal-id", self.PROPOSAL_ID, "--choose", "1,2"],
                    ["discard", "--proposal-id", self.PROPOSAL_ID], ["status"]])
                self.assertNotIn("Type 'yes' to apply", out)
                self.assertFalse(os.path.exists(self.copilot_log))

    def test_proposal_table_first_accept_all_once_and_separate_final_yes_without_saved_record(self):
        self._native_status_settings()
        before = self._routing_snapshot()

        def checked_before_answer():
            self.assertEqual(self._routing_snapshot(), before)
            self.assertFalse(os.path.exists(self.copilot_log))
            return "y\n"

        def checked_before_final_yes():
            self.assertEqual(self._routing_snapshot(), before)
            self.assertEqual(self._calls(), [
                self.LEGACY_PROPOSE,
                ["review", "--proposal-id", self.PROPOSAL_ID, "--available-all"]])
            return "yes\n"

        env = self._review_env([
            self._review_reply(checks=("fixture-cheap",)),
            self._review_reply(self.REVIEW_ID),
        ])
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.AVAILABLE, checked_before_answer),
            (self.CONFIRM, checked_before_final_yes), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertLess(out.index("MAPPING TABLE:"), out.index(self.AVAILABLE))
        self.assertEqual(out.count(self.AVAILABLE), 1)
        self.assertNotIn("Which of them are NOT available?", out)
        self.assertNotIn("Enter all model", out)
        self.assertEqual(self._calls()[-1], ["apply", "--proposal-id", self.REVIEW_ID])
        self.assertFalse(any(c[0] == "record-verified" for c in self._calls()))
        for marker in ("REVIEW\t", "CHECK\t", "LEVEL\t", "SELECTED\t", "PROPOSAL\t"):
            self.assertNotIn(marker, out)

    def test_no_asks_only_unavailable_ids_reprompts_out_of_map_and_reproposes_new_ids(self):
        self._native_status_settings()
        before = self._routing_snapshot()
        env = self._review_env([
            self._review_reply(checks=("fixture-cheap", "fixture-other")),
            self._review_reply(self.REVIEW_ID, checks=("fixture-new",)),
            self._review_reply("2222222222222222"),
        ])
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.AVAILABLE, "n\n"),
            (self.UNAVAILABLE, "not-proposed\n"), (self.UNAVAILABLE, "bad/id\n"),
            (self.UNAVAILABLE, "FIXTURE-CHEAP,fixture-cheap\n"),
            (self.AVAILABLE, "y\n"), (self.CONFIRM, "no\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(out.count("Not among the proposed models listed above:"), 2)
        self.assertEqual(out.count("MAPPING TABLE:"), 3)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE,
            ["review", "--proposal-id", self.PROPOSAL_ID, "--unavailable", "fixture-cheap"],
            ["review", "--proposal-id", self.REVIEW_ID, "--available-all"],
            ["discard", "--proposal-id", "2222222222222222"]])
        self.assertEqual(self._routing_snapshot(), before)
        self.assertNotIn("Enter all model", out)

    def test_unavailable_enter_eof_three_invalid_lists_and_availability_eof_cancel(self):
        for answer, ids in (("n\n", ("\n",)), ("n\n", ("\x04",)),
                            ("n\n", ("other\n", "bad/id\n", "fixture-missing\n")),
                            ("\x04", ())):
            with self.subTest(answer=repr(answer), ids=ids):
                before = self._routing_snapshot()
                env = self._review_env([self._review_reply(checks=("fixture-cheap",))])
                actions = [(self.EMPTY_PROMPT, "p\n"), (self.AVAILABLE, answer)]
                actions += [(self.UNAVAILABLE, response) for response in ids]
                actions += [(self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n")]
                status, out = self._scripted_tty(env, actions)
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [
                    self.LEGACY_PROPOSE, ["discard", "--proposal-id", self.PROPOSAL_ID]])
                self.assertNotIn("Type 'yes'", out)
                self.assertEqual(self._routing_snapshot(), before)

    def test_exact_level_yes_no_unknown_enter_and_eof_do_not_infer_levels(self):
        for answer, level_answer in (("Y\n", "yes"), ("no\n", "no"), ("unknown\n", "no"),
                                     ("\n", "no"), ("\x04", None)):
            with self.subTest(answer=repr(answer)):
                before = self._routing_snapshot()
                env = self._review_env([
                    self._review_reply(levels=(("fixture-cheap", "xhigh"),)),
                    self._review_reply(self.REVIEW_ID),
                ])
                actions = [
                    (self.EMPTY_PROMPT, "p\n"),
                    ("Does /model offer reasoning level 'xhigh' for fixture-cheap?", answer)]
                if level_answer is not None:
                    actions.append((self.CONFIRM, "no\n"))
                actions += [(self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n")]
                status, out = self._scripted_tty(env, actions)
                self.assertEqual(status, 0, out)
                calls = [self.LEGACY_PROPOSE]
                if level_answer is not None:
                    calls += [["review", "--proposal-id", self.PROPOSAL_ID,
                               "--level", "fixture-cheap:xhigh=" + level_answer]]
                calls += [["discard", "--proposal-id",
                           self.REVIEW_ID if level_answer is not None else self.PROPOSAL_ID]]
                self.assertEqual(self._calls(), calls)
                self.assertNotIn(self.AVAILABLE, out)
                self.assertNotIn("Reasoning levels /model shows", out)
                self.assertEqual(self._routing_snapshot(), before)

    def test_rejected_model_skips_its_level_questions_and_exhaustion_never_reaches_apply(self):
        before = self._routing_snapshot()
        env = self._review_env([
            self._review_reply(checks=("fixture-cheap",),
                               levels=(("fixture-cheap", "high"),)),
            self._review_reply(None, rc=3),
        ])
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.AVAILABLE, "n\n"),
            (self.UNAVAILABLE, "fixture-cheap\n"), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE,
            ["review", "--proposal-id", self.PROPOSAL_ID, "--unavailable", "fixture-cheap"]])
        self.assertNotIn("Does /model offer reasoning level", out)
        self.assertNotIn("Type 'yes'", out)
        self.assertEqual(self._routing_snapshot(), before)

    def test_selected_premium_has_its_own_review_before_final_confirmation(self):
        env = self._review_env([
            self._review_reply(alternatives=(1,)),
            self._review_reply(self.REVIEW_ID, checks=("fixture-premium",), selected=1),
            self._review_reply("2222222222222222", selected=1),
        ])
        before = self._routing_snapshot()
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "1\n"),
            (self.AVAILABLE, "y\n"), (self.CONFIRM, "yes\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE, ["select", "--proposal-id", self.PROPOSAL_ID, "--choose", "1"],
            ["review", "--proposal-id", self.REVIEW_ID, "--available-all"],
            ["apply", "--proposal-id", "2222222222222222"]])
        self.assertIn("YOU selected", out)
        self.assertEqual(self._routing_snapshot(), before, "the scripted helper itself never writes routing")

    def test_strict_review_protocol_failure_on_propose_or_recompute_never_applies(self):
        proposal = "PROPOSAL\t" + self.PROPOSAL_ID
        paired = [proposal, "SELECTED\t0"]
        malformed = [
            [proposal],
            [proposal, "REVIEW\tcomplete"],  # missing SELECTED
            paired,  # missing REVIEW
            paired + ["REVIEW\tunknown"],
            paired + ["REVIEW\tcomplete\textra"],
            paired + ["REVIEW\tcomplete", "REVIEW\tcomplete"],
            paired + ["REVIEW\tpending"],
            paired + ["REVIEW\tcomplete", "CHECK\tfixture-cheap\ttester"],
            paired + ["REVIEW\tpending", "CHECK\tbad/id\ttester"],
            paired + ["REVIEW\tpending", "CHECK\tfixture-cheap\ttester\textra"],
            paired + ["REVIEW\tpending", "LEVEL\tfixture-cheap\tunknown"],
            paired + ["PROPOSAL\t" + self.REVIEW_ID, "REVIEW\tcomplete"],
            paired + ["REVIEW\tpending", "CHECK\tfixture-cheap\ttester", "CHECK\tfixture-cheap\ttester"],
            paired + ["REVIEW\tpending", "CHECK\tfixture-cheap\ttester", "CHECK\tfixture-cheap\tcoder"],
            paired + ["REVIEW\tpending", "LEVEL\tfixture-cheap\thigh", "LEVEL\tfixture-cheap\thigh"],
            paired + ["REVIEW\tcomplete", "SELECTED\t0"],
            paired + ["REVIEW\tcomplete", "SELECTED\t1"],
            paired + ["REVIEW\tcomplete",
                      "ALTERNATIVE\t1\ttester\tfixture-premium", "ALTERNATIVE\t1\tcoder\tfixture-other"],
        ]
        for recompute in (False, True):
            for lines in malformed:
                with self.subTest(recompute=recompute, lines=lines):
                    before = self._routing_snapshot()
                    steps = [self._review_reply(checks=("fixture-cheap",))] if recompute else []
                    steps.append({"lines": lines})
                    env = self._review_env(steps)
                    actions = [(self.EMPTY_PROMPT, "p\n")]
                    if recompute:
                        actions.append((self.AVAILABLE, "y\n"))
                    actions += [(self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n")]
                    status, out = self._scripted_tty(
                        env, actions, forbidden=(self.AVAILABLE, "Does /model offer reasoning level",
                                                 self.OPTIONS, self.CONFIRM))
                    self.assertEqual(status, 0, out)
                    self.assertIn("malformed review output", out)
                    self.assertFalse(any(c[0] == "apply" for c in self._calls()))
                    self.assertEqual(self._calls()[-1], ["status"])
                    self.assertNotIn("Type 'yes'", out)
                    self.assertEqual(self._routing_snapshot(), before)

    def test_protocol_failure_discards_latest_proposal_id_before_status(self):
        for recompute in (False, True):
            with self.subTest(recompute=recompute):
                current_id = self.REVIEW_ID if recompute else self.PROPOSAL_ID
                lines = ["PROPOSAL\t" + current_id, "REVIEW\tpending", "SELECTED\t0",
                         "CHECK\tfixture-cheap\ttester", "CHECK\tfixture-cheap\ttester"]
                steps = [self._review_reply(checks=("fixture-cheap",))] if recompute else []
                steps.append({"lines": lines})
                env = self._review_env(steps)
                before = self._routing_snapshot()
                actions = [(self.EMPTY_PROMPT, "p\n")]
                if recompute:
                    actions.append((self.AVAILABLE, "y\n"))
                actions += [(self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n")]
                status, out = self._scripted_tty(
                    env, actions, forbidden=(self.AVAILABLE, "Does /model offer reasoning level", self.CONFIRM))
                self.assertEqual(status, 0, out)
                self.assertIn("malformed review output", out)
                expected = [self.LEGACY_PROPOSE]
                if recompute:
                    expected += [["review", "--proposal-id", self.PROPOSAL_ID, "--available-all"]]
                expected += [["discard", "--proposal-id", current_id], ["status"]]
                self.assertEqual(self._calls(), expected)
                self.assertEqual(self._routing_snapshot(), before)

    def test_old_verify_marker_does_not_offer_full_inventory_recorder_in_p(self):
        env = self._refresh_env({"REFRESH_VERIFY": "1"})
        before = self._routing_snapshot()
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.CONFIRM, "no\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE, ["discard", "--proposal-id", self.PROPOSAL_ID]])
        self.assertNotIn("(Enter skips):", out)
        self.assertNotIn("VERIFY\t", out)
        self.assertEqual(self._routing_snapshot(), before)

    def test_review_failure_does_not_confirm_apply_and_returns_current_routing(self):
        for rc in (2, 4, 130):
            with self.subTest(rc=rc):
                env = self._review_env([
                    self._review_reply(checks=("fixture-cheap",)),
                    {"lines": ["fixture review refused"], "rc": rc},
                ])
                before = self._routing_snapshot()
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.AVAILABLE, "y\n"),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertFalse(any(c[0] == "apply" for c in self._calls()))
                self.assertEqual(self._calls()[-1], ["status"])
                self.assertNotIn("Type 'yes'", out)
                self.assertEqual(self._routing_snapshot(), before)


class TestBalancedRefreshMenuDetails(BaseHomeTestCase):
    """Preserved explicit option/details path under the legacy cost-led policy."""

    def test_details_d_and_D_keep_proposal_then_selection_and_exact_yes(self):
        env = self._refresh_env({"REFRESH_ALTS": "1", "REFRESH_RC": "3"})
        before = self._routing_snapshot()
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "d\n"),
            (self.OPTIONS, "D\n"), (self.OPTIONS, "1\n"),
            (self.CONFIRM, "yes\n"), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE,
            ["details", "--proposal-id", self.PROPOSAL_ID],
            ["details", "--proposal-id", self.PROPOSAL_ID],
            ["select", "--proposal-id", self.PROPOSAL_ID, "--choose", "1"],
            ["apply", "--proposal-id", "fedcba9876543210"],
        ])
        self.assertEqual(out.count("Details view: cached synthetic fixture"), 2)
        self.assertEqual(self._routing_snapshot(), before)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_details_repeat_budget_five_never_selects_or_applies_a_details_token(self):
        env = self._refresh_env({"REFRESH_ALTS": "1", "REFRESH_RC": "3"})
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), *[(self.OPTIONS, "d\n") for _ in range(6)],
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(sum(c[0] == "details" for c in self._calls()), 5)
        self.assertFalse(any(c[0] in ("select", "apply") for c in self._calls()))
        self.assertEqual(self._calls()[-1], ["discard", "--proposal-id", self.PROPOSAL_ID])

    def test_balanced_selection_precedes_only_selected_model_availability_and_level(self):
        second, third = "2222222222222222", "3333333333333333"
        env = self._review_env([
            self._review_reply(alternatives=(1,), rc=3),
            self._review_reply(second, checks=("gpt-6.2-sol",),
                               levels=(("gpt-6.2-sol", "xhigh"),), selected=1),
            self._review_reply(third, selected=1),
        ])
        before = self._routing_snapshot()
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "1\n"),
            (self.AVAILABLE, "y\n"),
            ("Does /model offer reasoning level 'xhigh' for gpt-6.2-sol? [y/N]", "y\n"),
            (self.CONFIRM, "yes\n"), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertLess(out.index(self.OPTIONS), out.index(self.AVAILABLE))
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE,
            ["select", "--proposal-id", self.PROPOSAL_ID, "--choose", "1"],
            ["review", "--proposal-id", second, "--available-all",
             "--level", "gpt-6.2-sol:xhigh=yes"],
            ["apply", "--proposal-id", third],
        ])
        self.assertEqual(self._routing_snapshot(), before)
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_rejected_selection_reoffers_new_numbers_without_automatic_replacement(self):
        second, third, fourth = "2222222222222222", "3333333333333333", "4444444444444444"
        env = self._review_env([
            self._review_reply(alternatives=(1,), rc=3),
            self._review_reply(second, checks=("gpt-6.2-sol",), selected=1),
            self._review_reply(third, alternatives=(2,), rc=3),
            self._review_reply(fourth, selected=1),
        ])
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "1\n"),
            (self.AVAILABLE, "n\n"), (self.UNAVAILABLE, "gpt-6.2-sol\n"),
            (self.OPTIONS, "2\n"), (self.CONFIRM, "no\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertIn("renumbered", out)
        self.assertEqual(self._calls(), [
            self.LEGACY_PROPOSE,
            ["select", "--proposal-id", self.PROPOSAL_ID, "--choose", "1"],
            ["review", "--proposal-id", second, "--unavailable", "gpt-6.2-sol"],
            ["select", "--proposal-id", third, "--choose", "2"],
            ["discard", "--proposal-id", fourth],
        ])
        self.assertFalse(os.path.exists(self.copilot_log))

    def test_policy_explicit_cost_led_forwarded_invalid_policy_never_calls_helper(self):
        env = self._refresh_env({"COPILOT_MODEL_REFRESH_POLICY": "cost-led", "REFRESH_RC": "3"})
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual(self._calls(), [["propose", "--review", "--cost-led"]])
        os.unlink(self.refresh_log)
        env["COPILOT_MODEL_REFRESH_POLICY"] = "invalid"
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertIn("must be 'balanced' or 'cost-led'", out)
        self.assertEqual(self._calls(), [])

    def test_terminal_forwarding_color_and_width_honors_no_color_and_dumb(self):
        render_log = os.path.join(self.home, "render.jsonl")
        for additions, color in (({"TERM": "xterm-256color"}, "always"),
                                 ({"TERM": "xterm-256color", "NO_COLOR": "1"}, "never"),
                                 ({"TERM": "dumb"}, "never")):
            with self.subTest(additions=additions):
                if os.path.exists(render_log):
                    os.unlink(render_log)
                env = self._refresh_env(dict(additions, REFRESH_RC="3", REFRESH_ALTS="1",
                                             REFRESH_RENDER_LOG=render_log))
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "d\n"),
                    (self.OPTIONS, "\n"), (self.PAUSE, self._assert_no_launch_at_pause),
                    (self.EMPTY_PROMPT, "q\n"),
                ], columns=80)
                self.assertEqual(status, 0, out)
                with open(render_log, encoding="utf-8") as f:
                    records = [json.loads(line) for line in f]
                self.assertEqual([r["color"] for r in records], [color] * 3)
                self.assertEqual([r["columns"] for r in records], ["80"] * 3)

    def sourceable(self):
        path = os.path.join(self.home, "sourceable-launcher")
        with open(COPILOT_S, encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(lines[-1].strip(), 'main "$@"')
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines[:-1])
        return path

    def test_nonterminal_forwarding_never_enables_color(self):
        result = run(["bash", "-c", 'source "$1"; model_refresh_terminal_setup; printf "COLOR=%s\\n" "$MR_COLOR"',
                      "_", self.sourceable()], env=self.env({"TERM": "xterm"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("COLOR=never", result.stdout)

    def _alternative_protocol(self, command, lines):
        env = self._review_env([{"lines": [
            *lines, "REVIEW\tcomplete", "SELECTED\t0", "PROPOSAL\t" + self.PROPOSAL_ID,
        ], "rc": 3}])
        result = run(["bash", "-c",
                      'source "$1"; rc=0; run_model_refresh_helper "$2" || rc=$?; '
                      'printf "HELPER_RC=%s\\nPROTOCOL=%s\\nALTERNATIVES=%s\\n" '
                      '"$rc" "$MR_PROTOCOL_OK" "${MR_ALTERNATIVES[*]}"',
                      "_", self.sourceable(), command], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("HELPER_RC=3", result.stdout)
        self.assertFalse(os.path.exists(self.copilot_log))
        return result.stdout

    def test_malformed_alternative_fields_fail_closed_in_shell_protocol(self):
        malformed = (
            "ALTERNATIVE\t1", "ALTERNATIVE\t1\ttester",
            "ALTERNATIVE\t1\tbad/id\tgpt-6.2-sol",
            "ALTERNATIVE\t1\ttester\tbad/model",
            "ALTERNATIVE\t1\ttester\tgpt-6.2-sol\textra",
            "ALTERNATIVE\t0\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t01\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t001\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t1000\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t-1\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t 1\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t\ttester\tgpt-6.2-sol",
            "ALTERNATIVE\t1\ttester,coder\tgpt-6.2-sol",
            "ALTERNATIVE\t1\ttester\tgpt-6.2-sol\t",
            "ALTERNATIVE\t1\ttester\t",
        )
        for command in ("propose", "select", "review"):
            for line in malformed:
                with self.subTest(command=command, line=line):
                    self.assertIn("PROTOCOL=false", self._alternative_protocol(command, [line]))

    def test_alternative_bounds_valid_route_and_model_pass_duplicate_numbers_refuse(self):
        valid = ["ALTERNATIVE\t1\treviewer.stronger\tgpt-6.1-terra",
                 "ALTERNATIVE\t999\tcoder\tgpt-6.2-sol"]
        for command in ("propose", "select", "review"):
            with self.subTest(command=command, case="valid bounds"):
                out = self._alternative_protocol(command, valid)
                self.assertIn("PROTOCOL=true", out)
                self.assertIn("ALTERNATIVES=1 999\n", out)
            for duplicate in (valid[0], "ALTERNATIVE\t1\ttester\tgpt-6.2-sol"):
                with self.subTest(command=command, duplicate=duplicate):
                    out = self._alternative_protocol(command, [valid[0], duplicate])
                    self.assertIn("PROTOCOL=false", out)

    def test_alignment_selection_checks_exact_level_and_still_needs_final_exact_yes(self):
        model = "gpt-6.1-sol"
        second, third = "2222222222222222", "3333333333333333"
        for confirm, command in (("yes\n", "apply"), ("YES\n", "discard")):
            with self.subTest(confirm=confirm):
                env = self._review_env([
                    {"lines": [
                        "Same model alignment: planner gpt-6.1-sol low/default -> medium/long_context; none selected",
                        "REVIEW\tcomplete", "SELECTED\t0",
                        "ALTERNATIVE\t1\tplanner\t" + model, "PROPOSAL\t" + self.PROPOSAL_ID,
                    ], "rc": 3},
                    {"lines": [
                        "Selected same model alignment only", "CHECK\t%s\tplanner" % model,
                        "LEVEL\t%s\tmedium" % model, "REVIEW\tpending", "SELECTED\t1",
                        "PROPOSAL\t" + second,
                    ]},
                    {"lines": [
                        "Revised planner: gpt-6.1-sol medium/long_context",
                        "REVIEW\tcomplete", "SELECTED\t1", "PROPOSAL\t" + third,
                    ]},
                ])
                before = self._routing_snapshot()

                def confirmed_only_after_checks():
                    self.assertEqual(self._routing_snapshot(), before)
                    self.assertFalse(any(c[0] == "apply" for c in self._calls()))
                    self.assertEqual(self._calls()[-1], [
                        "review", "--proposal-id", second, "--available-all",
                        "--level", model + ":medium=yes",
                    ])
                    return confirm

                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.OPTIONS, "1\n"),
                    (self.AVAILABLE, "y\n"),
                    ("Does /model offer reasoning level 'medium' for gpt-6.1-sol? [y/N]", "y\n"),
                    (self.CONFIRM, confirmed_only_after_checks),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls()[-1], [command, "--proposal-id", third])
                self.assertEqual(self._routing_snapshot(), before)
                self.assertIn("sites see an ordinary request from your IP address", out)
                self.assertNotIn("nothing about you is sent", out)
                self.assertFalse(os.path.exists(self.copilot_log))


# Copy fixture methods/attributes rather than inheriting test methods.
# This keeps the original menu suite a single execution per batch.
for _name in tuple(vars(TestModelRefreshMenu)):
    if not _name.startswith("test_") and _name not in ("__dict__", "__weakref__", "__module__", "__doc__"):
        if _name not in vars(TestBalancedRefreshMenuDetails):
            setattr(TestBalancedRefreshMenuDetails, _name, getattr(TestModelRefreshMenu, _name))


class TestDraftRefreshMenu(BaseHomeTestCase):
    """Balanced p state machine, strict PTY and fail-closed protocol checks."""

    REFRESH_POLICY = "balanced"
    TABLE = "q/Enter = cancel:"
    FINAL = "anything else cancels:"
    DRAFT_PROPOSE = ["propose", "--review", "--draft"]

    def reply(self, phase="choose", opened=11, accepted=0, proposal_id="0123456789abcdef",
              checks=(), levels=(), rc=0, extra=()):
        lines = ["DRAFT MAPPING: # Route | Current | Draft | Basis | Status",
                 "1 discovery | old-fixture | new-fixture | Savings (price only) | draft"]
        lines += ["CHECK\t%s\ttester" % m for m in checks]
        lines += ["LEVEL\t%s\t%s" % p for p in levels]
        if phase in ("verify", "final"):
            lines += ["REVIEW\t" + ("pending" if phase == "verify" else "complete"),
                      "SELECTED\t%d" % accepted]
        lines += ["DRAFT\t%s\t%d\t%d" % (phase, opened, accepted)]
        if proposal_id:
            lines += ["PROPOSAL\t" + proposal_id]
        lines += list(extra)
        return {"lines": lines, "rc": rc}

    def test_default_table_before_acceptance_then_checks_then_exact_yes(self):
        second, third = "2222222222222222", "3333333333333333"
        env = self._review_env([
            self.reply(), self.reply("verify", 0, 11, second, ("new-fixture",)),
            self.reply("final", 0, 11, third),
        ])
        env.pop("COPILOT_MODEL_REFRESH_POLICY")
        before = self._routing_snapshot()

        def no_early_apply():
            self.assertEqual(self._routing_snapshot(), before)
            self.assertFalse(any(c[0] == "apply" for c in self._calls()))
            return "yes\n"

        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.TABLE, "a\n"), (self.AVAILABLE, "y\n"),
            (self.FINAL, no_early_apply), (self.PAUSE, self._assert_no_launch_at_pause),
            (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertLess(out.index("# Route | Current | Draft"), out.index(self.TABLE))
        self.assertLess(out.index(self.TABLE), out.index(self.AVAILABLE))
        self.assertLess(out.index(self.AVAILABLE), out.index(self.FINAL))
        self.assertEqual(self._calls(), [
            self.DRAFT_PROPOSE, ["draft", "--proposal-id", self.PROPOSAL_ID, "--do", "a"],
            ["review", "--proposal-id", second, "--available-all"],
            ["apply", "--proposal-id", third],
        ])
        for marker in ("DRAFT\t", "CHECK\t", "REVIEW\t", "SELECTED\t", "PROPOSAL\t"):
            self.assertNotIn(marker, out)

    def test_partial_accept_final_edit_keep_subset_and_reaccept(self):
        ids = ["%016x" % i for i in range(2, 6)]
        env = self._review_env([
            self.reply(), self.reply("final", 0, 2, ids[0]),
            self.reply("choose", 0, 2, ids[1]), self.reply("choose", 0, 1, ids[2]),
            self.reply("final", 0, 1, ids[3]),
        ])
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.TABLE, "a 1,3\n"), (self.FINAL, "e\n"),
            (self.TABLE, "k 1\n"), (self.TABLE, "a\n"), (self.FINAL, "yes\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual([c[-1] for c in self._calls() if c[0] == "draft"], ["a 1,3", "e", "k 1", "a"])
        self.assertEqual(self._calls()[-1], ["apply", "--proposal-id", ids[3]])
        self.assertEqual(sum(c[0] == "propose" for c in self._calls()), 1)

    def test_reproposal_repeat_new_subset_inspection_invalid_command_and_cached_details(self):
        ids = ["%016x" % i for i in range(2, 7)]
        steps = [self.reply()] + [self.reply(proposal_id=i) for i in ids]
        env = self._review_env(steps)
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.TABLE, "d\n"), (self.TABLE, "r 1,3\n"),
            (self.TABLE, "r\n"), (self.TABLE, "r 2\n"), (self.TABLE, "o 2\n"),
            (self.TABLE, "o 2.1\n"), (self.TABLE, "not-a-command\n"), (self.TABLE, "q\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertEqual([c[-1] for c in self._calls() if c[0] == "draft"],
                         ["r 1,3", "r", "r 2", "o 2", "o 2.1"])
        self.assertEqual(self._calls()[1], ["details", "--proposal-id", self.PROPOSAL_ID])
        self.assertEqual(self._calls()[-1], ["discard", "--proposal-id", ids[-1]])
        self.assertIn("Not a table command", out)
        self.assertFalse(any(c[0] in ("apply", "select", "record-verified") for c in self._calls()))

    def test_rejected_shared_model_skips_level_then_returns_to_reaccept_replacement(self):
        ids = ["%016x" % i for i in range(2, 6)]
        env = self._review_env([
            self.reply(), self.reply("verify", 0, 11, ids[0], ("new-fixture",),
                                    (("new-fixture", "high"),)),
            self.reply("choose", 2, 9, ids[1]),
            self.reply("verify", 0, 11, ids[2], ("replacement-fixture",)),
            self.reply("final", 0, 11, ids[3]),
        ])
        status, out = self._scripted_tty(env, [
            (self.EMPTY_PROMPT, "p\n"), (self.TABLE, "a\n"), (self.AVAILABLE, "n\n"),
            (self.UNAVAILABLE, "new-fixture\n"), (self.TABLE, "a 1,3\n"),
            (self.AVAILABLE, "y\n"), (self.FINAL, "yes\n"),
            (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
        ])
        self.assertEqual(status, 0, out)
        self.assertNotIn("Does /model offer reasoning level 'high'", out)
        self.assertEqual(self._calls()[2], ["review", "--proposal-id", ids[0], "--unavailable", "new-fixture"])
        self.assertEqual(self._calls()[3], ["draft", "--proposal-id", ids[1], "--do", "a 1,3"])
        self.assertEqual(self._calls()[-1], ["apply", "--proposal-id", ids[3]])

    def test_choose_cancel_enter_eof_and_final_nonexact_yes_never_apply(self):
        for phase, answer in (("choose", "\n"), ("choose", "q\n"), ("choose", "\x04"),
                              ("final", "\n"), ("final", "\x04"), ("final", "y\n"),
                              ("final", "YES\n"), ("final", " yes\n"), ("final", "yes \n")):
            with self.subTest(phase=phase, answer=repr(answer)):
                env = self._review_env([self.reply(phase, 11 if phase == "choose" else 0,
                                                   0 if phase == "choose" else 1)])
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.TABLE if phase == "choose" else self.FINAL, answer),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertEqual(self._calls(), [
                    self.DRAFT_PROPOSE, ["discard", "--proposal-id", self.PROPOSAL_ID]])

    def protocol(self, lines):
        env = self._review_env([{"lines": lines}])
        result = run(["bash", "-c",
                      'source "$1"; run_model_refresh_helper propose; printf "PROTOCOL=%s\\n" "$MR_PROTOCOL_OK"',
                      "_", self.sourceable()], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_valid_draft_protocol_phases_including_zero_change_sync_final(self):
        for step in (self.reply(), self.reply("choose", 0, 0),
                     self.reply("choose", 1, 10), self.reply("choose", 0, 11),
                     self.reply("verify", 0, 1, checks=("new-fixture",)),
                     self.reply("verify", 0, 11, checks=("new-fixture",)),
                     self.reply("final", 0, 1), self.reply("final", 0, 0),
                     self.reply("final", 0, 11),
                     self.reply("none", 0, 0, None, rc=3)):
            with self.subTest(lines=step["lines"]):
                self.assertIn("PROTOCOL=true", self.protocol(step["lines"]))

    def test_malformed_draft_protocol_is_rejected(self):
        base = self.reply()["lines"]
        cases = [
            ["DRAFT\tchoose\t11\t0", "DRAFT\tchoose\t11\t0", "PROPOSAL\t" + self.PROPOSAL_ID],
            ["DRAFT\tunknown\t0\t0", "PROPOSAL\t" + self.PROPOSAL_ID],
            ["DRAFT\tchoose\t0", "PROPOSAL\t" + self.PROPOSAL_ID],
            ["DRAFT\tchoose\t-1\t0", "PROPOSAL\t" + self.PROPOSAL_ID],
            ["DRAFT\tchoose\t1\t0\textra", "PROPOSAL\t" + self.PROPOSAL_ID],
            self.reply(extra=("REVIEW\tcomplete", "SELECTED\t0"))["lines"],
            self.reply(extra=("VERIFY\tneeded",))["lines"],
            self.reply(extra=("ALTERNATIVE\t1\ttester\tnew-fixture",))["lines"],
            self.reply("verify", 1, 1, checks=("new-fixture",))["lines"],
            self.reply("verify", 0, 1)["lines"],
            self.reply("final", 0, 1, checks=("new-fixture",))["lines"],
            self.reply("none", 0, 0)["lines"],
            self.reply("none", 1, 0, None)["lines"],
            self.reply("none", 0, 0, None, extra=("REVIEW\tcomplete", "SELECTED\t0"))["lines"],
            self.reply("verify", 0, 1, None, checks=("new-fixture",))["lines"],
            [line.replace("SELECTED\t1", "SELECTED\t0")
             for line in self.reply("verify", 0, 1, checks=("new-fixture",))["lines"]],
            [line.replace("SELECTED\t1", "SELECTED\t0")
             for line in self.reply("final", 0, 1)["lines"]],
            [line for line in self.reply("final", 0, 1)["lines"]
             if not line.startswith(("REVIEW\t", "SELECTED\t"))],
            [line for line in base if not line.startswith("PROPOSAL\t")],
        ]
        for lines in cases:
            with self.subTest(lines=lines):
                self.assertIn("PROTOCOL=false", self.protocol(lines))

    def test_impossible_open_accepted_counts_fail_closed(self):
        cases = [
            self.reply("choose", 12, 0), self.reply("choose", 1, 11),
            self.reply("choose", 0, 12), self.reply("none", 0, 1, None),
            self.reply("verify", 0, 0, checks=("new-fixture",)),
            self.reply("final", 0, 12),
        ]
        for step in cases:
            with self.subTest(lines=step["lines"]):
                self.assertIn("PROTOCOL=false", self.protocol(step["lines"]))

    def test_bad_protocol_or_unsafe_id_on_recompute_never_asks_or_applies(self):
        for bad in (self.reply(extra=("VERIFY\tneeded",)),
                    self.reply(proposal_id="../../unsafe"),
                    self.reply("final", 1, 1)):
            with self.subTest(bad=bad):
                env = self._review_env([self.reply(), bad])
                status, out = self._scripted_tty(env, [
                    (self.EMPTY_PROMPT, "p\n"), (self.TABLE, "a\n"),
                    (self.PAUSE, self._assert_no_launch_at_pause), (self.EMPTY_PROMPT, "q\n"),
                ])
                self.assertEqual(status, 0, out)
                self.assertNotIn("Type 'yes'", out)
                self.assertFalse(any(c[0] == "apply" for c in self._calls()))
                self.assertEqual(self._calls()[-1], ["status"])


for _name in tuple(vars(TestModelRefreshMenu)):
    if not _name.startswith("test_") and _name not in ("__dict__", "__weakref__", "__module__", "__doc__"):
        if _name not in vars(TestDraftRefreshMenu):
            setattr(TestDraftRefreshMenu, _name, getattr(TestModelRefreshMenu, _name))
TestDraftRefreshMenu.sourceable = TestBalancedRefreshMenuDetails.sourceable


class TestModelRefreshDistribution(BaseHomeTestCase):
    physical_home = True

    def test_new_library_install_copy_symlink_custom_prefix_and_uninstall_preserve_state(self):
        state = os.path.join(self.home, ".copilot", "model-refresh")
        os.makedirs(state)
        sentinels = {}
        for name in ("benchmark-evidence.json", "state.json", "user-config.json"):
            path = os.path.join(state, name)
            sentinels[path] = b'{"fixture":"preserve user data"}\n'
            with open(path, "wb") as f:
                f.write(sentinels[path])
        module = os.path.join(REPO_ROOT, "bin", "copilot_model_benchmarks.py")
        for copy_mode, custom in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(copy=copy_mode, custom=custom):
                prefix = os.path.join(self.home, "custom", "tools") if custom else os.path.join(
                    self.home, ".local", "bin")
                arguments = (["--copy"] if copy_mode else []) + (["--prefix", prefix] if custom else [])
                installed = run([INSTALL_SH, *arguments], env=self.env())
                self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
                library = os.path.join(prefix, "copilot_model_benchmarks.py")
                self.assertTrue(os.path.exists(library))
                self.assertEqual(os.path.islink(library), not copy_mode)
                with open(library, "rb") as f, open(module, "rb") as original:
                    self.assertEqual(f.read(), original.read())
                manifest = os.path.join(self.home, ".copilot-cli-toolkit", "install-manifest.txt")
                with open(manifest, encoding="utf-8") as f:
                    self.assertIn(library, f.read().splitlines())
                code = (
                    "import importlib.util,sys; "
                    "s=importlib.util.spec_from_file_location('fixture_refresh',sys.argv[1]); "
                    "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                    "b,e=m.load_benchmark_module(); assert b is not None,e; "
                    "assert len(b.PAIRS)==4; print(b.__file__)"
                )
                smoke = run([sys.executable, "-c", code,
                             os.path.join(prefix, "copilot-model-refresh.py")], env=self.env())
                self.assertEqual(smoke.returncode, 0, smoke.stdout + smoke.stderr)
                self.assertEqual(os.path.realpath(smoke.stdout.strip()),
                                 os.path.realpath(library if copy_mode else module))
                removed = run([UNINSTALL_SH], env=self.env())
                self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
                self.assertFalse(os.path.lexists(library))
                for path, data in sentinels.items():
                    with open(path, "rb") as f:
                        self.assertEqual(f.read(), data)


class TestRegistryLockSafety(BaseHomeTestCase):
    def setUp(self):
        super().setUp()
        self.registry = os.path.join(self.home, ".copilot-sessions")
        self.original = "lock-fixture|Original alias|timestamp|/worktree\n"
        with open(self.registry, "w", encoding="utf-8") as handle:
            handle.write(self.original)
        self.sourceable = os.path.join(self.home, "launcher-sourceable")
        with open(COPILOT_S, encoding="utf-8") as handle:
            lines = handle.readlines()
        self.assertEqual(lines[-1].strip(), 'main "$@"')
        with open(self.sourceable, "w", encoding="utf-8") as handle:
            handle.writelines(lines[:-1])

    def _save(self, extra_env=None, session_id="lock-fixture"):
        environment = {
            "PATH": os.path.dirname(sys.executable) + ":/usr/bin:/bin",
        }
        environment.update(extra_env or {})
        return run(
            ["bash", "-c",
             'source "$1"; save_session "$2" "Changed alias" "timestamp" "/worktree" true',
             "_", self.sourceable, session_id],
            env=self.env(environment), timeout=15,
        )

    def test_save_appends_distinct_row_without_losing_existing_bytes(self):
        index = Path(self.registry)
        existing = self.original.encode() + b"\nother-id|Alias with spaces  |old-stamp|/other"
        appended = b"new-row-fixture|Changed alias|timestamp|/worktree\n"
        for label, original, separator in (
            ("unterminated", existing, b"\n"),
            ("terminated", existing + b"\n", b""),
            ("empty", b"", b""),
        ):
            with self.subTest(index=label):
                index.write_bytes(original)
                result = self._save(session_id="new-row-fixture")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(index.read_bytes(), original + separator + appended)

    def test_save_refuses_to_rewrite_ambiguous_pipe_fields(self):
        index = Path(self.registry)
        original = b"lock-fixture|Original|alias|timestamp|/worktree"
        index.write_bytes(original)

        result = self._save()

        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(index.read_bytes(), original)

    def test_busy_registry_lock_never_allows_an_unlocked_rewrite(self):
        os.mkdir(self.registry + ".lock")
        result = self._save()
        self.assertNotEqual(result.returncode, 0, result.stderr)
        with open(self.registry, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), self.original, result.stderr)
        self.assertTrue(os.path.isdir(self.registry + ".lock"))

    def test_real_held_flock_blocks_mutation_then_release_allows_save(self):
        lock_path = self.registry + ".lock"
        with open(lock_path, "a", encoding="utf-8") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            inode = os.stat(lock_path).st_ino
            result = self._save()  # Real production ten-second lock timeout.
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertIn("busy", result.stderr)
            self.assertIn("left unchanged", result.stderr)
            with open(self.registry, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), self.original)
            self.assertEqual(os.stat(lock_path).st_ino, inode)
            with open(lock_path, "a", encoding="utf-8") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = self._save()
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self.registry, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), self.original.replace("Original alias", "Changed alias"))
        self.assertEqual(os.stat(lock_path).st_ino, inode, "lock file must persist")

    def test_launcher_inherited_flock_is_held_during_actual_registry_rewrite(self):
        fake_bin = os.path.join(self.home, "fake-bin")
        os.mkdir(fake_bin)
        probe = os.path.join(fake_bin, "mv")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write(
                "#!%s\n"
                "import fcntl, os, sys\n"
                "with open(os.path.join(os.environ['HOME'], '.copilot-sessions.lock'), 'a') as lock:\n"
                "    try:\n"
                "        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    except BlockingIOError:\n"
                "        pass\n"
                "    else:\n"
                "        sys.exit('launcher lock was released before rewrite')\n"
                "os.execv('/bin/mv', ['/bin/mv', *sys.argv[1:]])\n" % sys.executable
            )
        os.chmod(probe, 0o755)
        result = self._save({
            "PATH": fake_bin + ":" + os.path.dirname(sys.executable) + ":/usr/bin:/bin",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self.registry, encoding="utf-8") as handle:
            self.assertIn("Changed alias", handle.read())
        with open(self.registry + ".lock", "a", encoding="utf-8") as contender:
            fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _assert_failed_save_preserves_original_and_cleans_only_own_temp(self, command):
        fake_bin = os.path.join(self.home, "failing-bin")
        os.mkdir(fake_bin)
        log_path = os.path.join(self.home, "failed-command.json")
        fake_command = os.path.join(fake_bin, command)
        with open(fake_command, "w", encoding="utf-8") as handle:
            handle.write(
                "#!%s\n"
                "import json, os, sys\n"
                "with open(os.environ['FAIL_COMMAND_LOG'], 'w') as log:\n"
                "    json.dump(sys.argv[1:], log)\n"
                "print('fixture command failure', file=sys.stderr)\n"
                "sys.exit(42)\n" % sys.executable
            )
        os.chmod(fake_command, 0o755)
        sentinel = self.registry + ".unrelated"
        with open(sentinel, "wb") as handle:
            handle.write(b"not this transaction's temp")
        with open(self.registry + ".lock", "a", encoding="utf-8"):
            pass
        original_inode = os.stat(self.registry).st_ino
        expected_paths = {name for name in os.listdir(self.home) if name.startswith(".copilot-sessions.")}
        for session_id in ("lock-fixture", "new-row-fixture"):
            with self.subTest(command=command, session_id=session_id):
                result = self._save({
                    "PATH": fake_bin + ":" + os.path.dirname(sys.executable) + ":/usr/bin:/bin",
                    "FAIL_COMMAND_LOG": log_path,
                }, session_id=session_id)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn("fixture command failure", result.stderr)
                with open(self.registry, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), self.original)
                self.assertEqual(os.stat(self.registry).st_ino, original_inode)
                self.assertEqual(
                    {name for name in os.listdir(self.home) if name.startswith(".copilot-sessions.")},
                    expected_paths, "only this transaction's temp may be cleaned",
                )
                with open(sentinel, "rb") as handle:
                    self.assertEqual(handle.read(), b"not this transaction's temp")
                with open(log_path, encoding="utf-8") as handle:
                    arguments = json.load(handle)
                if command == "mktemp":
                    self.assertEqual(arguments, [self.registry + ".XXXXXX"])
                else:
                    self.assertEqual(arguments[0], "-f")
                    self.assertEqual(arguments[-1], self.registry)
                    temporary = arguments[1]
                    self.assertEqual(os.path.dirname(temporary), self.home)
                    self.assertTrue(temporary.startswith(self.registry + "."))
                    self.assertFalse(os.path.lexists(temporary))
                with open(self.registry + ".lock", "a", encoding="utf-8") as contender:
                    fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_mktemp_failure_preserves_old_and_new_row_transactions(self):
        self._assert_failed_save_preserves_original_and_cleans_only_own_temp("mktemp")

    def test_mv_failure_preserves_old_and_new_row_transactions_and_removes_temp(self):
        self._assert_failed_save_preserves_original_and_cleans_only_own_temp("mv")


class TestNormalizeAndValidateTaskFastPathStderr(BaseHomeTestCase):
    """normalize_and_validate_task()'s KEY-123 fast path pipes through
    `xargs` purely to trim whitespace. Malformed input (e.g. containing an
    unbalanced quote) makes `xargs` print its own "unterminated quote"
    diagnostic to stderr; that diagnostic is never an intended validation
    message for the caller (the real validation message is the caller's
    own "Invalid task ID/name ..." echo) and must not leak.

    This sources a trimmed copy of bin/copilot-s (everything up to but not
    including the trailing unconditional `main "$@"` call) so the function
    can be exercised directly without running the whole session manager.
    """

    def setUp(self):
        super().setUp()
        with open(COPILOT_S, encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(lines[-1].strip(), 'main "$@"', "unexpected trailing line in bin/copilot-s")
        self.sourceable = os.path.join(self.home, "copilot-s.sourceable")
        with open(self.sourceable, "w", encoding="utf-8") as f:
            f.writelines(lines[:-1])

    def _call(self, raw_input):
        # Invoke the function the same way real call sites do
        # (`if normalized=$(normalize_and_validate_task "$input"); then`),
        # so `set -e` in the sourced script behaves exactly as it does in
        # production instead of aborting on the first internal failure.
        script = (
            f'source "{self.sourceable}"; '
            'if out=$(normalize_and_validate_task "$1"); then '
            "  echo \"OK:$out\"; "
            "else "
            "  echo \"FAIL:$?\"; "
            "fi"
        )
        return subprocess.run(
            ["bash", "-c", script, "_", raw_input],
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_unbalanced_quote_input_never_leaks_xargs_diagnostic(self):
        result = self._call("O'Brien task")
        self.assertNotIn("xargs", result.stderr)
        self.assertNotIn("unterminated quote", result.stderr)

    def test_valid_key_still_accepted_with_clean_stderr(self):
        result = self._call("abc-123")
        self.assertEqual(result.stdout.strip(), "OK:ABC-123")
        self.assertEqual(result.stderr.strip(), "")

    def test_another_unbalanced_quote_variant_stays_clean(self):
        result = self._call('task "unterminated')
        self.assertNotIn("xargs", result.stderr)
        self.assertNotIn("unterminated quote", result.stderr)


if __name__ == "__main__":
    unittest.main()
