#!/usr/bin/env python3
"""Offline behavioral contracts for the local-only model refresh transaction.

Facts/prices supplied by tests are SYNTHETIC fixtures, not model-quality or
availability claims. Tests for bundled citations exercise the shipped data.
Every writable path is under a fresh temporary HOME. The real shared pricing
parser runs, but its transport is always injected.
"""

import contextlib
import copy
import difflib
import fcntl
import functools
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "bin" / "copilot-model-refresh.py"
REPORT = ROOT / "bin" / "copilot-task-report.py"
NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc).timestamp()
DAY = 86400
CHEAP = "fixture-cheap"
UNKNOWN = "fixture-unassessed"
SOL = "gpt-6.1-sol"
NEW = "gpt-6.2-sol"
DOC_ONLY = "fixture-docs-only"
USER_ONLY = "fixture-user-only"

# Historical fixed defaults for price-comparison/transaction regressions.
# These are deliberately independent of the current shipped Auto policy.
LEGACY_MODELS = {
    "discovery": "gpt-6-luna",
    "planner": "gpt-6.1-sol",
    "coder": "gpt-6.1-sol",
    "coder.small_casual": "gpt-6.1-terra",
    "intermediate-coder": "gpt-6.2-sol",
    "senior-coder": "claude-opus-5.5",
    "reviewer": "claude-sonnet-5.5",
    "reviewer.stronger": "claude-opus-5.5",
    "tester": "gpt-6.1-sol",
    "test-reviewer": "claude-sonnet-5.5",
    "task": "gpt-6-luna",
}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RefreshCase(unittest.TestCase):
    # Legacy fixed-model baselines support both cost-led and balanced tests.
    TEST_POLICY = "cost-led"
    TEST_DETAILS = True
    INTERMEDIATE_FIXTURE_BASELINE = None
    LEGACY_DEFAULTS = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="model-refresh-test-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        # A non-default COPILOT_HOME catches accidental settings/state writes
        # to ~/.copilot, while the shared pricing module is explicitly isolated.
        clean_env = {k: v for k, v in os.environ.items()
                     if not k.startswith(("COPILOT_", "XDG_"))}
        clean_env.update(
            HOME=str(self.home), COPILOT_HOME=str(self.home / "custom-copilot"),
            COPILOT_TASK_REPORT_PRICING_FETCH="1", PYTHONDONTWRITEBYTECODE="1",
            TZ="UTC0",
        )
        self.env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self.env_patch.start()
        if hasattr(time, "tzset"):
            time.tzset()
        self.addCleanup(self.restore_environment)
        self.mod = load_module("model_refresh_under_test", HELPER)
        if self.TEST_POLICY:
            self.mod.build_context = functools.partial(
                self.mod.build_context, policy=self.TEST_POLICY)
        for target in ("socket.getaddrinfo", "socket.create_connection",
                       "socket.socket.connect", "socket.socket.connect_ex"):
            guard = mock.patch(target, side_effect=AssertionError("live network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)
        self.pricing = load_module("refresh_pricing_under_test", REPORT)
        self.paths = self.mod.Paths()
        self.pricing.SUPPORT_DIR = str(self.home / "isolated-pricing")
        self.mod.PRICING_MODULE = self.pricing
        self.routing = self.home / "routing.yaml"
        routing = (ROOT / "config" / "agent-routing.yaml").read_text(encoding="utf-8")
        if self.LEGACY_DEFAULTS:
            for key, model in LEGACY_MODELS.items():
                if key == "coder.small_casual":
                    pattern = r"(  small_casual_implementation:\n    agent: coder\n    model: )[^\n]+"
                elif key == "reviewer.stronger":
                    pattern = (r"(    stronger_override:\n(?:      #[^\n]*\n)*"
                               r"      when: [^\n]+\n      agent: reviewer\n      model: )[^\n]+")
                else:
                    pattern = rf"(  {re.escape(key)}:\n    role: [^\n]+\n    copilot: \{{ model: )[^,]+"
                routing, count = re.subn(pattern, rf"\g<1>{model}", routing)
                self.assertEqual(count, 1, key)
        if self.INTERMEDIATE_FIXTURE_BASELINE:
            routing, count = re.subn(
                r"(  intermediate-coder:\n    role: [^\n]+\n    copilot: \{ model: )[^,]+",
                rf"\g<1>{self.INTERMEDIATE_FIXTURE_BASELINE}", routing)
            self.assertEqual(count, 1)
        self.write(self.routing, routing)
        self.catalog_path = self.home / "catalog.json"
        os.environ["COPILOT_MODEL_REFRESH_ROUTING"] = str(self.routing)
        os.environ["COPILOT_MODEL_REFRESH_CATALOG"] = str(self.catalog_path)
        self.defaults, _, _ = self.mod.load_defaults(self.paths)
        ids = {v["model"] for v in self.defaults.values()} | {CHEAP}
        if not self.LEGACY_DEFAULTS:
            ids.discard("auto")
            ids.update(self.mod.AUTO_POLICY_REFERENCES.values())
        self.ids = sorted(ids)
        self.catalog = {
            "schema_version": 1, "kind": self.mod.CATALOG_KIND,
            "reviewed_on": "2026-11-15", "expires_on": "2026-12-15",
            "sources": {"fixture": {
                "url": "https://docs.github.com/fixture-not-a-model-claim",
                "retrieved_on": "2026-11-15",
            }},
            "routes": {},
            "models": {mid: {
                "display_name": mid, "provider": "OpenAI",
                "category": "Powerful", "task_area": "Fixture coding",
                "one_million_context": True, "configurable_reasoning": True,
                "copilot_cli_client": "included", "sources": ["fixture"],
            } for mid in self.ids},
        }
        self.config = {
            "available_models": {"verified_on": "2026-11-16", "models": self.ids},
            "verified_capabilities": {
                "verified_on": "2026-11-16",
                "models": {mid: {"reasoning_levels": ["low", "medium", "high", "xhigh"]}
                           for mid in self.ids},
            },
        }
        self.save_catalog()
        self.save_config()
        self.initial_settings = {"theme": "user-theme", "subagents": {
            "maxConcurrent": 3, "agents": {"unrelated-agent": {"model": "human-choice"}}}}
        self.write_json(self.paths.settings, self.initial_settings)
        os.chmod(self.paths.settings, 0o640)
        self.fetches = []
        self.markdown = self.make_markdown()
        self.mod.PRICING_FETCHER = self.fetch
        self.pricing.PRICING_FETCHER = self.fetch

    def restore_environment(self):
        self.env_patch.stop()
        if hasattr(time, "tzset"):
            time.tzset()

    @contextlib.contextmanager
    def local_timezone(self, tz):
        try:
            with mock.patch.dict(os.environ, {"TZ": tz}):
                time.tzset()
                yield
        finally:
            time.tzset()

    def write(self, path, data):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())

    def write_json(self, path, data):
        self.write(path, json.dumps(data, indent=2))

    def read_json(self, path):
        return json.loads(Path(path).read_text())

    def save_catalog(self):
        self.write_json(self.catalog_path, self.catalog)

    def save_config(self):
        self.write_json(self.paths.user_config, self.config)

    def make_markdown(self, cheap=5, cheap_long=None, baseline=10, categories=None):
        lines = [
            "## Pricing tables", "", "Prices are in USD per 1 million tokens.", "", "### OpenAI",
            "| Model | Release status | Category | Tier | Threshold (input tokens) | Input | Cached input | Cache write | Output |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for mid in self.ids + [UNKNOWN]:
            cost = cheap if mid == CHEAP else (0.01 if mid == UNKNOWN else baseline)
            category = (categories or {}).get(mid, "Powerful")
            tiers = [("Default", "Not applicable", cost)]
            if mid == CHEAP and cheap_long is not None:
                tiers = [("Default", "≤ 272K", cost), ("Long context", "> 272K", cheap_long)]
            for tier, threshold, rate in tiers:
                lines.append("| %s | GA | %s | %s | %s | $%s | $%s | $%s | $%s |" %
                             (mid, category, tier, threshold, rate, rate, rate, rate))
        return "\n".join(lines).encode()

    def fetch(self, url, timeout, max_bytes):
        self.fetches.append((url, timeout, max_bytes))
        return self.markdown

    def seed_cache(self, age=0, markdown=None, now=NOW):
        snapshot = self.pricing.build_official_snapshot(
            self.markdown if markdown is None else markdown, now - age)
        self.write_json(self.pricing.official_pricing_cache_path(), snapshot)
        return snapshot

    def cli(self, *args, now=NOW):
        args = list(args)
        if args and args[0] in ("preview", "propose"):
            if self.TEST_POLICY == "cost-led" and "--cost-led" not in args:
                args.append("--cost-led")
            if self.TEST_DETAILS and "--details" not in args:
                args.append("--details")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.mod.main(list(args), now=now)
        return rc, out.getvalue(), err.getvalue()

    def proposal(self):
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 0, out + err)
        markers = [line.split("\t")[1] for line in out.splitlines()
                   if line.startswith("PROPOSAL\t")]
        self.assertEqual(len(markers), 1, out)
        self.assertRegex(markers[0], r"^[0-9a-f]{16}$")
        return markers[0]

    def apply(self):
        proposal_id = self.proposal()
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 0, out + err)
        return out

    def routing_bytes(self):
        return {p: Path(p).read_bytes() if Path(p).exists() else None for p in (
            self.paths.settings, self.paths.instructions, self.paths.effective, self.paths.state)}

    def decisions(self, now=NOW):
        self.seed_cache(now=now)
        return {r["key"]: r for r in self.mod.evaluate(
            self.mod.build_context(self.paths, now))}

    def live_routes(self, output):
        rows = {}
        for line in output.splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            key, *cells = line.split()
            self.assertIn(key, self.defaults, line)
            self.assertNotIn(key, rows, line)
            rows[key] = dict(cell.split("=", 1) for cell in cells)
            self.assertEqual(set(rows[key]), set(self.mod.FIELDS))
        self.assertEqual(set(rows), set(self.defaults))
        return rows

    def assert_no_changes(self, rows, reason=None):
        self.assertEqual(len(rows), 11)
        for row in rows.values():
            self.assertIsNone(row["proposed"], row)
            if reason:
                reasons = row["reason"] + repr(row["blocked"])
                self.assertIn(reason, reasons)


class TestRefreshLifecycle(RefreshCase):
    def test_help_is_effect_free_even_without_catalog_or_pricing(self):
        self.catalog_path.unlink()
        before = sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))
        with mock.patch.object(self.mod, "load_pricing_module", side_effect=AssertionError("loaded pricing")):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as ex:
                    self.mod.main(["--help"], now=NOW)
        self.assertEqual(ex.exception.code, 0)
        self.assertIn("propose", out.getvalue())
        self.assertEqual(before, sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*")))

    def test_status_is_cache_only_and_does_not_write(self):
        before = self.routing_bytes()
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("Current effective routing", out)
        self.assertEqual(self.fetches, [])
        self.assertEqual(before, self.routing_bytes())
        self.assertFalse(Path(self.paths.state_dir, ".lock").exists())

    def test_preview_discloses_all_routes_costs_and_evidence_without_routing_writes(self):
        before = self.routing_bytes()
        rc, out, err = self.cli("preview")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.routing_bytes(), before)
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(self.fetches, [(
            self.pricing.OFFICIAL_PRICING_API_URL,
            self.pricing.OFFICIAL_PRICING_TIMEOUT_SECONDS,
            self.pricing.OFFICIAL_PRICING_MAX_BYTES,
        )])
        for text in ("NOT measured quality", "not a forecast", "15% input", "75% cached input",
                     "5% cache write", "5% output", "reviewed 2026-11-15",
                     "verified 2026-11-16", "Default tier", "Cache write", "1M context",
                     "Effective routing IF", "10.00", "5.00"):
            self.assertIn(text, out)
        for route in self.mod.ROUTES:
            self.assertIn(route["label"], out)
        self.assertIn(UNKNOWN, out)
        self.assertIn("Unassessed", out)
        self.assert_no_unknown_assignment()

    def assert_no_unknown_assignment(self):
        rows = self.decisions()
        self.assertTrue(all(r["proposed"]["model"] != UNKNOWN
                            for r in rows.values() if r["proposed"]))

    def test_propose_freezes_inputs_for_fifteen_minutes_and_discard_keeps_settings(self):
        before = self.routing_bytes()
        proposal_id = self.proposal()
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(doc["expires_epoch"] - doc["created_epoch"], 900)
        self.assertEqual(len(doc["route_changes"]), 11)
        self.assertEqual(set(doc["digests"]), {
            "settings", "state", "user_config", "routing", "catalog", "instructions", "effective",
            "verified", "capabilities", "pricing", "benchmarks", "economics"})
        self.assertEqual(doc["digests"]["economics"], self.mod.economics_digest())
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("discard", "--proposal-id", proposal_id)
        self.assertEqual(rc, 0, err)
        self.assertIn("Cancelled", out)
        self.assertIn("Final effective routing", out)
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(self.routing_bytes(), before)

    def test_repeated_proposal_is_deterministic_for_identical_frozen_inputs(self):
        before = self.routing_bytes()
        self.proposal()
        first = self.read_json(self.paths.proposal)
        proposal_id = self.proposal()
        second = self.read_json(self.paths.proposal)
        for field in ("overrides", "route_changes", "digests", "expected", "snapshot_id",
                      "created_epoch", "expires_epoch"):
            self.assertEqual(first[field], second[field], field)
        self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(len(self.fetches), 1, "second proposal reuses the fresh official snapshot")
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 0, out + err)

    def test_first_run_action_required_is_editable_advisory_not_verified_facts(self):
        Path(self.paths.user_config).unlink()
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("ACTION REQUIRED", out)
        self.assertIn(self.paths.user_config, out)
        example = out.split("e.g.:\n", 1)[1].split("\n  List ONLY", 1)[0]
        data = json.loads(example)
        self.assertEqual(data["available_models"]["verified_on"], "2026-11-16")
        self.assertIn(CHEAP, data["available_models"]["models"])
        self.assertIn(CHEAP, data["verified_capabilities"]["models"])
        self.assertIn("not with verified facts", out)
        self.assertFalse(Path(self.paths.user_config).exists())
        self.assertFalse(Path(self.paths.proposal).exists())

    def test_no_savings_returns_three_and_final_kept_table(self):
        self.markdown = self.make_markdown(cheap=9.01)
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertIn("final effective routing (kept)", out)

    def test_expired_id_wrong_id_and_tampered_result_refuse_without_writes(self):
        for case in ("expired", "wrong-id", "tampered"):
            with self.subTest(case=case):
                proposal_id = self.proposal()
                before = self.routing_bytes()
                now = NOW
                if case == "expired":
                    now += 901
                elif case == "wrong-id":
                    proposal_id = "0" * 16
                else:
                    doc = self.read_json(self.paths.proposal)
                    doc["overrides"]["coder"]["model"] = "unexpected-model"
                    self.write_json(self.paths.proposal, doc)
                rc, out, err = self.cli("apply", "--proposal-id", proposal_id, now=now)
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(before, self.routing_bytes())

    def test_changed_input_digests_refuse_apply(self):
        mutations = {
            "settings": lambda: self.write_json(self.paths.settings, {"theme": "changed-by-human"}),
            "user_config": lambda: self.write(self.paths.user_config, Path(self.paths.user_config).read_bytes() + b"\n"),
            "routing": lambda: self.write(self.routing, self.routing.read_bytes() + b"\n# edited\n"),
            "catalog": lambda: self.write(self.catalog_path, self.catalog_path.read_bytes() + b"\n"),
            "instructions": lambda: self.write(self.paths.instructions, "a human file\n"),
            "effective": lambda: self.write(self.paths.effective, "{}\n"),
            "state": lambda: self.write_json(self.paths.state, self.mod.blank_state()),
        }
        for key, mutate in mutations.items():
            with self.subTest(input=key):
                proposal_id = self.proposal()
                mutate()
                before = self.routing_bytes()
                rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
                self.assertEqual(rc, 4, out + err)
                self.assertIn(key, err)
                self.assertEqual(before, self.routing_bytes())
                # Restore only this fixture's edits, not implementation state.
                for path in (self.paths.instructions, self.paths.effective, self.paths.state):
                    Path(path).unlink(missing_ok=True)

    def test_keyboard_interrupt_before_commit_is_130_and_keeps_settings(self):
        before = self.routing_bytes()
        with mock.patch.object(self.mod, "build_context", side_effect=KeyboardInterrupt):
            rc, out, err = self.cli("propose")
        self.assertEqual(rc, 130, out + err)
        self.assertIn("Interrupted", err)
        self.assertEqual(before, self.routing_bytes())


class TestManualPricingRefresh(RefreshCase):
    def test_manual_refresh_reuses_under_five_minutes_then_bypasses_daily_ttl(self):
        self.seed_cache(age=299)
        rc, out, err = self.cli("preview")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.fetches, [])
        self.assertIn("within the last 5 min", out)
        self.seed_cache(age=300)
        rc, out, err = self.cli("preview")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(len(self.fetches), 1)

    def test_manual_refresh_bypasses_automatic_failure_backoff(self):
        self.seed_cache(age=600)
        self.mod.PRICING_FETCHER = mock.Mock(side_effect=OSError("fixture offline"))
        self.cli("preview")
        self.mod.PRICING_FETCHER = self.fetch
        rc, out, err = self.cli("preview", now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(len(self.fetches), 1)
        self.assertIn("refreshed now", out)

    def test_stale_expired_and_future_price_cache_retained_for_reference_not_assignment(self):
        for age in (DAY, 8 * DAY, -1):
            with self.subTest(age=age):
                self.seed_cache(age=age)
                cache = Path(self.pricing.official_pricing_cache_path()).read_bytes()
                self.mod.PRICING_FETCHER = mock.Mock(side_effect=OSError("fixture offline"))
                rc, out, err = self.cli("propose")
                self.assertEqual(rc, 3, out + err)
                self.assertIn("proposals need a snapshot < 24h old", out)
                self.assertNotIn("PROPOSAL\t", out)
                self.assertEqual(Path(self.pricing.official_pricing_cache_path()).read_bytes(), cache)
                self.assertFalse(Path(self.paths.state).exists())

    def test_failed_first_fetch_does_not_fall_back_to_legacy_prices(self):
        self.write_json(self.pricing.PRICING_FILE, {
            "models": {mid: {"input_per_million": 0, "output_per_million": 0} for mid in self.ids}})
        self.mod.PRICING_FETCHER = mock.Mock(side_effect=OSError("offline fixture"))
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 2, out + err)
        self.assertIn("no valid official pricing snapshot", err)
        self.assertIn("not $0", err)
        self.assertFalse(Path(self.paths.proposal).exists())

    def test_malformed_markdown_and_cache_never_produce_a_mapping(self):
        for raw in (b"not a pricing table", b'{"models": [not-json]}', b"\xff"):
            with self.subTest(raw=raw):
                self.write(self.pricing.official_pricing_cache_path(), b'{"broken": true}')
                self.mod.PRICING_FETCHER = mock.Mock(return_value=raw)
                rc, out, err = self.cli("propose")
                self.assertEqual(rc, 2, out + err)
                self.assertFalse(Path(self.paths.state).exists())
                self.assertFalse(Path(self.paths.proposal).exists())
                self.assertEqual(Path(self.pricing.official_pricing_cache_path()).read_bytes(), b'{"broken": true}')

    def test_kill_switch_and_offline_never_fetch(self):
        self.seed_cache(age=600)
        for args in (("preview", "--offline"), ("preview",)):
            with self.subTest(args=args):
                os.environ["COPILOT_TASK_REPORT_PRICING_FETCH"] = "0"
                rc, out, err = self.cli(*args)
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(self.fetches, [])

    def test_category_labels_are_optional_bounded_and_consistent_across_tiers(self):
        snap = self.pricing.build_official_snapshot(self.make_markdown(cheap_long=5), NOW)
        self.assertEqual(snap["models"][CHEAP]["category"], "Powerful")
        self.assertEqual(snap["models"][CHEAP]["release_status"], "GA")
        conflicting = self.make_markdown(cheap_long=5).replace(
            b"| fixture-cheap | GA | Powerful | Long context",
            b"| fixture-cheap | GA | Versatile | Long context")
        snap = self.pricing.build_official_snapshot(conflicting, NOW)
        self.assertNotIn("category", snap["models"][CHEAP])
        for entry in snap["models"].values():
            entry.pop("category", None)
            entry.pop("release_status", None)
        self.pricing.validate_official_snapshot(snap)  # legacy snapshots remain valid
        snap["models"][CHEAP]["category"] = 42
        with self.assertRaises(self.pricing.OfficialPricingError):
            self.pricing.validate_official_snapshot(snap)

    def test_missing_live_category_unknown_cost_not_zero_or_eligible(self):
        snapshot = self.seed_cache()
        del snapshot["models"][CHEAP]["category"]
        self.write_json(self.pricing.official_pricing_cache_path(), snapshot)
        ctx = self.mod.build_context(self.paths, NOW)
        self.assert_no_changes({r["key"]: r for r in self.mod.evaluate(ctx)})
        self.assertIsNone(self.mod.blended_cost(self.mod.default_rates(snapshot, "missing-model")))
        reasons = repr(self.mod.evaluate(ctx))
        self.assertIn("Category not available", reasons)


class TestCategoricalSelection(RefreshCase):
    def assert_unpriced_current_is_kept(self, missing, alternative):
        self.markdown = b"\n".join(
            line for line in self.markdown.splitlines()
            if not any(line.startswith(("| %s |" % mid).encode()) for mid in missing))
        self.seed_cache()
        ctx = self.mod.build_context(self.paths, NOW)
        rows = {r["key"]: r for r in self.mod.evaluate(ctx)}
        self.assert_no_changes(rows, "known current price")
        self.assertEqual({r["current"]["context_tier"] for r in rows.values()},
                         {"default", "long_context"})
        for key, row in rows.items():
            self.assertIsNone(row["current_cost"], row)
            policy, why = self.mod.route_policy(key, self.defaults, ctx["catalog"], ctx["today"])
            self.assertIsNone(why)
            candidate = alternative(key)
            self.assertEqual(self.mod.check_candidate(
                candidate, key, self.defaults[key], policy, ctx), [], row)
            self.assertIsNotNone(self.mod.default_rates(ctx["snapshot"], candidate))
        before = self.routing_bytes()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertEqual(self.routing_bytes(), before)

    def test_unpriced_shipped_baselines_stay_for_default_and_long_routes(self):
        self.assert_unpriced_current_is_kept(
            {v["model"] for v in self.defaults.values()}, lambda _key: CHEAP)

    def test_unpriced_managed_models_stay_despite_priced_eligible_alternatives(self):
        self.apply()
        self.markdown = self.make_markdown(baseline=1)
        self.assert_unpriced_current_is_kept({CHEAP}, lambda key: self.defaults[key]["model"])

    def test_all_eleven_routes_keep_exact_baseline_effort_and_context(self):
        rows = self.decisions()
        self.assertEqual(set(rows), set(self.defaults))
        for key, row in rows.items():
            self.assertEqual(row["proposed"], dict(self.defaults[key], model=CHEAP), row)
            self.assertIn("NOT a measured-quality or equal-quality claim", row["reason"])
        self.assertEqual(rows["coder.small_casual"]["proposed"]["reasoning_effort"], "low")
        self.assertEqual(rows["tester"]["proposed"]["reasoning_effort"], "xhigh")
        self.assertEqual(rows["reviewer.stronger"]["proposed"]["context_tier"], "long_context")

    def test_unassessed_intermediate_baseline_is_kept_without_blocking_other_routes(self):
        del self.catalog["models"][NEW]
        self.save_catalog()
        rows = self.decisions()
        row = rows["intermediate-coder"]
        self.assertEqual(row["current"], {
            "model": NEW, "reasoning_effort": "high", "context_tier": "default"})
        self.assertIsNone(row["proposed"])
        self.assertIn("unassessed", row["reason"])
        self.assertEqual(rows["coder"]["proposed"]["model"], CHEAP)

    def test_each_gate_fails_closed_even_for_a_cheap_model(self):
        changes = (
            ("task_area", "Different task area", "task area"),
            ("category", "Lightweight", "below"),
            ("configurable_reasoning", False, "configurable-reasoning"),
            ("copilot_cli_client", "not_included", "Copilot CLI"),
            ("copilot_cli_client", "not_listed", "Copilot CLI"),
        )
        original = copy.deepcopy(self.catalog["models"][CHEAP])
        for field, value, reason in changes:
            with self.subTest(field=field, value=value):
                self.catalog["models"][CHEAP] = dict(original, **{field: value})
                self.save_catalog()
                self.assert_no_changes(self.decisions(), reason)

    def test_live_category_drift_blocks_instead_of_trusting_curated_label(self):
        self.markdown = self.make_markdown(categories={CHEAP: "Versatile"})
        self.assert_no_changes(self.decisions(), "Category changed")

    def test_one_million_context_required_only_for_long_context_routes(self):
        self.catalog["models"][CHEAP]["one_million_context"] = False
        self.save_catalog()
        for key, row in self.decisions().items():
            if self.defaults[key]["context_tier"] == "long_context":
                self.assertIsNone(row["proposed"], row)
                self.assertIn("1M-context", repr(row["blocked"]))
            else:
                self.assertEqual(row["proposed"]["model"], CHEAP)

    def test_generic_reasoning_flag_is_not_evidence_of_any_exact_level(self):
        self.config.pop("verified_capabilities")
        self.save_config()
        self.assert_no_changes(self.decisions(), "not verified")

    def test_only_exact_verified_effort_is_allowed_without_downgrade(self):
        self.config["verified_capabilities"]["models"][CHEAP]["reasoning_levels"] = ["low"]
        self.save_config()
        for key, row in self.decisions().items():
            if self.defaults[key]["reasoning_effort"] == "low":
                self.assertEqual(row["proposed"]["reasoning_effort"], "low")
            else:
                self.assertIsNone(row["proposed"], row)
                self.assertIn("not offered", repr(row["blocked"]))

    def test_source_backed_specific_levels_can_replace_user_capability_record(self):
        self.config.pop("verified_capabilities")
        self.save_config()
        self.catalog["models"][CHEAP]["reasoning_levels"] = ["low", "medium", "high", "xhigh"]
        self.save_catalog()
        self.assertTrue(all(r["proposed"] for r in self.decisions().values()))

    def test_missing_stale_future_or_excluded_availability_blocks(self):
        for verified in (None, "2026-10-16", "2026-11-17", "excluded"):
            with self.subTest(verified=verified):
                self.config["available_models"] = {"verified_on": "2026-11-16", "models": self.ids}
                if verified is None:
                    self.config.pop("available_models")
                elif verified == "excluded":
                    self.config["available_models"]["models"] = [m for m in self.ids if m != CHEAP]
                else:
                    self.config["available_models"]["verified_on"] = verified
                self.save_config()
                self.assert_no_changes(self.decisions(), "availab")

    def test_thirty_day_availability_and_capability_boundary_is_inclusive(self):
        self.config["available_models"]["verified_on"] = "2026-10-17"
        self.config["verified_capabilities"]["verified_on"] = "2026-10-17"
        self.save_config()
        self.assertTrue(all(r["proposed"] for r in self.decisions().values()))
        for verified in ("2026-10-16", "2026-11-17"):
            self.config["verified_capabilities"]["verified_on"] = verified
            self.save_config()
            self.assert_no_changes(self.decisions(), "stale or future")

    def test_catalog_expiry_missing_entry_and_missing_required_data_refuse(self):
        self.catalog["expires_on"] = "2026-11-15"
        self.save_catalog()
        self.assert_no_changes(self.decisions(), "catalog review expired")
        self.catalog["expires_on"] = "2026-12-15"
        self.catalog["models"].pop(CHEAP)
        self.save_catalog()
        self.assert_no_changes(self.decisions())
        del self.catalog["models"][self.defaults["coder"]["model"]]["task_area"]
        self.save_catalog()
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 2, out + err)
        self.assertIn("missing task_area", err)

    def test_future_catalog_review_cannot_authorize_a_replacement(self):
        self.catalog["reviewed_on"] = "2026-11-17"
        self.save_catalog()
        self.assert_no_changes(self.decisions())

    def test_future_source_retrieval_cannot_authorize_a_replacement(self):
        self.catalog["sources"]["fixture"]["retrieved_on"] = "2026-11-17"
        self.save_catalog()
        self.assert_no_changes(self.decisions())

    def test_expired_availability_retains_existing_managed_routes_not_unverified_reselection(self):
        self.apply()
        self.config["available_models"]["verified_on"] = "2026-10-16"
        self.save_config()
        rows = self.decisions()
        self.assert_no_changes(rows)
        self.assertTrue(all("availab" in (r["reason"] + repr(r["blocked"])) for r in rows.values()))

    def test_managed_route_needs_verified_availability_even_when_baseline_is_now_cheaper(self):
        self.apply()
        self.markdown = self.make_markdown(cheap=5, baseline=4)
        self.config["available_models"]["models"] = [mid for mid in self.ids if mid != CHEAP]
        for verified_on in ("2026-10-16", "2026-11-16"):
            with self.subTest(verified_on=verified_on):
                self.config["available_models"]["verified_on"] = verified_on
                self.save_config()
                rows = self.decisions()
                if verified_on == "2026-10-16":
                    self.assert_no_changes(rows, "availab")
                else:
                    # The current override's missing availability must not
                    # block a genuinely verified, >=10%-cheaper alternative.
                    for key, row in rows.items():
                        self.assertEqual(row["proposed"], self.defaults[key], row)
                        self.assertAlmostEqual(row["current_cost"], 5)
                        self.assertAlmostEqual(row["proposed_cost"], 4)

    def test_invalid_overlay_dates_cannot_authorize_candidate_or_route_policy(self):
        invalid_dates = (
            ("future-review", "2026-11-17", "2026-12-15", "2026-11-15", "future"),
            ("future-source", "2026-11-15", "2026-12-15", "2026-11-17", "future"),
            ("zero-validity", "2026-11-15", "2026-11-15", "2026-11-15", "not after"),
            ("source-after-review", "2026-11-15", "2026-12-15", "2026-11-16", "after the review"),
        )
        for target in ("candidate", "route-policy"):
            for name, reviewed, expires, retrieved, reason in invalid_dates:
                with self.subTest(target=target, dates=name):
                    overlay = {
                        "reviewed_on": reviewed, "expires_on": expires,
                        "sources": copy.deepcopy(self.catalog["sources"]),
                        "models": {}, "routes": {},
                    }
                    overlay["sources"]["fixture"]["retrieved_on"] = retrieved
                    if target == "candidate":
                        overlay["models"][CHEAP] = copy.deepcopy(self.catalog["models"][CHEAP])
                    else:
                        overlay["routes"] = {
                            key: {"accepted_task_areas": ["Fixture coding"], "min_category": "Powerful"}
                            for key in self.defaults}
                    self.config["catalog"] = overlay
                    self.save_config()
                    self.assert_no_changes(self.decisions(), reason)

    def test_dated_local_overlay_can_assess_new_model_without_editing_shipped_catalog(self):
        before = self.catalog_path.read_bytes()
        self.config["catalog"] = {
            "reviewed_on": "2026-11-16", "expires_on": "2026-12-01",
            "sources": copy.deepcopy(self.catalog["sources"]),
            "models": {UNKNOWN: copy.deepcopy(self.catalog["models"][CHEAP])},
        }
        self.config["available_models"]["models"].append(UNKNOWN)
        self.config["verified_capabilities"]["models"][UNKNOWN] = {
            "reasoning_levels": ["low", "medium", "high", "xhigh"]}
        self.save_config()
        rows = self.decisions()
        self.assertTrue(all(r["proposed"]["model"] == UNKNOWN for r in rows.values()))
        self.assertEqual(before, self.catalog_path.read_bytes())

    def test_ten_percent_threshold_and_long_tier_savings_both_required(self):
        for price, expected in ((9, True), (9.001, False), (10, False)):
            with self.subTest(price=price):
                self.markdown = self.make_markdown(cheap=price)
                for row in self.decisions().values():
                    self.assertEqual(row["proposed"] is not None, expected, row)
        self.markdown = self.make_markdown(cheap=5, cheap_long=9.1)
        for key, row in self.decisions().items():
            self.assertEqual(row["proposed"] is not None,
                             self.defaults[key]["context_tier"] == "default", row)

    def test_disclosed_blend_is_not_just_output_price_and_handles_unlisted_cache_write(self):
        rates = {"input": 10, "cached_input": 2, "cache_write": 12,
                 "cache_write_status": "rate", "output": 20}
        self.assertAlmostEqual(self.mod.blended_cost(rates), 4.6)
        rates.update(cache_write=None, cache_write_status="not_listed")
        self.assertAlmostEqual(self.mod.blended_cost(rates), 4.5)


@unittest.skipUnless(hasattr(time, "tzset"), "local calendar tests require POSIX TZ support")
class TestLocalCalendarDates(RefreshCase):
    def midnight_samples(self):
        # POSIX TZ signs are reversed: UTC-14 is UTC+14, UTC+12 is UTC-12.
        for tz, hour, utc_day in (("UTC-14", 10, 16), ("UTC+12", 12, 17)):
            midnight = datetime(2026, 11, utc_day, hour, tzinfo=timezone.utc).timestamp()
            for delta in (-1, 0):
                local_day = datetime(2026, 11, 17).date() + timedelta(days=-1 if delta else 0)
                yield tz, midnight + delta, local_day

    def calendar_inputs(self, local_day):
        today = local_day.isoformat()
        self.catalog["reviewed_on"] = today
        self.catalog["expires_on"] = (local_day + timedelta(days=60)).isoformat()
        self.catalog["sources"]["fixture"]["retrieved_on"] = today
        self.config["available_models"]["verified_on"] = today
        self.config["verified_capabilities"]["verified_on"] = today
        self.save_catalog()
        self.save_config()

    def test_local_today_accepted_but_next_local_day_rejected_across_both_midnights(self):
        for tz, epoch, local_day in self.midnight_samples():
            with self.subTest(tz=tz, epoch=epoch), self.local_timezone(tz):
                self.calendar_inputs(local_day)
                rows = self.decisions(now=epoch)
                self.assertEqual(self.mod.build_context(self.paths, epoch)["today"], local_day)
                self.assertTrue(all(row["proposed"] for row in rows.values()), rows)
                tomorrow = (local_day + timedelta(days=1)).isoformat()
                for gate in ("catalog", "availability", "capabilities"):
                    with self.subTest(future_gate=gate):
                        self.calendar_inputs(local_day)
                        if gate == "catalog":
                            self.catalog["reviewed_on"] = tomorrow
                            self.catalog["sources"]["fixture"]["retrieved_on"] = tomorrow
                            self.save_catalog()
                        elif gate == "availability":
                            self.config["available_models"]["verified_on"] = tomorrow
                        else:
                            self.config["verified_capabilities"]["verified_on"] = tomorrow
                        self.save_config()
                        self.assert_no_changes(self.decisions(now=epoch))

    def test_thirty_day_boundary_uses_local_calendar_for_availability_and_capabilities(self):
        for tz, epoch, local_day in self.midnight_samples():
            with self.subTest(tz=tz, epoch=epoch), self.local_timezone(tz):
                self.calendar_inputs(local_day)
                thirty_days = (local_day - timedelta(days=30)).isoformat()
                thirty_one_days = (local_day - timedelta(days=31)).isoformat()
                for record in ("available_models", "verified_capabilities"):
                    self.config[record]["verified_on"] = thirty_days
                self.save_config()
                self.assertTrue(all(row["proposed"] for row in self.decisions(now=epoch).values()))
                for stale_record in ("available_models", "verified_capabilities"):
                    with self.subTest(stale_record=stale_record):
                        for record in ("available_models", "verified_capabilities"):
                            self.config[record]["verified_on"] = (
                                thirty_one_days if record == stale_record else thirty_days)
                        self.save_config()
                        self.assert_no_changes(self.decisions(now=epoch))


class TestApplyPinsAndRouting(RefreshCase):
    def test_apply_settings_generated_instruction_snapshot_and_final_table_agree(self):
        sources = {p: p.read_bytes() for p in (
            ROOT / "config" / "agent-routing.yaml", ROOT / "instructions" / "copilot-instructions.md",
            *sorted((ROOT / "agents").glob("*.agent.md")))}
        out = self.apply()
        self.assertIn("Final effective routing", out)
        settings = self.read_json(self.paths.settings)
        self.assertEqual(settings["theme"], "user-theme")
        self.assertEqual(settings["subagents"]["maxConcurrent"], 3)
        self.assertEqual(settings["subagents"]["agents"]["unrelated-agent"], {"model": "human-choice"})
        state = self.read_json(self.paths.state)
        doc = self.read_json(self.paths.effective)
        self.assertEqual(len(doc["routes"]), 11)
        instruction = Path(self.paths.instructions).read_text()
        self.assertNotIn("applyTo", instruction)
        self.assertIn("as the task call's `model`, `reasoning_effort` or `context_tier`", instruction)
        self.assertIn("status --instructions", instruction)
        self.assertIn(self.mod.INSTRUCTIONS_MARKER, instruction)
        # A generated personal instruction must not restore the retired
        # mandatory-delegation wording over the shipped trivial-edit exception.
        prose = " ".join(instruction.split())
        self.assertIn("default delegation to `coder` for meaningful small/casual", prose)
        self.assertIn("main session may make a genuinely trivial edit itself", prose)
        self.assertIn("independent review of every code change stays mandatory", prose)
        self.assertNotIn("mandatory delegation to `coder`", prose)
        self.assertEqual(sum(line.startswith("| `") for line in instruction.splitlines()), 11)
        self.assertNotIn("http", instruction)
        for route in self.mod.ROUTES:
            key = route["key"]
            values = doc["routes"][key]["values"]
            self.assertEqual(values, dict(self.defaults[key], model=CHEAP))
            self.assertIn("| `%s` | `%s` | `%s` | `%s` |" % (
                key, values["model"], values["reasoning_effort"], values["context_tier"]), instruction)
            if route["kind"] == "agent":
                for field, native in self.mod.SETTINGS_FIELDS:
                    self.assertEqual(settings["subagents"]["agents"][route["agent"]][native], values[field])
            else:
                self.assertNotIn(key, settings["subagents"]["agents"])
        self.assertEqual(set(state["overrides"]), set(self.defaults))
        self.assertEqual(state["history"][-1]["action"], "apply")
        self.assertEqual(state["instructions_sha256"], self.mod.file_sha256(self.paths.instructions))
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.settings).st_mode), 0o640)
        for p in (self.paths.state, self.paths.effective):
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertFalse(Path(self.paths.journal).exists())
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual({p: p.read_bytes() for p in sources}, sources)
        self.assertFalse((self.home / ".copilot").exists())

    def test_user_native_and_user_config_pins_take_precedence_without_writes_to_them(self):
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {
            "model": "native-choice", "effortLevel": "inherit", "contextTier": "inherit"}
        self.write_json(self.paths.settings, settings)
        self.config["pins"] = {
            "coder": {"model": "user-config-choice"},
            "coder.small_casual": {"model": "small-pin"},
            "reviewer.stronger": {"reasoning_effort": "max"},
        }
        self.save_config()
        config_before = Path(self.paths.user_config).read_bytes()
        self.apply()
        after = self.read_json(self.paths.settings)
        self.assertEqual(after["subagents"]["agents"]["coder"], settings["subagents"]["agents"]["coder"])
        routes = self.read_json(self.paths.effective)["routes"]
        self.assertEqual(routes["coder"]["values"], {
            "model": "user-config-choice", "reasoning_effort": None, "context_tier": None})
        self.assertEqual(routes["coder.small_casual"]["values"]["model"], "small-pin")
        self.assertEqual(routes["reviewer.stronger"]["values"]["reasoning_effort"], "max")
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
        self.assertNotIn("coder", self.read_json(self.paths.state)["managed_settings"])
        instruction = Path(self.paths.instructions).read_text()
        self.assertIn("| `coder` | `user-config-choice` | OMIT | OMIT |", instruction)
        self.assertNotIn("native-choice", instruction)
        rc, out, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.live_routes(out)["coder"], {
            "model": "user-config-choice", "reasoning_effort": "OMIT", "context_tier": "OMIT"})

    def test_intermediate_status_and_apply_reset_preserve_existing_overrides(self):
        route = "intermediate-coder"
        rc, out, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, out + err)
        rows = self.live_routes(out)
        self.assertEqual(list(rows), [
            "discovery", "planner", "coder", "coder.small_casual", route, "senior-coder",
            "reviewer", "reviewer.stronger", "tester", "test-reviewer", "task",
        ])
        self.assertEqual(rows[route], {
            "model": NEW, "reasoning_effort": "high", "context_tier": "default"})

        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"].update({
            route: {"model": "human-intermediate", "effortLevel": "inherit", "contextTier": "default"},
            "coder": {"model": "human-coder"},
        })
        self.write_json(self.paths.settings, settings)
        self.config["pins"] = {
            route: {"context_tier": "long_context"},
            "reviewer.stronger": {"reasoning_effort": "max"},
        }
        self.save_config()
        config_before = Path(self.paths.user_config).read_bytes()
        expected = {"model": "OMIT", "reasoning_effort": "OMIT", "context_tier": "long_context"}
        for stage in ("before-apply", "after-apply", "after-reset"):
            with self.subTest(stage=stage):
                if stage == "after-apply":
                    self.apply()
                    state = self.read_json(self.paths.state)
                    self.assertNotIn(route, state["overrides"])
                    self.assertNotIn(route, state["managed_settings"])
                    instruction = Path(self.paths.instructions).read_text()
                    self.assertIn("| `intermediate-coder` | OMIT | OMIT | `long_context` |", instruction)
                    self.assertNotIn("human-intermediate", instruction)
                elif stage == "after-reset":
                    rc, out, err = self.cli("reset", "--yes")
                    self.assertEqual(rc, 0, out + err)
                    self.assertEqual(self.read_json(self.paths.settings), settings)
                before_status = self.routing_bytes()
                calls = list(self.fetches)
                rc, out, err = self.cli("status", "--instructions")
                self.assertEqual(rc, 0, out + err)
                rows = self.live_routes(out)
                self.assertEqual(rows[route], expected)
                self.assertEqual(rows["coder"]["model"], "OMIT")
                self.assertEqual(rows["reviewer.stronger"]["reasoning_effort"], "max")
                self.assertEqual(self.fetches, calls)
                self.assertEqual(self.routing_bytes(), before_status)
                self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
                native = self.read_json(self.paths.settings)["subagents"]["agents"]
                for name in (route, "coder"):
                    self.assertEqual(native[name], settings["subagents"]["agents"][name])

    def test_ten_route_state_and_instructions_upgrade_preserves_overrides_and_pins(self):
        route = "intermediate-coder"
        # Generate the old managed outputs with the ten-route registry and
        # config in the temporary home. Removing the unassessed new baseline
        # from the fixture catalog lets the upgrade apply re-sync only.
        del self.catalog["models"][NEW]
        self.save_catalog()
        user_settings = copy.deepcopy(self.initial_settings)
        user_settings["subagents"]["agents"]["coder"] = {"model": "human-coder"}
        self.write_json(self.paths.settings, user_settings)
        self.config["pins"] = {"reviewer.stronger": {"reasoning_effort": "max"}}
        self.save_config()
        pins = Path(self.paths.user_config).read_bytes()
        routing = self.routing.read_bytes()
        old_routing, removed = re.subn(rb"(?m)^  intermediate-coder:\n(?:    [^\n]+\n)+", b"", routing)
        self.assertEqual(removed, 1)
        self.write(self.routing, old_routing)
        routes = tuple(r for r in self.mod.ROUTES if r["key"] != route)
        with mock.patch.multiple(self.mod, ROUTES=routes,
                                 ROUTE_BY_KEY={r["key"]: r for r in routes},
                                 AGENT_NAMES=tuple(r["agent"] for r in routes if r["kind"] == "agent")):
            self.apply()
        old_files = self.routing_bytes()
        old_state = self.read_json(self.paths.state)
        old_effective = self.read_json(self.paths.effective)["routes"]
        old_rows = [line for line in Path(self.paths.instructions).read_text().splitlines()
                    if line.startswith("| `")]
        self.assertEqual(len(old_effective), 10)
        self.assertEqual(len(old_rows), 10)
        self.assertNotIn(route, old_effective)
        self.assertEqual(old_state["overrides"]["planner"]["model"], CHEAP)
        self.assertEqual(old_state["managed_settings"]["planner"]["model"], CHEAP)

        self.write(self.routing, routing)
        calls = list(self.fetches)
        rc, out, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, out + err)
        live = self.live_routes(out)
        self.assertEqual(live[route], {"model": NEW, "reasoning_effort": "high", "context_tier": "default"})
        self.assertEqual(live["planner"]["model"], CHEAP)
        self.assertEqual(live["coder"]["model"], "OMIT")
        self.assertEqual(live["reviewer.stronger"]["reasoning_effort"], "max")
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Drift:", out)
        self.assertEqual(self.fetches, calls)
        self.assertEqual(self.routing_bytes(), old_files)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), pins)

        proposal_id = self.proposal()
        self.assertEqual(self.read_json(self.paths.proposal)["route_changes"], [])
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id, now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        upgraded = self.read_json(self.paths.state)
        self.assertEqual(upgraded["overrides"], old_state["overrides"])
        self.assertEqual(upgraded["managed_settings"], old_state["managed_settings"])
        self.assertEqual(Path(self.paths.settings).read_bytes(), old_files[self.paths.settings])
        self.assertEqual(Path(self.paths.user_config).read_bytes(), pins)
        effective = self.read_json(self.paths.effective)["routes"]
        self.assertEqual(effective.pop(route)["values"], live[route])
        self.assertEqual(effective, old_effective)
        new_rows = [line for line in Path(self.paths.instructions).read_text().splitlines()
                    if line.startswith("| `")]
        new_route_row = "| `intermediate-coder` | `gpt-6.2-sol` | `high` | `default` | shipped default |"
        self.assertEqual(len(new_rows), 11)
        self.assertIn(new_route_row, new_rows)
        self.assertEqual([line for line in new_rows if not line.startswith(f"| `{route}` |")], old_rows)
        self.assertEqual(upgraded["instructions_sha256"], self.mod.file_sha256(self.paths.instructions))

        rc, out, err = self.cli("reset", "--yes", now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings), user_settings)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), pins)
        reset = self.read_json(self.paths.state)
        self.assertEqual(reset["overrides"], {})
        self.assertEqual(reset["managed_settings"], {})
        effective = self.read_json(self.paths.effective)["routes"]
        self.assertEqual(set(effective), set(live))
        self.assertEqual(effective[route]["values"], live[route])
        self.assertEqual(effective["planner"]["values"], self.defaults["planner"])
        self.assertIsNone(effective["coder"]["values"]["model"])
        self.assertEqual(effective["reviewer.stronger"]["values"]["reasoning_effort"], "max")
        instructions = Path(self.paths.instructions).read_text()
        self.assertIn(new_route_row, instructions)
        self.assertIn("| `planner` | `gpt-6.1-sol` | `medium` | `long_context` | shipped default |", instructions)
        self.assertIn("| `coder` | OMIT | `medium` | `default` |", instructions)
        self.assertIn("| `reviewer.stronger` | `claude-opus-5.5` | `max` | `long_context` |", instructions)
        self.assertEqual(reset["instructions_sha256"], self.mod.file_sha256(self.paths.instructions))

    def test_post_apply_native_edit_becomes_a_pin_and_reset_keeps_it(self):
        self.apply()
        settings = self.read_json(self.paths.settings)
        settings["subagents"]["agents"]["discovery"]["model"] = "human-post-change"
        self.write_json(self.paths.settings, settings)
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Drift:", out)
        self.assertIn("human-post-change", out)
        self.apply()
        self.assertIsNone(self.read_json(self.paths.effective)["routes"]["discovery"]["values"]["model"])
        self.assertNotIn("human-post-change", Path(self.paths.instructions).read_text())
        settings = self.read_json(self.paths.settings)
        settings["subagents"]["agents"]["discovery"]["model"] = "human-second-change"
        self.write_json(self.paths.settings, settings)
        rc, out, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.live_routes(out)["discovery"]["model"], "OMIT")
        self.assertNotIn("human-post-change", out)
        self.assertNotIn("human-second-change", out)
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("Drift:", out, "another human pin value must not stale a frozen table")
        self.assertIn("human-second-change", out)
        rc, out, err = self.cli("reset", "--yes")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["discovery"],
                         {"model": "human-second-change"})
        state = self.read_json(self.paths.state)
        self.assertEqual(state["overrides"], {})
        self.assertEqual(state["managed_settings"], {})
        self.assertIsNone(state["instructions_sha256"])
        self.assertEqual(state["history"][-1]["action"], "reset")
        self.assertFalse(Path(self.paths.instructions).exists())
        self.assertFalse(Path(self.paths.effective).exists())

    def test_new_user_config_pin_removes_conflicting_previously_managed_native_model(self):
        self.apply()
        self.config["pins"] = {"coder": {"model": "later-user-pin"}}
        self.save_config()
        self.apply()
        route = self.read_json(self.paths.effective)["routes"]["coder"]["values"]
        self.assertEqual(route["model"], "later-user-pin")
        native = self.read_json(self.paths.settings)["subagents"]["agents"].get("coder", {})
        self.assertIn(native.get("model"), (None, route["model"]),
                      "a stale tool-written native model must not conflict with its effective table")

    def test_later_user_config_pins_sync_all_managed_native_fields_and_survive_reset(self):
        self.apply()
        pins = {"model": "later-user-pin", "reasoning_effort": "high", "context_tier": "long_context"}
        self.config["pins"] = {"coder": pins}
        self.save_config()
        config_before = Path(self.paths.user_config).read_bytes()
        self.apply()
        expected_native = {native: pins[field] for field, native in self.mod.SETTINGS_FIELDS}
        for stage in ("after-apply", "after-reset"):
            with self.subTest(stage=stage):
                if stage == "after-reset":
                    rc, out, err = self.cli("reset", "--yes")
                    self.assertEqual(rc, 0, out + err)
                    self.assertEqual(self.read_json(self.paths.state)["overrides"], {})
                self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["coder"],
                                 expected_native)
                self.assertEqual(self.read_json(self.paths.state)["managed_settings"]["coder"],
                                 expected_native)
                self.assertEqual(self.read_json(self.paths.effective)["routes"]["coder"]["values"], pins)
                self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
                self.assertEqual(self.read_json(self.paths.settings)["theme"], "user-theme")

    def test_reset_is_dry_by_default_then_restores_only_managed_fields_and_keeps_backups(self):
        self.apply()
        before = self.routing_bytes()
        backups_before = {str(p): p.read_bytes() for p in Path(self.paths.backups).rglob("*.bak")}
        self.assertTrue(backups_before)
        self.assertIn(self.initial_settings, [json.loads(data) for data in backups_before.values()])
        rc, out, err = self.cli("reset")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("Re-run with --yes", out)
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("reset", "--yes")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings), self.initial_settings)
        self.assertFalse(Path(self.paths.instructions).exists())
        self.assertFalse(Path(self.paths.effective).exists())
        self.assertEqual(self.read_json(self.paths.state)["overrides"], {})
        for path, data in backups_before.items():
            self.assertEqual(Path(path).read_bytes(), data)
        self.assertEqual(self.cli("reset", "--yes")[0], 3)

    def test_unmanaged_or_edited_instruction_and_symlink_targets_are_refused(self):
        for target in ("foreign", "settings-symlink", "instruction-symlink", "directory-symlink"):
            with self.subTest(target=target):
                saved_settings = Path(self.paths.settings).read_bytes()
                instr_dir = Path(self.paths.instructions_dir)
                instr_dir.mkdir(exist_ok=True)
                external = self.home / ("external-" + target)
                if target == "foreign":
                    self.write(self.paths.instructions, "human maintained instruction")
                elif target == "settings-symlink":
                    external.write_bytes(saved_settings)
                    Path(self.paths.settings).unlink()
                    Path(self.paths.settings).symlink_to(external)
                elif target == "instruction-symlink":
                    external.write_text("external user instruction")
                    Path(self.paths.instructions).symlink_to(external)
                else:
                    external.mkdir()
                    instr_dir.rmdir()
                    instr_dir.symlink_to(external, target_is_directory=True)
                before = self.routing_bytes()
                rc, out, err = self.cli("propose")
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(before, self.routing_bytes())
                self.assertFalse(Path(self.paths.proposal).exists())
                if target == "settings-symlink":
                    self.assertEqual(external.read_bytes(), saved_settings)
                    Path(self.paths.settings).unlink()
                    Path(self.paths.settings).write_bytes(saved_settings)
                elif target == "directory-symlink":
                    instr_dir.unlink()
                else:
                    Path(self.paths.instructions).unlink()

    def test_edited_tool_instruction_is_never_overwritten_by_reset(self):
        self.apply()
        self.write(self.paths.instructions, Path(self.paths.instructions).read_bytes() + b"\nHuman edit\n")
        before = self.routing_bytes()
        rc, out, err = self.cli("reset", "--yes")
        self.assertEqual(rc, 4, out + err)
        self.assertEqual(self.routing_bytes(), before)

    def test_malformed_settings_are_not_replaced_or_reported_as_success(self):
        self.write(self.paths.settings, b'{"subagents": invalid}')
        before = self.routing_bytes()
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("cannot be read safely", out + err)
        self.assertEqual(before, self.routing_bytes())

    def test_apply_rederives_frozen_proposal_from_cache_without_network(self):
        proposal_id = self.proposal()
        proposal = self.read_json(self.paths.proposal)
        self.mod.PRICING_FETCHER = mock.Mock(side_effect=AssertionError("apply fetched"))
        with mock.patch.object(self.mod, "_fetch_capability_bytes", side_effect=AssertionError("apply fetched")), \
                mock.patch.object(self.mod, "evaluate", wraps=self.mod.evaluate) as evaluate:
            rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 0, out + err)
        evaluate.assert_called_once()
        state = self.read_json(self.paths.state)
        applied = state["overrides"]
        self.assertEqual({key: {field: rec[field] for field in self.mod.FIELDS}
                          for key, rec in applied.items()},
                         {key: dict(value, model=CHEAP) for key, value in self.defaults.items()})
        for rec in applied.values():
            self.assertEqual(rec["snapshot_id"], proposal["snapshot_id"])
            self.assertEqual(rec["applied_at"], self.mod.now_iso(NOW))
        self.assertEqual(state["history"][-1]["proposal_id"], proposal_id)


class TestLiveInstructions(RefreshCase):
    def test_live_native_fields_omit_on_every_read_without_catalog_pricing_or_writes(self):
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {
            "model": "native-first", "effortLevel": "max", "contextTier": "inherit"}
        self.write_json(self.paths.settings, settings)
        self.catalog_path.unlink()
        with mock.patch.object(self.mod, "load_pricing_module", side_effect=AssertionError("pricing read")), \
                mock.patch.object(self.mod, "load_catalog", side_effect=AssertionError("catalog read")), \
                mock.patch.object(self.mod, "read_settings", wraps=self.mod.read_settings) as reads:
            for model, effort, context in (
                ("native-first", "max", "inherit"), ("native-second", "inherit", "long_context")
            ):
                settings["subagents"]["agents"]["coder"] = {
                    "model": model, "effortLevel": effort, "contextTier": context}
                self.write_json(self.paths.settings, settings)
                before = self.routing_bytes()
                rc, out, err = self.cli("status", "--instructions")
                self.assertEqual(rc, 0, out + err)
                routes = self.live_routes(out)
                self.assertEqual(routes["coder"], {
                    "model": "OMIT", "reasoning_effort": "OMIT", "context_tier": "OMIT"})
                for key in self.defaults:
                    if key != "coder":
                        self.assertEqual(routes[key], self.defaults[key])
                self.assertNotIn("native-first", out)
                self.assertNotIn("native-second", out)
                self.assertEqual(self.routing_bytes(), before)
            self.assertEqual(reads.call_count, 2)
        self.assertEqual(self.fetches, [])
        self.assertFalse(Path(self.paths.state).exists())
        self.assertFalse(Path(self.paths.instructions).exists())
        self.assertFalse(Path(self.paths.effective).exists())
        self.assertFalse(Path(self.paths.lock).exists())

    def test_context_native_inheritance_beats_managed_models_and_survives_reset(self):
        routes = ("coder.small_casual", "reviewer.stronger")
        self.apply()
        overrides = self.read_json(self.paths.state)["overrides"]
        self.assertEqual([overrides[key]["model"] for key in routes], [CHEAP, CHEAP])

        # A human changes /subagents after apply. Only the native model choice
        # should affect the context routes, not the native effort or tier.
        pins = {"model": "inherit", "effortLevel": "inherit", "contextTier": "inherit"}
        after_reset = copy.deepcopy(self.initial_settings)
        settings = self.read_json(self.paths.settings)
        for agent in ("coder", "reviewer"):
            settings["subagents"]["agents"][agent].update(pins)
            after_reset["subagents"]["agents"][agent] = dict(pins)
        self.write_json(self.paths.settings, settings)

        expected = {key: dict(self.defaults[key], model="OMIT") for key in routes}
        for stage in ("after-native-edit", "after-reset"):
            with self.subTest(stage=stage):
                if stage == "after-reset":
                    rc, out, err = self.cli("reset", "--yes")
                    self.assertEqual(rc, 0, out + err)
                    self.assertEqual(self.read_json(self.paths.state)["overrides"], {})
                    self.assertEqual(self.read_json(self.paths.settings), after_reset)
                before = self.routing_bytes()
                rc, out, err = self.cli("status", "--instructions")
                self.assertEqual(rc, 0, out + err)
                live = self.live_routes(out)
                self.assertEqual({key: live[key] for key in routes}, expected)
                self.assertEqual(self.routing_bytes(), before)

    def test_context_model_pins_win_over_inheritance_but_fixed_native_models_do_not(self):
        context_pins = {"coder.small_casual": {"model": "small-pin"},
                        "reviewer.stronger": {"model": "stronger-pin"}}
        settings = copy.deepcopy(self.initial_settings)
        for native_model, user_pins, expected_models in (
                ("human-fixed", {}, {key: self.defaults[key]["model"] for key in context_pins}),
                ("inherit", {}, dict.fromkeys(context_pins, "OMIT")),
                ("inherit", context_pins, {key: pin["model"] for key, pin in context_pins.items()}),
        ):
            with self.subTest(native_model=native_model, user_pins=bool(user_pins)):
                for agent in ("coder", "reviewer"):
                    settings["subagents"]["agents"][agent] = {"model": native_model}
                self.write_json(self.paths.settings, settings)
                self.config["pins"] = user_pins
                self.save_config()

                before = self.routing_bytes()
                config_before = Path(self.paths.user_config).read_bytes()
                rc, out, err = self.cli("status", "--instructions")
                self.assertEqual(rc, 0, out + err)
                live = self.live_routes(out)
                self.assertEqual({key: live[key] for key in context_pins},
                                 {key: dict(self.defaults[key], model=model)
                                  for key, model in expected_models.items()})
                self.assertEqual([live[agent]["model"] for agent in ("coder", "reviewer")],
                                 ["OMIT", "OMIT"])
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)

    def test_native_pins_alone_never_generate_or_claim_drift(self):
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {
            "model": "native-only", "effortLevel": "inherit", "contextTier": "default"}
        self.write_json(self.paths.settings, settings)
        self.markdown = self.make_markdown(cheap=9.5)
        before = self.routing_bytes()
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 3, out + err)
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("native-only", out)
        self.assertNotIn("Drift:", out)
        self.assertFalse(Path(self.paths.instructions).exists())
        self.assertFalse(Path(self.paths.effective).exists())

    def test_malformed_settings_refuses_normal_and_live_status_without_guessed_rows(self):
        self.write(self.paths.settings, b'{"subagents": invalid}')
        before = self.routing_bytes()
        for args in (("status",), ("status", "--instructions")):
            with self.subTest(args=args):
                rc, out, err = self.cli(*args)
                self.assertEqual(rc, 4, out + err)
                self.assertNotIn("Current effective routing:", out)
                self.assertNotIn("model=", out)
                self.assertIn("cannot", (out + err).lower())
                if len(args) == 1:
                    self.assertIn("UNAVAILABLE", out)
                self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(self.fetches, [])


class TestJournalTransaction(RefreshCase):
    def test_tampered_journal_refuses_before_any_restore_and_keeps_guided_evidence(self):
        old = Path(self.paths.settings).read_bytes()
        new = b'{"intermediate": true}\n'
        cases = ("arbitrary-target", "outside-backup", "symlink-backup", "string-mode",
                 "negative-mode", "backup-hash", "invalid-hash", "unexpected-field")
        for case in cases:
            with self.subTest(case=case):
                self.write(self.paths.settings, new)
                backup = Path(self.paths.backups) / case / "settings.bak"
                foreign = self.home / ("foreign-" + case)
                outside_backup = self.home / ("outside-backup-" + case)
                self.write(backup, old)
                self.write(foreign, b"foreign user file\n")
                self.write(outside_backup, old)
                entry = {
                    "path": self.paths.settings, "backup": str(backup), "mode": 0o640,
                    "old_sha256": self.mod.sha256_bytes(old),
                    "new_sha256": self.mod.sha256_bytes(new),
                }
                entries = [entry]
                if case == "arbitrary-target":
                    entries.append(dict(
                        entry, path=str(foreign),
                        new_sha256=self.mod.sha256_bytes(foreign.read_bytes())))
                elif case == "outside-backup":
                    entry["backup"] = str(outside_backup)
                elif case == "symlink-backup":
                    backup.unlink()
                    backup.symlink_to(outside_backup)
                elif case == "string-mode":
                    entry["mode"] = "0600"
                elif case == "negative-mode":
                    entry["mode"] = -1
                elif case == "backup-hash":
                    backup.write_bytes(b"tampered backup")
                elif case == "invalid-hash":
                    entry["new_sha256"] = "not-a-sha256"
                else:
                    entry["unexpected"] = True
                self.write_json(self.paths.journal, {
                    "schema_version": 1, "kind": self.mod.JOURNAL_KIND, "entries": entries})
                journal_before = Path(self.paths.journal).read_bytes()
                before = self.routing_bytes()
                rc, out, err = self.cli("propose")
                self.assertEqual(rc, 4, out + err)
                self.assertIn("nothing was restored or deleted", err)
                self.assertIn("inspect", err)
                self.assertIn(self.paths.journal, err)
                self.assertIn(self.paths.backups, err)
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(Path(self.paths.journal).read_bytes(), journal_before)
                self.assertEqual(foreign.read_bytes(), b"foreign user file\n")
                self.assertEqual(outside_backup.read_bytes(), old)
        self.assertEqual(self.fetches, [])

    def test_valid_journal_recovers_new_target_with_null_backup_and_restores_existing_target(self):
        old = Path(self.paths.settings).read_bytes()
        new = b'{"intermediate": true}\n'
        backup = Path(self.paths.backups) / "legitimate-crash" / "settings.bak"
        self.write(backup, old)
        self.write(self.paths.settings, new)
        self.write(self.paths.effective, b'{"partial": true}\n')
        self.write_json(self.paths.journal, {
            "schema_version": 1, "kind": self.mod.JOURNAL_KIND, "entries": [
                {"path": self.paths.settings, "backup": str(backup), "mode": 0o640,
                 "old_sha256": self.mod.sha256_bytes(old), "new_sha256": self.mod.sha256_bytes(new)},
                {"path": self.paths.effective, "backup": None, "mode": 0o600,
                 "old_sha256": None, "new_sha256": self.mod.file_sha256(self.paths.effective)},
            ],
        })
        self.seed_cache()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("rolled back an interrupted apply", out)
        self.assertEqual(Path(self.paths.settings).read_bytes(), old)
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.settings).st_mode), 0o640)
        self.assertFalse(Path(self.paths.effective).exists())
        self.assertFalse(Path(self.paths.journal).exists())
        self.assertEqual(backup.read_bytes(), old)

    def test_each_replace_failure_rolls_back_bytes_and_permissions(self):
        for path in (self.paths.settings, self.paths.instructions, self.paths.effective, self.paths.state):
            with self.subTest(failed_target=path):
                proposal_id = self.proposal()
                before = self.routing_bytes()
                original_replace = self.mod.os.replace
                failed = []

                def fail_once(src, dest):
                    if os.fspath(dest) == path and not failed:
                        failed.append(dest)
                        raise OSError("injected replace failure at " + path)
                    return original_replace(src, dest)

                with mock.patch.object(self.mod.os, "replace", side_effect=fail_once):
                    rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
                self.assertEqual(rc, 2, out + err)
                self.assertTrue(failed)
                self.assertIn("rolled back", err)
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(stat.S_IMODE(os.stat(self.paths.settings).st_mode), 0o640)
                self.assertFalse(Path(self.paths.journal).exists())
                self.assertEqual(list(Path(self.paths.copilot_home).rglob(".tmp-*")), [])

    def test_concurrent_edit_between_replacements_is_preserved_and_previous_file_rolled_back(self):
        proposal_id = self.proposal()
        before = Path(self.paths.settings).read_bytes()
        original_write = self.mod.atomic_write_bytes

        def mutate_after_first(path, data, mode=0o600):
            result = original_write(path, data, mode)
            if path == self.paths.settings:
                self.write(self.paths.instructions, "concurrent user instruction")
            return result

        with mock.patch.object(self.mod, "atomic_write_bytes", side_effect=mutate_after_first):
            rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, out + err)
        self.assertEqual(Path(self.paths.settings).read_bytes(), before)
        self.assertEqual(Path(self.paths.instructions).read_text(), "concurrent user instruction")
        self.assertFalse(Path(self.paths.state).exists())

    def test_process_crash_leaves_recoverable_journal_and_next_propose_restores_all_targets(self):
        proposal_id = self.proposal()
        before = self.routing_bytes()
        # Real abrupt process exit, not an exception which commit() catches.
        child = (
            "import importlib.util,os,sys\n"
            "s=importlib.util.spec_from_file_location('r',sys.argv[1]);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n"
            "m.load_pricing_module().SUPPORT_DIR=sys.argv[4]\n"
            "original=m.atomic_write_bytes\n"
            "def crash(path,data,mode=0o600):\n"
            " original(path,data,mode)\n"
            " if path==m.Paths().instructions: os._exit(77)\n"
            "m.atomic_write_bytes=crash\n"
            "sys.exit(m.main(['apply','--proposal-id',sys.argv[2]],now=float(sys.argv[3])))\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, str(HELPER), proposal_id, str(NOW),
             self.pricing.SUPPORT_DIR],
            env=dict(os.environ, COPILOT_TASK_REPORT_PRICING_FETCH="0"),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        self.assertTrue(Path(self.paths.journal).exists())
        self.assertNotEqual(before, self.routing_bytes())
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("interrupted apply", out)
        self.assertTrue(Path(self.paths.journal).exists(), "status must not recover/write")
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("rolled back an interrupted apply", out)
        self.assertEqual(self.routing_bytes(), before)
        self.assertFalse(Path(self.paths.journal).exists())
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.settings).st_mode), 0o640)

    def test_recovery_refuses_to_clobber_a_post_crash_human_edit(self):
        target = self.paths.settings
        old = Path(target).read_bytes()
        backup = Path(self.paths.backups) / "crashed" / "settings.bak"
        self.write(backup, old)
        self.write(target, "human edited after crash")
        self.write_json(self.paths.journal, {
            "schema_version": 1, "kind": self.mod.JOURNAL_KIND, "entries": [{
                "path": target, "backup": str(backup), "mode": 0o640,
                "old_sha256": self.mod.sha256_bytes(old),
                "new_sha256": self.mod.sha256_bytes(b"tool intermediate"),
            }],
        })
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("changed since", err)
        self.assertEqual(Path(target).read_text(), "human edited after crash")
        self.assertTrue(Path(self.paths.journal).exists())

    def test_backup_creation_and_journal_creation_fail_before_any_target_write(self):
        for operation in ("backup", "journal"):
            with self.subTest(operation=operation):
                proposal_id = self.proposal()
                before = self.routing_bytes()
                if operation == "backup":
                    patch = mock.patch.object(self.mod.shutil, "copy2", side_effect=OSError("backup denied"))
                else:
                    original = self.mod.atomic_write_bytes

                    def fail_journal(path, data, mode=0o600):
                        if path == self.paths.journal:
                            raise OSError("journal denied")
                        return original(path, data, mode)
                    patch = mock.patch.object(self.mod, "atomic_write_bytes", side_effect=fail_journal)
                with patch:
                    rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
                self.assertEqual(rc, 2, out + err)
                self.assertEqual(before, self.routing_bytes())
                self.assertFalse(Path(self.paths.journal).exists())


class TestProposalSealing(RefreshCase):
    def assert_independent_seal(self, doc, key):
        body = {field: value for field, value in doc.items() if field != "seal"}
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        self.assertEqual(doc["seal"], hmac.new(key, raw, hashlib.sha256).hexdigest())

    def test_key_is_created_only_for_a_frozen_proposal_private_reused_and_not_a_routing_write(self):
        before = self.routing_bytes()
        for command in ("status", "preview"):
            rc, out, err = self.cli(command)
            self.assertEqual(rc, 0, out + err)
            self.assertFalse(Path(self.paths.proposal_key).exists())
            self.assertEqual(self.routing_bytes(), before)
        first_id = self.proposal()
        key_path = Path(self.paths.proposal_key)
        raw_key = key_path.read_bytes()
        self.assertRegex(raw_key, rb"^[0-9a-f]{64}\n$")
        self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
        self.assert_independent_seal(self.read_json(self.paths.proposal), raw_key.strip())
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("discard", "--proposal-id", first_id)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(key_path.read_bytes(), raw_key)
        self.proposal()
        self.assertEqual(key_path.read_bytes(), raw_key)
        self.assert_independent_seal(self.read_json(self.paths.proposal), raw_key.strip())
        self.assertEqual(self.routing_bytes(), before)

    def test_no_changes_does_not_create_a_key_or_pending_proposal(self):
        self.markdown = self.make_markdown(cheap=9.01)
        before = self.routing_bytes()
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 3, out + err)
        self.assertFalse(Path(self.paths.proposal_key).exists())
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(self.routing_bytes(), before)

    def test_key_creation_failure_never_produces_an_applyable_proposal_or_routing_write(self):
        original_write = self.mod.atomic_write_bytes

        def deny_key(path, data, mode=0o600):
            if path == self.paths.proposal_key:
                raise PermissionError("fixture proposal key creation denied")
            return original_write(path, data, mode)

        before = self.routing_bytes()
        with mock.patch.object(self.mod, "atomic_write_bytes", side_effect=deny_key):
            rc, out, err = self.cli("propose")
        self.assertEqual(rc, 2, err)
        self.assertIn("key creation denied", err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertFalse(Path(self.paths.proposal_key).exists())
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(self.routing_bytes(), before)

    def test_missing_corrupt_changed_or_nonregular_key_refuses_apply_without_recreating_it(self):
        key_path = Path(self.paths.proposal_key)
        for corruption in ("missing", "malformed", "oversized", "changed", "directory"):
            with self.subTest(corruption=corruption):
                proposal_id = self.proposal()
                before = self.routing_bytes()
                key_path.unlink()
                if corruption == "directory":
                    key_path.mkdir()
                    key_before = None
                elif corruption == "missing":
                    key_before = None
                else:
                    raw = {"malformed": b"not-a-key\n", "oversized": b"a" * 257,
                           "changed": b"f" * 64 + b"\n"}[corruption]
                    self.write(key_path, raw)
                    key_before = raw
                rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
                self.assertEqual(rc, 4, err)
                self.assertIn("seal", err)
                self.assertEqual(self.routing_bytes(), before)
                if corruption == "missing":
                    self.assertFalse(key_path.exists())
                elif corruption == "directory":
                    self.assertTrue(key_path.is_dir())
                    key_path.rmdir()
                else:
                    self.assertEqual(key_path.read_bytes(), key_before)
                    key_path.unlink()

    def test_symlink_key_refuses_propose_and_apply_and_preserves_the_external_target(self):
        key_path = Path(self.paths.proposal_key)
        target = self.home / "external-fixture.key"
        target_bytes = b"a" * 64 + b"\n"
        self.write(target, target_bytes)
        before = self.routing_bytes()
        key_path.symlink_to(target)
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 4, err)
        self.assertIn("symlink", err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(target.read_bytes(), target_bytes)
        self.assertEqual(self.routing_bytes(), before)
        key_path.unlink()
        proposal_id = self.proposal()
        key_path.unlink()
        key_path.symlink_to(target)
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, err)
        self.assertIn("symlink", err)
        self.assertEqual(target.read_bytes(), target_bytes)
        self.assertTrue(key_path.is_symlink())
        self.assertEqual(self.routing_bytes(), before)

    def test_existing_key_must_be_private_before_it_can_authorize_apply(self):
        proposal_id = self.proposal()
        key_path = Path(self.paths.proposal_key)
        os.chmod(key_path, 0o644)
        before = self.routing_bytes()
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        if rc == 0:
            # Repairing permissions is safe too; accepting an exposed key is not.
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600,
                             "apply accepted a group/world-readable proposal key without repairing its mode")
        else:
            self.assertIn(rc, (2, 4), err)
            self.assertEqual(self.routing_bytes(), before)

    def test_seal_binds_overrides_selection_outputs_digests_and_metadata(self):
        for field in ("overrides", "selected", "expected", "digests", "route_changes", "snapshot_id", "seal"):
            with self.subTest(field=field):
                proposal_id = self.proposal()
                doc = self.read_json(self.paths.proposal)
                if field == "overrides":
                    doc[field]["coder"] = dict(self.defaults["coder"])
                elif field == "selected":
                    doc[field] = [1]
                elif field in ("expected", "digests"):
                    doc[field]["settings"] = "0" * 64
                elif field == "route_changes":
                    doc[field] = []
                elif field == "snapshot_id":
                    doc[field] = "sha256:" + "0" * 16
                else:
                    doc[field] = "0" * 64
                self.write_json(self.paths.proposal, doc)
                before = self.routing_bytes()
                rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
                self.assertEqual(rc, 4, err)
                self.assertIn("altered", err)
                self.assertEqual(self.routing_bytes(), before)

    def test_json_reformatting_preserves_valid_seal_and_accepts_exact_ttl_boundary(self):
        proposal_id = self.proposal()
        doc = self.read_json(self.paths.proposal)
        key = Path(self.paths.proposal_key).read_bytes().strip()
        self.assert_independent_seal(doc, key)
        self.write(self.paths.proposal, json.dumps(doc, indent=4, sort_keys=True))
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id, now=NOW + 900)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(Path(self.paths.proposal_key).read_bytes().strip(), key)
        self.assertFalse(Path(self.paths.proposal).exists())

    def test_new_propose_rotates_unsafe_key_and_invalidates_old_seal_without_routing_writes(self):
        key_path = Path(self.paths.proposal_key)
        before = self.routing_bytes()
        for corruption in ("writable", "malformed"):
            with self.subTest(corruption=corruption):
                old_id = self.proposal()
                old_doc = Path(self.paths.proposal).read_bytes()
                old_key = key_path.read_bytes()
                if corruption == "writable":
                    os.chmod(key_path, 0o622)
                else:
                    self.write(key_path, b"invalid fixture key\n")
                new_id = self.proposal()
                new_doc = Path(self.paths.proposal).read_bytes()
                new_key = key_path.read_bytes()
                self.assertNotEqual(new_key, old_key)
                self.assertRegex(new_key, rb"^[0-9a-f]{64}\n$")
                self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
                self.assert_independent_seal(json.loads(new_doc), new_key.strip())
                self.assertEqual(self.routing_bytes(), before)
                self.write(self.paths.proposal, old_doc)
                rc, out, err = self.cli("apply", "--proposal-id", old_id)
                self.assertEqual(rc, 4, err)
                self.assertIn("seal", err)
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(key_path.read_bytes(), new_key)
                self.write(self.paths.proposal, new_doc)
        rc, out, err = self.cli("apply", "--proposal-id", new_id)
        self.assertEqual(rc, 0, out + err)

    def test_foreign_owner_on_open_descriptor_is_rejected_before_key_content_is_read(self):
        proposal_id = self.proposal()
        key_path = Path(self.paths.proposal_key)
        key_before = key_path.read_bytes()
        inode = key_path.stat().st_ino
        original_fstat = os.fstat

        def foreign_owner(fd):
            st = original_fstat(fd)
            if st.st_ino == inode:
                fields = list(st)
                fields[4] = st.st_uid + 1
                return os.stat_result(fields)
            return st

        before = self.routing_bytes()
        with mock.patch.object(self.mod.os, "fstat", side_effect=foreign_owner), \
                mock.patch.object(self.mod.os, "read", wraps=os.read) as read:
            rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, err)
        self.assertIn("not owned by you", err)
        read.assert_not_called()
        self.assertEqual(key_path.read_bytes(), key_before)
        self.assertEqual(self.routing_bytes(), before)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "requires POSIX no-follow open")
    def test_symlink_inserted_at_open_is_not_followed_or_read(self):
        proposal_id = self.proposal()
        key_path = Path(self.paths.proposal_key)
        key_before = key_path.read_bytes()
        target = self.home / "late-linked-fixture.key"
        self.write(target, key_before)
        os.chmod(target, 0o600)
        original_open = os.open
        raced = []

        def insert_symlink(path, flags, *args, **kwargs):
            if os.fspath(path) == self.paths.proposal_key:
                self.assertTrue(flags & os.O_NOFOLLOW, "key open must refuse late symlinks")
                key_path.unlink()
                key_path.symlink_to(target)
                raced.append(True)
            return original_open(path, flags, *args, **kwargs)

        before = self.routing_bytes()
        with mock.patch.object(self.mod.os, "open", side_effect=insert_symlink), \
                mock.patch.object(self.mod.os, "read", wraps=os.read) as read:
            rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, err)
        self.assertEqual(raced, [True])
        read.assert_not_called()
        self.assertTrue(key_path.is_symlink())
        self.assertEqual(target.read_bytes(), key_before)
        self.assertEqual(self.routing_bytes(), before)

    @unittest.skipUnless(hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"), "requires POSIX FIFO")
    def test_fifo_key_is_refused_without_blocking_read_or_routing_writes(self):
        proposal_id = self.proposal()
        key_path = Path(self.paths.proposal_key)
        key_path.unlink()
        os.mkfifo(key_path, 0o600)
        original_open = os.open

        def nonblocking_open(path, flags, *args, **kwargs):
            if os.fspath(path) == self.paths.proposal_key:
                self.assertTrue(flags & os.O_NONBLOCK, "key open must not block on a nonregular file")
            return original_open(path, flags, *args, **kwargs)

        before = self.routing_bytes()
        with mock.patch.object(self.mod.os, "open", side_effect=nonblocking_open), \
                mock.patch.object(self.mod.os, "read", wraps=os.read) as read:
            rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, err)
        self.assertIn("not a regular file", err)
        read.assert_not_called()
        self.assertTrue(stat.S_ISFIFO(key_path.stat().st_mode))
        self.assertEqual(self.routing_bytes(), before)


class TerminalInput(io.StringIO):
    def isatty(self):
        return True


class LiveRefreshCase(RefreshCase):
    """Synthetic values, with the official article-body layout observed
    2026-11-21: HTML wrappers, blank rows, SVG aria labels, footnotes, links,
    extra client columns, and the comparison's Further reading column.
    All transport is injected; no test contacts a public or private service.
    """

    # Keep NEW a replacement candidate in synthetic legacy comparisons.
    INTERMEDIATE_FIXTURE_BASELINE = SOL

    def setUp(self):
        super().setUp()
        if NEW not in self.ids:
            self.ids.append(NEW)
        self.doc_facts = {mid: {
            "provider": "OpenAI", "release_status": "GA", "task_area": "Fixture coding",
            "excels_at": "Synthetic fixture tasks", "one_million_context": "Supported",
            "configurable_reasoning": "Supported", "copilot_cli_client": "Included",
        } for mid in self.ids + [DOC_ONLY]}
        self.config["available_models"]["models"] = list(self.ids)
        self.config["verified_capabilities"]["models"][NEW] = {
            "reasoning_levels": ["low", "medium", "high", "xhigh"]}
        self.save_config()
        self.markdown = self.live_prices()
        self.docs_fetches = []
        self.events = []
        self.mod.CAPABILITY_FETCHER = self.fetch_docs

    def fetch(self, url, timeout, max_bytes):
        self.events.append(url)
        return super().fetch(url, timeout, max_bytes)

    def live_prices(self, new=5, cheap=15, new_long=None):
        lines = self.make_markdown(cheap=cheap).decode().splitlines()
        for i, line in enumerate(list(lines)):
            if line.startswith("| %s |" % NEW):
                default = line.replace("$10", "$%s" % new)
                if new_long is not None:
                    default = default.replace("Not applicable", "≤ 272K")
                    lines.append(line.replace("Default | Not applicable", "Long context | > 272K")
                                 .replace("$10", "$%s" % new_long))
                lines[i] = default
        return "\n".join(lines).encode()

    @staticmethod
    def icon(label):
        return '<svg viewBox="0 0 16 16" aria-label="%s"><path d="M1 1"/></svg>' % label

    def pages(self):
        def table(headers, cells):
            lines = ["<div class=\"ghd-tool rowheaders\">", "",
                     "| " + " | ".join(headers) + " |",
                     "| " + " | ".join("---" for _ in headers) + " |"]
            for row in cells:
                lines += ["| " + " | ".join("" for _ in headers) + " |",
                          "| " + " | ".join(row) + " |"]
            return "\n".join(lines + ["", "</div>", ""])

        models = sorted(self.doc_facts)
        name = lambda mid: "GPT-6.2 Sol[^fixture]" if mid == NEW else mid
        supported = "## Supported AI models in Copilot\n\n" + table(
            ["Model name", "Provider", "Release status"],
            [[name(mid), self.doc_facts[mid]["provider"], self.doc_facts[mid]["release_status"]]
             for mid in models])
        supported += "\n## Models with extended capabilities\n\n" + table(
            ["Model", "1 million token context window", "Configurable reasoning"],
            [[name(mid), self.icon(self.doc_facts[mid]["one_million_context"]),
              self.icon(self.doc_facts[mid]["configurable_reasoning"])] for mid in models])
        supported += "\n## Supported AI models per client\n\n" + table(
            ["Model", "GitHub.com", "Copilot CLI", "Visual Studio Code"],
            [[name(mid), self.icon("Included"), self.icon(self.doc_facts[mid]["copilot_cli_client"]),
              self.icon("Included")] for mid in models])
        comparison = "## Recommended models by task\n\n" + table(
            ["Model", "Task area", "Excels at (primary use case)", "Further reading"],
            [[name(mid), self.doc_facts[mid]["task_area"], self.doc_facts[mid]["excels_at"],
              "[Fixture model card](https://docs.github.com/fixture)"] for mid in models])
        return {"supported_models": supported.encode(), "model_comparison": comparison.encode()}

    def fetch_docs(self, url, timeout, max_bytes):
        self.docs_fetches.append((url, timeout, max_bytes))
        self.events.append(url)
        for src in self.mod.CAPABILITY_SOURCES:
            if url == self.mod.capability_url(src):
                return self.pages()[src["key"]]
        raise AssertionError("unexpected source: " + url)

    def seed_docs(self, ages=None):
        cache = self.mod._blank_capability_cache()
        pages = self.pages()
        for src in self.mod.CAPABILITY_SOURCES:
            epoch = NOW - (ages or {}).get(src["key"], 0)
            raw = pages[src["key"]]
            cache["sources"][src["key"]] = {
                "url": self.mod.capability_url(src), "public_url": self.mod.capability_public_url(src),
                "fetched_at": self.mod.now_iso(epoch), "fetched_epoch": epoch,
                "content_sha256": self.mod.sha256_bytes(raw),
                "parser_version": self.mod.CAPABILITY_PARSER_VERSION,
                "sections": self.mod.parse_capability_markdown(
                    raw.decode(), src, self.pricing.normalize_official_model_name),
            }
        self.write_json(self.paths.capabilities, cache)
        return cache

    def context(self, ages=None):
        self.seed_cache()
        self.seed_docs(ages)
        return self.mod.build_context(self.paths, NOW)

    def rows(self, ctx):
        return {r["key"]: r for r in self.mod.evaluate(ctx)}

    def verified_doc(self, models=None, date="2026-11-16", complete=True):
        return {
            "schema_version": 1, "kind": self.mod.VERIFIED_KIND, "verified_on": date,
            "recorded_at": self.mod.now_iso(NOW),
            "source": "fixture: user attested in /model", "complete_list": complete,
            "models": models if models is not None else {NEW: {}},
        }

    def record(self, *answers):
        with mock.patch.object(self.mod.sys, "stdin", TerminalInput("\n".join(answers) + "\n")):
            return self.cli("record-verified")

    def premium(self, cheap=5):
        self.markdown = self.live_prices(new=12, cheap=cheap, new_long=18)
        for mid in {v["model"] for v in self.defaults.values()}:
            self.doc_facts[mid]["copilot_cli_client"] = "Not included"
        self.seed_cache()
        self.seed_docs()

    def numbered(self, proposal_id, route, model=NEW):
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(doc["proposal_id"], proposal_id)
        return next(a["n"] for a in doc["alternatives"]
                    if a["route"] == route and a["values"]["model"] == model)


class TestAutoRouting(LiveRefreshCase):
    """Fresh Auto routes, with synthetic evidence and no real network."""

    LEGACY_DEFAULTS = False
    INTERMEDIATE_FIXTURE_BASELINE = None
    TEST_POLICY = None
    TEST_DETAILS = False
    machine = lambda self, output, marker: [
        line.split("\t")[1:] for line in output.splitlines() if line.startswith(marker + "\t")]

    def test_auto_uses_per_route_policy_references_not_an_auto_model_price(self):
        self.assertEqual(self.mod.AUTO_POLICY_REFERENCES, LEGACY_MODELS)
        self.assertTrue(all(v["model"] == "auto" for v in self.defaults.values()))
        ctx = self.context()
        self.assertNotIn("auto", ctx["universe"])
        self.assertNotIn("inherit", ctx["universe"])
        self.assertTrue(set(LEGACY_MODELS.values()) <= set(ctx["universe"]))
        for key, reference in LEGACY_MODELS.items():
            with self.subTest(route=key):
                fixed = copy.deepcopy(self.defaults)
                fixed[key]["model"] = reference
                auto_policy = self.mod.route_policy(key, self.defaults, ctx["catalog"], ctx["today"], ctx["facts"])
                fixed_policy = self.mod.route_policy(key, fixed, ctx["catalog"], ctx["today"], ctx["facts"])
                self.assertEqual(auto_policy, fixed_policy)
                self.assertIn(reference, auto_policy[0]["origin"])
        for row in self.rows(ctx).values():
            self.assertIsNone(row["current_cost"], row)
            self.assertIsNone(row["proposed"], row)
            self.assertTrue(row["alternatives"], row)
            for alt in row["alternatives"]:
                self.assertNotIn(alt["model"], ("auto", "inherit"))
                self.assertEqual(alt["bases"], ["manual"])
                self.assertIsNone(alt["current_cost"])
                self.assertIsNone(alt["saving_text"])
                self.assertEqual(self.mod.draft_ranking(ctx, row), [])

    def test_auto_alternatives_obey_gates_and_pins(self):
        self.config["pins"] = {"reviewer.stronger": {"model": "human-model"}}
        self.save_config()
        # A priced but wrong-task model and an unpriced model are not options.
        self.doc_facts[CHEAP]["task_area"] = "Unrelated fixture area"
        self.catalog["models"][CHEAP]["task_area"] = "Unrelated fixture area"
        self.save_catalog()
        self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                  if not line.startswith(("| %s |" % NEW).encode()))
        rows = self.rows(self.context())
        self.assertEqual(rows["reviewer.stronger"]["alternatives"], [])
        self.assertIn("pinned", rows["reviewer.stronger"]["reason"])
        options = [a["model"] for a in rows["coder"]["alternatives"]]
        self.assertTrue(options)
        self.assertNotIn(CHEAP, options)
        self.assertNotIn(NEW, options)

    def test_auto_blocked_details_never_claim_cheaper_without_current_price(self):
        self.config["available_models"]["models"] = []
        self.save_config()
        ctx = self.context()
        row = self.rows(ctx)["coder"]
        self.assertIsNone(row["current_cost"])
        self.assertGreater(len(row["blocked"]), 5)
        blocked = {model: {code for code, _ in reasons} for _, model, reasons in row["blocked"]}
        # The priced-but-unassessed UNKNOWN fixture can fail earlier for
        # missing evidence; the documented models reach the availability gate.
        for model in self.ids:
            self.assertIn(self.mod.REASON_AVAILABILITY, blocked[model], model)
        rc, out, err = self.cli("preview", "--offline", "--details")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("not eligible (price impact unknown):", out)
        self.assertRegex(out, r"and \d+ more model\(s\) not eligible")
        self.assertNotIn("not eligible (cheaper)", out)
        self.assertNotIn("more cheaper model(s) not eligible", out)

    def test_auto_reference_areas_and_categories_control_each_route(self):
        fixtures = {
            "gpt-6-luna": ("Quick fixture", "Lightweight"),
            "gpt-6.1-terra": ("Quick fixture", "Versatile"),
            SOL: ("Code fixture", "Powerful"),
            NEW: ("Code fixture", "Versatile"),
            CHEAP: ("Code fixture", "Lightweight"),
            "claude-sonnet-5.5": ("Review fixture", "Powerful"),
            "claude-opus-5.5": ("Review fixture", "Versatile"),
        }
        for model, (area, category) in fixtures.items():
            self.doc_facts[model]["task_area"] = area
            self.catalog["models"][model].update(task_area=area, category=category)
            self.markdown = self.markdown.replace(
                f"| {model} | GA | Powerful |".encode(),
                f"| {model} | GA | {category} |".encode())
        self.save_catalog()
        ctx = self.context()
        rows = self.rows(ctx)
        expected = {
            "discovery": ("Quick fixture", "Lightweight", {"gpt-6-luna", "gpt-6.1-terra"}),
            "coder.small_casual": ("Quick fixture", "Versatile", {"gpt-6.1-terra"}),
            "coder": ("Code fixture", "Powerful", {SOL}),
            "intermediate-coder": ("Code fixture", "Versatile", {SOL, NEW}),
            "reviewer": ("Review fixture", "Powerful", {"claude-sonnet-5.5"}),
            "reviewer.stronger": ("Review fixture", "Versatile",
                                  {"claude-sonnet-5.5", "claude-opus-5.5"}),
        }
        for key, (area, category, choices) in expected.items():
            with self.subTest(route=key):
                policy, error = self.mod.route_policy(
                    key, self.defaults, ctx["catalog"], ctx["today"], ctx["facts"])
                self.assertIsNone(error)
                self.assertEqual((policy["areas"], policy["min_category"]), ([area], category))
                self.assertEqual({a["model"] for a in rows[key]["alternatives"]}, choices)
        blocked = {model: " ".join(text for _, text in reasons)
                   for _, model, reasons in rows["coder"]["blocked"]}
        self.assertIn("Category Versatile is below Powerful", blocked[NEW])
        self.assertIn("task area 'Quick fixture' not accepted", blocked["gpt-6.1-terra"])
        stronger_blocked = {model: " ".join(text for _, text in reasons)
                            for _, model, reasons in rows["reviewer"]["blocked"]}
        self.assertIn("Category Versatile is below Powerful", stronger_blocked["claude-opus-5.5"])

    def test_auto_native_inherit_context_and_user_pin_precedence(self):
        native = {"coder": {"model": "inherit", "reasoning_effort": "inherit",
                            "context_tier": "inherit"},
                  "reviewer": {"model": "fixed-native"}}
        overrides = {key: dict(self.defaults[key], model=CHEAP)
                     for key in ("coder.small_casual", "reviewer.stronger")}
        pins = {"coder.small_casual": {"model": USER_ONLY}}
        effective = self.mod.resolve_effective(self.defaults, overrides, pins, native)
        self.assertEqual(effective["coder.small_casual"]["values"]["model"], USER_ONLY)
        self.assertEqual(effective["coder.small_casual"]["sources"]["model"], "pin:user-config")
        self.assertEqual(effective["reviewer.stronger"]["values"]["model"], CHEAP)
        self.assertEqual(effective["reviewer.stronger"]["sources"]["model"], "managed")
        effective = self.mod.resolve_effective(self.defaults, overrides, {}, native)
        small = effective["coder.small_casual"]
        self.assertEqual(small["values"], dict(self.defaults["coder.small_casual"], model="inherit"))
        self.assertEqual(small["sources"]["model"], "pin:/subagents")
        self.assertEqual(small["values"]["reasoning_effort"], "low")
        self.assertEqual(small["values"]["context_tier"], "default")

    def test_plain_options_render_select_apply_and_reset_without_auto_savings(self):
        self.config["pins"] = {"reviewer.stronger": {"model": USER_ONLY}}
        self.save_config()
        config_before = Path(self.paths.user_config).read_bytes()
        self.context()
        before = self.routing_bytes()
        rc, out, err = self.cli("propose", "--offline", "--details")
        # A pre-existing context pin requires syncing generated routing files
        # even though no model change is selected yet.
        self.assertEqual(rc, 0, out + err)
        self.assertIn("No model changes, but", out)
        self.assertIn("price impact unknown", out)
        self.assertIn("Auto has no fixed model price", out)
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(doc["overrides"], {})
        self.assertEqual(doc["selected"], [])
        number = next(a["n"] for a in doc["alternatives"]
                      if a["route"] == "coder" and a["values"]["model"] == NEW)
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("select", "--proposal-id", doc["proposal_id"], "--choose", str(number))
        self.assertEqual(rc, 0, out + err)
        self.assertIn("price impact unknown", out)
        self.assertNotIn("costs MORE", out)
        selected = self.read_json(self.paths.proposal)
        self.assertEqual(selected["overrides"], {"coder": dict(self.defaults["coder"], model=NEW)})
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["coder"]["model"], NEW)
        rc, out, err = self.cli("reset", "--yes")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings), self.initial_settings)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
        self.assertEqual(self.read_json(self.paths.state)["overrides"], {})

    def test_select_restores_one_managed_route_to_auto_preserving_another(self):
        self.context()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        first = self.read_json(self.paths.proposal)
        numbers = [next(a["n"] for a in first["alternatives"]
                        if a["route"] == key and a["values"]["model"] == model)
                   for key, model in (("coder", NEW), ("planner", SOL))]
        rc, out, err = self.cli("select", "--proposal-id", first["proposal_id"],
                                "--choose", ",".join(map(str, numbers)))
        self.assertEqual(rc, 0, out + err)
        selected = self.read_json(self.paths.proposal)
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        old = self.read_json(self.paths.state)["overrides"]
        self.assertEqual({key: value["model"] for key, value in old.items()},
                         {"coder": NEW, "planner": SOL})
        planner_native = self.read_json(self.paths.settings)["subagents"]["agents"]["planner"]
        before = self.routing_bytes()

        rc, out, err = self.cli("propose", "--review", "--offline", "--details")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("restore this route's shipped Auto default", out)
        self.assertIn("price impact unknown", out)
        self.assertNotIn("costs MORE", out)
        proposal = self.read_json(self.paths.proposal)
        auto = next(a["n"] for a in proposal["alternatives"]
                    if a["route"] == "coder" and a["values"]["model"] == "auto")
        rc, out, err = self.cli("select", "--proposal-id", proposal["proposal_id"], "--choose", str(auto))
        self.assertEqual(rc, 0, out + err)
        self.assertIn("price impact unknown", out)
        self.assertIn("Auto: selected model, availability and reasoning level are not verified", out)
        self.assertNotIn("costs MORE", out)
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual(self.machine(out, "LEVEL"), [])
        chosen = self.read_json(self.paths.proposal)
        self.assertEqual(chosen["route_changes"], ["coder"])
        self.assertEqual(set(chosen["overrides"]), {"planner"})
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", chosen["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        state = self.read_json(self.paths.state)
        self.assertEqual(set(state["overrides"]), {"planner"})
        self.assertEqual(state["overrides"]["planner"]["model"], SOL)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["planner"], planner_native)
        rc, out, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, out + err)
        routes = self.live_routes(out)
        self.assertEqual(routes["coder"], self.defaults["coder"])
        self.assertEqual(routes["planner"], dict(self.defaults["planner"], model=SOL))

    def test_auto_draft_manual_choice_renders_and_applies_only_after_accept(self):
        self.context()
        before = self.routing_bytes()
        rc, out, err = self.cli("propose", "--review", "--draft", "--offline")
        self.assertEqual(rc, 3, out + err)
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(self.machine(out, "DRAFT"), [["choose", "0", "0"]])
        self.assertEqual(doc["overrides"], {})
        self.assertTrue(all(row["decision"] == "kept" for row in doc["draft"]["rows"]))
        index = next(i for i, route in enumerate(self.mod.ROUTES, 1) if route["key"] == "coder")
        rc, out, err = self.cli("draft", "--proposal-id", doc["proposal_id"], "--do", f"o {index}")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("price impact unknown", out)
        self.assertNotIn("% cheaper", out)
        rc, out, err = self.cli("draft", "--proposal-id", doc["proposal_id"], "--do", f"o {index}.1")
        self.assertEqual(rc, 0, out + err)
        drafted = self.read_json(self.paths.proposal)
        row = next(r for r in drafted["draft"]["rows"] if r["route"] == "coder")
        self.assertEqual(row["basis"], "manual")
        self.assertEqual(row["decision"], "open")
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("draft", "--proposal-id", drafted["proposal_id"], "--do", f"a {index}")
        self.assertEqual(rc, 0, out + err)
        accepted = self.read_json(self.paths.proposal)
        self.assertEqual(self.machine(out, "DRAFT"), [["final", "0", "1"]])
        self.assertEqual(accepted["overrides"], {"coder": row["values"]})
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", accepted["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["coder"]["model"],
                         row["values"]["model"])

    def real_menu_fixture(self):
        # Reuse the repository's strict PTY driver, but run the real helper
        # and real menu with synthetic caches dated for the subprocess clock.
        menu = load_module("auto_menu_test_driver", ROOT / "tests" / "test_copilot_s.py")
        harness = menu.TestModelRefreshMenu("runTest")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        now = time.time()
        today = datetime.fromtimestamp(now, timezone.utc).date()
        self.catalog["reviewed_on"] = today.isoformat()
        self.catalog["expires_on"] = (today + timedelta(days=30)).isoformat()
        self.catalog["sources"]["fixture"]["retrieved_on"] = today.isoformat()
        if "available_models" in self.config:
            self.config["available_models"]["verified_on"] = today.isoformat()
        if "verified_capabilities" in self.config:
            self.config["verified_capabilities"]["verified_on"] = today.isoformat()
        self.save_catalog()
        self.save_config()
        self.pricing.SUPPORT_DIR = os.path.join(harness.home, ".copilot", "task-reports")
        self.seed_cache(now=now)
        cache = self.seed_docs()
        for source in cache["sources"].values():
            source["fetched_epoch"] = now
            source["fetched_at"] = self.mod.now_iso(now)
        self.write_json(self.paths.capabilities, cache)
        env = harness._env({
            "COPILOT_HOME": str(self.home / "custom-copilot"),
            "COPILOT_MODEL_REFRESH_ROUTING": str(self.routing),
            "COPILOT_MODEL_REFRESH_CATALOG": str(self.catalog_path),
            "COPILOT_MODEL_REFRESH_HELPER": str(HELPER),
            "COPILOT_TASK_REPORT_HELPER": str(REPORT),
            "COPILOT_TASK_REPORT_PRICING_FETCH": "0",
            "COPILOT_MODEL_REFRESH_DOCS_FETCH": "0",
            "COPILOT_MODEL_REFRESH_BENCHMARKS_FETCH": "0",
            "TZ": "UTC0",
        })
        return harness, env

    def menu_choice(self, route, model):
        doc = self.read_json(self.paths.proposal)
        choices = [a for a in doc["alternatives"] if a["route"] == route]
        ordinal = next(i for i, alt in enumerate(choices, 1) if alt["values"]["model"] == model)
        row = next(i for i, item in enumerate(self.mod.ROUTES, 1) if item["key"] == route)
        return f"o {row}.{ordinal}\n"

    def test_real_menu_p_manual_auto_choice_with_isolated_offline_fixtures(self):
        self.config["pins"] = {"reviewer.stronger": {"model": USER_ONLY}}
        harness, env = self.real_menu_fixture()
        config_before = Path(self.paths.user_config).read_bytes()
        index = next(i for i, route in enumerate(self.mod.ROUTES, 1) if route["key"] == "coder")
        table = "q/Enter = cancel:"
        status, out = harness._scripted_tty(env, [
            (harness.EMPTY_PROMPT, "p\n"),
            ("Model routing [Enter/r], advisory Fusion pools [w], cancel [q]:", "\n"),
            (table, f"o {index}\n"),
            (table, f"o {index}.1\n"),
            (table, f"a {index}\n"),
            ("anything else cancels:", "yes\n"),
            (harness.PAUSE, "\n"),
            (harness.EMPTY_PROMPT, "q\n"),
        ], timeout=30)
        self.assertEqual(status, 0, out)
        self.assertIn("price impact unknown", out)
        self.assertNotIn("% cheaper", out)
        self.assertFalse(os.path.exists(harness.copilot_log))
        chosen = self.read_json(self.paths.state)["overrides"]["coder"]["model"]
        self.assertIn(chosen, self.ids)
        self.assertNotEqual(chosen, "auto")
        reset = subprocess.run([sys.executable, "-B", str(HELPER), "reset", "--yes"],
                               env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(reset.returncode, 0, reset.stdout + reset.stderr)
        self.assertEqual(self.read_json(self.paths.settings), self.initial_settings)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)

    def test_real_menu_p_unverified_auto_choice_requires_checks_and_final_yes(self):
        self.config.pop("available_models")
        self.config["verified_capabilities"]["models"].pop(NEW)
        harness, env = self.real_menu_fixture()
        before = self.routing_bytes()
        config_before = Path(self.paths.user_config).read_bytes()
        row = next(i for i, item in enumerate(self.mod.ROUTES, 1) if item["key"] == "coder")
        table = "q/Enter = cancel:"
        level_prompt = f"Does /model offer reasoning level 'medium' for {NEW}?"
        refusal = []

        def premature_apply():
            proposal = self.read_json(self.paths.proposal)
            self.assertEqual(proposal["route_changes"], ["coder"])
            self.assertEqual(proposal["overrides"]["coder"]["model"], NEW)
            applied = subprocess.run(
                [sys.executable, "-B", str(HELPER), "apply", "--proposal-id", proposal["proposal_id"]],
                env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(applied.returncode, 4, applied.stdout + applied.stderr)
            self.assertIn("not confirmed (tentative)", applied.stderr)
            self.assertEqual(self.routing_bytes(), before)
            refusal.append(applied.stderr)
            return "y\n"

        def final_yes():
            self.assertEqual(self.routing_bytes(), before)
            self.assertFalse(Path(self.paths.verified).exists())
            return "yes\n"

        def choose():
            return self.menu_choice("coder", NEW)

        status, out = harness._scripted_tty(env, [
            (harness.EMPTY_PROMPT, "p\n"), (table, f"o {row}\n"),
            (table, choose), (table, f"a {row}\n"),
            (harness.AVAILABLE, premature_apply), (level_prompt, "y\n"),
            (harness.PAUSE, "\n"),
            # Premature apply discards that proposal; start a fresh review.
            (harness.EMPTY_PROMPT, "p\n"), (table, f"o {row}\n"),
            (table, choose), (table, f"a {row}\n"),
            (harness.AVAILABLE, "y\n"), (level_prompt, "y\n"),
            ("anything else cancels:", final_yes),
            (harness.PAUSE, "\n"), (harness.EMPTY_PROMPT, "q\n"),
        ], timeout=45)
        self.assertEqual(status, 0, out)
        self.assertEqual(len(refusal), 1)
        self.assertIn("price impact unknown", out)
        self.assertEqual(self.read_json(self.paths.state)["overrides"]["coder"]["model"], NEW)
        self.assertFalse(Path(self.paths.verified).exists())
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
        self.assertFalse(os.path.exists(harness.copilot_log))

    def test_real_menu_p_restores_only_one_override_with_unknown_prices(self):
        self.config["pins"] = {"reviewer.stronger": {"model": USER_ONLY}}
        harness, env = self.real_menu_fixture()
        config_before = Path(self.paths.user_config).read_bytes()
        index = {item["key"]: i for i, item in enumerate(self.mod.ROUTES, 1)}
        coder, planner = index["coder"], index["planner"]
        table = "q/Enter = cancel:"
        status, out = harness._scripted_tty(env, [
            (harness.EMPTY_PROMPT, "p\n"),
            (table, lambda: self.menu_choice("coder", NEW)),
            (table, lambda: self.menu_choice("planner", SOL)),
            (table, f"a {coder},{planner}\n"),
            ("anything else cancels:", "yes\n"),
            (harness.PAUSE, "\n"), (harness.EMPTY_PROMPT, "q\n"),
        ], timeout=30)
        self.assertEqual(status, 0, out)
        old = self.read_json(self.paths.state)["overrides"]
        self.assertEqual({key: value["model"] for key, value in old.items()},
                         {"coder": NEW, "planner": SOL})
        planner_native = self.read_json(self.paths.settings)["subagents"]["agents"]["planner"]
        # Neither the managed model nor Auto has a known price now.
        self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                  if not line.startswith(("| %s |" % NEW).encode()))
        self.seed_cache(now=time.time())
        before = self.routing_bytes()

        def confirm_only_coder():
            doc = self.read_json(self.paths.proposal)
            self.assertEqual(doc["route_changes"], ["coder"])
            self.assertEqual(set(doc["overrides"]), {"planner"})
            self.assertEqual(self.routing_bytes(), before)
            return "yes\n"

        status, out = harness._scripted_tty(env, [
            (harness.EMPTY_PROMPT, "p\n"), (table, f"o {coder}\n"),
            (table, lambda: self.menu_choice("coder", "auto")),
            (table, f"a {coder}\n"), ("anything else cancels:", confirm_only_coder),
            (harness.PAUSE, "\n"), (harness.EMPTY_PROMPT, "q\n"),
        ], timeout=30)
        self.assertEqual(status, 0, out)
        self.assertIn("price impact unknown", out)
        self.assertIn("restore this route's shipped Auto default", " ".join(out.split()))
        self.assertNotIn("costs MORE", out)
        state = self.read_json(self.paths.state)
        self.assertEqual(set(state["overrides"]), {"planner"})
        self.assertEqual(state["overrides"]["planner"]["model"], SOL)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["planner"], planner_native)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
        self.assertFalse(os.path.exists(harness.copilot_log))
        live = subprocess.run([sys.executable, "-B", str(HELPER), "status", "--instructions"],
                              env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
        routes = self.live_routes(live.stdout)
        self.assertEqual(routes["coder"], self.defaults["coder"])
        self.assertEqual(routes["planner"], dict(self.defaults["planner"], model=SOL))


class TestLiveCapabilityRefresh(LiveRefreshCase):
    def test_one_p_refreshes_prices_and_both_pages_with_provenance_and_shared_five_min_reuse(self):
        self.seed_cache(age=600)
        self.seed_docs({key: 600 for key in self.pages()})
        before = self.routing_bytes()
        config_before = Path(self.paths.user_config).read_bytes()
        catalog_before = self.catalog_path.read_bytes()
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 0, out + err)
        urls = [self.pricing.OFFICIAL_PRICING_API_URL] + [
            self.mod.capability_url(src) for src in self.mod.CAPABILITY_SOURCES]
        self.assertEqual(self.events, urls)
        for url, timeout, max_bytes in self.docs_fetches:
            self.assertIn(url, urls[1:])
            self.assertEqual((timeout, max_bytes), (10, 2_000_000))
        cache = self.read_json(self.paths.capabilities)
        for src in self.mod.CAPABILITY_SOURCES:
            rec = cache["sources"][src["key"]]
            self.assertEqual(rec["fetched_epoch"], NOW)
            self.assertEqual(rec["content_sha256"], self.mod.sha256_bytes(self.pages()[src["key"]]))
            self.assertEqual(rec["url"], self.mod.capability_url(src))
            self.assertTrue(all(s["status"] == "ok" for s in rec["sections"].values()))
        self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
        self.assertEqual(self.catalog_path.read_bytes(), catalog_before)
        self.assertIn(NEW, out)
        self.assertEqual(self.cli("propose", now=NOW + 299)[0], 0)
        self.assertEqual(self.events, urls)
        self.assertEqual(self.cli("propose", now=NOW + 300)[0], 0)
        self.assertEqual(self.events, urls + urls)

    def test_offline_and_kill_switches_control_only_the_documented_transports(self):
        for args, env, price_calls in (
            (("preview", "--offline"), {}, 0),
            (("preview",), {"COPILOT_TASK_REPORT_PRICING_FETCH": "0"}, 0),
            (("preview",), {"COPILOT_MODEL_REFRESH_DOCS_FETCH": "0"}, 1),
        ):
            with self.subTest(args=args, env=env):
                self.seed_cache(age=600)
                self.seed_docs({key: 600 for key in self.pages()})
                self.fetches.clear()
                self.docs_fetches.clear()
                with mock.patch.dict(os.environ, env):
                    rc, out, err = self.cli(*args)
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(len(self.fetches), price_calls)
                self.assertEqual(self.docs_fetches, [])

    def test_new_documented_model_absent_static_catalog_can_replace_even_expired_catalog(self):
        self.catalog["expires_on"] = "2026-11-15"
        self.save_catalog()
        before = self.catalog_path.read_bytes()
        ctx = self.context()
        self.assertNotIn(NEW, ctx["catalog"]["models"])
        self.assertTrue(ctx["facts"][NEW]["all_live"])
        for key, row in self.rows(ctx).items():
            self.assertEqual(row["proposed"], dict(self.defaults[key], model=NEW))
            self.assertIn("current official docs", " ".join(row["evidence"]))
        self.assertEqual(self.catalog_path.read_bytes(), before)

    def test_every_source_of_known_models_is_visible_with_honest_unknown_price_and_availability(self):
        catalog_only = "fixture-catalog-only"
        self.catalog["models"][catalog_only] = copy.deepcopy(self.catalog["models"][CHEAP])
        self.save_catalog()
        self.config["available_models"]["models"].append(USER_ONLY)
        self.save_config()
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {"model": "fixture-current-only"}
        self.write_json(self.paths.settings, settings)
        ctx = self.context()
        expected = set(self.ids) | {DOC_ONLY, USER_ONLY, UNKNOWN, catalog_only, "fixture-current-only"}
        self.assertEqual(set(ctx["universe"]), expected)
        rc, out, err = self.cli("preview", "--offline")
        self.assertEqual(rc, 0, out + err)
        section = out.split("All models in view", 1)[1].split("Optional alternatives", 1)[0]
        for mid in expected:
            self.assertIn("  " + mid, section)
        self.assertIn("price unknown (not in the official pricing)", section)
        self.assertIn("NOT your account's model list", out)
        self.assertFalse(ctx["facts"][UNKNOWN]["assessed"])
        self.assertFalse(ctx["facts"][USER_ONLY]["assessed"])
        self.assertEqual(self.rows(ctx)["coder"]["reason"].split(":")[0], "kept")

    def test_unverified_live_model_is_listed_and_actionable_but_never_assigned(self):
        self.config["available_models"]["models"].remove(NEW)
        self.config["verified_capabilities"]["models"].pop(NEW)
        self.save_config()
        ctx = self.context()
        self.assert_no_changes(self.rows(ctx))
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        self.assertIn(NEW, out)
        self.assertIn("VERIFY\tneeded", out)
        self.assertIn("not verified", self.mod._availability_text(NEW, ctx))

    def test_exact_levels_are_per_model_not_inferred_from_generic_live_flag(self):
        self.config["verified_capabilities"]["models"][NEW]["reasoning_levels"] = ["low"]
        self.save_config()
        ctx = self.context()
        for key, row in self.rows(ctx).items():
            if self.defaults[key]["reasoning_effort"] == "low":
                self.assertEqual(row["proposed"], dict(self.defaults[key], model=NEW))
            else:
                self.assertIsNone(row["proposed"], row)
                self.assertIn("not offered", repr(row["blocked"]))
        self.config["verified_capabilities"]["models"].pop(NEW)
        self.save_config()
        ctx = self.mod.build_context(self.paths, NOW)
        self.assertTrue(ctx["facts"][NEW]["configurable_reasoning"])
        self.assert_no_changes(self.rows(ctx), "generic configurable-reasoning")

    def test_per_client_svg_values_use_cli_column_not_another_clients_inclusion(self):
        for label, value, eligible in (
            ("Included", "included", True), ("Not included", "not_included", False),
            ("Yes", None, False), ("", None, False),
        ):
            with self.subTest(label=label):
                self.doc_facts[NEW]["copilot_cli_client"] = label
                ctx = self.context()
                self.assertEqual(ctx["facts"][NEW]["copilot_cli_client"], value)
                self.assertEqual(self.rows(ctx)["tester"]["proposed"] is not None, eligible)
        cache = self.seed_docs()
        del cache["sources"]["supported_models"]["sections"]["clients"]["models"][NEW]
        self.write_json(self.paths.capabilities, cache)
        ctx = self.mod.build_context(self.paths, NOW)
        self.assertEqual(ctx["facts"][NEW]["copilot_cli_client"], "not_listed")
        self.assert_no_changes(self.rows(ctx), "Copilot CLI")

    def test_conflicting_rows_and_changed_layout_never_guess_or_assign(self):
        src = self.mod.CAPABILITY_SOURCE_BY_KEY["model_comparison"]
        raw = self.pages()["model_comparison"].decode()
        variants = (
            raw,
            raw.replace("## Recommended models by task", "## Renamed table"),
            raw + "\n## Recommended models by task\n\n" + raw.split("\n", 1)[1],
            raw.replace("| Model | Task area |", "| Model | Undocumented heading |"),
            raw.replace("| GPT-6.2 Sol[^fixture] | Fixture coding | Synthetic fixture tasks |",
                        "| GPT-6.2 Sol[^fixture] | Fixture coding |"),
            raw.replace("\n\n</div>", "\n| GPT-6.2 Sol | Different tasks | Other fixture | none |\n\n</div>"),
        )
        for index, text in enumerate(variants):
            with self.subTest(variant=index):
                sections = self.mod.parse_capability_markdown(text, src)
                cache = self.seed_docs()
                cache["sources"]["model_comparison"]["sections"] = sections
                self.write_json(self.paths.capabilities, cache)
                self.seed_cache()
                ctx = self.mod.build_context(self.paths, NOW)
                self.assertEqual(self.rows(ctx)["tester"]["proposed"] is not None, index == 0)
                if index == 5:
                    self.assertIn(NEW, sections["tasks"]["conflicts"])

    def test_live_change_supersedes_shipped_facts_but_contradictory_local_overlay_fails_closed(self):
        self.catalog["models"][NEW] = dict(self.catalog["models"][CHEAP], copilot_cli_client="not_included")
        self.save_catalog()
        ctx = self.context()
        self.assertIsNotNone(self.rows(ctx)["tester"]["proposed"])
        self.assertIn("catalog said", repr(ctx["facts"][NEW]["notes"]))
        self.config["catalog"] = {
            "reviewed_on": "2026-11-15", "expires_on": "2026-12-15",
            "sources": copy.deepcopy(self.catalog["sources"]),
            "models": {NEW: copy.deepcopy(self.catalog["models"][NEW])},
        }
        self.save_config()
        ctx = self.mod.build_context(self.paths, NOW)
        self.assert_no_changes(self.rows(ctx), "local overlay contradicts")

    def test_source_specific_ttl_inclusive_boundary_and_future_evidence_fail_closed(self):
        for src in self.mod.CAPABILITY_SOURCES:
            for age, usable in ((src["ttl_seconds"], True), (src["ttl_seconds"] + 1, False), (-1, False)):
                with self.subTest(source=src["key"], age=age):
                    ctx = self.context({src["key"]: age})
                    self.assertEqual(ctx["capabilities"]["sources"][src["key"]]["status"] == "fresh", usable)
                    self.assertEqual(self.rows(ctx)["tester"]["proposed"] is not None, usable)
                    if not usable:
                        self.assertEqual(self.rows(ctx)["tester"]["current"], self.defaults["tester"])

    def test_stale_page_only_models_remain_visible_as_unknown_not_silently_dropped(self):
        ctx = self.context({s["key"]: s["ttl_seconds"] + 1 for s in self.mod.CAPABILITY_SOURCES})
        self.assert_no_changes(self.rows(ctx))
        self.assertIn(DOC_ONLY, ctx["universe"], "previously discovered unpriced model must remain visible")
        self.assertFalse(ctx["facts"][DOC_ONLY]["all_live"])

    def test_failed_refresh_keeps_old_copy_and_age_without_renewing_expired_evidence(self):
        old = self.seed_docs({s["key"]: s["ttl_seconds"] + 1 for s in self.mod.CAPABILITY_SOURCES})
        self.seed_cache()
        self.mod.CAPABILITY_FETCHER = mock.Mock(side_effect=OSError("fixture offline"))
        rc, out, err = self.cli("propose")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("REFRESH FAILED", out)
        self.assertIn("stale", out.lower())
        self.assertEqual(self.read_json(self.paths.capabilities)["sources"], old["sources"])
        self.assertFalse(Path(self.paths.state).exists())

    def test_corrupt_unknown_source_parser_version_and_wrong_source_identity_verify_nothing(self):
        base = self.seed_docs()
        variants = [b'{"broken":', b'{"schema_version": 1, "schema_version": 1}']
        for field, value in (
            ("url", "https://docs.github.com/api/article/body?pathname=/en/unrelated"),
            ("public_url", "https://example.invalid/"),
            ("parser_version", 999), ("content_sha256", "not-a-digest"), ("fetched_epoch", True),
        ):
            doc = copy.deepcopy(base)
            doc["sources"]["supported_models"][field] = value
            variants.append(json.dumps(doc).encode())
        doc = copy.deepcopy(base)
        doc["sources"]["other-source"] = doc["sources"]["supported_models"]
        variants.append(json.dumps(doc).encode())
        self.seed_cache()
        for raw in variants:
            with self.subTest(raw=raw[:140]):
                self.write(self.paths.capabilities, raw)
                ctx = self.mod.build_context(self.paths, NOW)
                self.assertTrue(ctx["capabilities"]["warning"])
                self.assert_no_changes(self.rows(ctx))
                self.assertFalse(ctx["facts"][NEW]["all_live"])

    def test_fixed_url_allowlist_rejects_unauthorized_sources_before_transport(self):
        fetch = mock.Mock(side_effect=AssertionError("unauthorized fetch"))
        with mock.patch.object(self.mod, "CAPABILITY_FETCHER", fetch):
            for url in ("http://docs.github.com/api/article/body", "https://example.invalid/",
                        self.mod.capability_url(self.mod.CAPABILITY_SOURCES[0]) + "&extra=1"):
                with self.subTest(url=url), self.assertRaises(self.mod.CapabilityError):
                    self.mod._fetch_capability_bytes(url)
        fetch.assert_not_called()

    def test_https_response_identity_size_and_request_headers_are_checked_offline(self):
        import urllib.request

        url = self.mod.capability_url(self.mod.CAPABILITY_SOURCES[0])
        for status, final, body, headers, succeeds in (
            (200, url, b"abc", {}, True),
            (302, url, b"abc", {}, False),
            (200, "https://example.invalid/", b"abc", {}, False),
            (200, url, b"abcd", {}, False),
            (200, url, b"abc", {"Content-Length": "4"}, False),
        ):
            with self.subTest(status=status, final=final, headers=headers, size=len(body)):
                response = io.BytesIO(body)
                response.status = status
                response.headers = headers
                response.geturl = lambda: final
                opener = mock.Mock()
                opener.open.return_value = response
                with mock.patch.object(urllib.request, "build_opener", return_value=opener):
                    if succeeds:
                        self.assertEqual(self.mod._default_docs_fetch(url, 10, 3), b"abc")
                    else:
                        with self.assertRaises(self.mod.CapabilityError):
                            self.mod._default_docs_fetch(url, 10, 3)
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, url)
                self.assertEqual(request.get_method(), "GET")
                self.assertIsNone(request.data)
                self.assertNotIn("authorization", {k.lower() for k, v in request.header_items()})
                self.assertNotIn("cookie", {k.lower() for k, v in request.header_items()})
                self.assertEqual(opener.open.call_args.kwargs["timeout"], 10)

    def test_only_certificate_verification_failure_uses_verified_curl_fallback(self):
        import ssl
        import urllib.error
        import urllib.request

        url = self.mod.capability_url(self.mod.CAPABILITY_SOURCES[0])
        failures = (
            (urllib.error.URLError(ssl.SSLCertVerificationError(1, "fixture certificate")), True),
            (TimeoutError("fixture timeout"), False),
            (urllib.error.URLError("fixture disconnected"), False),
            (urllib.error.HTTPError(url, 302, "fixture redirect", {}, None), False),
        )
        for error, fallback in failures:
            with self.subTest(error=type(error).__name__, fallback=fallback):
                opener = mock.Mock()
                opener.open.side_effect = error
                with mock.patch.object(urllib.request, "build_opener", return_value=opener), \
                        mock.patch.object(self.mod, "_curl_docs_fetch", return_value=b"fixture") as curl, \
                        contextlib.redirect_stderr(io.StringIO()):
                    if fallback:
                        self.assertEqual(self.mod._default_docs_fetch(url, 10, 20), b"fixture")
                        curl.assert_called_once()
                    else:
                        with self.assertRaises(self.mod.CapabilityError):
                            self.mod._default_docs_fetch(url, 10, 20)
                        curl.assert_not_called()

    def test_curl_fallback_disables_user_curlrc_auth_and_redirect_options(self):
        url = self.mod.capability_url(self.mod.CAPABILITY_SOURCES[0])
        trailer = (self.mod._DOCS_CURL_STATUS_MARKER + "200 " + url).encode()
        proc = mock.Mock(stdout=io.BytesIO(b"fixture" + trailer))
        proc.wait.return_value = 0
        proc.poll.return_value = 0
        with mock.patch.object(subprocess, "Popen", return_value=proc) as popen:
            self.assertEqual(self.mod._curl_docs_fetch(url, 10, 20, "fixture certificate"), b"fixture")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[1], "-q")
        for dangerous in ("-k", "--insecure", "-L", "--location", "-u", "--user", "-b", "--cookie"):
            self.assertNotIn(dangerous, argv)
        self.assertEqual(argv[argv.index("--proto") + 1], "=https")
        self.assertEqual(argv[argv.index("--max-filesize") + 1], "20")
        self.assertEqual(argv[argv.index("--url") + 1], url)
        self.assertFalse(popen.call_args.kwargs["shell"])


class TestCompleteAvailabilityAuthority(LiveRefreshCase):
    def lists(self, config_date, recorded_date, complete=True, recorded_models=None):
        self.config["available_models"] = {"verified_on": config_date, "models": list(self.ids)}
        self.save_config()
        included = set(self.ids) - {NEW} if recorded_models is None else set(recorded_models)
        self.write_json(self.paths.verified, self.verified_doc(
            {mid: {} for mid in sorted(included)}, date=recorded_date, complete=complete))
        return self.context()

    def test_complete_list_excludes_older_same_day_config_and_inclusive_thirty_day_boundary(self):
        for config_date, recorded_date in (
            ("2026-11-15", "2026-11-16"),
            ("2026-11-16", "2026-11-16"),
            ("2026-10-17", "2026-10-17"),
        ):
            with self.subTest(config_date=config_date, recorded_date=recorded_date):
                ctx = self.lists(config_date, recorded_date)
                models, description, usable = ctx["availability"]
                self.assertTrue(usable)
                self.assertEqual(models, set(self.ids) - {NEW})
                self.assertIn("treated as unavailable", description)
                self.assertIn("NOT in your complete", self.mod._availability_text(NEW, ctx))
                self.assertIn(NEW, ctx["universe"], "excluded models remain visible, not authorized")
                self.assert_no_changes(self.rows(ctx))
                policy, why = self.mod.route_policy(
                    "tester", self.defaults, ctx["catalog"], ctx["today"], ctx["facts"])
                self.assertIsNone(why)
                reasons = self.mod.check_candidate(NEW, "tester", self.defaults["tester"], policy, ctx)
                self.assertEqual({code for code, text in reasons}, {self.mod.REASON_AVAILABILITY})

    def test_newer_config_partial_stale_and_future_record_keep_independent_fresh_config_models(self):
        for config_date, recorded_date, complete in (
            ("2026-11-16", "2026-11-15", True),
            ("2026-11-15", "2026-11-16", False),
            ("2026-11-15", "2026-10-16", True),
            ("2026-11-15", "2026-11-17", True),
        ):
            with self.subTest(config_date=config_date, recorded_date=recorded_date, complete=complete):
                ctx = self.lists(config_date, recorded_date, complete=complete)
                self.assertTrue(ctx["availability"][2])
                self.assertEqual(ctx["availability"][0], set(self.ids))
                self.assertIn("verified available to you", self.mod._availability_text(NEW, ctx))
                for key, row in self.rows(ctx).items():
                    self.assertEqual(row["proposed"], dict(self.defaults[key], model=NEW))

    def test_empty_fresh_complete_list_cannot_authorize_a_model_from_older_config(self):
        ctx = self.lists("2026-11-15", "2026-11-16", recorded_models=[])
        self.assertEqual(ctx["availability"][0], set())
        self.assert_no_changes(self.rows(ctx))
        before = self.routing_bytes()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(self.routing_bytes(), before)

    def test_complete_list_change_refuses_frozen_apply_and_fresh_proposal_excludes_the_model(self):
        self.lists("2026-11-15", "2026-11-16", complete=False)
        before = self.routing_bytes()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 0, out + err)
        doc = self.read_json(self.paths.proposal)
        self.assertTrue(all(values["model"] == NEW for values in doc["overrides"].values()))
        record = self.read_json(self.paths.verified)
        record["complete_list"] = True
        self.write_json(self.paths.verified, record)
        rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 4, err)
        self.assertIn("verified", err)
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertIn("treated as unavailable", out)
        self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.docs_fetches, [])

    def test_strictly_newer_config_can_propose_and_apply_a_model_absent_from_complete_record(self):
        self.lists("2026-11-16", "2026-11-15")
        before = self.routing_bytes()
        config_before = Path(self.paths.user_config).read_bytes()
        record_before = Path(self.paths.verified).read_bytes()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 0, out + err)
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(set(doc["overrides"]), set(self.defaults))
        self.assertTrue(all(values["model"] == NEW for values in doc["overrides"].values()))
        rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        applied = self.read_json(self.paths.state)["overrides"]
        self.assertEqual({key: {field: values[field] for field in self.mod.FIELDS}
                          for key, values in applied.items()},
                         {key: dict(values, model=NEW) for key, values in self.defaults.items()})
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config_before)
        self.assertEqual(Path(self.paths.verified).read_bytes(), record_before)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.docs_fetches, [])


class TestVerifiedImport(LiveRefreshCase):
    def setUp(self):
        super().setUp()
        self.config = {}
        self.save_config()
        self.context()

    def test_pipe_is_refused_and_every_nonexact_confirmation_is_effect_free(self):
        before = self.routing_bytes()
        config = Path(self.paths.user_config).read_bytes()
        with mock.patch.object(self.mod.sys, "stdin", io.StringIO(NEW + "\ny\nlow\n yes\n")):
            rc, out, err = self.cli("record-verified")
        self.assertEqual(rc, 2, out + err)
        self.assertIn("terminal", err)
        for confirm in ("", "y", "YES", " yes", "yes ", "no"):
            with self.subTest(confirm=confirm):
                rc, out, err = self.record(NEW, "yes", "low high", confirm)
                self.assertEqual(rc, 3, out + err)
                self.assertFalse(Path(self.paths.verified).exists())
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(Path(self.paths.user_config).read_bytes(), config)

    def test_exact_yes_records_unknown_models_and_only_entered_levels_without_routing_writes(self):
        before = self.routing_bytes()
        config = Path(self.paths.user_config).read_bytes()
        rc, out, err = self.record(NEW + ", " + USER_ONLY, "yes", "low high", "yes")
        self.assertEqual(rc, 0, out + err)
        doc = self.read_json(self.paths.verified)
        self.assertEqual(doc["models"], {
            NEW: {"reasoning_levels": ["low", "high"], "levels_verified_on": "2026-11-16"},
            USER_ONLY: {},
        })
        self.assertTrue(doc["complete_list"])
        self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), config)
        self.assertEqual(self.docs_fetches, [])
        self.assertEqual(self.fetches, [])
        ctx = self.mod.build_context(self.paths, NOW)
        self.assertIn(USER_ONLY, ctx["universe"])
        self.assertIn("NOT in your complete", self.mod._availability_text(CHEAP, ctx))
        self.assertFalse(ctx["facts"][USER_ONLY]["assessed"])
        for key, row in self.rows(ctx).items():
            self.assertEqual(row["proposed"] is not None, self.defaults[key]["reasoning_effort"] in ("low", "high"))

    def test_carried_levels_keep_original_date_and_expired_levels_are_not_silently_renewed(self):
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {"model": NEW}
        self.write_json(self.paths.settings, settings)
        for old_date, expected in (
            ("2026-10-17", {"reasoning_levels": ["low"], "levels_verified_on": "2026-10-17"}),
            ("2026-10-16", {}),
        ):
            with self.subTest(old_date=old_date):
                self.write_json(self.paths.verified, self.verified_doc({
                    NEW: {"reasoning_levels": ["low"], "levels_verified_on": old_date}}))
                rc, out, err = self.record(NEW, "no", "", "yes")
                self.assertEqual(rc, 0, out + err)
                doc = self.read_json(self.paths.verified)
                self.assertEqual(doc["verified_on"], "2026-11-16")
                self.assertEqual(doc["models"][NEW], expected)

    def test_same_date_reasoning_conflict_is_unknown_and_newer_verified_record_wins(self):
        self.config["verified_capabilities"] = {
            "verified_on": "2026-11-16", "models": {NEW: {"reasoning_levels": ["high"]}}}
        self.save_config()
        for date, expected in (("2026-11-16", None), ("2026-11-15", ["high"])):
            with self.subTest(date=date):
                self.write_json(self.paths.verified, self.verified_doc({
                    NEW: {"reasoning_levels": ["low"], "levels_verified_on": date}}))
                ctx = self.mod.build_context(self.paths, NOW)
                levels, provenance = self.mod.verified_reasoning_levels(NEW, ctx)
                self.assertEqual(levels, expected)
                if expected is None:
                    self.assertIn("disagree", provenance)

    def test_invalid_stale_and_future_records_never_authorize_live_replacements(self):
        for doc in (
            {"kind": "wrong"},
            self.verified_doc(date="2026-10-16"),
            self.verified_doc(date="2026-11-17"),
            self.verified_doc({NEW: {"reasoning_levels": ["xhigh"]}}),
        ):
            with self.subTest(doc=doc):
                self.write_json(self.paths.verified, doc)
                ctx = self.mod.build_context(self.paths, NOW)
                self.assert_no_changes(self.rows(ctx))
                self.assertFalse(ctx["availability"][2])

    def test_concurrent_edit_or_symlink_at_save_is_refused_without_clobbering(self):
        original_ask = self.mod._ask
        human = self.verified_doc({USER_ONLY: {}})

        def concurrent(prompt):
            if prompt.startswith("Type 'yes'"):
                self.write_json(self.paths.verified, human)
            return original_ask(prompt)

        with mock.patch.object(self.mod, "_ask", side_effect=concurrent):
            rc, out, err = self.record(NEW, "no", "high", "yes")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("changed while", err)
        self.assertEqual(self.read_json(self.paths.verified), human)
        Path(self.paths.verified).unlink()
        target = self.home / "human-record.json"
        self.write_json(target, human)
        Path(self.paths.verified).symlink_to(target)
        rc, out, err = self.record(NEW, "no", "high", "yes")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("symlink", err)
        self.assertEqual(self.read_json(target), human)


class TestOptionalSelectionAndEvidence(LiveRefreshCase):
    def test_premium_is_explicit_only_with_documented_relevance_and_both_price_differences(self):
        self.premium()
        before = self.routing_bytes()
        proposal_id = self.proposal()
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(doc["selected"], [])
        self.assertTrue(all(v["model"] == CHEAP for v in doc["overrides"].values()))
        n = self.numbered(proposal_id, "reviewer.stronger")
        ctx = self.mod.build_context(self.paths, NOW)
        rows = self.mod.evaluate(ctx)
        self.mod.number_alternatives(rows)
        rendered = "\n".join(self.mod.render_alternatives(ctx, rows))
        self.assertIn("official differentiator", rendered)
        self.assertIn("official per-client table", rendered)
        self.assertIn("+$2.00/1M, +20%", rendered)
        self.assertIn("+$8.00/1M, +80%", rendered)
        self.assertIn("NOT a measured, equal or better quality claim", rendered)
        self.assertNotIn("Synthetic fixture tasks", rendered)
        with mock.patch.object(self.mod, "_fetch_capability_bytes", side_effect=AssertionError("select fetched")), \
                mock.patch.object(self.mod, "refresh_pricing", side_effect=AssertionError("select fetched")):
            rc, out, err = self.cli("select", "--proposal-id", proposal_id, "--choose", str(n), now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        selected = self.read_json(self.paths.proposal)
        self.assertNotEqual(selected["proposal_id"], proposal_id)
        self.assertNotEqual(selected["seal"], doc["seal"])
        self.assertEqual(selected["created_epoch"], doc["created_epoch"])
        self.assertEqual(selected["expires_epoch"], doc["expires_epoch"])
        self.assertEqual(selected["selected"], [n])
        self.assertEqual(selected["overrides"]["reviewer.stronger"],
                         dict(self.defaults["reviewer.stronger"], model=NEW))
        self.assertIn("costs MORE", out)
        self.assertEqual(self.routing_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"], now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        state = self.read_json(self.paths.state)
        applied = state["overrides"]
        self.assertEqual({key: {field: rec[field] for field in self.mod.FIELDS}
                          for key, rec in applied.items()}, selected["overrides"])
        for rec in applied.values():
            self.assertEqual(rec["snapshot_id"], selected["snapshot_id"])
            self.assertEqual(rec["applied_at"], self.mod.now_iso(NOW + 1))
        self.assertEqual(state["history"][-1]["proposal_id"], selected["proposal_id"])
        instruction = Path(self.paths.instructions).read_text()
        self.assertNotIn("Synthetic fixture tasks", instruction)
        self.assertNotIn("docs.github.com", instruction)
        self.assertNotIn("12.00", instruction)

    def test_tampered_frozen_alternative_is_refused_by_select_without_routing_or_key_changes(self):
        self.premium()
        proposal_id = self.proposal()
        n = self.numbered(proposal_id, "tester")
        doc = self.read_json(self.paths.proposal)
        next(a for a in doc["alternatives"] if a["n"] == n)["values"]["model"] = "fixture-forged-premium"
        self.write_json(self.paths.proposal, doc)
        before = self.routing_bytes()
        key_before = Path(self.paths.proposal_key).read_bytes()
        rc, out, err = self.cli("select", "--proposal-id", proposal_id, "--choose", str(n))
        self.assertEqual(rc, 4, err)
        self.assertIn("altered", err)
        self.assertEqual(self.routing_bytes(), before)
        self.assertEqual(Path(self.paths.proposal_key).read_bytes(), key_before)

    def test_select_refuses_unsafe_key_without_repairing_it_or_writing_routing(self):
        self.premium()
        proposal_id = self.proposal()
        n = self.numbered(proposal_id, "tester")
        key_path = Path(self.paths.proposal_key)
        key_before = key_path.read_bytes()
        os.chmod(key_path, 0o644)
        before = self.routing_bytes()
        rc, out, err = self.cli("select", "--proposal-id", proposal_id, "--choose", str(n))
        self.assertEqual(rc, 4, err)
        self.assertIn("not trusted", err)
        self.assertEqual(key_path.read_bytes(), key_before)
        self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o644)
        self.assertEqual(self.routing_bytes(), before)

    def test_newness_category_price_and_excels_at_alone_do_not_offer_an_alternative(self):
        self.markdown = self.live_prices(new=12, cheap=11)
        ctx = self.context()
        rows = self.rows(ctx)
        self.assert_no_changes(rows)
        self.assertTrue(all(not r["alternatives"] for r in rows.values()))
        self.assertIn("no documented official differentiator", repr(rows["tester"]["considered"]))

    def test_optional_only_noop_proposal_decline_never_changes_baseline(self):
        self.premium(cheap=11)
        before = self.routing_bytes()
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        doc = self.read_json(self.paths.proposal)
        self.assertTrue(doc["alternatives"])
        self.assertEqual(doc["overrides"], {})
        self.assertEqual(doc["route_changes"], [])
        self.assertIn("NONE is preselected", out)
        self.assertIn("nothing changes until you confirm with an exact yes", out)
        rc, out, err = self.cli("discard", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.routing_bytes(), before)

    def test_invalid_duplicate_zero_missing_and_two_choices_for_one_route_never_write_routing(self):
        self.premium(cheap=11)
        rc, out, err = self.cli("propose", "--offline")
        self.assertEqual(rc, 3, out + err)
        doc = self.read_json(self.paths.proposal)
        same_route = [a["n"] for a in doc["alternatives"] if a["route"] == "tester"]
        self.assertEqual(len(same_route), 2)
        before = self.routing_bytes()
        frozen = Path(self.paths.proposal).read_bytes()
        for choice in ("", "0", "999", "1,1", "-1", "yes", "1; echo nope",
                       ",".join(map(str, same_route))):
            with self.subTest(choice=choice):
                rc, out, err = self.cli("select", "--proposal-id", doc["proposal_id"], "--choose", choice)
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(Path(self.paths.proposal).read_bytes(), frozen)

    def test_pins_unknown_current_price_and_unknown_candidate_price_offer_no_alternatives(self):
        self.premium()
        self.config["pins"] = {"tester": {"model": self.defaults["tester"]["model"]}}
        self.save_config()
        ctx = self.mod.build_context(self.paths, NOW)
        self.assertEqual(self.rows(ctx)["tester"]["alternatives"], [])
        self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                  if not line.startswith(("| %s |" % NEW).encode()))
        self.seed_cache()
        ctx = self.mod.build_context(self.paths, NOW)
        self.assertTrue(all(a["model"] != NEW for r in self.rows(ctx).values() for a in r["alternatives"]))
        baseline = self.defaults["coder"]["model"]
        self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                  if not line.startswith(("| %s |" % baseline).encode()))
        self.seed_cache()
        row = self.rows(self.mod.build_context(self.paths, NOW))["coder"]
        self.assertIsNone(row["current_cost"])
        self.assertIsNone(row["proposed"])
        self.assertEqual(row["alternatives"], [])

    def test_changed_verified_record_and_cache_content_identity_refuse_select_and_apply(self):
        for command, changed in (("select", "verified"), ("apply", "capability-content"), ("apply", "pricing")):
            with self.subTest(command=command, changed=changed):
                # These are independent input mutations: do not carry the
                # first case's complete-list exclusion into later proposals.
                Path(self.paths.verified).unlink(missing_ok=True)
                self.premium()
                proposal_id = self.proposal()
                before = self.routing_bytes()
                n = self.numbered(proposal_id, "tester")
                if changed == "verified":
                    self.write_json(self.paths.verified, self.verified_doc())
                elif changed == "capability-content":
                    doc = self.read_json(self.paths.capabilities)
                    doc["sources"]["model_comparison"]["content_sha256"] = "f" * 64
                    self.write_json(self.paths.capabilities, doc)
                else:
                    self.seed_cache(markdown=self.live_prices(new=13, cheap=5))
                args = ("--choose", str(n)) if command == "select" else ()
                rc, out, err = self.cli(command, "--proposal-id", proposal_id, *args)
                self.assertEqual(rc, 4, out + err)
                self.assertIn("changed", err)
                self.assertEqual(self.routing_bytes(), before)

    def test_tampered_parsed_capability_evidence_refuses_apply_even_when_route_choices_are_unchanged(self):
        self.context()
        proposal_id = self.proposal()
        before = self.routing_bytes()
        doc = self.read_json(self.paths.capabilities)
        doc["sources"]["model_comparison"]["sections"]["tasks"]["models"][NEW]["excels_at"] = "Altered evidence"
        self.write_json(self.paths.capabilities, doc)
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, "changed parsed capability evidence accepted: rc=%s %s %s" %
                         (rc, out[:140], err))
        self.assertEqual(self.routing_bytes(), before)

    def test_tampered_parsed_prices_refuse_apply_even_when_cheapest_model_is_unchanged(self):
        self.context()
        proposal_id = self.proposal()
        before = self.routing_bytes()
        path = self.pricing.official_pricing_cache_path()
        doc = self.read_json(path)
        rates = doc["models"][NEW]["tiers"]["default"]
        for field in ("input", "cached_input", "cache_write", "output"):
            rates[field] = 6
        self.write_json(path, doc)
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, "changed parsed price evidence accepted: rc=%s %s %s" %
                         (rc, out[:140], err))
        self.assertEqual(self.routing_bytes(), before)

    def test_expiring_evidence_inside_proposal_ttl_refuses_without_network(self):
        for evidence in ("supported_models", "pricing"):
            with self.subTest(evidence=evidence):
                self.seed_cache(age=DAY - 100 if evidence == "pricing" else 0)
                self.seed_docs({"supported_models": 3 * DAY - 100} if evidence == "supported_models" else {})
                rc, out, err = self.cli("propose", "--offline")
                self.assertEqual(rc, 0, out + err)
                proposal_id = self.read_json(self.paths.proposal)["proposal_id"]
                before = self.routing_bytes()
                rc, out, err = self.cli("apply", "--proposal-id", proposal_id, now=NOW + 101)
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(self.routing_bytes(), before)
                self.assertEqual(self.events, [])

    def test_future_dated_proposal_is_refused(self):
        self.context()
        proposal_id = self.proposal()
        before = self.routing_bytes()
        doc = self.read_json(self.paths.proposal)
        doc["created_epoch"] = NOW + 60
        doc["created_at"] = self.mod.now_iso(NOW + 60)
        self.write_json(self.paths.proposal, doc)
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, "future-dated proposal accepted: rc=%s %s %s" % (rc, out[:140], err))
        self.assertEqual(self.routing_bytes(), before)

    def test_altered_expiry_cannot_extend_frozen_fifteen_minute_ttl(self):
        self.context()
        proposal_id = self.proposal()
        before = self.routing_bytes()
        doc = self.read_json(self.paths.proposal)
        doc["expires_epoch"] = NOW + 3600
        self.write_json(self.paths.proposal, doc)
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id, now=NOW + 901)
        self.assertEqual(rc, 4, "proposal TTL extension accepted: rc=%s %s %s" % (rc, out[:140], err))
        self.assertEqual(self.routing_bytes(), before)

    def test_applied_proposal_replay_and_old_format_are_refused(self):
        self.context()
        proposal_id = self.proposal()
        frozen = Path(self.paths.proposal).read_bytes()
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 0, out + err)
        self.write(self.paths.proposal, frozen)
        before = self.routing_bytes()
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, out + err)
        self.assertIn("replay", err)
        self.assertEqual(self.routing_bytes(), before)
        doc = json.loads(frozen)
        doc["format"] = 1
        self.write_json(self.paths.proposal, doc)
        rc, out, err = self.cli("apply", "--proposal-id", proposal_id)
        self.assertEqual(rc, 4, out + err)
        self.assertIn("older version", err)
        self.assertEqual(self.routing_bytes(), before)


class TestProposalScopedReview(LiveRefreshCase):
    """Actual helper transactions; all model facts and transport are synthetic."""

    def setUp(self):
        super().setUp()
        self.config.pop("available_models")
        self.save_config()
        self.markdown = self.live_prices(new=5, cheap=6)

    def protected_bytes(self):
        return dict(self.routing_bytes(), **{
            str(p): Path(p).read_bytes() if Path(p).exists() else None
            for p in (self.paths.user_config, self.paths.verified, self.routing, self.catalog_path)
        })

    def machine(self, output, marker):
        return [line.split("\t")[1:] for line in output.splitlines()
                if line.startswith(marker + "\t")]

    def frozen(self, output):
        markers = self.machine(output, "PROPOSAL")
        self.assertEqual(len(markers), 1, output)
        doc = self.read_json(self.paths.proposal)
        self.assertEqual(markers, [[doc["proposal_id"]]])
        key = Path(self.paths.proposal_key).read_bytes().strip()
        body = {k: v for k, v in doc.items() if k != "seal"}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=True).encode("ascii")
        self.assertEqual(doc["seal"], hmac.new(key, canonical, hashlib.sha256).hexdigest())
        return doc

    def review_proposal(self):
        self.context()
        rc, out, err = self.cli("propose", "--offline", "--review")
        self.assertEqual(rc, 0, out + err)
        return self.frozen(out), out

    def answer(self, doc, *answers, now=NOW + 1):
        with mock.patch.object(self.mod, "refresh_pricing", side_effect=AssertionError("review fetched prices")), \
                mock.patch.object(self.mod, "_fetch_capability_bytes",
                                  side_effect=AssertionError("review fetched docs")):
            return self.cli("review", "--proposal-id", doc["proposal_id"], *answers, now=now)

    def test_first_proposal_needs_no_inventory_and_accept_all_is_one_session_only_answer(self):
        before = self.protected_bytes()
        with mock.patch.object(self.mod, "_ask", side_effect=AssertionError("asked for inventory")):
            rc, out, err = self.cli("propose", "--review")
        self.assertEqual(rc, 0, out + err)
        first = self.frozen(out)
        self.assertEqual(set(first["overrides"]), set(self.defaults))
        self.assertTrue(all(v == dict(self.defaults[k], model=NEW)
                            for k, v in first["overrides"].items()))
        self.assertEqual(self.machine(out, "CHECK"), [[NEW, ",".join(self.defaults)]])
        self.assertEqual(self.machine(out, "LEVEL"), [])
        self.assertEqual(self.machine(out, "REVIEW"), [["pending"]])
        self.assertLess(out.index("Routes (current -> proposed)"), out.index("CHECK\t"))
        self.assertNotIn("ACTION REQUIRED", out)
        self.assertNotIn("VERIFY\t", out)
        self.assertEqual(len(self.fetches), 1)
        self.assertEqual(len(self.docs_fetches), 2)
        self.assertEqual(self.protected_bytes(), before)

        rc, out, err = self.answer(first, "--available-all")
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(checked["review"], {
            "round": 1, "available": [NEW], "rejected": [], "levels": {}})
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual(checked["digests"], first["digests"])
        self.assertEqual(checked["snapshot_id"], first["snapshot_id"])
        self.assertEqual(checked["created_epoch"], first["created_epoch"])
        self.assertEqual(checked["expires_epoch"], first["expires_epoch"])
        self.assertNotEqual(checked["proposal_id"], first["proposal_id"])
        self.assertNotEqual(checked["seal"], first["seal"])
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.answer(checked, "--available-all")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("nothing", err)
        self.assertEqual(self.protected_bytes(), before)

        rc, out, err = self.cli("apply", "--proposal-id", checked["proposal_id"], now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.effective)["routes"]["tester"]["values"],
                         dict(self.defaults["tester"], model=NEW))
        for path in (self.paths.user_config, self.paths.verified, self.routing, self.catalog_path):
            self.assertEqual(self.protected_bytes()[str(path)], before[str(path)])
        self.assertEqual(len(self.fetches), 1)
        self.assertEqual(len(self.docs_fetches), 2)

    def test_reject_repropose_accept_uses_same_snapshot_and_excludes_rejected_in_every_route(self):
        before = self.protected_bytes()
        first, _ = self.review_proposal()
        rc, out, err = self.answer(first, "--unavailable", NEW.upper())
        self.assertEqual(rc, 0, out + err)
        revised = self.frozen(out)
        self.assertEqual(revised["review"]["rejected"], [NEW])
        self.assertEqual(self.machine(out, "CHECK"), [[CHEAP, ",".join(self.defaults)]])
        self.assertTrue(all(v == dict(self.defaults[k], model=CHEAP)
                            for k, v in revised["overrides"].items()))
        self.assertTrue(all(a["values"]["model"] != NEW for a in revised["alternatives"]))
        for field in ("snapshot_id", "digests", "created_epoch", "expires_epoch"):
            self.assertEqual(revised[field], first[field])
        self.assertNotEqual(revised["proposal_id"], first["proposal_id"])
        rc, out, err = self.answer(first, "--available-all")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("does not match", err)

        rc, out, err = self.answer(revised, "--available-all", now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(checked["review"]["available"], [CHEAP])
        self.assertEqual(checked["review"]["rejected"], [NEW])
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        ctx = self.mod.build_context(self.paths, NOW + 2)
        ctx["review"] = self.mod.validate_review(checked["review"])
        for key, row in self.rows(ctx).items():
            self.assertEqual(row["proposed"], dict(self.defaults[key], model=CHEAP))
            self.assertNotIn(NEW, row["tentative"])
            self.assertTrue(all(a["model"] != NEW for a in row["alternatives"]))
        self.assertEqual(self.protected_bytes(), before)
        self.assertEqual(self.events, [])

    def test_exhausting_candidates_removes_proposal_and_keeps_current_mapping(self):
        before = self.protected_bytes()
        first, _ = self.review_proposal()
        rc, out, err = self.answer(first, "--unavailable", NEW)
        self.assertEqual(rc, 0, out + err)
        second = self.frozen(out)
        rc, out, err = self.answer(second, "--unavailable", CHEAP, now=NOW + 2)
        self.assertEqual(rc, 3, out + err)
        self.assertIn("No eligible replacement remains", out)
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertEqual(self.machine(out, "PROPOSAL"), [])
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertEqual(self.protected_bytes(), before)
        self.assertEqual(self.events, [])

    def test_invalid_out_of_map_and_unasked_level_answers_never_change_proposal(self):
        self.config.pop("verified_capabilities")
        self.save_config()
        doc, _ = self.review_proposal()
        before = self.protected_bytes()
        frozen = Path(self.paths.proposal).read_bytes()
        for args in (
            (), ("--unavailable", ""), ("--unavailable", USER_ONLY),
            ("--unavailable", UNKNOWN), ("--unavailable", self.defaults["coder"]["model"]),
            ("--unavailable", NEW + ",../invalid"),
            ("--available-all", "--level", USER_ONLY + ":low=yes"),
            ("--available-all", "--level", NEW + ":max=yes"),
            ("--available-all", "--level", NEW + ":high=unknown"),
            ("--available-all", "--level", NEW + ":high=yes", "--level", NEW + ":high=no"),
            ("--unavailable", NEW, "--level", NEW + ":high=yes"),
        ):
            with self.subTest(args=args):
                rc, out, err = self.answer(doc, *args)
                self.assertEqual(rc, 2, out + err)
                self.assertEqual(Path(self.paths.proposal).read_bytes(), frozen)
                self.assertEqual(self.protected_bytes(), before)

    def test_availability_does_not_attest_levels_and_exact_yes_no_never_downgrades(self):
        self.config.pop("verified_capabilities")
        self.save_config()
        before = self.protected_bytes()
        doc, out = self.review_proposal()
        efforts = {v["reasoning_effort"] for v in self.defaults.values()}
        self.assertEqual({tuple(row) for row in self.machine(out, "LEVEL")},
                         {(NEW, effort) for effort in efforts})
        rc, out, err = self.answer(doc, "--available-all")
        self.assertEqual(rc, 0, out + err)
        available = self.frozen(out)
        self.assertEqual(available["review"]["levels"], {})
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual({tuple(row) for row in self.machine(out, "LEVEL")},
                         {(NEW, effort) for effort in efforts})
        answers = []
        for effort in sorted(efforts):
            answers += ["--level", "%s:%s=%s" % (NEW, effort, "no" if effort == "high" else "yes")]
        rc, out, err = self.answer(available, *answers, now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        revised = self.frozen(out)
        high_routes = {k for k, v in self.defaults.items() if v["reasoning_effort"] == "high"}
        for key, values in revised["overrides"].items():
            self.assertEqual(values["reasoning_effort"], self.defaults[key]["reasoning_effort"])
            self.assertEqual(values["context_tier"], self.defaults[key]["context_tier"])
            self.assertEqual(values["model"], CHEAP if key in high_routes else NEW)
        self.assertEqual(self.machine(out, "CHECK"), [[CHEAP, ",".join(
            k for k in self.defaults if k in high_routes)]])
        self.assertEqual(self.machine(out, "LEVEL"), [[CHEAP, "high"]])
        rc, out, err = self.answer(revised, "--available-all", "--level", CHEAP + ":high=yes", now=NOW + 3)
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertFalse(checked["review"]["levels"][NEW]["high"])
        self.assertEqual(self.protected_bytes(), before)

    def test_unknown_level_keeps_apply_tentative_and_no_for_every_level_exhausts_candidates(self):
        self.config.pop("verified_capabilities")
        self.save_config()
        before = self.protected_bytes()
        first, _ = self.review_proposal()
        rc, out, err = self.answer(first, "--available-all")
        self.assertEqual(rc, 0, out + err)
        unknown = self.frozen(out)
        rc, out, err = self.cli("apply", "--proposal-id", unknown["proposal_id"], now=NOW + 1)
        self.assertEqual(rc, 4, out + err)
        self.assertIn("tentative", err)
        self.assertEqual(self.protected_bytes(), before)
        first, _ = self.review_proposal()
        efforts = sorted({v["reasoning_effort"] for v in self.defaults.values()})
        for mid in (NEW, CHEAP):
            args = ["--available-all"]
            for effort in efforts:
                args += ["--level", "%s:%s=no" % (mid, effort)]
            rc, out, err = self.answer(first, *args)
            if mid == NEW:
                self.assertEqual(rc, 0, out + err)
                first = self.frozen(out)
            else:
                self.assertEqual(rc, 3, out + err)
                self.assertNotIn("PROPOSAL\t", out)
        self.assertEqual(self.protected_bytes(), before)

    def test_pending_availability_cannot_apply_or_answer_a_plain_proposal(self):
        before = self.protected_bytes()
        doc, _ = self.review_proposal()
        rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 4, out + err)
        self.assertIn("tentative", err)
        self.assertEqual(self.protected_bytes(), before)
        self.config["available_models"] = {"verified_on": "2026-11-16", "models": list(self.ids)}
        self.save_config()
        plain = self.proposal()
        frozen = Path(self.paths.proposal).read_bytes()
        rc, out, err = self.cli("review", "--proposal-id", plain, "--available-all")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("without --review", err)
        self.assertEqual(Path(self.paths.proposal).read_bytes(), frozen)

    def test_selected_premiums_are_reviewed_and_carried_by_route_values_not_old_numbers(self):
        self.premium(cheap=11)
        before = self.protected_bytes()
        rc, out, err = self.cli("propose", "--offline", "--review")
        self.assertEqual(rc, 3, out + err)
        first = self.frozen(out)
        self.assertEqual(first["overrides"], {})
        self.assertEqual(first["selected"], [])
        self.assertEqual(self.machine(out, "CHECK"), [], "unselected alternatives must not ask questions")
        keep_n = self.numbered(first["proposal_id"], "tester", NEW)
        drop_n = self.numbered(first["proposal_id"], "coder", CHEAP)
        rc, out, err = self.cli("select", "--proposal-id", first["proposal_id"],
                                "--choose", "%s,%s" % (keep_n, drop_n), now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        selected = self.frozen(out)
        self.assertEqual({row[0] for row in self.machine(out, "CHECK")}, {NEW, CHEAP})
        self.assertEqual(self.machine(out, "REVIEW"), [["pending"]])
        self.assertIn("costs MORE", out)
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.answer(selected, "--unavailable", CHEAP, now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(checked["overrides"], {"tester": dict(self.defaults["tester"], model=NEW)})
        kept = [a for a in checked["alternatives"] if a["n"] in checked["selected"]]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["route"], "tester")
        self.assertEqual(kept[0]["values"], dict(self.defaults["tester"], model=NEW))
        self.assertNotEqual(kept[0]["n"], keep_n, "the renumbered table must not reuse stale selections")
        self.assertTrue(all(a["values"]["model"] != CHEAP for a in checked["alternatives"]))
        self.assertIn("Dropped:", out)
        self.assertEqual(self.machine(out, "SELECTED"), [["1"]])
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        for field in ("snapshot_id", "digests", "created_epoch", "expires_epoch"):
            self.assertEqual(checked[field], first[field])
        self.assertEqual(self.protected_bytes(), before)

    def test_changed_inputs_tampering_and_expiry_refuse_review_and_checked_apply(self):
        original = self.protected_bytes()
        for command in ("review", "apply"):
            for changed in ("settings", "user_config", "routing", "catalog", "verified",
                            "pricing", "capabilities", "review-seal", "expired"):
                with self.subTest(command=command, changed=changed):
                    for path, raw in original.items():
                        if raw is None:
                            Path(path).unlink(missing_ok=True)
                        else:
                            self.write(path, raw)
                    doc, _ = self.review_proposal()
                    if command == "apply":
                        rc, out, err = self.answer(doc, "--available-all")
                        self.assertEqual(rc, 0, out + err)
                        doc = self.frozen(out)
                    if changed == "settings":
                        data = copy.deepcopy(self.initial_settings)
                        data["theme"] = "edited-after-proposal"
                        self.write_json(self.paths.settings, data)
                    elif changed == "user_config":
                        data = copy.deepcopy(self.config)
                        data["pins"] = {"tester": {"model": USER_ONLY}}
                        self.write_json(self.paths.user_config, data)
                    elif changed == "routing":
                        self.write(self.routing, Path(self.routing).read_bytes() + b"\n# changed\n")
                    elif changed == "catalog":
                        data = copy.deepcopy(self.catalog)
                        data["models"][CHEAP]["display_name"] = "Changed fixture display name"
                        self.write_json(self.catalog_path, data)
                    elif changed == "verified":
                        self.write_json(self.paths.verified, self.verified_doc())
                    elif changed == "pricing":
                        data = self.read_json(self.pricing.official_pricing_cache_path())
                        data["models"][NEW]["tiers"]["default"]["input"] = 6
                        self.write_json(self.pricing.official_pricing_cache_path(), data)
                    elif changed == "capabilities":
                        data = self.read_json(self.paths.capabilities)
                        data["sources"]["model_comparison"]["sections"]["tasks"]["models"][NEW]["excels_at"] = "edited"
                        self.write_json(self.paths.capabilities, data)
                    elif changed == "review-seal":
                        data = copy.deepcopy(doc)
                        data["review"]["levels"][NEW] = {"max": True}
                        self.write_json(self.paths.proposal, data)
                    before = self.protected_bytes()
                    args = ("--available-all",) if command == "review" else ()
                    now = NOW + 901 if changed == "expired" else NOW + 2
                    with mock.patch.object(self.mod, "refresh_pricing", side_effect=AssertionError("fetched")), \
                            mock.patch.object(self.mod, "_fetch_capability_bytes",
                                              side_effect=AssertionError("fetched")):
                        rc, out, err = self.cli(command, "--proposal-id", doc["proposal_id"], *args, now=now)
                    self.assertEqual(rc, 4, out + err)
                    self.assertIn("expired" if changed == "expired" else
                                  "altered" if changed == "review-seal" else "changed", err)
                    self.assertEqual(self.protected_bytes(), before)

    def test_evidence_expiring_within_original_ttl_refuses_review_without_refetch(self):
        before = self.protected_bytes()
        for evidence in ("pricing", "supported_models"):
            with self.subTest(evidence=evidence):
                self.seed_cache(age=DAY - 100 if evidence == "pricing" else 0)
                self.seed_docs({"supported_models": 3 * DAY - 100} if evidence == "supported_models" else {})
                rc, out, err = self.cli("propose", "--offline", "--review")
                self.assertEqual(rc, 0, out + err)
                doc = self.frozen(out)
                rc, out, err = self.answer(doc, "--available-all", now=NOW + 101)
                self.assertEqual(rc, 4, out + err)
                self.assertIn("changed", err)
                self.assertEqual(self.protected_bytes(), before)
                self.assertEqual(self.events, [])

    def test_review_preserves_native_pins_config_pins_and_unknown_price_fallback(self):
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {"model": "native-choice", "effortLevel": "inherit"}
        self.write_json(self.paths.settings, settings)
        self.config["pins"] = {"reviewer.stronger": {"reasoning_effort": "max"}}
        self.save_config()
        task_model = self.defaults["task"]["model"]
        self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                  if not line.startswith(("| %s |" % task_model).encode()))
        before = self.protected_bytes()
        doc, out = self.review_proposal()
        self.assertNotIn("coder", doc["overrides"])
        self.assertNotIn("reviewer.stronger", doc["overrides"])
        self.assertNotIn("task", doc["overrides"])
        self.assertIn("native-choice", out)
        self.assertIn("not in the current official pricing", out)
        rc, out, err = self.answer(doc, "--available-all")
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", checked["proposal_id"], now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        after = self.read_json(self.paths.settings)["subagents"]["agents"]
        self.assertEqual(after["coder"], settings["subagents"]["agents"]["coder"])
        self.assertNotIn("task", after)
        self.assertEqual(Path(self.paths.user_config).read_bytes(), before[self.paths.user_config])
        rc, out, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, out + err)
        routes = self.live_routes(out)
        self.assertEqual(routes["coder"]["model"], "OMIT")
        self.assertEqual(routes["task"], self.defaults["task"])
        self.assertEqual(routes["reviewer.stronger"]["reasoning_effort"], "max")


BENCHMARK_HELPER = ROOT / "bin" / "copilot_model_benchmarks.py"
SONNET = "claude-sonnet-5.5"
TERRA = "gpt-6.1-terra"
OPUS = "claude-opus-5.5"
BOARD_PAGE = "https://www.benchleader.com/benchmarks/aa_frontiercode_20"
TERMINAL_BOARD_PAGE = "https://www.benchleader.com/benchmarks/aa_terminalbench_41"
APPROVED_BENCHMARK_URLS = (
    "https://www.benchleader.com/compare/claude-sonnet-5-5-vs-gpt-6-1-terra.md",
    "https://www.benchleader.com/compare/gpt-6-1-sol-vs-gpt-6-2-sol.md",
    "https://benchlm.ai/compare/claude-sonnet-5-5-vs-gpt-6-1-terra",
    "https://benchlm.ai/compare/gpt-6-1-sol-vs-gpt-6-2-sol",
    BOARD_PAGE + ".md",
    TERMINAL_BOARD_PAGE + ".md",
)
BOARD_MODELS = {
    SOL: ("GPT-6.1 Sol", "gpt-6-1-sol", "OpenAI"),
    NEW: ("GPT-6.2 Sol", "gpt-6-2-sol", "OpenAI"),
    SONNET: ("Claude Sonnet 5.5", "claude-sonnet-5-5", "Anthropic"),
    TERRA: ("GPT-6.1 Terra", "gpt-6-1-terra", "OpenAI"),
    OPUS: ("Claude Opus 5.5", "claude-opus-5-5", "Anthropic"),
}


def comparison_fixture(pair, values=None, efforts=("max", "max"), updated=True,
                       reverse=False):
    """Entirely synthetic provider layouts; not copied public/source data."""
    names = [n for _mid, n in pair["models"]]
    if pair["provider"] == "benchleader":
        metrics = values or (
            ("Terminal-Bench", "Terminal-Bench", "70%", "80%"),
            ("Coding score", "BenchLeader", "72", "82"),
            ("Agents & tools score", "BenchLeader", "90", "60"),
        )
        columns = ["%s%s" % (n, " (%s)" % e if e else "")
                   for n, e in zip(names, efforts)]
        if reverse:
            columns.reverse()
        lines = ["---", "url: " + pair["page"], "---",
                 "# %s vs %s" % tuple(names)]
        if updated:
            lines.append("Updated 16 November 2026")
        lines += ["## Every benchmark", "| Metric | Publisher | %s | %s |" % tuple(columns),
                  "|---|---|---|---|"]
        for label, publisher, a, b in metrics:
            if reverse:
                a, b = b, a
            lines.append("| %s | %s | %s | %s |" % (label, publisher, a, b))
    else:
        metrics = values or (("Terminal-Bench 4.0", "86%", "70%"),)
        columns = list(reversed(names)) if reverse else names
        lines = ["# %s vs %s" % tuple(names), "- Canonical page: " + pair["page"]]
        if updated:
            lines.append("- Last updated: November 16, 2026")
        lines += ["## Category Breakdown", "### Coding",
                  "- %s public-lane score: 90 (Supported: synthetic fixture)" % names[0],
                  "- %s public-lane score: 60 (Supported: synthetic fixture)" % names[1],
                  "| Benchmark | %s | %s | Winner |" % tuple(columns),
                  "|---|---|---|---|"]
        for label, a, b in metrics:
            if reverse:
                a, b = b, a
            lines.append("| %s | %s | %s | irrelevant remote winner |" % (label, a, b))
    return ("\n".join(lines) + "\n").encode()


def board_fixture(rows=None, terminal=False):
    """Synthetic scores/dates in the reviewed FrontierCode Markdown shape."""
    if rows is None:
        rows = ((SOL, "medium", "71%", "2026-10-19"), (NEW, "medium", "82%", "2026-11-05"),
                (SOL, "xhigh", "74%", "2026-10-20"), (NEW, "xhigh", "84%", "2026-11-06"),
                (SONNET, "high", "68%", "2026-10-21"), (TERRA, "high", "79%", "2026-11-07"))
    page = TERMINAL_BOARD_PAGE if terminal else BOARD_PAGE
    title = "Terminal-Bench 4.1" if terminal else "FrontierCode 2.0"
    evaluator = "terminalbench-4-1" if terminal else "frontiercode-2-0"
    lines = ["---", "url: " + page, "---", "# %s (AA) leaderboard" % title,
             "**Published by**: [Artificial Analysis](https://artificialanalysis.ai/evaluations/%s)" % evaluator,
             "**Data as of**: 16 November 2026",
             "| # | Model | Score | Index | Published |", "|---|---|---|---|---|"]
    for i, (model, effort, value, published) in enumerate(rows, 1):
        name, slug, developer = BOARD_MODELS.get(model, ("Unreviewed Model", "unreviewed-model", "Unknown"))
        link = "https://www.benchleader.com/models/%s#%s" % (slug, effort)
        lines.append("| %d | [%s](%s) [%s](%s) %s | %s | 0 | %s |" %
                     (i, name, link, "no reasoning" if effort == "none" else effort, link,
                      developer, value, published))
    return ("\n".join(lines) + "\n").encode()


class TestHistoricalAgentCosts(RefreshCase):
    def report(self, name, data):
        path = Path(self.pricing.TASKS_DIR) / (name + ".json")
        self.write_json(path, data)
        return path

    def test_attributed_legacy_unpriced_and_invalid_reports_are_read_only(self):
        report = {"totals": {"call_count": 5}, "attribution": {
            "schema_version": 2, "legacy": {"call_count": 1},
            "unknown": {"unknown": {"call_count": 1}}, "observed_invocations": {},
            "attributed": {
                "senior-coder": {"usage": {"call_count": 2}, "official_cost": {
                    "priced_calls": 1, "unpriced_calls": 1, "usd": 3.25}},
                "coder": {"usage": {"call_count": 1}, "official_cost": {
                    "priced_calls": 0, "unpriced_calls": 1, "usd": 0}},
            }}}
        path = self.report("private-task", report)
        self.report("old", {"totals": {"call_count": 2}})
        self.report("v1", {"totals": {"call_count": 1}, "attribution": {
            "schema_version": 1, "legacy": {"call_count": 1}, "unknown": {},
            "observed_invocations": {}}})
        self.report("malformed", {"totals": {"call_count": 1}, "attribution": []})
        bad_cost = copy.deepcopy(report)
        bad_cost["attribution"]["attributed"]["coder"]["official_cost"]["usd"] = 9
        self.report("bad-cost", bad_cost)
        bad_v1 = copy.deepcopy(report)
        bad_v1["attribution"]["schema_version"] = 1
        self.report("bad-v1", bad_v1)
        before = path.read_bytes()
        history = self.mod.historical_agent_costs(self.pricing)
        self.assertEqual((history["files"], history["skipped"], history["attributed"], history["calls"]),
                         (3, 3, 3, 8))
        text = "\n".join(self.mod.render_historical_agent_costs(self.pricing))
        for expected in ("3/8", "senior-coder", "$3.2500", "1 priced / 1 unpriced",
                         "coder: no priced calls", "not deduplicated", "does not predict"):
            self.assertIn(expected, text)
        self.assertNotIn("private-task", text)
        self.assertEqual(path.read_bytes(), before)

    def test_invalid_or_unbounded_files_do_not_break_draft(self):
        root = Path(self.pricing.TASKS_DIR)
        root.mkdir(parents=True)
        self.write(root / "broken.json", "{bad")
        self.write(root / "huge-number.json", '{"totals":{"call_count":' + "9" * 400 + '}}')
        (root / "link.json").symlink_to(root / "broken.json")
        with (root / "large.json").open("wb") as stream:
            stream.truncate(32_000_001)
        history = self.mod.historical_agent_costs(self.pricing)
        self.assertEqual((history["files"], history["skipped"]), (0, 4))

    def test_directory_scan_stops_after_first_1001_entries(self):
        @contextlib.contextmanager
        def fake_scandir(_root):
            def entries():
                for _ in range(1001):
                    entry = mock.Mock()
                    entry.name = "ignore.txt"
                    yield entry
                raise AssertionError("directory scan exceeded its cap")
            yield entries()

        with mock.patch.object(self.mod.os, "scandir", fake_scandir):
            history = self.mod.historical_agent_costs(self.pricing)
            text = "\n".join(self.mod.render_historical_agent_costs(self.pricing))
        self.assertTrue(history["truncated"])
        self.assertIn("additional entries were not counted", text)

    def test_cumulative_read_budget_skips_later_reports(self):
        root = Path(self.pricing.TASKS_DIR)
        root.mkdir(parents=True)
        for i in range(8):
            with (root / ("%d.json" % i)).open("wb") as stream:
                stream.truncate(32_000_000)
        self.write(root / "8.json", "0")
        real_fdopen = os.fdopen
        reads = []

        @contextlib.contextmanager
        def tracked_fdopen(fd, mode):
            with real_fdopen(fd, mode) as stream:
                wrapped = mock.Mock(wraps=stream)
                reads.append(wrapped.read)
                yield wrapped

        with mock.patch.object(self.mod.os, "fdopen", tracked_fdopen), \
                mock.patch.object(self.mod, "parse_json_bytes", wraps=self.mod.parse_json_bytes) as parse:
            history = self.mod.historical_agent_costs(self.pricing)
        self.assertEqual(parse.call_count, 8)
        self.assertEqual(len(reads), 9)
        self.assertTrue(all(read.called for read in reads[:8]))
        self.assertFalse(reads[8].called)
        self.assertEqual((history["files"], history["skipped"]), (0, 9))

    def test_bad_rows_do_not_partially_aggregate_and_unknown_agent_is_private(self):
        def attributed(agent, calls, priced, unpriced, usd):
            return {agent: {"usage": {"call_count": calls}, "official_cost": {
                "priced_calls": priced, "unpriced_calls": unpriced, "usd": usd}}}

        def task(entries, total):
            return {"totals": {"call_count": total}, "attribution": {
                "schema_version": 2, "legacy": {}, "unknown": {}, "observed_invocations": {},
                "attributed": entries}}

        self.report("valid", task(attributed("private-agent-name", 1, 1, 0, 2.5), 1))
        good = attributed("coder", 1, 1, 0, 1)
        for index, bad in enumerate((
                attributed("tester", 1, 1, 0, -1),
                attributed("tester", 1, 2, 0, 1),
                attributed("tester", 1, 1, 0, float("inf")),
                attributed("tester", True, 1, 0, 1))):
            self.report("bad-%d" % index, task(dict(good, **bad), 2))
        self.report("unreconciled", task(good, 3))
        history = self.mod.historical_agent_costs(self.pricing)
        self.assertEqual((history["files"], history["skipped"], history["calls"]), (1, 5, 1))
        self.assertNotIn("coder", history["agents"])
        text = "\n".join(self.mod.render_historical_agent_costs(self.pricing))
        self.assertIn("other / main session: $2.5000", text)
        self.assertNotIn("private-agent-name", text)


class TestPublicBenchmarkEvidence(unittest.TestCase):
    """Offline parsing, cache, comparison and bounded transport contracts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="benchmark-fixture-")
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "state" / "benchmark-evidence.json"
        self.b = load_module("benchmark_fixture_test", BENCHMARK_HELPER)
        self.clock = mock.patch.object(self.b.time, "monotonic", return_value=100.0)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        for target in ("socket.getaddrinfo", "socket.create_connection",
                       "socket.socket.connect", "socket.socket.connect_ex"):
            patch = mock.patch(target, side_effect=AssertionError("live network forbidden"))
            patch.start()
            self.addCleanup(patch.stop)
        self.calls = []

    def fetch(self, url, timeout, max_bytes, deadline):
        self.calls.append((url, timeout, max_bytes, deadline))
        if url == BOARD_PAGE + ".md":
            return board_fixture()
        if url == TERMINAL_BOARD_PAGE + ".md":
            return board_fixture(((OPUS, "high", "56%", "2026-10-19"),), terminal=True)
        pair = next(p for p in self.b.PAIRS if p["url"] == url)
        return comparison_fixture(pair)

    def refreshed(self, now=NOW, fetcher=None):
        return self.b.refresh(str(self.cache), now, True, fetcher=fetcher or self.fetch)

    def compared(self, ctx, effort="max", route="coder"):
        return self.b.comparison(ctx, SOL, NEW, effort, effort, route)

    def test_fixed_registry_and_exact_public_urls_only(self):
        self.assertEqual(len(self.b.PAIRS), 4)
        self.assertEqual({p["provider"] for p in self.b.PAIRS}, {"benchleader", "benchlm"})
        self.assertEqual({frozenset(m for m, _ in p["models"]) for p in self.b.PAIRS},
                         {frozenset(("claude-sonnet-5.5", "gpt-6.1-terra")),
                          frozenset(("gpt-6.1-sol", NEW))})
        self.assertEqual(self.b.ALLOWED_URLS, set(APPROVED_BENCHMARK_URLS))
        for p in self.b.SOURCES:
            self.assertTrue(p["url"].startswith("https://"))
            self.assertNotRegex(p["url"], r"[@?#]")

    def test_opus_frontier_comparison_and_terminal_context_never_votes(self):
        coding = board_fixture(((OPUS, "high", "36%", "2026-10-19"),
                                (NEW, "high", "40%", "2026-11-05")))
        terminal = board_fixture(((OPUS, "high", "56%", "2026-10-19"),
                                  (NEW, "high", "58%", "2026-11-05")), terminal=True)
        pages = {BOARD_PAGE + ".md": coding, TERMINAL_BOARD_PAGE + ".md": terminal}
        ctx = self.refreshed(fetcher=lambda url, *args: pages.get(url, b"unavailable"))
        for route in ("senior-coder", "intermediate-coder", "task"):
            result = self.b.comparison(ctx, OPUS, NEW, "high", "high", route)
            entries = {e["pair_id"]: e for e in result["fresh"]}
            frontier = entries[self.b.BOARDS[0]["id"]]["metrics"][0]
            terminal_metric = entries[self.b.BOARDS[1]["id"]]["metrics"][0]
            self.assertEqual((frontier["current"], frontier["candidate"]), (36.0, 40.0))
            self.assertEqual(frontier["counted"], route != "task")
            self.assertEqual((terminal_metric["current"], terminal_metric["candidate"]), (56.0, 58.0))
            self.assertFalse(terminal_metric["counted"])
            self.assertIn("context only", terminal_metric["not_counted"])
        mismatched = self.b.comparison(ctx, OPUS, NEW, "medium", "high", "senior-coder")
        self.assertFalse(mismatched["counted"])

    def test_fetch_all_fresh_attributable_values_no_average_or_winner(self):
        ctx = self.refreshed()
        self.assertEqual(self.calls, [(p["url"], 8, 1_000_000, 120.0) for p in self.b.SOURCES])
        self.assertTrue(all(s["status"] == "fresh" for s in ctx["pairs"].values()))
        comp = self.compared(ctx)
        self.assertFalse(comp["supports"], "fresh comparison pages have no per-result dates")
        self.assertTrue(comp["mixed"])
        self.assertTrue(comp["providers_disagree"])
        self.assertEqual({e["provider"] for e in comp["fresh"]}, {"BenchLeader", "BenchLM"})
        entry = next(e for e in comp["fresh"] if e["provider"] == "BenchLeader")
        metric = next(m for m in entry["metrics"] if m["key"] == "terminal_bench")
        self.assertEqual((metric["current"], metric["candidate"], metric["publisher"], metric["unit"]),
                         (70.0, 80.0, "Terminal-Bench", "%"))
        self.assertEqual(entry["updated_on"], "2026-11-16")
        self.assertEqual(entry["fetched_at"], self.b._now_iso(NOW))
        self.assertEqual(entry["efforts"], {"gpt-6.1-sol": "max", NEW: "max"})
        other = next(e for e in comp["fresh"] if e["provider"] == "BenchLM")
        self.assertEqual(other["efforts"], {"gpt-6.1-sol": None, NEW: None})
        self.assertFalse({"average", "overall_winner", "recommendation"} & comp.keys())
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertNotIn("irrelevant remote winner", self.cache.read_text())
        self.assertNotIn("synthetic fixture", self.cache.read_text())
        self.assertEqual(self.b.comparison(ctx, CHEAP, NEW)["fresh"], [])

    def test_reverse_columns_preserve_exact_model_identity(self):
        for pair in self.b.PAIRS:
            with self.subTest(provider=pair["provider"], pair=pair["id"]):
                normal = self.b.parse_page(pair, comparison_fixture(pair))
                reverse = self.b.parse_page(pair, comparison_fixture(pair, reverse=True))
                self.assertEqual(normal, reverse)

    def test_cache_reuse_five_minutes_freshness_and_future_are_exact(self):
        self.refreshed()
        self.calls.clear()
        self.refreshed(now=NOW + 299)
        self.assertEqual(self.calls, [])
        self.refreshed(now=NOW + 300)
        self.assertEqual(len(self.calls), len(self.b.SOURCES))
        cache, warning = self.b.read_cache(str(self.cache))
        self.assertIsNone(warning)
        for age, state in ((0, "fresh"), (86400, "fresh"),
                           (86401, "stale"), (-1, "future")):
            with self.subTest(age=age):
                ctx = self.b.context(cache, NOW + 300 + age)
                self.assertEqual({s["status"] for s in (*ctx["pairs"].values(), *ctx["boards"].values())},
                                 {state})
                self.assertEqual(self.compared(ctx, "medium")["supports"], state == "fresh")

    def test_partial_error_retains_copy_and_sanitizes_error_without_poisoning_other_sources(self):
        old = self.refreshed()
        pid = self.b.PAIRS[0]["id"]

        def partial(url, *args):
            if url == self.b.PAIRS[0]["url"]:
                raise OSError("\x1b]8;;https://evil.invalid\x07bad\x1b[31m\n\u202eerror")
            return self.fetch(url, *args)

        ctx = self.refreshed(now=NOW + 300, fetcher=partial)
        self.assertEqual(ctx["pairs"][pid]["record"], old["pairs"][pid]["record"])
        self.assertIn("REFRESH FAILED", ctx["pairs"][pid]["note"])
        self.assertNotRegex(ctx["pairs"][pid]["note"], r"[\x00-\x1f\u202a-\u202e]")
        self.assertTrue(all(s["status"] == "fresh" for s in ctx["pairs"].values()))
        stale = self.refreshed(now=NOW + DAY + 1,
                               fetcher=lambda *a: (_ for _ in ()).throw(OSError("unavailable")))
        self.assertEqual(stale["pairs"][pid]["status"], "stale")
        self.assertIsNotNone(stale["pairs"][pid]["record"])

    def test_missing_and_malformed_bodies_are_nonfatal_unknown(self):
        for raw in (b"not a comparison", b"\xff", None, "not bytes", b"x" * 1_000_001):
            with self.subTest(raw_type=type(raw).__name__):
                self.cache.unlink(missing_ok=True)
                ctx = self.refreshed(fetcher=lambda *args: raw)
                self.assertEqual({s["status"] for s in ctx["pairs"].values()}, {"missing"})
                self.assertFalse(self.compared(ctx)["supports"])
                self.assertTrue(all(s["last_error"] for s in ctx["pairs"].values()))

    def test_shared_budget_skips_remaining_requests_after_deadline(self):
        with mock.patch.object(self.b.time, "monotonic",
                               side_effect=[100, 100] + [121] * (len(self.b.SOURCES) - 1)):
            ctx = self.refreshed()
        self.assertEqual(len(self.calls), 1)
        skipped = [s for s in (*ctx["pairs"].values(), *ctx["boards"].values()) if s["status"] == "missing"]
        self.assertEqual(len(skipped), len(self.b.SOURCES) - 1)
        self.assertTrue(all("deadline" in s["last_error"] for s in skipped))

    def test_cache_only_and_kill_switches_do_not_fetch_or_write(self):
        self.refreshed()
        before = self.cache.read_bytes(), self.cache.stat().st_mtime_ns
        ctx = self.b.refresh(str(self.cache), NOW + DAY + 1, False, "offline",
                             fetcher=mock.Mock(side_effect=AssertionError("offline fetch")))
        self.assertEqual(before, (self.cache.read_bytes(), self.cache.stat().st_mtime_ns))
        self.assertFalse(self.compared(ctx)["supports"])
        self.assertIn("offline", self.b.fetch_disabled_reason(offline=True))
        for value in ("0", "off", "false", "no"):
            with mock.patch.dict(os.environ, {self.b.FETCH_ENV: value}):
                self.assertIn("disabled", self.b.fetch_disabled_reason())
        with mock.patch.dict(os.environ, {self.b.FETCH_ENV: "1"}):
            self.assertIsNone(self.b.fetch_disabled_reason())
            self.assertEqual(self.b.fetch_disabled_reason(extra_disabled="fixture"), "fixture")

    def test_all_sources_unavailable_does_not_claim_quality_or_support(self):
        ctx = self.refreshed(fetcher=lambda *a: (_ for _ in ()).throw(TimeoutError("timeout")))
        self.assertFalse(self.compared(ctx)["supports"])
        self.assertEqual(self.compared(self.b.unavailable_context("missing module"))["fresh"], [])
        self.assertEqual({s["status"] for s in ctx["pairs"].values()}, {"missing"})

    def test_title_canonical_headers_and_layout_mismatch_refuse(self):
        for pair in self.b.PAIRS:
            good = comparison_fixture(pair)
            mutations = (good.replace(pair["page"].encode(), b"https://wrong.invalid/pair"),
                         good.replace(pair["models"][0][1].encode(), b"Another model", 1),
                         good.replace(b"Every benchmark", b"Another section")
                         if pair["provider"] == "benchleader" else
                         good.replace(b"Category Breakdown", b"Another section"),
                         good.replace(b"Metric | Publisher", b"Metric | Not publisher")
                         if pair["provider"] == "benchleader" else
                         good.replace(b"| Winner |", b"| Not winner |"))
            for i, raw in enumerate(mutations):
                with self.subTest(pair=pair["id"], mutation=i):
                    with self.assertRaises(self.b.BenchmarkError):
                        self.b.parse_page(pair, raw)

    def test_unknown_zero_invalid_units_ranges_and_missing_are_not_invented(self):
        pair = self.b.PAIRS[1]
        for raw, expected in (("0%", 0.0), ("100%", 100.0), ("n/a", None), ("—", None),
                              ("coming soon", None), ("101%", None), ("-1%", None),
                              ("80", None), ("NaN%", None), ("inf%", None),
                              ("80% estimated", None), ("1e2%", None)):
            with self.subTest(value=raw):
                parsed = self.b.parse_page(pair, comparison_fixture(pair, values=(
                    ("Terminal-Bench", "Terminal-Bench", raw, "80%"),)))
                metric = parsed["metrics"]["terminal_bench"]
                self.assertEqual(metric["values"]["gpt-6.1-sol"]["value"], expected)
        parsed = self.b.parse_page(pair, comparison_fixture(pair, updated=False))
        self.assertIsNone(parsed["updated_on"])

    def test_duplicate_conflicting_and_other_effort_rows_never_support(self):
        pair = self.b.PAIRS[1]
        for values in (
                (("Terminal-Bench", "Terminal-Bench", "70%", "80%"),
                 ("Terminal-Bench", "Terminal-Bench", "70%", "80%"),
                 ("Coding score", "BenchLeader", "50", "40")),
                (("Terminal-Bench", "Terminal-Bench", "70%", "80%"),
                 ("Terminal-Bench", "Terminal-Bench", "90%", "99%"),
                 ("Coding score", "BenchLeader", "50", "40")),
                (("Terminal-Bench", "Terminal-Bench", "70%", "80%†"),)):
            with self.subTest(values=values):
                self.cache.unlink(missing_ok=True)
                ctx = self.refreshed(fetcher=lambda url, *a: comparison_fixture(pair, values=values)
                                     if url == pair["url"] else b"unsupported layout")
                comp = self.compared(ctx)
                self.assertFalse(comp["supports"])
                if len(values) > 1:
                    m = ctx["pairs"][pair["id"]]["record"]["metrics"]["terminal_bench"]
                    self.assertTrue(m["conflict"])
                    self.assertTrue(all(v["value"] is None for v in m["values"].values()))
                else:
                    self.assertEqual(comp["fresh"][0]["metrics"][0]["why_not"],
                                     "measured at another effort setting")

    def test_benchlm_estimated_composite_is_reference_not_support(self):
        pair = self.b.PAIRS[3]
        raw = comparison_fixture(pair, values=(("Terminal-Bench 4.0", "90%", "80%"),))
        raw = raw.replace(b"90 (Supported", b"30 (Estimated")
        ctx = self.refreshed(fetcher=lambda url, *a: raw if url == pair["url"] else b"unsupported")
        comp = self.compared(ctx)
        self.assertFalse(comp["supports"])
        metric = next(m for m in comp["fresh"][0]["metrics"] if m["kind"] == "composite")
        self.assertFalse(metric["comparable"])
        self.assertIn("estimated", metric["why_not"])

    def test_board_identity_header_and_publisher_must_match(self):
        board = self.b.BOARDS[0]
        raw = board_fixture()
        for old, new in ((board["page"].encode(), b"https://wrong.invalid/board"),
                         (b"2.0 (AA) leaderboard", b"2.1 (AA) leaderboard"),
                         (b"Score | Index", b"Rating | Index"),
                         (b"[Artificial Analysis]", b"[Different Publisher]"),
                         (b"artificialanalysis.ai/evaluations", b"wrong.invalid/evaluations")):
            with self.subTest(field=old), self.assertRaises(self.b.BenchmarkError):
                self.b.parse_board(board, raw.replace(old, new))

    def test_board_rejects_bad_rows_without_losing_other_exact_levels(self):
        board = self.b.BOARDS[0]
        first = (SOL, "medium", "0%", "2026-10-19")
        second = (NEW, "medium", "100%", "2026-11-05")
        duplicate = (NEW, "xhigh", "93%", "2026-11-06")
        raw = board_fixture((first, second, duplicate, duplicate, (SOL, "high", "101%", "2026-11-01"),
                             (SOL, "low", "70", "2026-11-01"), (NEW, "none", "61%", "2026-02-31"),
                             ("unreviewed-model", "medium", "100%", "2026-11-05")))
        parsed = self.b.parse_board(board, raw)
        self.assertEqual(parsed["updated_on"], "2026-11-16")
        self.assertEqual(set(parsed["results"]), {SOL, NEW})
        a, b = parsed["results"][SOL], parsed["results"][NEW]
        self.assertEqual(a["medium"], {"value": 0.0, "published_on": "2026-10-19", "conflict": False})
        self.assertEqual(b["medium"], {"value": 100.0, "published_on": "2026-11-05", "conflict": False})
        self.assertEqual(b["xhigh"], {"value": None, "published_on": None, "conflict": True})
        self.assertIsNone(a["high"]["value"])
        self.assertIsNone(a["low"]["value"])
        self.assertIsNone(b["none"]["published_on"])
        good = board_fixture((first, second))
        for old, new in ((b"[GPT-6.2 Sol]", b"[GPT-6.1 Sol]"),
                         (b"[medium](https://www.benchleader.com/models/gpt-6-2-sol#medium)",
                          b"[high](https://www.benchleader.com/models/gpt-6-2-sol#medium)"),
                         (b"[medium](https://www.benchleader.com/models/gpt-6-2-sol#medium)",
                          b"[medium](https://wrong.invalid/models/gpt-6-2-sol#medium)"),
                         (b"#medium) OpenAI | 100%", b"#medium) Anthropic | 100%")):
            with self.subTest(row=old):
                results = self.b.parse_board(board, good.replace(old, new))["results"]
                self.assertEqual(results[SOL], {"medium": a["medium"]})
                self.assertEqual(results[NEW], {"medium": {"value": None, "published_on": None,
                                                          "conflict": True}})

    def test_malformed_board_duplicates_quarantine_only_the_affected_slots_in_either_order(self):
        board = self.b.BOARDS[0]
        good = board_fixture()
        original = self.b.parse_board(board, good)["results"]
        lines = good.splitlines()
        new_row = next(line for line in lines if b"gpt-6-2-sol#medium" in line)
        link = b"https://www.benchleader.com/models/gpt-6-2-sol"
        unknown = {"value": None, "published_on": None, "conflict": True}
        cases = (
            ("bad shape", new_row.replace(b"[medium]", b"[unrecognized]"), ("medium",)),
            ("missing column", new_row.replace(b" | 0 | ", b" | "), ("medium",)),
            ("missing effort", new_row.replace(b"#medium", b"").replace(b"[medium]", b"[unknown]"),
             ("medium", "xhigh")),
            ("unrecognized effort", new_row.replace(b"#medium", b"#invalid"), ("medium", "xhigh")),
            ("contradictory effort hints", new_row.replace(b"[medium](" + link + b"#medium",
                                                           b"[xhigh](" + link + b"#xhigh"),
             ("medium", "xhigh")),
            ("unreviewed model", new_row.replace(link, b"https://www.benchleader.com/models/unreviewed")
             .replace(b" | 0 | ", b" | "), ()),
        )
        for case, malformed, affected in cases:
            for position in (lines.index(new_row), len(lines)):
                with self.subTest(case=case, position=position):
                    raw = b"\n".join([*lines[:position], malformed, *lines[position:]]) + b"\n"
                    expected = copy.deepcopy(original)
                    for effort in affected:
                        expected[NEW][effort] = unknown
                    self.assertEqual(self.b.parse_board(board, raw)["results"], expected)

    def test_board_rows_missing_outer_delimiters_do_not_end_table_or_hide_duplicates(self):
        board = self.b.BOARDS[0]
        good = board_fixture()
        original = self.b.parse_board(board, good)["results"]
        lines = good.splitlines()
        first_row = next(i for i, line in enumerate(lines) if line.startswith(b"| 1 |"))
        row = next(line for line in lines if b"gpt-6-2-sol#medium" in line)
        unknown = {"value": None, "published_on": None, "conflict": True}
        cases = (
            ("missing leading delimiter", row[1:], ("medium",)),
            ("missing trailing delimiter", row[:-1], ("medium",)),
            ("missing both delimiters", row[1:-1], ("medium",)),
            ("missing delimiter and effort", row[:-1].replace(b"#medium", b"").replace(b"[medium]", b"[unknown]"),
             ("medium", "xhigh")),
            ("unreviewed model without delimiters", row[1:-1].replace(b"/gpt-6-2-sol#", b"/unreviewed-model#"), ()),
        )
        for case, malformed, affected in cases:
            for position in (first_row, len(lines)):
                with self.subTest(case=case, position=position):
                    raw = b"\n".join([*lines[:position], malformed, *lines[position:]]) + b"\n"
                    expected = copy.deepcopy(original)
                    for effort in affected:
                        expected[NEW][effort] = unknown
                    self.assertEqual(self.b.parse_board(board, raw)["results"], expected)

    def test_blank_or_heading_ends_board_table_before_later_model_links(self):
        board = self.b.BOARDS[0]
        good = board_fixture()
        expected = self.b.parse_board(board, good)["results"]
        duplicate = next(line for line in good.splitlines() if b"gpt-6-2-sol#medium" in line)
        for boundary in (b"", b"   ", b"## Notes on the leaderboard"):
            with self.subTest(boundary=boundary):
                # Either row would alter the registered model's result if
                # parsed inside the table; neither is evidence past its end.
                raw = good + b"\n".join((boundary, duplicate[:-1], duplicate, b""))
                self.assertEqual(self.b.parse_board(board, raw)["results"], expected)

    def test_overlong_board_row_refuses_page_instead_of_ending_table(self):
        board = self.b.BOARDS[0]
        good = board_fixture()
        lines = good.splitlines()
        first_row = next(i for i, line in enumerate(lines) if line.startswith(b"| 1 |"))
        row = next(line for line in lines if b"gpt-6-2-sol#medium" in line)
        at_limit = good.replace(row, row.ljust(self.b.MAX_LINE_CHARS, b" "), 1)
        self.assertEqual(self.b.parse_board(board, at_limit)["results"], self.b.parse_board(board, good)["results"])
        # A registered model link in an overlong, malformed duplicate
        # cannot be silently ignored, even after every valid result.
        overlong = row[:-1].ljust(self.b.MAX_LINE_CHARS + 1, b"x")
        for position in (first_row, len(lines)):
            with self.subTest(position=position):
                raw = b"\n".join([*lines[:position], overlong, *lines[position:]]) + b"\n"
                with self.assertRaisesRegex(self.b.BenchmarkError, "over-long leaderboard row"):
                    self.b.parse_board(board, raw)

    def test_board_row_cap_excludes_only_the_first_header_separator(self):
        board = self.b.BOARDS[0]
        first = (SOL, "medium", "71%", "2026-10-19")
        ignored = ("unreviewed-model", "medium", "10%", "2026-11-05")
        minimal = board_fixture((first,))
        expected = self.b.parse_board(board, minimal)["results"]
        separator = minimal.splitlines()[-2]
        malformed = board_fixture((ignored,)).splitlines()[-1][:-1]
        for label, extra, accepted_rows in (("normal", None, 400),
                                            ("extra separator", separator, 399),
                                            ("malformed row", malformed, 399)):
            for data_rows in (accepted_rows, accepted_rows + 1):
                with self.subTest(extra=label, data_rows=data_rows):
                    raw = board_fixture((first,) + (ignored,) * (data_rows - 1))
                    if extra is not None:
                        raw = raw.replace(separator + b"\n", separator + b"\n" + extra + b"\n", 1)
                    if data_rows == accepted_rows:
                        self.assertEqual(self.b.parse_board(board, raw)["results"], expected)
                    else:
                        with self.assertRaisesRegex(self.b.BenchmarkError, "too many leaderboard rows"):
                            self.b.parse_board(board, raw)

    def test_board_cache_round_trip_and_tampered_result_fields_fail_closed(self):
        board = self.b.BOARDS[0]
        key = board["id"]
        ctx = self.refreshed()
        record = ctx["boards"][key]["record"]
        self.assertEqual(record["content_sha256"], hashlib.sha256(board_fixture()).hexdigest())
        self.assertEqual(record["results"], self.b.parse_board(board, board_fixture())["results"])
        before = self.cache.read_bytes()
        self.assertEqual(self.b.refresh(str(self.cache), NOW, False)["boards"][key]["record"], record)
        good = json.loads(before)
        for field, value in (("published_on", "2026-02-31"), ("value", True), ("value", 101),
                             ("conflict", True), ("extra", "unreviewed field")):
            with self.subTest(field=field, value=value):
                changed = copy.deepcopy(good)
                changed["records"][key]["results"][NEW]["medium"][field] = value
                self.cache.write_text(json.dumps(changed))
                cache, warning = self.b.read_cache(str(self.cache))
                self.assertEqual(cache["records"], {})
                self.assertIsNotNone(warning)

    def test_offline_cache_from_older_board_parsers_is_ignored(self):
        board = self.b.BOARDS[0]
        self.assertTrue(self.compared(self.refreshed(), "medium")["supports"])
        good = json.loads(self.cache.read_bytes())
        # V1 predates ambiguity quarantine; v2 still stopped on a missing
        # delimiter. Check the old full cache and a mixed-version cache.
        fetcher = mock.Mock(side_effect=AssertionError("offline fetch"))
        for version in (1, 2):
            with mock.patch.object(self.b, "BOARD_PARSER_VERSION", version):
                old_registry = self.b.registry_digest()
            for registry in (old_registry, good["registry"]):
                with self.subTest(version=version, mixed=registry == good["registry"]):
                    old = copy.deepcopy(good)
                    old["registry"] = registry
                    old["records"][board["id"]]["parser_version"] = version
                    raw = json.dumps(old).encode()
                    self.cache.write_bytes(raw)
                    ctx = self.b.refresh(str(self.cache), NOW, False, fetcher=fetcher)
                    self.assertEqual(ctx["boards"][board["id"]]["status"], "missing")
                    self.assertIsNotNone(ctx["warning"])
                    self.assertFalse(self.compared(ctx, "medium")["supports"])
                    self.assertEqual(self.cache.read_bytes(), raw)
        fetcher.assert_not_called()

    def test_only_exact_role_pair_and_efforts_count_and_direction_reverses(self):
        ctx = self.refreshed()
        comp = self.compared(ctx, "medium")
        self.assertEqual((comp["verdict"], comp["higher"], comp["lower"]), ("favours", 1, 0))
        run, = comp["counted"]
        self.assertEqual((run["publisher"], run["current"], run["candidate"], run["result_dates"]),
                         ("Artificial Analysis", 71.0, 82.0, ["2026-10-19", "2026-11-05"]))
        reverse = self.b.comparison(ctx, NEW, SOL, "medium", "medium", "coder")
        self.assertEqual((reverse["verdict"], reverse["higher"], reverse["lower"]), ("adverse", 0, 1))
        self.assertEqual((reverse["counted"][0]["current"], reverse["counted"][0]["candidate"]), (82.0, 71.0))
        for route in ("planner", "task", "tester", "reviewer", "test-reviewer"):
            with self.subTest(route=route):
                view = self.compared(ctx, "medium", route)
                self.assertEqual(view["verdict"], "none")
                self.assertTrue(any(e["source_kind"] == "board" for e in view["fresh"]))
        for effort in (None, "low"):
            with self.subTest(effort=effort):
                self.assertFalse(self.b.comparison(ctx, SOL, NEW, "medium", effort, "coder")["supports"])
                self.assertFalse(self.b.comparison(ctx, SOL, NEW, effort, "medium", "coder")["supports"])
        different_levels = self.b.comparison(ctx, SOL, NEW, "medium", "xhigh", "coder")["counted"]
        self.assertEqual([(r["current"], r["candidate"]) for r in different_levels], [(71.0, 84.0)])

    def test_intermediate_coder_counts_dated_coding_runs_not_test_writing(self):
        pair = next(p for p in self.b.PAIRS if p["provider"] == "benchleader"
                    and {mid for mid, _ in p["models"]} == {SOL, NEW})
        pages = {
            BOARD_PAGE + ".md": board_fixture((
                (SOL, "high", "71%", "2026-10-19"), (NEW, "high", "82%", "2026-11-05"))),
            pair["url"]: comparison_fixture(pair, efforts=("high", "high"), values=(
                ("SWE Atlas v1.1", "Scale AI SEAL", "70%", "90%"),
                ("SWE Atlas v1.1: Test Writing", "Scale AI SEAL", "60%", "85%"))),
        }
        ctx = self.refreshed(fetcher=lambda url, *args: pages.get(url, b"unavailable"))
        comp = self.compared(ctx, "high", "intermediate-coder")
        counted, = comp["counted"]
        self.assertEqual((comp["verdict"], counted["current"], counted["candidate"]),
                         ("favours", 71.0, 82.0))
        pair_entry = next(e for e in comp["fresh"] if e["source_kind"] == "comparison")
        metrics = {m["key"]: m for m in pair_entry["metrics"]}
        self.assertTrue(metrics["swe_atlas_11"]["relevant"])
        self.assertIn("result date not stated", metrics["swe_atlas_11"]["not_counted"])
        self.assertFalse(metrics["swe_atlas_11_tw"]["relevant"])
        self.assertFalse(self.compared(ctx, "high", "reviewer")["counted"])

    def test_result_age_is_per_result_and_not_page_or_fetch_age(self):
        for age, expected in ((90, True), (91, False), (-1, False), (None, False)):
            with self.subTest(age=age):
                self.cache.unlink(missing_ok=True)
                published = "—" if age is None else (
                    datetime.fromtimestamp(NOW, timezone.utc).date() - timedelta(days=age)).isoformat()
                raw = board_fixture(((SOL, "medium", "71%", published),
                                     (NEW, "medium", "82%", "2026-11-05")))
                ctx = self.refreshed(fetcher=lambda url, *args: raw if url == BOARD_PAGE + ".md"
                                     else self.fetch(url, *args))
                comp = self.compared(ctx, "medium")
                entry = next(e for e in comp["fresh"] if e["source_kind"] == "board")
                metric, = entry["metrics"]
                self.assertEqual(entry["updated_on"], "2026-11-16")
                self.assertEqual(metric["counted"], expected)
                self.assertEqual(comp["supports"], expected)
                if not expected:
                    self.assertRegex(metric["not_counted"], "older than|after today|date not stated")

    def test_undated_swe_test_writing_is_tester_context_not_test_review_evidence(self):
        source = self.b.PAIRS[1]
        raw = comparison_fixture(source, values=(
            ("SWE Atlas v1.1", "Scale AI SEAL", "70%", "90%"),
            ("SWE Atlas v1.1: Test Writing", "Scale AI SEAL", "60%", "85%"),
            ("SWE Atlas v1.1: Test Writing", "Unreviewed vendor", "10%", "100%")))
        ctx = self.refreshed(fetcher=lambda url, *args: {
            source["url"]: raw,
        }.get(url, b"unavailable"))
        for route in ("tester", "test-reviewer"):
            with self.subTest(route=route):
                comp = self.compared(ctx, "max", route)
                self.assertEqual(comp["counted"], [])
                entry, = comp["fresh"]
                test_writing = next(m for m in entry["metrics"] if m["label"].endswith("Test Writing"))
                self.assertEqual((test_writing["current"], test_writing["candidate"], test_writing["publisher"]),
                                 (60.0, 85.0, "Scale AI SEAL"))
                self.assertEqual(test_writing["relevant"], route == "tester")
                self.assertIn("result date not stated" if route == "tester" else "test-reviewer",
                              test_writing["not_counted"])

    def test_matching_run_copies_count_once_conflicting_copies_count_zero(self):
        ctx = self.refreshed()
        # Model a second dated republisher without adding it to the real
        # fetch allowlist. The shipped comparison-page copy has no dates.
        original = ctx["boards"][self.b.BOARDS[0]["id"]]
        copied = copy.deepcopy(original)
        ctx["boards"]["fixture-second-dated-copy"] = copied
        self.assertEqual(len(self.compared(ctx, "medium")["counted"]), 1)
        copied["record"]["results"][NEW]["medium"]["value"] = 91
        comp = self.compared(ctx, "medium")
        self.assertEqual(comp["conflicts"], ["FrontierCode 2.0"])
        self.assertEqual((comp["verdict"], comp["counted"]), ("none", []))

    def test_reference_only_board_cannot_refute_a_counted_run(self):
        ctx = self.refreshed()
        original = ctx["boards"][self.b.BOARDS[0]["id"]]
        copied = copy.deepcopy(original)
        copied["board"]["reference_only"] = True
        copied["record"]["results"][NEW]["medium"]["value"] = 1
        ctx["boards"]["fixture-reference"] = copied
        result = self.compared(ctx, "medium")
        self.assertEqual((result["verdict"], result["conflicts"]), ("favours", []))
        self.assertEqual(len(result["counted"]), 1)

    def test_fresh_undated_frontiercode_copy_can_refute_but_not_vote(self):
        pair = next(p for p in self.b.PAIRS if p["provider"] == "benchleader"
                    and {mid for mid, _ in p["models"]} == {SOL, NEW})
        for case, efforts, scores, refutes, reason in (
                ("contradicts", ("medium", "medium"), ("71%", "65%"), True, "conflicted"),
                ("contradicts on only one model", ("max", "medium"), ("n/a", "65%"), True, "conflicted"),
                ("agrees", ("medium", "medium"), ("71%", "82%"), False, "result date not stated"),
                ("different effort", ("medium", "xhigh"), ("71%", "65%"), False, "reasoning effort differs"),
                ("marked other effort", ("medium", "medium"), ("71%", "65%†"), False, "measured at another effort"),
                ("estimated", ("medium", "medium"), ("71%", "65%"), False, "marked as estimated"),
                ("stale", ("medium", "medium"), ("71%", "65%"), False, "copy not fresh")):
            with self.subTest(case=case):
                self.cache.unlink(missing_ok=True)
                raw = comparison_fixture(pair, efforts=efforts, values=(
                    ("FrontierCode 2.0 (AA)", "Artificial Analysis", *scores),))
                self.refreshed(fetcher=lambda url, *args: raw if url == pair["url"] else self.fetch(url, *args))
                cache, warning = self.b.read_cache(str(self.cache))
                self.assertIsNone(warning)
                record = cache["records"][pair["id"]]
                metric = record["metrics"]["frontiercode_20_aa"]
                if case == "estimated":
                    # The reviewed FrontierCode comparison parser has no
                    # estimate marker. Exercise the normalized evidence flag.
                    metric["estimated"] = True
                    self.b.validate_record(pair["id"], record)
                if case == "stale":
                    epoch = NOW - self.b.FRESH_SECONDS - 1
                    record.update(fetched_epoch=epoch, fetched_at=self.b._now_iso(epoch))
                comp = self.compared(self.b.context(cache, NOW), "medium")
                source, = [e for e in comp["stale" if case == "stale" else "fresh"]
                           if e["pair_id"] == pair["id"]]
                published, = source["metrics"]
                self.assertEqual(published["result_dates"], [None, None])
                self.assertFalse(published["counted"])
                self.assertIn(reason, published["not_counted"])
                self.assertEqual(comp["conflicts"], ["FrontierCode 2.0"] if refutes else [])
                self.assertEqual((comp["verdict"], comp["higher"]), ("none", 0) if refutes else ("favours", 1))
                if refutes:
                    self.assertEqual(comp["counted"], [])
                else:
                    counted, = comp["counted"]
                    self.assertEqual((counted["current"], counted["candidate"]), (71.0, 82.0))

    def test_cache_schema_registry_duplicates_nonfinite_and_model_identity_refuse(self):
        self.refreshed()
        good = self.cache.read_bytes()
        doc = json.loads(good)
        pid = self.b.PAIRS[1]["id"]
        mutations = []
        for edit in (
                lambda d: d.update(schema_version=99),
                lambda d: d.update(registry="0" * 64),
                lambda d: d["records"][pid].update(url="https://private.invalid"),
                lambda d: d["records"][pid]["efforts"].update({NEW: "invented"}),
                lambda d: d["records"][pid]["metrics"]["terminal_bench"]["values"][NEW].update(value=True),
                lambda d: d["records"][pid]["metrics"]["terminal_bench"]["values"][NEW].update(value=101),
                lambda d: d["records"][pid]["metrics"]["terminal_bench"].update(label="Injected label"),
                lambda d: d["records"][pid].update(fetched_epoch=float("nan"))):
            changed = copy.deepcopy(doc)
            edit(changed)
            mutations.append(json.dumps(changed).encode())
        mutations += [b'{"schema_version":1,"schema_version":1}',
                      b"x" * (self.b.MAX_CACHE_BYTES + 1)]
        for raw in mutations:
            with self.subTest(prefix=raw[:50]):
                self.cache.write_bytes(raw)
                got, warning = self.b.read_cache(str(self.cache))
                self.assertEqual(got["records"], {})
                self.assertIsNotNone(warning)
        self.cache.write_bytes(good)
        self.assertIsNone(self.b.read_cache(str(self.cache))[1])

    def test_cache_symlinks_refuse_and_do_not_mutate_targets(self):
        self.refreshed()
        real = self.cache.with_name("real.json")
        self.cache.rename(real)
        self.cache.symlink_to(real)
        before = real.read_bytes()
        cache, warning = self.b.read_cache(str(self.cache))
        self.assertEqual(cache["records"], {})
        self.assertIsNotNone(warning)
        with self.assertRaises(OSError):
            self.b._write_cache(str(self.cache), self.b.blank_cache())
        self.assertEqual(real.read_bytes(), before)

    def test_impossible_or_forged_cached_provenance_dates_are_refused(self):
        self.refreshed()
        good = json.loads(self.cache.read_bytes())
        for field, value in (("updated_on", "2026-99-99"),
                             ("fetched_at", "not a timestamp"),
                             ("fetched_at", "2000-01-01T00:00:00Z"),
                             ("fetched_epoch", True),
                             ("fetched_epoch", 0),
                             ("fetched_epoch", -1),
                             ("fetched_epoch", 32503680000),
                             ("fetched_epoch", "not an epoch"),
                             ("notes", ["unsafe \x1b[31mnote"]),
                             ("notes", ["unsafe \u202enote"])):
            with self.subTest(field=field, value=value):
                changed = copy.deepcopy(good)
                changed["records"][self.b.PAIRS[1]["id"]][field] = value
                self.cache.write_text(json.dumps(changed))
                doc, warning = self.b.read_cache(str(self.cache))
                self.assertEqual(doc["records"], {})
                self.assertIsNotNone(warning)

    def test_safe_text_strips_terminal_controls_bidi_and_bounds_exceptions(self):
        unsafe = "\x1b[31mred\x1b[0m\x1b]8;;https://evil.invalid\x07link\x1b]8;;\x07" \
                 "\r\n\x00\u202e\u2066\u200b" + "x" * 500
        clean = self.b.safe_text(unsafe)
        self.assertLessEqual(len(clean), 200)
        self.assertNotRegex(clean, r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
        self.assertNotIn("evil.invalid", clean)

    def test_nonallowlisted_url_variants_are_rejected_before_dns(self):
        url = self.b.PAIRS[0]["url"]
        for variant in ("http:" + url[6:], url + "?auth=secret", url + "#fragment",
                        url + "/", url.replace("www.", "user@www."),
                        "https://127.0.0.1/path", "https://evil.invalid/path"):
            with self.subTest(url=variant):
                with mock.patch.object(self.b, "_public_address") as dns:
                    with self.assertRaises(self.b.BenchmarkError):
                        self.b.default_fetch(variant, 8, 1_000_000, 120)
                    dns.assert_not_called()

    def test_dns_every_resolved_address_must_be_global_unicast(self):
        import socket

        def info(ip):
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            return family, socket.SOCK_STREAM, 6, "", (ip, 443)

        for ip in ("127.0.0.1", "10.0.0.1", "169.254.1.2", "0.0.0.0",
                   "192.0.2.1", "224.0.0.1", "::1", "fc00::1", "fe80::1",
                   "::ffff:127.0.0.1", "not-an-ip"):
            with self.subTest(ip=ip), mock.patch.object(
                    socket, "getaddrinfo", return_value=[info("8.8.8.8"), info(ip)]):
                with self.assertRaises(self.b.BenchmarkError):
                    self.b._public_address("fixture.invalid")
        with mock.patch.object(socket, "getaddrinfo", return_value=[info("8.8.8.8")]):
            self.assertEqual(self.b._public_address("fixture.invalid"), (socket.AF_INET, "8.8.8.8"))
        with mock.patch.object(socket, "getaddrinfo", return_value=[]):
            with self.assertRaises(self.b.BenchmarkError):
                self.b._public_address("fixture.invalid")

    def test_headers_refuse_redirect_nontext_status_and_declared_oversize(self):
        self.b._check_headers(200, "text/markdown; charset=utf-8", "10", 10)
        for status, ctype, size in ((301, "text/plain", "0"), (302, "text/plain", "0"),
                                     (404, "text/plain", "0"), (200, "text/html", "0"),
                                     (200, "", "0"), (200, "text/plain", "11")):
            with self.subTest(status=status, ctype=ctype, size=size):
                with self.assertRaises(self.b.BenchmarkError):
                    self.b._check_headers(status, ctype, size, 10)

    def test_python_transport_pins_ip_keeps_tls_hostname_no_auth_and_bounds_bytes(self):
        import http.client
        import socket
        import ssl

        pair = self.b.PAIRS[0]
        response = mock.Mock(status=200)
        response.getheader.side_effect = lambda name: (
            "text/markdown" if name == "Content-Type" else None)
        response.read.side_effect = [b"fixture", b""]
        sock, tls = mock.Mock(), mock.Mock()
        with mock.patch.object(socket, "create_connection", return_value=sock) as create, \
                mock.patch.object(ssl.SSLContext, "wrap_socket", return_value=tls) as wrap, \
                mock.patch.object(http.client.HTTPSConnection, "request", autospec=True,
                                  side_effect=lambda conn, *a, **k: conn.connect()) as request, \
                mock.patch.object(http.client.HTTPSConnection, "getresponse", return_value=response):
            raw = self.b._python_fetch(pair["url"], "www.benchleader.com", "/fixed",
                                       (socket.AF_INET, "8.8.8.8"), 8, 100, 120)
        self.assertEqual(raw, b"fixture")
        create.assert_called_once_with(("8.8.8.8", 443), 8)
        wrap.assert_called_once_with(sock, server_hostname="www.benchleader.com")
        headers = request.call_args.kwargs["headers"]
        self.assertEqual(set(headers), {"User-Agent", "Accept", "Accept-Encoding", "Connection"})
        self.assertEqual(headers["Accept-Encoding"], "identity")
        self.assertEqual(request.call_args.args[1:3], ("GET", "/fixed"))
        self.assertEqual(response.read.call_args_list, [mock.call(65536), mock.call(65536)])
        tls.close.assert_called_once()

    def test_python_body_cap_and_end_of_read_total_deadline_are_enforced(self):
        import http.client

        response = mock.Mock(status=200)
        response.getheader.side_effect = lambda name: "text/plain" if name == "Content-Type" else None
        with mock.patch.object(http.client.HTTPSConnection, "request"), \
                mock.patch.object(http.client.HTTPSConnection, "getresponse", return_value=response):
            response.read.side_effect = [b"x" * 11]
            with self.assertRaisesRegex(self.b.BenchmarkError, "large"):
                self.b._python_fetch("", "fixture.invalid", "/", (2, "8.8.8.8"), 8, 10, 120)
            # Simulate a slow final read: the request must not be accepted
            # when it completes AFTER the shared total deadline.
            def slow_eof(_size):
                self.b.time.monotonic.return_value = 121
                return b""
            response.read.side_effect = slow_eof
            with self.assertRaisesRegex(self.b.BenchmarkError, "deadline"):
                self.b._python_fetch("", "fixture.invalid", "/", (2, "8.8.8.8"), 8, 10, 120)

    def test_python_tls_verification_failure_only_uses_verified_fallback_same_pin(self):
        import ssl

        pair = self.b.PAIRS[0]
        for error, fallback in ((ssl.SSLCertVerificationError("untrusted certificate"), True),
                                (TimeoutError("timeout"), False),
                                (self.b.BenchmarkError("redirect refused"), False)):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(self.b, "_public_address", return_value=(2, "8.8.8.8")), \
                    mock.patch.object(self.b, "_python_fetch", side_effect=error), \
                    mock.patch.object(self.b, "_curl_fetch", return_value=b"fixture") as curl:
                if fallback:
                    self.assertEqual(self.b.default_fetch(pair["url"], 8, 100, 120), b"fixture")
                    self.assertEqual(curl.call_args.args,
                                     (pair["url"], "www.benchleader.com", (2, "8.8.8.8"), 8, 100, 120))
                else:
                    with self.assertRaises(self.b.BenchmarkError):
                        self.b.default_fetch(pair["url"], 8, 100, 120)
                    curl.assert_not_called()

    def test_default_fetch_rechecks_shared_deadline_after_dns_before_connecting(self):
        pair = self.b.PAIRS[0]

        def slow_dns(_host):
            self.b.time.monotonic.return_value = 121
            return 2, "8.8.8.8"

        with mock.patch.object(self.b, "_public_address", side_effect=slow_dns), \
                mock.patch.object(self.b, "_python_fetch", return_value=b"fixture") as fetch:
            with self.assertRaisesRegex(self.b.BenchmarkError, "deadline"):
                self.b.default_fetch(pair["url"], 8, 100, 120)
            fetch.assert_not_called()

    def test_expired_budget_never_starts_dns_and_late_download_is_refused(self):
        pair = self.b.PAIRS[0]
        with mock.patch.object(self.b, "_public_address") as dns:
            self.b.time.monotonic.return_value = 121
            with self.assertRaisesRegex(self.b.BenchmarkError, "before DNS"):
                self.b.default_fetch(pair["url"], 8, 100, 120)
            dns.assert_not_called()

        self.b.time.monotonic.return_value = 100

        def late_download(*args):
            self.b.time.monotonic.return_value = 121
            return b"complete synthetic body"

        with mock.patch.object(self.b, "_public_address", return_value=(2, "8.8.8.8")), \
                mock.patch.object(self.b, "_python_fetch", side_effect=late_download):
            with self.assertRaisesRegex(self.b.BenchmarkError, "after download"):
                self.b.default_fetch(pair["url"], 8, 100, 120)

    def test_bounded_dns_uses_daemon_and_abandons_timeout_result(self):
        # A fake worker models the timeout deterministically: no actual DNS,
        # sleeping or test-owned background thread is needed.
        worker = mock.Mock()
        worker.is_alive.return_value = True
        with mock.patch.object(self.b.threading, "Thread", return_value=worker) as thread, \
                mock.patch.object(self.b.socket, "getaddrinfo") as dns:
            with self.assertRaisesRegex(self.b.BenchmarkError, "DNS lookup exceeded"):
                self.b._getaddrinfo_bounded("fixture.invalid", 8)
            dns.assert_not_called()
        self.assertTrue(thread.call_args.kwargs["daemon"])
        worker.start.assert_called_once_with()
        worker.join.assert_called_once_with(8)

    def test_curl_late_successful_response_is_refused(self):
        pair = self.b.PAIRS[0]
        proc = mock.Mock()
        proc.stdout.read1.side_effect = [
            b"fixture" + self.b._CURL_MARKER.encode() + b"200 0 text/markdown", b""]
        proc.poll.return_value = 0

        def late_wait(*args, **kwargs):
            self.b.time.monotonic.return_value = 121
            return 0

        proc.wait.side_effect = late_wait
        with mock.patch.object(subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(self.b.BenchmarkError, "deadline"):
                self.b._curl_fetch(pair["url"], "www.benchleader.com", (2, "8.8.8.8"), 8, 100, 120)

    def test_curl_fallback_no_auth_config_redirects_insecure_tls_or_proxy_and_exact_limits(self):
        pair = self.b.PAIRS[0]
        proc = mock.Mock()
        proc.stdout.read1.side_effect = [b"fixture" + self.b._CURL_MARKER.encode()
                                       + b"200 0 text/markdown", b""]
        proc.wait.return_value = proc.poll.return_value = 0
        with mock.patch.object(subprocess, "Popen", return_value=proc) as popen:
            raw = self.b._curl_fetch(pair["url"], "www.benchleader.com", (2, "8.8.8.8"), 8, 100, 120)
        self.assertEqual(raw, b"fixture")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[1], "-q")
        for opt, value in (("--proto", "=https"), ("--max-redirs", "0"),
                           ("--resolve", "www.benchleader.com:443:8.8.8.8"),
                           ("--connect-timeout", "8"), ("--max-time", "20"),
                           ("--max-filesize", "100")):
            self.assertEqual(argv[argv.index(opt) + 1], value)
        self.assertFalse(set(argv) & {"-k", "--insecure", "-L", "--location", "--cookie", "--user"})
        self.assertEqual(popen.call_args.kwargs["env"], {"PATH": "/usr/bin:/bin"})
        self.assertFalse(popen.call_args.kwargs["shell"])
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_curl_response_trailer_redirect_and_oversize_fail_closed(self):
        pair = self.b.PAIRS[0]
        for output in (b"no trailer", b"x" + self.b._CURL_MARKER.encode() + b"302 0 text/plain",
                       b"x" + self.b._CURL_MARKER.encode() + b"200 1 text/plain",
                       b"x" * 101 + self.b._CURL_MARKER.encode() + b"200 0 text/plain"):
            with self.subTest(output=output[:60]):
                proc = mock.Mock()
                proc.stdout.read1.side_effect = [output, b""]
                proc.wait.return_value = proc.poll.return_value = 0
                with mock.patch.object(subprocess, "Popen", return_value=proc):
                    with self.assertRaises(self.b.BenchmarkError):
                        self.b._curl_fetch(pair["url"], "www.benchleader.com", (2, "8.8.8.8"), 8, 100, 120)

    def test_comparison_setup_matches_each_models_effort_but_undated_results_do_not_count(self):
        ctx = self.refreshed()
        for current, candidate, setup_matches in (
                ("max", "max", True), ("max", "low", False), ("low", "max", False),
                ("low", "low", False), (None, "max", False), ("max", None, False), (None, None, False)):
            with self.subTest(current=current, candidate=candidate):
                comp = self.b.comparison(ctx, SOL, NEW, current, candidate, "task")
                self.assertEqual(comp["counted"], [])
                self.assertFalse(comp["supports"])
                self.assertEqual(len(comp["fresh"]), 2, "mismatches remain visible as context")
                leader = next(e for e in comp["fresh"] if e["provider"] == "BenchLeader")
                self.assertEqual(leader["setup_matches"], setup_matches)
                self.assertEqual(leader["efforts"], {SOL: "max", NEW: "max"})
                terminal = next(m for m in leader["metrics"] if m["key"] == "terminal_bench")
                self.assertTrue(terminal["relevant"], "Terminal-Bench measures task work, not code review")
                self.assertIn("result date not stated" if setup_matches else "reasoning effort",
                              terminal["not_counted"])
                self.assertFalse(next(e for e in comp["fresh"] if e["provider"] == "BenchLM")["setup_matches"])

        # Matching means each model's own level, not an invented requirement
        # that the two models must have identical levels.
        self.cache.unlink()
        pair = self.b.PAIRS[1]
        ctx = self.refreshed(fetcher=lambda url, *a: comparison_fixture(
            pair, efforts=("max", "low")) if url == pair["url"] else b"unrecognized")
        for candidate, setup_matches in (("low", True), ("high", False)):
            with self.subTest(candidate=candidate):
                comp = self.b.comparison(ctx, SOL, NEW, "max", candidate, "task")
                source, = comp["fresh"]
                self.assertEqual(source["efforts"], {SOL: "max", NEW: "low"})
                self.assertEqual(source["setup_matches"], setup_matches)
                self.assertFalse(comp["supports"])
        for efforts in ((None, "max"), ("max", None)):
            with self.subTest(source_efforts=efforts):
                self.cache.unlink()
                ctx = self.refreshed(fetcher=lambda url, *a: comparison_fixture(
                    pair, efforts=efforts) if url == pair["url"] else b"unrecognized")
                comp = self.b.comparison(ctx, SOL, NEW, "max", "max", "task")
                source, = comp["fresh"]
                self.assertFalse(source["setup_matches"])
                self.assertFalse(comp["supports"])

    def test_unknown_source_effort_with_higher_score_is_context_only(self):
        pair = self.b.PAIRS[3]
        raw = comparison_fixture(pair, values=(("Terminal-Bench 4.0", "70%", "80%"),))
        ctx = self.refreshed(fetcher=lambda url, *a: raw if url == pair["url"] else b"unrecognized")
        comp = self.b.comparison(ctx, "gpt-6.1-sol", NEW, "xhigh", "xhigh")
        self.assertFalse(comp["supports"])
        self.assertEqual(len(comp["fresh"]), 1)
        self.assertFalse(comp["fresh"][0]["setup_matches"])
        metric = next(m for m in comp["fresh"][0]["metrics"] if m["key"] == "terminal_bench_40")
        self.assertEqual((metric["current"], metric["candidate"]), (70, 80))
        self.assertTrue(metric["comparable"], "numeric context is not erased or turned into a support claim")

    def test_long_malicious_heading_is_skipped_valid_pages_remain_safe(self):
        self.assertEqual(self.b.MAX_LINE_CHARS, 20_000)
        noise = "## " + " " * (self.b.MAX_LINE_CHARS + 100) + "\x1b[31m\u202euntrusted"
        self.assertIsNone(self.b._heading(noise))
        self.assertEqual(self.b._heading("####\tExpected heading"), (4, "Expected heading"))
        self.assertIsNone(self.b._heading("####### Too many levels"))
        self.assertIsNone(self.b._heading("##No separator"))
        for pair in self.b.PAIRS:
            with self.subTest(pair=pair["id"]):
                raw = comparison_fixture(pair)
                title = "# %s vs %s\n" % tuple(n for _mid, n in pair["models"])
                attack = raw.replace(title.encode(), (title + noise + "\n").encode(), 1)
                self.assertEqual(self.b.parse_page(pair, attack), self.b.parse_page(pair, raw))
                self.assertNotIn("untrusted", repr(self.b.parse_page(pair, attack)))
        self.assertEqual(self.b._lines("x" * 20_000 + "\n" + "y" * 20_001),
                         ["x" * 20_000, ""])

    def test_oversized_cells_and_scores_are_unknown_not_invented(self):
        pair = self.b.PAIRS[1]
        raw = comparison_fixture(pair, values=(
            ("Terminal-Bench", "Terminal-Bench", "9" * 1500 + "%", "80%"),
            ("Coding score", "BenchLeader", "72", "82")))
        parsed = self.b.parse_page(pair, raw)
        values = parsed["metrics"]["terminal_bench"]["values"]
        self.assertIsNone(values["gpt-6.1-sol"]["value"])
        self.assertEqual(values[NEW]["value"], 80)
        bounded = self.b._cell("[label](https://unused.invalid/" + "x" * 25_000 + ")\x1b[31m\u202e")
        self.assertLessEqual(len(bounded), 300)
        self.assertNotRegex(bounded, r"[\x1b\u202a-\u202e]")


class TestBalancedBenchmarkRefresh(LiveRefreshCase):
    """The unadapted new default: actual CLI, offline official and comparison
    adapters, temporary settings only. No production-function replacements."""

    TEST_POLICY = None
    TEST_DETAILS = False
    machine = TestProposalScopedReview.machine
    frozen = TestProposalScopedReview.frozen
    protected_bytes = TestProposalScopedReview.protected_bytes

    def setUp(self):
        super().setUp()
        self.b, error = self.mod.load_benchmark_module()
        self.assertIsNone(error)
        self.benchmark_fetches = []
        self.benchmark_efforts = {"gpt-6.1-sol": "xhigh", NEW: "xhigh",
                                  "claude-sonnet-5.5": "high", "gpt-6.1-terra": "high"}
        self.benchmark_pages = {}
        self.mod.BENCHMARK_FETCHER = self.fetch_benchmarks
        # No savings or official differentiators: the compared options
        # below must come from actual, attributable synthetic benchmark rows.
        self.markdown = self.live_prices(new=12, cheap=15, new_long=18)

    def fetch_benchmarks(self, url, timeout, max_bytes):
        self.benchmark_fetches.append((url, timeout, max_bytes))
        if url == BOARD_PAGE + ".md":
            return self.benchmark_pages.get(url, board_fixture())
        if url == TERMINAL_BOARD_PAGE + ".md":
            return self.benchmark_pages.get(url, board_fixture(
                ((OPUS, "high", "56%", "2026-10-19"),), terminal=True))
        pair = next(p for p in self.b.PAIRS if p["url"] == url)
        return self.benchmark_pages.get(url) or comparison_fixture(
            pair, efforts=tuple(self.benchmark_efforts[mid] for mid, _ in pair["models"]))

    def context(self, ages=None, benchmark_age=0):
        snapshot = self.seed_cache()
        self.seed_docs(ages)
        # Seal the same official identity candidates that build_context uses
        # before creating this synthetic on-disk leaderboard cache.
        self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, False, True, snapshot)
        self.b.refresh(self.paths.benchmarks, NOW - benchmark_age, True,
                       fetcher=lambda url, timeout, cap, deadline:
                       self.fetch_benchmarks(url, timeout, cap))
        return self.mod.build_context(self.paths, NOW)

    def offered(self, *args):
        rc, out, err = self.cli("propose", "--review", *args)
        self.assertEqual(rc, 3, out + err)
        doc = self.frozen(out)
        self.assertEqual(doc["policy"], "balanced")
        return doc, out

    def select_option(self, doc, route, model=NEW, now=NOW + 1):
        n = next(a["n"] for a in doc["alternatives"]
                 if a["route"] == route and a["values"]["model"] == model)
        rc, out, err = self.cli("select", "--proposal-id", doc["proposal_id"],
                                "--choose", str(n), now=now)
        self.assertEqual(rc, 0, out + err)
        return self.frozen(out), out

    def whole_home(self):
        return {str(p.relative_to(self.home)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.home.rglob("*") if p.is_file()}

    def benchmark_alt(self, ctx, current, candidate, current_effort, candidate_effort, n=1):
        return {"n": n, "current_model": current, "model": candidate,
                "values": {"model": candidate, "reasoning_effort": candidate_effort, "context_tier": "default"},
                "benchmark": self.mod.benchmark_comparison(
                    ctx, current, candidate, current_effort, candidate_effort)}

    def install_managed_drift(self, key="planner", model=None):
        """Test-owned, synchronized prior-apply fixture; no production writes
        or user files are used to manufacture the starting managed state."""
        model = model or self.defaults[key]["model"]
        values = dict(self.defaults[key], model=model, reasoning_effort="low", context_tier="default")
        state = self.mod.blank_state()
        state["overrides"] = {key: values}
        native = {"model": model, "effortLevel": "low", "contextTier": "default"}
        state["managed_settings"] = {key: native}
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"][key] = native
        self.write_json(self.paths.settings, settings)
        self.write_json(self.paths.state, state)
        ctx = self.context()
        plan = self.mod.plan_outputs(ctx, state["overrides"])
        self.write(self.paths.instructions, plan["instructions"])
        self.write(self.paths.effective, plan["effective_doc"])
        self.write_json(self.paths.settings, plan["settings_data"])
        state["managed_settings"] = plan["managed_settings"]
        state["instructions_sha256"] = self.mod.sha256_bytes(plan["instructions"])
        self.write_json(self.paths.state, state)
        self.assertFalse(self.mod._sync_needed(self.mod.build_context(self.paths, NOW), plan))
        return values

    def test_default_preview_and_propose_have_no_preselection_even_with_savings(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        before = self.protected_bytes()
        rc, preview, err = self.cli("preview")
        self.assertEqual(rc, 3, preview + err)
        self.assertFalse(Path(self.paths.proposal).exists())
        self.assertIn("balanced mode", preview)
        self.assertIn("NONE is preselected", preview)
        self.assertNotIn("CHANGE proposed", preview)
        doc, out = self.offered()
        self.assertEqual(doc["selected"], [])
        self.assertEqual(doc["route_changes"], [])
        self.assertEqual(doc["overrides"], {})
        self.assertEqual(self.protected_bytes(), before)
        self.assertEqual(self.mod.DEFAULT_POLICY, "balanced")
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual(self.machine(out, "LEVEL"), [])
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertEqual(self.machine(out, "SELECTED"), [["0"]])
        self.assertEqual(len(self.fetches), 1)
        self.assertEqual(len(self.docs_fetches), 2)
        self.assertEqual({url for url, _, _ in self.benchmark_fetches}, self.b.ALLOWED_URLS)
        self.assertEqual(len(self.benchmark_fetches), len(self.b.ALLOWED_URLS))

    def test_explicit_cost_led_retains_legacy_automatic_saving_proposals(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        before = self.protected_bytes()
        rc, out, err = self.cli("propose", "--review", "--cost-led")
        self.assertEqual(rc, 0, out + err)
        doc = self.frozen(out)
        self.assertEqual(doc["policy"], "cost-led")
        self.assertEqual(set(doc["overrides"]), set(self.defaults))
        self.assertTrue(all(v["model"] == NEW for v in doc["overrides"].values()))
        self.assertIn("CHANGE proposed", out)
        self.assertEqual(self.protected_bytes(), before)

    def test_coder_offer_and_draft_require_the_exact_dated_board_pair(self):
        before = self.protected_bytes()
        board_url = BOARD_PAGE + ".md"
        pair = next(p for p in self.b.PAIRS if p["provider"] == "benchleader"
                    and {mid for mid, _ in p["models"]} == {SOL, NEW})
        values = dict(self.defaults["coder"], model=NEW)
        for candidate_effort, conflict, expected in (("xhigh", False, False), ("medium", False, True),
                                                     ("medium", True, False)):
            with self.subTest(candidate_effort=candidate_effort, conflict=conflict):
                self.benchmark_pages[board_url] = board_fixture((
                    (SOL, "medium", "71%", "2026-10-19"), (NEW, candidate_effort, "82%", "2026-11-05"),
                    (SONNET, "high", "68%", "2026-10-21"), (TERRA, "high", "79%", "2026-11-07")))
                if conflict:
                    self.benchmark_pages[pair["url"]] = comparison_fixture(pair, efforts=("medium", "medium"),
                        values=(("FrontierCode 2.0 (AA)", "Artificial Analysis", "71%", "65%"),))
                Path(self.paths.benchmarks).unlink(missing_ok=True)
                rows = self.rows(self.context())
                self.assertTrue(all(row["proposed"] is None for row in rows.values()))
                offers = [(row["key"], alt) for row in rows.values() for alt in row["alternatives"]]
                self.assertEqual([(key, alt["values"]) for key, alt in offers],
                                 [("coder", values)] if expected else [])
                if expected:
                    self.assertEqual(offers[0][1]["bases"], ["benchmark"])
                rc, out, err = self.cli("propose", "--review", "--draft", "--offline")
                self.assertEqual(rc, 0 if expected else 3, out + err)
                if not expected:
                    self.assertFalse(self.machine(out, "PROPOSAL"))
                else:
                    doc = self.frozen(out)
                    row = next(r for r in doc["draft"]["rows"] if r["route"] == "coder")
                    self.assertEqual((row["values"], row["basis"], row["decision"]), (values, "benchmark", "open"))
                    self.assertEqual(doc["selected"], [])
                    rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"])
                    self.assertEqual(rc, 4, out + err)
                self.assertEqual(self.protected_bytes(), before)

    def test_one_sided_board_discloses_missing_model_or_effort_in_draft_options(self):
        self.markdown = self.live_prices(new=5, cheap=15)
        coder = self.mod.ROUTES.index(self.mod.ROUTE_BY_KEY["coder"]) + 1
        current = (SOL, "medium", "71%", "2026-10-19")
        candidate = (NEW, "medium", "82%", "2026-11-05")
        before = self.protected_bytes()
        for missing, rows in ((NEW, (current, (NEW, "xhigh", "84%", "2026-11-06"))),
                              (SOL, (candidate,))):
            with self.subTest(missing=missing):
                Path(self.paths.benchmarks).unlink(missing_ok=True)
                self.benchmark_pages[BOARD_PAGE + ".md"] = board_fixture(rows)
                ctx = self.context()
                row = self.rows(ctx)["coder"]
                alt = next(a for a in row["alternatives"] if a["model"] == NEW)
                self.assertEqual(alt["bases"], ["saving"])
                self.assertEqual(alt["benchmark"]["counted"], [])
                entry = next(e for e in alt["benchmark"]["fresh"] if e["source_kind"] == "board")
                self.assertFalse(entry["setup_matches"])
                seen = SOL if missing == NEW else NEW
                self.assertEqual(entry["efforts"], {seen: "medium", missing: None})
                self.assertEqual(entry["requested_efforts"], {SOL: "medium", NEW: "medium"})
                metric, = entry["metrics"]
                self.assertEqual((metric["current"], metric["candidate"]),
                                 (71.0, None) if missing == NEW else (None, 82.0))
                self.assertFalse(metric["counted"])

                rc, out, err = self.cli("propose", "--review", "--draft", "--offline")
                self.assertEqual(rc, 0, out + err)
                doc = self.frozen(out)
                rc, out, err = self.cli("draft", "--proposal-id", doc["proposal_id"], "--do", "o %d" % coder)
                self.assertEqual(rc, 0, out + err)
                text = " ".join(out.split())
                self.assertIn(BOARD_PAGE, text)
                self.assertIn("%s: no usable row at this route's level 'medium'" % missing, text)
                self.assertIn("%s 'medium'" % seen, text)
                self.assertIn("nothing is compared for this route (context only", text)
                self.assertNotIn("compared at %s 'medium' vs %s 'medium'" % (SOL, NEW), text)
                self.assertNotIn("same levels as this route", text)
                self.assertEqual(self.protected_bytes(), before)

    def test_compact_first_has_scores_sources_setup_caveats_and_no_full_report(self):
        self.benchmark_efforts.update({SOL: "medium", NEW: "medium"})
        doc, out = self.offered()
        self.assertNotIn("===== Details (full report) =====", out)
        self.assertNotIn("Reasons and evidence:", out)
        self.assertNotIn("Official rates (Default tier", out)
        self.assertLess(out.index("Current routes"), out.index("Options —"))
        compact = " ".join(out.split())
        for text in ("BenchLeader", "BenchLM", "71%", "82%", "86%", "page updated 2026-11-16",
                     "compared at gpt-6.1-sol 'medium'", "reasoning effort and harness not stated",
                     "same levels as this route", "not independent confirmation", "no average, overall winner",
                     "not proof of", "different directions", "composite scores disagree",
                     "NOT comprehensive", "official $/1M", "not your bill",
                     "FrontierCode 2.0 [Artificial Analysis]", "results dated 2026-10-19 / 2026-11-05"):
            self.assertIn(text, compact)
        self.assertIn(BOARD_PAGE, out)
        for pair in self.b.PAIRS:
            self.assertIn(pair["page"], out)
        for route in self.mod.ROUTES:
            self.assertIn(route["label"], out)
        self.assertNotIn("irrelevant remote winner", out)
        self.assertNotIn("Synthetic fixture tasks", out)
        self.assertEqual(doc["format"], 5)
        self.assertIsNone(doc["draft"], "plain helper proposals retain explicit selection")
        self.assertIn("benchmarks", doc["digests"])

    def test_details_are_full_cached_read_only_and_match_numbering(self):
        doc, compact = self.offered()
        before, calls = self.whole_home(), list(self.benchmark_fetches)
        with mock.patch.object(self.mod, "refresh_pricing", side_effect=AssertionError("details fetched")), \
                mock.patch.object(self.mod, "_fetch_capability_bytes", side_effect=AssertionError("details fetched")), \
                mock.patch.object(self.b, "default_fetch", side_effect=AssertionError("details fetched")), \
                mock.patch.object(self.b, "_write_cache", side_effect=AssertionError("details wrote")):
            rc, out, err = self.cli("details", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("numbers below match it", out)
        self.assertIn("===== Details (full report) =====", out)
        self.assertIn("Reasons and evidence:", out)
        self.assertIn("sha256", out)
        self.assertIn("===== Recap", out)
        self.assertGreater(len(out), len(compact))
        self.assertEqual(self.machine(out, "PROPOSAL"), [])
        self.assertEqual(self.machine(out, "ALTERNATIVE"), [])
        self.assertEqual(self.whole_home(), before)
        self.assertEqual(self.benchmark_fetches, calls)
        rc, out, err = self.cli("propose", "--review", "--details")
        self.assertEqual(rc, 3, out + err)
        self.assertLess(out.index("Current routes"), out.index("===== Details (full report) ====="))

    def test_details_explain_test_review_limit_and_cite_non_offered_vendor_result(self):
        doc, _ = self.offered()
        self.assertFalse(any(a["route"] == "test-reviewer" for a in doc["alternatives"]))
        rc, out, err = self.cli("details", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 0, out + err)
        section = out.split("\n  test-reviewer: ", 1)[1].split("\n  task (built-in): ", 1)[0]
        section = " ".join(section.split())
        for token in ("nothing counts for the test-reviewer route",
                      "no reviewed benchmark measures test-coverage review",
                      "test-writing (SWE Atlas) and terminal (Terminal-Bench) scores are NOT test-review benchmarks",
                      "MultiAI", "Terminal-Bench 4.0", "43%", "41.8%", "OpenAI",
                      "vendor-reported, NOT independent", "published 2026-10-27",
                      "review on 2026-12-02", "same levels as this route", "never counted",
                      "https://multiai.co/blog/gpt-6-1-terra-vs-sonnet-5-5"):
            self.assertIn(token, section)
        self.assertIn("Artificial Analysis (states that it runs every evaluation independently)",
                      " ".join(out.split()))

    def test_details_on_expired_or_tampered_proposal_never_deletes_or_repairs_it(self):
        for failure in ("expired", "tampered"):
            with self.subTest(failure=failure):
                doc, _ = self.offered()
                if failure == "tampered":
                    doc["policy"] = "cost-led"
                    self.write_json(self.paths.proposal, doc)
                before = self.whole_home()
                rc, out, err = self.cli("details", "--proposal-id", doc["proposal_id"],
                                        now=NOW + 901 if failure == "expired" else NOW)
                self.assertEqual(rc, 0, out + err)
                self.assertIn("not used", out)
                self.assertEqual(self.whole_home(), before)

    def test_missing_optional_module_and_transport_error_leave_official_behavior_intact(self):
        before = self.protected_bytes()
        for failure in ("module", "transport"):
            with self.subTest(failure=failure):
                if failure == "module":
                    patch = mock.patch.object(self.mod, "load_benchmark_module",
                                              return_value=(None, "fixture module unavailable"))
                else:
                    Path(self.paths.benchmarks).unlink(missing_ok=True)
                    patch = mock.patch.object(self.mod, "BENCHMARK_FETCHER",
                                              side_effect=TimeoutError("fixture unavailable"))
                with patch:
                    rc, out, err = self.cli("propose", "--review")
                self.assertEqual(rc, 3, out + err)
                self.assertNotIn("PROPOSAL\t", out)
                self.assertIn("unavailable" if failure == "module" else "refresh(es) failed", out)
                self.assertEqual(self.protected_bytes(), before)

    def test_injected_pricing_without_benchmark_adapter_cannot_make_real_traffic(self):
        self.mod.BENCHMARK_FETCHER = None
        with mock.patch.object(self.b, "default_fetch") as transport:
            rc, out, err = self.cli("propose", "--review")
        self.assertEqual(rc, 3, out + err)
        transport.assert_not_called()
        self.assertIn("injected pricing transport has no comparison transport", out)
        self.assertFalse(Path(self.paths.benchmarks).exists())

    def test_offline_and_both_fetch_switches_prevent_benchmark_requests(self):
        self.context()
        self.benchmark_fetches.clear()
        for environment, flags in (({}, ("--offline",)),
                                   ({self.b.FETCH_ENV: "0"}, ()),
                                   ({"COPILOT_TASK_REPORT_PRICING_FETCH": "0"}, ())):
            with self.subTest(environment=environment, flags=flags):
                with mock.patch.dict(os.environ, environment):
                    before = Path(self.paths.benchmarks).read_bytes()
                    rc, out, err = self.cli("propose", "--review", *flags, now=NOW + 301)
                self.assertEqual(rc, 3, out + err)
                self.assertEqual(self.benchmark_fetches, [])
                self.assertEqual(Path(self.paths.benchmarks).read_bytes(), before)
                self.assertIn("6 of 6 reviewed live pages fresh", out)

    def test_stale_future_and_malformed_comparisons_cannot_offer_premium_options(self):
        for age in (DAY + 1, -1):
            with self.subTest(age=age):
                Path(self.paths.benchmarks).unlink(missing_ok=True)
                ctx = self.context(benchmark_age=age)
                self.assertTrue(all(not r["alternatives"] for r in self.rows(ctx).values()))
                rc, out, err = self.cli("propose", "--review", "--offline")
                self.assertEqual(rc, 3, out + err)
                self.assertNotIn("PROPOSAL\t", out)
                self.assertIn("stale/future-dated", out)
        Path(self.paths.benchmarks).write_text('{"schema_version":1,"schema_version":1}')
        rc, out, err = self.cli("propose", "--review", "--offline")
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("PROPOSAL\t", out)
        self.assertIn("cache is invalid", out)

    def test_benchmark_cannot_override_category_context_pins_price_or_exact_effort_gates(self):
        # Keep the coding role and model/effort pair, but request its optional
        # long context to exercise the extended-context eligibility gate too.
        original = self.routing.read_text()
        start, rest = original.split("  coder:\n", 1)
        coder, end = rest.split("  intermediate-coder:\n", 1)
        self.write(self.routing, start + "  coder:\n" + coder.replace("context_tier: default", "context_tier: long_context")
                   + "  intermediate-coder:\n" + end)
        self.assertTrue(any(a["model"] == NEW for a in self.rows(self.context())["coder"]["alternatives"]))
        for change in ("category", "task-area", "context", "effort", "price", "pin", "stale-docs", "unavailable"):
            with self.subTest(change=change):
                # Restore fixture inputs only; do not repair implementation state.
                self.config["verified_capabilities"]["models"][NEW] = {
                    "reasoning_levels": ["low", "medium", "high", "xhigh"]}
                self.config.pop("pins", None)
                self.doc_facts[NEW]["task_area"] = "Fixture coding"
                self.doc_facts[NEW]["one_million_context"] = "Supported"
                self.markdown = self.live_prices(new=12, cheap=15, new_long=18)
                self.catalog["expires_on"] = "2026-12-15"
                self.config["available_models"]["models"] = list(self.ids)
                if change == "category":
                    self.markdown = self.markdown.replace(
                        ("| %s | GA | Powerful" % NEW).encode(),
                        ("| %s | GA | Lightweight" % NEW).encode())
                elif change == "task-area":
                    self.doc_facts[NEW]["task_area"] = "Unrelated fixture area"
                elif change == "context":
                    self.doc_facts[NEW]["one_million_context"] = "Not supported"
                elif change == "effort":
                    self.config["verified_capabilities"]["models"][NEW]["reasoning_levels"] = ["low"]
                elif change == "price":
                    self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                              if not line.startswith(("| %s |" % NEW).encode()))
                elif change == "pin":
                    self.config["pins"] = {"coder": {"model": SOL}}
                elif change == "unavailable":
                    self.config["available_models"]["models"].remove(NEW)
                else:
                    self.catalog["expires_on"] = "2026-11-15"
                self.save_config()
                self.save_catalog()
                ctx = self.context({"supported_models": 4 * DAY, "model_comparison": 4 * DAY}
                                   if change == "stale-docs" else None)
                row = self.rows(ctx)["coder"]
                self.assertFalse(any(a["model"] == NEW for a in row["alternatives"]), row)
                self.assertIsNone(row["proposed"])

    def test_long_context_saving_requires_both_tiers_and_no_borrowed_coding_support(self):
        self.doc_facts[SOL]["copilot_cli_client"] = "Not included"
        self.markdown = self.live_prices(new=5, cheap=15, new_long=18)
        rows = self.rows(self.context())
        planner = next(a for a in rows["planner"]["alternatives"] if a["model"] == NEW)
        coder = next(a for a in rows["coder"]["alternatives"] if a["model"] == NEW)
        self.assertNotIn("saving", planner["bases"])
        self.assertEqual(planner["bases"], ["official"])
        self.assertEqual(planner["benchmark"]["verdict"], "none")
        self.assertIn("saving", coder["bases"])
        self.assertNotIn("benchmark", coder["bases"], "savings are not marketed as benchmark-backed")
        self.assertEqual(coder["benchmark"]["verdict"], "favours")
        self.assertEqual((planner["cost"], planner["long_cost"]), (5, 18))
        self.mod.number_alternatives(list(rows.values()))
        rendered = "\n".join(self.mod.render_options(self.mod.build_context(self.paths, NOW),
                                                    list(rows.values())))
        self.assertIn("above the long-context threshold $10.00 -> $18.00", rendered)
        self.assertIn("+$8.00/1M, +80%", rendered)

    def test_only_explicit_selection_changes_one_route_then_apply_and_replay_refuses(self):
        before = self.protected_bytes()
        doc, _ = self.offered()
        selected, out = self.select_option(doc, "coder")
        self.assertEqual(selected["route_changes"], ["coder"])
        self.assertEqual(selected["overrides"], {"coder": dict(self.defaults["coder"], model=NEW)})
        self.assertEqual(selected["created_epoch"], doc["created_epoch"])
        self.assertEqual(selected["expires_epoch"], doc["expires_epoch"])
        self.assertNotEqual(selected["seal"], doc["seal"])
        self.assertEqual(self.protected_bytes(), before)
        self.assertIn("costs MORE", out)
        fetched = (len(self.fetches), len(self.docs_fetches), len(self.benchmark_fetches))
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"], now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        state = self.read_json(self.paths.state)
        self.assertEqual(set(state["overrides"]), {"coder"})
        self.assertEqual(state["overrides"]["coder"]["model"], NEW)
        self.assertEqual(self.read_json(self.paths.user_config), self.config)
        self.assertEqual((len(self.fetches), len(self.docs_fetches), len(self.benchmark_fetches)), fetched)
        after = self.routing_bytes()
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"], now=NOW + 3)
        self.assertEqual(rc, 4, out + err)
        self.assertEqual(self.routing_bytes(), after)

    def test_selection_before_verification_only_selected_model_exact_level_questions(self):
        self.config.pop("available_models")
        self.config["verified_capabilities"]["models"].pop(NEW)
        self.save_config()
        before = self.protected_bytes()
        doc, out = self.offered()
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual(self.machine(out, "LEVEL"), [])
        selected, out = self.select_option(doc, "coder")
        self.assertEqual(self.machine(out, "CHECK"), [[NEW, "coder"]])
        self.assertEqual(self.machine(out, "LEVEL"), [[NEW, "medium"]])
        rc, out, err = self.cli("review", "--proposal-id", selected["proposal_id"],
                                "--available-all", now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual(self.machine(out, "LEVEL"), [[NEW, "medium"]])
        rc, out, err = self.cli("review", "--proposal-id", checked["proposal_id"],
                                "--level", NEW + ":medium=yes", now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        completed = self.frozen(out)
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", completed["proposal_id"], now=NOW + 3)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.user_config), self.config)
        self.assertFalse(Path(self.paths.verified).exists())

    def test_tentative_selection_cannot_apply_before_exact_verification(self):
        self.config.pop("available_models")
        self.save_config()
        doc, _ = self.offered()
        selected, _ = self.select_option(doc, "coder")
        before = self.protected_bytes()
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"])
        self.assertEqual(rc, 4, out + err)
        self.assertIn("not confirmed", err)
        self.assertEqual(self.protected_bytes(), before)

    def test_rejection_drops_selection_without_downgrade_or_replacing_with_cheapest(self):
        self.config.pop("available_models")
        self.config["verified_capabilities"]["models"].pop(NEW)
        self.save_config()
        before = self.protected_bytes()
        for rejection in ("availability", "effort"):
            with self.subTest(rejection=rejection):
                doc, _ = self.offered()
                selected, _ = self.select_option(doc, "coder")
                flags = ("--unavailable", NEW) if rejection == "availability" else (
                    "--available-all", "--level", NEW + ":medium=no")
                rc, out, err = self.cli("review", "--proposal-id", selected["proposal_id"],
                                        *flags, now=NOW + 1)
                self.assertEqual(rc, 3, out + err)
                if self.machine(out, "PROPOSAL"):
                    dropped = self.frozen(out)
                    self.assertEqual(dropped["selected"], [])
                    self.assertEqual(dropped["overrides"], {})
                self.assertIn("Dropped:", out)
                self.assertEqual(self.protected_bytes(), before)

    def test_benchmark_cache_changes_or_expiry_refuse_select_review_apply_without_fetch(self):
        for command in ("select", "review", "apply"):
            for mutation in ("metric", "identity", "expiry", "registry", "effort", "result-date"):
                with self.subTest(command=command, mutation=mutation):
                    self.config["available_models"] = {"verified_on": "2026-11-16", "models": self.ids}
                    if command == "review":
                        self.config.pop("available_models")
                    self.save_config()
                    Path(self.paths.benchmarks).unlink(missing_ok=True)
                    self.context(benchmark_age=DAY - 100 if mutation == "expiry" else 0)
                    doc, _ = self.offered("--offline")
                    if command in ("review", "apply"):
                        doc, _ = self.select_option(doc, "coder", now=NOW)
                    if mutation != "expiry":
                        cache = self.read_json(self.paths.benchmarks)
                        pid = self.b.BOARDS[0]["id"]
                        if mutation == "metric":
                            cache["records"][pid]["results"][NEW]["medium"]["value"] = 81
                        elif mutation == "identity":
                            cache["records"][pid]["url"] += "?changed"
                        elif mutation == "effort":
                            cache["records"][pid]["results"][NEW].pop("medium")
                        elif mutation == "result-date":
                            cache["records"][pid]["results"][NEW]["medium"]["published_on"] = "2026-10-20"
                        else:
                            cache["registry"] = "0" * 64
                        self.write_json(self.paths.benchmarks, cache)
                    before = self.protected_bytes()
                    calls = (len(self.fetches), len(self.docs_fetches), len(self.benchmark_fetches))
                    flags = ("--choose", "1") if command == "select" else (
                        ("--available-all",) if command == "review" else ())
                    rc, out, err = self.cli(command, "--proposal-id", doc["proposal_id"], *flags,
                                            now=NOW + 101 if mutation == "expiry" else NOW + 1)
                    self.assertEqual(rc, 4, out + err)
                    self.assertIn("changed", err)
                    self.assertEqual(self.protected_bytes(), before)
                    self.assertEqual((len(self.fetches), len(self.docs_fetches),
                                      len(self.benchmark_fetches)), calls)

    def test_counting_policy_change_invalidates_cached_proposal_without_fetch(self):
        doc, _ = self.offered()
        before = self.protected_bytes()
        requests = list(self.benchmark_fetches)
        with mock.patch.object(self.b, "RESULT_MAX_AGE_DAYS", self.b.RESULT_MAX_AGE_DAYS - 1):
            rc, out, err = self.cli("select", "--proposal-id", doc["proposal_id"], "--choose", "1")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("benchmarks changed", err)
        self.assertEqual(self.benchmark_fetches, requests)
        self.assertEqual(self.protected_bytes(), before)

    def test_tampered_policy_and_old_frozen_v3_are_refused(self):
        for mutation in ("policy", "v3"):
            with self.subTest(mutation=mutation):
                doc, _ = self.offered()
                if mutation == "policy":
                    doc["policy"] = "cost-led"
                else:
                    doc["format"] = 3
                self.write_json(self.paths.proposal, doc)
                before = self.protected_bytes()
                rc, out, err = self.cli("select", "--proposal-id", doc["proposal_id"], "--choose", "1")
                self.assertEqual(rc, 4, out + err)
                self.assertIn("altered" if mutation == "policy" else "older version", err)
                self.assertEqual(self.protected_bytes(), before)

    def test_frozen_workload_policy_change_refuses_even_when_equal_rates_hide_cost_difference(self):
        doc, _ = self.offered()
        doc, _ = self.select_option(doc, "coder")
        before = self.protected_bytes()
        changed_mix = (("input", 0.8), ("cached_input", 0.1), ("cache_write", 0.05), ("output", 0.05))
        with mock.patch.object(self.mod, "WORKLOAD_MIX", changed_mix):
            rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"], now=NOW + 2)
        self.assertEqual(rc, 4, out + err)
        self.assertEqual(self.protected_bytes(), before)

    def test_frozen_threshold_and_availability_age_changes_refuse_unchanged_route_decisions(self):
        # Neither change affects these fresh, benchmark-only fixtures; the
        # refusal must come from binding the policy, not changed winners.
        for name, value in (("MIN_SAVING_FRACTION", 0.2), ("AVAILABILITY_MAX_AGE_DAYS", 31)):
            with self.subTest(policy=name):
                doc, _ = self.offered()
                doc, _ = self.select_option(doc, "coder")
                before = self.protected_bytes()
                with mock.patch.object(self.mod, name, value):
                    rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"], now=NOW + 2)
                self.assertEqual(rc, 4, out + err)
                self.assertIn("economics changed", err)
                self.assertEqual(self.protected_bytes(), before)

    def test_terminal_color_is_localized_and_machine_lines_are_bare_exact(self):
        class TtyOutput(io.StringIO):
            def isatty(self):
                return True

        with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "NO_COLOR": "",
                                          self.mod.COLOR_ENV: "auto", "COLUMNS": "100"}):
            stream = TtyOutput()
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(io.StringIO()):
                rc = self.mod.main(["propose", "--review"], now=NOW)
        self.assertEqual(rc, 3, stream.getvalue())
        out = stream.getvalue()
        self.assertIn("\x1b[1;36m#", out)
        self.assertIn("\x1b[1;35mthird-party:", out)
        self.assertIn("\x1b[1;33mCaution:", out)
        self.assertIn("\x1b[0m", out)
        doc = self.frozen(out)
        actual = [line for line in out.splitlines()
                  if line.startswith(("REVIEW\t", "SELECTED\t", "ALTERNATIVE\t", "PROPOSAL\t"))]
        expected = ["REVIEW\tcomplete", "SELECTED\t0"]
        expected += ["ALTERNATIVE\t%d\t%s\t%s" % (a["n"], a["route"], a["values"]["model"])
                     for a in doc["alternatives"]]
        expected += ["PROPOSAL\t" + doc["proposal_id"]]
        self.assertEqual(actual, expected)
        self.assertNotIn("\x1b", "\n".join(actual))

    def test_no_color_dumb_and_nonterminal_have_no_ansi(self):
        for environment in ({"TERM": "xterm", "NO_COLOR": "1", self.mod.COLOR_ENV: "always"},
                            {"TERM": "dumb", "NO_COLOR": "", self.mod.COLOR_ENV: "always"},
                            {"TERM": "xterm", "NO_COLOR": "", self.mod.COLOR_ENV: "auto"},
                            {"TERM": "xterm", "NO_COLOR": "", self.mod.COLOR_ENV: "never"}):
            with self.subTest(environment=environment), mock.patch.dict(os.environ, environment):
                rc, out, err = self.cli("propose", "--review")
                self.assertEqual(rc, 3, out + err)
                self.assertNotIn("\x1b", out + err)

    def test_width_wraps_without_truncating_names_prices_or_source_urls(self):
        self.benchmark_efforts.update({"gpt-6.1-sol": "medium", NEW: "medium"})
        self.doc_facts[SOL]["copilot_cli_client"] = "Not included"
        for width in ("40", "80", "140"):
            with self.subTest(width=width), mock.patch.dict(os.environ, {"COLUMNS": width}):
                doc, out = self.offered()
                for model in (NEW, "gpt-6.1-sol", "claude-sonnet-5.5", "gpt-6.1-terra"):
                    self.assertIn(model, out)
                for text in ("$10.00", "$12.00", "$18.00"):
                    self.assertIn(text, out)
                for p in self.b.PAIRS:
                    self.assertIn(p["page"], out)
                self.assertNotIn("gpt-6.2-...", out)
                self.assertEqual(self.mod.term_width(), int(width))
        with mock.patch.dict(os.environ, {"COLUMNS": "1"}):
            self.assertEqual(self.mod.term_width(), 40)
        with mock.patch.dict(os.environ, {"COLUMNS": "1000"}):
            self.assertEqual(self.mod.term_width(), 140)

    def test_untrusted_cached_provenance_never_emits_terminal_controls_or_bidi(self):
        self.context()
        cache = self.read_json(self.paths.benchmarks)
        cache["records"][self.b.PAIRS[1]["id"]]["fetched_at"] = (
            "\x1b]8;;https://evil.invalid\x07forged\x1b]8;;\x07\u202e")
        self.write_json(self.paths.benchmarks, cache)
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            rc, out, err = self.cli("details")
        self.assertEqual(rc, 0, out + err)
        self.assertNotRegex(out, r"[\x1b\x00\u202a-\u202e\u2066-\u2069]")

    def test_mismatched_benchmark_does_not_block_independent_saving_or_official_option(self):
        self.benchmark_efforts.update({"gpt-6.1-sol": "max", NEW: "max"})
        self.benchmark_pages[BOARD_PAGE + ".md"] = b"leaderboard unavailable"
        for basis in ("saving", "official"):
            with self.subTest(basis=basis):
                self.markdown = self.live_prices(new=5 if basis == "saving" else 12, cheap=15)
                self.doc_facts["gpt-6.1-sol"]["copilot_cli_client"] = (
                    "Included" if basis == "saving" else "Not included")
                row = self.rows(self.context())["tester"]
                alt = next(a for a in row["alternatives"] if a["model"] == NEW)
                self.assertIn(basis, alt["bases"])
                self.assertNotIn("benchmark", alt["bases"])
                self.assertFalse(alt["benchmark"]["supports"])
                self.assertIsNone(row["proposed"])
                text = "\n".join(self.mod._bench_lines(alt, "xhigh", {}, "", 3))
                self.assertIn("setup differs", text)
                self.assertIn("context only", text)
                self.assertIn("compared at gpt-6.1-sol 'max'", text)
                self.assertNotIn("same levels as this route", text)

    def test_short_metrics_show_both_directions_and_exact_hidden_counts_per_source(self):
        for pair in self.b.PAIRS:
            if pair["provider"] == "benchleader":
                self.benchmark_pages[pair["url"]] = comparison_fixture(
                    pair, efforts=tuple(self.benchmark_efforts[mid] for mid, _ in pair["models"]), values=(
                        ("Terminal-Bench", "Terminal-Bench", "70%", "80%"),
                        ("Terminal-Bench 4.0 (AA)", "Artificial Analysis", "50%", "60%"),
                        ("Terminal-Bench 4.0 (Vals)", "Vals AI", "60%", "70%"),
                        ("FrontierCode 2.0 (AA)", "Artificial Analysis", "90%", "40%"),
                        ("SWE Atlas v1.1", "Scale AI SEAL", "90%", "50%"),
                        ("Coding score", "BenchLeader", "72", "72"),
                        ("Agents & tools score", "BenchLeader", "90", "n/a")))
            else:
                self.benchmark_pages[pair["url"]] = comparison_fixture(pair, values=(
                    ("Terminal-Bench 4.1", "86%", "70%"),
                    ("Terminal-Bench 4.0", "50%", "60%"),
                    ("FrontierCode 2.0", "70%", "70%")))
        ctx = self.context()
        alt = self.benchmark_alt(ctx, "gpt-6.1-sol", NEW, "xhigh", "xhigh")
        out = "\n".join(self.mod._bench_lines(alt, "xhigh", {}, "", 3))
        leader, lm = " ".join(out.split()).split("third-party: BenchLM", 1)
        self.assertIn("current gpt-6.1-sol 70% · option gpt-6.2-sol 80%", leader)
        self.assertIn("current gpt-6.1-sol 90% · option gpt-6.2-sol 40%", leader)
        self.assertIn("+4 more context-only metric(s)", leader)
        self.assertIn("1 higher for the current model, 2 higher for the option, 0 equal, 1 not comparable", leader)
        self.assertIn("current gpt-6.1-sol 86% · option gpt-6.2-sol 70%", lm)
        self.assertIn("current gpt-6.1-sol 50% · option gpt-6.2-sol 60%", lm)
        self.assertIn("+1 more context-only metric(s)", lm)
        self.assertIn("1 higher for the current model, 0 higher for the option, 0 equal, 0 not comparable", lm)
        self.assertIn("no overall winner", out)
        full = "\n".join(self.mod._bench_lines(alt, "xhigh", {}, "", None))
        self.assertIn("current gpt-6.1-sol 90% · option gpt-6.2-sol 50%", full)
        self.assertIn("not comparable: only one model has a value", full)
        self.assertNotIn("more context-only metric(s)", full)

    def test_reversed_pairs_have_independent_labels_prices_and_repeated_directed_notes(self):
        sonnet, terra = "claude-sonnet-5.5", "gpt-6.1-terra"
        self.markdown = b"\n".join(line.replace(b"$10", b"$5") if line.startswith(
            ("| %s |" % sonnet).encode()) else line for line in self.markdown.splitlines())
        # A separate official reason can offer the premium review option;
        # the listed coding/terminal scores can never offer it on review.
        self.doc_facts[sonnet]["one_million_context"] = "Not supported"
        ctx = self.context()
        all_rows = self.mod.evaluate(ctx)
        self.mod.number_alternatives(all_rows)
        rows = [r for r in all_rows if r["key"] in ("coder.small_casual", "reviewer", "test-reviewer")]
        text = "\n".join(self.mod.render_options(ctx, rows))
        self.assertIn("current %s 80%% · option %s 70%%" % (terra, sonnet), text)
        self.assertIn("current %s 70%% · option %s 80%%" % (sonnet, terra), text)
        self.assertIn("-$5.00/1M, -50%", text)
        self.assertIn("+$5.00/1M, +100%", text)
        forward_n = next(a["n"] for r in rows if r["key"] == "reviewer"
                         for a in r["alternatives"] if a["model"] == terra)
        last = text[text.index("#%d " % next(a["n"] for r in rows if r["key"] == "test-reviewer"
                                           for a in r["alternatives"] if a["model"] == terra)):]
        self.assertIn("same sources, same direction and levels (current %s -> option %s) as option #%d" %
                      (sonnet, terra, forward_n), " ".join(last.split()))
        for note in ("same levels as this route", "context only", "different directions",
                     "composite scores disagree", "caution:"):
            self.assertIn(note, last)

    def test_differing_route_effort_displays_its_own_setup_not_a_reused_reference(self):
        self.benchmark_pages[BOARD_PAGE + ".md"] = b"leaderboard unavailable"
        ctx = self.context()
        shown = {}
        first = self.benchmark_alt(ctx, "gpt-6.1-sol", NEW, "xhigh", "xhigh", 7)
        initial = "\n".join(self.mod._bench_lines(first, "xhigh", shown, "", 3))
        self.assertIn("same levels as this route", initial)
        later = self.benchmark_alt(ctx, "gpt-6.1-sol", NEW, "medium", "medium", 9)
        text = "\n".join(self.mod._bench_lines(later, "medium", shown, "", 3))
        self.assertNotIn("as option #7", text)
        self.assertIn("this route uses 'medium' -> 'medium'", text)
        self.assertIn("setup differs", text)
        self.assertNotIn("same levels as this route", text)
        for note in ("context only", "different directions", "composite scores disagree", "caution:"):
            self.assertIn(note, text)

    def test_same_model_alignment_is_explicit_and_removes_default_override_only_after_apply(self):
        old = self.install_managed_drift()
        before = self.protected_bytes()
        doc, out = self.offered()
        self.assertEqual(doc["selected"], [])
        self.assertEqual(doc["overrides"], {"planner": old})
        self.assertEqual(doc["route_changes"], [])
        self.assertIn("drift:", out)
        self.assertIn("same model", out)
        self.assertEqual(self.protected_bytes(), before)
        detail_before = self.whole_home()
        rc, details, err = self.cli("details", "--proposal-id", doc["proposal_id"])
        self.assertEqual(rc, 0, details + err)
        self.assertEqual(self.whole_home(), detail_before)
        selected, _ = self.select_option(doc, "planner", model=old["model"])
        self.assertEqual(selected["overrides"], {})
        self.assertEqual(selected["route_changes"], ["planner"])
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", selected["proposal_id"], now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.state)["overrides"], {})
        self.assertFalse(Path(self.paths.instructions).exists())
        self.assertFalse(Path(self.paths.effective).exists())
        rc, live, err = self.cli("status", "--instructions")
        self.assertEqual(rc, 0, live + err)
        self.assertEqual(self.live_routes(live)["planner"], self.defaults["planner"])
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["unrelated-agent"],
                         {"model": "human-choice"})

    def test_same_model_alignment_checks_selected_exact_level_and_keeps_nondefault_model(self):
        old = self.install_managed_drift(model=NEW)
        self.config.pop("available_models")
        self.config["verified_capabilities"]["models"].pop(NEW)
        self.save_config()
        before = self.protected_bytes()
        doc, _ = self.offered()
        selected, out = self.select_option(doc, "planner", model=NEW)
        self.assertEqual(selected["overrides"]["planner"], dict(self.defaults["planner"], model=NEW))
        self.assertEqual(self.machine(out, "CHECK"), [[NEW, "planner"]])
        self.assertEqual(self.machine(out, "LEVEL"), [[NEW, "medium"]])
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.cli("review", "--proposal-id", selected["proposal_id"], "--available-all",
                                "--level", NEW + ":medium=yes", now=NOW + 1)
        self.assertEqual(rc, 0, out + err)
        checked = self.frozen(out)
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertEqual(self.protected_bytes(), before)
        rc, out, err = self.cli("apply", "--proposal-id", checked["proposal_id"], now=NOW + 2)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.effective)["routes"]["planner"]["values"],
                         dict(self.defaults["planner"], model=NEW))
        self.assertEqual(self.read_json(self.paths.user_config), self.config)
        self.assertNotEqual(old, self.read_json(self.paths.effective)["routes"]["planner"]["values"])

    def test_denied_alignment_never_downgrades_or_selects_a_cheaper_replacement(self):
        for answer in ("availability", "level"):
            with self.subTest(answer=answer):
                old = self.install_managed_drift(model=NEW)
                self.config.pop("available_models", None)
                self.config["verified_capabilities"]["models"].pop(NEW, None)
                self.save_config()
                before = self.protected_bytes()
                doc, _ = self.offered()
                doc, _ = self.select_option(doc, "planner", model=NEW)
                flags = ("--unavailable", NEW) if answer == "availability" else (
                    "--available-all", "--level", NEW + ":medium=no")
                rc, out, err = self.cli("review", "--proposal-id", doc["proposal_id"], *flags, now=NOW + 1)
                self.assertEqual(rc, 3, out + err)
                self.assertIn("Dropped:", out)
                if self.machine(out, "PROPOSAL"):
                    refused = self.frozen(out)
                    self.assertEqual(refused["selected"], [])
                    self.assertEqual(refused["overrides"], {"planner": old})
                    self.assertEqual(refused["route_changes"], [])
                self.assertEqual(self.protected_bytes(), before)

    def test_pinned_drift_is_never_offered_or_changed(self):
        for pin in ("user-config", "native"):
            with self.subTest(pin=pin):
                self.config.pop("pins", None)
                self.save_config()
                self.install_managed_drift()
                if pin == "user-config":
                    self.config["pins"] = {"planner": {"reasoning_effort": "high"}}
                    self.save_config()
                else:
                    settings = self.read_json(self.paths.settings)
                    settings["subagents"]["agents"]["planner"]["effortLevel"] = "high"
                    self.write_json(self.paths.settings, settings)
                ctx = self.mod.build_context(self.paths, NOW)
                row = self.rows(ctx)["planner"]
                self.assertEqual(row["alternatives"], [])
                self.assertIsNone(row["proposed"])
                self.assertIn("pinned by you", row["reason"])
                self.assertEqual(row["current"]["reasoning_effort"], "high")
                before = self.protected_bytes()
                rc, out, err = self.cli("propose", "--review", "--offline")
                self.assertEqual(rc, 0, out + err)
                self.assertIn("generated routing files are out of sync", out)
                doc = self.frozen(out)
                self.assertEqual(doc["policy"], "balanced")
                self.assertEqual(doc["selected"], [])
                self.assertEqual(doc["route_changes"], [])
                self.assertFalse(any(a["route"] == "planner" for a in doc["alternatives"]))
                self.assertEqual(self.protected_bytes(), before)

    def test_blocked_alignment_discloses_drift_and_preserves_current_values(self):
        for gate in ("effort", "context", "price"):
            with self.subTest(gate=gate):
                base = self.defaults["planner"]["model"]
                self.config["verified_capabilities"]["models"][base] = {
                    "reasoning_levels": ["low", "medium", "high", "xhigh"]}
                self.doc_facts[base]["one_million_context"] = "Supported"
                self.markdown = self.live_prices(new=12, cheap=15, new_long=18)
                old = self.install_managed_drift()
                if gate == "effort":
                    self.config["verified_capabilities"]["models"][base]["reasoning_levels"] = ["low"]
                    self.save_config()
                elif gate == "context":
                    self.doc_facts[base]["one_million_context"] = "Not supported"
                    self.seed_docs()
                else:
                    self.markdown = b"\n".join(line for line in self.markdown.splitlines()
                                              if not line.startswith(("| %s |" % base).encode()))
                    self.seed_cache()
                before = self.protected_bytes()
                rc, out, err = self.cli("propose", "--offline")
                self.assertEqual(rc, 3, out + err)
                row = self.rows(self.mod.build_context(self.paths, NOW))["planner"]
                self.assertFalse(any("alignment" in a["bases"] for a in row["alternatives"]))
                self.assertIn("drift:", out)
                self.assertIn("no correction can be offered right now", out)
                self.assertEqual(self.protected_bytes(), before)
                self.assertEqual(self.read_json(self.paths.state)["overrides"]["planner"], old)

    def test_alignment_basis_is_part_of_frozen_evidence(self):
        self.install_managed_drift()
        doc, _ = self.offered()
        doc, _ = self.select_option(doc, "planner", model=self.defaults["planner"]["model"])
        before = self.protected_bytes()
        original = self.mod.evaluate

        def altered_basis(ctx):
            rows = original(ctx)
            for row in rows:
                for alt in row["alternatives"]:
                    if "alignment" in alt["bases"]:
                        alt["bases"] = []
            return rows

        with mock.patch.object(self.mod, "evaluate", side_effect=altered_basis):
            rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"], now=NOW + 1)
        self.assertEqual(rc, 4, out + err)
        self.assertIn("evidence", err)
        self.assertEqual(self.protected_bytes(), before)


class TestDraftMapping(LiveRefreshCase):
    """The balanced p transaction, using real parsers and synthetic transport.

    Stable table rows are ROUTES order, not the renumberable option numbers.
    All writes and availability answers stay inside the temporary HOME.
    """

    TEST_POLICY = None
    TEST_DETAILS = False
    machine = TestProposalScopedReview.machine
    frozen = TestProposalScopedReview.frozen
    protected_bytes = TestProposalScopedReview.protected_bytes
    whole_home = TestBalancedBenchmarkRefresh.whole_home

    def setUp(self):
        super().setUp()
        self.config.pop("available_models")
        self.save_config()
        self.markdown = self.live_prices(new=5, cheap=6)
        self.b, error = self.mod.load_benchmark_module()
        self.assertIsNone(error)
        self.benchmark_fetches = []
        self.benchmark_pages = {}
        self.mod.BENCHMARK_FETCHER = self.fetch_benchmarks
        self.before = self.protected_bytes()
        self.clock = NOW

    def fetch_benchmarks(self, url, timeout, max_bytes):
        self.benchmark_fetches.append(url)
        if url == BOARD_PAGE + ".md":
            # Keep these transaction tests price-led; no shipped route runs
            # these two models at max, unlike the focused policy cases.
            return board_fixture(((SOL, "max", "70%", "2026-10-19"), (NEW, "max", "80%", "2026-11-05")))
        if url == TERMINAL_BOARD_PAGE + ".md":
            return self.benchmark_pages.get(url, board_fixture(
                ((OPUS, "high", "56%", "2026-10-19"),), terminal=True))
        pair = next(p for p in self.b.PAIRS if p["url"] == url)
        # Other/unspecified effort is context only, not evidence of quality.
        return self.benchmark_pages.get(url, comparison_fixture(pair, efforts=("max", "max")))

    def draft(self):
        rc, out, err = self.cli("propose", "--review", "--draft")
        self.assertEqual(rc, 0, out + err)
        doc = self.frozen(out)
        self.assertEqual(doc["format"], 5)
        self.assertEqual(doc["policy"], "balanced")
        self.assertEqual(self.protected_bytes(), self.before)
        return doc, out

    def step(self, doc, command, expected_rc=0):
        self.clock += 1
        rc, out, err = self.cli("draft", "--proposal-id", doc["proposal_id"],
                                "--do", command, now=self.clock)
        self.assertEqual(rc, expected_rc, out + err)
        self.assertEqual(self.protected_bytes(), self.before)
        return (self.frozen(out) if self.machine(out, "PROPOSAL") else None), out

    def answer(self, doc, *args):
        self.clock += 1
        rc, out, err = self.cli("review", "--proposal-id", doc["proposal_id"],
                                *args, now=self.clock)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.protected_bytes(), self.before)
        return self.frozen(out), out

    def row(self, doc, route):
        return next(r for r in doc["draft"]["rows"] if r["route"] == route)

    def index(self, route):
        return next(i for i, r in enumerate(self.mod.ROUTES, 1) if r["key"] == route)

    def calls(self):
        return (list(self.fetches), list(self.docs_fetches), list(self.benchmark_fetches))

    def test_historical_display_does_not_change_frozen_draft_or_evidence(self):
        first, first_out = self.draft()
        report_path = Path(self.pricing.TASKS_DIR) / "private-task-identifier.json"
        report = {"totals": {"call_count": 1}, "attribution": {
            "schema_version": 2, "legacy": {}, "unknown": {}, "observed_invocations": {},
            "attributed": {"private-agent-identifier": {
                "usage": {"call_count": 1}, "official_cost": {
                    "priced_calls": 1, "unpriced_calls": 0, "usd": 3}}}}}
        self.write_json(report_path, report)
        before = report_path.read_bytes()
        second, out = self.draft()
        self.assertIn("other / main session: $3.0000", out)
        self.assertNotIn("private-task-identifier", out)
        self.assertNotIn("private-agent-identifier", out)
        self.assertEqual(report_path.read_bytes(), before)
        for field in ("draft", "digests", "evidence_digest", "selected", "overrides", "route_changes"):
            self.assertEqual(first[field], second[field], field)
        for marker in ("DRAFT", "CHECK", "LEVEL", "REVIEW", "SELECTED", "ALTERNATIVE", "VERIFY"):
            self.assertEqual(self.machine(first_out, marker), self.machine(out, marker), marker)

    def assert_original(self, first, doc, evidence=True):
        for field in ("created_epoch", "expires_epoch", "digests", "snapshot_id"):
            self.assertEqual(first[field], doc[field], field)
        if evidence:
            self.assertEqual(first["evidence_digest"], doc["evidence_digest"])

    def test_first_draft_is_unselected_full_numbered_mapping_before_any_check(self):
        doc, out = self.draft()
        self.assertEqual(doc["selected"], [])
        self.assertEqual(doc["overrides"], {})
        self.assertEqual(doc["route_changes"], [])
        self.assertEqual(self.machine(out, "DRAFT"), [["choose", "11", "0"]])
        for marker in ("CHECK", "LEVEL", "REVIEW", "SELECTED", "ALTERNATIVE", "VERIFY"):
            self.assertEqual(self.machine(out, marker), [], marker)
        section = out.split("Draft mapping — every route", 1)[1].split("Why (short", 1)[0]
        for i, route in enumerate(self.mod.ROUTES, 1):
            self.assertRegex(section, r"(?m)^\s+%d\s+%s\b" % (i, route["key"].replace(".", r"\.")))
        # Unspecified width may use a wide native table; narrower terminals
        # currently use blocks. Validate the actual model/price cells here,
        # leaving the explicit user table requirement to the next test.
        self.assertIn("gpt-6-luna", section)
        self.assertIn(NEW, section)
        self.assertIn("10.00", section)
        self.assertIn("5.00", section)
        self.assertLess(out.index("Draft mapping — every route"), out.index("a = accept all"))
        self.assertIn("Savings (price only)", out)
        self.assertIn("NOT a quality claim", out)
        pricing, docs, benchmarks = self.calls()
        self.assertEqual((len(pricing), len(docs)), (1, 2))
        self.assertCountEqual(benchmarks, APPROVED_BENCHMARK_URLS)

    def test_requested_mapping_is_rendered_as_a_table_not_only_route_blocks(self):
        # User requested a mapping table BEFORE choice, not just a heading
        # that calls individually wrapped blocks a table.
        with mock.patch.dict(os.environ, {"COLUMNS": "140"}):
            _, out = self.draft()
        section = out.split("Draft mapping — every route", 1)[1].split("Why (short", 1)[0]
        self.assertRegex(section, r"(?m)^\s*#\s+Route\s+Current\s+Draft\s+")

    def test_wrapped_table_preserves_cells_width_and_alignment_with_color(self):
        tables = []
        for color in ("never", "always"):
            with self.subTest(color=color), mock.patch.dict(os.environ, {
                "COLUMNS": "140", "TERM": "xterm", "NO_COLOR": "",
                self.mod.COLOR_ENV: color,
            }):
                _, out = self.draft()
                if color == "always":
                    self.assertIn("\x1b[", out)
                else:
                    self.assertNotIn("\x1b", out)
                plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
                section = plain.split("Draft mapping — every route", 1)[1].split("Why (short", 1)[0]
                lines = section.splitlines()
                header_index = next(i for i, line in enumerate(lines) if re.match(r"^\s*#\s+Route\s+", line))
                header = lines[header_index]
                headers = ("#", "Route", "Current", "Draft", "$/1M", "Basis", "Opt", "Status")
                starts = [header.index(h) for h in headers]
                groups = []
                for line in lines[header_index + 2:]:
                    if not line.strip():
                        continue
                    self.assertLessEqual(len(line), 140, line)
                    if line[starts[0]:starts[1]].strip():
                        groups.append([])
                    self.assertTrue(groups, line)
                    groups[-1].append([
                        line[start:starts[c + 1] if c + 1 < len(starts) else None].strip()
                        for c, start in enumerate(starts)
                    ])
                self.assertEqual(len(groups), 11)
                self.assertTrue(any(len(group) > 1 for group in groups), "fixture must exercise wrapping")
                for i, (route, group) in enumerate(zip(self.mod.ROUTES, groups), 1):
                    cells = [" ".join(line[c] for line in group if line[c]) for c in range(len(headers))]
                    values = self.defaults[route["key"]]
                    suffix = " long" if values["context_tier"] == "long_context" else ""
                    self.assertEqual(cells, [
                        str(i), route["key"], "%s %s%s" % (values["model"], values["reasoning_effort"], suffix),
                        "%s %s%s" % (NEW, values["reasoning_effort"], suffix),
                        "10.00 -> 5.00 (-50%)", "Savings (price only)", "2", "draft · check /model",
                    ])
                    for c in (0, 1, 2, 3, 6):
                        self.assertTrue(all(not line[c] for line in group[1:]),
                                        "identity/option columns must not wrap")
                tables.append(lines[header_index:])
                self.assertLess(plain.index("Draft mapping — every route"), plain.index("a = accept all"))
                self.assertIn("blended assumption", " ".join(plain.split()))
                for line in out.splitlines():
                    if line.startswith(("DRAFT\t", "PROPOSAL\t")):
                        self.assertNotIn("\x1b", line)
        self.assertEqual(tables[0], tables[1], "ANSI styling must not alter visible column padding")

    def test_narrow_fallback_keeps_every_route_and_untruncated_model_identity(self):
        with mock.patch.dict(os.environ, {"COLUMNS": "80", self.mod.COLOR_ENV: "never"}):
            _, out = self.draft()
        section = out.split("Draft mapping — every route", 1)[1].split("Why (short", 1)[0]
        self.assertNotRegex(section, r"(?m)^\s*#\s+Route\s+Current\s+Draft\s+")
        self.assertIn("now:", section)
        self.assertIn("draft:", section)
        for i, route in enumerate(self.mod.ROUTES, 1):
            self.assertRegex(section, r"(?m)^\s+%d\s+%s\b" % (i, re.escape(route["key"])))
            self.assertIn(self.defaults[route["key"]]["model"], section)
        self.assertIn(NEW, section)
        self.assertLess(out.index("Draft mapping — every route"), out.index("a = accept all"))

    def test_zero_accepted_final_is_real_generated_routing_reconciliation_not_verification(self):
        # Start from the existing test-owned managed-state fixture, then
        # make a native effort pin that leaves the generated files stale.
        TestBalancedBenchmarkRefresh.install_managed_drift(self)
        settings = self.read_json(self.paths.settings)
        settings["subagents"]["agents"]["planner"]["effortLevel"] = "high"
        self.write_json(self.paths.settings, settings)
        self.before = self.protected_bytes()
        doc, _ = self.draft()
        doc, _ = self.step(doc, "k 1,2,3,4,5,6,7,8,9,10,11")
        final, out = self.step(doc, "a")
        self.assertEqual(self.machine(out, "DRAFT"), [["final", "0", "0"]])
        self.assertEqual(self.machine(out, "REVIEW"), [["complete"]])
        self.assertEqual(self.machine(out, "SELECTED"), [["0"]])
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assertEqual(final["route_changes"], [])
        self.assertIn("yes re-syncs them", out)
        rc, out, err = self.cli("apply", "--proposal-id", final["proposal_id"], now=self.clock + 1)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["planner"]["effortLevel"],
                         "high")
        # Generated routing intentionally does not freeze native pin values:
        # null/OMIT delegates the field to the live setting asserted above.
        self.assertIsNone(self.read_json(self.paths.effective)["routes"]["planner"]["values"]["reasoning_effort"])
        rc, live, err = self.cli("status", "--instructions", now=self.clock + 1)
        self.assertEqual(rc, 0, live + err)
        self.assertEqual(self.live_routes(live)["planner"]["reasoning_effort"], "OMIT")

    def test_accept_all_then_verify_and_apply_only_after_separate_confirmation(self):
        first, _ = self.draft()
        accepted, out = self.step(first, "a")
        self.assertEqual(self.machine(out, "DRAFT"), [["verify", "0", "11"]])
        self.assertEqual(set(accepted["route_changes"]), set(self.defaults))
        self.assertEqual(self.machine(out, "CHECK"), [[NEW, ",".join(self.defaults)]])
        self.assertEqual(self.machine(out, "LEVEL"), [])
        calls = self.calls()
        checked, out = self.answer(accepted, "--available-all")
        self.assertEqual(self.machine(out, "DRAFT"), [["final", "0", "11"]])
        self.assertEqual(self.machine(out, "CHECK"), [])
        self.assert_original(first, checked, evidence=False)
        rc, out, err = self.cli("apply", "--proposal-id", checked["proposal_id"], now=self.clock + 1)
        self.assertEqual(rc, 0, out + err)
        live = self.read_json(self.paths.effective)["routes"]
        for key in self.defaults:
            self.assertEqual(live[key]["values"], dict(self.defaults[key], model=NEW))
        self.assertEqual(self.calls(), calls)
        self.assertFalse(Path(self.paths.verified).exists())
        self.assertEqual(self.read_json(self.paths.user_config), self.config)
        self.assertEqual(self.read_json(self.paths.settings)["subagents"]["agents"]["unrelated-agent"],
                         {"model": "human-choice"})

    def test_partial_accept_edit_withdraw_and_apply_preserves_other_accepted_row(self):
        first, _ = self.draft()
        a, b = self.index("planner"), self.index("tester")
        selected, out = self.step(first, "a %d,%d" % (a, b))
        self.assertEqual(self.machine(out, "DRAFT"), [["verify", "0", "2"]])
        self.assertEqual(self.row(selected, "coder")["decision"], "kept")
        checked, _ = self.answer(selected, "--available-all")
        edit, _ = self.step(checked, "e")
        self.assertEqual(self.row(edit, "tester"), self.row(checked, "tester"))
        withdrawn, _ = self.step(edit, "k %d" % a)
        self.assertEqual(self.row(withdrawn, "planner")["decision"], "kept")
        final, out = self.step(withdrawn, "a")
        self.assertEqual(self.machine(out, "DRAFT"), [["final", "0", "1"]])
        self.assertEqual(final["route_changes"], ["tester"])
        self.assertEqual(final["review"], checked["review"])
        self.assert_original(first, final, evidence=False)
        rc, out, err = self.cli("apply", "--proposal-id", final["proposal_id"], now=self.clock + 1)
        self.assertEqual(rc, 0, out + err)
        routes = self.read_json(self.paths.effective)["routes"]
        self.assertEqual(routes["tester"]["values"], dict(self.defaults["tester"], model=NEW))
        self.assertEqual(routes["planner"]["values"], self.defaults["planner"])
        self.assertEqual(routes["coder"]["values"], self.defaults["coder"])

    def test_reproposal_remembers_exact_subset_preserves_approval_and_exhausts(self):
        first, _ = self.draft()
        checked, _ = self.step(first, "a")
        checked, _ = self.answer(checked, "--available-all")
        edit, _ = self.step(checked, "e")
        keep = self.row(edit, "tester")
        calls = self.calls()
        second, _ = self.step(edit, "r 1,3")
        self.assertEqual(second["draft"]["subset"], [1, 3])
        self.assertEqual(self.row(second, "tester"), keep)
        for i in (1, 3):
            self.assertEqual(second["draft"]["rows"][i - 1]["values"]["model"], CHEAP)
            self.assertEqual(second["draft"]["rows"][i - 1]["decision"], "open")
        exhausted, out = self.step(second, "r")
        for i in (1, 3):
            self.assertIsNone(exhausted["draft"]["rows"][i - 1]["values"])
            self.assertEqual(exhausted["draft"]["rows"][i - 1]["flag"], "exhausted")
        self.assertIn("no further recommendable candidate", out)
        self.assertEqual(self.row(exhausted, "tester"), keep)
        self.assertEqual(exhausted["review"], checked["review"])
        third, _ = self.step(exhausted, "r 2")
        self.assertEqual(third["draft"]["subset"], [2])
        fourth, _ = self.step(third, "r")
        self.assertEqual(fourth["draft"]["rows"][1]["flag"], "exhausted")
        self.assert_original(first, fourth, evidence=False)
        self.assertEqual(self.calls(), calls)

    def test_invalid_commands_are_effect_free_and_inspection_is_read_only(self):
        doc, _ = self.draft()
        for command in ("r", "k", "a 0", "a 12", "a 1,1", "o 1.99", "e", "yes",
                        "r 01", "o 1,2", "a; echo unsafe", "r " + "1" * 65):
            with self.subTest(command=command):
                before = self.whole_home()
                same, out = self.step(doc, command, expected_rc=5)
                self.assertEqual(same, doc)
                self.assertEqual(self.whole_home(), before)
                self.assertIn("Not accepted:", out)
        for command in ("o", "o 3"):
            with self.subTest(command=command):
                before = self.whole_home()
                same, out = self.step(doc, command)
                self.assertEqual(same, doc)
                self.assertEqual(self.whole_home(), before)
                self.assertIn("o ROW.K", out)
                self.assertEqual(self.machine(out, "ALTERNATIVE"), [])
                if command == "o 3":
                    self.assertIn("https://www.benchleader.com/compare/gpt-6-1-sol-vs-gpt-6-2-sol", out)
        picked, _ = self.step(doc, "o 3.2")
        self.assertEqual(picked["draft"]["rows"][2]["values"]["model"], CHEAP)
        self.assertEqual(picked["draft"]["rows"][2]["decision"], "open")

    def test_keep_everything_then_accept_is_noop_and_removes_proposal(self):
        doc, _ = self.draft()
        doc, _ = self.step(doc, "k 1,2,3,4,5,6,7,8,9,10,11")
        final, out = self.step(doc, "a", expected_rc=3)
        self.assertIsNone(final)
        self.assertEqual(self.machine(out, "DRAFT"), [["none", "0", "0"]])
        self.assertIn("Final effective routing", out)
        self.assertFalse(Path(self.paths.proposal).exists())

    def test_direct_apply_and_review_and_legacy_select_cannot_bypass_draft_acceptance(self):
        for phase in ("choose", "verify"):
            with self.subTest(phase=phase):
                doc, _ = self.draft()
                if phase == "verify":
                    doc, _ = self.step(doc, "a")
                rc, out, err = self.cli("apply", "--proposal-id", doc["proposal_id"])
                self.assertEqual(rc, 4, out + err)
                self.assertIn("not been accepted" if phase == "choose" else "not confirmed", err)
                self.assertEqual(self.protected_bytes(), self.before)
        doc, _ = self.draft()
        for command, args in (("review", ("--available-all",)), ("select", ("--choose", "1"))):
            with self.subTest(command=command):
                rc, out, err = self.cli(command, "--proposal-id", doc["proposal_id"], *args)
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(self.protected_bytes(), self.before)

    def test_shared_model_no_replaces_all_using_rows_only_and_reaccepts_replacements(self):
        doc, _ = self.draft()
        # Row 1 explicitly uses the second candidate; all other rows use NEW.
        doc, _ = self.step(doc, "o 1.2")
        doc, _ = self.step(doc, "a")
        survivor = doc["draft"]["rows"][0]
        calls = self.calls()
        revised, out = self.answer(doc, "--unavailable", NEW)
        self.assertEqual(revised["draft"]["rows"][0], survivor)
        self.assertEqual(revised["review"]["available"], [CHEAP])
        self.assertEqual(revised["review"]["rejected"], [NEW])
        self.assertEqual(self.machine(out, "DRAFT"), [["choose", "10", "1"]])
        for row in revised["draft"]["rows"][1:]:
            self.assertEqual(row["values"]["model"], CHEAP)
            self.assertEqual(row["decision"], "open")
        self.assertTrue(all(a["values"]["model"] != NEW for a in revised["alternatives"]))
        accepted, out = self.step(revised, "a")
        self.assertEqual(self.machine(out, "DRAFT"), [["final", "0", "11"]])
        self.assertEqual(self.machine(out, "CHECK"), [], "CHEAP was already checked")
        self.assertEqual(self.calls(), calls)
        self.assert_original(doc, accepted, evidence=False)

    def test_effort_no_only_redrafts_matching_pair_and_preserves_other_yes_answers(self):
        self.config["verified_capabilities"]["models"].pop(NEW)
        self.save_config()
        self.before = self.protected_bytes()
        doc, _ = self.draft()
        doc, out = self.step(doc, "a")
        levels = self.machine(out, "LEVEL")
        self.assertEqual({p[1] for p in levels}, {"low", "medium", "high", "xhigh"})
        flags = ["--available-all"]
        for mid, effort in levels:
            flags += ["--level", "%s:%s=%s" % (mid, effort, "no" if effort == "xhigh" else "yes")]
        revised, out = self.answer(doc, *flags)
        tester = self.row(revised, "tester")
        self.assertEqual(tester["values"], dict(self.defaults["tester"], model=CHEAP))
        self.assertEqual(tester["decision"], "open")
        for row in revised["draft"]["rows"]:
            if row["route"] != "tester":
                self.assertEqual(row, self.row(doc, row["route"]))
        self.assertEqual(revised["review"]["levels"][NEW]["medium"], True)
        self.assertEqual(revised["review"]["levels"][NEW]["xhigh"], False)
        doc, out = self.step(revised, "a")
        self.assertEqual(self.machine(out, "CHECK"), [[CHEAP, "tester"]])
        final, out = self.answer(doc, "--available-all")
        self.assertEqual(self.machine(out, "DRAFT"), [["final", "0", "11"]])

    def test_details_uses_cache_and_is_read_only_even_with_tampered_or_expired_draft(self):
        doc, _ = self.draft()
        calls = self.calls()
        for kind in ("valid", "tamper", "expired"):
            with self.subTest(kind=kind):
                saved = copy.deepcopy(doc)
                if kind == "tamper":
                    saved["draft"]["rows"][0]["decision"] = "accepted"
                self.write_json(self.paths.proposal, saved)
                before = self.whole_home()
                rc, out, err = self.cli("details", "--proposal-id", doc["proposal_id"],
                                        now=NOW + 901 if kind == "expired" else NOW)
                self.assertEqual(rc, 0, out + err)
                self.assertIn("===== Details (full report) =====", out)
                self.assertEqual(self.whole_home(), before)
                self.assertEqual(self.calls(), calls)
                self.assertEqual(self.machine(out, "PROPOSAL"), [])

    def test_superseded_stale_expired_and_tampered_drafts_refuse_without_fetch_or_routing_write(self):
        for kind in ("superseded", "settings", "pricing", "benchmarks", "tamper", "expiry"):
            with self.subTest(kind=kind):
                doc, _ = self.draft()
                calls = self.calls()
                if kind == "superseded":
                    self.step(doc, "r 1")
                elif kind == "settings":
                    self.write_json(self.paths.settings, dict(self.initial_settings, theme="changed"))
                elif kind in ("pricing", "benchmarks"):
                    path = self.pricing.official_pricing_cache_path() if kind == "pricing" else self.paths.benchmarks
                    self.write_json(path, {})
                elif kind == "tamper":
                    doc["draft"]["subset"] = [1]
                    self.write_json(self.paths.proposal, doc)
                before = self.protected_bytes()
                rc, out, err = self.cli("draft", "--proposal-id", doc["proposal_id"], "--do", "a",
                                        now=NOW + 901 if kind == "expiry" else self.clock)
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(self.protected_bytes(), before)
                self.assertEqual(self.calls(), calls)
                # Restore test-owned inputs for the next independent case.
                self.write_json(self.paths.settings, self.initial_settings)
                self.before = self.protected_bytes()

    def test_signed_inconsistent_draft_or_selection_fails_closed(self):
        mutations = (
            ("old-10-row-inventory", lambda d: d["draft"]["rows"].remove(self.row(d, "intermediate-coder"))),
            ("accepted-no-selection", lambda d: d["draft"]["rows"][0].update(decision="accepted")),
            ("open-confirm", lambda d: d["draft"].update(phase="confirm")),
            ("unknown-phase", lambda d: d["draft"].update(phase="final")),
            ("duplicate-subset", lambda d: d["draft"].update(subset=[1, 1])),
            ("boolean-step", lambda d: d["draft"].update(step=True)),
            ("wrong-basis", lambda d: d["draft"]["rows"][0].update(basis="benchmark")),
            ("unknown-values", lambda d: d["draft"]["rows"][0]["values"].update(model="not-offered")),
            ("extended-expiry", lambda d: d.update(expires_epoch=d["expires_epoch"] + 60)),
        )
        for kind, mutate in mutations:
            with self.subTest(kind=kind):
                doc, _ = self.draft()
                mutate(doc)
                key = Path(self.paths.proposal_key).read_bytes().strip()
                body = {k: v for k, v in doc.items() if k != "seal"}
                doc["seal"] = hmac.new(key, json.dumps(body, sort_keys=True, separators=(",", ":"),
                                                     ensure_ascii=True).encode("ascii"), hashlib.sha256).hexdigest()
                self.write_json(self.paths.proposal, doc)
                calls = self.calls()
                rc, out, err = self.cli("draft", "--proposal-id", doc["proposal_id"], "--do", "a")
                self.assertEqual(rc, 4, out + err)
                if kind == "old-10-row-inventory":
                    self.assertIn("malformed proposal (draft rows)", err)
                self.assertEqual(self.protected_bytes(), self.before)
                self.assertEqual(self.calls(), calls)

    def test_pins_are_kept_and_not_selectable_or_reproposable(self):
        settings = copy.deepcopy(self.initial_settings)
        settings["subagents"]["agents"]["coder"] = {"model": "native-fixture-pin"}
        self.write_json(self.paths.settings, settings)
        self.config["pins"] = {"tester": {"model": CHEAP}}
        self.save_config()
        self.before = self.protected_bytes()
        doc, _ = self.draft()
        for route in ("coder", "tester"):
            self.assertEqual(self.row(doc, route)["decision"], "kept")
            self.assertIsNone(self.row(doc, route)["values"])
            for verb in ("r", "o"):
                _, out = self.step(doc, "%s %s" % (verb, str(self.index(route)) + (".1" if verb == "o" else "")),
                                   expected_rc=5)
                self.assertIn("pinned", out)


class TestDraftRecommendationPolicy(LiveRefreshCase):
    """Policy tests on evaluated eligible options, not external model claims."""

    TEST_POLICY = None
    TEST_DETAILS = False

    def setUp(self):
        super().setUp()
        self.b, error = self.mod.load_benchmark_module()
        self.assertIsNone(error)
        self.benchmark_fetches = []
        self.benchmark_efforts = {"gpt-6.1-sol": "xhigh", NEW: "xhigh",
                                  "claude-sonnet-5.5": "high", "gpt-6.1-terra": "high"}
        self.benchmark_pages = {}
        self.mod.BENCHMARK_FETCHER = self.fetch_benchmarks
        self.markdown = self.live_prices(new=12, cheap=15, new_long=18)

    def source_metrics(self, current="70%", candidate="80%", effort="medium",
                       result_dates=("2026-10-19", "2026-11-05")):
        # Each subcase changes the fixture page. Remove the preceding case's
        # cache so the real five-minute reuse policy cannot hide that change.
        Path(self.paths.benchmarks).unlink(missing_ok=True)
        self.benchmark_pages[BOARD_PAGE + ".md"] = board_fixture((
            (SOL, effort, current, result_dates[0]), (NEW, effort, candidate, result_dates[1])))
        pair = next(p for p in self.b.PAIRS if p["provider"] == "benchleader"
                    and {mid for mid, _ in p["models"]} == {SOL, NEW})
        self.benchmark_pages[pair["url"]] = comparison_fixture(
            pair, efforts=(effort, effort),
            values=(("FrontierCode 2.0 (AA)", "Artificial Analysis", current, candidate),))

    def test_terminal_context_is_shown_without_changing_coding_ranking(self):
        self.source_metrics("70%", "80%")
        ctx, row, ranking = self.ranking()
        baseline = [(a["model"], basis) for a, basis in ranking]
        self.benchmark_pages[TERMINAL_BOARD_PAGE + ".md"] = board_fixture((
            (SOL, "medium", "91%", "2026-10-19"),
            (NEW, "medium", "11%", "2026-11-05")), terminal=True)
        Path(self.paths.benchmarks).unlink(missing_ok=True)
        ctx, row, ranking = self.ranking()
        self.assertEqual([(a["model"], basis) for a, basis in ranking], baseline)
        text = "\n".join(self.mod._draft_benchmark_notes(ctx, row, None))
        for expected in ("Terminal-Bench 4.1", "context only (not counted)", "91%", "11%",
                         "2026-10-19", "2026-11-05", TERMINAL_BOARD_PAGE):
            self.assertIn(expected, text)

    def ranking(self, key="coder", ages=None, benchmark_age=0):
        ctx = self.context(ages, benchmark_age)
        row = self.rows(ctx)[key]
        return ctx, row, self.mod.draft_ranking(ctx, row)

    def draft_why(self, *args, expected_rc=0):
        before = self.routing_bytes()
        with mock.patch.dict(os.environ, {"COLUMNS": ""}):
            rc, out, err = self.cli("propose", "--review", "--draft", "--offline", *args)
        self.assertEqual((rc, err), (expected_rc, ""), out)
        self.assertEqual(self.routing_bytes(), before)
        self.assertIn("\nWhy (short", out)
        why = out.split("\nWhy (short", 1)[1].split("\n\n", 1)[0]
        return out, why

    def assert_coder_comparison(self, why, current, candidate, verdict, *, kept=False):
        label = "FrontierCode 2.0"
        self.assertEqual(why.count(label), 1, why)
        line = next(line for line in why.splitlines() if label in line)
        for token in (" coder — ", "reference only", "medium", f"{SOL} {current} vs {NEW} {candidate}"):
            self.assertIn(token, line)
        self.assertEqual("kept" in line, kept, line)
        self.assertIn("— " + verdict + ";", line)

    def set_fixture_route(self, key, model, effort):
        text = self.routing.read_text()
        pattern = rf"(?m)(^  {re.escape(key)}:\n    role: [^\n]+\n    copilot: \{{ )model: [^,]+, reasoning_effort: [^,]+"
        text, changed = re.subn(pattern, rf"\g<1>model: {model}, reasoning_effort: {effort}", text)
        self.assertEqual(changed, 1, key)
        self.write(self.routing, text)

    def price_terra_as_saving(self):
        self.markdown = b"\n".join(
            line.replace(b"$10", b"$5") if line.startswith(f"| {TERRA} |".encode()) else line
            for line in self.markdown.splitlines())

    def seed_sonnet_terra_board(self):
        self.benchmark_pages[BOARD_PAGE + ".md"] = board_fixture((
            (SONNET, "high", "68%", "2026-10-21"),
            (TERRA, "high", "79%", "2026-11-07")))
        self.context()

    def assert_bundled_why(self, why, route, pair, *, kept=False):
        lines = [line for line in why.splitlines() if f" {route} — " in line and "MultiAI" in line]
        self.assertEqual(len(lines), 1, why)
        line = lines[0]
        for token in ("context only", "not counted", "Terminal-Bench 4.0", "measured effort: high",
                      pair, "vendor-reported via MultiAI", "evaluated by OpenAI", "published 2026-10-27"):
            self.assertIn(token, line)
        self.assertEqual("kept" in line, kept, line)
        self.assertNotIn("favours", line)
        return line

    def assert_counted_coder_why_without_bundled_fallback(self, why, *, kept=False):
        lines = [line for line in why.splitlines() if " coder — " in line]
        rated = [line for line in lines if "FrontierCode 2.0" in line]
        self.assertEqual(len(rated), 1, "\n".join(lines))
        self.assertIn("counted (reference only)", rated[0])
        self.assertIn(f"{SONNET} 68% vs {TERRA} 79%", rated[0])
        self.assertEqual("kept" in rated[0], kept, rated[0])
        for token in ("MultiAI", "Terminal-Bench 4.0", "43%", "41.8%"):
            self.assertNotIn(token, "\n".join(lines))

    def test_draft_why_cites_shipped_pair_on_kept_test_reviewer_in_both_directions(self):
        self.seed_cache()
        self.seed_docs()
        for current, effort, pair in (
                (SONNET, "high", f"current {SONNET} 43% vs {TERRA} 41.8%"),
                (TERRA, "high", f"current {TERRA} 41.8% vs {SONNET} 43%"),
                (TERRA, "medium", f"current {TERRA} 41.8% vs {SONNET} 43%")):
            with self.subTest(current=current, effort=effort):
                if (current, effort) != (SONNET, "high"):
                    self.set_fixture_route("test-reviewer", current, effort)

                out, why = self.draft_why(expected_rc=3)

                self.assertIn("DRAFT\tnone\t0\t0", out)
                self.assertFalse(Path(self.paths.proposal).exists())
                self.assertFalse(Path(self.paths.benchmarks).exists())
                line = self.assert_bundled_why(why, "test-reviewer", pair, kept=True)
                self.assertIn("not a test-review benchmark", line)
                self.assertEqual("not the route's effort levels" in line, effort != "high", line)

    def test_draft_why_cites_pair_for_hard_blocked_cheaper_terra_without_offering_it(self):
        self.set_fixture_route("coder", SONNET, "high")
        self.price_terra_as_saving()
        # A known unsupported level is a hard block, not a tentative option
        # that could become eligible with a review answer.
        self.config["verified_capabilities"]["models"][TERRA]["reasoning_levels"] = ["max"]
        self.save_config()
        self.seed_sonnet_terra_board()

        out, why = self.draft_why("--details", expected_rc=3)

        self.assertIn("DRAFT\tnone\t0\t0", out)
        self.assertFalse(Path(self.paths.proposal).exists())
        section = out.split("\n  test-reviewer: ", 1)[1].split("\n  task (built-in): ", 1)[0]
        self.assertRegex(section, rf"not eligible \(cheaper\): {re.escape(TERRA)}"
                                  r" [^\n]+reasoning level 'high' not offered per your verified_capabilities")
        self.assertNotRegex(section, rf"OPTIONAL ALTERNATIVE #\d+: {re.escape(TERRA)}")
        line = self.assert_bundled_why(why, "test-reviewer", f"current {SONNET} 43% vs {TERRA} 41.8%", kept=True)
        self.assertIn("not a test-review benchmark", line)
        self.assertNotIn("not the route's effort levels", line)
        # The same blocked pair has a counted coding result. It gets no
        # duplicate bundled line, and the favourable result cannot unblock it.
        self.assert_counted_coder_why_without_bundled_fallback(why, kept=True)

    def test_draft_why_uses_counted_result_instead_of_bundled_for_the_same_offered_pair(self):
        self.set_fixture_route("coder", SONNET, "high")
        # Terra is independently recommendable on price even though the
        # non-counted comparison has it behind Sonnet.
        self.price_terra_as_saving()
        self.seed_cache()
        self.seed_docs()

        for counted, basis in ((False, "savings"), (True, "benchmark")):
            with self.subTest(counted=counted):
                if counted:
                    self.seed_sonnet_terra_board()

                _, why = self.draft_why()

                doc = self.read_json(self.paths.proposal)
                coder = next(row for row in doc["draft"]["rows"] if row["route"] == "coder")
                self.assertEqual((coder["decision"], coder["basis"], coder["values"]["model"]),
                                 ("open", basis, TERRA))
                self.assertEqual(doc["selected"], [])
                self.assertEqual(doc["route_changes"], [])
                if counted:
                    self.assert_counted_coder_why_without_bundled_fallback(why)
                else:
                    self.assert_bundled_why(why, "coder", f"current {SONNET} 43% vs {TERRA} 41.8%")

    def test_draft_why_skips_incomplete_bundled_pairs(self):
        self.set_fixture_route("coder", SONNET, "high")
        self.markdown = self.live_prices(new=12, cheap=5)
        self.seed_cache()
        self.seed_docs()
        citation = next(r for r in self.b.RESEARCH if r["benchmark"] == "Terminal-Bench 4.0")
        incomplete = tuple(dict(citation, id=f"fixture-missing-{model}", benchmark="Incomplete bundled pair",
                                values=tuple((mid, None if mid == model else score)
                                             for mid, score in citation["values"]))
                           for model in (SONNET, TERRA))

        with mock.patch.object(self.b, "RESEARCH", incomplete):
            _, why = self.draft_why()

        self.assertIn("coder — Savings (price only)", why)
        for token in ("Incomplete bundled pair", "MultiAI", "43%", "41.8%"):
            self.assertNotIn(token, why)

    def test_kept_coder_why_reports_scores_for_cheaper_and_pricier_ineligible_candidates(self):
        self.source_metrics("89.25%", "61.5%")
        for price, status in ((5, "not eligible (cheaper)"), (12, "not eligible")):
            with self.subTest(price=price):
                self.markdown = self.live_prices(new=price, cheap=15, new_long=18).replace(
                    f"| {NEW} | GA | Powerful".encode(), f"| {NEW} | GA | Lightweight".encode())
                self.context()

                out, why = self.draft_why("--details", expected_rc=3)

                self.assertIn("DRAFT\tnone\t0\t0", out)
                self.assertFalse(Path(self.paths.proposal).exists())
                self.assertRegex(out, re.escape(f"{status}: {NEW}") + r" .*Category Lightweight")
                self.assert_coder_comparison(why, "89.25%", "61.5%", "favours current", kept=True)

    def test_benchmark_precision_matches_compact_details_and_draft_why(self):
        for scores, displayed in (
                (("81.2341%", "81.2342%"), ("81.2341%", "81.2342%")),
                (("41.4000%", "42.5000%"), ("41.4%", "42.5%"))):
            with self.subTest(scores=scores), mock.patch.dict(os.environ, {"COLUMNS": ""}):
                self.source_metrics(*scores)
                self.context()
                current, candidate = displayed

                rc, compact, err = self.cli("propose", "--review", "--offline")
                self.assertEqual((rc, err), (3, ""), compact)
                self.assertNotIn("===== Details (full report) =====", compact)
                _, why = self.draft_why()
                doc = self.read_json(self.paths.proposal)
                rc, details, err = self.cli("details", "--proposal-id", doc["proposal_id"])
                self.assertEqual((rc, err), (0, ""), details)

                coder = next(row for row in doc["draft"]["rows"] if row["route"] == "coder")
                self.assertEqual((coder["decision"], coder["basis"], coder["values"]["model"]),
                                 ("open", "benchmark", NEW))
                self.assertEqual(doc["selected"], [])
                # The republished run appears only once in the short Why.
                self.assert_coder_comparison(why, current, candidate, "favours candidate")

                pair = re.escape(f"current {SOL} {current} · option {NEW} {candidate}")
                report, _, sources = details.partition("Third-party comparison pages")
                for view, text in (("compact", compact), ("details", report)):
                    with self.subTest(view=view):
                        self.assertRegex(text, rf"(?m)^[ \t]*- FrontierCode 2\.0[^:\n]*: {pair}"
                                               r"[^\n]* — COUNTED for this route")
                self.assertIn(f"{SOL} {current}; {NEW} {candidate}", sources)
                self.assertIn(f"{SOL}: medium {current} (result dated", sources)
                self.assertIn(f"{NEW}: medium {candidate} (result dated", sources)

    def test_draft_why_keeps_counted_evidence_for_other_candidates(self):
        self.source_metrics("78.5%", "64.25%")
        for case, price, not_offered in (
                ("offered", 8, None),
                ("considered", 12, "eligible but not offered"),
                ("blocked", 8, "not eligible (cheaper)")):
            with self.subTest(case=case):
                self.markdown = self.live_prices(new=price, cheap=5)
                if case == "blocked":
                    self.markdown = self.markdown.replace(f"| {NEW} | GA | Powerful".encode(),
                                                          f"| {NEW} | GA | Lightweight".encode())
                self.context()

                out, why = self.draft_why("--details")

                doc = self.read_json(self.paths.proposal)
                coder = next(row for row in doc["draft"]["rows"] if row["route"] == "coder")
                self.assertEqual((coder["decision"], coder["basis"], coder["values"]["model"]),
                                 ("open", "savings", CHEAP))
                offered = {alt["values"]["model"] for alt in doc["alternatives"] if alt["route"] == "coder"}
                self.assertEqual(NEW in offered, case == "offered")
                if not_offered:
                    self.assertRegex(out, re.escape(not_offered) + r".*: " + re.escape(NEW) + r" \(blended")
                self.assert_coder_comparison(why, "78.5%", "64.25%", "favours current")

    def test_draft_why_omits_stale_unknown_or_uncounted_scores(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        for case, age, effort, dates in (
                ("stale cache", DAY + 1, "medium", ("2026-10-19", "2026-11-05")),
                ("unknown result date", 0, "medium", ("2026-10-19", "")),
                ("other reasoning effort", 0, "max", ("2026-10-19", "2026-11-05"))):
            with self.subTest(case=case):
                self.source_metrics("63.5%", "87.5%", effort, dates)
                self.context(benchmark_age=age)

                _, why = self.draft_why()

                self.assertIn("coder — Savings (price only)", why)
                for token in ("FrontierCode 2.0", "63.5%", "87.5%"):
                    self.assertNotIn(token, why)

    def test_unique_fresh_exact_effort_nonregressive_benchmark_precedes_savings(self):
        self.markdown = self.live_prices(new=12, cheap=5)
        self.source_metrics()
        ctx, row, ranked = self.ranking()
        self.assertEqual([(a["model"], basis) for a, basis in ranked],
                         [(NEW, "benchmark"), (CHEAP, "savings")])
        alt = ranked[0][0]
        self.assertEqual(self.mod.draft_evidence(alt), ("favours", 1, 0))
        rows = self.mod.evaluate(ctx)
        self.mod.number_alternatives(rows)
        text = "\n".join(self.mod.render_draft_options(
            ctx, rows, self.mod.initial_draft(ctx, rows),
            self.mod.ROUTES.index(self.mod.ROUTE_BY_KEY["coder"]) + 1))
        for token in ("70%", "80%", "page updated", "same levels", "results dated 2026-10-19 / 2026-11-05",
                      "result date not stated", "reference"):
            self.assertIn(token, " ".join(text.split()))
        self.assertIn(BOARD_PAGE, text)
        cache = self.read_json(self.paths.benchmarks)
        for pair in self.b.PAIRS:
            if "gpt-6.1-sol" in {mid for mid, _ in pair["models"]}:
                self.assertIn(pair["page"], text)
            record = cache["records"][pair["id"]]
            self.assertEqual(record["url"], pair["url"])
            self.assertEqual(record["content_sha256"],
                             hashlib.sha256(self.benchmark_pages.get(pair["url"]) or comparison_fixture(
                                 pair, efforts=tuple(self.benchmark_efforts[mid] for mid, _ in pair["models"]))
                             ).hexdigest())
        self.assertTrue(row["alternatives"])

    def test_equal_comparable_results_still_recommend_price_only_savings(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        self.source_metrics(current="80%", candidate="80%")
        _, _, ranked = self.ranking()
        alt, basis = ranked[0]
        self.assertEqual((alt["model"], basis), (NEW, "savings"))
        self.assertEqual(self.mod.draft_evidence(alt), ("none", 0, 0))
        self.assertIn("NOT", self.mod.draft_basis_text(alt, basis))

        _, why = self.draft_why()

        self.assertIn("coder — Savings (price only)", why)
        self.assert_coder_comparison(why, "80%", "80%", "equal")

        self.markdown = self.live_prices(new=12, cheap=15)
        self.context()
        out, why = self.draft_why(expected_rc=3)
        self.assertIn("DRAFT\tnone\t0\t0", out)
        self.assert_coder_comparison(why, "80%", "80%", "equal", kept=True)

    def test_adverse_and_mixed_comparable_metrics_are_never_automatic_savings(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        for kind in ("adverse", "mixed"):
            with self.subTest(kind=kind):
                self.source_metrics("80%", "70%")
                ctx = self.context()
                if kind == "mixed":
                    # The reviewed registry currently has one dated board.
                    # Exercise a separate dated coding run at the comparison
                    # seam without adding URLs or altering production policy.
                    source = ctx["benchmarks"]["boards"][self.b.BOARDS[0]["id"]]
                    extra = copy.deepcopy(source)
                    extra["board"]["run"] = "fixture:second-dated-coding-run"
                    extra["record"]["results"][NEW]["medium"]["value"] = 90
                    ctx["benchmarks"]["boards"]["fixture-second-dated-coding-run"] = extra
                row = self.rows(ctx)["coder"]
                ranked = self.mod.draft_ranking(ctx, row)
                alt = next(x for x in row["alternatives"] if x["model"] == NEW)
                self.assertEqual(alt["bases"], ["saving"])
                self.assertEqual(self.mod.draft_evidence(alt)[0], kind)
                self.assertNotIn(NEW, [x["model"] for x, _ in ranked])
                self.assertIn("tradeoff", self.mod._not_drafted_text(alt))

    def test_wrong_effort_or_stale_results_do_not_sell_quality_or_block_independent_savings(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        for effort, age in (("max", 0), ("medium", 8 * DAY)):
            with self.subTest(effort=effort, age=age):
                self.source_metrics("80%", "70%", effort)
                _, _, ranked = self.ranking(benchmark_age=age)
                self.assertEqual((ranked[0][0]["model"], ranked[0][1]), (NEW, "savings"))

    def test_equal_official_rates_and_documented_advantage_precede_cheaper_neutral_option(self):
        self.markdown = self.live_prices(new=10, cheap=5)
        self.doc_facts["gpt-6.1-sol"]["copilot_cli_client"] = "Not included"
        _, _, ranked = self.ranking("planner")
        # Several synthetic included-client candidates share the same
        # advantage and price; deterministic ID order resolves their tie.
        self.assertEqual(ranked[0][1], "official")
        self.assertIn((NEW, "official"), [(a["model"], b) for a, b in ranked])
        official = [a["model"] for a, b in ranked if b == "official"]
        self.assertEqual(official, sorted(official))
        self.assertTrue(ranked[0][0]["differentiators"])
        self.assertIn((CHEAP, "savings"), [(a["model"], b) for a, b in ranked])

    def test_official_advantage_at_different_price_is_explicit_only_and_manual_pickable(self):
        self.markdown = self.live_prices(new=12, cheap=15, new_long=18)
        self.doc_facts["gpt-6.1-sol"]["copilot_cli_client"] = "Not included"
        ctx, row, ranked = self.ranking("planner")
        alt = next(a for a in row["alternatives"] if a["model"] == NEW)
        self.assertIn("official", alt["bases"])
        self.assertNotIn(NEW, [a["model"] for a, _ in ranked])
        rows = self.mod.evaluate(ctx)
        draft = self.mod.initial_draft(ctx, rows)
        i = next(i for i, r in enumerate(rows, 1) if r["key"] == "planner")
        k = next(k for k, a in enumerate(rows[i - 1]["alternatives"], 1) if a["model"] == NEW)
        manual, _ = self.mod.apply_draft_command(ctx, rows, draft, "o", None, (i, k))
        self.assertEqual(manual["rows"][i - 1]["basis"], "manual")
        self.assertEqual(manual["rows"][i - 1]["decision"], "open")
        self.assertEqual(manual["rows"][i - 1]["values"], dict(self.defaults["planner"], model=NEW))

    def test_long_context_same_price_and_savings_require_both_real_tiers(self):
        self.doc_facts["gpt-6.1-sol"]["copilot_cli_client"] = "Not included"
        for default, long, expected in ((10, None, True), (10, 18, False), (5, 18, False), (5, 5, True)):
            with self.subTest(default=default, long=long):
                self.markdown = self.live_prices(new=default, cheap=15, new_long=long)
                _, _, ranked = self.ranking("planner")
                self.assertEqual(NEW in [a["model"] for a, _ in ranked], expected)
        # A weighted tie is not equality of the official rates themselves.
        ctx, _, _ = self.ranking("tester")
        snap = copy.deepcopy(ctx["snapshot"])
        rates = snap["models"]["gpt-6.1-sol"]["tiers"]["default"]
        snap["models"][NEW]["tiers"]["default"] = dict(rates, input=rates["input"] + 1)
        self.assertFalse(self.mod._same_official_price(snap, "gpt-6.1-sol", NEW, False))

    def test_multiple_distinct_favourable_candidates_have_no_automatic_benchmark_winner(self):
        self.markdown = self.live_prices(new=5, cheap=6)
        self.source_metrics()
        ctx, row, _ = self.ranking()
        # Unit fixture: two separately eligible identities with equally
        # favourable measured evidence; the ranking must not break quality
        # ties with price. Real provider parsing/provenance is covered above.
        row = copy.deepcopy(row)
        new = next(a for a in row["alternatives"] if a["model"] == NEW)
        cheap = next(a for a in row["alternatives"] if a["model"] == CHEAP)
        cheap["benchmark"] = copy.deepcopy(new["benchmark"])
        ranked = self.mod.draft_ranking(ctx, row)
        self.assertEqual(ranked, [])
        cheap["benchmark"]["providers_disagree"] = True
        self.assertEqual(self.mod.draft_ranking(ctx, row), [],
                         "composite disagreement cannot break a tie in counted results")
        cheap["benchmark"].update(verdict="adverse", higher=0, lower=1)
        ranked = self.mod.draft_ranking(ctx, row)
        self.assertEqual([(a["model"], b) for a, b in ranked], [(NEW, "benchmark")])

    def test_deterministic_price_ties_use_model_id_and_alignment_has_priority(self):
        self.markdown = self.live_prices(new=5, cheap=5)
        _, _, ranked = self.ranking("planner")
        self.assertEqual([a["model"] for a, _ in ranked], sorted([CHEAP, NEW]))
        TestBalancedBenchmarkRefresh.install_managed_drift(self)
        ctx = self.mod.build_context(self.paths, NOW)
        row = self.rows(ctx)["planner"]
        ranked = self.mod.draft_ranking(ctx, row)
        self.assertEqual((ranked[0][0]["model"], ranked[0][1]), ("gpt-6.1-sol", "alignment"))


# Share the established benchmark fixtures without inheriting their tests.
for _name in ("fetch_benchmarks", "context", "whole_home"):
    setattr(TestDraftRecommendationPolicy, _name, getattr(TestBalancedBenchmarkRefresh, _name))


class TestFusionPools(RefreshCase):
    """Advisory transactions use a disposable, genuinely indexed checkout."""

    def setUp(self):
        # macOS commonly exposes TMPDIR through /var -> /private/var.
        with mock.patch.object(tempfile, "tempdir", os.path.realpath(tempfile.gettempdir())):
            super().setUp()
        self.checkout = self.home / "checkout"
        self.make_checkout(self.checkout)
        self.project = self.checkout / "config" / "fusion-pools.json"
        self.local = Path(self.paths.state_dir) / "fusion-pools.json"
        self.write(self.local, self.project.read_bytes())
        self.config["pins"] = {"coder": {"model": "human-choice"}}
        self.save_config()

    def make_checkout(self, root):
        self.write(root / "config" / "fusion-pools.json",
                   (ROOT / "config" / "fusion-pools.json").read_bytes())
        self.write(root / "bin" / "copilot-s", "fixture\n")
        self.write(root / "bin" / "copilot-model-refresh.py", "fixture\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(root), "add", "bin/copilot-s",
                        "bin/copilot-model-refresh.py"], check=True, capture_output=True)

    def snapshot(self):
        paths = (self.project, self.local, Path(self.paths.settings), Path(self.paths.user_config),
                 Path(self.paths.instructions), Path(self.paths.effective), Path(self.paths.state))
        return {p: p.read_bytes() if p.exists() else None for p in paths}

    def option(self, route, model):
        project = self.read_json(self.project)
        local = self.read_json(self.local) if self.local.exists() else project
        options = [(r, m) for r in self.mod.FUSION_ROUTES
                   for m in sorted(set(project["routes"][r]["models"]) |
                                   set(local["routes"][r]["models"]))]
        return options.index((route, model)) + 1

    def update(self, answers, suggestions=()):
        class Inputs(TerminalInput):
            def __init__(self, values):
                super().__init__()
                self.values = iter(values)

            def readline(self, *args):
                value = next(self.values, "")
                return (value() if callable(value) else value) + "\n"

        with mock.patch.object(self.mod.sys, "stdin", Inputs(answers)), \
                mock.patch.object(self.mod, "fusion_suggestions",
                                  side_effect=lambda *args: (list(suggestions), "synthetic evidence")):
            return self.cli("fusion-update")

    def test_exact_diff_removes_from_divergent_pools_and_preserves_routing(self):
        local = self.read_json(self.local)
        local["routes"]["coder"]["models"].append("local-only")
        self.write_json(self.local, local)
        before = self.snapshot()
        n = self.option("coder", "gpt-6.1-sol")
        rc, out, err = self.update([str(self.checkout), str(n), "yes"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"{n:3}. remove coder / gpt-6.1-sol", out)
        self.assertIn("not enforced", out)
        for path in (self.project, self.local):
            expected = json.loads(before[path])
            expected["routes"]["coder"]["models"].remove("gpt-6.1-sol")
            self.assertEqual(self.read_json(path), expected)
            expected_text = json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
            diff = "".join(difflib.unified_diff(
                before[path].decode().splitlines(True), expected_text.splitlines(True),
                fromfile=str(path), tofile=str(path)))
            self.assertIn(diff, out)
        self.assertIn("local-only", self.read_json(self.local)["routes"]["coder"]["models"])
        self.assertNotIn("local-only", self.read_json(self.project)["routes"]["coder"]["models"])
        self.assertEqual({p: self.snapshot()[p] for p in before if p not in (self.project, self.local)},
                         {p: before[p] for p in before if p not in (self.project, self.local)})
        rc, status, err = self.cli("fusion-status")
        self.assertEqual(rc, 0, status + err)
        self.assertIn("Advisory only; not enforced", status)
        self.assertIn("coder:", status)
        self.assertIn("local-only", status)

    def test_selected_addition_is_reviewed_and_applied_to_both_pools(self):
        before = self.snapshot()
        suggestion = ("coder", "fixture-new", "synthetic dated evidence and prices")
        rc, out, err = self.update([str(self.checkout), "1", "yes"], [suggestion])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("1. add coder / fixture-new", out)
        self.assertIn("synthetic dated evidence and prices", out)
        for path in (self.project, self.local):
            expected = json.loads(before[path])
            expected["routes"]["coder"]["models"].append("fixture-new")
            self.assertEqual(self.read_json(path), expected)
            expected_text = json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
            diff = "".join(difflib.unified_diff(
                before[path].decode().splitlines(True), expected_text.splitlines(True),
                fromfile=str(path), tofile=str(path)))
            self.assertIn(diff, out)
        self.assertEqual(self.snapshot()[Path(self.paths.settings)], before[Path(self.paths.settings)])
        self.assertEqual(self.snapshot()[Path(self.paths.user_config)], before[Path(self.paths.user_config)])

    def test_cancel_invalid_selection_and_nonexact_confirmation_never_change_targets(self):
        n = self.option("coder", "gpt-6.1-sol")
        for answers, code in (([""], 3), ([str(self.checkout), ""], 3),
                              ([str(self.checkout), "garbage"], 4),
                              ([str(self.checkout), "9999"], 4),
                              ([str(self.checkout), str(n), "YES"], 3),
                              ([str(self.checkout), str(n), "yes "], 3)):
            with self.subTest(answers=answers):
                before = self.snapshot()
                rc, out, err = self.update(answers)
                self.assertEqual(rc, code, out + err)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse((Path(self.paths.state_dir) / "fusion-pools-journal.json").exists())

    def test_selected_addition_evidence_is_rechecked_before_writing(self):
        suggestions = [("coder", "fixture-new", "initial evidence")]
        before = self.snapshot()

        def withdraw_evidence():
            suggestions.clear()
            return "yes"

        rc, out, err = self.update([str(self.checkout), "1", withdraw_evidence], suggestions)
        self.assertEqual(rc, 4, out + err)
        self.assertIn("evidence changed", err)
        self.assertEqual(self.snapshot(), before)

    def test_refuses_unvalidated_and_symlink_paths(self):
        link = self.home / "linked-checkout"
        link.symlink_to(self.checkout, target_is_directory=True)
        other = self.home / "not-checkout"
        (other / "config").mkdir(parents=True)
        for path in ("relative", str(link), str(other), str(self.checkout / "config")):
            with self.subTest(path=path):
                before = self.snapshot()
                rc, out, err = self.update([path])
                self.assertEqual(rc, 4, out + err)
                self.assertEqual(self.snapshot(), before)
        original = self.project.read_bytes()
        self.project.unlink()
        self.project.symlink_to(self.local)
        rc, out, err = self.update([str(self.checkout)])
        self.assertEqual(rc, 4, out + err)
        self.assertIn("symlink", err)
        self.assertEqual(self.local.read_bytes(), original)

    def test_changed_input_or_held_cooperative_lock_refuses_apply(self):
        for which in ("project", "local", "lock"):
            with self.subTest(which=which):
                original_project, original_local = self.project.read_bytes(), self.local.read_bytes()
                n = self.option("coder", "gpt-6.1-sol")
                lock = None
                if which == "lock":
                    lock = open(Path(self.paths.state_dir) / ".fusion-pools.lock", "a+")
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def confirm():
                    if which != "lock":
                        target = self.project if which == "project" else self.local
                        target.write_bytes(target.read_bytes() + b"\n")
                    return "yes"

                try:
                    rc, out, err = self.update([str(self.checkout), str(n), confirm])
                    self.assertEqual(rc, 4, out + err)
                    self.assertEqual(self.project.read_bytes(), original_project + (b"\n" if which == "project" else b""))
                    self.assertEqual(self.local.read_bytes(), original_local + (b"\n" if which == "local" else b""))
                finally:
                    if lock:
                        lock.close()
                    self.project.write_bytes(original_project)
                    self.local.write_bytes(original_local)

    def test_replace_failure_rolls_back_both_targets(self):
        before = self.snapshot()
        n = self.option("coder", "gpt-6.1-sol")
        original = self.mod.atomic_write_bytes
        failed = []

        def fail_local(path, data, mode=0o600):
            if str(path) == str(self.local) and not failed:
                failed.append(True)
                raise OSError("injected local replacement failure")
            return original(path, data, mode)

        with mock.patch.object(self.mod, "atomic_write_bytes", side_effect=fail_local):
            rc, out, err = self.update([str(self.checkout), str(n), "yes"])
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("injected local replacement failure", err)
        self.assertEqual(failed, [True])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((Path(self.paths.state_dir) / "fusion-pools-journal.json").exists())

    def test_abrupt_exit_requires_same_checkout_and_explicit_recovery(self):
        before = self.snapshot()
        n = self.option("coder", "gpt-6.1-sol")
        child = (
            "import importlib.util,io,os,sys\n"
            "s=importlib.util.spec_from_file_location('r',sys.argv[1]);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n"
            "class T(io.StringIO):\n def isatty(self): return True\n"
            "sys.stdin=T(sys.argv[2]+'\\n'+sys.argv[3]+'\\nyes\\n')\n"
            "original=m.atomic_write_bytes\n"
            "def crash(path,data,mode=0o600):\n"
            " original(path,data,mode)\n"
            " if path==sys.argv[4]: os._exit(77)\n"
            "m.atomic_write_bytes=crash\n"
            "sys.exit(m.main(['fusion-update']))\n"
        )
        result = subprocess.run([sys.executable, "-B", "-c", child, str(HELPER),
                                 str(self.checkout), str(n), str(self.project)],
                                env=dict(os.environ, COPILOT_TASK_REPORT_PRICING_FETCH="0"),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        journal = Path(self.paths.state_dir) / "fusion-pools-journal.json"
        self.assertTrue(journal.exists())
        self.assertNotEqual(self.project.read_bytes(), before[self.project])
        partial = self.snapshot()
        rc, out, err = self.update([str(self.checkout), ""])
        self.assertEqual(rc, 3, out + err)
        self.assertEqual(self.snapshot(), partial)
        second = self.home / "second"
        self.make_checkout(second)
        rc, out, err = self.update([str(second), "recover"])
        self.assertEqual(rc, 4, out + err)
        self.assertTrue(journal.exists())
        self.assertEqual(self.snapshot(), partial)
        self.project.write_bytes(b"human edit after crash\n")
        human = self.snapshot()
        rc, out, err = self.update([str(self.checkout), "recover"])
        self.assertEqual(rc, 4, out + err)
        self.assertIn("conflict", err)
        self.assertTrue(journal.exists())
        self.assertEqual(self.snapshot(), human)
        self.project.write_bytes(partial[self.project])
        rc, out, err = self.update([str(self.checkout), "recover", ""])
        self.assertEqual(rc, 3, out + err)
        self.assertIn("rolled back", out)
        self.assertFalse(journal.exists())
        self.assertEqual(self.snapshot(), before)

    def crash_after_replacing(self, target):
        n = self.option("coder", "gpt-6.1-sol")
        child = (
            "import importlib.util,io,os,sys\n"
            "s=importlib.util.spec_from_file_location('r',sys.argv[1]);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n"
            "class T(io.StringIO):\n def isatty(self): return True\n"
            "sys.stdin=T(sys.argv[2]+'\\n'+sys.argv[3]+'\\nyes\\n')\n"
            "original=os.replace\n"
            "def crash(src,dst):\n"
            " original(src,dst)\n"
            " if dst==sys.argv[4]: os._exit(77)\n"
            "m.os.replace=crash\n"
            "sys.exit(m.main(['fusion-update']))\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, str(HELPER), str(self.checkout), str(n), str(target)],
            env=dict(os.environ, COPILOT_TASK_REPORT_PRICING_FETCH="0"),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        journal = Path(self.paths.state_dir) / "fusion-pools-journal.json"
        self.assertTrue(journal.exists())
        return journal

    def test_absent_local_crash_requires_recovery_and_restores_modes(self):
        self.local.unlink()
        os.chmod(self.project, 0o640)
        before = self.snapshot()
        journal = self.crash_after_replacing(self.local)
        self.assertTrue(self.local.exists())
        self.assertEqual(stat.S_IMODE(self.local.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.project.stat().st_mode), 0o640)
        partial = self.snapshot()
        rc, out, err = self.cli("fusion-status")
        self.assertEqual(rc, 4, out + err)
        self.assertIn("unfinished Fusion transaction", err)
        self.assertNotIn("coder:", out)
        self.assertEqual(self.snapshot(), partial)
        rc, out, err = self.update([str(self.checkout), "recover", ""])
        self.assertEqual(rc, 3, out + err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(stat.S_IMODE(self.project.stat().st_mode), 0o640)
        self.assertFalse(self.local.exists())
        self.assertFalse(journal.exists())

    def test_os_replace_failure_rolls_back_existing_files_and_modes(self):
        os.chmod(self.project, 0o640)
        os.chmod(self.local, 0o604)
        before = self.snapshot()
        n = self.option("coder", "gpt-6.1-sol")
        original = os.replace
        failures = []

        def fail_local(src, dest):
            if os.fspath(dest) == str(self.local) and not failures:
                failures.append(True)
                raise OSError("injected os.replace failure")
            return original(src, dest)

        with mock.patch.object(self.mod.os, "replace", side_effect=fail_local):
            rc, out, err = self.update([str(self.checkout), str(n), "yes"])
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("injected os.replace failure", err)
        self.assertEqual(failures, [True])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(stat.S_IMODE(self.project.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(self.local.stat().st_mode), 0o604)
        self.assertFalse((Path(self.paths.state_dir) / "fusion-pools-journal.json").exists())
        rc, out, err = self.update([str(self.checkout), str(n), "yes"])
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(stat.S_IMODE(self.project.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(self.local.stat().st_mode), 0o604)

    def test_status_refuses_while_local_lock_is_held_without_journal(self):
        lock_path = Path(self.paths.state_dir) / ".fusion-pools.lock"
        with lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = self.snapshot()
            rc, out, err = self.cli("fusion-status")
            self.assertEqual(rc, 4, out + err)
            self.assertIn("transaction in progress", err)
            self.assertNotIn("coder:", out)
            self.assertEqual(self.snapshot(), before)

    def test_unsafe_journals_and_changed_backups_never_restore(self):
        journal = self.crash_after_replacing(self.project)
        valid = self.read_json(journal)
        backup = Path(valid["entries"][0]["backup"])
        backup_bytes = backup.read_bytes()
        foreign = self.home / "foreign"
        foreign.write_bytes(b"untouched\n")
        partial = self.snapshot()
        for case in ("foreign-target", "foreign-backup", "bad-hash", "changed-backup", "symlink-backup"):
            with self.subTest(case=case):
                doc = copy.deepcopy(valid)
                if case == "foreign-target":
                    doc["entries"][0]["path"] = str(foreign)
                elif case == "foreign-backup":
                    doc["entries"][0]["backup"] = str(foreign)
                elif case == "bad-hash":
                    doc["entries"][0]["old"] = "not-a-hash"
                elif case == "changed-backup":
                    backup.write_bytes(b"changed by another writer\n")
                else:
                    backup.unlink()
                    backup.symlink_to(foreign)
                self.write_json(journal, doc)
                journal_bytes = journal.read_bytes()
                try:
                    rc, out, err = self.cli("fusion-status")
                    self.assertEqual(rc, 4, out + err)
                    self.assertIn("unfinished Fusion transaction", err)
                    self.assertNotIn("coder:", out)
                    rc, out, err = self.update([str(self.checkout), "recover"])
                    self.assertEqual(rc, 4, out + err)
                    self.assertEqual(self.snapshot(), partial)
                    self.assertEqual(journal.read_bytes(), journal_bytes)
                    self.assertEqual(foreign.read_bytes(), b"untouched\n")
                finally:
                    if backup.is_symlink():
                        backup.unlink()
                    backup.write_bytes(backup_bytes)
        self.write_json(journal, valid)
        rc, out, err = self.update([str(self.checkout), "recover", ""])
        self.assertEqual(rc, 3, out + err)
        self.assertFalse(journal.exists())

    def test_checkout_lock_serializes_different_copilot_homes(self):
        other = self.home / "other-home"
        (other / "model-refresh").mkdir(parents=True)
        lock = self.checkout / ".git" / "copilot-toolkit-fusion.lock"
        local_lock = other / "model-refresh" / ".fusion-pools.lock"
        child = (
            "import fcntl,sys\n"
            "a=open(sys.argv[1],'a+');b=open(sys.argv[2],'a+')\n"
            "fcntl.flock(a,fcntl.LOCK_EX);fcntl.flock(b,fcntl.LOCK_EX)\n"
            "print('locked',flush=True);sys.stdin.readline()\n"
        )
        proc = subprocess.Popen([sys.executable, "-B", "-c", child, str(lock), str(local_lock)],
                                env=dict(os.environ, COPILOT_HOME=str(other)),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "locked")
            before = self.snapshot()
            n = self.option("coder", "gpt-6.1-sol")
            rc, out, err = self.update([str(self.checkout), str(n), "yes"])
            self.assertEqual(rc, 4, out + err)
            self.assertIn("another Fusion update holds", err)
            self.assertEqual(self.snapshot(), before)
            self.assertFalse((Path(self.paths.state_dir) / "fusion-pools-journal.json").exists())
        finally:
            proc.stdin.write("\n")
            proc.stdin.flush()
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, stdout + stderr)

    def test_checkout_and_home_symlink_ancestors_resolve_but_final_entries_do_not(self):
        alias = self.home / "alias"
        alias.symlink_to(self.home, target_is_directory=True)
        selected = alias / "checkout"
        aliased_home = alias / "custom-copilot"
        before = self.snapshot()
        n = self.option("coder", "gpt-6.1-sol")
        with mock.patch.dict(os.environ, {"COPILOT_HOME": str(aliased_home)}):
            rc, out, err = self.update([str(selected), str(n), "yes"])
            self.assertEqual(rc, 0, out + err)
            self.assertIn(str(self.project), out)
            self.assertIn(str(self.local), out)
            for path in (self.project, self.local):
                expected = json.loads(before[path])
                expected["routes"]["coder"]["models"].remove("gpt-6.1-sol")
                self.assertEqual(self.read_json(path), expected)
            rc, out, err = self.cli("fusion-status")
            self.assertEqual(rc, 0, out + err)
            self.assertIn("Advisory only", out)
            self.local.unlink()
            self.local.symlink_to(self.project)
            rc, out, err = self.cli("fusion-status")
            self.assertEqual(rc, 4, out + err)
            self.assertIn("symlink", err)
            self.assertNotIn("coder:", out)


class TestFusionEvidence(LiveRefreshCase):
    """Synthetic cached boards, not external model or pricing claims."""

    TEST_POLICY = None

    def test_cached_evidence_gates_and_price_provenance(self):
        b, error = self.mod.load_benchmark_module()
        self.assertIsNone(error)
        self.markdown = self.live_prices(new=10, cheap=15)
        self.markdown = b"\n".join(
            line.replace(b"$10", b"$5") if line.startswith(("| " + TERRA + " |").encode()) else line
            for line in self.markdown.splitlines())
        self.seed_cache()
        self.seed_docs()
        project = json.loads((ROOT / "config" / "fusion-pools.json").read_text())
        project["routes"]["coder"]["models"] = [SOL, NEW]
        local = copy.deepcopy(project)
        rows = ((SOL, "medium", "70%", "2026-11-05"),
                (NEW, "medium", "80%", "2026-11-05"),
                (TERRA, "medium", "85%", "2026-11-05"))

        def seed_board(board_rows, terminal_rows=None, age=0):
            Path(self.paths.benchmarks).unlink(missing_ok=True)
            def fetch(url, timeout, cap, deadline):
                if url == BOARD_PAGE + ".md":
                    return board_fixture(board_rows)
                if url == TERMINAL_BOARD_PAGE + ".md":
                    return board_fixture(terminal_rows or board_rows, terminal=True)
                pair = next(p for p in b.PAIRS if p["url"] == url)
                return comparison_fixture(pair)
            snapshot = self.pricing.load_official_pricing_context(now=NOW).get("snapshot")
            self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, False, True, snapshot)
            b.refresh(self.paths.benchmarks, NOW - age, True, fetcher=fetch)

        def coder_suggestions():
            return [item for item in self.mod.fusion_suggestions(self.paths, project, local, NOW)[0]
                    if item[:2] == ("coder", TERRA)]

        seed_board(rows)
        good = coder_suggestions()
        self.assertEqual(len(good), 1, good)
        for phrase in ("FrontierCode 2.0", "Terminal-Bench 4.1", "official rates", "reference", "medium"):
            self.assertIn(phrase, good[0][2])
        for case in ("unknown-date", "stale-date", "future-date", "wrong-effort", "stale-board",
                     "unavailable", "unknown-effort", "missing-price", "stale-price", "future-price",
                     "stale-capability", "future-capability", "terminal-regression", "unknown-reference"):
            with self.subTest(case=case):
                self.seed_cache()
                self.config["available_models"]["models"] = list(self.ids)
                self.config["verified_capabilities"]["models"][TERRA] = {
                    "reasoning_levels": ["low", "medium", "high", "xhigh"]}
                self.save_config()
                local["routes"]["coder"]["models"] = [SOL, NEW]
                changed_rows = list(rows)
                age = 0
                if case in ("unknown-date", "stale-date", "future-date", "wrong-effort"):
                    model, effort, value, date = changed_rows[-1]
                    date = {"unknown-date": "", "stale-date": "2020-01-01",
                            "future-date": "2027-01-01"}.get(case, date)
                    effort = "high" if case == "wrong-effort" else effort
                    changed_rows[-1] = (model, effort, value, date)
                elif case == "stale-board":
                    age = 10 * DAY
                elif case == "unavailable":
                    self.config["available_models"]["models"].remove(TERRA)
                    self.save_config()
                elif case == "unknown-effort":
                    del self.config["verified_capabilities"]["models"][TERRA]
                    self.save_config()
                elif case == "missing-price":
                    self.seed_cache(markdown=b"\n".join(
                        line for line in self.markdown.splitlines()
                        if not line.startswith(("| " + TERRA + " |").encode())))
                elif case in ("stale-price", "future-price"):
                    self.seed_cache(age=10 * DAY if case == "stale-price" else -DAY)
                elif case in ("stale-capability", "future-capability"):
                    self.seed_docs({s["key"]: 10 * DAY if case == "stale-capability" else -DAY
                                    for s in self.mod.CAPABILITY_SOURCES})
                elif case == "unknown-reference":
                    local["routes"]["coder"]["models"].append("fixture-unknown")
                terminal = list(rows)
                if case == "terminal-regression":
                    terminal[-1] = (TERRA, "medium", "10%", "2026-11-05")
                seed_board(changed_rows, terminal_rows=terminal, age=age)
                self.assertEqual(coder_suggestions(), [])
                self.seed_docs()
        self.assertEqual(self.fetches, [])


class TestFusionSourceBackedTransaction(LiveRefreshCase):
    """Full cached-evidence flow with an automatically discovered fixture model."""

    TEST_POLICY = None
    FUTURE = "fixture-future"
    SOURCE_SLUG = "unpredictable-source-v9"

    def setUp(self):
        with mock.patch.object(tempfile, "tempdir", os.path.realpath(tempfile.gettempdir())):
            super().setUp()
        self.checkout = self.home / "checkout"
        TestFusionPools.make_checkout(self, self.checkout)
        self.project = self.checkout / "config" / "fusion-pools.json"
        self.local = Path(self.paths.state_dir) / "fusion-pools.json"
        doc = self.read_json(self.project)
        doc["routes"]["coder"]["models"] = [SOL]
        self.write_json(self.project, doc)
        self.write_json(self.local, doc)
        self.config["pins"] = {"reviewer.stronger": {"model": "human-choice"}}
        self.ids.append(self.FUTURE)
        self.catalog["models"][self.FUTURE] = copy.deepcopy(self.catalog["models"][SOL])
        self.catalog["models"][self.FUTURE]["display_name"] = self.FUTURE
        self.save_catalog()
        self.doc_facts[self.FUTURE] = copy.deepcopy(self.doc_facts[SOL])
        self.config["available_models"]["models"].append(self.FUTURE)
        self.config["verified_capabilities"]["models"][self.FUTURE] = {
            "reasoning_levels": ["low", "medium", "high", "xhigh"]}
        self.save_config()
        self.markdown = self.live_prices(new=10, cheap=15)
        self.markdown = b"\n".join(
            line.replace(b"$10", b"$5") if line.startswith(("| " + self.FUTURE + " |").encode()) else line
            for line in self.markdown.splitlines())
        self.mapping = Path(self.paths.state_dir) / "benchmark-board-models.json"
        self.seed_docs()
        snapshot = self.seed_cache()
        self.b, error = self.mod.load_benchmark_module()
        self.assertIsNone(error)
        rows = ((SOL, "medium", "70%", "2026-11-05"),
                (self.FUTURE, "medium", "85%", "2026-11-05"))
        with mock.patch.dict(BOARD_MODELS, {self.FUTURE: (self.FUTURE, self.SOURCE_SLUG, "OpenAI")}):
            self.coding = board_fixture(rows)
            self.terminal = board_fixture(rows, terminal=True)
        self.board_pages = {BOARD_PAGE + ".md": self.coding, TERMINAL_BOARD_PAGE + ".md": self.terminal}
        self.board_calls = []

        def fetch(url, timeout, max_bytes):
            self.board_calls.append(url)
            if url in self.board_pages:
                return self.board_pages[url]
            pair = next(p for p in self.b.PAIRS if p["url"] == url)
            return comparison_fixture(pair)

        self.mod.BENCHMARK_FETCHER = fetch
        self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, True, False, snapshot)
        self.assertEqual(set(self.board_calls), set(APPROVED_BENCHMARK_URLS))
        self.assertFalse(self.mapping.exists(), "automatic discovery needs no user mapping")

    def snapshots(self):
        paths = (self.project, self.local, Path(self.paths.settings), Path(self.paths.user_config),
                 Path(self.paths.instructions), Path(self.paths.effective), Path(self.paths.state))
        return {p: p.read_bytes() if p.exists() else None for p in paths}

    def suggestions(self):
        return self.mod.fusion_suggestions(
            self.paths, self.read_json(self.project), self.read_json(self.local), NOW)[0]

    def candidate_number(self):
        suggestions = self.suggestions()
        numbers = [i for i, item in enumerate(suggestions, 1)
                   if item[:2] == ("coder", self.FUTURE)]
        self.assertEqual(len(numbers), 1, suggestions)
        return numbers[0]

    def update_real(self, answers):
        class Inputs(TerminalInput):
            def __init__(self, values):
                super().__init__()
                self.values = iter(values)

            def readline(self, *args):
                value = next(self.values, "")
                return (value() if callable(value) else value) + "\n"

        with mock.patch.object(self.mod.sys, "stdin", Inputs(answers)), \
                mock.patch.object(self.mod.time, "time", return_value=NOW):
            return self.cli("fusion-update")

    def test_future_model_is_discovered_from_both_boards_without_a_mapping(self):
        self.assertFalse(self.mapping.exists())
        self.assertNotEqual(self.SOURCE_SLUG, self.FUTURE)
        ctx = self.mod.build_context(self.paths, NOW)
        expected = [self.FUTURE, self.FUTURE, self.SOURCE_SLUG, "OpenAI"]
        for board in ctx["benchmarks"]["boards"].values():
            self.assertEqual(board["status"], "fresh")
            self.assertIn(expected, board["record"]["discovered_models"])
            self.assertEqual(board["record"]["results"][self.FUTURE]["medium"]["value"], 85.0)
        self.assertTrue(self.b.matching_board_identities(ctx["benchmarks"], (SOL, self.FUTURE)))
        self.candidate_number()
        self.assertFalse(self.mapping.exists())

    def test_real_discovered_candidate_confirmation_exact_diffs_and_single_reference(self):
        n = self.candidate_number()
        before = self.snapshots()

        def confirm():
            self.assertEqual(self.snapshots(), before)
            return "yes"

        rc, out, err = self.update_real([str(self.checkout), str(n), confirm])
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"{n:3}. add coder / {self.FUTURE}", out)
        for phrase in ("FrontierCode 2.0", "Terminal-Bench 4.1", "official rates",
                       "reference " + SOL, "effort medium", "not enforced"):
            self.assertIn(phrase, out)
        for path in (self.project, self.local):
            expected = json.loads(before[path])
            expected["routes"]["coder"]["models"].append(self.FUTURE)
            self.assertEqual(self.read_json(path), expected)
            expected_text = json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
            diff = "".join(difflib.unified_diff(
                before[path].decode().splitlines(True), expected_text.splitlines(True),
                fromfile=str(path), tofile=str(path)))
            self.assertIn(diff, out)
        for path in before:
            if path not in (self.project, self.local):
                self.assertEqual(self.snapshots()[path], before[path])
        self.assertEqual(set(self.board_calls), set(APPROVED_BENCHMARK_URLS))

    def test_actual_evidence_becoming_stale_or_future_before_confirmation_refuses(self):
        for evidence in ("price-stale", "price-future", "benchmark-stale", "benchmark-future"):
            with self.subTest(evidence=evidence):
                self.seed_cache()
                original_board = Path(self.paths.benchmarks).read_bytes()
                before = self.snapshots()
                n = self.candidate_number()

                def change_evidence():
                    age = 10 * DAY if evidence.endswith("stale") else -DAY
                    if evidence.startswith("price"):
                        self.seed_cache(age=age)
                    else:
                        cache = self.read_json(self.paths.benchmarks)
                        for record in cache["records"].values():
                            record["fetched_epoch"] = NOW - age
                            record["fetched_at"] = self.mod.now_iso(NOW - age)
                        self.write_json(self.paths.benchmarks, cache)
                    return "yes"

                try:
                    rc, out, err = self.update_real([str(self.checkout), str(n), change_evidence])
                    self.assertEqual(rc, 4, out + err)
                    self.assertIn("evidence changed since preview", err)
                    self.assertEqual(self.snapshots(), before)
                    self.assertFalse((Path(self.paths.state_dir) / "fusion-pools-journal.json").exists())
                finally:
                    self.write(self.paths.benchmarks, original_board)

    def test_promotional_price_expiry_and_conditions_gate_candidate_and_reference(self):
        cases = (
            ("Discount pricing until 2026-12-01", True),
            ("Discount pricing until 2026-11-15", False),
            ("Discount pricing until 2026-11-16", False),
            ("50% off until 2026-12-01", True),
            ("50% off until 2026-11-15", False),
            ("50% off until someday", False),
            ("50% off until 2026-13-01", False),
            ("50% off", False),
            ("Promotional pricing", False),
            ("Discount pricing until 2026-12-01 subject to eligibility", False),
            ("Discount pricing starting 2026-12-01 until 2027-01-01", False),
            ("Special rates for enterprise accounts only", False),
            ("Standard pricing", True),
            ("Standard pricing.", True),
        )
        for model in (SOL, self.FUTURE):
            for note, offered in cases:
                with self.subTest(model=model, note=note):
                    source = self.markdown.replace(
                        ("| " + model + " |").encode(), ("| " + model + "[^promo] |").encode())
                    source += ("\n\n[^promo]: " + note + "\n").encode()
                    snapshot = self.seed_cache(markdown=source)
                    self.assertEqual(snapshot["models"][model]["notes"], [note])
                    found = any(item[:2] == ("coder", self.FUTURE) for item in self.suggestions())
                    self.assertEqual(found, offered)

    def test_future_promotions_with_unverified_eligibility_are_not_suggested(self):
        cases = (
            ("Discount pricing until 2026-12-31", None, True),
            ("Discount pricing until 2026-12-31 for enterprise accounts only", None, False),
            ("50% off until 2026-12-31 for new subscribers", None, False),
            ("Discount pricing until 2026-12-31", "Available for enterprise accounts only.", False),
        )
        for model in (SOL, self.FUTURE):
            for note, condition, offered in cases:
                with self.subTest(model=model, note=note, condition=condition):
                    refs = "[^promo][^condition]" if condition else "[^promo]"
                    source = self.markdown.replace(
                        ("| " + model + " |").encode(), ("| " + model + refs + " |").encode())
                    source += ("\n\n[^promo]: " + note + "\n").encode()
                    if condition:
                        source += ("[^condition]: " + condition + "\n").encode()
                    snapshot = self.seed_cache(markdown=source)
                    self.assertEqual(snapshot["models"][model]["notes"],
                                     [note] + ([condition] if condition else []))
                    before = self.snapshots()
                    self.assertEqual(any(item[:2] == ("coder", self.FUTURE)
                                         for item in self.suggestions()), offered)
                    self.assertEqual(self.snapshots(), before)

    def test_regular_p_does_not_count_uncorroborated_board_identity(self):
        # Equal official prices leave the discovered model's benchmark as
        # the only reason to draft it; the fixture is not a quality claim.
        self.markdown = b"\n".join(
            line.replace(b"$5", b"$10") if line.startswith(("| " + self.FUTURE + " |").encode()) else line
            for line in self.markdown.splitlines())
        self.seed_cache()
        before = self.snapshots()
        ctx = self.mod.build_context(self.paths, NOW)
        comparison = self.mod.benchmark_comparison(ctx, SOL, self.FUTURE, "medium", "medium", "coder")
        self.assertEqual(comparison["verdict"], "favours")
        self.assertTrue(comparison["counted"])
        rc, out, err = self.cli("propose", "--review", "--draft", "--offline")
        self.assertEqual(rc, 0, out + err)
        doc = self.read_json(self.paths.proposal)
        row = next(item for item in doc["draft"]["rows"] if item["route"] == "coder")
        self.assertEqual((row["decision"], row["basis"], row["values"]["model"]),
                         ("open", "benchmark", self.FUTURE))
        self.assertEqual(self.snapshots(), before)

        self.board_pages[TERMINAL_BOARD_PAGE + ".md"] = self.terminal.replace(
            self.SOURCE_SLUG.encode(), b"conflicting-source-slug")
        Path(self.paths.benchmarks).unlink()
        self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, True, False, self.seed_cache())
        ctx = self.mod.build_context(self.paths, NOW)
        for current, candidate in ((SOL, self.FUTURE), (self.FUTURE, SOL)):
            comparison = self.mod.benchmark_comparison(ctx, current, candidate, "medium", "medium", "coder")
            self.assertEqual(comparison["counted"], [])
            self.assertEqual((comparison["higher"], comparison["lower"]), (0, 0))
            self.assertTrue(comparison["conflicts"], comparison)
        Path(self.paths.proposal).unlink(missing_ok=True)
        rc, out, err = self.cli("propose", "--review", "--draft", "--offline")
        self.assertIn(rc, (0, 3), out + err)
        if Path(self.paths.proposal).exists():
            doc = self.read_json(self.paths.proposal)
            row = next(item for item in doc["draft"]["rows"] if item["route"] == "coder")
            self.assertFalse(row["basis"] == "benchmark" and row["values"]["model"] == self.FUTURE, row)
        self.assertEqual(self.snapshots(), before)

    def test_fusion_refuses_when_nonwinning_pool_reference_has_conflicting_slugs(self):
        for path in (self.project, self.local):
            doc = self.read_json(path)
            doc["routes"]["coder"]["models"] = [SOL, self.FUTURE]
            self.write_json(path, doc)
        self.markdown = b"\n".join(
            line.replace(b"$5", b"$10") if line.startswith(("| " + self.FUTURE + " |").encode())
            else line.replace(b"$10", b"$5") if line.startswith(("| " + TERRA + " |").encode())
            else line for line in self.markdown.splitlines())
        rows = ((SOL, "medium", "80%", "2026-11-05"),
                (self.FUTURE, "medium", "70%", "2026-11-05"),
                (TERRA, "medium", "85%", "2026-11-05"))
        with mock.patch.dict(BOARD_MODELS, {self.FUTURE: (self.FUTURE, self.SOURCE_SLUG, "OpenAI")}):
            coding = board_fixture(rows)
            terminal = board_fixture(rows, terminal=True)
        self.board_pages = {BOARD_PAGE + ".md": coding, TERMINAL_BOARD_PAGE + ".md": terminal}
        Path(self.paths.benchmarks).unlink()
        self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, True, False, self.seed_cache())
        before = self.snapshots()
        matches = [item for item in self.suggestions() if item[:2] == ("coder", TERRA)]
        self.assertEqual(len(matches), 1, matches)
        self.assertIn("reference " + SOL, matches[0][2])
        rc, out, err = self.update_real([str(self.checkout), ""])
        self.assertEqual(rc, 3, out + err)
        self.assertIn("add coder / " + TERRA, out)
        self.assertEqual(self.snapshots(), before)

        self.board_pages[TERMINAL_BOARD_PAGE + ".md"] = terminal.replace(
            self.SOURCE_SLUG.encode(), b"conflicting-source-slug")
        Path(self.paths.benchmarks).unlink()
        self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, True, False, self.seed_cache())
        self.assertFalse(any(item[:2] == ("coder", TERRA) for item in self.suggestions()))
        rc, out, err = self.update_real([str(self.checkout), ""])
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("add coder / " + TERRA, out)
        self.assertEqual(self.snapshots(), before)

    def test_ambiguous_leaderboard_identities_never_authorize_addition(self):
        self.candidate_number()
        future_line = next(line for line in self.coding.splitlines(keepends=True)
                           if self.SOURCE_SLUG.encode() in line)
        slug = self.SOURCE_SLUG.encode()
        for case in ("different-slugs-same-name", "same-slug-different-name", "wrong-provider",
                     "wrong-name-case", "duplicate-row", "cross-board-slug-mismatch"):
            with self.subTest(case=case):
                coding, terminal = self.coding, self.terminal
                if case == "different-slugs-same-name":
                    coding += future_line.replace(slug, b"another-future-slug")
                elif case == "same-slug-different-name":
                    coding += future_line.replace(b"[fixture-future](", b"[Different Model](")
                elif case == "wrong-provider":
                    coding += future_line.replace(b"OpenAI |", b"Other Provider |")
                elif case == "wrong-name-case":
                    coding = coding.replace(future_line, future_line.replace(
                        b"[fixture-future](", b"[Fixture-future]("))
                elif case == "duplicate-row":
                    coding += future_line
                else:
                    terminal = terminal.replace(slug, b"another-future-slug")
                self.board_pages = {BOARD_PAGE + ".md": coding, TERMINAL_BOARD_PAGE + ".md": terminal}
                Path(self.paths.benchmarks).unlink()
                before = self.snapshots()
                self.mod.refresh_benchmarks(self.paths, NOW, self.pricing, True, False, self.seed_cache())
                self.assertFalse(any(item[:2] == ("coder", self.FUTURE) for item in self.suggestions()))
                self.assertEqual(self.snapshots(), before)
                self.assertFalse(self.mapping.exists())
                self.assertEqual(set(self.board_calls), set(APPROVED_BENCHMARK_URLS))


if __name__ == "__main__":
    unittest.main()
