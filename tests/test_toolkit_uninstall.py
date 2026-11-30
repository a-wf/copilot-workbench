"""Uninstallation, recovery and upgrade guards using only owned scratch paths."""
import contextlib
import copy
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from test_copilot_report_cleanup import tree_snapshot


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
STAMP = "20261130-010203"


class FixtureCrash(BaseException):
    """Interrupt the engine between durable journal updates."""


class TestToolkitUninstall(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="toolkit-uninstall-test-")
        self.addCleanup(scratch.cleanup)
        self.default_home = Path(scratch.name)
        self.home = self.default_home.resolve()
        self.env = {
            "HOME": str(self.home),
            "TMPDIR": str(self.home),
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
            "LC_ALL": "C",
            "COPILOT_TASK_REPORT_PRICING_FETCH": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.state = self.home / ".copilot-cli-toolkit"
        self.state.mkdir(mode=0o700)
        self.manifest = self.state / "install-manifest.txt"
        self.index = self.state / "backup-manifest.txt"
        self.backups = self.state / "backups"
        self.journal = self.state / "uninstall-journal.json"
        self.lock = self.state / ".uninstall.lock"
        self.prefix = self.home / "custom prefix/bin"
        self.prefix.mkdir(parents=True)
        spec = importlib.util.spec_from_file_location("uninstall_under_test", SCRIPTS / "toolkit_uninstall.py")
        self.engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.engine)

    @staticmethod
    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def install_manifest(self, *paths):
        self.manifest.write_text("".join(str(path) + "\n" for path in paths))

    def install_copy(self, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "bin" / destination.name, destination)
        return destination

    def backup(self, destination, *, content=b"original data", target=None, exists=True):
        path = self.backups / STAMP / str(destination).lstrip("/")
        if exists:
            path.parent.mkdir(parents=True, exist_ok=True)
            if target is not None:
                path.symlink_to(target)
            else:
                self.write(path, content).chmod(0o751)
                ns = 1780000000123456789
                os.utime(path, ns=(ns, ns))
        with self.index.open("a") as out:
            out.write(f"{STAMP}|{destination}|{path}\n")
        return path

    def shell(self, tool, *args, expected=0):
        result = subprocess.run(["/bin/bash", str(SCRIPTS / tool), *map(str, args)],
                                cwd=self.home, env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def uninstall(self, *args, expected=0):
        return self.shell("uninstall.sh", *args, expected=expected)

    def run_engine(self, *args, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        umask = os.umask(0o077)
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = self.engine.main(["--repo-root", str(ROOT), *args])
        finally:
            os.umask(umask)
        log = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(result, expected, log)
        return log

    def journal_data(self):
        self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)
        return json.loads(self.journal.read_bytes())

    def assert_no_private_leftovers(self, folder=None):
        for pattern in (".copilot-cli-toolkit-remove-*", ".copilot-cli-toolkit-restore-*"):
            self.assertEqual(list((folder or self.prefix).glob(pattern)), [])
        self.assertFalse(os.path.lexists(self.home / ".Trash"))

    def test_real_install_records_backup_and_uninstall_restores_it(self):
        dest = self.write(self.prefix / "copilot-s", b"pre-install file")
        dest.chmod(0o751)
        before = tree_snapshot(self.home)
        self.shell("install.sh", "--prefix", self.prefix, "--dry-run")
        self.assertEqual(tree_snapshot(self.home), before)
        self.assertFalse(os.path.lexists(self.lock))
        self.shell("install.sh", "--prefix", self.prefix)
        lock_stat = self.lock.lstat()
        self.assertTrue(stat.S_ISREG(lock_stat.st_mode))
        self.assertEqual(lock_stat.st_nlink, 1)
        self.assertEqual(os.readlink(dest), str(ROOT / "bin/copilot-s"))
        row, = [line for line in self.index.read_text().splitlines() if f"|{dest}|" in line]
        saved = Path(row.split("|", 2)[2])
        self.assertEqual(saved.read_bytes(), b"pre-install file")
        saved_before, index_before = tree_snapshot(saved), tree_snapshot(self.index)

        self.uninstall("--restore-backups")
        self.assertFalse(dest.is_symlink())
        self.assertEqual(dest.read_bytes(), b"pre-install file")
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o751)
        self.assertFalse((self.prefix / "copilot-session-report.py").exists())
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.journal.exists())
        self.assertEqual(tree_snapshot(dest), saved_before)
        self.assertFalse(os.path.lexists(saved))
        self.assertEqual(tree_snapshot(self.index), index_before)
        self.assertEqual(self.lock.lstat().st_ino, lock_stat.st_ino)

    def test_reinstall_switches_symlink_and_copy_without_new_backups_or_manifest_duplicates(self):
        checkout = self.home / "fixture-checkout"
        for directory in ("agents", "bin", "config", "instructions", "scripts"):
            shutil.copytree(ROOT / directory, checkout / directory,
                            ignore=shutil.ignore_patterns("__pycache__"))
        source = checkout / "bin/copilot-s"
        expected = source.read_bytes()
        checkout_before = tree_snapshot(checkout)
        dest = self.write(self.prefix / "copilot-s", b"pre-install file")
        # A bad mode switch may follow a destination link back to its source;
        # exercise it with a private checkout and verify it after every step.
        with mock.patch(f"{__name__}.SCRIPTS", checkout / "scripts"):
            for copy_mode in (False, False, True, True, False):
                args = ("--copy",) if copy_mode else ()
                previous = dest.lstat()
                was_installed = self.index.exists()
                already_correct = was_installed and dest.is_symlink() == (not copy_mode)
                self.shell("install.sh", "--prefix", self.prefix, *args)
                self.assertEqual(dest.is_symlink(), not copy_mode)
                self.assertEqual(dest.read_bytes(), expected)
                if already_correct:
                    self.assertEqual(dest.lstat().st_ino, previous.st_ino)
                entries = self.manifest.read_text().splitlines()
                self.assertEqual(entries.count(str(dest)), 1)
                self.assertEqual(len(entries), len(set(entries)))
                row, = self.index.read_text().splitlines()
                self.assertEqual(Path(row.split("|", 2)[2]).read_bytes(), b"pre-install file")
                self.assertEqual(tree_snapshot(checkout), checkout_before)
            self.uninstall("--restore-backups")
        self.assertEqual(tree_snapshot(checkout), checkout_before)
        self.assertEqual(dest.read_bytes(), b"pre-install file")
        self.assertFalse(self.manifest.exists())
        self.assert_no_private_leftovers()

    def test_restore_with_prefix_on_another_filesystem_when_available(self):
        # A separate writable temp mount is optional; do not mount anything
        # or write to an unrelated volume just to obtain a second device.
        candidates = [Path("/dev/shm"), Path("/private/tmp")]
        temp_root = next((p for p in candidates
                          if p.is_dir() and os.access(p, os.W_OK | os.X_OK)
                          and p.stat().st_dev != self.home.stat().st_dev), None)
        if temp_root is None:
            self.skipTest("no second writable temporary filesystem")
        with tempfile.TemporaryDirectory(prefix="toolkit-cross-device-", dir=temp_root) as tmp:
            prefix = Path(tmp).resolve()
            dest = self.write(prefix / "copilot-s", b"original cross-device payload")
            self.assertNotEqual(prefix.stat().st_dev, self.home.stat().st_dev)
            self.shell("install.sh", "--prefix", prefix, "--copy")
            self.assertEqual(dest.read_bytes(), (ROOT / "bin/copilot-s").read_bytes())
            before = tree_snapshot(self.backups)
            log = self.uninstall("--restore-backups")
            self.assertIn("another filesystem", log)
            self.assertIn("restore it by hand", log)
            self.assertFalse(os.path.lexists(dest))
            self.assertEqual(tree_snapshot(self.backups), before)
            self.assertFalse(self.journal.exists())
            self.assert_no_private_leftovers(prefix)

    def test_restore_rename_exdev_keeps_backup_for_manual_recovery(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        backup = self.backup(dest)
        self.install_manifest(dest)
        before = tree_snapshot(backup), tree_snapshot(self.index)
        real_rename = self.engine.rename_noreplace

        def cross_device(src_fd, src, dst_fd, dst):
            if dst == dest.name:
                raise OSError(errno.EXDEV, "fixture cross-device move")
            return real_rename(src_fd, src, dst_fd, dst)

        with mock.patch.object(self.engine, "rename_noreplace", side_effect=cross_device):
            log = self.run_engine("--restore-backups")
        self.assertIn("another filesystem", log)
        self.assertIn("restore it by hand", log)
        self.assertFalse(os.path.lexists(dest))
        self.assertEqual((tree_snapshot(backup), tree_snapshot(self.index)), before)
        self.assertFalse(self.journal.exists())

    def test_same_second_backups_for_the_same_path_do_not_collide(self):
        shim = self.write(self.home / "fake-bin/date",
                          f"#!/bin/sh\nprintf '%s\\n' '{STAMP}'\n".encode())
        shim.chmod(0o700)
        dest = self.write(self.prefix / "copilot-s", b"first original")
        with mock.patch.dict(self.env, PATH=str(shim.parent) + os.pathsep + self.env["PATH"]):
            self.shell("install.sh", "--prefix", self.prefix)
            first = self.index.read_text().splitlines()[0]
            first_file = Path(first.split("|", 2)[2])
            first_before = tree_snapshot(first_file)
            # Retire the managed install, then install over a new user file,
            # preserving the existing backup index and first payload.
            self.uninstall()
            self.write(dest, b"second original")
            self.shell("install.sh", "--prefix", self.prefix, "--copy")
            old, new = self.index.read_text().splitlines()
            self.assertEqual(old, first)
            tag, named, path = new.split("|", 2)
            second = Path(path)
            self.assertEqual(named, str(dest))
            self.assertTrue(tag.startswith(STAMP + "-"))
            self.assertNotEqual(second, first_file)
            self.assertEqual(tree_snapshot(first_file), first_before)
            self.assertEqual(second.read_bytes(), b"second original")
            self.uninstall("--restore-backups")
            self.assertEqual(dest.read_bytes(), b"second original")
            self.assertFalse(os.path.lexists(second))
            self.assertEqual(tree_snapshot(first_file), first_before)

    def test_interrupted_install_copy_preserves_pending_destination_on_retry(self):
        # Inject at the real destination open/write, in the short-lived
        # installer Python helper only; journal writes go through normally.
        hook = self.write(self.home / "python-fixture/sitecustomize.py", b"""
import errno
import os
import sys

if len(sys.argv) > 4 and sys.argv[1] == "place" and sys.argv[4] == os.environ["TEST_COPY_DEST"]:
    real_open, real_write = os.open, os.write
    phase = os.environ["TEST_COPY_PHASE"]
    captured = set()

    def fixture_open(path, flags, *args, **kwargs):
        if path != os.environ["TEST_COPY_DEST"] or not flags & os.O_EXCL:
            return real_open(path, flags, *args, **kwargs)
        if phase == "before create":
            os._exit(91)
        if phase == "destination appears":
            os.symlink("user-link-after-precheck", path)
        fd = real_open(path, flags, *args, **kwargs)
        if phase == "before identity":
            os._exit(92)
        captured.add(fd)
        return fd

    def fixture_write(fd, data):
        if fd in captured:
            real_write(fd, data[:7])
            raise OSError(errno.ENOSPC, "fixture placement write failed")
        return real_write(fd, data)

    os.open, os.write = fixture_open, fixture_write
""")
        for scenario, phase, config in (
            ("preexisting", "before create", False),
            ("unrecorded inode", "before identity", False),
            ("partial copy", "write failure", False),
            ("replaced inode", "write failure", False),
            ("copy-once config", "write failure", True),
            ("live conflict", "destination appears", False),
        ):
            with self.subTest(scenario=scenario):
                home = self.home / scenario
                state = home / self.state.name
                pending = state / "install-pending.json"
                prefix = home / "bin"
                init_args = ("--prefix", prefix)
                retry_args = init_args if config else (*init_args, "--copy")
                dest = (home / ".copilot/task-reports/request-pricing.json"
                        if config else prefix / "copilot-s")
                # Exercise a reinstall for the last-moment destination
                # conflict; the replacement must not stay manifest-owned.
                home.mkdir()
                env = {"HOME": str(home), "TMPDIR": str(home)}
                with mock.patch.dict(self.env, env):
                    if scenario == "live conflict":
                        self.shell("install.sh", *init_args)
                    with mock.patch.dict(self.env, PYTHONPATH=str(hook.parent),
                                         TEST_COPY_DEST=str(dest), TEST_COPY_PHASE=phase):
                        failure = self.shell("install.sh", *retry_args, expected=1)
                    if scenario == "live conflict":
                        self.assertIn("was not overwritten", failure)
                        self.assertEqual(os.readlink(dest), "user-link-after-precheck")
                        self.assertFalse(pending.exists())
                        self.assertNotIn(str(dest), (state / self.manifest.name).read_text().splitlines())
                        self.uninstall()
                        self.assertEqual(os.readlink(dest), "user-link-after-precheck")
                        continue
                    self.assertIn("could not be written completely", failure)
                    self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o600)
                    record = json.loads(pending.read_bytes())
                    self.assertEqual(record["dest"], str(dest))
                    if phase in ("before create", "before identity"):
                        self.assertIsNone(record["ino"])
                        if phase == "before create":
                            self.assertFalse(os.path.lexists(dest))
                            dest.symlink_to("user-link-after-crash")
                        else:
                            self.assertEqual(dest.read_bytes(), b"")
                    else:
                        self.assertIn("fixture placement write failed", failure)
                        self.assertEqual(record["ino"], dest.lstat().st_ino)
                        self.assertEqual(len(dest.read_bytes()), 7)
                        if scenario == "replaced inode":
                            dest.rename(dest.with_name("fixture-partial-copy"))
                            self.write(dest, b"user replacement after interrupted install")
                    before = tree_snapshot(home)
                    for opts in (("--dry-run",), ()):
                        log = self.shell("install.sh", *retry_args, *opts, expected=1)
                        self.assertIn("it was left untouched", log)
                        self.assertEqual(tree_snapshot(home), before)
                    if scenario in ("partial copy", "copy-once config"):
                        dest.unlink()  # Manual recovery, scratch fixture only.
                        self.shell("install.sh", *retry_args)
                        self.assertFalse(pending.exists())
                        source = (ROOT / "config/request-pricing.json" if config else ROOT / "bin/copilot-s")
                        self.assertEqual(dest.read_bytes(), source.read_bytes())

    def test_inventory_and_provenance_limit_removal_and_dry_run_changes_nothing(self):
        copied = self.install_copy(self.prefix / "copilot-s")
        linked = self.prefix / "copilot-task-report.py"
        linked.symlink_to(ROOT / "bin" / linked.name)
        agent = next((ROOT / "agents").glob("*.agent.md"))
        installed_agent = self.home / ".copilot/agents" / agent.name
        installed_agent.parent.mkdir(parents=True)
        installed_agent.symlink_to(agent)
        kept_config = self.write(self.home / ".copilot/request-pricing.json", b"mine")

        modified = self.write(self.prefix / "copilot-session-report.py", b"modified")
        unknown = self.write(self.home / ".copilot/plugins/old-extension/hooks.json", b"unknown plugin")
        other_link = self.prefix / "copilot-report-cleanup.py"
        other_link.symlink_to("not-this-checkout")
        unverifiable = self.prefix / "copilot_quarantine_purge.py"
        # A non-regular file cannot be verified as an installed copy.
        os.mkfifo(unverifiable)
        unlisted = self.install_copy(self.home / "unlisted/copilot-s")
        user_state = self.write(self.home / ".copilot/session-reports/runs/private/raw/native.json", b"private")
        outside = self.install_copy(self.home / "physical/copilot-s")
        alias = self.home / "redirected"
        alias.symlink_to(outside.parent, target_is_directory=True)
        alias_path = alias / outside.name
        malformed = f"{outside.parent}/../{outside.parent.name}/{outside.name}"
        absent = (self.prefix / "copilot-model-refresh.py", self.prefix / "old-extension.py")
        unknown_dangling = self.prefix / "unmanaged-link"
        unknown_dangling.symlink_to("missing-target")
        kept = (modified, unknown, other_link, unverifiable, kept_config, alias_path, malformed)
        kept += (unknown_dangling,)
        self.install_manifest(copied, linked, installed_agent, *kept, *absent)
        preserved = {path: tree_snapshot(path) for path in (
            modified, unknown, other_link, unverifiable, kept_config, alias, outside, unlisted, user_state,
            unknown_dangling)}

        before = tree_snapshot(self.home)
        dry = self.uninstall("--dry-run")
        self.assertIn(f"[dry-run] rm {copied}", dry)
        self.assertEqual(tree_snapshot(self.home), before)
        for flag in ("--dry-run", "--restore-backups"):
            self.assertIn(flag, self.uninstall("--help"))
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.journal.exists())

        self.uninstall()
        lock_stat = self.lock.lstat()
        self.assertTrue(stat.S_ISREG(lock_stat.st_mode))
        self.assertEqual(lock_stat.st_nlink, 1)
        for removed in (copied, linked, installed_agent, *absent):
            self.assertFalse(os.path.lexists(removed))
        self.assertEqual(self.manifest.read_text().splitlines(), list(map(str, kept)))
        self.assertEqual({path: tree_snapshot(path) for path in preserved}, preserved)
        self.assertFalse(self.journal.exists())
        self.uninstall()
        self.assertEqual({path: tree_snapshot(path) for path in preserved}, preserved)
        self.assert_no_private_leftovers()

    def test_backup_restore_preserves_metadata_with_literal_paths_and_dangling_links(self):
        special = self.home / "space $(fixture) `fixture` 'single' \"double\" \\literal"
        copied = self.install_copy(special / "copilot-s")
        link = self.prefix / "copilot-session-report.py"
        link.symlink_to(ROOT / "bin" / link.name)
        target = "../missing-original -- literal\\link"
        file_backup = self.backup(copied)
        link_backup = self.backup(link, target=target)
        self.install_manifest(copied, link)
        before = tree_snapshot(self.home)
        backup_before = tree_snapshot(file_backup), tree_snapshot(link_backup)
        index_before = tree_snapshot(self.index)

        dry = self.uninstall("--dry-run", "--restore-backups")
        self.assertIn(f"{file_backup} -> {copied}", dry)
        self.assertIn(f"{link_backup} -> {link}", dry)
        self.assertEqual(tree_snapshot(self.home), before)

        self.uninstall("--restore-backups")
        self.assertEqual(copied.read_bytes(), b"original data")
        self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o751)
        self.assertEqual(os.readlink(link), target)
        self.assertFalse(link.exists())
        self.assertEqual((tree_snapshot(copied), tree_snapshot(link)), backup_before)
        self.assertFalse(os.path.lexists(file_backup))
        self.assertFalse(os.path.lexists(link_backup))
        self.assertEqual(tree_snapshot(self.index), index_before)
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.journal.exists())
        self.assert_no_private_leftovers(copied.parent)
        restored = tree_snapshot(copied), tree_snapshot(link)
        self.uninstall("--restore-backups")
        self.assertEqual((tree_snapshot(copied), tree_snapshot(link)), restored)

    def test_missing_parent_missing_backup_and_occupied_link_are_left_as_is(self):
        missing_parent = self.home / "not-installed/copilot-s"
        missing_backup = self.prefix / "copilot-report-cleanup.py"
        occupied = self.prefix / "copilot-session-report.py"
        occupied.symlink_to("user-link-with-missing-target")
        unknown = self.write(self.prefix / "old-extension.py", b"custom data")
        unknown_backup = self.backup(unknown)
        parent_backup = self.backup(missing_parent)
        absent_backup = self.backup(missing_backup, exists=False)
        directory_dest = self.prefix / "copilot-model-refresh.py"
        directory_backup = self.backup(directory_dest, exists=False)
        self.write(directory_backup / "sentinel", b"do not move this folder")
        self.backup(occupied)
        self.install_manifest(missing_parent, missing_backup, occupied, unknown, directory_dest)
        preserved = {path: tree_snapshot(path) for path in (occupied, unknown, self.backups, self.index)}
        before = tree_snapshot(self.home)
        self.uninstall("--dry-run", "--restore-backups")
        self.assertEqual(tree_snapshot(self.home), before)
        log = self.uninstall("--restore-backups")
        self.assertIn("no longer exists", log)
        self.assertIn("the backup is missing", log)
        self.assertIn("the backup is a folder", log)
        self.assertIn(str(absent_backup), log)
        self.assertIn(str(parent_backup), log)
        self.assertIn(str(unknown_backup), log)
        self.assertFalse(missing_parent.parent.exists())
        self.assertFalse(os.path.lexists(missing_backup))
        self.assertFalse(os.path.lexists(directory_dest))
        self.assertEqual({path: tree_snapshot(path) for path in preserved}, preserved)
        self.assertEqual(self.manifest.read_text().splitlines(), list(map(str, (occupied, unknown))))

    def test_home_under_symlink_is_refused_without_writes(self):
        destination = self.install_copy(self.prefix / "copilot-s")
        self.install_manifest(destination)
        real = self.home / "nested-parent"
        nested_home = real / "fixture-home"
        nested_state = nested_home / self.state.name
        self.write(nested_state / self.manifest.name, self.manifest.read_bytes())
        alias = self.home / "linked-parent"
        alias.symlink_to(real, target_is_directory=True)
        homes = [alias / nested_home.name]
        # Also exercise the actual system temp spelling when it resolves
        # through a symlink (such as /var on macOS).
        if self.default_home != self.home:
            homes.append(self.default_home)
        before = tree_snapshot(self.home)
        for home in homes:
            for args in (("--dry-run",), ()):
                with self.subTest(home=home, args=args), mock.patch.dict(self.env, HOME=str(home)):
                    log = self.uninstall(*args, expected=1)
                    self.assertIn(f"{home / self.state.name} is reached through a symlink", log)
                    self.assertIn("nothing was changed", log)
                    self.assertNotIn("Uninstall complete", log)
                    self.assertEqual(tree_snapshot(self.home), before)

    def test_restore_refuses_symlinked_destination_ancestor(self):
        parent = self.home / "destination-parent"
        folder = parent / "tools"
        folder.mkdir(parents=True)
        destination = folder / "copilot-s"
        self.install_manifest(destination)
        backup = self.backup(destination)
        outside = self.home / "outside-destination"
        self.write(outside / "tools/keep.txt", b"unrelated user data")
        outside_before = tree_snapshot(outside)
        backup_before = tree_snapshot(self.backups)
        parked = self.home / "original-destination-parent"
        real_save = self.engine.Journal.save

        def redirect_after_removal_pass(journal):
            real_save(journal)
            entry = journal.entries[0]
            if entry["state"] == "absent" and entry["restore"] == "pending" and not parked.exists():
                # The destination did not exist during removal. Restore
                # must independently refuse the redirected ancestor.
                parent.rename(parked)
                parent.symlink_to(outside, target_is_directory=True)

        with mock.patch.object(self.engine.Journal, "save", redirect_after_removal_pass):
            log = self.run_engine("--restore-backups")
        self.assertIn(f"not restorable automatically: {destination}", log)
        self.assertIn(f"{folder} is reached through a symlink", log)
        self.assertIn(f"backup kept at: {backup}", log)
        self.assertEqual(os.readlink(parent), str(outside))
        self.assertFalse(os.path.lexists(destination))
        self.assertEqual(tree_snapshot(outside), outside_before)
        self.assertEqual(tree_snapshot(self.backups), backup_before)

    def test_restore_refuses_symlinked_backup_ancestor(self):
        destination = self.prefix / "copilot-s"
        self.install_manifest(destination)
        backup = self.backup(destination)
        ancestor = self.backups / STAMP
        outside = self.home / "outside-backups"
        ancestor.rename(outside)
        ancestor.symlink_to(outside, target_is_directory=True)
        outside_before = tree_snapshot(outside)
        index_before = tree_snapshot(self.index)

        before = tree_snapshot(self.home)
        for args in (("--dry-run", "--restore-backups"), ("--restore-backups",)):
            with self.subTest(args=args):
                log = self.uninstall(*args)
                self.assertIn(f"not restorable automatically: {destination}", log)
                self.assertIn(f"{backup.parent} is reached through a symlink", log)
                self.assertIn(f"backup kept at: {backup}", log)
                self.assertFalse(os.path.lexists(destination))
                self.assertEqual(os.readlink(ancestor), str(outside))
                self.assertEqual(tree_snapshot(outside), outside_before)
                self.assertEqual(tree_snapshot(self.index), index_before)
                if "--dry-run" in args:
                    self.assertEqual(tree_snapshot(self.home), before)

    def test_no_replace_placement_preserves_files_and_dangling_links_that_appear(self):
        file_dest = self.prefix / "copilot-s"
        link_dest = self.prefix / "copilot-task-report.py"
        self.backup(file_dest)
        self.backup(link_dest, target="original-link")
        self.install_manifest(file_dest, link_dest)
        real_rename = self.engine.rename_noreplace

        def place(src_fd, src, dst_fd, dst):
            if dst == file_dest.name:
                file_dest.symlink_to("user link appeared before the move")
            elif dst == link_dest.name:
                self.write(link_dest, b"user file appeared before the move")
            return real_rename(src_fd, src, dst_fd, dst)

        before = tree_snapshot(self.backups)
        with mock.patch.object(self.engine, "rename_noreplace", side_effect=place):
            log = self.run_engine("--restore-backups")
        self.assertEqual(log.count("nothing was moved"), 2, log)
        self.assertEqual(os.readlink(file_dest), "user link appeared before the move")
        self.assertEqual(link_dest.read_bytes(), b"user file appeared before the move")
        self.assertEqual(tree_snapshot(self.backups), before)
        self.assert_no_private_leftovers()

    def test_partial_restore_retry_keeps_user_edits_and_retries_only_empty_destination(self):
        completed, claimed, empty = (self.install_copy(self.prefix / name) for name in
                                     ("copilot-s", "copilot-task-report.py", "copilot-session-report.py"))
        paths = (completed, claimed, empty)
        sources = [self.backup(path, content=("original " + path.name).encode()) for path in paths]
        self.install_manifest(*paths)
        manifest_before = tree_snapshot(self.manifest)
        claimed_backup, index_before = tree_snapshot(sources[1]), tree_snapshot(self.index)
        real_rename = self.engine.rename_noreplace

        def fail_two(src_fd, src, dst_fd, dst):
            if dst in (empty.name, claimed.name):
                raise OSError(errno.ENOSPC, "fixture restore placement failed")
            return real_rename(src_fd, src, dst_fd, dst)

        with mock.patch.object(self.engine, "rename_noreplace", side_effect=fail_two):
            result = self.run_engine("--restore-backups", expected=1)
        self.assertIn("fixture restore placement failed", result)
        self.assertEqual(tree_snapshot(self.manifest), manifest_before)
        self.assertEqual([e["restore"] for e in self.journal_data()["entries"]],
                         ["restored", "failed", "failed"])
        self.assertEqual(completed.read_bytes(), b"original copilot-s")
        self.assertFalse(os.path.lexists(claimed))
        self.assertFalse(os.path.lexists(empty))
        completed.write_bytes(b"edited after partial restore")
        claimed.symlink_to("user replacement after failure")
        untouched_before = tree_snapshot(completed), tree_snapshot(claimed)

        before = tree_snapshot(self.home)
        # A dry run of a pending restore must not touch the new destinations.
        self.uninstall("--dry-run")
        self.assertEqual(tree_snapshot(self.home), before)
        log = self.uninstall()  # Keep the original restore intent even without the flag.
        self.assertIn("recorded choice is kept", log)
        self.assertIn("something already exists", log)
        self.assertEqual((tree_snapshot(completed), tree_snapshot(claimed)), untouched_before)
        self.assertEqual(empty.read_bytes(), b"original copilot-session-report.py")
        self.assertFalse(os.path.lexists(sources[0]))
        self.assertFalse(os.path.lexists(sources[2]))
        self.assertEqual((tree_snapshot(sources[1]), tree_snapshot(self.index)), (claimed_backup, index_before))
        self.assertFalse(self.journal.exists())
        self.assert_no_private_leftovers()

    def test_replacement_at_rename_is_not_deleted_even_if_public_name_is_reoccupied(self):
        real_rename = self.engine.rename_noreplace_at
        for reoccupied in (False, True):
            with self.subTest(reoccupied=reoccupied):
                folder = self.prefix / ("reoccupied" if reoccupied else "available")
                dest = self.install_copy(folder / "copilot-s")
                parked = folder / "parked-installed-entry"
                self.install_manifest(dest)
                moved_aside = []

                def swap_at_rename(fd, src, dst):
                    if src == dest.name:
                        self.assertTrue(dst.startswith(self.engine.ASIDE_PREFIX))
                        dest.rename(parked)
                        dest.write_bytes(b"replacement just before rename")
                        moved_aside.append(((folder / dst), tree_snapshot(dest)))
                        real_rename(fd, src, dst)
                        if reoccupied:
                            dest.symlink_to("user-link-after-rename")
                    else:
                        self.assertEqual((src, dst), (moved_aside[0][0].name, dest.name))
                        real_rename(fd, src, dst)

                with mock.patch.object(self.engine, "rename_noreplace_at", side_effect=swap_at_rename):
                    log = self.run_engine()
                aside, saved = moved_aside[0]
                if reoccupied:
                    self.assertIn("was NOT deleted", log)
                    self.assertIn(str(aside), log)
                    self.assertEqual(tree_snapshot(aside), saved)
                    self.assertEqual(os.readlink(dest), "user-link-after-rename")
                else:
                    self.assertIn("was put back unchanged", log)
                    self.assertEqual(tree_snapshot(dest), saved)
                    self.assertFalse(aside.exists())
                self.assertEqual(parked.read_bytes(), (ROOT / "bin/copilot-s").read_bytes())
                self.assertEqual(self.manifest.read_text().splitlines(), [str(dest)])

    def test_resume_before_or_after_rename_with_durable_move_aside_intent(self):
        real_rename = self.engine.rename_noreplace_at
        for renamed, recreate in ((False, False), (True, False), (True, True)):
            with self.subTest(renamed=renamed, recreate=recreate):
                dest = self.install_copy(self.prefix / "copilot-s")
                self.install_manifest(dest)
                original = tree_snapshot(dest)

                def interrupt_rename(fd, src, dst):
                    if renamed:
                        real_rename(fd, src, dst)
                    raise FixtureCrash()

                with mock.patch.object(self.engine, "rename_noreplace_at", side_effect=interrupt_rename):
                    with self.assertRaises(FixtureCrash):
                        self.run_engine()
                entry, = self.journal_data()["entries"]
                self.assertEqual(entry["state"], "removing")
                aside = self.prefix / entry["aside"]
                self.assertEqual(tree_snapshot(aside if renamed else dest), original)
                self.assertFalse(os.path.lexists(dest if renamed else aside))
                recreated = tree_snapshot(self.install_copy(dest)) if recreate else None
                if recreate:
                    self.assertNotEqual(recreated["."][0], original["."][0])
                before = tree_snapshot(self.home)
                self.uninstall("--dry-run")
                self.assertEqual(tree_snapshot(self.home), before)
                self.uninstall()
                for path in (aside, self.journal, self.manifest):
                    self.assertFalse(os.path.lexists(path), path)
                self.assertEqual(tree_snapshot(dest), recreated or {})
                if recreate:
                    dest.unlink()

    def test_identical_new_file_survives_crash_after_private_unlink_before_save(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        # Keep the original inode allocated so the fixture never depends on
        # whether a filesystem immediately recycles the just-unlinked inode.
        original_fd = os.open(dest, os.O_RDONLY)
        self.addCleanup(os.close, original_fd)
        original_stat = os.fstat(original_fd)
        self.install_manifest(dest)
        real_save = self.engine.Journal.save

        def interrupt_removed_save(journal):
            if journal.entries[0]["state"] == "removed":
                raise FixtureCrash()
            real_save(journal)

        with mock.patch.object(self.engine.Journal, "save", interrupt_removed_save):
            with self.assertRaises(FixtureCrash):
                self.run_engine()
        entry, = self.journal_data()["entries"]
        self.assertEqual(entry["state"], "removing")
        self.assertFalse(os.path.lexists(self.prefix / entry["aside"]))
        self.assertFalse(os.path.lexists(dest))
        self.install_copy(dest)
        self.assertNotEqual(dest.stat().st_ino, original_stat.st_ino)
        self.assertEqual(dest.stat().st_mtime_ns, original_stat.st_mtime_ns)
        before = tree_snapshot(dest)
        self.assertIn("found a different file", self.uninstall())
        self.assertEqual(tree_snapshot(dest), before)
        self.assertFalse(self.journal.exists())
        self.assert_no_private_leftovers()

    def test_retry_after_backup_identity_saved_checks_source_and_journal(self):
        real_rename = self.engine.rename_noreplace
        for scenario, diagnostic in (
            ("unchanged", "moved back"), ("missing", "the backup is missing"),
            ("changed", "the backup changed"), ("wrong identity", "the backup changed"),
            ("wrong target", "the backup changed"), ("invalid state", "unknown state"),
        ):
            with self.subTest(scenario=scenario):
                folder = self.prefix / scenario
                dest = self.install_copy(folder / "copilot-s")
                backup = self.backup(dest, target="missing-original" if scenario == "wrong target" else None)
                self.install_manifest(dest)

                def stop_before_move(src_fd, src, dst_fd, dst):
                    if dst == dest.name:
                        raise FixtureCrash()
                    real_rename(src_fd, src, dst_fd, dst)

                with mock.patch.object(self.engine, "rename_noreplace", side_effect=stop_before_move):
                    with self.assertRaises(FixtureCrash):
                        self.run_engine("--restore-backups")
                self.assertFalse(os.path.lexists(dest))
                plan = self.journal_data()
                entry, = plan["entries"]
                self.assertEqual((entry["state"], entry["restore"]), ("removed", "pending"))
                self.assertEqual(entry["restore_identity"]["ino"], backup.lstat().st_ino)
                if scenario == "missing":
                    backup.unlink()
                elif scenario == "changed":
                    backup.write_bytes(b"modified backup")
                elif scenario == "wrong identity":
                    entry["restore_identity"]["ino"] += 1
                elif scenario == "wrong target":
                    self.assertEqual(entry["restore_target"], "missing-original")
                    entry["restore_target"] = "different-target"
                elif scenario == "invalid state":
                    entry["restore"] = "force"
                self.journal.write_text(json.dumps(plan))
                before = tree_snapshot(backup), tree_snapshot(self.index)
                if scenario == "invalid state":
                    whole = tree_snapshot(self.home)
                    self.assertIn(diagnostic, self.uninstall(expected=1))
                    self.assertEqual(tree_snapshot(self.home), whole)
                    continue
                self.assertIn(diagnostic, self.uninstall())
                if scenario == "unchanged":
                    self.assertEqual(tree_snapshot(dest), before[0])
                    self.assertFalse(os.path.lexists(backup))
                else:
                    self.assertFalse(os.path.lexists(dest))
                    self.assertEqual(tree_snapshot(backup), before[0])
                self.assertEqual(tree_snapshot(self.index), before[1])
                self.assertFalse(self.journal.exists())
                self.assert_no_private_leftovers(folder)

    def test_last_moment_backup_swap_is_never_deleted_or_reported_restored(self):
        real_rename = self.engine.rename_noreplace
        for occupied in (False, True):
            with self.subTest(backup_reoccupied=occupied):
                dest = self.install_copy(self.prefix / str(occupied) / "copilot-s")
                backup = self.backup(dest)
                self.install_manifest(dest)
                parked = backup.with_name("fixture-original-backup")
                original = tree_snapshot(backup)
                replacement = []

                def swap(src_fd, src, dst_fd, dst):
                    if src_fd != dst_fd and dst == dest.name and not replacement:
                        backup.rename(parked)
                        self.write(backup, b"different fixture entry")
                        replacement.append(tree_snapshot(backup))
                        real_rename(src_fd, src, dst_fd, dst)
                        if occupied:
                            backup.symlink_to("user-link-after-move")
                        return
                    real_rename(src_fd, src, dst_fd, dst)

                with mock.patch.object(self.engine, "rename_noreplace", side_effect=swap):
                    log = self.run_engine("--restore-backups")
                self.assertIn("was NOT deleted" if occupied else "moved back and nothing was restored", log)
                self.assertNotIn(f"restored {dest} from backup", log)
                self.assertEqual(tree_snapshot(parked), original)
                self.assertEqual(tree_snapshot(dest if occupied else backup), replacement[0])
                if occupied:
                    self.assertEqual(os.readlink(backup), "user-link-after-move")
                else:
                    self.assertFalse(os.path.lexists(dest))

    def test_resume_after_backup_placement_preserves_already_restored_file(self):
        real_save = self.engine.Journal.save
        for variant in ("file", "user-edited file", "dangling symlink"):
            with self.subTest(variant=variant):
                folder = self.prefix / variant
                dest = self.install_copy(folder / "copilot-s")
                target = "../missing-original" if variant == "dangling symlink" else None
                backup = self.backup(dest, target=target)
                original = tree_snapshot(backup)
                self.install_manifest(dest)

                def interrupt_restored_save(journal):
                    if journal.entries[0]["restore"] == "restored":
                        raise FixtureCrash()
                    real_save(journal)

                with mock.patch.object(self.engine.Journal, "save", interrupt_restored_save):
                    with self.assertRaises(FixtureCrash):
                        self.run_engine("--restore-backups")
                entry, = self.journal_data()["entries"]
                self.assertEqual((entry["state"], entry["restore"]), ("removed", "pending"))
                self.assertEqual(tree_snapshot(dest), original)
                self.assertFalse(os.path.lexists(backup))
                self.assertEqual(entry["restore_identity"]["ino"], dest.lstat().st_ino)
                if target:
                    self.assertEqual(os.readlink(dest), target)
                    self.assertFalse(dest.exists())
                else:
                    self.assertEqual(dest.read_bytes(), b"original data")
                edited = variant == "user-edited file"
                if edited:
                    dest.write_bytes(b"user edits after interrupted placement")
                before = tree_snapshot(dest), tree_snapshot(backup), tree_snapshot(self.index)
                log = self.uninstall()
                self.assertIn("the backup is missing" if edited else "completed by an interrupted earlier run", log)
                self.assertEqual((tree_snapshot(dest), tree_snapshot(backup), tree_snapshot(self.index)), before)
                self.assertFalse(self.journal.exists())
                self.assert_no_private_leftovers(folder)

    def test_resume_finishes_if_finalized_paths_are_already_omitted_from_manifest(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        kept = self.write(self.prefix / "user-script", b"unmanaged")
        self.install_manifest(dest, kept)
        backup = self.backup(dest)
        original = tree_snapshot(backup)
        real_unlink = os.unlink

        def interrupt_after_manifest_rewrite(name, *args, **kwargs):
            if name == self.journal.name:
                raise FixtureCrash()
            return real_unlink(name, *args, **kwargs)

        with mock.patch.object(self.engine.os, "unlink", side_effect=interrupt_after_manifest_rewrite):
            with self.assertRaises(FixtureCrash):
                self.run_engine("--restore-backups")
        self.assertEqual(self.manifest.read_text().splitlines(), [str(kept)])
        entry = self.journal_data()["entries"][0]
        self.assertEqual((entry["state"], entry["restore"]), ("removed", "restored"))
        self.assertEqual(tree_snapshot(dest), original)
        self.assertFalse(os.path.lexists(backup))
        dest.write_bytes(b"user edited the restored copy")
        before = tree_snapshot(dest), tree_snapshot(kept), tree_snapshot(backup)
        self.assertIn("Resuming the pending uninstall", self.uninstall())
        self.assertEqual((tree_snapshot(dest), tree_snapshot(kept), tree_snapshot(backup)), before)
        self.assertEqual(self.manifest.read_text().splitlines(), [str(kept)])
        self.assertFalse(self.journal.exists())

    def test_corrupted_journal_fields_fail_closed_in_preview_and_resume(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        not_listed = self.install_copy(self.home / "unlisted/copilot-s")
        unmanaged = self.write(self.home / "unmanaged", b"not a toolkit file")
        self.install_manifest(dest, unmanaged)
        self.backup(dest)
        real_save = self.engine.Journal.save

        def save_plan_then_crash(journal):
            real_save(journal)
            raise FixtureCrash()

        with mock.patch.object(self.engine.Journal, "save", save_plan_then_crash):
            with self.assertRaises(FixtureCrash):
                self.run_engine("--restore-backups")
        plan = self.journal_data()
        self.assertEqual(plan["version"], 4)

        cases = (
            ("unlisted path", {"path": str(not_listed)}, "not in the install manifest"),
            ("arbitrary path", {"path": str(self.home / "inert/unrelated.txt")}, "not in the install manifest"),
            ("forged source", {"src": str(unmanaged)}, "does not match this checkout's inventory"),
            ("forged backup", {"backup": str(unmanaged)}, "does not match backup-manifest.txt"),
            ("invalid aside", {"state": "removing", "aside": "../unmanaged"}, "invalid move-aside record"),
            ("invalid random name", {"state": "removing", "aside": self.engine.ASIDE_PREFIX + "short"},
             "invalid move-aside record"),
            ("random name with trailing newline",
             {"state": "removing", "aside": self.engine.ASIDE_PREFIX + "a" * 32 + "\n"},
             "invalid move-aside record"),
            ("missing identity", {"identity": None}, "has no valid recorded identity"),
            ("invalid identity", {"identity": dict(plan["entries"][0]["identity"], ino=True)},
             "has no valid recorded identity"),
            ("duplicate entry", None, "listed twice"),
            ("manifest entry omitted", None, "lists paths the journal does not know"),
            ("version mismatch", None, "not an uninstall journal of this version"),
            ("not private", None, "not private (expected mode 0600)"),
            ("journal symlink", None, "is not a regular file owned by you"),
        )
        for label, change, reason in cases:
            with self.subTest(case=label):
                data = copy.deepcopy(plan)
                if change is not None:
                    data["entries"][0].update(change)
                elif label == "duplicate entry":
                    data["entries"].append(copy.deepcopy(data["entries"][0]))
                elif label == "manifest entry omitted":
                    data["entries"].pop()
                elif label == "version mismatch":
                    data["version"] = 3
                self.journal.write_text(json.dumps(data))
                self.journal.chmod(0o644 if label == "not private" else 0o600)
                if label == "journal symlink":
                    linked = self.home / "unrelated-file.json"
                    self.journal.rename(linked)
                    self.journal.symlink_to(linked)
                before = tree_snapshot(self.home)
                for args in (("--dry-run",), ()):
                    log = self.uninstall(*args, expected=1)
                    self.assertIn(reason, log)
                    self.assertIn("nothing was changed", log)
                    self.assertEqual(tree_snapshot(self.home), before)

    def test_resume_does_not_promote_a_misplaced_backup_to_a_pending_restore(self):
        dest = self.prefix / "copilot-s"
        self.install_manifest(dest)
        # This is deliberately not an installer-owned backup location.
        bad_backup = self.home / "missing-fixture-backup"
        self.index.write_text(f"{STAMP}|{dest}|{bad_backup}\n")
        real_save = self.engine.Journal.save

        def stop_after_plan(journal):
            real_save(journal)
            raise FixtureCrash()

        with mock.patch.object(self.engine.Journal, "save", stop_after_plan):
            with self.assertRaises(FixtureCrash):
                self.run_engine("--restore-backups")
        plan = self.journal_data()
        entry, = plan["entries"]
        self.assertEqual((entry["state"], entry["restore"]), ("absent", "unavailable"))
        entry["restore"] = "pending"
        self.journal.write_text(json.dumps(plan))
        before = tree_snapshot(self.home)
        with mock.patch.object(self.engine.Run, "restore",
                               side_effect=AssertionError("misplaced backup reached restore inspection")):
            log = self.run_engine(expected=1)
        self.assertIn("cannot be resumed", log)
        self.assertEqual(tree_snapshot(self.home), before)

    def test_uninstall_rechecks_lock_between_rename_and_delete(self):
        real_rename = self.engine.rename_noreplace_at
        for change in ("replace", "hard link"):
            with self.subTest(change=change):
                folder = self.prefix / change
                dest = self.install_copy(folder / "copilot-s")
                original = tree_snapshot(dest)
                self.install_manifest(dest)
                manifest_before = tree_snapshot(self.manifest)
                other = self.state / "fixture-lock-other-name"

                def change_lock_after_rename(fd, src, dst):
                    self.assertEqual(src, dest.name)
                    real_rename(fd, src, dst)
                    if change == "replace":
                        self.lock.rename(other)
                        self.write(self.lock, b"fixture replacement lock")
                    else:
                        os.link(self.lock, other)

                with mock.patch.object(self.engine, "rename_noreplace_at", side_effect=change_lock_after_rename):
                    log = self.run_engine(expected=1)
                self.assertIn("was replaced or re-linked", log)
                self.assertIn("stopped before the next change", log)
                entry, = self.journal_data()["entries"]
                self.assertEqual(entry["state"], "removing")
                aside = folder / entry["aside"]
                self.assertFalse(os.path.lexists(dest))
                self.assertEqual(tree_snapshot(aside), original)
                self.assertEqual(tree_snapshot(self.manifest), manifest_before)
                if change == "replace":
                    other.replace(self.lock)
                else:
                    other.unlink()
                self.assertIn("Resuming the pending uninstall", self.uninstall())
                self.assertFalse(self.journal.exists())
                self.assertFalse(self.manifest.exists())
                self.assert_no_private_leftovers(folder)

    def test_installer_rechecks_lock_before_recording_a_placement(self):
        # Replacing or relinking the lock is simulated just after the first
        # completed install placement. Only that step may have run.
        shim = self.write(self.home / "fake-bin/ln", f"""#!{sys.executable}
import os
from pathlib import Path
import subprocess
import sys

status = subprocess.run(["/bin/ln", *sys.argv[1:]], check=False).returncode
if status == 0 and Path(sys.argv[-1]).name == "copilot-s":
    lock = Path(os.environ["TEST_LOCK_PATH"])
    other = lock.with_name("fixture-lock-other-name")
    if os.environ["TEST_LOCK_CHANGE"] == "replace":
        lock.rename(other)
        lock.write_bytes(b"fixture replacement lock")
    else:
        os.link(lock, other)
sys.exit(status)
""".encode())
        shim.chmod(0o700)
        for change in ("replace", "hard link"):
            with self.subTest(change=change):
                home = self.home / change
                state = home / self.state.name
                prefix = home / "bin"
                prefix.mkdir(parents=True)
                manifest = self.write(state / self.manifest.name, b"")
                before = tree_snapshot(manifest)
                lock = state / self.lock.name
                env = {"HOME": str(home), "TMPDIR": str(home), "TEST_LOCK_PATH": str(lock),
                       "TEST_LOCK_CHANGE": change,
                       "PATH": str(shim.parent) + os.pathsep + self.env["PATH"]}
                with mock.patch.dict(self.env, env):
                    log = self.shell("install.sh", "--prefix", prefix, expected=1)
                self.assertIn("was replaced or re-linked", log)
                self.assertEqual(os.readlink(prefix / "copilot-s"), str(ROOT / "bin/copilot-s"))
                self.assertEqual({p.name for p in prefix.iterdir()}, {"copilot-s"})
                self.assertEqual(tree_snapshot(manifest), before,
                                 "installer wrote its manifest after the lock stopped matching")

    def test_uninstall_refuses_while_real_installer_holds_the_lock(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        self.install_manifest(dest)
        ready = self.home / "installer-is-blocked"
        shim = self.home / "fake-bin/ln"
        self.write(shim, f"""#!{sys.executable}
import os
from pathlib import Path
import select
import sys

if Path(sys.argv[-1]).name == "copilot-s":
    Path(os.environ["INSTALLER_READY_MARKER"]).touch()
    if not select.select([sys.stdin], [], [], 20)[0] or not sys.stdin.readline():
        sys.exit("test did not release installer")
os.execv("/bin/ln", ["ln", *sys.argv[1:]])
""".encode()).chmod(0o700)
        env = dict(self.env, INSTALLER_READY_MARKER=str(ready),
                   PATH=str(shim.parent) + os.pathsep + self.env["PATH"])
        with subprocess.Popen(["/bin/bash", str(SCRIPTS / "install.sh"), "--prefix", str(self.prefix)],
                              cwd=self.home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as installer:
            try:
                limit = time.monotonic() + 10
                while not ready.exists() and installer.poll() is None and time.monotonic() < limit:
                    time.sleep(0.02)
                if ready.exists():
                    before = tree_snapshot(self.home)
                    log = self.uninstall(expected=1)
                    self.assertIn("another install or uninstall is running", log)
                    self.assertEqual(tree_snapshot(self.home), before)
                else:
                    self.fail("installer never reached the first link while holding the lock")
            finally:
                out, err = installer.communicate("\n", timeout=30)
        self.assertEqual(installer.returncode, 0, out + err)
        self.uninstall()
        self.assertFalse(os.path.lexists(dest))

    def test_install_and_second_uninstall_refuse_while_real_uninstall_holds_the_lock(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        self.install_manifest(dest)
        real_save = self.engine.Journal.save
        checked = []

        def check_while_locked(journal):
            if not checked:
                # The engine is holding its lock, but no journal exists yet.
                self.assertFalse(self.journal.exists())
                before = tree_snapshot(self.home)
                install_log = self.shell("install.sh", "--prefix", self.home / "new-prefix", expected=1)
                uninstall_log = self.uninstall(expected=1)
                self.assertIn("an uninstall (or another install) is running", install_log)
                self.assertIn("another install or uninstall is running", uninstall_log)
                self.assertEqual(tree_snapshot(self.home), before)
                checked.append(True)
            real_save(journal)

        with mock.patch.object(self.engine.Journal, "save", check_while_locked):
            self.run_engine()
        self.assertEqual(checked, [True])
        self.assertFalse(os.path.lexists(dest))

    def test_symlink_and_hardlinked_lock_are_refused_without_writes(self):
        for kind in ("symlink", "hard link"):
            for tool in ("install.sh", "uninstall.sh"):
                with self.subTest(kind=kind, tool=tool):
                    home = self.home / f"{tool}-{kind}"
                    state = home / self.state.name
                    state.mkdir(mode=0o700, parents=True)
                    lock = state / self.lock.name
                    sentinel = self.write(home / "user-file", b"must not be treated as a lock")
                    if kind == "symlink":
                        lock.symlink_to(sentinel)
                    else:
                        os.link(sentinel, lock)
                    prefix = home / "bin"
                    dest = self.install_copy(prefix / "copilot-s")
                    self.write(state / self.manifest.name, (str(dest) + "\n").encode())
                    before = tree_snapshot(home)
                    args = ("--prefix", prefix) if tool == "install.sh" else ()
                    with mock.patch.dict(self.env, HOME=str(home), TMPDIR=str(home)):
                        log = self.shell(tool, *args, expected=1)
                    self.assertIn(self.lock.name, log)
                    self.assertIn("nothing was changed", log.lower())
                    self.assertEqual(tree_snapshot(home), before)

    def test_lock_replacement_or_hardlink_after_flock_refuses_both_entry_points(self):
        # Instrument the actual Python helpers (inline installer and engine).
        # The real, nonblocking flock must return before either fixture change.
        hook = self.write(self.home / "python-fixture/sitecustomize.py", b"""
import fcntl
import os
from pathlib import Path

real_flock = fcntl.flock

def fixture_flock(fd, operation):
    real_flock(fd, operation)
    if operation != (fcntl.LOCK_EX | fcntl.LOCK_NB):
        return
    lock = Path(os.environ["TEST_LOCK_PATH"])
    opened, named = os.fstat(fd), lock.lstat()
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        return
    other = lock.with_name("fixture-original-lock")
    if os.environ["TEST_LOCK_CHANGE"] == "replace":
        lock.rename(other)
        lock.write_bytes(b"fixture replacement")
    else:
        os.link(lock, other)

fcntl.flock = fixture_flock
""")
        for change in ("replace", "hard link"):
            for tool in ("install.sh", "uninstall.sh"):
                with self.subTest(change=change, tool=tool):
                    home = self.home / f"{tool}-{change}"
                    state = home / self.state.name
                    lock = self.write(state / self.lock.name, b"fixture original")
                    state.chmod(0o700)
                    lock.chmod(0o600)
                    other = state / "fixture-original-lock"
                    original_inode = lock.lstat().st_ino
                    prefix = home / "bin"
                    dest = self.install_copy(prefix / "copilot-s")
                    self.write(state / self.manifest.name, (str(dest) + "\n").encode())
                    changed = {str(path.relative_to(home)) for path in (state, lock, other)}

                    def unaffected_paths():
                        return {name: data for name, data in tree_snapshot(home).items()
                                if name not in changed}

                    before = unaffected_paths()
                    env = {"HOME": str(home), "TMPDIR": str(home), "PYTHONPATH": str(hook.parent),
                           "TEST_LOCK_PATH": str(lock), "TEST_LOCK_CHANGE": change}
                    args = ("--prefix", prefix) if tool == "install.sh" else ()
                    with mock.patch.dict(self.env, env):
                        log = self.shell(tool, *args, expected=1)
                    reason = ("cannot take the install/uninstall lock" if tool == "install.sh" else
                              "changed while it was being locked")
                    self.assertIn(reason, log)
                    self.assertIn("nothing was changed", log.lower())
                    self.assertEqual(other.read_bytes(), b"fixture original")
                    self.assertEqual(other.lstat().st_ino, original_inode)
                    if change == "replace":
                        self.assertEqual(other.lstat().st_nlink, 1)
                        self.assertNotEqual(lock.lstat().st_ino, original_inode)
                        self.assertEqual(lock.read_bytes(), b"fixture replacement")
                    else:
                        self.assertEqual(lock.lstat().st_ino, original_inode)
                        self.assertEqual(lock.lstat().st_nlink, 2)
                    self.assertEqual(unaffected_paths(), before)

    def test_installer_refuses_a_pending_journal_including_dangling_symlinks(self):
        dest = self.install_copy(self.prefix / "copilot-s")
        self.install_manifest(dest)
        self.lock.touch(mode=0o600)
        for dangling in (False, True):
            with self.subTest(dangling=dangling):
                if dangling:
                    self.journal.symlink_to("missing")
                else:
                    self.journal.write_text("{}")
                before = tree_snapshot(self.home)
                result = self.shell("install.sh", "--prefix", self.home / "fresh", expected=1)
                self.assertIn("an unfinished uninstall is pending", result)
                self.assertEqual(tree_snapshot(self.home), before)
                self.journal.unlink()
