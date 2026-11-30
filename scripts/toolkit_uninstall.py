#!/usr/bin/env python3
"""toolkit_uninstall.py — engine of scripts/uninstall.sh (run that script).

What it removes
  Only what it can positively identify as this toolkit's current install,
  using the install manifest (~/.copilot-cli-toolkit/install-manifest.txt)
  as the list of candidates. An entry must be part of the CURRENT managed
  inventory (the same list scripts/install.sh installs — keep MANAGED_*
  below in sync with it: a toolkit command or library in any install
  prefix, the orchestrator instructions / routing defaults / model role
  catalog in ~/.copilot, or an agent of this checkout in ~/.copilot/agents),
  and on disk it must be EITHER a symlink whose target is exactly this
  checkout's source path OR a regular file you own whose bytes equal this
  checkout's source, with the identity (device, inode, type, size, mtime,
  ctime) recorded in the journal when the plan was made. Everything else
  (unknown, retired or older-version paths, modified copies, symlinks
  elsewhere, other file types, paths reached through a symlinked folder,
  anything that changed after the plan) is LEFT IN PLACE with a diagnostic
  and stays in the manifest. A listed path that no longer exists at all is
  simply dropped from the manifest. backup-manifest.txt is never modified;
  a backup is only ever moved back into place by --restore-backups.

How it removes
  Every path is opened from "/" one folder at a time without following
  symlinks. The verified entry is renamed (atomic, no-replace) inside its
  own folder to a fresh random name recorded in the journal beforehand,
  verified again under that name (identity and content or link target) and
  then unlinked. If what was moved is not the planned entry it is renamed
  back (no-replace), or, if its name was taken meanwhile, kept under the
  random name and reported — it is not unlinked.

  RESIDUAL RISK (accepted, not closable on POSIX): there is no system call
  that unlinks a name only if it still refers to a given file. Between the
  last verification of the random name and unlink(2) another process
  running as you could replace that entry, and the replacement would then
  be unlinked. The window is that single step.

Journal (~/.copilot-cli-toolkit/uninstall-journal.json, 0600, atomic)
  Written BEFORE anything is changed and after every step. A re-run resumes
  it; the journal is cross-checked against the current install manifest,
  this checkout's inventory and backup-manifest.txt (paths, sources and
  backup paths are recomputed, never taken from the journal) and any
  mismatch refuses the whole run. An interrupted removal continues only
  while the moved copy is still under its recorded random name or the
  original identity (including ctime) is still at the path, so a new file
  at the path — even with the same content — is never removed by a retry.

Restore (--restore-backups)
  Restores the most recent recorded backup of each REMOVED (or already
  absent) managed path by MOVING THE BACKUP ITSELF back: an atomic
  no-replace rename of the backup entry (a regular file or symlink you own,
  never followed) from its verified backup folder into the verified
  destination folder. No byte is written (nothing can mix with other
  writes), nothing is left over, and the original file returns with its
  content, permissions and times. The backup is consumed: it is no longer
  under backups/ afterwards (its line in backup-manifest.txt is kept as
  history). The backup's identity (and symlink target) is recorded in the
  journal before the move; what arrived is verified against it, and if it
  is not the recorded backup it is moved back (no-replace) or, if that is
  impossible, reported — never deleted. A retry after an interruption
  treats the restore as done only if the backup is gone and the recorded
  backup is at the destination. Fail closed, backup kept, nothing moved:
  something already at the destination (even a dangling symlink) is a
  conflict; a backup on another filesystem than its destination, a missing
  destination folder, a missing or changed backup, a backup record that is
  not exactly where the installer puts backups
  (~/.copilot-cli-toolkit/backups/<folder> + <path>), folders and special
  files are reported for you to restore by hand.

Locking
  ~/.copilot-cli-toolkit/.uninstall.lock (flock) is held for the whole run,
  checked (single-linked regular file you own, the same inode as the
  non-symlink entry at that path) before and after locking and re-checked
  before every change; scripts/install.sh does the same and refuses while a
  journal exists. RESIDUAL RISK (accepted): an advisory lock found by path
  cannot stop a process that replaces the lock file; a second run could
  then lock the replacement. The re-checks stop this run at its next step
  (the journal stays consistent) but cannot prevent one overlapping step.

When nothing is left to do the manifest keeps only the entries left in place
(or is removed when none remain) and the journal is removed. --dry-run never
writes anything.
"""

import argparse
import ctypes
import ctypes.util
import datetime
import errno
import fcntl
import json
import os
import platform
import re
import secrets
import stat
import sys

MANAGED_BIN_TOOLS = (
    "copilot-s", "copilot-task-report.py", "copilot-session-cleanup.py", "copilot-report-cleanup.py",
    "copilot_quarantine_purge.py", "copilot-model-refresh.py", "copilot_model_benchmarks.py",
    "copilot-session-report.py",
)
# ~/.copilot/<name> -> source path relative to the checkout.
MANAGED_COPILOT_FILES = {
    "copilot-instructions.md": ("instructions", "copilot-instructions.md"),
    "agent-routing.yaml": ("config", "agent-routing.yaml"),
    "model-role-catalog.json": ("config", "model-role-catalog.json"),
}
AGENT_SUFFIX = ".agent.md"

STATE_DIR_NAME = ".copilot-cli-toolkit"
MANIFEST_NAME = "install-manifest.txt"
BACKUP_MANIFEST_NAME = "backup-manifest.txt"
BACKUP_ROOT_NAME = "backups"
JOURNAL_NAME = "uninstall-journal.json"
LOCK_NAME = ".uninstall.lock"
JOURNAL_KIND = "copilot-cli-toolkit.uninstall"
JOURNAL_VERSION = 4
ASIDE_PREFIX = ".copilot-cli-toolkit-remove-"
# \Z, not $: "$" would also accept a trailing newline.
ASIDE_RE = re.compile(r"\A\.copilot-cli-toolkit-remove-[0-9a-f]{32}\Z")

MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_COMPARE_BYTES = 64 * 1024 * 1024
# Backup folder name: <YYYYmmdd-HHMMSS> (older installs) or
# <YYYYmmdd-HHMMSS>-<mktemp suffix> (one fresh folder per backup).
TS_RE = re.compile(r"\A[0-9]{8}-[0-9]{6}(?:-[A-Za-z0-9]{6,32})?\Z")

DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
READ_FLAGS = os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)

STATES = ("planned", "removing", "removed", "absent", "left")
RESTORE_STATES = (None, "pending", "restored", "conflict", "unavailable", "failed")
IDENTITY_KEYS = ("dev", "ino", "mode", "size", "mtime_ns", "ctime_ns")

RENAME_EXCL_DARWIN = 0x00000004
RENAME_NOREPLACE_LINUX = 1
SYS_RENAMEAT2 = {"x86_64": 316, "amd64": 316, "aarch64": 276, "arm64": 276}


class Fatal(Exception):
    """Stop; nothing (more) is changed."""


class Unsafe(Exception):
    pass


def say(text=""):
    print(text, flush=True)


# --------------------------------------------------------------------------
# Descriptor-relative, no-follow filesystem helpers
# --------------------------------------------------------------------------

def is_plain_abs(path):
    return (isinstance(path, str) and path.startswith("/") and os.path.normpath(path) == path
            and "\0" not in path and path != "/")


def open_dir_chain(path):
    """fd of the folder `path`, opened from "/" one component at a time
    without following symlinks. Raises FileNotFoundError (a component is
    missing) or Unsafe (a symlink, non-folder or unreadable component)."""
    if not (path == "/" or is_plain_abs(path)):
        raise Unsafe("%s is not a plain absolute path" % path)
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in [p for p in path.split("/") if p]:
            try:
                nfd = os.open(part, DIR_FLAGS | NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)):
                    raise Unsafe("%s is reached through a symlink or a non-folder" % path)
                raise Unsafe("%s cannot be opened (%s)" % (path, exc.strerror or exc))
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def lstat_at(dfd, name):
    try:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def identity_of(st):
    return {"dev": st.st_dev, "ino": st.st_ino, "mode": st.st_mode, "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


def same_identity(st, ident, with_ctime=True):
    """st is exactly the recorded entry. ctime is skipped after a rename
    (renaming may update it)."""
    if st is None or not isinstance(ident, dict):
        return False
    keys = IDENTITY_KEYS if with_ctime else IDENTITY_KEYS[:-1]
    return all(identity_of(st)[k] == ident.get(k) for k in keys)


def read_regular_at(dfd, name, limit, st=None):
    """Bytes of a regular file opened no-follow relative to dfd (checked to
    be the inode `st`, if given). Raises Unsafe."""
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=dfd)
    except OSError as exc:
        raise Unsafe("cannot be read (%s)" % (exc.strerror or exc))
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (st is not None and (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino)):
            raise Unsafe("changed while being read")
        if fst.st_size > limit:
            raise Unsafe("is too large to verify")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise Unsafe("is too large to verify")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def write_atomic_at(dfd, name, data, mode):
    """Fresh O_EXCL temp file + fsync + rename over `name` (this tool's own
    state files only)."""
    tmp = ".%s.%s.tmp" % (name, secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600,
                 dir_fd=dfd)
    try:
        try:
            os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise
    fsync_dir(dfd)


def fsync_dir(dfd):
    try:
        os.fsync(dfd)
    except OSError:
        pass


_RENAME_FUNC = None


def _no_replace_rename_func():
    """The platform's atomic no-replace renameat, or raise Fatal (nothing is
    removed without it)."""
    global _RENAME_FUNC
    if _RENAME_FUNC is not None:
        return _RENAME_FUNC
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    except OSError as exc:
        raise Fatal("cannot load the C library for a no-replace rename (%s); nothing was changed" % exc)
    argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if sys.platform == "darwin":
        func = getattr(libc, "renameatx_np", None)
        if func is None:
            raise Fatal("renameatx_np is unavailable (macOS 10.12+ required); nothing was changed")
        func.argtypes, func.restype = argtypes, ctypes.c_int

        def rename(src_fd, src, dst_fd, dst):
            return func(src_fd, src, dst_fd, dst, RENAME_EXCL_DARWIN)
    elif sys.platform.startswith("linux"):
        func = getattr(libc, "renameat2", None)
        if func is not None:
            func.argtypes, func.restype = argtypes, ctypes.c_int

            def rename(src_fd, src, dst_fd, dst):
                return func(src_fd, src, dst_fd, dst, RENAME_NOREPLACE_LINUX)
        else:
            number = SYS_RENAMEAT2.get(platform.machine().lower())
            syscall = getattr(libc, "syscall", None)
            if number is None or syscall is None:
                raise Fatal("renameat2 is unavailable on this system; nothing was changed")
            syscall.restype = ctypes.c_long

            def rename(src_fd, src, dst_fd, dst):
                return syscall(ctypes.c_long(number), ctypes.c_int(src_fd), ctypes.c_char_p(src),
                               ctypes.c_int(dst_fd), ctypes.c_char_p(dst), ctypes.c_uint(RENAME_NOREPLACE_LINUX))
    else:
        raise Fatal("no atomic no-replace rename on platform %s; nothing was changed" % sys.platform)
    _RENAME_FUNC = rename
    return rename


def rename_noreplace(src_fd, src_name, dst_fd, dst_name):
    """Atomic rename (folder descriptors, never following symlinks in the
    names) that fails (EEXIST/ENOTEMPTY, or EXDEV across filesystems)
    instead of replacing anything."""
    rename = _no_replace_rename_func()
    if rename(src_fd, os.fsencode(src_name), dst_fd, os.fsencode(dst_name)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def rename_noreplace_at(dfd, src_name, dst_name):
    """rename_noreplace inside one folder."""
    rename_noreplace(dfd, src_name, dfd, dst_name)


# --------------------------------------------------------------------------
# Inventory and provenance
# --------------------------------------------------------------------------

class Toolkit(object):
    def __init__(self, home, repo_root):
        self.home = home
        self.repo_root = repo_root
        self.state_dir = os.path.join(home, STATE_DIR_NAME)
        self.copilot_home = os.path.join(home, ".copilot")
        self.backup_root = os.path.join(self.state_dir, BACKUP_ROOT_NAME)

    def source_for(self, path):
        """This checkout's source path for a managed destination, or None
        when `path` is not part of the current managed inventory."""
        if not is_plain_abs(path):
            return None
        folder, name = os.path.split(path)
        if name in MANAGED_BIN_TOOLS:
            return self.repo_root + "/bin/" + name
        if folder == self.copilot_home and name in MANAGED_COPILOT_FILES:
            return self.repo_root + "/" + "/".join(MANAGED_COPILOT_FILES[name])
        if folder == os.path.join(self.copilot_home, "agents") and name.endswith(AGENT_SUFFIX):
            src = self.repo_root + "/agents/" + name
            if os.path.isfile(src):
                return src
        return None

    def source_bytes(self, src):
        with open(src, "rb") as f:
            data = f.read(MAX_COMPARE_BYTES + 1)
        if len(data) > MAX_COMPARE_BYTES:
            raise Unsafe("source too large")
        return data


def provenance_at(kit, dfd, name, src):
    """("absent"|"ours"|"other", stat or None, reason) for dfd/name."""
    st = lstat_at(dfd, name)
    if st is None:
        return "absent", None, None
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(name, dir_fd=dfd)
        except OSError as exc:
            return "other", st, "a symlink that cannot be read (%s)" % (exc.strerror or exc)
        if target == src:
            return "ours", st, None
        return "other", st, "a symlink to %s, not this checkout's file" % target
    if stat.S_ISREG(st.st_mode):
        if st.st_uid != os.getuid():
            return "other", st, "not owned by you"
        try:
            data = read_regular_at(dfd, name, MAX_COMPARE_BYTES, st)
            expected = kit.source_bytes(src)
        except (Unsafe, OSError) as exc:
            return "other", st, "its content could not be verified (%s)" % exc
        if data == expected:
            return "ours", st, None
        return "other", st, "differs from this checkout's file (modified, or from another version)"
    return "other", st, "not a regular file or symlink"


def path_exists(path):
    """True/False when the (no-follow) answer is certain, None otherwise."""
    folder, name = os.path.split(path)
    try:
        dfd = open_dir_chain(folder)
    except FileNotFoundError:
        return False
    except Unsafe:
        return None
    try:
        return lstat_at(dfd, name) is not None
    except OSError:
        return None
    finally:
        os.close(dfd)


# --------------------------------------------------------------------------
# State files and lock
# --------------------------------------------------------------------------

def read_text_at(state_fd, name, private=False):
    """(text or None if absent, mode). Raises Fatal if unsafe."""
    st = lstat_at(state_fd, name)
    if st is None:
        return None, None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        raise Fatal("%s is not a regular file owned by you; nothing was changed" % name)
    if private and stat.S_IMODE(st.st_mode) & 0o077:
        raise Fatal("%s is not private (expected mode 0600); nothing was changed" % name)
    try:
        data = read_regular_at(state_fd, name, MAX_TEXT_BYTES, st)
    except Unsafe as exc:
        raise Fatal("%s %s; nothing was changed" % (name, exc))
    return os.fsdecode(data), stat.S_IMODE(st.st_mode)


def manifest_lines(text):
    out, seen = [], set()
    for line in (text or "").split("\n"):
        if line and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def load_backups(text, kit):
    """{dest: (backup_path, problem or None)} — last record wins."""
    out = {}
    for line in (text or "").split("\n"):
        if not line:
            continue
        parts = line.split("|")
        if len(parts) != 3:
            continue
        ts, dest, backup = parts
        problem = None
        if not TS_RE.match(ts) or not is_plain_abs(dest) or backup != kit.backup_root + "/" + ts + dest:
            problem = "its backup record is not where the installer puts backups; restore it by hand if intended"
        out[dest] = (backup, problem)
    return out


class Lock(object):
    """Exclusive install/uninstall lock (shared with scripts/install.sh)."""

    def __init__(self, state_fd):
        self.state_fd = state_fd
        self.fd = None

    def entry_ok(self):
        st = os.fstat(self.fd)
        lst = lstat_at(self.state_fd, LOCK_NAME)
        return (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1
                and lst is not None and not stat.S_ISLNK(lst.st_mode)
                and (st.st_dev, st.st_ino) == (lst.st_dev, lst.st_ino))

    def take(self):
        try:
            self.fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600,
                              dir_fd=self.state_fd)
        except OSError as exc:
            raise Fatal("cannot open %s (%s); nothing was changed" % (LOCK_NAME, exc.strerror or exc))
        if not self.entry_ok():
            self.close()
            raise Fatal("%s is not a single-linked regular file owned by you; nothing was changed" % LOCK_NAME)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.close()
            raise Fatal("another install or uninstall is running; nothing was changed")
        if not self.entry_ok():
            self.close()
            raise Fatal("%s changed while it was being locked; nothing was changed" % LOCK_NAME)

    def check(self):
        """Called before EVERY change: the lock path must still name the
        locked file (otherwise another run could be holding a second lock)."""
        if self.fd is not None and not self.entry_ok():
            raise Fatal("the lock %s was replaced or re-linked while this run held it; stopped before the next "
                        "change (the journal is consistent — make sure no other install/uninstall is running, then "
                        "run scripts/uninstall.sh again)" % LOCK_NAME)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class Journal(object):
    def __init__(self, state_fd, data, lock):
        self.state_fd = state_fd
        self.data = data
        self.lock = lock

    @property
    def entries(self):
        return self.data["entries"]

    def save(self):
        self.lock.check()
        payload = (json.dumps(self.data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        write_atomic_at(self.state_fd, JOURNAL_NAME, payload, 0o600)


def _valid_identity(value, required):
    if value is None:
        return not required
    return (isinstance(value, dict) and set(value) == set(IDENTITY_KEYS)
            and all(isinstance(value[k], int) and not isinstance(value[k], bool) for k in IDENTITY_KEYS))


def check_journal(data, kit, lines, backups):
    """Structural validation plus a cross-check against the CURRENT install
    manifest, this checkout's inventory and backup-manifest.txt. Returns a
    reason string, or None when the journal can be resumed."""
    if (not isinstance(data, dict) or data.get("kind") != JOURNAL_KIND or data.get("version") != JOURNAL_VERSION
            or not isinstance(data.get("restore"), bool) or not isinstance(data.get("entries"), list)):
        return "not an uninstall journal of this version"
    if data.get("repo_root") != kit.repo_root:
        return ("it was started from another checkout (%s); run that checkout's scripts/uninstall.sh"
                % data.get("repo_root"))
    listed = set(lines)
    seen = set()
    for e in data["entries"]:
        if not isinstance(e, dict) or not isinstance(e.get("path"), str):
            return "an entry is malformed"
        path = e["path"]
        if path in seen:
            return "an entry is listed twice"
        seen.add(path)
        state, src = e.get("state"), kit.source_for(path)
        if state not in STATES or e.get("restore") not in RESTORE_STATES:
            return "an entry has an unknown state"
        if path not in listed and not (state in ("removed", "absent")
                                       and e.get("restore") not in ("pending", "failed")):
            # Only finished entries may already be gone from the manifest (a
            # run interrupted while finishing); anything that would still
            # act on a path must be listed there.
            return "%s is not in the install manifest" % path
        if e.get("src") != src:
            return "%s does not match this checkout's inventory" % path
        if state in ("planned", "removing") and (src is None or not _valid_identity(e.get("identity"), True)):
            return "%s has no valid recorded identity" % path
        if not _valid_identity(e.get("identity"), False):
            return "an entry has a malformed identity"
        aside = e.get("aside")
        if aside is not None and not (isinstance(aside, str) and ASIDE_RE.match(aside)):
            return "an entry has an invalid move-aside record"
        if (state == "removing") != (aside is not None):
            return "an entry has an invalid move-aside record"
        if not _valid_identity(e.get("restore_identity"), False):
            return "an entry has an invalid restore record"
        target = e.get("restore_target")
        if target is not None and not isinstance(target, str):
            return "an entry has an invalid restore record"
        if e.get("restore_identity") is not None and (state not in ("removed", "absent")
                                                      or e.get("restore") is None):
            return "an entry has an invalid restore record"
        record = backups.get(path)
        if e.get("backup") != (record[0] if record else None):
            return "%s does not match backup-manifest.txt" % path
        if e.get("restore") is not None and (not data["restore"] or src is None or record is None):
            return "%s has an unexpected restore record" % path
        if e.get("restore") not in (None, "unavailable") and record[1] is not None:
            # A backup record that is not where the installer puts backups is
            # only ever reported, never restored.
            return "%s would restore a misplaced backup record" % path
    if listed - seen:
        return "the install manifest lists paths the journal does not know"
    return None


# --------------------------------------------------------------------------
# Plan, removal, restore
# --------------------------------------------------------------------------

def new_entry(path, src):
    return {"path": path, "src": src, "state": "left", "note": None, "identity": None, "aside": None,
            "backup": None, "restore": None, "restore_note": None, "restore_identity": None,
            "restore_target": None}


def build_plan(kit, lines, backups, restore):
    """Classify every manifest line now; managed entries that verify as the
    toolkit's own get their identity recorded."""
    entries = []
    for path in lines:
        src = kit.source_for(path)
        e = new_entry(path, src)
        if not src:
            if is_plain_abs(path) and path_exists(path) is False:
                # Nothing there at all: only its manifest line is dropped.
                e["state"] = "absent"
            else:
                e["note"] = ("not part of the current toolkit inventory (unknown, retired or older-version path)"
                             if is_plain_abs(path) else "not a plain absolute path")
        else:
            folder, name = os.path.split(path)
            try:
                dfd = open_dir_chain(folder)
            except FileNotFoundError:
                e["state"] = "absent"
            except Unsafe as exc:
                e["note"] = str(exc)
            else:
                try:
                    kind, st, why = provenance_at(kit, dfd, name, src)
                finally:
                    os.close(dfd)
                if kind == "absent":
                    e["state"] = "absent"
                elif kind == "other":
                    e["note"] = why
                else:
                    e["state"], e["identity"] = "planned", identity_of(st)
        record = backups.get(path)
        if record:
            e["backup"] = record[0]
            if restore and src:
                e["restore"] = "unavailable" if record[1] else "pending"
                e["restore_note"] = record[1]
        entries.append(e)
    return entries


class Run(object):
    def __init__(self, kit, journal, dry_run):
        self.kit, self.journal, self.dry_run = kit, journal, dry_run

    def save(self):
        if not self.dry_run:
            self.journal.save()

    def check_lock(self):
        if not self.dry_run:
            self.journal.lock.check()

    def left(self, e, note):
        e["state"], e["note"], e["aside"] = "left", note, None
        self.save()
        say("  left in place: %s" % e["path"])
        say("    (%s)" % note)

    def _aside_is_planned(self, dfd, e):
        st = lstat_at(dfd, e["aside"])
        if not same_identity(st, e["identity"], with_ctime=False):
            return False
        kind, st2, _why = provenance_at(self.kit, dfd, e["aside"], e["src"])
        return kind == "ours" and same_identity(st2, e["identity"], with_ctime=False)

    def _finish_aside(self, dfd, e):
        """The entry sits under its random aside name: unlink it if it is the
        planned entry (residual gap: see the module docstring); otherwise put
        it back (no-replace) or keep it under the aside name and report."""
        path, name, aside = e["path"], os.path.basename(e["path"]), e["aside"]
        if self._aside_is_planned(dfd, e):
            self.check_lock()
            try:
                os.unlink(aside, dir_fd=dfd)
            except FileNotFoundError:
                pass
            fsync_dir(dfd)
            e["state"], e["aside"] = "removed", None
            self.save()
            say("  removed %s" % path)
            return
        self.check_lock()
        try:
            rename_noreplace_at(dfd, aside, name)
            fsync_dir(dfd)
            self.left(e, "it changed while being removed; it was put back unchanged")
        except OSError:
            self.left(e, "it changed while being removed and its name is taken again; it was NOT deleted and is "
                         "kept as %s/%s — move it back yourself" % (os.path.dirname(path), aside))

    def remove(self, e):
        path = e["path"]
        folder, name = os.path.split(path)
        try:
            dfd = open_dir_chain(folder)
        except FileNotFoundError:
            e["state"], e["aside"] = "absent", None
            self.save()
            return
        except Unsafe as exc:
            note = str(exc)
            if e["state"] == "removing":
                note += "; an interrupted removal may have left %s/%s — check it yourself" % (folder, e["aside"])
            self.left(e, note)
            return
        try:
            if e["state"] == "removing":
                if lstat_at(dfd, e["aside"]) is not None:
                    if self.dry_run:
                        say("[dry-run] finish the interrupted removal of %s" % path)
                        return
                    self._finish_aside(dfd, e)
                    return
                # The aside name is gone: the rename never happened (continue
                # only while the original identity, including ctime, is still
                # at the path) or the moved copy was already unlinked.
                st = lstat_at(dfd, name)
                if st is None:
                    e["state"], e["aside"] = "removed", None
                    self.save()
                    return
                if not same_identity(st, e["identity"]):
                    self.left(e, "an interrupted removal found a different file at this path (even if it has the "
                                 "same content); it was left untouched")
                    return
                e["state"], e["aside"] = "planned", None
            st = lstat_at(dfd, name)
            if st is None:
                e["state"] = "absent"
                self.save()
                return
            if not same_identity(st, e["identity"]):
                self.left(e, "it changed after the uninstall plan was made")
                return
            kind, st2, why = provenance_at(self.kit, dfd, name, e["src"])
            if kind != "ours" or not same_identity(st2, e["identity"]):
                self.left(e, why or "it changed after the uninstall plan was made")
                return
            if self.dry_run:
                say("[dry-run] rm %s" % path)
                # In memory only: lets the dry run show the restore that
                # would follow this removal.
                e["state"], e["dry_run_removed"] = "removed", True
                return
            e["state"], e["aside"] = "removing", ASIDE_PREFIX + secrets.token_hex(16)
            self.save()
            self.check_lock()
            try:
                rename_noreplace_at(dfd, name, e["aside"])
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    e["state"], e["aside"] = "absent", None
                    self.save()
                    return
                self.left(e, "could not be removed (%s)" % (exc.strerror or exc))
                return
            fsync_dir(dfd)
            self._finish_aside(dfd, e)
        finally:
            os.close(dfd)

    def restore(self, e):
        """Put the backup itself back: an atomic no-replace rename of the
        backup entry (a regular file or symlink you own, never followed)
        from its folder into the destination folder — no byte is written, so
        nothing can mix with other writes, and nothing is left over. The
        backup is consumed. Its identity (and symlink target) is recorded in
        the journal before the move; whatever arrived is verified against it
        and, if it is not the recorded backup, moved back (no-replace) or
        reported — never deleted."""
        path, backup = e["path"], e["backup"]
        folder, name = os.path.split(path)
        bfolder, bname = os.path.split(backup)
        try:
            bfd = open_dir_chain(bfolder)
        except FileNotFoundError:
            bfd = None
        except Unsafe as exc:
            self._unavailable(e, "the backup folder %s" % exc)
            return
        try:
            try:
                dfd = open_dir_chain(folder)
            except FileNotFoundError:
                self._unavailable(e, "its folder %s no longer exists; move the backup back yourself" % folder)
                return
            except Unsafe as exc:
                self._unavailable(e, str(exc))
                return
            try:
                self._restore_at(e, bfd, bname, dfd, name, path, backup)
            except OSError as exc:
                e["restore"], e["restore_note"] = "failed", exc.strerror or str(exc)
                self.save()
            finally:
                os.close(dfd)
        finally:
            if bfd is not None:
                os.close(bfd)

    def _restore_at(self, e, bfd, bname, dfd, name, path, backup):
        bst = lstat_at(bfd, bname) if bfd is not None else None
        dst = lstat_at(dfd, name)
        dry_removed = self.dry_run and e.get("dry_run_removed")
        if dry_removed:
            dst = None
        rid = e.get("restore_identity")
        if bst is None:
            if rid is not None and self._is_recorded_backup(dfd, name, dst, e):
                # An earlier run moved it and was interrupted before recording
                # that (nothing changes).
                self._restored(e, path, backup, "completed by an interrupted earlier run")
            else:
                self._unavailable(e, "the backup is missing")
            return
        if not (stat.S_ISREG(bst.st_mode) or stat.S_ISLNK(bst.st_mode)) or bst.st_uid != os.getuid():
            self._unavailable(e, "the backup is a folder, a special file or not owned by you; restore it by hand")
            return
        if dst is not None:
            self._conflict(e, "something already exists there (possibly a dangling symlink); nothing was moved — "
                              "the backup is kept")
            return
        target = None
        if stat.S_ISLNK(bst.st_mode):
            target = os.readlink(bname, dir_fd=bfd)
        if rid is None:
            rid = identity_of(bst)
            if not self.dry_run:
                e["restore_identity"], e["restore_target"] = rid, target
        elif not same_identity(bst, rid) or e.get("restore_target") != target:
            self._unavailable(e, "the backup changed after this uninstall recorded it; restore it by hand")
            return
        if os.fstat(bfd).st_dev != os.fstat(dfd).st_dev:
            self._unavailable(e, "the backup is on another filesystem than its destination; restore it by hand "
                                 "(move or copy it back)")
            return
        if self.dry_run:
            say("[dry-run] restore backup %s -> %s (moved back)" % (backup, path))
            return
        self.save()  # identity recorded before the move
        self.check_lock()
        try:
            rename_noreplace(bfd, bname, dfd, name)
        except OSError as exc:
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                self._conflict(e, "something appeared there meanwhile; nothing was moved — the backup is kept")
            elif exc.errno == errno.EXDEV:
                self._unavailable(e, "the backup is on another filesystem than its destination; restore it by "
                                     "hand (move or copy it back)")
            else:
                raise
            return
        fsync_dir(dfd)
        fsync_dir(bfd)
        if self._is_recorded_backup(dfd, name, lstat_at(dfd, name), e):
            self._restored(e, path, backup, None)
            return
        # What was moved is not the recorded backup (swapped at the last
        # moment): move it back, never delete it.
        self.check_lock()
        try:
            rename_noreplace(dfd, name, bfd, bname)
            fsync_dir(dfd)
            fsync_dir(bfd)
            self._conflict(e, "the backup changed at the last moment; it was moved back and nothing was restored")
        except OSError:
            self._conflict(e, "an entry that is not the recorded backup was moved from %s to this path and could not "
                              "be moved back; it was NOT deleted — check both paths" % backup)

    @staticmethod
    def _is_recorded_backup(dfd, name, st, e):
        """st (the entry now at dfd/name) is the backup recorded in the
        journal: same identity (ctime excluded: a rename may change it) and,
        for a symlink, the same target."""
        if st is None or not same_identity(st, e.get("restore_identity"), with_ctime=False):
            return False
        if stat.S_ISLNK(st.st_mode):
            try:
                return os.readlink(name, dir_fd=dfd) == e.get("restore_target")
            except OSError:
                return False
        return e.get("restore_target") is None

    def _unavailable(self, e, note):
        e["restore"], e["restore_note"] = "unavailable", note
        self.save()

    def _restored(self, e, path, backup, note):
        e["restore"], e["restore_note"] = "restored", note
        self.save()
        say("  restored %s from backup (%s, moved back)%s" % (path, backup, " — %s" % note if note else ""))

    def _conflict(self, e, note):
        e["restore"], e["restore_note"] = "conflict", note
        self.save()


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def report_entry_diagnostics(entries):
    for e in entries:
        if e["state"] == "left" and e["backup"]:
            say("  backup of %s is kept, not restored (the path was left in place):" % e["path"])
            say("    %s" % e["backup"])
        if e["restore"] in ("conflict", "unavailable", "failed"):
            label = {"conflict": "conflict", "unavailable": "not restorable automatically",
                     "failed": "restore failed (will be retried)"}[e["restore"]]
            say("  %s: %s" % (label, e["path"]))
            if e.get("restore_note"):
                say("    (%s)" % e["restore_note"])
            say("    backup kept at: %s" % e["backup"])


def finalize(state_fd, journal):
    """Manifest keeps only the entries left in place; then the journal is
    removed."""
    text, mode = read_text_at(state_fd, MANIFEST_NAME)
    retired = {e["path"] for e in journal.entries if e["state"] in ("removed", "absent")}
    remaining = [line for line in manifest_lines(text) if line not in retired]
    journal.lock.check()
    if remaining:
        write_atomic_at(state_fd, MANIFEST_NAME, ("\n".join(remaining) + "\n").encode("utf-8", "surrogateescape"),
                        mode if mode is not None else 0o644)
    elif text is not None:
        os.unlink(MANIFEST_NAME, dir_fd=state_fd)
        fsync_dir(state_fd)
    journal.lock.check()
    os.unlink(JOURNAL_NAME, dir_fd=state_fd)
    fsync_dir(state_fd)
    return remaining


def run(args):
    home = os.environ.get("HOME", "")
    if not is_plain_abs(home):
        raise Fatal("HOME is not a plain absolute path; nothing was changed")
    if not os.path.isabs(args.repo_root):
        raise Fatal("invalid checkout path; nothing was changed")
    kit = Toolkit(home, args.repo_root)
    try:
        state_fd = open_dir_chain(kit.state_dir)
    except FileNotFoundError:
        say("No install manifest found at %s — nothing to uninstall." % os.path.join(kit.state_dir, MANIFEST_NAME))
        return 0
    except Unsafe as exc:
        raise Fatal("%s; nothing was changed" % exc)
    lock = Lock(state_fd)
    try:
        sst = os.fstat(state_fd)
        if sst.st_uid != os.getuid() or stat.S_IMODE(sst.st_mode) & 0o022:
            raise Fatal("%s is not a folder only you can write; nothing was changed" % kit.state_dir)
        if not args.dry_run:
            lock.take()
        mtext, _ = read_text_at(state_fd, MANIFEST_NAME)
        btext, _ = read_text_at(state_fd, BACKUP_MANIFEST_NAME)
        lines = manifest_lines(mtext)
        backups = load_backups(btext, kit)
        jtext, _ = read_text_at(state_fd, JOURNAL_NAME, private=True)
        resuming = jtext is not None
        if resuming:
            try:
                data = json.loads(jtext)
            except ValueError:
                data = None
            problem = check_journal(data, kit, lines, backups)
            if problem:
                raise Fatal("the pending uninstall journal %s/%s cannot be resumed (%s); nothing was changed — "
                            "review it" % (kit.state_dir, JOURNAL_NAME, problem))
            journal = Journal(state_fd, data, lock)
            restore = data["restore"]
        else:
            if mtext is None:
                say("No install manifest found at %s — nothing to uninstall."
                    % os.path.join(kit.state_dir, MANIFEST_NAME))
                return 0
            restore = args.restore_backups
            journal = Journal(state_fd, {
                "kind": JOURNAL_KIND, "version": JOURNAL_VERSION, "repo_root": kit.repo_root, "restore": restore,
                "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "entries": build_plan(kit, lines, backups, restore)}, lock)
        if not args.dry_run and any(e["state"] in ("planned", "removing") for e in journal.entries):
            _no_replace_rename_func()  # fail before writing anything if unsupported

        say("copilot-cli-toolkit uninstaller%s" % (" (dry-run)" if args.dry_run else ""))
        if resuming:
            say("Resuming the pending uninstall recorded in %s/%s%s." % (
                kit.state_dir, JOURNAL_NAME, " (restoring backups as originally requested)" if restore else ""))
            if args.restore_backups != restore:
                say("  note: --restore-backups was %s originally; the recorded choice is kept"
                    % ("given" if restore else "not given"))
        say("")
        for e in journal.entries:
            if e["state"] == "left":
                say("  left in place: %s" % e["path"])
                say("    (%s)" % e["note"])
        if not args.dry_run and not resuming:
            journal.save()

        runner = Run(kit, journal, args.dry_run)
        removed_before = sum(1 for e in journal.entries if e["state"] == "removed")
        for e in journal.entries:
            if e["state"] in ("planned", "removing"):
                runner.remove(e)
        for e in journal.entries:
            if restore and e["restore"] in ("pending", "failed") and e["state"] in ("removed", "absent"):
                runner.restore(e)
        removed_now = sum(1 for e in journal.entries if e["state"] == "removed") - removed_before

        report_entry_diagnostics(journal.entries)
        say("")
        if args.dry_run:
            say("Dry run complete — no changes were made.")
            return 0
        pending = [e for e in journal.entries
                   if e["state"] in ("planned", "removing")
                   or (restore and e["state"] in ("removed", "absent") and e["restore"] in ("pending", "failed"))]
        left = [e for e in journal.entries if e["state"] == "left"]
        if pending:
            say("Uninstall NOT finished: %d path(s) still need work (see above). The journal %s/%s and the "
                "install manifest are kept; fix the cause and run scripts/uninstall.sh again — it resumes and "
                "never removes or overwrites anything it already removed or restored."
                % (len(pending), kit.state_dir, JOURNAL_NAME))
            return 1
        remaining = finalize(state_fd, journal)
        say("Uninstall complete. Removed %d toolkit-managed path(s)." % removed_now)
        if left:
            say("%d manifest path(s) were left in place (see above) and stay listed in %s/%s." % (
                len(left), kit.state_dir, MANIFEST_NAME))
        elif not remaining:
            say("The install manifest was removed.")
        say("Note: Task reports, task state, session state, per-launch session reports (incl. their private raw "
            "folders), quarantined sessions and run reports (incl. their purge journals), and your pricing config "
            "were left untouched. Quarantines are never purged by uninstall.")
        if os.path.isfile(os.path.join(kit.copilot_home, "model-refresh", "state.json")):
            say("Note: subagent model-refresh state remains in %s. If you applied overrides, restore them from "
                "the checkout with: python3 bin/copilot-model-refresh.py reset --yes"
                % os.path.join(kit.copilot_home, "model-refresh"))
        say("Backups of pre-existing files (if created during install) that were not restored remain at: %s "
            "(index: %s); restored backups were moved back into place." % (
                kit.backup_root, os.path.join(kit.state_dir, BACKUP_MANIFEST_NAME)))
        return 0
    finally:
        lock.close()
        os.close(state_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="uninstall.sh", description="Remove copilot-cli-toolkit-managed files.")
    parser.add_argument("--repo-root", required=True, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="print what would happen without changing anything")
    parser.add_argument("--restore-backups", action="store_true",
                        help="after removing toolkit files, restore the most recent backup of each removed path "
                             "into an empty destination (never overwrites)")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        return run(args)
    except Fatal as exc:
        print("uninstall: error: %s" % exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print("uninstall: error: %s (stopped; a re-run resumes safely)" % (exc.strerror or exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
