#!/usr/bin/env python3
"""
Regression tests for the 8-agent pipeline:

  1. Agent inventory/frontmatter expectations — exactly the 8 expected
     `agents/*.agent.md` files exist, each with the expected `name`/
     `model`/`tools` frontmatter, and the retired `fixer.agent.md` is
     gone. Also asserts every agent's `description` explicitly reinforces
     bounded scope / no-duplicated-work, per the pipeline's cost-control
     design.
  2. Retired `fixer` agent cleanup on install — a previously-installed,
     manifest-managed `~/.copilot/agents/fixer.agent.md` (or a symlink
     into this repo checkout) is removed and pruned from the install
     manifest by `scripts/install.sh`; an unmanaged file at that path is
     always left untouched. Mirrors the installer smoke test in
     .github/workflows/ci.yml as a reusable, individually-diagnosable
     unit test.

Self-contained: stdlib-only (unittest), no network, no writes outside
per-test temp directories. Test environments are hermetic: toolkit-related
env vars (COPILOT_HOME, COPILOT_TASK_REPORTS_DIR, etc.) are cleared/
overridden per test so no test can read or write real user data.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTS_DIR = os.path.join(REPO_ROOT, "agents")
ROUTING_CONFIG = os.path.join(REPO_ROOT, "config", "agent-routing.yaml")
ORCHESTRATOR_INSTRUCTIONS = os.path.join(
    REPO_ROOT, "instructions", "copilot-instructions.md"
)
INSTALL_SH = os.path.join(REPO_ROOT, "scripts", "install.sh")
UNINSTALL_SH = os.path.join(REPO_ROOT, "scripts", "uninstall.sh")
REQUEST_PRICING_SOURCE = os.path.join(REPO_ROOT, "config", "request-pricing.json")

EXPECTED_AGENTS = {
    # This is this release's shipped, CI-validated *repository default* for
    # each agent — not a restriction on what any individual installation
    # may run. Personal overrides belong in `/subagents` inside a Copilot
    # CLI session and don't touch this repo's frontmatter at all. If you
    # intentionally change a shipped default in `agents/*.agent.md` source
    # (not a personal `/subagents` override), update this map to match, per
    # README.md's "Agent pipeline" section.
    "discovery": {
        "model": "auto",
        "reasoningEffort": "low",
        "tools": ["read", "search"],
    },
    "planner": {
        "model": "auto",
        "reasoningEffort": "medium",
        "tools": ["read", "search", "web"],
    },
    "coder": {
        "model": "auto",
        "reasoningEffort": "medium",
        "tools": ["*"],
    },
    "intermediate-coder": {
        "model": "auto",
        "reasoningEffort": "high",
        "tools": ["*"],
    },
    "senior-coder": {
        "model": "auto",
        "reasoningEffort": "high",
        "tools": ["*"],
    },
    "reviewer": {
        "model": "auto",
        "reasoningEffort": "high",
        "tools": ["read", "search", "execute"],
    },
    "tester": {
        "model": "auto",
        "reasoningEffort": "xhigh",
        "tools": ["*"],
    },
    "test-reviewer": {
        "model": "auto",
        "reasoningEffort": "high",
        "tools": ["read", "search", "execute"],
    },
}

EXPECTED_ROUTING = {
    "agents": {
        "discovery": {
            "role": "Codebase Mapping Specialist",
            "model": "auto",
            "reasoning_effort": "low",
            "context_tier": "long_context",
        },
        "planner": {
            "role": "Implementation Planner",
            "model": "auto",
            "reasoning_effort": "medium",
            "context_tier": "long_context",
        },
        "coder": {
            "role": "Routine Implementation Engineer",
            "model": "auto",
            "reasoning_effort": "medium",
            "context_tier": "default",
        },
        "intermediate-coder": {
            "role": "Intermediate Implementation Engineer",
            "model": "auto",
            "reasoning_effort": "high",
            "context_tier": "default",
        },
        "senior-coder": {
            "role": "Senior Software Engineer / Architect",
            "model": "auto",
            "reasoning_effort": "high",
            "context_tier": "long_context",
        },
        "reviewer": {
            "role": "Code Review Specialist",
            "model": "auto",
            "reasoning_effort": "high",
            "context_tier": "long_context",
        },
        "tester": {
            "role": "Test Engineer",
            "model": "auto",
            "reasoning_effort": "xhigh",
            "context_tier": "default",
        },
        "test-reviewer": {
            "role": "Test Coverage Reviewer",
            "model": "auto",
            "reasoning_effort": "high",
            "context_tier": "long_context",
        },
    },
    "built_in_tools": {
        "task": {
            "role": "Mechanical Shell Task Executor",
            "model": "auto",
            "reasoning_effort": "low",
            "context_tier": "default",
        },
    },
    "task_routing": {
        "small_casual_implementation": {
            "agent": "coder",
            "model": "auto",
            "reasoning_effort": "low",
            "context_tier": "default",
        },
        "code_review": {
            "required_after_every_code_change": True,
            "exempt_change_types": ["pure_prose_docs", "mechanical_git_only"],
            "default": {
                "agent": "reviewer",
                "model": "auto",
                "reasoning_effort": "high",
                "context_tier": "long_context",
            },
            "stronger_override": {
                "when": [
                    "senior_coder_authored",
                    "complex_or_high_risk",
                    "implementation_model_unknown",
                ],
                "agent": "reviewer",
                "model": "auto",
                "reasoning_effort": "high",
                "context_tier": "long_context",
            },
            "review_budget": (
                "one_comprehensive_pass_plus_up_to_3_focused_verification_rounds"
            ),
            "broad_review_timing": "after_complete_code_and_test_batch",
            "review_record_command": "copilot-task-report.py record-review",
        },
        "orchestration_policy": {
            "main_session_direct": [
                "simple_questions",
                "single_continuous_investigation",
                "genuinely_trivial_edits_when_handoff_costs_more",
            ],
            "delegate_when": [
                "substantial_separate_context", "demonstrable_net_cost_benefit",
            ],
            "delegate_tiny_commands_by_default": False,
            "trivial_main_session_edits_still_reviewed": True,
            "handoff_granularity": "one_complete_bounded_batch_per_implementer",
            "test_before_single_broad_review": True,
            "parallel_only_for": "independent_reads_or_non_overlapping_writes",
            "finding_triage": "fix_significant_defer_optional_polish",
            "budget_exhaustion": "single_actionable_escalation_then_wait",
            "budget_extension_requires": "explicit_user_authorization",
            "automatic_new_cycle_on_exhaustion": False,
            "delivery_metrics": [
                "completion", "cost", "elapsed_time",
                "confirmed_material_defects_and_regressions",
            ],
            "delivery_tracking_scope": "meaningful_multi_agent_features_only",
            "delivery_record_commands": [
                "copilot-task-report.py record-delivery",
                "copilot-task-report.py feature-calls",
                "copilot-task-report.py record-feature-usage",
            ],
        },
    },
    "routing_approval": {
        "required_tiers": ["standard", "complex", "high-risk"],
        "required_for_broad_discovery_or_design_planning": True,
        "allowed_preapproval_work": "minimal_reads_for_classification",
        "prompt_choices": [
            "approve_recommended_delegation",
            "main_session_alternative",
            "custom_routing",
        ],
        "approval_authorizes": "routing_only",
        "require_renewed_approval_for_significant_route_changes": True,
        "cancellation_or_decline": "stop_without_substantive_work",
        "if_ask_user_unavailable": (
            "pause_and_request_plain_text_approval_if_runtime_supports"
        ),
    },
}


def parse_frontmatter(path):
    """Parse the `key: value` YAML-ish frontmatter block of an agent file.

    Returns a dict with string values for scalar fields (name, description,
    model) and a list of strings for the `tools` field. Deliberately
    simple/regex-based to match this repo's frontmatter style, not a full
    YAML parser.
    """
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    match = re.match(r"^---\n(.*?)\n---\n", content, re.DOTALL)
    if not match:
        raise AssertionError(f"{path}: no frontmatter block found")
    block = match.group(1)
    result = {}
    for line in block.splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key == "tools":
            tools_match = re.findall(r'"([^"]*)"', value)
            result[key] = tools_match
        else:
            result[key] = value
    return result


def parse_agent_routing(path):
    """Parse config/agent-routing.yaml's intentionally-small schema.

    The project avoids a PyYAML dependency for tests. This parser is
    deliberately limited to the exact repository-owned format:
    root section -> route name -> scalar fields + optional one-line
    copilot map, plus typed scalar/list fields in `routing_approval` and
    the nested `task_routing.code_review` mapping.
    """
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    result = {
        "agents": {},
        "built_in_tools": {},
        "task_routing": {},
        "routing_approval": {},
    }
    current_section = None
    current_route = None
    current_nested_route = None
    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        section_match = re.match(r"^([a-z_]+):$", line)
        if section_match:
            section = section_match.group(1)
            if section not in result:
                raise AssertionError(f"unexpected routing section: {section}")
            current_section = section
            current_route = None
            current_nested_route = None
            continue
        if (
            line
            and not line.startswith((" ", "#"))
            and ":" in line
        ):
            raise AssertionError(f"unexpected top-level routing entry: {line}")
        if current_section == "routing_approval":
            approval_match = re.match(r"^  ([a-z_]+): (.+)$", line)
            if approval_match:
                key, value = approval_match.groups()
                if value == "true":
                    parsed_value = True
                elif value == "false":
                    parsed_value = False
                elif value.startswith("[") and value.endswith("]"):
                    items = value[1:-1].strip()
                    parsed_value = (
                        [item.strip() for item in items.split(",")]
                        if items
                        else []
                    )
                else:
                    parsed_value = value
                result[current_section][key] = parsed_value
            continue
        route_match = re.match(r"^  ([a-z][a-z_-]*):$", line)
        if route_match:
            current_route = route_match.group(1)
            current_nested_route = None
            if current_section is not None:
                result[current_section][current_route] = {}
            continue
        if current_section == "task_routing" and current_route is not None:
            nested_route_match = re.match(r"^    ([a-z][a-z_-]*):$", line)
            if nested_route_match:
                current_nested_route = nested_route_match.group(1)
                result[current_section][current_route][current_nested_route] = {}
                continue

            direct_field_match = re.match(r"^    ([a-z_]+): (.+)$", line)
            nested_field_match = re.match(r"^      ([a-z_]+): (.+)$", line)
            field_match = nested_field_match or direct_field_match
            if field_match:
                key, value = field_match.groups()
                if value == "true":
                    parsed_value = True
                elif value == "false":
                    parsed_value = False
                elif value.startswith("[") and value.endswith("]"):
                    items = value[1:-1].strip()
                    parsed_value = (
                        [item.strip() for item in items.split(",")]
                        if items
                        else []
                    )
                else:
                    parsed_value = value
                destination = result[current_section][current_route]
                if nested_field_match and current_nested_route:
                    destination = destination[current_nested_route]
                elif direct_field_match:
                    current_nested_route = None
                destination[key] = parsed_value
            continue
        if current_section is None or current_route is None:
            continue
        copilot_match = re.match(r"^    copilot: \{ (.+) \}$", line)
        if copilot_match:
            for item in copilot_match.group(1).split(", "):
                key, _, value = item.partition(": ")
                result[current_section][current_route][key] = value
            continue
        scalar_match = re.match(r"^    ([a-z_]+): (.+)$", line)
        if scalar_match:
            result[current_section][current_route][scalar_match.group(1)] = (
                scalar_match.group(2)
            )
    return result


class TestAgentInventory(unittest.TestCase):
    def test_shipped_fusion_default_profiles_models_and_conditions(self):
        routes = {
            "orchestrator": ("balance", ["gpt-6.2-sol", "gpt-6.1-sol", "claude-sonnet-5.5"]),
            "discovery": ("efficiency", ["gpt-6-luna", "claude-haiku-5.5", "gpt-6.1-terra"]),
            "planner": ("balance", ["gpt-6.2-sol", "gpt-6.1-sol", "gemini-4-hydrogen"]),
            "coder": ("balance", ["gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra", "gemini-4-hydrogen"]),
            "coder.small_casual": ("efficiency", ["gpt-6.1-terra", "claude-haiku-5.5"]),
            "intermediate-coder": ("balance", ["gpt-6.2-sol", "gpt-6.1-sol", "gemini-4-hydrogen"]),
            "senior-coder": ("intelligence", ["claude-opus-5.5", "gpt-6.2-sol", "gemini-4-neon", "gemini-4-carbon"]),
            "reviewer": ("intelligence", ["claude-sonnet-5.5", "gpt-6.1-terra", "gemini-4-hydrogen"]),
            "reviewer.stronger": ("intelligence", ["claude-opus-5.5", "claude-sonnet-5.5", "gemini-4-neon"]),
            "tester": ("balance", ["gpt-6.2-sol", "gpt-6.1-sol", "gemini-4-hydrogen"]),
            "test-reviewer": ("intelligence", ["claude-sonnet-5.5", "gpt-6.1-terra", "gemini-4-hydrogen"]),
            "task": ("efficiency", ["gpt-6-luna", "claude-haiku-5.5", "gpt-6.1-terra"]),
        }
        doc = json.loads(Path(REPO_ROOT, "config", "fusion-pools.json").read_text())
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(doc["kind"], "copilot-toolkit-fusion-pools")
        self.assertEqual(doc["routes"],
                         {key: {"profile": profile, "models": models}
                          for key, (profile, models) in routes.items()})
        self.assertIn("neither profiles nor pools constrain the runtime", doc["notice"])
        hydrogen = doc["constraints"]["gemini-4-hydrogen"]
        for phrase in ("high or xhigh", "verifiably applied", "otherwise omit", "unverified"):
            self.assertIn(phrase, hydrogen)
        self.assertIn("Never send confidential data to prohibited providers", doc["constraints"]["provider"])
        self.assertIn("does not establish provider safety", doc["constraints"]["provider"])

    def test_auto_privacy_language_keeps_unknown_distinct_from_provider_selection(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, encoding="utf-8") as handle:
            text = " ".join(handle.read().split())
        for phrase in (
                "An unverified Auto route is not evidence that a third-party provider was selected",
                "Do not demand fixed `/subagents` settings merely because provider exclusion is unverified",
                "Do not send confidential or otherwise sensitive data to prohibited providers",
                "advisory pool membership do not waive privacy requirements or prove provider safety"):
            self.assertIn(phrase, text)
        readme = " ".join(Path(REPO_ROOT, "README.md").read_text().split())
        for phrase in (
                "An unverified Auto route is not evidence that a third-party provider was selected",
                "Never send sensitive data to prohibited providers",
                "provider safety cannot be established",
                "Per-task choices do not authorize persistent settings changes"):
            self.assertIn(phrase, readme)

    def test_small_casual_implementation_and_questions_have_distinct_routes(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, "r", encoding="utf-8") as f:
            instructions = " ".join(f.read().split()).lower()

        required_phrases = (
            "for small or casual implementation/edit requests, delegate implementation using the `task` tool to invoke the named custom agent `coder`",
            "model: auto`, `reasoning_effort: low`, and `context_tier: default`",
            "this is the default implementation delegation for meaningful small/casual work, not a route to the built-in `task` shell executor",
            "the main session defines the scope, coordinates the work, and retains oversight of the result",
            "genuinely trivial edits are the exception: when the handoff would cost more than the edit itself",
            "the main session may make the edit directly and say so",
            "still gets the independent `reviewer` pass; the main session never reviews its own change",
            "simple informational questions should be answered directly in the main session",
            "routine shell/git and other mechanical command execution remains the built-in `task` route described above; do not use `coder` for mechanics",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, instructions)

    def test_coordination_policy_keeps_batch_review_and_budget_guards_in_sync(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, encoding="utf-8") as f:
            instructions = f.read()
        start = instructions.index("## Efficient orchestration")
        end = instructions.index("### Budget exhaustion", start)
        rules = instructions[start:end]
        self.assertEqual(
            re.findall(r"^\d\. \*\*([^*]+)\*\*", rules, re.MULTILINE),
            ["Direct work.", "Batch handoffs.", "Parallelism.", "Finding triage.",
             "Budget exhaustion.", "Delivery metrics."],
        )
        normalized = " ".join(rules.split())
        for requirement in (
            "single continuous investigation",
            "substantial separate context",
            "run before **one** broad `reviewer` pass",
            "independent reads or work with non-overlapping writes",
            "Defer optional polish and style",
            "no extra round, automatic new cycle, budget reset",
            "confirmed material defects/regressions",
            "never by how many agents ran",
            "trivial questions and one-line operations need no tracking",
        ):
            with self.subTest(requirement=requirement):
                self.assertIn(requirement, normalized)
        # Existing whole-map/frontmatter assertions still pin every model,
        # effort and context value; the new policy is additive, not ignored.
        self.assertEqual(parse_agent_routing(ROUTING_CONFIG), EXPECTED_ROUTING)
        for path, direct_phrase in (
            ("README.md", "genuinely trivial edits"),
            ("docs/architecture.md", "genuinely trivial edits"),
        ):
            with self.subTest(document=path):
                with open(os.path.join(REPO_ROOT, path), encoding="utf-8") as f:
                    text = " ".join(f.read().split()).lower()
                self.assertIn(direct_phrase, text)
                self.assertIn("independent", text)
                self.assertIn("record-delivery", text)
                self.assertIn("record-feature-usage", text)

    def test_orchestrator_requires_explicit_stage_skip_communication(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, "r", encoding="utf-8") as f:
            instructions = f.read()

        required_phrases = (
            "## Mandatory stage communication",
            "Before starting substantive work",
            "names every stage or grouped set of stages being skipped",
            "Do not wait until the user asks",
            "do not rely only on the final answer",
            "compact `Stages:` line",
            "For a pure question or informational request",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, instructions)

    def test_task_route_is_a_builtin_not_a_ninth_custom_agent(self):
        routing = parse_agent_routing(ROUTING_CONFIG)

        self.assertEqual(
            set(routing),
            {"agents", "built_in_tools", "task_routing", "routing_approval"},
        )
        self.assertEqual(set(routing["agents"]), set(EXPECTED_AGENTS))
        self.assertEqual(len(EXPECTED_AGENTS), 8)
        self.assertNotIn("task", EXPECTED_AGENTS)
        self.assertNotIn("task", routing["agents"])
        self.assertIn("task", routing["built_in_tools"])
        self.assertFalse(os.path.exists(os.path.join(AGENTS_DIR, "task.agent.md")))

    def test_task_builtin_route_uses_expected_low_cost_parameters(self):
        task_route = parse_agent_routing(ROUTING_CONFIG)["built_in_tools"]["task"]
        self.assertEqual(
            task_route,
            {
                "role": "Mechanical Shell Task Executor",
                "model": "auto",
                "reasoning_effort": "low",
                "context_tier": "default",
            },
        )

    def test_builtin_task_route_is_documented_as_cost_saving_without_coding_stage(self):
        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            readme = " ".join(f.read().split()).lower()

        required_phrases = (
            "`task` (copilot cli built-in; not a custom agent)",
            "has no `agents/task.agent.md`",
            "cost-saving operation, even when no coding-agent stage is warranted",
            "main session remains responsible for defining scope and checking the result",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, readme)

    def test_builtin_task_delegation_safety_policy_is_documented(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, "r", encoding="utf-8") as f:
            instructions = " ".join(f.read().split()).lower()

        required_phrases = (
            "the main session initiates that delegation and retains oversight",
            "keep its assignment to the exact operation and scope",
            "or start another agent",
            "`discovery` is a read-only codebase-mapping role",
            "must never be selected to execute commands or commits",
            "never commit or push unless the user explicitly asks",
            "limit staging to the requested changes, and preserve unrelated dirty edits",
            "do not delegate destructive operations or unreviewed changes without authorization",
            "if the task tool is unavailable, or a command requires security-sensitive or complex judgment",
            "handle it in the main session and tell the user why",
            "do not route mechanical shell/git work to `coder`, `intermediate-coder`, `senior-coder`, or `reviewer`",
            "never spend an opus/senior-coder call on command execution",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, instructions)

    def test_exactly_expected_agent_files_exist(self):
        found = {
            os.path.splitext(os.path.splitext(name)[0])[0]
            for name in os.listdir(AGENTS_DIR)
            if name.endswith(".agent.md")
        }
        self.assertEqual(found, set(EXPECTED_AGENTS.keys()))

    def test_fixer_agent_is_retired(self):
        self.assertFalse(
            os.path.exists(os.path.join(AGENTS_DIR, "fixer.agent.md")),
            "agents/fixer.agent.md must be deleted; implementers own their targeted fixes",
        )

    def test_each_agent_frontmatter_matches_shipped_repo_defaults(self):
        # Validates this release's shipped repository defaults, which CI
        # keeps in sync with EXPECTED_AGENTS above. This does not forbid a
        # personal `/subagents` model override for your own installation —
        # that's a per-installation setting, not a source-file change, and
        # is out of scope for this test. It only catches an *unintentional*
        # drift between agents/*.agent.md source and the documented spec;
        # an intentional source-frontmatter change must update
        # EXPECTED_AGENTS in the same commit.
        for name, expected in EXPECTED_AGENTS.items():
            path = os.path.join(AGENTS_DIR, f"{name}.agent.md")
            with self.subTest(agent=name):
                self.assertTrue(os.path.isfile(path), f"missing {path}")
                fm = parse_frontmatter(path)
                self.assertEqual(fm.get("name"), name)
                self.assertEqual(
                    fm.get("model"),
                    expected["model"],
                    f"{name}.agent.md's shipped default model changed; if "
                    "intentional, update EXPECTED_AGENTS to match (personal "
                    "overrides should use /subagents instead of editing "
                    "source)",
                )
                self.assertEqual(fm.get("tools"), expected["tools"])
                self.assertEqual(
                    fm.get("reasoningEffort"),
                    expected["reasoningEffort"],
                    f"{name}.agent.md's shipped default reasoningEffort "
                    "changed; if intentional, update EXPECTED_AGENTS to "
                    "match",
                )
                self.assertTrue(
                    fm.get("description"),
                    f"{name}.agent.md must have a non-empty description",
                )

    def test_structured_routing_config_matches_agent_defaults(self):
        routing = parse_agent_routing(ROUTING_CONFIG)
        self.assertEqual(routing, EXPECTED_ROUTING)

        for name, expected in EXPECTED_AGENTS.items():
            with self.subTest(agent=name):
                self.assertEqual(
                    routing["agents"][name]["model"], expected["model"]
                )
                self.assertEqual(
                    routing["agents"][name]["reasoning_effort"],
                    expected["reasoningEffort"],
                )

    def test_documented_agent_routing_matches_config_and_small_casual_auto(self):
        routing = parse_agent_routing(ROUTING_CONFIG)
        with open(os.path.join(REPO_ROOT, "README.md"), "r", encoding="utf-8") as f:
            readme_lines = f.read().splitlines()
        agent_rows = {
            name: next(
                (line for line in readme_lines if line.startswith(f"| `{name}` |")),
                None,
            )
            for name in EXPECTED_AGENTS
        }

        instructions_path = ORCHESTRATOR_INSTRUCTIONS
        with open(instructions_path, "r", encoding="utf-8") as f:
            instructions_lines = f.read().splitlines()
        table_header = "| Agent | Model | Reasoning effort | Context tier |"
        table_start = instructions_lines.index(table_header)
        instruction_rows = {}
        for line in instructions_lines[table_start + 2:]:
            if not line.startswith("|"):
                break
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) != 4:
                continue
            match = re.fullmatch(
                r"`([^`]+)`(?: (default|stronger override))?",
                cells[0],
            )
            if not match:
                continue
            name, variant = match.groups()
            if name not in EXPECTED_AGENTS:
                continue
            if name == "reviewer" and variant != "default":
                continue
            instruction_rows[name] = tuple(cells[1:])

        for name, row in agent_rows.items():
            with self.subTest(agent=name):
                self.assertIsNotNone(row, f"README routing table is missing {name}")
                cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
                self.assertEqual(len(cells), 3, f"unexpected README routing row for {name}")
                model_and_effort = re.match(
                    r"`([^`]+)` \(effort: `([^`]+)`",
                    cells[2],
                )
                self.assertIsNotNone(
                    model_and_effort,
                    f"README routing row for {name} should render model and effort",
                )
                self.assertEqual(
                    model_and_effort.groups(),
                    (
                        routing["agents"][name]["model"],
                        routing["agents"][name]["reasoning_effort"],
                    ),
                )

                expected_instruction_row = (
                    f"`{routing['agents'][name]['model']}`",
                    f"`{routing['agents'][name]['reasoning_effort']}`",
                    f"`{routing['agents'][name]['context_tier']}`",
                )
                self.assertEqual(
                    instruction_rows.get(name),
                    expected_instruction_row,
                    "instructions hard-routing row should match config model, effort, and context",
                )

        small_casual = routing["task_routing"]["small_casual_implementation"]
        self.assertEqual(small_casual["model"], "auto")
        self.assertEqual(small_casual["reasoning_effort"], "low")
        self.assertTrue(
            any(
                "| `coder` |" in line
                and "small/casual: `low`" in line
                for line in readme_lines
            ),
            "README should distinguish small/casual low effort from default coder medium",
        )

    def test_code_review_routing_is_mandatory_with_conditional_model_override(self):
        policy = parse_agent_routing(ROUTING_CONFIG)["task_routing"]["code_review"]

        self.assertIs(type(policy["required_after_every_code_change"]), bool)
        self.assertTrue(policy["required_after_every_code_change"])
        self.assertEqual(
            policy["exempt_change_types"],
            ["pure_prose_docs", "mechanical_git_only"],
        )
        self.assertEqual(
            policy["default"],
            {
                "agent": "reviewer",
                "model": "auto",
                "reasoning_effort": "high",
                "context_tier": "long_context",
            },
        )
        self.assertEqual(
            policy["stronger_override"],
            {
                "when": [
                    "senior_coder_authored",
                    "complex_or_high_risk",
                    "implementation_model_unknown",
                ],
                "agent": "reviewer",
                "model": "auto",
                "reasoning_effort": "high",
                "context_tier": "long_context",
            },
        )
        self.assertEqual(
            policy["review_budget"],
            "one_comprehensive_pass_plus_up_to_3_focused_verification_rounds",
        )

    def test_intermediate_coder_is_an_alternative_and_fixes_return_to_the_owner(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, encoding="utf-8") as f:
            instructions = f.read()
        matrix = instructions.split("## Task tiers and stage-selection matrix", 1)[1].split(
            "## Stage-by-stage rules", 1)[0]
        rows = [line.strip("|").split("|") for line in matrix.splitlines() if line.startswith("| **")]
        tiers = {cells[0].strip(): [cell.strip() for cell in cells[1:]] for cells in rows}
        header = next(line for line in matrix.splitlines() if line.startswith("| Tier"))
        columns = [cell.strip() for cell in header.strip("|").split("|")[1:]]
        for tier, intermediate, senior in (
            ("**Standard**", "instead of `coder`", "escalation only"),
            ("**Complex**", "instead of `senior-coder` only for bounded", "✅ otherwise"),
            ("**High-risk**", "—", "✅"),
        ):
            with self.subTest(tier=tier):
                row = dict(zip(columns, tiers[tier]))
                self.assertIn(intermediate, row["intermediate-coder"])
                self.assertEqual(row["senior-coder"], senior)
                self.assertIn("✅", row["reviewer"])
        rules = instructions.split("— strict routing", 1)[1].split("### 4. `reviewer`", 1)[0]
        rules = " ".join(rules.split())
        self.assertIn("select exactly one for each batch", rules)
        self.assertIn("Review findings return to the original implementer", rules)
        self.assertIn("and the hand-over replaces the owner rather than adding a stage", rules)

        with open(os.path.join(REPO_ROOT, "docs", "architecture.md"), encoding="utf-8") as f:
            architecture = " ".join(f.read().split())
        self.assertRegex(architecture, r"exactly one implementer per batch.{0,100}never sequential stages")
        route = EXPECTED_ROUTING["agents"]["intermediate-coder"]
        self.assertRegex(architecture, rf"`intermediate-coder` \(bounded, moderately complex[^)]*;"
                         rf" `{route['model']}`, {route['reasoning_effort']}, {route['context_tier']} context\)")

    def test_review_batch_order_cycles_and_recording_policy_are_explicit(self):
        policy = parse_agent_routing(ROUTING_CONFIG)["task_routing"]["code_review"]
        self.assertEqual(
            policy["broad_review_timing"],
            "after_complete_code_and_test_batch",
        )
        self.assertEqual(
            policy["review_record_command"],
            "copilot-task-report.py record-review",
        )

        with open(ORCHESTRATOR_INSTRUCTIONS, "r", encoding="utf-8") as f:
            instructions = f.read()
        handoff = " ".join(
            instructions.split("## Batched handoff and review records", 1)[1].split()
        )

        # The batch must be implemented and tested before one comprehensive
        # correctness review; the separate test-quality gate follows it.
        default_order = handoff.split("- If new or changed tests", 1)[0]
        ordered_markers = (
            "implement → run the relevant tests → **one** comprehensive",
            "reviewer` pass over the entire batch",
            "`test-reviewer` coverage review",
        )
        positions = [default_order.index(marker) for marker in ordered_markers]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("do not run it in parallel with, or before, the tests", handoff)
        self.assertIn("each get 1 broad pass +", handoff)
        self.assertIn("up to 3 focused", handoff)
        self.assertIn("A new session never resets these budgets.", handoff)

        records = handoff.split("### Recording review outcomes", 1)[1]
        self.assertIn("cycle_id` names one requested work item", records)
        self.assertIn("Never start a new cycle id to get a fresh review budget.", records)
        self.assertIn("Records are not moved if the session is later ingested under a different task.", records)
        self.assertIn("a task report may contain many cycles", handoff)
        normalized_handoff = " ".join(handoff.split()).casefold()
        self.assertIn(
            "per requested work item — one `cycle_id` — not the whole, possibly multi-week task report",
            normalized_handoff,
        )
        self.assertIn(
            "fixes, retests and follow-up sessions for the same work item stay in the same cycle",
            normalized_handoff,
        )

    def test_review_instructions_cover_small_and_main_authored_code_batches(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, "r", encoding="utf-8") as f:
            instructions = f.read()

        reviewer_section = instructions.split("### 4. `reviewer`", 1)[1].split(
            "### 5. `tester`", 1
        )[0]
        reviewer_section = " ".join(reviewer_section.split()).casefold()
        required_phrases = (
            "after every coherent source/code modification batch",
            "regardless of tier or whether the main session or an agent authored it",
            "tests (including tester-authored tests)",
            "executable or behavior-affecting configuration",
            "no-executable-behavior is not an exemption for tests or configuration",
            "review each coherent batch, not each individual edit",
            "pure prose/docs and mechanical git-only operations are normally exempt",
            "both ship with `auto` at high effort and long context",
            "intermediate-coder authorship alone never selects the stronger route",
            "`reviewer.stronger` for senior-coder-authored, complex/high-risk, or unknown implementation-model work",
            "one comprehensive review",
            "up to 3 focused verification rounds",
            "not a reset of the four-call budget",
            "if `tester` adds or edits tests after that review",
            "bounded focused verification cycle",
            "if that budget is exhausted while newly authored code remains unchecked, stop and escalate; do not approve it",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, reviewer_section)

        task_matrix = instructions.split("## Task tiers and stage-selection matrix", 1)[
            1
        ].split("## Stage-by-stage rules", 1)[0]
        small_tier = next(
            line for line in task_matrix.splitlines() if line.startswith("| **Small**")
        )
        self.assertIn("✅ for every code change", small_tier)

    def test_routing_approval_config_has_typed_values(self):
        approval = parse_agent_routing(ROUTING_CONFIG)["routing_approval"]

        for key in (
            "required_for_broad_discovery_or_design_planning",
            "require_renewed_approval_for_significant_route_changes",
        ):
            with self.subTest(boolean=key):
                self.assertIs(type(approval[key]), bool)

        for key in (
            "allowed_preapproval_work",
            "approval_authorizes",
            "cancellation_or_decline",
            "if_ask_user_unavailable",
        ):
            with self.subTest(scalar=key):
                self.assertIs(type(approval[key]), str)

        for key in ("required_tiers", "prompt_choices"):
            with self.subTest(list=key):
                self.assertIs(type(approval[key]), list)
                self.assertTrue(all(type(item) is str for item in approval[key]))

    def test_routing_approval_instructions_match_config_scope_and_exceptions(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, "r", encoding="utf-8") as f:
            raw_instructions = " ".join(f.read().split())
        instructions = raw_instructions.lower().replace("*", "").replace("`", "")

        required_phrases = (
            "standard, complex, and high-risk",
            "broad discovery or design planning",
            "minimal reads needed to classify",
            "before substantive work",
            "do not use this gate for simple questions",
            "automatic coder route",
            "ask_user",
            "approve recommended delegation",
            "main-session alternative",
            "custom routing",
            "wait for explicit approval",
            "cancellation means no work",
            "a decline is not consent",
            "routing approval authorizes only",
            "distinct from plan-mode approval",
            "does not authorize code edits",
            "do not start implementation until",
            "obtain renewed routing approval",
            "bounded fixes/retests",
            "explicit authorization of the exact route",
            "auto dynamically selected; underlying model not identified",
            "plain-text approval",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(
                    phrase,
                    instructions,
                    f"missing routing approval instruction: {phrase}",
                )

        self.assertIn("🛑 **NEEDS YOUR APPROVAL**", raw_instructions)
        self.assertIn("🛑 **NEEDS YOUR INPUT**", raw_instructions)
        self.assertRegex(
            instructions,
            r"first visible line .*?begin exactly with 🛑 needs your approval",
        )
        self.assertRegex(
            instructions,
            r"same assistant response .*?invokes ask_user, immediately before the tool call",
        )
        self.assertRegex(
            instructions,
            r"blocking question .*?does not require approval, use 🛑 needs your input instead",
        )
        self.assertRegex(
            instructions,
            r"decision and .*work or action paused .*visible preamble",
        )
        self.assertRegex(
            instructions,
            r"ask_user call/form as a separate, concise prompt .*repeats the requested decision",
        )
        self.assertRegex(
            instructions,
            r"routing-only approval does not authorize code edits or commits",
        )
        self.assertRegex(
            instructions,
            r"do not present a success finale .*work is pending",
        )
        self.assertRegex(
            instructions,
            r"do not call task_complete .*waiting for the user's answer",
        )
        self.assertRegex(
            instructions,
            r"ask_user is unavailable.{0,100}same exact first-line label.{0,100}plain-text pause request",
        )

        approval = EXPECTED_ROUTING["routing_approval"]
        self.assertEqual(
            approval["required_tiers"], ["standard", "complex", "high-risk"]
        )
        self.assertTrue(
            approval["required_for_broad_discovery_or_design_planning"]
        )
        self.assertEqual(
            approval["allowed_preapproval_work"],
            "minimal_reads_for_classification",
        )
        self.assertEqual(
            approval["prompt_choices"],
            [
                "approve_recommended_delegation",
                "main_session_alternative",
                "custom_routing",
            ],
        )
        self.assertEqual(approval["approval_authorizes"], "routing_only")
        self.assertTrue(
            approval["require_renewed_approval_for_significant_route_changes"]
        )
        self.assertEqual(
            approval["cancellation_or_decline"],
            "stop_without_substantive_work",
        )

    def test_readme_and_architecture_document_approval_defaults(self):
        for relative_path in ("README.md", os.path.join("docs", "architecture.md")):
            with self.subTest(document=relative_path):
                with open(
                    os.path.join(REPO_ROOT, relative_path),
                    "r",
                    encoding="utf-8",
                ) as f:
                    documentation = " ".join(f.read().split()).lower()

                self.assertTrue(
                    "standard, complex, and high-risk" in documentation
                    or "standard/complex/high-risk" in documentation
                )
                self.assertTrue(
                    "broad discovery or design planning" in documentation
                    or "broad discovery/design planning" in documentation
                )
                self.assertIn(
                    "before substantive work",
                    documentation,
                    "approval gate must precede substantive work",
                )
                self.assertTrue(
                    "minimal classification reads" in documentation
                    or "only minimal classification reads" in documentation
                )
                self.assertTrue(
                    "renewed approval" in documentation
                    or "route changes need renewed approval" in documentation
                )

    def test_discovery_description_is_read_only_and_bounded(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "discovery.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("read-only", description)
        self.assertIn("never", description)
        self.assertTrue(
            "writes code" in description or "write code" in description,
            f"discovery.agent.md must disclaim writing code: {description!r}",
        )
        self.assertIn("shell", description)

    def test_planner_description_is_optional_and_ambiguity_only(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "planner.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("optional", description)
        self.assertIn("never writes code", description)
        self.assertTrue(
            "save tokens" in description or "save money" in description,
            f"planner.agent.md must call out its token/cost savings: {description!r}",
        )

    def test_coder_description_is_low_cost_default_and_disclaims_ownership(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "coder.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("low-cost", description)
        self.assertIn("never tests, reviews, or approves its own work", description)
        self.assertIn("escalate to senior-coder", description)
        self.assertIn("intermediate-coder for bounded moderately complex work", description)

    def test_intermediate_coder_body_preserves_scope_escalation_and_fix_ownership(self):
        path = os.path.join(AGENTS_DIR, "intermediate-coder.agent.md")
        with open(path, encoding="utf-8") as f:
            _, _, body = re.split(r"^---$", f.read(), maxsplit=2, flags=re.MULTILINE)
        body = " ".join(body.split()).casefold()
        for rule in (
            "never a stage added before or after them",
            "multi-file changes that follow the codebase's established patterns",
            "bounded async or state handling inside an existing design",
            "say so before starting and hand it back for `coder`",
            "new or changed architecture, a security-sensitive change, a schema/data-model",
            "stop and escalate to `senior-coder` with the current diff and context",
            "treat the current diff and context you were given as the starting point and continue from there",
            "targeted fixes for findings on your own work",
            "findings from `reviewer` or `test-reviewer`, treat their numbered findings as your task list",
            "never test, review, or approve your own work — hand off to `reviewer` or `tester`",
            "never re-run a broad review or write tests yourself",
        ):
            with self.subTest(rule=rule):
                self.assertIn(rule, body)

    def test_senior_coder_description_is_escalation_scoped_and_disclaims_ownership(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "senior-coder.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("complex/high-risk", description)
        self.assertIn("higher-cost", description)
        self.assertIn("never tests, reviews, or approves its own work", description)

    def test_reviewer_description_states_exact_invocation_budget(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "reviewer.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("one comprehensive review", description)
        self.assertIn("up to 3 bounded focused-verification rounds", description)
        self.assertIn("never a second broad review", description)
        self.assertIn("never implementation", description)
        self.assertIn("never tests", description)
        self.assertTrue(
            "tokens" in description or "money" in description,
            f"reviewer.agent.md must call out its token/cost cost discipline: {description!r}",
        )

    def test_tester_description_states_exact_invocation_budget(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "tester.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("one initial test run", description)
        self.assertIn("up to 3 fix/retest rounds", description)
        self.assertIn("max 4 invocations", description)
        self.assertIn("never implements fixes itself", description)

    def test_test_reviewer_description_is_complex_only_and_bounded(self):
        fm = parse_frontmatter(os.path.join(AGENTS_DIR, "test-reviewer.agent.md"))
        description = fm.get("description", "").lower()
        self.assertIn("complex/high-risk tasks only", description)
        self.assertIn("never writes/runs tests or implements", description)
        self.assertIn("one pass plus up to 3 focused verification rounds", description)
        self.assertIn("skip entirely for routine/low-risk changes", description)

    def test_no_agent_claims_review_or_test_ownership_except_owners(self):
        for name in ("coder", "intermediate-coder", "senior-coder"):
            with self.subTest(agent=name):
                fm = parse_frontmatter(os.path.join(AGENTS_DIR, f"{name}.agent.md"))
                self.assertIn("never tests, reviews, or approves its own work",
                              fm["description"].lower())


class BaseHomeTestCase(unittest.TestCase):
    # Toolkit-related env vars that could otherwise point install.sh at
    # real user data (task reports, OTel output, helper scripts, etc.) if
    # they happen to be set in the ambient test-runner environment. Tests
    # must be hermetic: always cleared/overridden below so a run never
    # reads from or writes to anything outside the per-test temp HOME.
    TOOLKIT_ENV_VARS = (
        "COPILOT_HOME",
        "COPILOT_TASK_REPORTS_DIR",
        "COPILOT_TASK_REPORT_HELPER",
        "COPILOT_OTEL_DIR",
        "COPILOT_OTEL_ENABLED",
        "COPILOT_OTEL_EXPORTER_TYPE",
        "COPILOT_OTEL_FILE_EXPORTER_PATH",
        "COPILOT_OTEL_RUN_TS",
        "COPILOT_S_VERSION",
        "COPILOT_TASK_REPORT_PRICING_FETCH",
    )

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="agent-pipeline-test-home-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def env(self):
        e = dict(os.environ)
        for var in list(e):
            if var.startswith(("COPILOT_", "XDG_")):
                e.pop(var, None)
        e["HOME"] = self.home
        e["COPILOT_TASK_REPORT_PRICING_FETCH"] = "0"
        e["PYTHONDONTWRITEBYTECODE"] = "1"
        return e

    def run_install(self):
        return subprocess.run(
            ["bash", INSTALL_SH],
            env=self.env(),
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_uninstall(self):
        return subprocess.run(
            ["bash", UNINSTALL_SH],
            env=self.env(),
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def manifest_path(self):
        return os.path.join(self.home, ".copilot-cli-toolkit", "install-manifest.txt")

    def request_pricing_path(self):
        return os.path.join(self.home, ".copilot", "task-reports", "request-pricing.json")

    def fixer_path(self):
        return os.path.join(self.home, ".copilot", "agents", "fixer.agent.md")


class TestRetiredFixerCleanup(BaseHomeTestCase):
    def test_manifest_managed_fixer_is_removed_and_pruned(self):
        os.makedirs(os.path.join(self.home, ".copilot", "agents"), exist_ok=True)
        os.makedirs(os.path.join(self.home, ".copilot-cli-toolkit"), exist_ok=True)
        with open(self.fixer_path(), "w", encoding="utf-8") as f:
            f.write("stale fixer content\n")
        with open(self.manifest_path(), "w", encoding="utf-8") as f:
            f.write(self.fixer_path() + "\n")

        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertFalse(os.path.exists(self.fixer_path()))
        with open(self.manifest_path(), "r", encoding="utf-8") as f:
            manifest_lines = f.read().splitlines()
        self.assertNotIn(self.fixer_path(), manifest_lines)

    def test_symlink_into_repo_fixer_is_removed(self):
        os.makedirs(os.path.join(self.home, ".copilot", "agents"), exist_ok=True)
        os.symlink(
            os.path.join(AGENTS_DIR, "coder.agent.md"),
            self.fixer_path(),
        )

        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertFalse(os.path.exists(self.fixer_path()))
        self.assertFalse(os.path.islink(self.fixer_path()))

    def test_unmanaged_fixer_file_is_preserved(self):
        os.makedirs(os.path.join(self.home, ".copilot", "agents"), exist_ok=True)
        with open(self.fixer_path(), "w", encoding="utf-8") as f:
            f.write("not toolkit-managed\n")

        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertTrue(os.path.isfile(self.fixer_path()))
        with open(self.fixer_path(), "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "not toolkit-managed\n")

    def test_unmanaged_symlink_outside_repo_is_preserved(self):
        os.makedirs(os.path.join(self.home, ".copilot", "agents"), exist_ok=True)
        outside_target = os.path.join(self.home, "not-in-repo.md")
        with open(outside_target, "w", encoding="utf-8") as f:
            f.write("unrelated file\n")
        os.symlink(outside_target, self.fixer_path())

        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertTrue(os.path.islink(self.fixer_path()))
        self.assertEqual(os.path.realpath(self.fixer_path()), os.path.realpath(outside_target))

    def test_new_agents_are_installed_via_existing_glob(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        for name in ("discovery", "senior-coder"):
            installed = os.path.join(self.home, ".copilot", "agents", f"{name}.agent.md")
            self.assertTrue(os.path.islink(installed), f"{installed} should be installed")

    def test_agent_routing_config_is_installed(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        installed = os.path.join(self.home, ".copilot", "agent-routing.yaml")
        self.assertTrue(os.path.islink(installed), f"{installed} should be installed")
        self.assertEqual(os.path.realpath(installed), os.path.realpath(ROUTING_CONFIG))


class TestRequestPricingConfigInstall(BaseHomeTestCase):
    """The user-editable fixed-request pricing config is copied only when
    absent and remains user data through reinstall and uninstall."""

    def test_config_is_copied_when_absent_and_user_edits_are_preserved(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)

        destination = self.request_pricing_path()
        self.assertTrue(os.path.isfile(destination))
        self.assertFalse(os.path.islink(destination), "request pricing must be copied, not symlinked")
        with open(REQUEST_PRICING_SOURCE, "rb") as f:
            shipped_contents = f.read()
        with open(destination, "rb") as f:
            self.assertEqual(f.read(), shipped_contents)

        edited_contents = b'{"company": "custom rate policy"}\n'
        with open(destination, "wb") as f:
            f.write(edited_contents)
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(destination, "rb") as f:
            self.assertEqual(f.read(), edited_contents)

    def test_preexisting_request_pricing_symlink_is_preserved(self):
        destination = self.request_pricing_path()
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        target = os.path.join(self.home, "custom-request-pricing.json")
        target_contents = b'{"custom": true}\n'
        with open(target, "wb") as f:
            f.write(target_contents)
        os.symlink(target, destination)

        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.islink(destination))
        self.assertEqual(os.path.realpath(destination), os.path.realpath(target))
        with open(target, "rb") as f:
            self.assertEqual(f.read(), target_contents)

    def test_uninstall_does_not_remove_request_pricing_config(self):
        # A successful uninstall must not traverse symlinked ancestors (e.g. /var).
        self.home = os.path.realpath(self.home)
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        destination = self.request_pricing_path()
        launcher = os.path.join(self.home, ".local", "bin", "copilot-s")
        self.assertTrue(os.path.isfile(destination))
        self.assertTrue(os.path.lexists(launcher))

        with open(destination, "rb") as f:
            original_contents = f.read()
        with open(self.manifest_path(), "r", encoding="utf-8") as f:
            manifest = f.read().splitlines()
        self.assertNotIn(destination, manifest)

        result = self.run_uninstall()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.lexists(launcher))
        self.assertTrue(os.path.isfile(destination))
        with open(destination, "rb") as f:
            self.assertEqual(f.read(), original_contents)


class TestModelRefreshDistribution(BaseHomeTestCase):
    def test_installer_fusion_preflight_refuses_before_any_install_mutation(self):
        root = os.path.realpath(self.home)
        for case in ("unfinished-journal", "symlink-state"):
            for dry_run in (False, True):
                with self.subTest(case=case, dry_run=dry_run):
                    self.home = os.path.join(root, f"preflight-{case}-{dry_run}")
                    custom = Path(self.home, "custom")
                    custom.mkdir(parents=True)
                    state = custom / "model-refresh"
                    if case == "unfinished-journal":
                        state.mkdir()
                        sentinel = state / "fusion-pools-journal.json"
                    else:
                        outside = Path(self.home, "outside")
                        outside.mkdir()
                        state.symlink_to(outside, target_is_directory=True)
                        sentinel = outside / "sentinel"
                    sentinel.write_bytes(b"do not change\n")
                    env = self.env()
                    env["COPILOT_HOME"] = str(custom)
                    args = ["bash", INSTALL_SH] + (["--dry-run"] if dry_run else [])
                    result = subprocess.run(args, env=env, cwd=REPO_ROOT, capture_output=True,
                                            text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("preflight failed; nothing was changed", result.stderr)
                    self.assertEqual(sentinel.read_bytes(), b"do not change\n")
                    self.assertFalse(Path(self.home, ".copilot-cli-toolkit").exists())
                    self.assertFalse(Path(self.home, ".local").exists())
                    self.assertFalse(Path(self.home, ".copilot").exists())
        self.home = root

    def test_installer_supports_symlink_ancestors_for_home_in_both_modes(self):
        root = Path(os.path.realpath(self.home))
        physical = root / "physical"
        physical.mkdir()
        alias = root / "alias"
        alias.symlink_to(physical, target_is_directory=True)
        shipped = Path(REPO_ROOT, "config", "fusion-pools.json").read_bytes()
        for copy_mode in (False, True):
            with self.subTest(copy=copy_mode):
                name = "copy" if copy_mode else "symlink"
                (physical / name).mkdir()
                self.home = str(alias / name)
                custom = Path(self.home, "custom-copilot")
                env = self.env()
                env["COPILOT_HOME"] = str(custom)
                args = ["bash", INSTALL_SH] + (["--copy"] if copy_mode else [])
                result = subprocess.run(args, env=env, cwd=REPO_ROOT, capture_output=True,
                                        text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                pool = physical / name / "custom-copilot" / "model-refresh" / "fusion-pools.json"
                self.assertFalse(pool.is_symlink())
                self.assertEqual(pool.read_bytes(), shipped)
        self.home = str(root)

    def test_fusion_seed_fresh_existing_and_repeated_copy_and_symlink_installs(self):
        root = os.path.realpath(self.home)
        shipped = Path(REPO_ROOT, "config", "fusion-pools.json").read_bytes()
        for copy_mode in (False, True):
            for existing in (False, True):
                with self.subTest(copy=copy_mode, existing=existing):
                    self.home = os.path.join(root, f"fusion-{copy_mode}-{existing}")
                    os.makedirs(self.home)
                    custom = os.path.join(self.home, "custom-copilot")
                    pool = Path(custom, "model-refresh", "fusion-pools.json")
                    settings = Path(custom, "settings.json")
                    pins = pool.parent / "user-config.json"
                    pool.parent.mkdir(parents=True)
                    settings.write_bytes(b'{"subagents":{"agents":{"coder":{"model":"native-pin"}}}}\n')
                    pins.write_bytes(b'{"pins":{"tester":{"model":"user-pin"}}}\n')
                    before_settings, before_pins = settings.read_bytes(), pins.read_bytes()
                    edited = json.loads(shipped)
                    edited["routes"]["coder"]["models"].append("user-custom")
                    edited_bytes = (json.dumps(edited, indent=2) + "\n").encode()
                    if existing:
                        pool.write_bytes(edited_bytes)
                    env = self.env()
                    env["COPILOT_HOME"] = custom
                    args = ["bash", INSTALL_SH] + (["--copy"] if copy_mode else [])
                    result = subprocess.run(args, env=env, cwd=REPO_ROOT, capture_output=True,
                                            text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertFalse(pool.is_symlink())
                    self.assertEqual(pool.read_bytes(), edited_bytes if existing else shipped)
                    pool.write_bytes(edited_bytes)
                    result = subprocess.run(args, env=env, cwd=REPO_ROOT, capture_output=True,
                                            text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(pool.read_bytes(), edited_bytes)
                    self.assertEqual(settings.read_bytes(), before_settings)
                    self.assertEqual(pins.read_bytes(), before_pins)
                    helper = Path(self.home, ".local", "bin", "copilot-model-refresh.py")
                    status = subprocess.run([sys.executable, "-B", str(helper), "fusion-status"],
                                            env=env, capture_output=True, text=True, timeout=15)
                    self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
                    self.assertIn("user-custom", status.stdout)
                    self.assertIn("Advisory only; not enforced", status.stdout)
        self.home = root

    def test_fresh_installs_use_auto_and_preserve_existing_pins(self):
        root_home = self.home
        expected_routes = {
            "discovery": ("low", "long_context"),
            "planner": ("medium", "long_context"),
            "coder": ("medium", "default"),
            "coder.small_casual": ("low", "default"),
            "intermediate-coder": ("high", "default"),
            "senior-coder": ("high", "long_context"),
            "reviewer": ("high", "long_context"),
            "reviewer.stronger": ("high", "long_context"),
            "tester": ("xhigh", "default"),
            "test-reviewer": ("high", "long_context"),
            "task": ("low", "default"),
        }
        for copy_mode in (False, True):
            for existing in (False, True):
                with self.subTest(copy=copy_mode, existing=existing):
                    self.home = os.path.join(root_home, f"copy-{copy_mode}-existing-{existing}")
                    os.makedirs(self.home)
                    copilot = os.path.join(self.home, ".copilot")
                    settings = os.path.join(copilot, "settings.json")
                    config = os.path.join(copilot, "model-refresh", "user-config.json")
                    settings_bytes = b'{"theme":"user","subagents":{"agents":{"coder":{"model":"inherit"}}}}\n'
                    config_bytes = b'{"pins":{"reviewer.stronger":{"model":"user-model"}}}\n'
                    if existing:
                        os.makedirs(os.path.dirname(config))
                        with open(settings, "wb") as handle:
                            handle.write(settings_bytes)
                        with open(config, "wb") as handle:
                            handle.write(config_bytes)
                    args = ["--copy"] if copy_mode else []
                    result = subprocess.run(
                        ["bash", INSTALL_SH, *args], env=self.env(), cwd=REPO_ROOT,
                        capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    for agent, expected in EXPECTED_AGENTS.items():
                        path = os.path.join(copilot, "agents", agent + ".agent.md")
                        self.assertEqual(os.path.islink(path), not copy_mode)
                        self.assertEqual(parse_frontmatter(path)["model"], "auto")
                        self.assertEqual(parse_frontmatter(path)["reasoningEffort"],
                                         expected["reasoningEffort"])
                    helper = os.path.join(self.home, ".local", "bin", "copilot-model-refresh.py")
                    status = subprocess.run(
                        [sys.executable, "-B", helper, "status", "--instructions"],
                        env=self.env(), cwd=self.home, capture_output=True, text=True, timeout=30)
                    self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
                    rows = {}
                    for line in status.stdout.splitlines():
                        if not line.strip() or line.startswith("#"):
                            continue
                        key, *cells = line.split()
                        rows[key] = dict(cell.split("=", 1) for cell in cells)
                    self.assertEqual(set(rows), set(expected_routes))
                    for key, (effort, context) in expected_routes.items():
                        model = "auto"
                        if existing and key in ("coder", "coder.small_casual"):
                            model = "OMIT"
                        if existing and key == "reviewer.stronger":
                            model = "user-model"
                        self.assertEqual(rows[key], {"model": model, "reasoning_effort": effort,
                                                     "context_tier": context}, key)
                    if existing:
                        with open(settings, "rb") as handle:
                            self.assertEqual(handle.read(), settings_bytes)
                        with open(config, "rb") as handle:
                            self.assertEqual(handle.read(), config_bytes)
                    else:
                        self.assertFalse(os.path.exists(settings))
                        self.assertFalse(os.path.exists(config))
        self.home = root_home

    def test_install_modes_ship_helper_catalog_routes_and_preserve_local_data_on_uninstall(self):
        self.home = os.path.realpath(self.home)
        state_dir = os.path.join(self.home, ".copilot", "model-refresh")
        generated = os.path.join(self.home, ".copilot", "instructions",
                                 "copilot-toolkit-model-routing.instructions.md")
        preserved = {
            os.path.join(state_dir, "state.json"): b'{"user": "confirmed state"}\n',
            os.path.join(state_dir, "user-config.json"): b'{"pins": {"coder": {"model": "human"}}}\n',
            os.path.join(state_dir, "backups", "old-version", "settings.bak"): b"old version\n",
            os.path.join(self.home, ".copilot", "settings.json"): b'{"subagents": "user settings"}\n',
            generated: b"<!-- copilot-toolkit:model-refresh:generated v1 -->\nuser routing\n",
        }
        for path, data in preserved.items():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as handle:
                handle.write(data)
        for copy_mode, custom in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(copy=copy_mode, custom_prefix=custom):
                prefix = os.path.join(self.home, "custom", "bin") if custom else os.path.join(
                    self.home, ".local", "bin")
                args = ["--copy"] if copy_mode else []
                if custom:
                    args += ["--prefix", prefix]
                result = subprocess.run(
                    ["bash", INSTALL_SH, *args], env=self.env(), cwd=REPO_ROOT,
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                helper = os.path.join(prefix, "copilot-model-refresh.py")
                catalog = os.path.join(self.home, ".copilot", "model-role-catalog.json")
                routes = os.path.join(self.home, ".copilot", "agent-routing.yaml")
                agent = "intermediate-coder.agent.md"
                installed_agent = os.path.join(self.home, ".copilot", "agents", agent)
                with open(self.manifest_path(), encoding="utf-8") as handle:
                    manifest = handle.read().splitlines()
                for installed, source in (
                    (helper, os.path.join(REPO_ROOT, "bin", "copilot-model-refresh.py")),
                    (catalog, os.path.join(REPO_ROOT, "config", "model-role-catalog.json")),
                    (routes, ROUTING_CONFIG),
                    (installed_agent, os.path.join(AGENTS_DIR, agent)),
                ):
                    self.assertTrue(os.path.isfile(installed), installed)
                    self.assertEqual(os.path.islink(installed), not copy_mode, installed)
                    self.assertIn(installed, manifest)
                    with open(installed, "rb") as actual, open(source, "rb") as expected:
                        self.assertEqual(actual.read(), expected.read())
                self.assertTrue(os.access(helper, os.X_OK))
                smoke = subprocess.run(
                    [sys.executable, "-B", helper, "--help"], env=self.env(),
                    capture_output=True, text=True, timeout=10)
                self.assertEqual(smoke.returncode, 0, smoke.stdout + smoke.stderr)
                self.assertIn("propose", smoke.stdout)
                # Exercise the launcher's actual helper resolution, not a source
                # grep: copied custom-prefix installs need their sibling helper.
                trace = subprocess.run(
                    ["bash", "-x", os.path.join(prefix, "copilot-s"), "--version"],
                    env=self.env(), capture_output=True, text=True, timeout=10)
                self.assertEqual(trace.returncode, 0, trace.stderr)
                observed = next(line.split("=", 1)[1] for line in trace.stderr.splitlines()
                                if line.startswith("+ MODEL_REFRESH_HELPER="))
                self.assertEqual(os.path.realpath(observed), os.path.realpath(helper))
                for path, data in preserved.items():
                    self.assertNotIn(path, manifest)
                    with open(path, "rb") as handle:
                        self.assertEqual(handle.read(), data)
                removed = self.run_uninstall()
                self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
                self.assertIn("model-refresh state remains", removed.stdout)
                self.assertIn("reset --yes", removed.stdout)
                for path in (helper, catalog, routes):
                    self.assertFalse(os.path.lexists(path), path)
                for path, data in preserved.items():
                    with open(path, "rb") as handle:
                        self.assertEqual(handle.read(), data)

    def test_shipped_directive_routes_explicit_parameters_through_effective_table(self):
        with open(ORCHESTRATOR_INSTRUCTIONS, encoding="utf-8") as handle:
            text = handle.read()
        directive = " ".join(text.split("### Local effective-routing overrides", 1)[1].split(
            "### Built-in Task tool route", 1)[0].split())
        for phrase in ("Before each delegation", "copilot-model-refresh.py status --instructions",
                       "`reasoning_effort`", "`context_tier`", "`coder.small_casual`",
                       "`reviewer.stronger`", "`task`", "`OMIT` must be left out",
                       "never pass `OMIT` or `inherit`",
                       "does not document precedence between explicit task parameters and native",
                       "subject to runtime policy and explicit user direction"):
            self.assertIn(phrase, directive)


if __name__ == "__main__":
    unittest.main()
