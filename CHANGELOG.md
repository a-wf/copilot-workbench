# Changelog

All notable changes to this project are documented in this file.

The format is loosely based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [3.3.1] - 2026-12-10

### Known safety issues

- Session-exit issues listed under 3.1.0 remain open. Do not launch or
  resume sessions through `copilot-s` until the remaining risks are resolved.
  See `KNOWN_ISSUES.md` for details.
- `--trust-folder` combined with `--session-id` may still launch Copilot
  despite the conflicting options. Do not combine them.
- If a selected session disappears before its target is bound, the launcher
  can still attempt to resume it without a verified target.
- An in-process `/resume` can switch sessions; the exit prompt identifies
  the launch target, not necessarily the final active session.

### Changed

- Pin the launch session ID instead of choosing a newly discovered session,
  and revalidate the target before exit actions.
- Make routing approval prompts more concise while retaining the work scope.

## [3.3.0] - 2026-12-10

### Known safety issues — session exit (still open)

- The session-exit issues listed under 3.1.0 remain unresolved. Do not
  launch or resume sessions through `copilot-s` until they are fixed.

### Added

- Add advisory Fusion pools for each role and a `p` → `w` workflow to
  preview and update project and local pools using verified evidence.
  Pools and per-agent profiles are not enforced by the CLI.
- Seed a local advisory pool on installation without overwriting an
  existing one; preserve managed pins and native `/subagents` settings.

### Changed

- Request Auto for shipped subagent routes while preserving user overrides.
  CLI documentation does not confirm that `model: auto` in agent
  frontmatter overrides a fixed parent model.
- Preserve menu `p` model recommendations and support explicit per-route
  return to Auto without claiming an unknown price comparison.
- Clarify that unknown Auto provider routing alone is not evidence that a
  third-party provider was selected; sensitive data still requires a
  verified safe route.

## [3.2.0] - 2026-12-09

### Known safety issues — session exit (still open)

- The session-exit issues listed under 3.1.0 are **not fixed** in this
  release. Do not launch or resume sessions through `copilot-s` until they
  are fixed.

### Added — conditional Fusion routing and model pools

- The orchestrator instructions and all eight agents now describe a
  conditional Fusion/HydraFusion policy: a per-role requested model pool and
  Auto profile (`efficiency`, `balance`, or `intelligence`). Fusion may only
  choose from the intersection of the role's pool and the models it offers;
  an empty intersection never broadens the pool.
- The pools are requested constraints, **not an active runtime allowlist**.
  Copilot CLI 1.0.123 does not document an enforceable Fusion allowlist or a
  per-agent Auto profile, so the existing effective routes stay in use and
  the unenforced restrictions are disclosed. No `/subagents` setting,
  frontmatter model, or `config/agent-routing.yaml` value is changed.
- Pools were re-evaluated on 2026-12-09 using official GitHub Copilot prices
  and Artificial Analysis FrontierCode 2.0 / Terminal-Bench 4.1 results via
  BenchLeader. They now include `claude-haiku-5.5` for cheap routes and
  `gemini-4-hydrogen` (only at verified `high`/`xhigh` effort),
  `gemini-4-neon` and `gemini-4-carbon` where scores and prices support
  them. OpenRouter-routed models are excluded.
- A router-preferred model outside the pool is accepted only when dated
  evidence shows it is at least as good as the reference model (the best
  launchable pool model) **and** its official input and output prices are
  each at most half; third-party-routed models are never accepted.
  Otherwise the pool is used.

## [3.1.0] - 2026-12-09

### Known safety issues — session exit

- Independent review identified unresolved risks of selecting the wrong
  session for deletion, recreating a deleted session, and losing reports
  during interruption. Do not launch or resume sessions through `copilot-s`
  until these issues are fixed.

### Changed — session exit

- Show the keep, rename, or delete prompt before completing session reports;
  report processing still finishes before the selected action is applied.

### Changed — menu `p` comparison context

- Add Opus to the reviewed FrontierCode leaderboard and show dated
  Terminal-Bench 4.1 comparisons as context only, without using that board
  to rank recommendations.
- Explain kept rows and counted source dates, and display bounded,
  read-only local agent cost aggregates with attribution and coverage
  caveats. Historical costs do not affect proposals.

### Added — `intermediate-coder` alternative implementer

- New custom agent `agents/intermediate-coder.agent.md` (`gpt-6.2-sol`,
  `high` effort, `default` context) for bounded, moderately complex work:
  multi-file changes following established patterns and bounded
  async/state handling. `coder` stays the routine default and
  `senior-coder` is reserved for genuinely complex/high-risk architecture,
  security and data-integrity work and escalations. The three are
  alternatives — exactly one implements a batch and owns its fixes; none
  is an extra sequential stage. Review (mandatory, independent), test
  ownership and the existing fix/review budgets are unchanged.
  Intermediate-coder authorship alone does not select the stronger Opus
  reviewer; the existing complex/high-risk rule still does.
- Menu `p` / `copilot-model-refresh.py` now evaluates eleven routes
  (eight custom agents); `intermediate-coder` works through the existing
  status `--instructions`, generated-instruction, native `/subagents`,
  override, pin, apply and reset machinery, and counts FrontierCode 2.0 /
  SWE Atlas v1.1 results like the other implementation routes. Its
  shipped `gpt-6.2-sol` baseline is not in the curated role catalog, so
  unless current official docs assess it, the route is kept and no
  replacement is proposed for it. Inserting the route renumbers the draft
  table rows from `senior-coder` onward, and an unfinished proposal or
  draft from before the upgrade is refused as stale (run `p` again).
- `copilot-task-report.py` infers `high` effort intent for
  `intermediate-coder` subagent windows.
- Run `scripts/update.sh` (or `scripts/install.sh`) after pulling so the
  new agent is installed.

## [3.0.0] - 2026-12-02

### Changed — benchmark scores in menu `p` explanations

- `Why (short)` now includes validated counted benchmark comparisons for
  drafted and kept routes, including considered and blocked candidates.
  Each comparison names the benchmark, both models, their scores and
  reasoning efforts, and whether it favours a model or is equal.
- Benchmark scores preserve up to four decimal places consistently in
  short explanations and full details. Recommendation and confirmation
  rules are unchanged.

### Changed — menu `p`: role-aware, dated third-party benchmark evidence

- Third-party results now influence suggestions only when they COUNT for
  the route (benchmark policy v2): a named benchmark that measures the
  route's role (FrontierCode 2.0 / SWE Atlas v1.1 for the implementation
  routes, SWE Atlas v1.1 Test Writing for `tester`, Terminal-Bench for
  `task`; nothing for reviewer/test-reviewer/planner/discovery, said
  explicitly), both models' reasoning effort stated and equal to the
  route's, both results dated within 90 days, each underlying run counted
  once and none contrary. The same verdict decides offering and drafting
  (`DRAFT_RANKING_VERSION` 2); aggregator composites never count.
- New reviewed source: BenchLeader's FrontierCode 2.0 (Artificial
  Analysis) leaderboard, which states each row's effort and result date;
  the comparison allowlist also reads SWE Atlas v1.1: Test Writing.
- Bundled citation-only research (never fetched, refreshed or counted),
  e.g. MultiAI's secondhand, vendor-reported Terminal-Bench 4.0 numbers.
- Every option and every considered-but-not-offered candidate shows what
  counted, each score's provenance, measured setup, result dates and why
  it counts or is context only. The registry digest (sealed in proposals)
  binds the policy version, the age cap and the relevance table.

### Added — change where a session appears in the list (menu `m`)

- New session-menu option `m`: pick one displayed session, enter an
  existing directory (absolute, relative, `~` or `~/…`), review the old and
  new list locations and type exactly `yes`. Only the `copilot-s` index
  (`~/.copilot-sessions`, last field now "list directory", defaulting to the
  workspace cwd) changes — Copilot's recorded working directory, files and
  conversation are untouched, and directory-scoped empty-session cleanup
  keeps using the recorded working directory. If the local list becomes
  empty, `a` must be chosen explicitly to enter the all-sessions view.

### Removed — RTK mode and all RTK-specific code

- **Launcher.** `copilot-s` has no RTK mode any more: no `--rtk` flag or
  special handling, no RTK preflight, `RTK_*` environment, session-local
  hook plugin (`bin/copilot-s-rtk-plugin/` deleted), publisher or
  `COPILOT_S_RTK_PLUGIN_DIR`; the `[normal mode]`/`Mode: normal` labels are
  gone. A `--rtk` argument is now just an unknown option passed to
  `copilot`. Menu `r` is now "Clean run reports (recoverable)".
- **Session reporter.** Only mode `normal` is supported: `start --mode`
  accepts only `normal`; `launch`, `finish` and `mark-outcome` refuse a
  record of any other mode before taking the run lock or writing anything;
  `session`/`compare` skip such records and report
  `unsupported_run_records`. The `preflight`, `rtk-publisher` and
  `rtk-publish-reconcile` commands, the hook-configuration scan, RTK
  statistics/savings, publication and reconciliation code are removed. New
  records no longer carry `capabilities.rtk_*`, `versions.rtk`, `rtk`,
  `baseline_notes` or `session.hook_session_ids`; JSON views drop
  `mixed_modes` and the normal-vs-RTK note. Normal schema v1 records and
  their lifecycle are unchanged.
- **Run-report cleanup and purge.** Only normal-mode runs are eligible;
  no export folder is read, moved or locked any more (lock order is now
  quarantine transaction lock → run lock). New batches contain `runs/` and
  `manifest.json` only. Existing normal-only batches keep working (same v1
  fingerprints; their empty historical `publications/` folder and null
  `pub_fp` fields are accepted and purged with the batch). A batch whose
  manifest records a run of an unsupported mode, a non-null historical
  field, or whose extra folder is not empty is refused as a whole by
  `restore`/`purge-preview`/`purge` and left untouched.
- **Installer/uninstaller.** The installer no longer has any plugin step.
  Install and uninstall share an exclusive lock
  (`~/.copilot-cli-toolkit/.uninstall.lock`: single-linked regular file,
  checked before and after `flock`, re-checked before every change; a
  replaced lock stops the run), and the installer refuses while an
  uninstall journal is pending. The installer leaves an unchanged
  destination as is, replaces a previous toolkit-managed file or symlink
  with `rm -f` (never recursively; a folder there is backed up instead), and
  creates new symlinks/copies (and the copy-once pricing configs) without
  replacing anything that appears meanwhile (`ln -s`, `O_EXCL`) — the
  install stops instead. `uninstall.sh` now runs
  `scripts/toolkit_uninstall.py`, which removes a manifest entry only when
  it is part of the current managed inventory and, with the identity
  recorded at plan time, an exact symlink to this checkout's source or a
  byte-identical copy: it is renamed (atomic no-replace) to a random name in
  its folder, verified again and deleted; anything unexpected is put back
  or kept and reported; every other entry — including leftover plugin files
  of older versions — is left in place with a diagnostic and stays listed.
  A journal written before the first change, and cross-checked on resume
  against the install manifest, this checkout's inventory and
  `backup-manifest.txt`, makes interrupted runs and failed restores
  resumable without removing a new file at a removed path (even with the
  same content) or touching a restored, created or edited destination
  (fixes a re-run after a partial restore deleting restored files).
  `--restore-backups` moves the backup itself back into an empty
  destination on the same filesystem (atomic no-replace rename; nothing is
  copied or written; the backup is consumed, its `backup-manifest.txt` line
  stays as history), verified against the identity recorded before the
  move — anything unexpected is moved back or reported, never deleted;
  anything already at the destination (including a dangling symlink), a
  cross-filesystem, missing, changed or misplaced backup is left for you to
  restore by hand. The installer gives every backup its own fresh folder
  (`backups/<ts>-<random>/`, no same-second overwrite), binds every copy to
  a pending placement record with its inode (after an interrupted copy the
  next run stops and names the path for you to clean up — the leftover is
  never removed, modified or backed up as your original automatically), and
  drops a path from the manifest when something else appeared there.
  `backup-manifest.txt` is never
  modified; `--dry-run` writes nothing. Accepted residual risks: a
  concurrent process running as you could replace an entry between
  uninstall's last check and its delete, or replace the lock file so one
  step of a second run overlaps.
- **Not touched on disk:** existing run folders (including any data older
  versions kept in their `raw/` folders), any other folder below
  `~/.copilot`, both quarantines, install manifests and backups.

### Changed — menu `p`: one numbered draft mapping table, accept all/some rows, repropose rows (model-live-refresh-c4)

- **Draft table first.** Balanced menu `p` now runs
  `copilot-model-refresh.py propose --review --draft`: after the normal
  official pricing/capability refresh and the allowlisted third-party
  fetch, ONE compact numbered table lists all ten routes (row number =
  fixed route order) with current model/effort, a DRAFTED change or keep,
  blended price change, short basis, alternatives count and status
  (pinned/kept/draft/ACCEPTED/check). On a normal wide terminal it is a
  column table (price/basis/status cells wrap; model cells never do); only
  a terminal too narrow for that gets one block per row; colour/no-colour rules are unchanged. Every later step is
  cache-only. The draft is a proposal only — nothing is selected.
- **Draft ranking (versioned, among each route's already-gated options
  only).** Alignment (same model back at the baseline effort/context);
  then the ONLY option fresh third-party metrics at the route's exact
  stated levels favour (none lower, no aggregator disagreement); then, only
  when no comparable metric separates the two models, a documented official
  differentiator at identical official rates (both tiers on long_context
  routes, never imputed), else the cheapest >= 10% official saving,
  labelled "Savings (price only)" — never a quality claim. Adverse/mixed
  comparisons, several favoured options and documented advantages at
  another price are never drafted automatically; they stay reachable via
  `o`, labelled as tradeoffs. Gates, pins, the 10% rule and the current
  fallback are unchanged.
- **Commands.** `a` accept all draft changes; `a 1,3` accept only those
  rows (other unaccepted drafts kept); `k 1,3` keep; `r 1,3` repropose
  those rows with their next ranked candidate never shown before (`r`
  repeats on the remembered rows; exhausted rows are kept with the reason;
  no cycling); `o` / `o ROW` list alternatives, `o ROW.K` drafts one; `d`
  details; `q`/Enter/EOF cancels (never accepts). New helper command
  `draft --proposal-id ID --do CMD` (exit 5 = not accepted, nothing
  changed).
- **Checks only for accepted rows.** The existing `/model` availability and
  exact-level questions now cover only ACCEPTED rows; an answer that rules
  out a model re-drafts only the rows using it (back to the table for
  re-acceptance) and keeps every other row and answer. The final view
  offers exact `yes` (apply), `e` (edit the table again) or anything else
  (cancel).
- **Safety.** Proposal format 5 seals the draft state (ranking version,
  phase, step counter, remembered rows, per-route decision/identity/basis/
  shown history); it is strictly validated and re-derived on every
  command, the sealed selection must equal the accepted rows, `apply`
  refuses an unaccepted or still-pending draft, `select` refuses drafts,
  older formats are refused. Nothing is written to routing, settings,
  pins or availability files before the final `yes`. New machine line
  `DRAFT<TAB>choose|verify|final|none<TAB>open<TAB>accepted` (no
  `ALTERNATIVE` lines for drafts); `copilot-s` validates it per phase and
  fails closed. The cost-led policy and the plain
  preview/propose/select/review/apply contracts are unchanged.

### Changed — menu `p`: balanced options (nothing preselected), automatic third-party comparisons, compact colour overview (model-live-refresh-c3)

- **Balanced policy (new default).** `copilot-model-refresh.py propose` /
  `preview` (and menu `p`) no longer propose any change automatically.
  Per unpinned route they offer numbered options among models passing every
  official gate: every eligible model at least 10% cheaper (not only the
  cheapest), and not-cheaper models with a documented official
  differentiator or a fresh reviewed third-party comparison of that exact
  pair reporting a higher score on at least one comparable metric — only
  when the page states both models' effort and it equals the route's
  levels (otherwise the scores are context only). A route whose
  effort/context drifted from its shipped baseline is flagged and, when
  possible, gets a same-model alignment option. Nothing
  is preselected; you choose by number (at most one per route), confirm what
  is unverified about your choice, then type `yes`. The legacy behaviour is
  `--cost-led` (menu `p`: `COPILOT_MODEL_REFRESH_POLICY=cost-led`).
- **Third-party comparisons (automatic, reference only).** New library
  `bin/copilot_model_benchmarks.py` (installed next to the helper) GETs a
  fixed, reviewed list of public comparison pages (initially BenchLeader
  and BenchLM pages for claude-sonnet-5.5 vs gpt-6.1-terra and gpt-6.1-sol
  vs gpt-6.2-sol) on every propose/preview: fixed hosts, public-IP-only
  DNS check with a pinned connection, TLS verified, redirects refused,
  timeouts, shared deadline, 1 MB cap, no cookies/auth/query/user data.
  Strict versioned parsers verify page identity, date and allowlisted
  metrics (unknown stays unknown); effort is recorded only where stated.
  Cached in `model-refresh/benchmark-evidence.json` (reused 5 min, fresh
  24 h, older = reference only). Shown per option with source, date,
  effort/harness, metrics as reported, disagreement disclosures and
  cautions; never a gate, never averaged, third-party prices never read.
  Switch off with `--offline` or `COPILOT_MODEL_REFRESH_BENCHMARKS_FETCH=0`.
- **Compact output.** A change-first overview (sources, every route,
  options with official rates, third-party evidence, coverage, next step)
  replaces the ~300-line report, which is now the details view:
  `--details`, new read-only `details [--proposal-id ID]` (cached copies
  only), or `d` at the menu `p` prompt. Semantic colour only on a terminal
  (`NO_COLOR`/`TERM=dumb` disable it; machine lines never coloured);
  `copilot-s` decides colour/width from its own terminal and forwards
  `COPILOT_MODEL_REFRESH_COLOR` and `COLUMNS`. Text wraps without breaking
  model IDs, prices or warnings.
- **Safety.** Proposal format 4 seals the policy and binds the third-party
  cache/registry digest; `select`/`review`/`apply` stay cache-only and refuse
  on any change; older proposals are refused. `select` replaces the earlier
  selection. Menu `p` re-offers the renumbered options (max 3 rounds) when a
  `/model` answer drops a selection. Machine-line formats are unchanged.

### Changed — menu `p` asks about the proposed models instead of a full `/model` inventory (model-live-refresh-c2)

- `copilot-model-refresh.py propose --review` (used by `copilot-s` menu `p`)
  may propose a candidate blocked ONLY by unverified availability or an
  unverified exact reasoning level, marked TENTATIVE; all other gates
  (fresh pricing, official Copilot CLI support, Category, task area,
  1M context, pins, the 10% rule, no automatic premium) are unchanged. It
  prints the mapping table first, then each proposed model once (routes,
  needed levels, price, rationale) and the machine lines `CHECK`, `LEVEL`,
  `REVIEW` and `SELECTED`.
- New `review --proposal-id ID (--available-all | --unavailable IDS)
  [--level MODEL:EFFORT=yes|no]`: answers only the displayed items, keeps
  them sealed inside a new proposal (new id, same expiry, same frozen
  inputs; nothing re-fetched) and recomputes the mapping. Unavailable models
  are excluded for the rest of the run even if an older record lists them;
  a "no" level excludes that model where the level is needed (never
  downgraded). Answers are never saved to `verified-models.json` or
  `user-config.json`. `apply` refuses a proposal with anything pending.
  Proposal format 3.
- `copilot-s` menu `p`: "Are all these proposed models available in
  /model? [y/N]"; on No you name the unavailable ones from the list
  (validated, re-asked; Enter/EOF cancels), plus y/N per unverified exact
  level; repeats (bounded) until nothing is pending, then offers optional
  alternatives once (a selected one is checked the same way) and asks for
  the separate exact `yes`. The `v` full-inventory recorder is no longer
  part of the menu; `copilot-model-refresh.py record-verified` remains.
  Malformed machine lines fail closed. Help, README and architecture docs
  updated.

### Added — live official model capabilities, full model list and optional alternatives in menu `p` (model-live-refresh-c1)

- `copilot-model-refresh.py` now fetches, in the same run as the price
  refresh, the official `supported-models` (model list, 1M-context /
  configurable-reasoning table, per-client table) and `model-comparison`
  ("Recommended models by task") pages from two fixed docs.github.com
  article-body URLs: stdlib HTTPS GET with certificate verification,
  every redirect refused, 10 s / 20 s / 2 MB bounds, and a verified
  system-curl fallback only after a Python certificate-verification error.
  A strict, versioned table parser (octicon `aria-label`s, footnote and
  markup stripping, character allowlist) produces a dated evidence snapshot
  in `model-refresh/capability-evidence.json` (URL, fetch time, content
  SHA-256, parser version; reused 5 min, usable 3 days / 7 days). Layout
  changes, missing columns, conflicting rows or unknown values become
  unknown with a warning; failed fetches keep the last valid copy; stale
  or unknown evidence never authorizes a change. Disable with
  `COPILOT_MODEL_REFRESH_DOCS_FETCH=0`, `COPILOT_TASK_REPORT_PRICING_FETCH=0`
  or `--offline`; an injected pricing test transport without a capability
  transport never causes live traffic (`CAPABILITY_FETCHER` hook).
- Per model and field, fresh official evidence is used first and the dated
  catalog (`config/model-role-catalog.json`, now documented as fallback,
  not allowlist) second. A live value differing from the shipped catalog is
  shown as a note; one contradicting the local overlay fails closed. Models
  absent from the static catalog (e.g. GPT-6.2 Sol) are assessed from the
  live pages when they document every needed fact. An expired shipped
  catalog no longer blocks all routes when every live section is fresh.
- New "All models in view" section: union of pricing, live pages, catalog,
  your verified records and current routes, including unpriced or
  undocumented models as unknown, with price, task area, 1M context,
  reasoning, Copilot CLI support, evidence basis, NEW/not-in-catalog tags
  and your availability (verified / not verified / not in your complete
  list). It states explicitly that it is not your account's model list.
- Optional alternatives per route: eligible, same official task area, not
  ≥ 10% cheaper, and only with a concrete documented differentiator versus
  the current model (Copilot CLI listing, route task area, 1M context on
  long_context routes, configurable reasoning — never Category, newness or
  price). Shown with $ and % blended price change (both tiers on
  long_context routes), source, the official "Excels at" text labelled as
  the vendor's description, and limits. Same-task-area models that are not
  offered are listed with the reason. The cost-led 10% rule is unchanged.
- New subcommands: `select --proposal-id ID --choose N[,N]` (re-derives
  everything cache-only and writes a new frozen proposal including the
  chosen alternatives; one per route, replacing that route's cost-led
  change) and `record-verified` (interactive, terminal only: model IDs,
  complete/partial, and reasoning levels you saw in `/model`; saved to
  `model-refresh/verified-models.json` only after an exact `yes`; levels
  not re-entered keep their original date; `user-config.json` is never
  written). Availability = any fresh list (user-config or recorded);
  same-date level disagreements are unknown.
- `propose` machine lines: `ALTERNATIVE<TAB>n<TAB>route<TAB>model` and
  `VERIFY<TAB>needed`; with alternatives but no default change it exits 3
  and still prints a `PROPOSAL` id for an explicit selection. Proposals are
  format 2 with digests of the verified record, capability evidence and
  pricing snapshot plus an evidence digest; `select`/`apply` refuse on any
  change, an older-format proposal, overrides that differ from the
  re-derivation (tampering) or an already-applied id (replay). The capability
  and pricing digests bind the parsed evidence itself (every section, model
  and rate), not only source ids. Proposals are sealed with an HMAC keyed
  by a private random `model-refresh/.proposal-key` (0600); any edit,
  a future creation time or an expiry other than creation + 15 min is
  refused. Models seen only in a stale cached page stay listed as unknown
  (facts never used).
- `copilot-s` menu `p`: optional `v` (record `/model` facts, then one
  re-evaluation) and an optional numbered alternative selection (Enter =
  none, never pre-selected) before the unchanged exact-`yes` confirmation;
  a no-op proposal with nothing selected is discarded. `--help` updated.
- Docs: README menu `p` section (steps, evidence limits, privacy, machine
  lines), docs/architecture.md section 4.

### Added — permanent purge of one quarantine batch (menus `x` and `r` → `4`, quarantine-purge-c1)

- New shared stdlib engine `bin/copilot_quarantine_purge.py` (a library,
  installed next to the cleanup helpers by `scripts/install.sh` for both
  symlink and `--copy` installs; removed by `uninstall.sh` with the other
  managed files). Both helpers load it lazily from their own real
  directory; existing subcommands do not need it.
- New subcommands in `copilot-session-cleanup.py` and
  `copilot-report-cleanup.py`: `purge-list` (read-only;
  `PURGEABLE<TAB><batch>`), `purge-preview --batch B` (read-only exact
  inventory, estimated reclaimable space = Σ `st_blocks`×512, snapshot;
  `PURGE_SNAPSHOT<TAB><kind><TAB><batch><TAB><digest>` or
  `PURGE_INELIGIBLE<TAB><batch>`), and `purge --batch B [--snapshot D]`
  (interactive, `/dev/tty` only, exact phrase
  `PURGE <sessions|reports> <batch> <12-hex snapshot>`, 120 s, no
  yes/force bypass). Existing commands, flags and machine lines are
  unchanged.
- Only fully settled batches (every entry `moved`/`skipped`, ≥1 moved,
  payload fingerprints unchanged, nothing extra) of plain private single-link
  files on one mount, with nothing open per a system `lsof`, can be purged.
  The plan is rebuilt under the quarantine's existing lock (session-list
  lock / `.transaction.lock`) and must match the confirmed snapshot before
  the first deletion; a journal `<quarantine>/.purge/<batch>.json`
  (`started` → `complete`/`partial`) is written first and kept.
  Bottom-up descriptor-relative deletion of inventoried entries only, with
  identity and parent-binding re-checks; stops at the first discrepancy.
- `copilot-s`: new menu `x) Permanently purge a quarantined-session batch
  (irreversible)` in the session list and the no-sessions menu (listed, not
  in the short prompt), and `4)` in the `r` submenu (prompt unchanged). Never
  launches Copilot.
- Changed: session `restore` now performs its moves under the session-list
  lock; both `restore` commands refuse a batch with a purge journal (checked
  before the plan and again under the lock); both `list` commands append
  `[permanent purge started: not restorable]` to such batches (machine
  lines unchanged).
- Limitations: macOS and Linux only; estimate only (APFS clones/snapshots,
  open files); not secure erasure; a hostile same-user swap between the
  final check and `unlink(2)` cannot be excluded portably; Linux
  `chattr +i`/ACLs are not inspected (would stop the purge part-way).

### Added — recoverable cleanup of run reports and private RTK data (menu `r`, rtk-report-cleanup-c1)

- New `copilot-s` menu option `r) Clean run reports and private RTK data
  (recoverable)`, in the session list and in the "No saved sessions found"
  menu. Its submenu previews then quarantines, lists batches, or restores a
  batch; every outcome returns to the menu and never launches Copilot.
  Existing `n`, `p`, `c`, `q` are unchanged.
- New helper `bin/copilot-report-cleanup.py` (stdlib only; installed next
  to `copilot-s`; override with `COPILOT_REPORT_CLEANUP_HELPER`):
  `preview [--include-recent]` (read-only; creates no file, folder or
  lock), `apply [--include-recent]` (exact previewed `CANDIDATE` lines on
  stdin), `list`, `restore --batch B [--yes]` (read-only plan without
  `--yes`). No purge command in that cycle (added later by
  quarantine-purge-c1, above).
- Scope: finalized per-launch run reports of ALL workspaces under
  `~/.copilot/session-reports/runs/<run-id>/` — whole folder, including the
  private `raw/` data (RTK history DB, tee/recall, Copilot usage file) —
  and, for RTK launches, the matching publication
  `~/.copilot/copilot-s-rtk-export/v1/runs/<run-id>.json`. Never touches the
  global RTK database, Copilot session-state/logs/OTEL files, orphan
  publications or a custom `COPILOT_SESSION_REPORTS_DIR` (refused).
- Strict eligibility: `completed`/`copilot-error`/`interrupted` with a
  consistent state/outcome/exit code, schema v1 (integer), valid ordered
  timestamps, finalized and unchanged for 24h (explicit opt-in for recent
  runs); incomplete, report-failure, preflight-failed, unknown and malformed
  runs are always kept. Plain private bounded trees only; a system `lsof`
  must report every file/folder and the publication closed.
- Apply re-validates under the transaction → reconcile → run → capacity
  locks, then moves (atomic no-replace rename, same filesystem) the
  publication and the run folder into
  `~/.copilot/copilot-s-report-quarantine/<batch>/` with a durable
  manifest. Nothing is deleted and **no disk space is freed**.
- Restore requires unchanged quarantined data and absent original paths
  (no overwrite or merge); the run folder returns before its publication.

### Changed

- `copilot-session-report.py`: start-up reconciliation re-lists run folders
  while holding its lock before sweeping publications whose run folder is
  gone, so a run restored meanwhile keeps its publication. No change to
  records, publication schema, cadence or capacity eviction.
- Installer installs `copilot-report-cleanup.py`; the uninstaller leaves
  `~/.copilot/copilot-s-report-quarantine` untouched.

### Added — automatic per-launch RTK publication for external viewers (copilot-s-rtk-c1)

- `copilot-s --rtk` launches now publish a small numeric file per launch
  automatically to `~/.copilot/copilot-s-rtk-export/v1/runs/<run-id>.json`
  (schema `copilot-s.rtk-launch` v1; ≤ 16 KiB; `0700` folders, `0600` files,
  atomic replace after exact-contract validation; unsafe folders/files are
  refused, never repaired). One independent file per launch, so parallel,
  resumed and multi-launch sessions never overwrite each other; nothing is
  merged or summed. Run ids, record state (`active-unfinalized` /
  `finalized`), launch kind, timestamps (`published_at` distinct from
  `measured_at`), the session link with its proof label or `unknown`, and RTK
  availability/measurement kind/numeric statistics only (signed
  `total_saved`, finite `avg_savings_pct` that may be negative). No commands,
  prompts, output, paths, error text or costs. Replaces the unreleased manual
  `export-rtk` command and its fixed `v1.json` (removed; an existing file is
  ignored).
- **While a launch runs:** copilot-s starts the launch's own background
  publisher (`copilot-session-report.py rtk-publisher`, internal) right
  before Copilot and stops it (SIGTERM to its process group, ≤ 5 s, then
  SIGKILL) and reaps it right after Copilot exits, before finalization and
  on exit. It republishes about every 30 s (first after ~2 s) with at most
  one bounded `rtk gain --format json` at a time (re-validated recorded
  binary, private `RTK_*` paths only, 15 s / 1 MiB, cancellable), exits when
  its parent is no longer the launcher (`getppid`), ignores Ctrl-C meant for
  Copilot, and writes under the run lock only while the record is not
  finalized. A failed measurement leaves the previous file untouched (no
  fresher timestamp is invented). Not started for normal-mode launches or
  when the RTK start/preflight fails; the existing environment isolation,
  binary identity checks and launch cleanup are unchanged.
- **At finalization:** `finish` publishes the statistics it stored (no extra
  RTK run) while still holding the run lock; failures never change the run
  record, output or exit status.
- **Historical backfill:** every launch with a report runs one bounded,
  resumable reconciliation slice at `start` (≤ 256 run folders probed by
  metadata after a persisted cursor, ≤ 32 records loaded, ~1 s, non-waiting
  lock; never runs RTK): finalized RTK runs from the last 14 days are
  (re)published from stored records (backfill never evicts and adds files
  only below 128); publications not rewritten for 14 days, of non-publishable
  records or (default reports root) of deleted run folders are withdrawn.
- **Capacity:** at most 256 publication files, all writes serialized by a
  capacity lock. A live publisher or `finish` write that needs a new file at
  the cap evicts the oldest contract-valid finalized publication(s) (by
  `finalized_at`) from the sanitized cache; active publications are never
  evicted (all 256 active: the write fails closed). Run records and reports
  are never touched.
- Session links are stricter than run-record links: only
  `launcher-selected-resume` or `single-conversation-id-in-own-otel-file`.
  Active runs: the run's own hook log and own per-run OTEL file, read
  incrementally (no-follow, descriptor-checked, not group/world-writable,
  ≤ 64 MiB, complete lines only; an unusable file stays unusable).
  Finalized runs: the stored confirmed link with one of those bases, its
  stored evidence counters and OTEL/hook diagnostics (strict, never
  defaulted to 0) and a fresh secure hook-log scan must all agree; a stored
  `unique-new-session-dir` basis is published as `unknown` (known
  limitation). A confirmed link that becomes unknown is republished as
  `unknown`.
- Launches already running from an older copilot-s have no publisher
  (reopen or resume them through the updated launcher); they are published
  once finalized.
- Internal: the RTK gain summary parser is shared by finalization and the
  publisher (`parse_gain_summary`); `run_lock` takes an optional wait;
  finalization output is unchanged.

### Added — per-launch session reports and opt-in RTK mode (rtk-session-reports-20261118-c1)

- New `bin/copilot-session-report.py` (stdlib): every `copilot-s` launch,
  normal or RTK, gets a metadata-only run record under
  `~/.copilot/session-reports/runs/<run-id>/run.json` (0700/0600, atomic,
  per-run lock): mode, state (`incomplete` → `completed` / `copilot-error`
  / `interrupted`, or `report-failure`), exit code, wall clock, exact
  session link or `unknown` with a reason, versions, OTEL calls/tokens and
  summed model time from the launch's own OTEL file (deduplicated by
  trace/span id), an estimated cost priced once with the existing
  cache-only official snapshot and frozen, Copilot's own
  `--usage-output-file` summary (numeric fields only, shown separately), and
  an explicit `task_outcome` (`mark-outcome`; never inferred from exit 0).
  Read-only `launch`, `session` and `compare` commands (text/json) and
  `copilot-s --session-report SESSION_ID`. Task reports, their CLI and
  schema are unchanged; no historical backfill.
- `copilot-s --rtk` (per launch, never persisted): exactly RTK 1.2.0; refuses
  to launch when RTK user config/filters/trust store or an existing
  `rtk hook` Copilot configuration could alter results; clears inherited
  `RTK_*` variables and isolates RTK's database, tee, recall and pipeline
  directory in the run's private folder; loads the session-local
  `bin/copilot-s-rtk-plugin` hook via `--plugin-dir` (never installed as a
  Copilot plugin). The hook rewrites only allowlisted plain test/build
  commands to exactly `rtk <command>`, never approves anything (Copilot
  permissions unchanged), and denies an allowlisted command if RTK fails.
  RTK statistics come only from the run's own database; the value of
  avoided tokens is an explicitly approximate one-exposure estimate at
  the run's official input rate(s) (range for several models, `unknown`
  without a priced call; output growth is disclosed, never a saving).
- Token fields a span did not report are recorded as unknown with per-field
  coverage (never a measured 0); the RTK value estimate is `partial` and
  names unpriced models when some calls have no known rate; RTK-mode
  preflight also refuses hook-configuration candidates it cannot verify
  (symlinks — never followed —, non-regular, unreadable or oversized
  files); a malformed RTK hook answer denies the command; an invalid or
  deeply nested Copilot usage file is reported unavailable without
  affecting the rest of the run record.
- RTK mode also inspects (never modifies) caller `--plugin-dir` plugins and
  refuses ones that run `rtk hook` or cannot be verified; the hook denies an
  allowlisted command when RTK asserts its own permission decision; invalid
  native usage values make that summary `partial`/`unavailable`.
- RTK-mode preflight checks every file of installed plugins (bounded,
  symlink-safe, depth/size caps refuse) and the project hook configuration
  of the directories the session will actually run in (menu/`--resume=ID`
  recorded directory, `-C DIR`, launch directory); it refuses when that
  directory cannot be determined (`--worktree`, `--connect`, `--continue`,
  bare `--resume`), and normal mode then records a baseline note. Project
  checks also cover `.github/copilot/settings*.json`, every `--add-dir`
  directory, and the real path (and its git root) of symlinked directories.
- OTEL export files are now named
  `copilot-otel-<YYYYMMDD-HHMMSS>-<run-id>.jsonl` (same `copilot-otel-*`
  pattern), so concurrent launches never share a file.
- Normal launches now also pass `--usage-output-file` into the run's
  private folder unless the caller supplied one (then left untouched).
- `scripts/install.sh` installs the helper and the plugin files
  (symlink/copy, manifest-managed); `scripts/uninstall.sh` removes them,
  prunes the plugin directories only if empty, and never touches session
  reports or their private raw folders (no automatic retention/deletion).

### Changed — cost-disciplined orchestration (delivery-coordination-20261117-c1)

- `instructions/copilot-instructions.md` gains an *Efficient orchestration*
  section: the main session answers small questions and follows a single
  continuous investigation directly, may make genuinely trivial edits
  itself when the handoff costs more than the edit (main-authored code
  edits still get the independent reviewer pass), and delegates only
  substantial context or demonstrable net savings — tiny lookups, status
  checks and one-line commands are no longer pushed to the built-in `task`
  route by default. The small/casual `coder` route is now the *default*
  (not mandatory-for-everything) route; its model/effort/context are
  unchanged. Implementers get one complete bounded batch, tests run before
  one broad review of the whole batch, parallelism is limited to
  independent reads/non-overlapping writes, and only significant
  correctness/security/safety/data-integrity/regression findings consume
  fix rounds (optional polish is deferred unless requested).
- Budget exhaustion keeps the existing 1 + 3 limits per work item across
  sessions and now produces one actionable escalation with explicit choices
  (accept as-is, authorize a targeted extension, stop), then waits: no extra
  round, automatic new cycle, budget reset or reminder loop without explicit
  user authorization, and no completion claim while waiting.
- Delivery is judged by completion, cost, elapsed time and confirmed
  material defects/regressions, not agent count or self-reported quality.
  The handoff manifest gains an optional `Feature:` field and a new
  *Recording feature delivery* subsection applies to meaningful
  multi-agent features only.
- Agent role bodies (no frontmatter change) reflect batching, required vs
  optional finding triage, regression evidence, and single escalation.
  `config/agent-routing.yaml` adds a policy-only
  `task_routing.orchestration_policy` block; every model/effort/context
  mapping is unchanged.

### Added — feature delivery tracking and per-call ledger (delivery-coordination-20261117-c1)

- Ingest now also keeps an additive, versioned per-call ledger in the task
  JSON (`feature_usage`, schema v1) keyed by session id + `traceId` + the
  chat span's own `spanId`, with minimal usage data and the official price
  result frozen at ingestion (or the unpriced reason); `invoke_agent` spans
  are kept as observed invocations. Calls without stable ids are counted
  per reason, repeated keys are never ledgered twice, and usage already on
  a task is frozen as an unsplittable pre-ledger baseline (no backfill).
  Existing totals, cost, attribution and review semantics are unchanged.
- New `copilot-task-report.py record-delivery --input FILE`
  (`copilot-task-report.delivery-record` v1): started / completed /
  cancelled lifecycle per feature cycle plus confirmed material
  `defect-confirmed` / `regression-confirmed` findings with stable ids.
- New read-only `copilot-task-report.py feature-calls --task T --session-id S`
  (JSON listing of ledgered calls and invocation groups; with selectors and
  `--feature-id/--cycle-id` it prints a ready-to-save payload) and
  `record-feature-usage --input FILE`
  (`copilot-task-report.feature-usage-record` v1), which links exact call
  keys or direct-invocation groups to one started cycle after re-checking
  the previewed count and sha256.
- Reports gain a *Feature Delivery* section (only when such records exist):
  per-cycle/per-feature status, wall-clock elapsed, linked calls and their
  frozen estimate (partial/unpriced labeled), linked model-call time,
  recorded confirmed defects/regressions, and a ledger coverage table that
  reconciles with the Summary. Legacy reports are unchanged. No new
  executable is installed; the existing helper carries the commands.
- `record-delivery` and `record-feature-usage` only add to a task file that
  an ingest already created; they never create a task.
- Ingest no longer aborts on a usage attribute it cannot convert
  (NaN/Infinity, non-numeric strings, oversized values) or on non-finite
  span times. OTEL and events.jsonl line readers now skip any malformed
  line (including integers too long for Python's JSON parser, invalid
  UTF-8 and excessively nested JSON) instead of failing the whole ingest
  and leaving the cursor stuck. Newly ingested calls whose raw usage count is present but not
  a strict count (boolean, numeric string, fraction, negative, unsafe huge,
  NaN/Infinity, non-numeric) are now recorded as unpriced with the new
  reason "a usage count in telemetry is not a valid count …" instead of
  being priced from a guessed value, and are not ledgered (they appear as
  unallocated, invalid usage). The legacy token aggregates keep the previous
  lenient conversion (unconvertible values count as 0), so totals may
  include such normalized values; non-finite span times are treated as
  unknown. Missing optional attributes, the missing input/output reasons,
  and every estimate recorded before this change are unchanged (never
  repriced).

### Added — subagent model refresh from current prices (model-refresh-20261116-c1)

- New `copilot-s` menu `p) Refresh subagent models from current prices`,
  also offered when there are no saved sessions (that screen now waits for
  Enter/`n` to start a new session, `p`, or `q` instead of launching
  immediately; `p` never launches a session). It runs the new
  `bin/copilot-model-refresh.py` (`status`, `preview`, `propose`, `apply`,
  `discard`, `reset`), shows current vs proposed model · effort · context for
  ten routes (seven agents, small/casual coder, stronger reviewer, built-in
  `task`) with official per-1M rates, snapshot id/age, reasons and evidence,
  and applies only after an exact `yes` (default No), then prints the final
  effective routing and waits for Enter before returning to the menu.
- Fit comes from the new dated, sourced `config/model-role-catalog.json`
  (official Category, Task area, extended-capability and Copilot CLI client
  labels transcribed from docs.github.com on 2026-11-16; expires
  2027-02-14). Unassessed models are listed, never assigned; replacements
  also need the user's verified `available_models` list, the route's
  specific reasoning level verified for the model (source-backed catalog
  `reasoning_levels` — none shipped — or the user's dated
  `verified_capabilities`; unknown fails closed), and a ≥ 10% saving under a
  disclosed blended workload mix (Default tier, plus the above-threshold
  tier for `long_context` routes). Stale/unknown/unpriced → keep. The table
  states up front that fit is categorical, not measured or equal quality;
  user-fixable blocks end with an ACTION REQUIRED block and a config
  example (always on a first run). An existing managed override whose
  evidence becomes unavailable/stale is kept with its reason (never
  reverted or re-selected); an unpriced current model is always kept;
  catalog origins with future-dated or inconsistent review/source dates
  authorize nothing; all entered dates use the local calendar date.
- The orchestrator reads routing live via the new read-only
  `copilot-model-refresh.py status --instructions` before each toolkit
  delegation; fields set in `/subagents` print as `OMIT` (left out of the
  task call) and are never frozen into the generated instruction or
  `effective-routing.json`, which exist only while a managed override or
  user-config pin exists. Interrupted-apply journals are validated (known
  targets, matching backups inside the tool's backups folder) before any
  rollback and are never deleted when untrustworthy.
- Local-only, two-phase, journaled apply: frozen proposal digests, refusal
  on concurrent edits, backups, rollback/crash recovery. Writes managed
  `subagents.agents.<agent>` fields in `~/.copilot/settings.json` (effective
  override values with user-config pins applied; never a user-set
  `/subagents` value), a generated personal instruction
  `~/.copilot/instructions/copilot-toolkit-model-routing.instructions.md`,
  and state under `~/.copilot/model-refresh/`. Shipped routing defaults,
  agent frontmatter and tests' expected defaults are unchanged; the shipped
  instructions gain a directive to read `status --instructions` live before
  each toolkit delegation (generated table as fallback).
- `copilot-task-report.py`: new `refresh_official_pricing_now()` (explicit
  refresh: skips the 24h TTL and 1h failure backoff, reuses a snapshot under
  5 min old, otherwise the same fetcher/validation/cache); the parser now
  records optional per-model `category` / `release_status` labels
  (validated when present; older caches stay valid; never used for
  pricing).
- Installer links/copies `copilot-model-refresh.py` and the catalog;
  uninstall/update never touch model-refresh state (run
  `copilot-model-refresh.py reset --yes` before uninstalling).

### Added — opt-in cleanup of recent empty sessions (recent-empty-option-20261113-c1)

- Menu `c` now first asks whether to also include recent empty sessions
  (created or changed within the last 24h), default No. Opting in passes
  the new `copilot-session-cleanup.py --include-recent` flag to both
  `preview` and `apply`; it waives only the 24h minimum age (timestamps must
  still not be in the future) and keeps every other eligibility, activity,
  fingerprint, lock, and no-replace check. Previewed candidate lines carry
  an `include-recent` marker and `apply` refuses any preview/apply mismatch
  before moving anything; the batch manifest's `scope` records
  `include_recent`. The preview warns that a recent empty session's origin
  is unknown and that a race with a starting Copilot is accepted because
  quarantine is recoverable. The exact `yes` confirmation is unchanged;
  `list`/`restore` and existing batches are unaffected.

### Fixed — empty-session cleanup recognizes the empty session scaffold (empty-scaffold-fix-20261113-c1)

- `copilot-session-cleanup.py` (menu `c`) kept never-used sessions whose
  directory also held Copilot's empty scaffold, reporting them as "has
  session history or other files". It now also accepts exactly
  `workspace.yaml` plus the complete, untouched scaffold (empty regular
  `.workspace-fork.lock`, empty `files/` and `research/`, and
  `checkpoints/` with only the header-only `index.md`), verified through
  no-follow descriptors (owner, type, single link, exact bytes). Partial or
  modified scaffolds, symlinks, extra entries, and any history are still
  kept. The preview fingerprint now covers every scaffold item and is
  re-checked before and after the move and on restore; the open-file check
  includes the scaffold paths. Workspace-only fingerprints are unchanged,
  so existing quarantine batches still restore.

### Added — recoverable empty-session cleanup (cleanup-empty-sessions-20261113-c1)

- New `copilot-s` menu option `c) Clean up empty sessions (recoverable)`
  backed by the new stdlib helper `bin/copilot-session-cleanup.py`
  (installed next to `copilot-s`). It previews never-used sessions in the
  listed scope (only an unnamed `workspace.yaml`, older than 24h, not open
  per `lsof`, no session-list alias), asks for an exact `yes`, re-validates
  each previewed session, and moves it to `~/.copilot-s-quarantine/<batch>/`
  with a durable manifest. Nothing is deleted; `restore --batch <batch>`
  moves sessions back. Copilot's native session index is not modified.
- `~/.copilot-sessions` rewrites by `copilot-s` and the helper now take a
  shared `flock` on `~/.copilot-sessions.lock`; if it is busy the index is
  left unchanged (a delete is cancelled) instead of rewritten unlocked.

### Fixed — new-session names (session-name-20261112-c1)

- Pass prompted names through Copilot's native `--name` option at launch
  (verified on CLI 1.0.109), instead of saving only a wrapper index alias
  after exit. Preserve explicit caller naming/session-selection options
  and do not reapply the prompted name over a later in-session rename.

### Fixed — official pricing image-table compatibility

- Exclude the explicitly recognized non-chat `Image generation models`
  table from official chat pricing snapshots; image generation remains
  unsupported and unpriced. Malformed chat tables still reject the whole
  refresh. TLS verification, secure curl fallback, cache expiry, and retry
  policies are unchanged.

### Changed — model routing defaults, Auto Balance, per-agent attribution

- `copilot-s` now launches Copilot with `--model auto --auto-tier balance`
  (was the Efficiency tier); caller `--model`/`--auto-tier` options are
  still stripped so they cannot override it.
- Routing cycle `sol-medium-20261028-c1`: `coder` uses
  `gpt-6.1-sol`/`medium` (default context) for the quality-first default;
  its small/casual override moves from Luna to
  `gpt-6.1-terra`/`low` (default context). This is a conservative
  recommendation, not a local benchmark result. Artificial Analysis task
  cost figures are not Copilot bills or evidence of coding/review quality.
  `tester` uses `gpt-6.1-sol`
  (`xhigh`, default context); `test-reviewer` moves to
  `claude-sonnet-5.5` (`high`, long context) so Opus 5.5 stays reserved for
  `senior-coder` and the stronger reviewer override. `discovery` and the
  built-in `task` route stay on `gpt-6-luna` (`low`). Other routes are
  unchanged.
  Synchronized across `config/agent-routing.yaml`,
  agent frontmatter, instructions, and README.
- Task reports now attribute model calls to agents through explicit OTEL
  trace context only: a `chat` span's own `parentSpanId` naming an
  `invoke_agent` span (same trace, same ingest) whose `gen_ai.agent.name`
  identifies the agent. A new *By Agent* table shows invocation spans,
  calls, tokens, time, models, and the sum of per-call official USD
  estimates recorded at ingestion. Calls without that link stay unknown
  with a specific reason (no trace parent / parent not observed in the
  batch / parent not an agent span) and are never re-linked; nothing is
  inferred from timestamps, models, session membership, or review
  outcomes. An *Attribution data quality* list adds coverage percentages
  and per-reason hints. The attribution block moves to schema v2; a v1
  block is upgraded in place by adding an empty `attributed` bucket, and
  its earlier unknown rows are kept and labeled as pre-join history.

### Changed — visible signals for blocking user requests

- Require the preceding user-facing message to start with
  `🛑 **NEEDS YOUR APPROVAL**` before blocking approval requests, or
  `🛑 **NEEDS YOUR INPUT**` for blocking non-approval questions. Apply this
  to routing, plan/action authorization, and clarification pauses; retain
  distinct permission scopes and do not signal a request only in a final
  response. This is an instruction convention, not enforceable CLI behavior.

### Added — context metrics for new copilot-s sessions

- Sessions newly created by `copilot-s` (and identified unambiguously after
  the run) show the context % *last observed before compaction* (latest
  valid `session.compaction_start` `currentTokens / tokenLimit`, not
  live/at-exit usage) and the number of successful compactions, on exit
  before keep/rename/delete and in the session list. Cached per session in
  `copilot-s-context.json` via new `copilot-task-report.py context-update`
  / `context-list` commands. Existing sessions are never enrolled or
  scanned; the `~/.copilot-sessions` format is unchanged.

### Added — batched review handoff, attribution coverage, review records

- Default handoff order is now implement → relevant tests → one
  comprehensive reviewer pass over the whole code-and-test batch →
  test-reviewer for complex/high-risk work. `tester` is skipped when
  existing tests suffice (the built-in `task` route runs them). Stages use
  a compact handoff manifest; later fix rounds carry only the changed
  subset and finding numbers. Tests added after a coverage review need a
  retest and a focused correctness check inside the same budgets, else
  escalate. Budgets and reviewer models (Sonnet 5.5 default, Opus 5.5 for
  senior-coder/complex/high-risk/unknown) are unchanged.
  `config/agent-routing.yaml` gains `broad_review_timing` and
  `review_record_command` under `task_routing.code_review`.
- Task reports gain an *Attribution Coverage* section backed by a new
  versioned `attribution` block: usage already on a task becomes frozen
  `legacy`, new calls are `unknown` with an explicit reason (no supported
  telemetry link from model calls to agent invocations; nothing is
  inferred from timestamps or models), and buckets reconcile with the
  totals. No per-agent cost is measured; official cost estimates are
  unchanged and nothing is repriced or backfilled. An informational
  registry records invocations observed in `events.jsonl` (session id +
  `agentId`), merged idempotently, including registry-only ingests.
- New `copilot-task-report.py record-review --input <JSON-file>` command
  stores validated, orchestrator-supplied reviewer/test-reviewer round
  records (`copilot-task-report.review-record` v1) and enforces the bounded
  per-cycle review policy (no second broad review, ordered rounds ≤ 3, no
  rounds after escalation, no reset by changing session). Approval is not
  terminal: a later in-order focused round of the same cycle can check
  tests/fixes changed after it, and the report's stage outcome is the
  latest round. Budgets are per requested work item (`cycle_id`), not per
  task-report lifetime.
  Rejections exit non-zero with a stderr message; identical replays are
  no-ops. It never ingests, fetches pricing, or regenerates reports.
  Reports show recorded reviews and their exact-id registry check. Missing
  historical records are not a compliance failure.
- `ingest` now reads an existing task file strictly (as `record-review`
  does): an unreadable/non-object file or one naming another task is refused
  with a non-zero exit before any offsets or task data are written, instead
  of being silently replaced by an empty task. Markdown table cells escape
  backslashes before pipes.

### Changed — independent review for every code change

- Require one independent reviewer pass for every coherent source/code
  modification batch, including production source, tests (including
  tester-authored tests), scripts, Storybook stories, and executable or
  behavior-affecting configuration, even when no executable behavior is
  added. Pure prose/documentation and mechanical git-only operations are
  normally exempt. Prefer review after the full code-and-test batch is
  available; later tester-authored code requires bounded focused
  verification, not a redundant broad review or budget reset. If the
  four-call budget is exhausted with new code unchecked, stop and
  escalate. Route findings to the original implementer; tester-authored
  test defects return to tester, while production-code defects return to
  the original production author. Keep the review budget at one
  comprehensive pass plus at most three focused verification rounds;
  preserve existing routing approval requirements.
- Default routine coder/GPT-6 Luna changes to Claude Sonnet 5.5 at high
  effort/long context; use Opus 5.5 high/long-context for senior-coder
  authorship, complex/high-risk work, or unknown implementation model.
  This is a toolkit task-routing convention, not native Copilot CLI
  configuration. The model recommendation is provisional, not based on
  code-review benchmark evidence. See the reviewer profile for dated
  Artificial Analysis Intelligence Index values (general-intelligence
  scores, not high-effort measurements or code-review benchmarks) and official GitHub token
  pricing references; actual cost varies with tokens, caching, and output
  verbosity.
- Expanded reviewer scope to call out defensive correctness edge cases,
  including whitespace-only accessibility labels, input validation,
  TypeScript narrowing/build mismatches, and Storybook control-to-prop
  boundaries. Review remains high-confidence, not a guarantee of catching
  all bugs.

### Changed — approval before substantive routed work

- The orchestrator now requires explicit routing approval before substantive
  work on standard, complex, or high-risk tasks, and before broad discovery
  or design planning at any tier. It presents the proposed stages and
  configured agent/model/effort/context, every skipped group with reasons,
  and choices for recommended delegation, main-session handling, or custom
  routing. Only minimal classification reads are allowed first; cancellation
  or decline stops the work.
- Clarified that routing approval is distinct from plan/action approval,
  significant route changes require renewed approval, and unavailable
  approval interaction pauses rather than silently proceeding. Small/casual
  implementation keeps its automatic coder route, and simple questions stay
  direct. This is an instruction/config convention, not deterministic CLI
  enforcement.

### Changed — official GitHub per-token pricing, refreshed automatically

- The report's estimated USD cost now uses GitHub's **official** per-token
  rates from [Models and pricing for GitHub Copilot](https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing)
  (input, cached input, cache write, output; Default and Long-context
  tiers). `copilot-task-report.py` fetches the docs article-body API (stdlib
  `urllib`, 1 MB cap, 10s timeout per socket operation and a 20s total
  deadline checked between body reads — best-effort limits, not a hard
  deadline: a slowly streaming server, slow DNS resolution or a
  pricing-lock wait can exceed the nominal timeout; only when Python cannot
  verify the TLS certificate it retries once via the system `curl`, with
  certificate verification still on, HTTPS only, no redirects, and the same
  limits, and notes this on stderr), parses every
  provider table strictly, and caches a validated snapshot (fetch time,
  source URL, content SHA-256) in
  `~/.copilot/task-reports/official-pricing-cache.json` for 24h. Refresh
  runs at most once per `ingest`/`report` command, under its own lock,
  before the ingest lock; render/import/`ensure-marker` never fetch. A
  failed fetch or unparseable page keeps the last valid cache (labeled
  **stale** in the report), warns on stderr, and suppresses retries for 1h
  (retried at most hourly while failing, not once per 24h). A snapshot more
  than 7 days past its fetch time (download time, not a rate effective
  date) is kept for reference only: newly ingested calls are recorded as
  unpriced with a fixed reason. A corrupted cache is rejected whole (every
  field used later is validated, incl. notes, names, lookup and
  `snapshot_id`/hash consistency) and re-fetched; a corrupted refresh-state
  file is reset with a warning without affecting the cache or task costs.
  `COPILOT_TASK_REPORT_PRICING_FETCH=0` disables the network;
  `PRICING_FETCHER` is an injectable transport for fixtures. No rate is
  hardcoded.
- Each call is priced **at ingestion**, with the tier chosen from that
  call's own input tokens, and recorded additively in the task JSON
  (`official_cost`: per-model buckets keyed by snapshot id plus unpriced
  counts by reason, snapshot metadata stored once) — a later refresh never
  reprices past estimates. Cache-read and cache-write tokens are treated as
  subsets of input (verified on real Copilot CLI OTEL spans), reasoning
  tokens are priced once as part of output. Unlisted models, missing
  input/output counts, inconsistent usage, tier-ambiguous calls,
  cache-write tokens without a listed rate, reasoning > output, and every
  Gemini/Google-provider call with reasoning tokens (its output may exclude
  reasoning) are reported as unpriced with a reason (partial lower bound,
  never $0; token counts kept).
  Calls recorded before this existed are shown as **legacy** (token counts
  kept, never backfilled or repriced).
- Removed the "Company Fixed Per-Request Charge" section from the default
  report: its rates were partly benchmark-derived (Artificial Analysis) and
  misleading next to official pricing. `request-pricing.json`, the
  fixed-charge helpers and the recorded `by_model_effort` data are kept,
  dormant. The old approximate `model-pricing.json` table is likewise
  inactive; installed copies are never modified, migrated or deleted, and
  the installer still copies both only if absent.
- The By Model table gains a cache-write column; the summary's cache-write
  row is now a subset of input tokens rather than "informational".

### Changed — mandatory small implementation delegation

- Added structured `task_routing.small_casual_implementation` defaults for
  invoking the named custom agent `coder` through the task tool
  (`gpt-6-luna`, low reasoning effort, default context). Clarified in the
  orchestrator instructions and README that the main session coordinates
  and oversees delegated implementation, while `coder` does not test or
  review; reviewer/tester remain optional according to risk. Informational
  questions stay direct, and routine shell/mechanical work stays on the
  separate built-in `task` route. The seven custom-agent inventory is
  unchanged.

### Changed — low-cost mechanical task delegation

- Added a separate built-in `task` route for bounded shell/git mechanics
  (`gpt-6-luna`, low effort, default context), so routine command execution
  is delegated for cost savings even when no coding-agent stage is needed.
  It is a Copilot CLI built-in, not an eighth toolkit custom agent; the
  seven `agents/*.agent.md` roles remain unchanged.
- Clarified that `discovery` is read-only mapping, never the command or
  commit runner, and that the main session initiates Task delegation and
  retains oversight. Commits/pushes require explicit user authorization;
  authorized commits must preserve unrelated dirty edits and stage only
  the requested changes. Unavailable tools or unsafe
  security-sensitive/complex judgment stay in the main session with the
  reason communicated.

### Added — company fixed per-request charge

- New, separate "Company Fixed Per-Request Charge" report section: a
  company-configured policy charging a fixed USD amount per **model
  request**, keyed by model + reasoning-effort level, using
  company-configured fixed rates with the source listed per model. Clearly labeled
  as **not** official GitHub pricing and never a verified bill; kept
  independent of (and never added to) the existing approximate token-based
  USD estimate, which is unchanged.
- New `config/request-pricing.json`, installed to
  `~/.copilot/task-reports/request-pricing.json` **only if absent** (edits
  preserved, same pattern as `model-pricing.json`). Defaults:
  `gpt-6-luna` xhigh $0.04; `gpt-6.1-sol` medium $0.21, xhigh $0.39
  (company price list, 2026-09-30 screenshot; per-request billing
  user-confirmed 2026-10-05); `claude-opus-5.5` high $1.82 (AA high /
  Default Fallback); `gemini-3.8-flash` low explicitly **unpriced** (AA
  publishes no cost/task figure).
- Config validation: rates must be finite, nonnegative numbers or `null`
  (booleans, strings, negative, NaN/Infinity, and numeric literals too
  large/long to convert rejected); an invalid file is
  rejected as a whole with an explicit error, and a missing file is shown
  as *unavailable* — never as $0.
- Reports now track a joint model × effort aggregation (`by_model_effort`)
  and render a model+effort breakdown with per-source subtotals
  (measured / configured-estimate / inferred-estimate), partial-total
  labeling, and missing-rate warnings. Unknown effort is never priced.
  Requests recorded before joint tracking existed are reported as
  unattributed (no backfill). "Requests" are OTEL usage-bearing model spans,
  including retried/failed calls that reported usage — the report does not
  claim every request was captured.

### Changed — October routing refresh

- Updated planner to GPT-6.1 Sol with medium effort and coder/tester to
  GPT-6 Luna with xhigh effort. Kept senior-coder, reviewer, and
  test-reviewer on Claude Opus 5.5/high, and discovery on Gemini 3.8
  Flash/low. Context tiers are unchanged.
- Synced agent profiles, structured routing, loaded instructions,
  documentation, tests, and the reporter's fallback effort labels.

### Changed — explicit agent-stage communication

- Strengthened the orchestrator instructions so stage skipping can no
  longer be an invisible internal decision. Before substantive work it
  must announce the task tier, the stage being run (or direct main-session
  handling), and every skipped stage/group with a short reason.
- Skip decisions made later must be communicated at the transition rather
  than only after completion, and final responses now include a compact
  `Stages:` record of what ran and what was skipped. Pure informational
  requests use the same rule in a single concise sentence.

### Changed — model/effort remap (Sept 2026 cost-efficiency tiers)

- Remapped agent default models to a 3-tier cost/capability scheme aligned
  with an internal cost-efficiency alignment reference (start cheap for
  routine work, step up for design/routing, reserve the top tier for hard
  problems): `coder`/`tester` now default to `gpt-6-luna` (was
  `kimi-k2.7-code`), `planner` now defaults to `gpt-6-sol` (was
  `claude-sonnet-5`), and `senior-coder`/`reviewer`/`test-reviewer` now
  default to `claude-opus-5.5` (was `claude-sonnet-5`/`claude-opus-5`).
  `discovery` keeps `gemini-3.8-flash` — its value is context-window size
  for broad codebase mapping, not raw task-solving capability, so it's
  exempt from this tiering.
- Added a per-agent `reasoningEffort` frontmatter default (supported by
  CLI v1.0.66+): `max` for `coder`/`tester`, `high` for
  `planner`/`senior-coder`/`reviewer`/`test-reviewer`, `low` for
  `discovery`. These are shipped repository defaults only — override per
  installation via `/subagents`, not by editing `agents/*.agent.md`.
- Added `gpt-6-luna`, `gpt-6-sol`, and `claude-opus-5.5` pricing entries
  (plus aliases) to `config/model-pricing.json`.
- Updated `CUSTOM_AGENT_EFFORT_MAP` in `bin/copilot-task-report.py` (the
  static fallback used only when no measured/configured effort telemetry
  is available) to match the new defaults.
- Updated `tests/test_agent_pipeline.py`'s `EXPECTED_AGENTS` and
  `tests/test_copilot_task_report.py`'s inferred-effort fixture to match.
- Added `config/agent-routing.yaml` as a structured toolkit routing table
  for hard task-call defaults (`model`, `reasoning_effort`,
  `context_tier`), mirrored the same table in
  `instructions/copilot-instructions.md`, and updated the installer/tests
  to keep it synced locally at `~/.copilot/agent-routing.yaml`.

### Documentation

- Added a neutral comparison of Copilot `/model auto` and this toolkit,
  explaining that Auto provides adaptive GitHub-managed model selection while
  the toolkit provides inspectable workflow policy, session management, task
  reporting, role separation, and bounded cost controls. The README now
  recommends a hybrid setup for most users and explicitly documents that the
  custom-agent pipeline is instruction-driven rather than a deterministic
  workflow engine.

### Changed — agent pipeline redesign (7 roles, cost-aware routing)

This redesigns the multi-agent pipeline for lower token/cost overhead and
stricter role boundaries. It is agent-config-only: no changes to
`copilot-s` or the task usage reporter's behavior, other than updated
agent-name references used for historical-session effort inference.

- **New agents:**
  - `discovery` (`gemini-3.8-flash`, `read`/`search` tools only) — read-only
    broad/unfamiliar codebase mapping. Never plans, writes code, reviews,
    tests, or runs shell commands.
  - `senior-coder` (`claude-sonnet-5`) — complex implementation and
    targeted fixes (multi-file architecture, async state, schema/data-model
    changes, deep structural bugs, new services). Escalations from
    `coder` hand off the current diff/context and continue rather than
    restarting from scratch.
- **Retired:** `agents/fixer.agent.md` is deleted. `coder`/`senior-coder`
  now apply their own targeted fixes directly, always at the same tier
  that did the original implementation.
- **Upgrading:** after pulling this release, run `scripts/update.sh` (or
  `scripts/install.sh` again) once — a plain `git pull` alone does not
  remove the retired `fixer` agent's already-installed path
  (`~/.copilot/agents/fixer.agent.md`), because that removal is an
  install/update-time migration step, not something a symlink refresh
  performs on its own. See "Upgrading to this release" in README.md.
- **`coder`** now targets `kimi-k2.7-code` (was `claude-haiku-4.5`) and is
  scoped to routine implementation/fixes (CRUD, UI, standard logic);
  anything more structural routes to `senior-coder`.
- **`planner`** is now explicitly optional and ambiguity/design-only; it
  consumes `discovery`'s output instead of duplicating broad exploration,
  and its output includes a routing hint (routine vs. complex) for
  `coder`/`senior-coder`.
- **`reviewer`** now does one comprehensive review, then at most 3 bounded
  focused-verification rounds that check only prior findings and
  regressions introduced by fixes — never a second broad review — and
  escalates to the user if unresolved after round 3.
- **`tester`** now only runs when behavior merits testing, with a bounded
  test/fix loop capped at 3 rounds before escalating; never implements
  fixes itself.
- **`test-reviewer`** is now scoped to complex/high-risk tasks only, with
  the same bounded one-pass-plus-3-rounds verification discipline as
  `reviewer`.
- `instructions/copilot-instructions.md` is rewritten around explicit task
  tiers (trivial/small/standard/complex/high-risk) and a stage-selection
  matrix: every stage is optional, skips are briefly disclosed to the
  user, and no stage duplicates work another stage already did.
- Every agent's frontmatter `description` and prompt body now explicitly
  reinforces bounded scope, concise output, and avoiding duplicated work,
  as part of the pipeline's cost-control design.
- `scripts/install.sh` safely removes a previously-installed
  `~/.copilot/agents/fixer.agent.md` (only when it's manifest-managed or a
  symlink into this repo checkout, pruning the install manifest
  atomically) while leaving an unmanaged/user-owned file at that path
  untouched. `discovery`/`senior-coder` install automatically via the
  existing `agents/*.agent.md` glob — no installer change was needed to
  add them.
- `bin/copilot-task-report.py`'s custom-agent effort-inference map adds
  `discovery`/`senior-coder` and reflects `coder`'s new (cheaper) model
  tier; the retired `fixer` entry is kept solely so historical sessions
  recorded before this change still get a reasonable inferred effort
  label.
- README, `docs/architecture.md` (including the pipeline diagram), and
  this changelog are updated for the 7-role pipeline. The changelog's
  historical `1.0.0`/`2.0.0` entries are left as-is: they describe the
  pipeline as it existed at the time and are not retroactively edited.

## [2.0.0] - 2026-09-21

This is a **breaking** release: the usage reporter and its storage layout
are now generic (task-based) instead of Jira-specific. See "Migration from
1.x" below.

### Breaking changes

- `bin/copilot-jira-report.py` is renamed to `bin/copilot-task-report.py`.
  There is no compatibility shim, no `--jira` flag, and no
  `COPILOT_JIRA_*` environment variables — these are removed outright, not
  deprecated.
- Storage moves from `~/.copilot/jira-reports/` to
  `~/.copilot/task-reports/`, and the per-item JSON directory moves from
  `tickets/` to `tasks/`. The Desktop reports directory moves from
  `~/Desktop/CopilotJiraTaskReports` to `~/Desktop/CopilotTaskReports`.
  `COPILOT_JIRA_REPORTS_DIR` is replaced by `COPILOT_TASK_REPORTS_DIR`
  (no fallback to the old name).
- `copilot-s`'s `--report TASK_ID` flag is unchanged in meaning; a new
  `--task TASK_ID` alias is also accepted. Internal env var names change
  (`COPILOT_JIRA_REPORT_HELPER` -> `COPILOT_TASK_REPORT_HELPER`,
  `COPILOT_JIRA_REPORTS_DIR` -> `COPILOT_TASK_REPORTS_DIR`).

### Migration from 1.x

Migration is **automatic and idempotent** — running `scripts/install.sh`
(or simply using `copilot-s`/`copilot-task-report.py`, which trigger the
same migration on startup) will:

- Copy `~/.copilot/jira-reports/install-marker.json` and
  `model-pricing.json` to `~/.copilot/task-reports/` if not already
  present there (your pricing edits are preserved, never overwritten).
- Merge `session-state.json` entries into the new location, renaming each
  entry's `jira_key` field to `task_id` (offsets/timestamps preserved).
- Migrate every `tickets/<KEY>.json` file to `tasks/<key>.json`
  (normalizing the ID and converting any `jira_key` field in the JSON body
  to `task_id`).
- Merge `~/Desktop/CopilotJiraTaskReports` into
  `~/Desktop/CopilotTaskReports`: identical files are deduplicated;
  files that exist at both locations with *different* content are never
  overwritten — both copies are kept (the legacy one renamed with a
  `.legacy-conflict` suffix) and a warning is printed.
- Only remove each legacy source (directory or file) once its contents
  are verifiably preserved at the new location; if anything can't be
  migrated cleanly, the legacy source is left in place (safe to retry —
  already-migrated items are never re-copied or overwritten).
- `scripts/install.sh` additionally removes a stale
  `~/.local/bin/copilot-jira-report.py`, but **only** if it is either
  listed in this toolkit's own install manifest or a symlink resolving
  into this repository — an unrelated file at that path is left alone.
- **Known limitation:** the Desktop-reports migration only looks in the
  hardcoded default pre-2.0 location (`~/Desktop/CopilotJiraTaskReports`).
  If you had customized the now-removed `COPILOT_JIRA_REPORTS_DIR` to
  point somewhere else, that custom location is not auto-discovered — move
  your old reports to the default path yourself before upgrading if you
  want them migrated automatically (see the README's "Limitations"
  section for the full remediation steps).

No manual steps are required. `scripts/uninstall.sh` never deletes usage
reports, task state, or your pricing config, exactly as before.

### Added

- `instructions/copilot-instructions.md`: added a "Cost-saving: skip
  unnecessary stages" section instructing the orchestrator to skip
  pipeline stages (planner/reviewer/tester/test-reviewer) for small,
  low-risk, easily-verified tasks, to reduce token/money spend, while
  keeping the full pipeline for non-trivial or higher-risk changes.
- `scripts/update.sh --skip-pull` to skip `git pull` and just re-run the
  installer — useful offline, or for hermetic tests.
- `scripts/install.sh --prefix` now rejects an empty value and
  canonicalizes relative paths to absolute ones, so the install manifest
  (and therefore `scripts/uninstall.sh`) works correctly regardless of the
  current directory at install vs. uninstall time.
- `tests/test_update.sh`: hermetic (no-network) smoke tests for
  `scripts/update.sh` against a local bare-repo fixture, covering no-args,
  direct arg passthrough, the legacy `--` separator, `--help`, and the
  error path for unknown arguments. Wired into CI on both Ubuntu and
  macOS, plus a macOS-only job step that exercises the same flows via the
  system `/bin/bash` explicitly (Bash 3.2), since GitHub's macOS runners
  otherwise default to a newer Homebrew `bash` on `PATH`.
- CI: `scripts/install.sh --prefix` hardening smoke test (empty value
  rejected; relative prefix resolves/uninstalls correctly across a
  changed working directory).

### Fixed

- `scripts/update.sh` no longer errors under `set -u` on macOS's stock
  Bash 3.2 `/bin/bash` when invoked with no installer arguments (an empty
  array expansion that throws "unbound variable" on Bash 3.2 even though
  it's fine on Bash 4+).
- `scripts/update.sh` no longer silently drops installer arguments such as
  `--copy`/`--prefix` — it now passes them straight through to
  `install.sh` (the legacy `--` separator is still accepted, but is no
  longer required).
- `bin/copilot-task-report.py` (formerly `copilot-jira-report.py`): an
  explicit `"cache_read_per_million": null` in `model-pricing.json` (as
  opposed to the key being absent) now correctly falls back to
  `input_per_million` instead of propagating `None` into the cost
  arithmetic.
- Desktop-reports migration is now robust against a legacy directory that
  stays behind across multiple runs (e.g. blocked by an unresolved
  symlink): repeated runs no longer mint additional
  `.legacy-conflict-2.md`, `.legacy-conflict-3.md`, etc. for content
  that's already been preserved by a previous run.
- Only the canonical top-level `<task-id>.md` (the flat layout written by
  the current tool) is ever fully re-rendered from live `tasks/*.json`
  state during Desktop-reports migration. Nested/archived legacy copies
  (e.g. a user's own `archive/` subfolder) are never re-rendered against
  current task data — at most their heading is safely rewritten, so
  point-in-time snapshot content/totals are preserved as-is.
- `_preserve_verbatim`'s directory-copy path now verifies full recursive
  content equality before treating an existing destination as
  already-migrated, and copies into a temporary directory before an
  atomic rename into place, instead of trusting destination existence
  alone (which could have silently accepted a partial/interrupted prior
  copy and then deleted the legacy source).
- `copilot-s`'s fast-path task ID normalization no longer leaks `xargs`'s
  own "unterminated quote" diagnostic to stderr for malformed input
  (e.g. an unbalanced quote); such input now falls through cleanly to the
  normal invalid-task-ID handling.
- Task IDs consisting only of dots (e.g. `.`, `..`, `...`) are now
  rejected by `normalize_task_id`, in addition to the existing rejection
  of any ID containing a literal `..` path-traversal segment.
- Both legacy-migration provenance markers
  (`.legacy-tickets-migrated.json` and `.legacy-desktop-migrated.json`)
  are now pruned the moment their corresponding legacy source tree is
  successfully removed, instead of persisting indefinitely. Those
  markers exist only to bridge a migration that was blocked across
  multiple runs while the legacy source persisted; once the source is
  actually gone, a later-restored legacy tree (e.g. from a backup) is
  now always treated as a brand-new occurrence — freshly compared
  against the current destination and conflict-flagged/preserved as
  needed — rather than silently skipped via a stale fingerprint left
  over from a migration that had already fully completed.
- Desktop-reports migration no longer risks silently swallowing a
  genuinely different legacy `.md` report just because a full live
  re-render of the current task state happens to already match the
  destination file. The content used to detect "already migrated"
  duplicates and to populate `.legacy-conflict` files is now always the
  raw legacy source (at most heading-only rewritten), completely
  separate from the canonical, possibly fully-re-rendered content only
  ever used to populate a destination that doesn't exist yet — so a
  `.legacy-conflict` file always preserves the real historical legacy
  record, never a re-render of unrelated live state.
- Desktop-reports migration now explicitly creates a destination
  directory for every legacy subdirectory it walks, even ones that
  contain no files anywhere in their own subtree, so empty legacy
  directory structure is preserved instead of being silently lost
  before the legacy tree is removed.

### Documented

- README: `copilot-s --version`/`-v` usage, and an explicit "no automatic
  retention policy" note for OTEL span files/telemetry state — users
  should not delete active telemetry before it's ingested; safe periodic
  pruning is a known, deliberately-unimplemented gap rather than something
  this toolkit currently does automatically.

## [1.0.0] - 2026-09-21

### Added

- Initial public packaging of the previously personal `copilot-s` session
  manager and `copilot-jira-report.py` Jira usage reporter as an
  installable, symlink-based toolkit.
- 6-role multi-agent implementation pipeline
  (`planner`/`coder`/`reviewer`/`fixer`/`tester`/`test-reviewer`) and
  orchestrator instructions.
- `scripts/install.sh`, `scripts/uninstall.sh`, `scripts/update.sh` with
  `--dry-run`/`--copy`/`--restore-backups` support.
- `COPILOT_JIRA_REPORTS_DIR` environment variable to override the Jira
  usage reports directory (previously hardcoded to
  `~/Desktop/CopilotJiraTaskReports`).
- CI (GitHub Actions) running on Ubuntu and macOS: bash syntax/shellcheck,
  Python compile + full test suite, and install/uninstall smoke tests.

### Changed

- Portable timestamp formatting in `copilot-s` (works with both BSD date on
  macOS and GNU date on Linux), replacing a macOS-only `date -j -f` call.

## Prior history

This toolkit existed as personal, machine-local scripts before this
repository was created; see `docs/architecture.md` for the current design.
No prior released versions exist.
