"""
copilot_model_benchmarks.py — bounded, read-only ingestion of a FIXED,
reviewed list of public third-party model comparison pages for
copilot-model-refresh.py (copilot-s menu `p`). A library, not a command.

What it does
- GETs only the exact HTTPS URLs listed in PAIRS (one comparison page per
  model pair and provider) and BOARDS (one benchmark leaderboard page that
  states the reasoning effort and the result date of every row) below, all
  reviewed by hand; there is no URL built from user input, settings or
  remote content. None of your data is sent: no query
  string, no cookies, no auth, a fixed User-Agent and Accept header (like
  any web request, the site sees your IP address and the request time).
- Transport: the host must be the provider's fixed host; it is resolved
  once and EVERY resolved address must be a public (global) IP (no
  loopback/private/link-local/reserved targets), and the connection is
  pinned to that vetted address with TLS certificate verification ON
  (system curl fallback only after a Python certificate-verification
  error, pinned with --resolve, never -k). Redirects are refused, only
  HTTP 200 with a text/markdown (or text/plain) body is accepted, each
  request has a timeout, all requests share one deadline, and the body
  size is capped.
- Leaderboard identities may also be matched automatically against the
  official pricing snapshot, with exact unique names and developers. Slugs
  come from the leaderboard itself, never from a guessed model name.
- Parsing: one strict, versioned stdlib parser per provider page layout.
  It verifies the page identity (canonical URL, title naming exactly the
  two expected models, column headers), reads the publisher's
  "updated" date, and extracts ONLY an allowlisted set of metrics with
  numeric sanity checks. Duplicate/conflicting rows, unknown values and
  unknown layouts become UNKNOWN (never guessed). Reasoning effort is
  recorded only where the page states it per column; otherwise it is
  unknown. Remote free text is never stored or displayed: labels come
  from the allowlist, names from official identities, and only bounded
  leaderboard slugs, dates and numeric values are retained.
- Cache: <COPILOT_HOME>/model-refresh/benchmark-evidence.json, reused for
  5 minutes, "fresh" for 24 hours (local policy); older copies are shown as
  stale reference only and never used to offer anything. "Fresh" is about
  when WE retrieved a copy; how old a RESULT is comes only from the result
  date the source states for it (a page's own "updated" date is never used
  as a result date, and a re-fetch never renews a result's date).
- RESEARCH: a tiny bundled, reviewed, citation-only list (never fetched,
  never refreshed, never counted): shown for its model pair with its
  publication date, age, evaluator and whether it is vendor-reported.

Counting policy (BENCHMARK_POLICY_VERSION 3; see comparison()): a result
can make an option visible ("benchmark" basis) only when it is a named
benchmark (never an aggregator composite) RELEVANT to the route's role
(FAMILIES), from a FRESH copy, comparable (both values, same row, not
estimated/duplicated/measured at another effort), measured at the route's
EXACT reasoning levels as stated by the source, and both results carry a
stated result date no older than RESULT_MAX_AGE_DAYS (and not in the
future). The same underlying run republished by several sources counts
once (conflicting values for it count for nothing). The option is
favoured only when at least one counted run is higher for it and none is
lower; anything else is shown (mixed/adverse), never hidden.

Limits (shown to the user)
- Coverage is limited to the reviewed pairs and exactly matched leaderboard
  identities — NOT comprehensive.
- Aggregators may republish the same underlying runs, so two sources
  agreeing is not independent confirmation; neither is "primary".
- Scores are not about your account, plan, organization policy, harness or
  the reasoning level your route uses, and are never proof of quality,
  availability or of an exact reasoning level. Third-party prices are never
  read (their blended price assumptions differ from copilot-model-refresh).

Stdlib only.
"""

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from datetime import date, datetime, timezone

SCHEMA_VERSION = 1
CACHE_KIND = "copilot-toolkit-model-benchmark-evidence"
PARSER_VERSION = 1
# 2: malformed rows naming a registered model poison the slot(s) they name.
# 3: the table runs to the first blank line/heading; rows missing a "|"
#    delimiter are malformed rows, not the end of the table.
# 4: discover exact official identities from the rows and retain their slugs.
BOARD_PARSER_VERSION = 4
# 1 = any fresh comparable metric (any role, composites included) at stated
# equal efforts; 2 = role-relevant named benchmarks only, result dated
# <= RESULT_MAX_AGE_DAYS, one vote per underlying run, none contrary;
# 3 = discovered identities must agree on both fresh leaderboards.
BENCHMARK_POLICY_VERSION = 3
RESULT_MAX_AGE_DAYS = 90
CACHE_FILENAME = "benchmark-evidence.json"
MIN_INTERVAL_SECONDS = 300          # reuse a copy fetched < 5 min ago
FRESH_SECONDS = 24 * 3600           # local freshness policy
TIMEOUT_SECONDS = 8                 # per request (connect / each read)
DEADLINE_SECONDS = 20               # all requests of one refresh together
MAX_BYTES = 1_000_000
# Longest page line ever inspected (reviewed pages: < 3,000 chars). Longer
# lines are skipped, never parsed, so no pattern ever runs on them.
MAX_LINE_CHARS = 20_000
MAX_CACHE_BYTES = 4_000_000
FETCH_ENV = "COPILOT_MODEL_REFRESH_BENCHMARKS_FETCH"
USER_AGENT = "copilot-model-refresh (copilot-cli-toolkit third-party comparison refresh)"
ACCEPT = "text/markdown, text/plain;q=0.5"
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# ------------------------------------------------------------ registry ---
# Reviewed providers. `metrics`: the ONLY rows ever read, in display
# priority order: (key, row label exactly as published, publisher column
# value or None, unit, kind). kind "benchmark" = a named benchmark result as
# republished by the aggregator; "composite" = the aggregator's own computed
# category score (its own scale; not a benchmark).
PROVIDERS = {
    "benchleader": {
        "label": "BenchLeader",
        "host": "www.benchleader.com",
        "about": "https://www.benchleader.com/methodology",
        "layout": "benchleader-compare-md-v1",
        "limits": ("aggregator; compares each model at the reasoning-effort setting named in each column "
                   "(its best-ranked one, not necessarily your route's level); values marked as measured at "
                   "another effort are not comparable; harness per publisher"),
        "metrics": (
            ("terminal_bench", "Terminal-Bench", "Terminal-Bench", "%", "benchmark"),
            ("terminal_bench_40_aa", "Terminal-Bench 4.0 (AA)", "Artificial Analysis", "%", "benchmark"),
            ("terminal_bench_40_vals", "Terminal-Bench 4.0 (Vals)", "Vals AI", "%", "benchmark"),
            ("frontiercode_20_aa", "FrontierCode 2.0 (AA)", "Artificial Analysis", "%", "benchmark"),
            ("swe_atlas_11", "SWE Atlas v1.1", "Scale AI SEAL", "%", "benchmark"),
            ("swe_atlas_11_tw", "SWE Atlas v1.1: Test Writing", "Scale AI SEAL", "%", "benchmark"),
            ("bl_coding_score", "Coding score", "BenchLeader", "score", "composite"),
            ("bl_agents_score", "Agents & tools score", "BenchLeader", "score", "composite"),
        ),
    },
    "benchlm": {
        "label": "BenchLM",
        "host": "benchlm.ai",
        "about": "https://benchlm.ai/score-sources",
        "layout": "benchlm-compare-md-v1",
        "limits": ("aggregator; the comparison page does not state the reasoning-effort setting or harness "
                   "(unknown); scores the aggregator marks as estimated are not comparable"),
        "metrics": (
            ("terminal_bench_41", "Terminal-Bench 4.1", None, "%", "benchmark"),
            ("terminal_bench_40", "Terminal-Bench 4.0", None, "%", "benchmark"),
            ("frontiercode_20", "FrontierCode 2.0", None, "%", "benchmark"),
            ("blm_coding_lane", "Coding", None, "score", "composite"),
            ("blm_agentic_lane", "Agentic", None, "score", "composite"),
        ),
    },
}

# Reviewed pages: exact URL per provider and model pair. `models` maps the
# GitHub Copilot model ID to the display name the page must use.
PAIRS = (
    {"id": "benchleader:claude-sonnet-5.5:gpt-6.1-terra", "provider": "benchleader",
     "url": "https://www.benchleader.com/compare/claude-sonnet-5-5-vs-gpt-6-1-terra.md",
     "page": "https://www.benchleader.com/compare/claude-sonnet-5-5-vs-gpt-6-1-terra",
     "models": (("claude-sonnet-5.5", "Claude Sonnet 5.5"), ("gpt-6.1-terra", "GPT-6.1 Terra"))},
    {"id": "benchleader:gpt-6.1-sol:gpt-6.2-sol", "provider": "benchleader",
     "url": "https://www.benchleader.com/compare/gpt-6-1-sol-vs-gpt-6-2-sol.md",
     "page": "https://www.benchleader.com/compare/gpt-6-1-sol-vs-gpt-6-2-sol",
     "models": (("gpt-6.1-sol", "GPT-6.1 Sol"), ("gpt-6.2-sol", "GPT-6.2 Sol"))},
    {"id": "benchlm:claude-sonnet-5.5:gpt-6.1-terra", "provider": "benchlm",
     "url": "https://benchlm.ai/compare/claude-sonnet-5-5-vs-gpt-6-1-terra",
     "page": "https://benchlm.ai/compare/claude-sonnet-5-5-vs-gpt-6-1-terra",
     "models": (("claude-sonnet-5.5", "Claude Sonnet 5.5"), ("gpt-6.1-terra", "GPT-6.1 Terra"))},
    {"id": "benchlm:gpt-6.1-sol:gpt-6.2-sol", "provider": "benchlm",
     "url": "https://benchlm.ai/compare/gpt-6-1-sol-vs-gpt-6-2-sol",
     "page": "https://benchlm.ai/compare/gpt-6-1-sol-vs-gpt-6-2-sol",
     "models": (("gpt-6.1-sol", "GPT-6.1 Sol"), ("gpt-6.2-sol", "GPT-6.2 Sol"))},
)
PAIR_BY_ID = {p["id"]: p for p in PAIRS}

# ------------------------------------------------- role relevance (policy) ---
# Benchmark families and the ONLY routes (copilot-model-refresh route keys)
# whose work each one measures closely enough to count. Anything not listed
# is context for that route, never a reason to offer an option. Aggregator
# composites have no family: they mix many benchmarks (re-counting the same
# runs) and are not role-specific, so they never count.
FAMILIES = {
    "frontiercode-2.0": {
        "measures": "agentic code changes in real open-source repositories, graded on whether a maintainer would "
                    "merge them",
        "roles": ("coder", "coder.small_casual", "intermediate-coder", "senior-coder")},
    "swe-atlas-1.1": {
        "measures": "software engineering in real codebases (codebase Q&A, test writing and refactoring combined)",
        "roles": ("coder", "coder.small_casual", "intermediate-coder", "senior-coder")},
    "swe-atlas-1.1-test-writing": {
        "measures": "writing tests for existing code in real codebases (test writing, NOT test-coverage review)",
        "roles": ("tester",)},
    "terminal-bench": {
        "measures": "agentic task completion in a terminal (software, ML, science, operations, security, ...)",
        "roles": ("task",)},
}
# Routes no reviewed source measures: said explicitly next to the evidence.
ROLE_NOTES = {
    "discovery": "no reviewed benchmark measures read-only codebase discovery; every score here is context only",
    "planner": "no reviewed benchmark measures implementation planning; every score here is context only",
    "reviewer": "no reviewed benchmark measures code review; coding, terminal or test-writing scores are context "
                "only",
    "reviewer.stronger": "no reviewed benchmark measures code review; coding, terminal or test-writing scores are "
                         "context only",
    "test-reviewer": "no reviewed benchmark measures test-coverage review; test-writing (SWE Atlas) and terminal "
                     "(Terminal-Bench) scores are NOT test-review benchmarks and are context only",
}
# (provider, metric key) -> (family or None, underlying run). The run names
# WHO ran WHICH version: the same run republished by several sources is
# counted once. "unknown:" = the source does not say who ran it.
METRIC_EVALS = {
    ("benchleader", "terminal_bench"): ("terminal-bench", "terminal-bench:official-leaderboard"),
    ("benchleader", "terminal_bench_40_aa"): ("terminal-bench", "artificial-analysis:terminal-bench-4.0"),
    ("benchleader", "terminal_bench_40_vals"): ("terminal-bench", "vals-ai:terminal-bench-4.0"),
    ("benchleader", "frontiercode_20_aa"): ("frontiercode-2.0", "artificial-analysis:frontiercode-2.0"),
    ("benchleader", "swe_atlas_11"): ("swe-atlas-1.1", "scale-ai-seal:swe-atlas-1.1"),
    ("benchleader", "swe_atlas_11_tw"): ("swe-atlas-1.1-test-writing", "scale-ai-seal:swe-atlas-1.1-test-writing"),
    ("benchleader", "bl_coding_score"): (None, "benchleader:coding-score"),
    ("benchleader", "bl_agents_score"): (None, "benchleader:agents-score"),
    ("benchlm", "terminal_bench_41"): ("terminal-bench", "unknown:terminal-bench-4.1"),
    ("benchlm", "terminal_bench_40"): ("terminal-bench", "unknown:terminal-bench-4.0"),
    ("benchlm", "frontiercode_20"): ("frontiercode-2.0", "unknown:frontiercode-2.0"),
    ("benchlm", "blm_coding_lane"): (None, "benchlm:coding-lane"),
    ("benchlm", "blm_agentic_lane"): (None, "benchlm:agentic-lane"),
}

# Reviewed benchmark leaderboard pages: every row names the model, the
# reasoning effort it was run at and the date the result was published, so
# a route's EXACT levels can be matched. `models`: (GitHub Copilot model ID,
# display name, page slug, developer). Additional exact official identities
# can be discovered on each fixed page without changing these entries.
BOARDS = (
    {"id": "benchleader-board:aa-frontiercode-2.0", "provider": "benchleader",
     "url": "https://www.benchleader.com/benchmarks/aa_frontiercode_20.md",
     "page": "https://www.benchleader.com/benchmarks/aa_frontiercode_20",
     "layout": "benchleader-board-md-v1",
     "title": "FrontierCode 2.0 (AA) leaderboard",
     "publisher_line": ("**Published by**: "
                        "[Artificial Analysis](https://artificialanalysis.ai/evaluations/frontiercode-2-0)"),
     "metric": ("frontiercode_20_aa_board", "FrontierCode 2.0", "Artificial Analysis", "%", "benchmark"),
     "family": "frontiercode-2.0", "run": "artificial-analysis:frontiercode-2.0",
     "evaluator": "Artificial Analysis (states that it runs every evaluation independently); results republished "
                  "by BenchLeader, which records each result's publication date",
     "setup": "Artificial Analysis' FrontierCode-AA 2.0: all 132 private tasks of Cognition's FrontierCode 2.0, "
              "3 attempts per task with its Stirrup agent harness (up to 500 turns), task tests plus a rubric "
              "judged by GPT-6 Luna (medium) — per artificialanalysis.ai/evaluations/frontiercode-2-0 (reviewed "
              "2026-12-02); not the Copilot CLI harness. Scores as republished by BenchLeader (not cross-checked "
              "against Artificial Analysis' own chart, which is not machine-readable)",
     "models": (("claude-sonnet-5.5", "Claude Sonnet 5.5", "claude-sonnet-5-5", "Anthropic"),
                ("claude-opus-5.5", "Claude Opus 5.5", "claude-opus-5-5", "Anthropic"),
                ("gpt-6.1-terra", "GPT-6.1 Terra", "gpt-6-1-terra", "OpenAI"),
                ("gpt-6.1-sol", "GPT-6.1 Sol", "gpt-6-1-sol", "OpenAI"),
                ("gpt-6.2-sol", "GPT-6.2 Sol", "gpt-6-2-sol", "OpenAI"))},
    {"id": "benchleader-board:aa-terminal-bench-4.1", "provider": "benchleader",
     "url": "https://www.benchleader.com/benchmarks/aa_terminalbench_41.md",
     "page": "https://www.benchleader.com/benchmarks/aa_terminalbench_41",
     "layout": "benchleader-board-md-v1",
     "title": "Terminal-Bench 4.1 (AA) leaderboard",
     "publisher_line": ("**Published by**: "
                        "[Artificial Analysis](https://artificialanalysis.ai/evaluations/terminalbench-4-1)"),
     "metric": ("terminal_bench_41_aa_board", "Terminal-Bench 4.1", "Artificial Analysis", "%", "benchmark"),
     "family": "terminal-bench", "run": "artificial-analysis:terminal-bench-4.1",
     "reference_only": True,
     "evaluator": "Artificial Analysis; results republished by BenchLeader",
     "setup": "Artificial Analysis' Terminal-Bench 4.1: 66 terminal tasks across several domains, "
              "mini-swe-agent, three attempts per task; not the Copilot CLI harness",
     "models": (("claude-sonnet-5.5", "Claude Sonnet 5.5", "claude-sonnet-5-5", "Anthropic"),
                ("claude-opus-5.5", "Claude Opus 5.5", "claude-opus-5-5", "Anthropic"),
                ("gpt-6.1-terra", "GPT-6.1 Terra", "gpt-6-1-terra", "OpenAI"),
                ("gpt-6.1-sol", "GPT-6.1 Sol", "gpt-6-1-sol", "OpenAI"),
                ("gpt-6.2-sol", "GPT-6.2 Sol", "gpt-6-2-sol", "OpenAI"))},
)
BOARD_BY_ID = {b["id"]: b for b in BOARDS}
SOURCES = tuple(PAIRS) + tuple(BOARDS)
SOURCE_BY_ID = {s["id"]: s for s in SOURCES}
ALLOWED_URLS = frozenset(s["url"] for s in SOURCES)
BOARD_CANDIDATES = ()


def configure_board_candidates(identities):
    """Set unique official (id, name, developer) identities, never scores."""
    global BOARD_CANDIDATES
    counts = {}
    for _mid, name, _developer in identities:
        counts[name.casefold()] = counts.get(name.casefold(), 0) + 1
    existing_ids = {m[0] for b in BOARDS for m in b["models"]}
    existing_names = {m[1].casefold() for b in BOARDS for m in b["models"]}
    candidates = []
    for mid, name, developer in identities:
        if (mid in existing_ids or name.casefold() in existing_names or counts[name.casefold()] != 1
                or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", mid)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .()_-]{0,79}", name)
                or not re.fullmatch(r"[A-Za-z][A-Za-z ]{0,40}", developer)):
            continue
        candidates.append((mid, name, developer))
    BOARD_CANDIDATES = tuple(sorted(candidates))

# Bundled, reviewed CITATIONS (never fetched, never refreshed, NEVER counted):
# shown next to their exact model pair for context, with their publication
# date and age (the date is the source's, never renewed), the evaluator and
# whether the result is vendor-reported. Values are as published.
RESEARCH = (
    {"id": "multiai:2026-10-27:terminal-bench-4.0-high",
     "source": "MultiAI blog (GPT-6.1 Terra vs Claude Sonnet 5.5)",
     "page": "https://multiai.co/blog/gpt-6-1-terra-vs-sonnet-5-5",
     "published_on": "2026-10-27", "reviewed_on": "2026-12-02",
     "benchmark": "Terminal-Bench 4.0", "family": "terminal-bench", "unit": "%",
     "evaluator": "OpenAI (vendor of GPT-6.1 Terra; it also ran Claude Sonnet 5.5) — its launch charts, cited "
                  "secondhand by MultiAI",
     "independent": False,
     "setup": "reasoning effort 'high' for both models as stated by MultiAI; harness, attempts and run date not "
              "stated",
     "efforts": (("claude-sonnet-5.5", "high"), ("gpt-6.1-terra", "high")),
     "values": (("claude-sonnet-5.5", 43.0), ("gpt-6.1-terra", 41.8))},
)


class BenchmarkError(Exception):
    pass


def registry_digest():
    """Binds the reviewed registry (URLs, names, metric allowlists, boards,
    bundled citations), the role-relevance table, the counting policy and
    the parser versions: a cache written for another registry is ignored and
    a proposal sealed under another policy is stale."""
    payload = {"parser_version": PARSER_VERSION, "board_parser_version": BOARD_PARSER_VERSION,
               "policy_version": BENCHMARK_POLICY_VERSION, "result_max_age_days": RESULT_MAX_AGE_DAYS,
               "providers": {k: {"host": v["host"], "layout": v["layout"], "metrics": [list(m) for m in v["metrics"]]}
                             for k, v in sorted(PROVIDERS.items())},
               "pairs": [{"id": p["id"], "provider": p["provider"], "url": p["url"], "page": p["page"],
                          "models": [list(m) for m in p["models"]]} for p in PAIRS],
               "boards": [{k: (list(map(list, v)) if k == "models" else (list(v) if isinstance(v, tuple) else v))
                           for k, v in sorted(b.items())} for b in BOARDS],
               "board_candidates": [list(m) for m in BOARD_CANDIDATES],
               "families": {k: {"measures": v["measures"], "roles": list(v["roles"])}
                            for k, v in sorted(FAMILIES.items())},
               "metric_evals": sorted([list(k) + list(v) for k, v in METRIC_EVALS.items()], key=str),
               "research": [{k: (list(map(list, v)) if isinstance(v, tuple) else v) for k, v in sorted(r.items())}
                            for r in RESEARCH]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _validate_registry():
    for s in SOURCES:
        prov = PROVIDERS[s["provider"]]
        for url in (s["url"], s["page"]):
            if not url.startswith("https://%s/" % prov["host"]) or "?" in url or "#" in url:
                raise BenchmarkError("registry URL %s is not a fixed https URL on %s" % (url, prov["host"]))
    for p in PAIRS:
        if len(p["models"]) != 2 or p["models"][0][0] == p["models"][1][0]:
            raise BenchmarkError("registry pair %s must name two different models" % p["id"])
        for spec in PROVIDERS[p["provider"]]["metrics"]:
            if (p["provider"], spec[0]) not in METRIC_EVALS:
                raise BenchmarkError("metric %s has no evaluation identity" % spec[0])
    for b in BOARDS:
        if b["family"] not in FAMILIES or len({m[0] for m in b["models"]}) != len(b["models"]):
            raise BenchmarkError("registry board %s is malformed" % b["id"])
    for fam, _run in METRIC_EVALS.values():
        if fam is not None and fam not in FAMILIES:
            raise BenchmarkError("unknown benchmark family %s" % fam)
    for r in RESEARCH:
        if (not r["page"].startswith("https://") or r["family"] not in FAMILIES or len(r["values"]) != 2
                or r["independent"] is not False and r["independent"] is not True):
            raise BenchmarkError("registry citation %s is malformed" % r["id"])
        for day in (r["published_on"], r["reviewed_on"]):
            date.fromisoformat(day)


_validate_registry()

# ------------------------------------------------------------ sanitizing ---
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def safe_text(text, limit=200):
    """Remote/exception text -> one printable line: ANSI/OSC sequences,
    control, zero-width and bidi characters removed, length capped."""
    text = _CONTROL_RE.sub(" ", _ANSI_RE.sub(" ", str(text)))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _canonical_sha256(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


def _now_iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------- transport ---

def _check_deadline(deadline, where):
    """Raise once the shared monotonic budget of this refresh is used up: a
    late result is never accepted, even if it is complete and valid."""
    if time.monotonic() > deadline:
        raise BenchmarkError("%s: the %ds deadline for all comparison pages was exceeded" % (where, DEADLINE_SECONDS))


def _getaddrinfo_bounded(host, timeout):
    """socket.getaddrinfo has no timeout of its own: run it in a daemon
    thread and stop waiting after `timeout` seconds (the lookup thread is
    abandoned, never joined again; nothing uses its late result)."""
    box = {}

    def run():
        try:
            box["infos"] = socket.getaddrinfo(host, 443, 0, socket.SOCK_STREAM)
        except BaseException as ex:  # noqa: BLE001 - handed back to the caller
            box["error"] = ex
    worker = threading.Thread(target=run, name="copilot-benchmark-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise BenchmarkError("DNS lookup exceeded %ds" % timeout)
    if "error" in box:
        raise box["error"]
    return box["infos"]


def _public_address(host):
    """The first resolved address of `host`, only if EVERY resolved address
    is a public (global) unicast IP. Refuses otherwise (no SSRF to local or
    private networks, even via DNS). The lookup is bounded by
    TIMEOUT_SECONDS; the caller re-checks the shared deadline afterwards."""
    try:
        infos = _getaddrinfo_bounded(host, TIMEOUT_SECONDS)
    except (OSError, UnicodeError) as ex:
        raise BenchmarkError("DNS lookup failed (%s)" % type(ex).__name__)
    addrs = []
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, getattr(socket, "AF_INET6", None)):
            continue
        try:
            ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        except ValueError:
            raise BenchmarkError("DNS returned an unparsable address")
        mapped = getattr(ip, "ipv4_mapped", None)
        check = mapped or ip
        if (not check.is_global or check.is_multicast or check.is_loopback or check.is_link_local
                or check.is_private or check.is_reserved or check.is_unspecified):
            raise BenchmarkError("refused: %s resolves to a non-public address" % host)
        addrs.append((family, str(ip)))
    if not addrs:
        raise BenchmarkError("DNS returned no address")
    return addrs[0]


def _is_cert_error(ex):
    import ssl
    cert_error = getattr(ssl, "SSLCertVerificationError", None)
    return cert_error is not None and isinstance(ex, cert_error)


def _check_headers(status, ctype, clen, max_bytes):
    if 300 <= status < 400:
        raise BenchmarkError("HTTP %d (redirect refused)" % status)
    if status != 200:
        raise BenchmarkError("HTTP %d" % status)
    media = (ctype or "").split(";", 1)[0].strip().lower()
    if media not in ("text/markdown", "text/plain"):
        raise BenchmarkError("unexpected content type %s" % safe_text(media or "none", 60))
    if clen and clen.strip().isdigit() and int(clen) > max_bytes:
        raise BenchmarkError("response too large")


def _python_fetch(url, host, path, family_ip, timeout, max_bytes, deadline):
    import http.client
    import ssl

    ip = family_ip[1]
    context = ssl.create_default_context()
    _check_deadline(deadline, "before connecting")
    # Each blocking operation (connect, TLS, every read) is bounded by the
    # per-request timeout and never by more than what is left of the budget.
    timeout = max(0.1, min(timeout, deadline - time.monotonic()))

    class _Pinned(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection((ip, 443), self.timeout)
            try:
                self.sock = context.wrap_socket(sock, server_hostname=host)
            except BaseException:
                sock.close()
                raise

    conn = _Pinned(host, 443, timeout=timeout, context=context)
    try:
        conn.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept": ACCEPT,
                                           "Accept-Encoding": "identity", "Connection": "close"})
        resp = conn.getresponse()
        _check_headers(resp.status, resp.getheader("Content-Type"), resp.getheader("Content-Length"), max_bytes)
        chunks, size = [], 0
        while True:
            _check_deadline(deadline, "download")
            chunk = resp.read(65536)
            # Checked AFTER every read too (including the final empty one):
            # a body that completes late is refused, not accepted.
            _check_deadline(deadline, "download")
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise BenchmarkError("response too large")
            chunks.append(chunk)
        return b"".join(chunks)
    except http.client.HTTPException as ex:
        raise BenchmarkError("HTTP protocol error (%s)" % type(ex).__name__)
    finally:
        conn.close()


_CURL_MARKER = "\n@@copilot-model-benchmarks-curl@@ "


def _curl_fetch(url, host, family_ip, timeout, max_bytes, deadline):
    """Verified system-curl fallback (only after a Python certificate
    verification error): `-q` ignores ~/.curlrc, HTTPS only, no redirects,
    certificate verification ON, connection pinned to the vetted address."""
    import subprocess

    curl = "/usr/bin/curl" if os.access("/usr/bin/curl", os.X_OK) else shutil.which("curl")
    if not curl:
        raise BenchmarkError("Python could not verify the TLS certificate and no system curl was found")
    left = deadline - time.monotonic()
    if left < 1:
        raise BenchmarkError("system curl fallback: the %ds deadline for all comparison pages was exceeded"
                             % DEADLINE_SECONDS)
    remaining = int(left)
    timeout = max(1, min(int(timeout), remaining))
    ip = family_ip[1]
    pin = "%s:443:%s" % (host, ("[%s]" % ip) if ":" in ip else ip)
    argv = [curl, "-q", "--silent", "--show-error", "--proto", "=https", "--max-redirs", "0", "--tlsv1.2",
            "--resolve", pin, "--connect-timeout", str(int(timeout)), "--max-time", str(remaining),
            "--max-filesize", str(int(max_bytes)), "--header", "User-Agent: " + USER_AGENT,
            "--header", "Accept: " + ACCEPT, "--header", "Accept-Encoding: identity",
            "--write-out", _CURL_MARKER + "%{http_code} %{num_redirects} %{content_type}", "--url", url]
    cap = max_bytes + 400
    chunks, size = [], 0
    try:
        with tempfile.TemporaryFile() as err_file:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err_file,
                                    shell=False, close_fds=True, env={"PATH": "/usr/bin:/bin"})
            try:
                while True:
                    chunk = proc.stdout.read1(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > cap:
                        raise BenchmarkError("response too large")
                    chunks.append(chunk)
                returncode = proc.wait(timeout=remaining + 5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                proc.stdout.close()
            err_file.seek(0)
            err_text = safe_text(err_file.read(1000).decode("utf-8", "replace"), 160)
    except subprocess.TimeoutExpired:
        raise BenchmarkError("system curl fallback timed out")
    except (OSError, subprocess.SubprocessError) as ex:
        raise BenchmarkError("system curl fallback could not run (%s)" % type(ex).__name__)
    if returncode != 0:
        raise BenchmarkError("system curl fallback failed (exit %d: %s)" % (returncode, err_text or "no message"))
    _check_deadline(deadline, "system curl fallback")
    out = b"".join(chunks)
    idx = out.rfind(_CURL_MARKER.encode("ascii"))
    if idx < 0:
        raise BenchmarkError("system curl fallback: missing status trailer")
    body = out[:idx]
    parts = out[idx + len(_CURL_MARKER):].decode("ascii", "replace").strip().split(" ", 2)
    if len(parts) < 2 or not parts[0].isdigit() or parts[1] != "0":
        raise BenchmarkError("system curl fallback: unexpected status trailer")
    _check_headers(int(parts[0]), parts[2] if len(parts) > 2 else "", None, max_bytes)
    if len(body) > max_bytes:
        raise BenchmarkError("response too large")
    return body


def default_fetch(url, timeout, max_bytes, deadline):
    """Bounded GET of one registry URL (see module docstring)."""
    if url not in ALLOWED_URLS:
        raise BenchmarkError("refused: not a reviewed comparison URL")
    m = re.match(r"^https://([a-z0-9.-]+)(/[A-Za-z0-9._~/-]*)$", url)
    if not m:
        raise BenchmarkError("refused: malformed registry URL")
    host, path = m.group(1), m.group(2)
    _check_deadline(deadline, "before DNS")
    family_ip = _public_address(host)
    _check_deadline(deadline, "after DNS")
    try:
        raw = _python_fetch(url, host, path, family_ip, timeout, max_bytes, deadline)
    except BenchmarkError:
        raise
    except OSError as ex:
        if not _is_cert_error(ex):
            raise BenchmarkError("%s: %s" % (type(ex).__name__, safe_text(ex, 140)))
        raw = _curl_fetch(url, host, family_ip, timeout, max_bytes, deadline)
    _check_deadline(deadline, "after download")
    return raw


# --------------------------------------------------------------- parsing ---

_MD_LINK_RE = re.compile(r"\[([^\[\]]{0,200})\]\([^()\s]{0,500}\)")
_MONTHS = {m: i + 1 for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july",
                                            "august", "september", "october", "november", "december"))}
_VALUE_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,4})?)\s*(%)?\s*(\u2020)?$")
_MISSING = ("", "\u2013", "-", "\u2014", "coming soon", "n/a")


def _cell(text):
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text[:1000])
    return safe_text(text.replace("**", "").replace("`", ""), 300)


def _row(line):
    line = line.strip()
    if not (line.startswith("|") and line.endswith("|")) or len(line) < 2:
        return None
    return [_cell(c) for c in line[1:-1].split("|")]


def _is_separator(cells):
    return bool(cells) and all(re.match(r"^:?-{3,}:?$", c) for c in cells)


def _date_from(day, month, year):
    month_no = _MONTHS.get(month.lower()) or next(
        (v for k, v in _MONTHS.items() if len(month) == 3 and k.startswith(month.lower())), None)
    if not month_no:
        return None
    try:
        return date(int(year), month_no, int(day)).isoformat()
    except ValueError:
        return None


def _value(text, unit):
    """(number_or_None, other_effort, problem_or_None)."""
    if text.strip().lower() in _MISSING:
        return None, False, None
    m = _VALUE_RE.match(text.strip())
    if not m:
        return None, False, "unrecognized value"
    number = float(m.group(1))
    got_unit = "%" if m.group(2) else "score"
    if got_unit != unit:
        return None, False, "unexpected unit"
    if not 0 <= number <= 100:
        return None, False, "out of range"
    return number, bool(m.group(3)), None


def _expected_title(pair, title):
    names = [n for _m, n in pair["models"]]
    return title in ("%s vs %s" % (names[0], names[1]), "%s vs %s" % (names[1], names[0]))


def _lines(text):
    """Page lines, each bounded: over-long lines become empty (skipped)."""
    return [ln if len(ln) <= MAX_LINE_CHARS else "" for ln in text.splitlines()]


def _heading(line):
    """(level, text) for an ATX heading line, else None. Linear string
    operations only (no backtracking pattern on untrusted text)."""
    if not line.startswith("#") or len(line) > MAX_LINE_CHARS:
        return None
    level = len(line) - len(line.lstrip("#"))
    rest = line[level:]
    if level > 6 or not rest[:1].isspace():
        return None
    return level, rest.strip()


def _section(lines, title):
    """Lines after the first heading whose text is exactly `title`, up to
    the next heading of the same or higher level."""
    out, inside, level = [], False, 0
    for line in lines:
        h = _heading(line)
        if h:
            if inside and h[0] <= level:
                break
            if not inside and h[1] == title:
                inside, level = True, h[0]
                continue
        if inside:
            out.append(line)
    return out if inside else None


def expected_label(provider, spec):
    """(display label, publisher) stored for an allowlisted metric."""
    if provider == "benchlm" and spec[4] == "composite":
        return "%s category score" % spec[1], "BenchLM"
    return spec[1], spec[2]


def _store_metric(provider, metrics, spec, values, notes):
    key = spec[0]
    if key in metrics:
        # Same allowlisted row twice: conflicting/duplicated -> unknown.
        metrics[key]["values"] = {m: {"value": None, "other_effort": False} for m in metrics[key]["values"]}
        metrics[key]["conflict"] = True
        notes.append("%s: listed more than once on the page — treated as unknown" % spec[1])
        return
    label, publisher = expected_label(provider, spec)
    metrics[key] = {"key": key, "label": label, "publisher": publisher, "unit": spec[3], "kind": spec[4],
                    "values": values, "conflict": False, "estimated": False}


def _parse_benchleader(pair, text):
    prov = PROVIDERS["benchleader"]
    lines = _lines(text)
    if not lines or lines[0].strip() != "---":
        raise BenchmarkError("unrecognized layout (no front matter)")
    try:
        end = next(i for i in range(1, min(len(lines), 40)) if lines[i].strip() == "---")
    except StopIteration:
        raise BenchmarkError("unrecognized layout (front matter not closed)")
    urls = [ln for ln in lines[1:end] if ln.startswith("url:")]
    if len(urls) != 1 or urls[0][4:].strip().strip('"') != pair["page"]:
        raise BenchmarkError("page identity mismatch (canonical url)")
    body = lines[end + 1:]
    titles = [ln[2:].strip() for ln in body if ln.startswith("# ")]
    if not titles or not _expected_title(pair, safe_text(titles[0], 200)):
        raise BenchmarkError("page identity mismatch (title)")
    updated = None
    for ln in body[:60]:
        m = re.match(r"^Updated (\d{1,2}) ([A-Za-z]{3,9}) (\d{4})\b", ln.strip())
        if m:
            updated = _date_from(m.group(1), m.group(2), m.group(3))
            break
    section = _section(body, "Every benchmark")
    if section is None:
        raise BenchmarkError("unrecognized layout (no 'Every benchmark' section)")
    names = {n: mid for mid, n in pair["models"]}
    header_cols, efforts = None, {}
    by_label = {(s[1], s[2]): s for s in prov["metrics"]}
    metrics, notes = {}, []
    for line in section:
        cells = _row(line)
        if cells is None or _is_separator(cells):
            continue
        if len(cells) >= 2 and cells[0] == "Metric" and cells[1] == "Publisher":
            if len(cells) != 4:
                raise BenchmarkError("unrecognized layout (benchmark table columns)")
            cols = []
            for cell in cells[2:]:
                m = re.match(r"^(.*?) \(([a-z]{3,8})\)$", cell)
                name, effort = (m.group(1), m.group(2)) if m else (cell, None)
                if name not in names:
                    raise BenchmarkError("page identity mismatch (column %s)" % safe_text(name, 60))
                if effort is not None and effort not in EFFORTS:
                    effort = None
                cols.append((names[name], effort))
            if len({c[0] for c in cols}) != 2:
                raise BenchmarkError("page identity mismatch (columns)")
            if header_cols is not None and cols != header_cols:
                raise BenchmarkError("inconsistent benchmark table headers")
            header_cols = cols
            efforts = {mid: eff for mid, eff in cols}
            continue
        if header_cols is None or len(cells) != 4:
            continue
        spec = by_label.get((cells[0], cells[1]))
        if spec is None:
            continue
        values = {}
        for (mid, _eff), raw in zip(header_cols, cells[2:]):
            number, other, problem = _value(raw, spec[3])
            if problem:
                notes.append("%s: %s for %s — treated as unknown" % (spec[1], problem, mid))
            values[mid] = {"value": number, "other_effort": other}
        _store_metric("benchleader", metrics, spec, values, notes)
    if header_cols is None:
        raise BenchmarkError("unrecognized layout (no benchmark table header)")
    return {"updated_on": updated, "efforts": efforts, "metrics": metrics, "notes": notes,
            "layout": prov["layout"]}


def _parse_benchlm(pair, text):
    prov = PROVIDERS["benchlm"]
    lines = _lines(text)
    titles = [ln[2:].strip() for ln in lines if ln.startswith("# ")]
    if not titles or not _expected_title(pair, safe_text(titles[0], 200)):
        raise BenchmarkError("page identity mismatch (title)")
    canon = [ln for ln in lines[:40] if ln.startswith("- Canonical page:")]
    if len(canon) != 1 or canon[0].split(":", 1)[1].strip() != pair["page"]:
        raise BenchmarkError("page identity mismatch (canonical page)")
    updated = None
    for ln in lines[:40]:
        m = re.match(r"^- Last updated: ([A-Za-z]{3,9}) (\d{1,2}), (\d{4})$", ln.strip())
        if m:
            updated = _date_from(m.group(2), m.group(1), m.group(3))
            break
    breakdown = _section(lines, "Category Breakdown")
    if breakdown is None:
        raise BenchmarkError("unrecognized layout (no 'Category Breakdown' section)")
    names = {n: mid for mid, n in pair["models"]}
    by_label = {s[1]: s for s in prov["metrics"] if s[4] == "benchmark"}
    lanes = {s[1]: s for s in prov["metrics"] if s[4] == "composite"}
    metrics, notes = {}, []
    category, cols, seen_header = None, None, False
    for line in breakdown:
        h = _heading(line)
        if h and h[0] == 3:
            category, cols = safe_text(h[1], 80), None
            continue
        stripped = line.strip()
        lane_name, marker, lane_rest = stripped[2:].partition(" public-lane score: ")
        if stripped.startswith("- ") and marker and lane_name and lane_rest and category in lanes:
            name, rest = safe_text(lane_name, 80), safe_text(lane_rest, 120)
            if name not in names:
                raise BenchmarkError("page identity mismatch (lane score for %s)" % safe_text(name, 60))
            spec = lanes[category]
            m = re.match(r"^(\d{1,3}(?:\.\d{1,4})?) \((Supported|Estimated)\b", rest)
            entry = metrics.get(spec[0])
            if entry is None:
                label, publisher = expected_label("benchlm", spec)
                entry = {"key": spec[0], "label": label, "publisher": publisher,
                         "unit": spec[3], "kind": spec[4], "values": {}, "conflict": False, "estimated": False}
                metrics[spec[0]] = entry
            mid = names[name]
            if mid in entry["values"]:
                entry["conflict"] = True
                notes.append("%s: listed more than once — treated as unknown" % entry["label"])
            if m and 0 <= float(m.group(1)) <= 100:
                entry["values"][mid] = {"value": float(m.group(1)), "other_effort": False}
                if m.group(2) == "Estimated":
                    entry["estimated"] = True
            else:
                entry["values"][mid] = {"value": None, "other_effort": False}
            continue
        cells = _row(line)
        if cells is None or _is_separator(cells):
            continue
        if cells and cells[0] == "Benchmark":
            if len(cells) != 4 or cells[3] != "Winner":
                raise BenchmarkError("unrecognized layout (benchmark table columns)")
            if cells[1] not in names or cells[2] not in names or cells[1] == cells[2]:
                raise BenchmarkError("page identity mismatch (columns)")
            cols, seen_header = [names[cells[1]], names[cells[2]]], True
            continue
        if cols is None or len(cells) != 4:
            continue
        spec = by_label.get(cells[0])
        if spec is None:
            continue
        values = {}
        for mid, raw in zip(cols, cells[1:3]):
            number, other, problem = _value(raw, spec[3])
            if problem:
                notes.append("%s: %s for %s — treated as unknown" % (spec[1], problem, mid))
            values[mid] = {"value": number, "other_effort": other}
        _store_metric("benchlm", metrics, spec, values, notes)
    if not seen_header and not metrics:
        raise BenchmarkError("unrecognized layout (no benchmark tables)")
    for entry in metrics.values():
        if entry["conflict"]:
            entry["values"] = {m: {"value": None, "other_effort": False} for m in entry["values"]}
        for mid, _n in pair["models"]:
            entry["values"].setdefault(mid, {"value": None, "other_effort": False})
    return {"updated_on": updated, "efforts": {mid: None for mid, _n in pair["models"]}, "metrics": metrics,
            "notes": notes, "layout": prov["layout"]}


_PARSERS = {"benchleader": _parse_benchleader, "benchlm": _parse_benchlm}

_BOARD_MODEL_RE = re.compile(
    r"^\[([^\[\]]{1,80})\]\(https://www\.benchleader\.com/models/([a-z0-9-]{1,80})#([a-z]{2,8})\) "
    r"\[([^\[\]]{1,40})\]\(https://www\.benchleader\.com/models/([a-z0-9-]{1,80})#([a-z]{2,8})\) "
    r"([A-Za-z][A-Za-z ]{0,40})$")
_BOARD_MAX_ROWS = 400


def _discover_board_models(board, body, raw_body, header):
    """Match unique official names/developers; take slugs only from rows."""
    by_name = {name.casefold(): (mid, name, dev) for mid, name, dev in BOARD_CANDIDATES}
    found, ambiguous, source_slugs, invalid_slugs = {}, set(), {}, set()
    rows = 0
    for i in range(header + 1, len(body)):
        if len(raw_body[i]) > MAX_LINE_CHARS:
            raise BenchmarkError("unrecognized layout (over-long leaderboard row)")
        line = body[i].strip()
        if not line or _heading(line):
            break
        raw = [c.strip() for c in line[1:-1].split("|")] if line.startswith("|") and line.endswith("|") else None
        if i == header + 1 and raw is not None and _is_separator(raw):
            continue
        rows += 1
        if rows > _BOARD_MAX_ROWS:
            raise BenchmarkError("unrecognized layout (too many leaderboard rows)")
        cell = raw[1][:600] if raw is not None and len(raw) == 5 else ""
        match = _BOARD_MODEL_RE.match(cell) if cell else None
        linked = set(re.findall(r"/models/([a-z0-9-]{1,80})(?=[#)])", line))
        if (linked and (match is None or match.group(2) != match.group(5)
                        or match.group(3) != match.group(6) or match.group(3) not in EFFORTS
                        or match.group(4) != ("no reasoning" if match.group(3) == "none" else match.group(3))
                        or linked != {match.group(2)})):
            invalid_slugs.update(linked)
        if match and match.group(2) == match.group(5):
            source_slugs.setdefault(match.group(2), set()).add((match.group(1), match.group(7)))
        names = {name.casefold() for name in re.findall(r"\[([^\[\]]{1,80})\]\(", line)}
        mentioned = names & by_name.keys()
        if not mentioned:
            continue
        for key in mentioned:
            mid, name, dev = by_name[key]
            if (len(mentioned) != 1 or match is None or match.group(1) != name or match.group(7) != dev
                    or match.group(2) != match.group(5) or match.group(3) != match.group(6)
                    or match.group(3) not in EFFORTS
                    or match.group(4) != ("no reasoning" if match.group(3) == "none" else match.group(3))):
                ambiguous.add(mid)
            else:
                found.setdefault(mid, set()).add(match.group(2))
    reserved = {slug for _mid, _name, slug, _dev in board["models"]}
    slug_owners = {}
    for mid, slugs in found.items():
        for slug in slugs:
            slug_owners.setdefault(slug, set()).add(mid)
    extra = []
    for mid, name, dev in BOARD_CANDIDATES:
        slugs = found.get(mid, set())
        if mid in ambiguous or len(slugs) != 1:
            continue
        slug = next(iter(slugs))
        if (slug not in reserved and slug not in invalid_slugs and len(slug_owners[slug]) == 1
                and source_slugs.get(slug) == {(name, dev)}):
            extra.append((mid, name, slug, dev))
    return extra


def _parse_board(board, text):
    """A reviewed BenchLeader leaderboard page: identity (canonical URL,
    exact title, exact publisher line), the 'Data as of' date and, for the
    registered models ONLY, each row's model, stated reasoning effort,
    score and result publication date. A registered model's row in any
    other shape, a repeated (model, effort) row or an invalid value/date is
    unknown (never guessed). A malformed table row that links a registered
    model's page makes the (model, effort) slot(s) it names unknown — or,
    when its effort cannot be identified, every result of that model — so a
    well-formed duplicate is never silently preferred. The table ends only
    at a blank line or heading; a row missing a "|" delimiter is such a
    malformed row. An over-long line inside the table refuses the page.
    Rows that link no registered model are skipped without effect."""
    lines = _lines(text)
    if not lines or lines[0].strip() != "---":
        raise BenchmarkError("unrecognized layout (no front matter)")
    try:
        end = next(i for i in range(1, min(len(lines), 40)) if lines[i].strip() == "---")
    except StopIteration:
        raise BenchmarkError("unrecognized layout (front matter not closed)")
    urls = [ln for ln in lines[1:end] if ln.startswith("url:")]
    if len(urls) != 1 or urls[0][4:].strip().strip('"') != board["page"]:
        raise BenchmarkError("page identity mismatch (canonical url)")
    body = lines[end + 1:]
    titles = [ln[2:].strip() for ln in body if ln.startswith("# ")]
    if not titles or safe_text(titles[0], 200) != board["title"]:
        raise BenchmarkError("page identity mismatch (title)")
    if sum(1 for ln in body[:120] if ln.strip() == board["publisher_line"]) != 1:
        raise BenchmarkError("page identity mismatch (publisher)")
    updated = None
    for ln in body[:120]:
        m = re.match(r"^\*\*Data as of\*\*: (\d{1,2}) ([A-Za-z]{3,9}) (\d{4})$", ln.strip())
        if m:
            updated = _date_from(m.group(1), m.group(2), m.group(3))
            break
    results, notes = {}, []
    header_at = [i for i, ln in enumerate(body) if _row(ln) == ["#", "Model", "Score", "Index", "Published"]]
    if len(header_at) != 1:
        raise BenchmarkError("unrecognized layout (leaderboard table header)")
    raw_body = text.splitlines()[end + 1:]
    discovered = _discover_board_models(board, body, raw_body, header_at[0])
    by_slug = {slug: (mid, name, dev) for mid, name, slug, dev in tuple(board["models"]) + tuple(discovered)}
    rows = 0
    parsed = []                     # (model, effort, value, date) of well-formed rows
    seen = {}                       # (model, effort) -> rows naming it (well-formed or not)
    ambiguous_models = set()        # registered model named by a row whose effort is unidentifiable
    # The table is the contiguous block of non-blank lines after its header
    # (as in GitHub-flavoured Markdown: only a blank line or a heading ends
    # it). Every line in that block is a row: a line missing its leading
    # and/or trailing "|" is a MALFORMED row (it never ends the table early,
    # so a well-formed row elsewhere cannot hide a conflicting duplicate).
    # Text after the blank line is outside the table and never read here.
    for i in range(header_at[0] + 1, len(body)):
        if len(raw_body[i]) > MAX_LINE_CHARS:
            # _lines() blanks over-long lines; inside the table that would
            # silently end it, so the whole leaderboard is refused instead.
            raise BenchmarkError("unrecognized layout (over-long leaderboard row)")
        stripped = body[i].strip()
        if not stripped or _heading(stripped):
            break
        raw = None
        if len(stripped) > 1 and stripped.startswith("|") and stripped.endswith("|"):
            raw = [c.strip() for c in stripped[1:-1].split("|")]
        # The single Markdown delimiter row directly under the header is not
        # a data row; every other line (including any further separator-like
        # or malformed line) counts toward the row cap.
        if i == header_at[0] + 1 and raw is not None and _is_separator(raw):
            continue
        rows += 1
        if rows > _BOARD_MAX_ROWS:
            raise BenchmarkError("unrecognized layout (too many leaderboard rows)")
        if raw is not None and _is_separator(raw):
            continue
        # Only a row that links a REGISTERED model's page can affect
        # anything; rows about other models are skipped without effect.
        mentioned = [s for s in by_slug if "/models/%s#" % s in stripped or "/models/%s)" % s in stripped]
        if not mentioned:
            continue
        cell = raw[1][:600] if raw is not None and len(raw) == 5 else ""
        m = _BOARD_MODEL_RE.match(cell) if cell else None
        mid, name, dev = by_slug[mentioned[0]]
        effort = m.group(3) if m else None
        if (m is None or len(mentioned) != 1 or m.group(2) != mentioned[0] or m.group(5) != m.group(2)
                or m.group(6) != effort or effort not in EFFORTS or m.group(1) != name or m.group(7) != dev
                or m.group(4) != ("no reasoning" if effort == "none" else effort)):
            # Malformed row for a registered model: it still makes every
            # (model, effort) it could be about ambiguous — never ignored
            # while a well-formed row for the same slot stays usable.
            for slug in mentioned:
                smid = by_slug[slug][0]
                found = set(re.findall(r"/models/%s#([a-z]{1,12})\b" % re.escape(slug), stripped[:MAX_LINE_CHARS]))
                if found and found <= set(EFFORTS):
                    for eff in found:
                        seen[(smid, eff)] = seen.get((smid, eff), 0) + 2   # >1: ambiguous
                else:
                    ambiguous_models.add(smid)
                notes.append("%s: a leaderboard row in an unrecognized shape — the result(s) it could be about "
                             "are treated as unknown" % smid)
            continue
        seen[(mid, effort)] = seen.get((mid, effort), 0) + 1
        number, other, problem = _value(_cell(raw[2]), "%")
        if problem or other:
            notes.append("%s (%s): %s — treated as unknown" % (mid, effort, problem or "measured at another effort"))
            number = None
        published = raw[4] if _real_date(raw[4]) else None
        if published is None:
            notes.append("%s (%s): result date not stated or invalid — treated as unknown" % (mid, effort))
        parsed.append((mid, effort, number, published))
    unknown = {"value": None, "published_on": None, "conflict": True}
    for mid, effort, number, published in parsed:
        slot = results.setdefault(mid, {})
        if seen[(mid, effort)] > 1 or mid in ambiguous_models:
            slot[effort] = dict(unknown)
        else:
            slot[effort] = {"value": number, "published_on": published, "conflict": False}
    for (mid, effort), count in sorted(seen.items()):
        if count > 1:
            results.setdefault(mid, {})[effort] = dict(unknown)
            notes.append("%s (%s): listed more than once or ambiguously — treated as unknown" % (mid, effort))
    for mid in sorted(ambiguous_models):
        notes.append("%s: a row whose reasoning effort cannot be identified — every %s result is treated as "
                     "unknown" % (mid, mid))
    if not any(v["value"] is not None for slot in results.values() for v in slot.values()):
        raise BenchmarkError("no result for any reviewed model was found")
    return {"updated_on": updated, "results": results, "notes": notes, "layout": board["layout"],
            "discovered_models": discovered}


def parse_board(board, raw):
    """bytes -> parsed leaderboard record body (raises BenchmarkError)."""
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeError:
        raise BenchmarkError("page is not valid UTF-8")
    return _parse_board(board, text)


def parse_page(pair, raw):
    """bytes -> parsed record body (raises BenchmarkError)."""
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeError:
        raise BenchmarkError("page is not valid UTF-8")
    parsed = _PARSERS[pair["provider"]](pair, text)
    if not any(any(v["value"] is not None for v in m["values"].values()) for m in parsed["metrics"].values()):
        raise BenchmarkError("no allowlisted metric with a value for both or either model was found")
    return parsed


# ----------------------------------------------------------------- cache ---

def blank_cache():
    return {"schema_version": SCHEMA_VERSION, "kind": CACHE_KIND, "parser_version": PARSER_VERSION,
            "registry": registry_digest(), "records": {}, "attempts": {}}


def _valid_number(v):
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= 100)


def _validate_board_record(board, rec):
    keys = {"url", "page", "fetched_at", "fetched_epoch", "content_sha256", "parser_version", "layout",
            "updated_on", "results", "notes", "discovered_models"}
    if not isinstance(rec, dict) or set(rec) != keys:
        raise BenchmarkError("record fields")
    if rec["url"] != board["url"] or rec["page"] != board["page"] or rec["parser_version"] != BOARD_PARSER_VERSION:
        raise BenchmarkError("record identity")
    if rec["layout"] != board["layout"]:
        raise BenchmarkError("record layout")
    _validate_provenance(rec)
    allowed = {m[0] for m in board["models"]}
    slugs = {m[2] for m in board["models"]}
    candidates = {mid: (name, dev) for mid, name, dev in BOARD_CANDIDATES}
    discovered = rec["discovered_models"]
    if not isinstance(discovered, list) or len(discovered) > _BOARD_MAX_ROWS:
        raise BenchmarkError("record discovered identities")
    for model in discovered:
        if (not isinstance(model, list) or len(model) != 4
                or not all(isinstance(v, str) for v in model)):
            raise BenchmarkError("record discovered identity")
        mid, name, slug, dev = model
        if (mid in allowed or candidates.get(mid) != (name, dev) or slug in slugs
                or not re.fullmatch(r"[a-z0-9-]{1,80}", slug)):
            raise BenchmarkError("record discovered identity")
        allowed.add(mid)
        slugs.add(slug)
    if not isinstance(rec["results"], dict) or not set(rec["results"]) <= allowed:
        raise BenchmarkError("record results")
    for slot in rec["results"].values():
        if not isinstance(slot, dict) or not set(slot) <= set(EFFORTS):
            raise BenchmarkError("record results")
        for v in slot.values():
            if (not isinstance(v, dict) or set(v) != {"value", "published_on", "conflict"}
                    or not _valid_number(v["value"]) or not isinstance(v["conflict"], bool)
                    or (v["published_on"] is not None and not _real_date(v["published_on"]))
                    or (v["conflict"] and (v["value"] is not None or v["published_on"] is not None))):
                raise BenchmarkError("record result value")
    _validate_notes(rec)
    return rec


def _validate_provenance(rec):
    epoch = rec["fetched_epoch"]
    if (not isinstance(epoch, (int, float)) or isinstance(epoch, bool) or epoch != epoch
            or not 0 < epoch < 32503680000 or not isinstance(rec["content_sha256"], str)
            or not re.match(r"^[0-9a-f]{64}$", rec["content_sha256"])):
        raise BenchmarkError("record provenance")
    # The timestamp must be exactly the normalized form of the epoch this
    # tool wrote with it (no free text, no forged or inconsistent time).
    if not isinstance(rec["fetched_at"], str) or rec["fetched_at"] != _now_iso(epoch):
        raise BenchmarkError("record fetch time")
    if rec["updated_on"] is not None and not _real_date(rec["updated_on"]):
        raise BenchmarkError("record date")


def _validate_notes(rec):
    if not isinstance(rec["notes"], list) or len(rec["notes"]) > 50 or not all(
            isinstance(n, str) and len(n) <= 300 and n == safe_text(n, 300) for n in rec["notes"]):
        raise BenchmarkError("record notes")  # only ever written sanitized; anything else is forged


def validate_record(pair_id, rec):
    """Strict structural check of one cached record (raises BenchmarkError)."""
    if pair_id in BOARD_BY_ID:
        return _validate_board_record(BOARD_BY_ID[pair_id], rec)
    pair = PAIR_BY_ID.get(pair_id)
    if pair is None or not isinstance(rec, dict):
        raise BenchmarkError("unknown pair %r" % pair_id)
    keys = {"url", "page", "fetched_at", "fetched_epoch", "content_sha256", "parser_version", "layout",
            "updated_on", "efforts", "metrics", "notes"}
    if set(rec) != keys:
        raise BenchmarkError("record fields")
    if rec["url"] != pair["url"] or rec["page"] != pair["page"] or rec["parser_version"] != PARSER_VERSION:
        raise BenchmarkError("record identity")
    if rec["layout"] != PROVIDERS[pair["provider"]]["layout"]:
        raise BenchmarkError("record layout")
    _validate_provenance(rec)
    model_ids = {m for m, _n in pair["models"]}
    if not isinstance(rec["efforts"], dict) or set(rec["efforts"]) != model_ids or not all(
            e is None or e in EFFORTS for e in rec["efforts"].values()):
        raise BenchmarkError("record efforts")
    allowed = {s[0]: s for s in PROVIDERS[pair["provider"]]["metrics"]}
    if not isinstance(rec["metrics"], dict):
        raise BenchmarkError("record metrics")
    for key, m in rec["metrics"].items():
        spec = allowed.get(key)
        if (spec is None or not isinstance(m, dict)
                or set(m) != {"key", "label", "publisher", "unit", "kind", "values", "conflict", "estimated"}
                or m["key"] != key or m["unit"] != spec[3] or m["kind"] != spec[4]
                or not isinstance(m["label"], str) or not isinstance(m["conflict"], bool)
                or not isinstance(m["estimated"], bool) or not isinstance(m["values"], dict)
                or set(m["values"]) != model_ids):
            raise BenchmarkError("record metric %r" % key)
        if (m["label"], m["publisher"]) != expected_label(pair["provider"], spec):
            raise BenchmarkError("record metric label %r" % key)
        for v in m["values"].values():
            if (not isinstance(v, dict) or set(v) != {"value", "other_effort"} or not _valid_number(v["value"])
                    or not isinstance(v["other_effort"], bool)):
                raise BenchmarkError("record metric value %r" % key)
    _validate_notes(rec)
    return rec


def _real_date(value):
    """True only for an existing calendar date written as YYYY-MM-DD."""
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", value):
        return False
    try:
        return date(int(value[0:4]), int(value[5:7]), int(value[8:10])).isoformat() == value
    except ValueError:
        return False


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def _reject_constant(name):
    raise ValueError("non-standard JSON constant %s" % name)


def read_cache(path):
    """(cache, warning_or_None). Anything malformed is ignored as a whole."""
    blank = blank_cache()
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except FileNotFoundError:
        return blank, None
    except OSError as ex:
        return blank, "third-party comparison cache unreadable (%s) — ignored" % type(ex).__name__
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_CACHE_BYTES + 1)
    except OSError as ex:
        return blank, "third-party comparison cache unreadable (%s) — ignored" % type(ex).__name__
    if len(raw) > MAX_CACHE_BYTES:
        return blank, "third-party comparison cache is too large — ignored"
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
        if (not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION
                or doc.get("kind") != CACHE_KIND):
            raise BenchmarkError("unsupported schema")
        if doc.get("parser_version") != PARSER_VERSION or doc.get("registry") != registry_digest():
            return blank, ("third-party comparison cache was written for another parser/registry version — "
                           "ignored until the next successful fetch")
        records, attempts = {}, {}
        if not isinstance(doc.get("records"), dict) or not isinstance(doc.get("attempts"), dict):
            raise BenchmarkError("malformed records/attempts")
        for pid, rec in doc["records"].items():
            records[pid] = validate_record(pid, rec)
        for pid, att in doc["attempts"].items():
            if pid in SOURCE_BY_ID and isinstance(att, dict):
                err, at = att.get("last_error"), att.get("last_attempt_at")
                attempts[pid] = {"last_attempt_at": safe_text(at, 40) if isinstance(at, str) else None,
                                 "last_error": safe_text(err, 200) if isinstance(err, str) else None}
        return dict(blank, records=records, attempts=attempts), None
    except (BenchmarkError, ValueError, TypeError, KeyError, AttributeError, UnicodeError, RecursionError) as ex:
        return blank, "third-party comparison cache is invalid (%s) — ignored" % safe_text(ex, 120)


def _write_cache(path, cache):
    """Atomic private write (0600) of the evidence cache."""
    directory = os.path.dirname(path)
    if os.path.islink(directory) or os.path.islink(path):
        raise OSError("refusing to write through a symlink")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    data = json.dumps(cache, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    fd, tmp = tempfile.mkstemp(prefix=".benchmark-evidence.", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# --------------------------------------------------------------- refresh ---

def fetch_disabled_reason(offline=False, extra_disabled=None):
    if offline:
        return "offline: cached copies only (no network request)"
    if os.environ.get(FETCH_ENV, "").strip().lower() in ("0", "off", "false", "no"):
        return "network fetch disabled (%s=0): cached copies only" % FETCH_ENV
    return extra_disabled


def refresh(path, now, fetch, disabled_reason=None, fetcher=None):
    """fetch=True: GET every reviewed page not fetched within the last 5
    minutes (one shared deadline; failures keep the last valid copy) and
    save the cache. fetch=False: cache only (no network, no writes).
    Returns the comparison context."""
    cache, warning = read_cache(path)
    notes, changed = {}, False
    deadline = time.monotonic() + DEADLINE_SECONDS
    transport = fetcher or default_fetch
    for pair in SOURCES:
        pid = pair["id"]
        is_board = pid in BOARD_BY_ID
        rec = cache["records"].get(pid)
        if not fetch:
            notes[pid] = disabled_reason or "cache only (no network)"
            continue
        if rec is not None and 0 <= now - rec["fetched_epoch"] < MIN_INTERVAL_SECONDS:
            notes[pid] = "reused a copy fetched within the last %d min" % (MIN_INTERVAL_SECONDS // 60)
            continue
        changed = True
        try:
            if time.monotonic() > deadline:
                raise BenchmarkError("skipped: the %ds deadline for all comparison pages was reached"
                                     % DEADLINE_SECONDS)
            raw = transport(pair["url"], TIMEOUT_SECONDS, MAX_BYTES, deadline)
            if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_BYTES:
                raise BenchmarkError("transport returned no bytes or too many")
            parsed = parse_board(pair, raw) if is_board else parse_page(pair, raw)
            new = {"url": pair["url"], "page": pair["page"], "fetched_at": _now_iso(now),
                   "fetched_epoch": float(now), "content_sha256": hashlib.sha256(bytes(raw)).hexdigest(),
                   "parser_version": BOARD_PARSER_VERSION if is_board else PARSER_VERSION,
                   "layout": parsed["layout"], "updated_on": parsed["updated_on"],
                   "notes": [safe_text(n, 300) for n in parsed["notes"][:50]]}
            if is_board:
                new["results"] = parsed["results"]
                new["discovered_models"] = parsed["discovered_models"]
            else:
                new["efforts"], new["metrics"] = parsed["efforts"], parsed["metrics"]
            cache["records"][pid] = validate_record(pid, json.loads(json.dumps(new)))
            cache["attempts"][pid] = {"last_attempt_at": _now_iso(now), "last_error": None}
            notes[pid] = "refreshed now"
        except KeyboardInterrupt:
            raise
        except Exception as ex:  # noqa: BLE001 - a broken page/transport must never break p
            err = safe_text(ex, 200) or type(ex).__name__
            cache["attempts"][pid] = {"last_attempt_at": _now_iso(now), "last_error": err}
            notes[pid] = "REFRESH FAILED (%s): showing the last valid copy, if any" % err
    if changed:
        try:
            _write_cache(path, cache)
        except OSError as ex:
            warning = ((warning + "; ") if warning else "") + "could not save third-party comparisons (%s)" % (
                type(ex).__name__)
    return context(cache, now, notes, warning)


def _status(rec, now):
    if rec is None:
        return "missing", None
    age = now - rec["fetched_epoch"]
    return ("future" if age < 0 else ("stale" if age > FRESH_SECONDS else "fresh")), age


def context(cache, now, notes=None, warning=None):
    notes = notes or {}
    pairs, boards = {}, {}
    for src in SOURCES:
        pid = src["id"]
        rec = cache["records"].get(pid)
        status, age = _status(rec, now)
        st = {"provider": PROVIDERS[src["provider"]], "record": rec, "status": status, "age": age,
              "note": notes.get(pid) or "cache only (no network)",
              "last_error": cache["attempts"].get(pid, {}).get("last_error")}
        if pid in BOARD_BY_ID:
            st["board"] = src
            boards[pid] = st
        else:
            st["pair"] = src
            pairs[pid] = st
    payload = {"registry": registry_digest(),
               "pairs": [[pid, s["status"], _canonical_sha256(s["record"]) if s["record"] else None]
                         for pid, s in sorted(pairs.items())],
               "boards": [[pid, s["status"], _canonical_sha256(s["record"]) if s["record"] else None]
                          for pid, s in sorted(boards.items())]}
    return {"pairs": pairs, "boards": boards, "warning": warning, "available": True,
            "today": datetime.fromtimestamp(now, timezone.utc).date().isoformat(),
            "policy": BENCHMARK_POLICY_VERSION,
            "digest": hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()}


def unavailable_context(reason):
    """Context used when this module cannot be loaded or used at all."""
    reason = safe_text(reason, 200)
    return {"pairs": {}, "boards": {}, "warning": reason, "available": False, "policy": BENCHMARK_POLICY_VERSION,
            "digest": hashlib.sha256(("unavailable:" + reason).encode("utf-8")).hexdigest()}


# ------------------------------------------------------------ comparison ---

def empty_comparison(route=None):
    return {"fresh": [], "stale": [], "research": [], "supports": False, "verdict": "none", "higher": 0,
            "lower": 0, "counted": [], "conflicts": [], "mixed": False, "providers_disagree": False,
            "route": route, "role_note": ROLE_NOTES.get(route), "policy_version": BENCHMARK_POLICY_VERSION}


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if _real_date(value):
        return date.fromisoformat(value)
    return None


def relevance(family, route):
    """(relevant, text): whether a benchmark family measures the work of
    the route (copilot-model-refresh route key) — FAMILIES is the only
    source; everything else is context."""
    if family is None:
        return False, ("an aggregator's own composite of many benchmarks: not role-specific and it would re-count "
                       "the same runs — never counted")
    fam = FAMILIES[family]
    if route is None:
        return False, "measures %s; no route given — context only" % fam["measures"]
    if route in fam["roles"]:
        return True, "relevant to the %s route: measures %s" % (route, fam["measures"])
    return False, "measures %s — not a measure of the %s route's work (context only)" % (fam["measures"], route)


def result_age_problem(dates, today):
    """None when every result date is stated, not in the future and at most
    RESULT_MAX_AGE_DAYS old; else why the result cannot count."""
    if today is None:
        return "today's date is unknown, so the result age cannot be checked"
    if not dates or any(d is None for d in dates):
        return ("result date not stated by the source (a page's own 'updated' date is not the date of the run) — "
                "its age cannot be checked")
    ages = [(today - date.fromisoformat(d)).days for d in dates]
    if min(ages) < 0:
        return "a result is dated after today — refused"
    if max(ages) > RESULT_MAX_AGE_DAYS:
        return "a result is older than %d days (dated %s) — too old to count" % (RESULT_MAX_AGE_DAYS, min(dates))
    return None


def _metric(key, label, publisher, unit, kind, family, run, cur, cand, comparable, why_not, dates, route,
            observed):
    """`observed`: per side ("current"/"candidate") the [effort, value] the
    source actually states for that model on this row (effort stated by the
    source, a real value, not flagged as another effort, duplicated or
    estimated), else None — used only to detect contradicting sources."""
    relevant, rel_text = relevance(family, route)
    return {"key": key, "label": label, "publisher": publisher, "unit": unit, "kind": kind, "current": cur,
            "candidate": cand, "comparable": comparable, "why_not": why_not, "family": family, "run": run,
            "relevant": relevant, "relevance": rel_text, "result_dates": list(dates), "counted": False,
            "not_counted": None, "observed": dict(observed)}


def _pair_entry(st, current, candidate, current_effort, candidate_effort, route):
    pair, rec = st["pair"], st["record"]
    provider = pair["provider"]
    order = [s[0] for s in st["provider"]["metrics"]]
    metrics = []
    for key in sorted(rec["metrics"], key=order.index):
        m = rec["metrics"][key]
        cur, cand = m["values"][current], m["values"][candidate]
        if cur["value"] is None and cand["value"] is None:
            continue
        comparable = (cur["value"] is not None and cand["value"] is not None and not cur["other_effort"]
                      and not cand["other_effort"] and not m["conflict"] and not m["estimated"])
        why = None
        if not comparable:
            if m["conflict"]:
                why = "row duplicated on the page"
            elif m["estimated"]:
                why = "marked as estimated by the aggregator"
            elif cur["other_effort"] or cand["other_effort"]:
                why = "measured at another effort setting"
            else:
                why = "only one model has a value"
        family, run = METRIC_EVALS[(provider, key)]
        observed = {}
        for side, mid, v in (("current", current, cur), ("candidate", candidate, cand)):
            usable = (v["value"] is not None and not v["other_effort"] and not m["conflict"] and not m["estimated"]
                      and rec["efforts"].get(mid) is not None)
            observed[side] = [rec["efforts"][mid], v["value"]] if usable else None
        metrics.append(_metric(key, m["label"], m["publisher"], m["unit"], m["kind"], family, run, cur["value"],
                               cand["value"], comparable, why, (None, None), route, observed))
    efforts = dict(rec["efforts"])
    setup_matches = (current_effort is not None and candidate_effort is not None
                     and efforts.get(current) == current_effort and efforts.get(candidate) == candidate_effort)
    return {"pair_id": pair["id"], "source_kind": "comparison", "provider": st["provider"]["label"],
            "limits": st["provider"]["limits"], "page": pair["page"], "updated_on": rec["updated_on"],
            "fetched_at": rec["fetched_at"], "age": st["age"], "status": st["status"], "efforts": efforts,
            "metrics": metrics, "setup_matches": setup_matches,
            "setup": "each row as republished by %s from the publisher named on it; harness per publisher; no "
                     "per-result date on this page" % st["provider"]["label"]}


def _board_entry(st, current, candidate, current_effort, candidate_effort, route):
    board, rec = st["board"], st["record"]
    ids = {m[0] for m in board["models"]} | {m[0] for m in rec["discovered_models"]}
    if current not in ids or candidate not in ids or current_effort not in EFFORTS or candidate_effort not in EFFORTS:
        return None
    cur = rec["results"].get(current, {}).get(current_effort)
    cand = rec["results"].get(candidate, {}).get(candidate_effort)
    if cur is None and cand is None:
        return None
    # Only what the page actually shows: a model's effort is "observed" only
    # when a single usable row at exactly that level exists (fail closed).
    cur_ok = cur is not None and not cur["conflict"] and cur["value"] is not None
    cand_ok = cand is not None and not cand["conflict"] and cand["value"] is not None
    cur_v = cur["value"] if cur_ok else None
    cand_v = cand["value"] if cand_ok else None
    comparable = cur_ok and cand_ok
    why = None
    if not comparable:
        if (cur and cur["conflict"]) or (cand and cand["conflict"]):
            why = "a row is listed more than once or ambiguously on the leaderboard (unknown)"
        else:
            why = "only one model has a usable published result at these exact levels"
    spec = board["metric"]
    observed = {"current": [current_effort, cur_v] if cur_ok else None,
                "candidate": [candidate_effort, cand_v] if cand_ok else None}
    metric = _metric(spec[0], spec[1], spec[2], spec[3], spec[4], board["family"], board["run"], cur_v, cand_v,
                     comparable, why, ((cur or {}).get("published_on") if cur_ok else None,
                                       (cand or {}).get("published_on") if cand_ok else None), route, observed)
    return {"pair_id": board["id"], "source_kind": "board", "provider": st["provider"]["label"],
            "limits": ("aggregator leaderboard: every row states the model's reasoning effort and the date the "
                       "result was published; only the rows at this route's exact levels are used"),
            "page": board["page"], "updated_on": rec["updated_on"], "fetched_at": rec["fetched_at"],
            "age": st["age"], "status": st["status"],
            "efforts": {current: current_effort if cur_ok else None, candidate: candidate_effort if cand_ok else None},
            "requested_efforts": {current: current_effort, candidate: candidate_effort},
            "metrics": [metric], "setup_matches": comparable, "setup": board["setup"], "evaluator": board["evaluator"],
            "reference_only": board.get("reference_only", False)}


def matching_board_identities(bctx, models):
    """Both fresh fixed boards must identify each model by the same source slug."""
    boards = bctx.get("boards") or {}
    ids = ("benchleader-board:aa-frontiercode-2.0", "benchleader-board:aa-terminal-bench-4.1")
    entries = [boards.get(key) for key in ids]
    if any(not entry or entry["status"] != "fresh" or entry["record"] is None for entry in entries):
        return False
    for mid in models:
        identities = []
        for entry in entries:
            all_models = list(entry["board"]["models"]) + entry["record"]["discovered_models"]
            matching = [tuple(m) for m in all_models if m[0] == mid]
            if len(matching) != 1:
                return False
            identities.append(matching[0])
        if identities[0] != identities[1]:
            return False
    return True


def _count(entry, x, today):
    """Why one metric of one entry does not count (None = it counts)."""
    if entry["status"] != "fresh":
        return "copy not fresh (retrieved over 24 h ago or future-dated) — reference only"
    if not x["comparable"]:
        return "not comparable: %s" % x["why_not"]
    if entry.get("reference_only"):
        return "reviewed for context only — never used to recommend a model"
    if not x["relevant"]:
        return x["relevance"]
    if x["run"].startswith("unknown:"):
        return "the source does not say who ran this result"
    if not entry["setup_matches"]:
        return "the source's stated reasoning effort differs from this route's levels or is not stated"
    return result_age_problem(x["result_dates"], today)


def _research(current, candidate, current_effort, candidate_effort, route, today):
    out = []
    for r in RESEARCH:
        vals, effs = dict(r["values"]), dict(r["efforts"])
        if set(vals) != {current, candidate}:
            continue
        relevant, rel_text = relevance(r["family"], route)
        out.append({"id": r["id"], "source": r["source"], "page": r["page"], "published_on": r["published_on"],
                    "reviewed_on": r["reviewed_on"],
                    "age_days": (today - date.fromisoformat(r["published_on"])).days if today else None,
                    "benchmark": r["benchmark"], "evaluator": r["evaluator"], "independent": r["independent"],
                    "setup": r["setup"], "unit": r["unit"], "current": vals[current], "candidate": vals[candidate],
                    "efforts": {current: effs[current], candidate: effs[candidate]},
                    "setup_matches": effs[current] == current_effort and effs[candidate] == candidate_effort,
                    "relevant": relevant, "relevance": rel_text, "counted": False,
                    "not_counted": "bundled citation only (not fetched, never refreshed%s) — never counted" % (
                        "; vendor-reported, not an independent evaluation" if not r["independent"] else "")})
    return out


def comparison(bctx, current, candidate, current_effort=None, candidate_effort=None, route=None, today=None):
    """Evidence for the DIRECTED pair current -> candidate on one route
    (route = copilot-model-refresh route key; today = the date result ages
    are measured against, default: the context's date).

    Returns {"fresh": [entry], "stale": [entry], "research": [citation],
    "verdict": "none" | "favours" | "adverse" | "mixed", "higher", "lower",
    "counted": [run], "conflicts": [label], "supports": verdict == "favours",
    "mixed", "providers_disagree", "route", "role_note", "policy_version"}.

    Entries come from the reviewed comparison pages (efforts as stated per
    column) and leaderboards (only rows at the route's exact levels). Every
    metric carries its family, underlying run, role relevance, result dates
    and `counted` / `not_counted` (see _count: fresh copy, comparable,
    relevant to the route, evaluator known, stated effort equal to the
    route's levels, both results dated <= RESULT_MAX_AGE_DAYS and not in the
    future). A run republished by several sources counts once. Any FRESH
    source stating a different value for the same run, model and reasoning
    effort — even an undated, context-only row — refutes it: nothing about
    that run at that effort counts (listed in `conflicts`); a context-only
    row is never made eligible by this. Leaderboard entries name only the
    rows actually observed (a missing/ambiguous row is None in `efforts`,
    and nothing is then compared).
    `verdict` over the counted runs: "favours" = >= 1 higher for the
    candidate and none lower — used only to OFFER an option (and draft it if
    it is the only one), never to choose one. `mixed` / `providers_disagree`
    are disclosures over every fresh comparable metric / composite."""
    out = empty_comparison(route)
    if not bctx or not bctx.get("available") or current == candidate:
        return out
    day = _as_date(today) or _as_date(bctx.get("today"))
    want = {current, candidate}
    entries = []
    for pid in sorted(bctx.get("pairs") or {}):
        st = bctx["pairs"][pid]
        if {m for m, _n in st["pair"]["models"]} != want or st["record"] is None:
            continue
        entries.append(_pair_entry(st, current, candidate, current_effort, candidate_effort, route))
    for bid in sorted(bctx.get("boards") or {}):
        st = bctx["boards"][bid]
        if st["record"] is None:
            continue
        entry = _board_entry(st, current, candidate, current_effort, candidate_effort, route)
        if entry is not None:
            entries.append(entry)
    discovered_ids = {mid for mid, _name, _dev in BOARD_CANDIDATES}
    discovered_pair = want & discovered_ids
    identity_problem = bool(discovered_pair) and not matching_board_identities(bctx, discovered_pair)
    if identity_problem:
        out["conflicts"].append("leaderboard model identity is ambiguous or not corroborated")
    for entry in entries:
        for x in entry["metrics"]:
            if identity_problem:
                # This applies to every source and every consumer, not just
                # Fusion's terminal-board check: a score for an ambiguous
                # identity must not authorize or veto a routing decision.
                x["comparable"] = False
                x["why_not"] = "leaderboard model identity is ambiguous or not corroborated"
                x["observed"] = {"current": None, "candidate": None}
                entry["setup_matches"] = False
            x["not_counted"] = _count(entry, x, day)
            x["counted"] = x["not_counted"] is None
        out["fresh" if entry["status"] == "fresh" else "stale"].append(entry)
    # Contradictions: every value a FRESH source actually states for the same
    # underlying run, model and reasoning effort — counted or context-only
    # (e.g. an undated comparison-page row) — must agree, or nothing about
    # that run at that effort counts. A context-only row is only ever used to
    # REFUTE a counted one, never to make anything count.
    stated = {}
    for e in out["fresh"]:
        if e.get("reference_only"):
            continue
        for x in e["metrics"]:
            if x["run"].startswith("unknown:"):
                continue
            for side in ("current", "candidate"):
                obs = x["observed"].get(side)
                if obs is not None:
                    stated.setdefault((x["run"], side, obs[0]), set()).add(obs[1])
    disputed = {k for k, values in stated.items() if len(values) > 1}
    for e in out["fresh"]:
        if e.get("reference_only"):
            continue
        for x in e["metrics"]:
            keys = [(x["run"], side, x["observed"][side][0]) for side in ("current", "candidate")
                    if x["observed"].get(side) is not None]
            if not any(k in disputed for k in keys):
                continue
            text = ("sources report different values for this same run at the same reasoning effort — conflicted, "
                    "not counted")
            if x["counted"]:
                if x["label"] not in out["conflicts"]:
                    out["conflicts"].append(x["label"])
            elif x["not_counted"] and not x["not_counted"].startswith("sources report different values"):
                text += "; also: " + x["not_counted"]
            x["counted"] = False
            x["not_counted"] = text
    # One vote per underlying run (all remaining counted rows of a run agree).
    by_run = {}
    for e in out["fresh"]:
        for x in e["metrics"]:
            if x["counted"]:
                by_run.setdefault(x["run"], []).append((e, x))
    for run in sorted(by_run):
        items = by_run[run]
        if len({(x["current"], x["candidate"]) for _e, x in items}) > 1:
            for _e, x in items:
                x["counted"] = False
                x["not_counted"] = "sources report different values for this same run — conflicted, not counted"
            out["conflicts"].append(items[0][1]["label"])
            continue
        first_e, first = items[0]
        for e, x in items[1:]:
            x["counted"] = False
            x["not_counted"] = "the same underlying run as %s's row — counted once" % first_e["provider"]
        out["counted"].append({"run": run, "label": first["label"], "publisher": first["publisher"],
                               "provider": first_e["provider"], "unit": first["unit"], "current": first["current"],
                               "candidate": first["candidate"], "result_dates": list(first["result_dates"]),
                               "direction": (first["candidate"] > first["current"])
                               - (first["candidate"] < first["current"])})
    higher = sum(1 for c in out["counted"] if c["direction"] > 0)
    lower = sum(1 for c in out["counted"] if c["direction"] < 0)
    out["higher"], out["lower"] = higher, lower
    out["verdict"] = ("none" if not higher and not lower else "favours" if not lower
                      else "adverse" if not higher else "mixed")
    out["supports"] = out["verdict"] == "favours"
    out["research"] = _research(current, candidate, current_effort, candidate_effort, route, day)
    # Disclosures (never a verdict): listed comparable metrics point in both
    # directions, and/or two providers' own composite scores disagree.
    dirs = {(x["candidate"] > x["current"]) - (x["candidate"] < x["current"])
            for e in out["fresh"] for x in e["metrics"] if x["comparable"]}
    out["mixed"] = 1 in dirs and -1 in dirs
    by_provider = {}
    for e in out["fresh"]:
        for x in e["metrics"]:
            if x["comparable"] and x["kind"] == "composite" and x["candidate"] != x["current"]:
                by_provider.setdefault(e["provider"], set()).add(x["candidate"] > x["current"])
    seen = set()
    for value in by_provider.values():
        seen |= value
    out["providers_disagree"] = len(by_provider) > 1 and len(seen) > 1
    return out
