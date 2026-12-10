#!/usr/bin/env bash
# uninstall.sh — remove copilot-cli-toolkit-managed files/symlinks.
#
# Only removes paths it can positively identify as this toolkit's current
# install (listed in ~/.copilot-cli-toolkit/install-manifest.txt AND part of
# the current managed inventory AND, on disk, an exact symlink to this
# checkout's source or a byte-identical copy of it). Anything else the
# manifest lists — unknown, retired or older-version paths, modified copies,
# symlinks elsewhere, paths behind a symlinked folder — is left in place with
# a diagnostic and stays listed. It NEVER deletes:
#   - Task usage reports (~/Desktop/CopilotTaskReports or
#     $COPILOT_TASK_REPORTS_DIR)
#   - Task/session ingest state (~/.copilot/task-reports/tasks,
#     session-state.json, install-marker.json)
#   - The user's pricing config (~/.copilot/task-reports/model-pricing.json)
#     and company request-pricing config
#     (~/.copilot/task-reports/request-pricing.json) — both are
#     copy-once-if-absent and never toolkit-managed — and the runtime
#     official pricing cache (official-pricing-cache.json,
#     official-pricing-refresh-state.json) in the same directory.
#   - Copilot session state (~/.copilot/session-state, ~/.copilot-sessions)
#   - Quarantined empty sessions (~/.copilot-s-quarantine) — restore them
#     with copilot-session-cleanup.py restore --batch <batch> before
#     uninstalling if you still want them back in session-state.
#   - Quarantined run reports (~/.copilot/copilot-s-report-quarantine) —
#     restore them with copilot-report-cleanup.py restore --batch <batch>
#     --yes before uninstalling if you still want them back.
#   - The purge journals in either quarantine's private .purge/ folder
#     (compact records of permanent purges). Uninstalling never purges a
#     quarantine; to free that space, purge batches (copilot-s menu `x` or
#     `r` -> 4, or `purge --batch <batch>`) BEFORE uninstalling, because the
#     purge engine copilot_quarantine_purge.py is removed with the tools.
#   - Subagent model-refresh state (~/.copilot/model-refresh: confirmed
#     overrides, your user-config.json pins/availability list, backups, the
#     cached official capability and third-party comparison evidence,
#     advisory Fusion pools, Fusion backups and any Fusion journal) and
#     what an applied refresh wrote outside it (the /subagents values in
#     ~/.copilot/settings.json and the generated
#     ~/.copilot/instructions/copilot-toolkit-model-routing.instructions.md).
#     Run `copilot-model-refresh.py reset --yes` BEFORE uninstalling to
#     remove the tool's own overrides safely (your own pins are kept).
#     Recover an interrupted Fusion transaction before removing the helper.
#   - Per-launch session reports (~/.copilot/session-reports or
#     $COPILOT_SESSION_REPORTS_DIR), including each launch's private raw/
#     folder (Copilot usage files).
#   - Install-time backups (~/.copilot-cli-toolkit/backups/ and
#     backup-manifest.txt) — never deleted; with --restore-backups a backup
#     is moved back to its original place (consumed), nothing else.
#   - Any other user data.
#
# Safety and recovery (implemented in scripts/toolkit_uninstall.py; needs
# python3, like the tools themselves):
#   - Paths are opened from "/" one folder at a time without following
#     symlinks. Each verified entry's identity is recorded when the plan is
#     made; at removal it must still have it, is renamed (atomic no-replace)
#     to a random name in its own folder, verified again there and then
#     deleted — anything else that was moved is put back, or kept under the
#     random name and reported.
#   - A journal (~/.copilot-cli-toolkit/uninstall-journal.json, 0600)
#     records the plan and the restore choice BEFORE anything is changed,
#     and every step after it. If a run is interrupted or a restore fails,
#     running this script again resumes the journal (cross-checked against
#     the install manifest, this checkout and backup-manifest.txt; any
#     mismatch refuses): nothing already removed or restored is removed or
#     overwritten again, and a new file at a removed path — even with the
#     same content — is left alone.
#   - Install and uninstall share an exclusive lock
#     (~/.copilot-cli-toolkit/.uninstall.lock), re-checked before every
#     change; scripts/install.sh also refuses to run while a journal is
#     pending.
#   - --restore-backups restores the most recent backup of each REMOVED (or
#     already missing) managed path by moving the backup itself back (atomic
#     no-replace rename; nothing is written or copied, the backup is
#     consumed). Its identity is recorded before the move and verified after
#     it; anything unexpected is moved back or reported, never deleted.
#     Nothing is moved — and the backup is kept — if anything is already at
#     the destination (even a dangling symlink), the backup is on another
#     filesystem than the destination, or the backup is missing, changed,
#     misplaced, a folder or a special file: restore those by hand.
#   - When done, the install manifest keeps only the entries left in place
#     (or is removed) and the journal is removed.
#   - Residual risks (accepted; POSIX offers no way to close them): another
#     process running as you could replace the random-named entry between
#     its last check and the delete (it would then be deleted), or replace
#     the lock file so a second install/uninstall locks the replacement (the
#     re-checks stop this run at its next step, not before).
#
# Retired paths (e.g. a stale pre-2.0 copilot-jira-report.py helper or the
# retired agents/fixer.agent.md agent) are handled by scripts/install.sh when
# it re-installs from a newer checkout; here they are simply not part of the
# current inventory, so they are left in place with a diagnostic.
#
# Usage:
#   scripts/uninstall.sh [--dry-run] [--restore-backups]
#
#   --dry-run          Print what would happen without changing anything
#                       (writes nothing, not even the journal).
#   --restore-backups  After removing toolkit files, move the most recent
#                       backed-up pre-existing file of each removed path
#                       (from ~/.copilot-cli-toolkit/backups/) back into an
#                       empty destination on the same filesystem.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Same logical path computation as scripts/install.sh, so symlink targets it
# recorded compare exactly.
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

for arg in "$@"; do
  case "$arg" in
    -h|--help) awk 'NR==1{next} /^#/{sub(/^# ?/, ""); print; next} {exit}' "$0"; exit 0 ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "uninstall: python3 is required (it is also required by the toolkit itself); nothing was changed." >&2
  exit 1
fi
exec python3 "$SCRIPT_DIR/toolkit_uninstall.py" --repo-root "$REPO_ROOT" "$@"
