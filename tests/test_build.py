"""Checks on the three packages: current with source, shaped for each tool, Go-mode index & cross-refs valid, Codex hiding verified, and evals sound."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "harness"
NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
# From Cursor's schemas/plugin.schema.json and schemas/marketplace.schema.json (cursor/plugins), which reject other keys.
CURSOR_PLUGIN_KEYS = {"agents", "author", "category", "commands", "description", "displayName", "homepage", "hooks",
                      "keywords", "license", "logo", "mcpServers", "minClientVersions", "name", "publisher",
                      "repository", "rules", "skills", "tags", "variables", "version"}
CURSOR_MARKETPLACE_KEYS = {"metadata", "name", "owner", "plugins"}
CURSOR_ENTRY_KEYS = {"name", "source", "description", "minClientVersions"}


def load(path):
    return json.loads(Path(path).read_text())


def front_matter(path):
    text = Path(path).read_text()
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not match:
        raise AssertionError(f"{path} has no front matter")
    fields = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, text[match.end():]


class BuildTest(unittest.TestCase):
    def test_every_skill_has_an_owner_and_each_agent_lists_exactly_its_own(self):
        go = (ROOT / "skills" / "go" / "SKILL.md").read_text()
        table = go[go.index("## Skills by role"):]
        mark = r"(required|when it applies|–)"
        rows = re.findall(rf"^\| `/astack:([a-z0-9-]+)` \| {mark} \| {mark} \| {mark} \| {mark} \|$", table, re.M)
        roles = ("lead", "worker", "reviewer", "researcher")
        owners = {name: dict(zip(roles, marks)) for name, *marks in rows}
        skills = {p.name for p in (ROOT / "skills").iterdir() if p.is_dir()}
        self.assertEqual(set(owners), skills, "the table names every skill, once")
        self.assertEqual(len(rows), len(owners), "a skill has one row")
        for name, marks in owners.items():
            self.assertTrue(any(m != "–" for m in marks.values()), f"{name} has no owner")
        for role in roles:
            text = (ROOT / "agents" / f"{role}.md").read_text()
            line = re.search(r"\*\*Your skills\.\*\*.*", text)
            self.assertIsNotNone(line, f"{role} lists its skills")
            self.assertIn(f"astack-tools skills list --role {role}", text, f"{role} lists its skills first")
            self.assertIn("astack-tools skills get <name>", text, f"{role} loads each skill")
            required, _, applies = line.group(0).partition("Load when the work calls for it:")
            found = {"required": set(re.findall(r"`/astack:([a-z0-9-]+)`", required.partition("Required, every time:")[2])),
                     "when it applies": set(re.findall(r"`/astack:([a-z0-9-]+)`", applies))}
            for mark, names in found.items():
                self.assertEqual(names, {n for n, m in owners.items() if m[role] == mark}, f"{role}: {mark} skills")

    def test_the_packages_are_current_with_the_source(self):
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "build.py"), "--check"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_every_manifest_has_the_same_name_and_version(self):
        manifests = [
            HARNESS / "claude-code/.claude-plugin/plugin.json",
            HARNESS / "cursor/.cursor-plugin/plugin.json",
            HARNESS / "codex/plugin.json",
            HARNESS / "antigravity/plugin.json",
            HARNESS / "portable/plugin.json",
            ROOT / ".antigravity-plugin/plugin.json",
        ]
        self.assertEqual(len({(load(m)["name"], load(m)["version"]) for m in manifests}), 1)
        for m in manifests:
            data = load(m)
            if m == ROOT / ".antigravity-plugin/plugin.json" or "antigravity" in str(m):
                self.assertEqual(data.get("skills"), "./skills/", f"{m} missing explicit skills path")
                self.assertEqual(data.get("$schema"), "https://antigravity.google/schemas/v1/plugin.json")
                self.assertNotIn("agents", data, f"{m} must omit unknown 'agents' field for agy --strict")
            elif "claude-code" in str(m):
                self.assertEqual(data.get("skills"), "./skills/", f"{m} missing explicit skills path")
                self.assertEqual(
                    data.get("agents"),
                    ["./agents/lead.md", "./agents/worker.md", "./agents/reviewer.md", "./agents/researcher.md"],
                    f"{m} must declare all 4 .md agent paths for Claude Code manifest schema",
                )
            else:
                self.assertEqual(data.get("skills"), "./skills/", f"{m} missing explicit skills path")
                self.assertEqual(data.get("agents"), "./agents/", f"{m} missing explicit agents path")
        self.assertEqual(
            (ROOT / "hooks.json").read_text(),
            (ROOT / "packaging/antigravity/hooks.json").read_text(),
            "root hooks.json must stay synced with packaging/antigravity/hooks.json",
        )
        agy_hooks_raw = (ROOT / "packaging/antigravity/hooks.json").read_text()
        agy_hooks_cfg = json.loads(agy_hooks_raw)
        self.assertNotIn("PreToolUse", agy_hooks_cfg.get("astack-go-mode", {}), "packaging/antigravity/hooks.json must not register PreToolUse globally")
        self.assertNotIn('"timeout": 10', agy_hooks_raw, "packaging/antigravity/hooks.json must not hardcode timeout: 10")
        for group_name, events in agy_hooks_cfg.items():
            for ev_name, entries in events.items():
                self.assertNotEqual(ev_name, "PreToolUse", f"{group_name} must not register PreToolUse")
                for entry in entries:
                    self.assertNotEqual(entry.get("timeout"), 10, f"{group_name}/{ev_name} hardcodes timeout: 10")
                    for h in entry.get("hooks", []):
                        self.assertNotEqual(h.get("timeout"), 10, f"{group_name}/{ev_name} hook hardcodes timeout: 10")

    @unittest.skipUnless(shutil.which("agy"), "agy CLI not installed")
    def test_antigravity_validates_strict_and_installs_from_repo_root_and_harness(self):
        for target in (ROOT, HARNESS / "antigravity"):
            val = subprocess.run(
                ["agy", "plugin", "validate", str(target), "--strict", "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(val.returncode, 0, f"agy validate failed for {target}:\n{val.stdout}\n{val.stderr}")
            data = json.loads(val.stdout)
            self.assertGreaterEqual(data["components"]["skills"], 88)
            self.assertEqual(data["components"]["agents"], 4)
            self.assertEqual(data["components"]["hooks"], 2)

        with tempfile.TemporaryDirectory(prefix="astack-agy-install-") as td:
            fake_home = Path(td)
            env = {**os.environ, "HOME": str(fake_home)}
            inst = subprocess.run(
                ["agy", "plugin", "install", str(ROOT)],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
            self.assertIn("[ok]", inst.stdout)
            self.assertTrue((fake_home / ".gemini/config/plugins/astack/.antigravity-plugin/plugin.json").is_file())
            self.assertTrue((fake_home / ".gemini/config/plugins/astack/hooks.json").is_file())

    def test_each_marketplace_points_at_its_package(self):
        claude = load(ROOT / ".claude-plugin/marketplace.json")["plugins"][0]
        self.assertEqual(load(ROOT / claude["source"] / ".claude-plugin/plugin.json")["name"], claude["name"])
        cursor = load(ROOT / ".cursor-plugin/marketplace.json")["plugins"][0]
        self.assertEqual(load(ROOT / cursor["source"] / ".cursor-plugin/plugin.json")["name"], cursor["name"])
        codex = load(ROOT / ".agents/plugins/marketplace.json")["plugins"][0]
        self.assertEqual(load(ROOT / codex["source"]["path"] / "plugin.json")["name"], codex["name"])

    def test_cursor_files_meet_cursors_schema(self):
        plugin = load(HARNESS / "cursor/.cursor-plugin/plugin.json")
        self.assertLessEqual(set(plugin), CURSOR_PLUGIN_KEYS)
        self.assertRegex(plugin["name"], NAME)
        market = load(ROOT / ".cursor-plugin/marketplace.json")
        self.assertLessEqual(set(market), CURSOR_MARKETPLACE_KEYS)
        self.assertLessEqual(set(market["owner"]), {"name", "email"})
        for entry in market["plugins"]:
            self.assertLessEqual(set(entry), CURSOR_ENTRY_KEYS)
            self.assertIsInstance(entry["source"], str)
            self.assertRegex(entry["name"], NAME)

    def test_skill_names_match_their_folders(self):
        for skill in HARNESS.glob("*/skills/*/SKILL.md"):
            fields, _ = front_matter(skill)
            self.assertEqual(fields["name"], skill.parent.name, skill)

    def test_cursor_and_codex_use_prefixed_names(self):
        for tool in ("cursor", "codex", "antigravity", "portable"):
            names = {p.name for p in (HARNESS / tool / "skills").iterdir()}
            self.assertTrue({"astack-go", "astack-lead", "astack-setup", "astack-status", "astack-review"} <= names, names)
            self.assertFalse({"go", "lead", "setup", "status", "review"} & names, names)
        for role in ("lead", "worker", "reviewer", "researcher"):
            self.assertTrue((HARNESS / "claude-code/agents" / f"{role}.md").is_file())
            self.assertTrue((HARNESS / "cursor/agents" / f"astack-{role}.md").is_file())
            self.assertTrue((HARNESS / "codex/agents" / f"astack-{role}.toml").is_file())
            self.assertTrue((HARNESS / "antigravity/agents" / f"astack-{role}.md").is_file())
            self.assertTrue((HARNESS / "portable/agents" / f"astack-{role}.md").is_file())
        # Verify native Antigravity agent & hook frontmatter
        agy_lead_fm, _ = front_matter(HARNESS / "antigravity/agents/astack-lead.md")
        self.assertEqual(agy_lead_fm["subagent"], "true")
        self.assertEqual(agy_lead_fm["mainAgent"], "true")
        agy_rev_fm, _ = front_matter(HARNESS / "antigravity/agents/astack-reviewer.md")
        self.assertEqual(agy_rev_fm["subagent"], "true")
        self.assertEqual(agy_rev_fm["mainAgent"], "false")
        self.assertTrue((HARNESS / "antigravity/hooks.json").is_file())

    def test_only_go_is_visible_in_the_skill_catalog(self):
        for tool, go_name in (("claude-code", "go"), ("cursor", "astack-go"), ("antigravity", "astack-go"), ("portable", "astack-go")):
            visible = []
            for skill in sorted((HARNESS / tool / "skills").glob("*/SKILL.md")):
                fields, _ = front_matter(skill)
                if fields.get("disable-model-invocation") != "true":
                    visible.append(skill.parent.name)
            self.assertEqual(visible, [go_name], f"{tool} visible skills: {visible}")

        # Codex hides skills via agents/openai.yaml (allow_implicit_invocation: false), not SKILL.md frontmatter.
        codex_visible = []
        for skill in sorted((HARNESS / "codex/skills").glob("*/SKILL.md")):
            fields, _ = front_matter(skill)
            self.assertNotIn("disable-model-invocation", fields, skill)
            policy = skill.parent / "agents" / "openai.yaml"
            if policy.is_file():
                self.assertIn("allow_implicit_invocation: false", policy.read_text(), policy)
            else:
                codex_visible.append(skill.parent.name)
        self.assertEqual(codex_visible, ["astack-go"], f"codex visible skills: {codex_visible}")

    @unittest.skipUnless(shutil.which("codex"), "codex CLI not installed")
    def test_codex_actually_hides_non_go_skills_in_prompt_input(self):
        with tempfile.TemporaryDirectory(prefix="astack-codex-check-") as scratch:
            root = Path(scratch)
            shutil.copytree(HARNESS / "codex/skills", root / "skills")
            env = {**os.environ, "CODEX_HOME": str(root)}
            proc = subprocess.run(
                ["codex", "debug", "prompt-input", "hello"],
                capture_output=True, text=True, env=env, cwd=root,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            items = json.loads(proc.stdout)
            catalog = "\n".join(
                part.get("text", "")
                for item in items
                if item.get("role") == "developer"
                for part in item.get("content", [])
                if "<skills_instructions>" in part.get("text", "")
            )
            self.assertIn("- astack-go:", catalog)
            for skill in sorted((HARNESS / "codex/skills").iterdir()):
                if skill.name == "astack-go":
                    continue
                self.assertNotIn(f"- {skill.name}:", catalog, f"hidden skill leaked into Codex catalog: {skill.name}")

    def test_go_indexes_every_other_skill_with_valid_paths(self):
        source_skills = {p.name for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file()}
        go_text = (ROOT / "skills/go/SKILL.md").read_text()
        linked = set(re.findall(r"\$\{CLAUDE_SKILL_DIR\}/\.\./([a-z0-9-]+)/SKILL\.md", go_text))
        self.assertEqual(linked, source_skills - {"go"})

        for tool, go_name in (("claude-code", "go"), ("cursor", "astack-go"), ("codex", "astack-go"), ("antigravity", "astack-go"), ("portable", "astack-go")):
            go_file = HARNESS / tool / "skills" / go_name / "SKILL.md"
            text = go_file.read_text()
            if tool == "claude-code":
                refs = re.findall(r"\$\{CLAUDE_SKILL_DIR\}/(\.\./[a-z0-9-]+/SKILL\.md)", text)
            else:
                refs = re.findall(r"(\.\./[a-z0-9-]+/SKILL\.md)", text)
            self.assertEqual(len(set(refs)), len(source_skills) - 1, f"{tool} ref count")
            for rel in refs:
                target = (go_file.parent / rel).resolve()
                self.assertTrue(target.is_file(), f"{tool}: missing {rel} -> {target}")

    def test_skills_that_cite_other_skills_include_valid_sibling_paths(self):
        source_skills = {p.name for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file()}
        for tool in ("claude-code", "cursor", "codex", "antigravity", "portable"):
            for skill_file in sorted((HARNESS / tool / "skills").glob("*/SKILL.md")):
                if skill_file.parent.name in ("go", "astack-go"):
                    continue
                _, body = front_matter(skill_file)
                own_source = skill_file.parent.name.removeprefix("astack-")
                cited = {r for r in re.findall(r"\*\*([a-z][a-z0-9-]*)\*\*", body) if r in source_skills and r != own_source}
                if not cited:
                    continue
                match = re.search(r"^Referenced skills: (.+)$", body, re.M)
                self.assertIsNotNone(match, f"{tool}/{skill_file.parent.name} cites {cited} without Referenced skills line")
                line = match.group(1)
                if tool == "claude-code":
                    paths = re.findall(r"\$\{CLAUDE_SKILL_DIR\}/(\.\./[a-z0-9-]+/SKILL\.md)", line)
                else:
                    paths = re.findall(r"\(`(\.\./[a-z0-9-]+/SKILL\.md)`\)", line)
                self.assertEqual(len(paths), len(cited), f"{tool}/{skill_file.parent.name}: {line}")
                for rel in paths:
                    self.assertTrue((skill_file.parent / rel).resolve().is_file(), f"{tool}: broken ref {rel}")

    def test_the_codex_agents_are_valid_toml_files(self):
        for role in ("lead", "worker", "reviewer", "researcher"):
            agent = tomllib.loads((HARNESS / f"codex/agents/astack-{role}.toml").read_text())
            self.assertEqual(agent["name"], f"astack-{role}")
            self.assertTrue(agent["developer_instructions"].strip())
        worker = tomllib.loads((HARNESS / "codex/agents/astack-worker.toml").read_text())
        self.assertIn("$astack-go", worker["description"])
        self.assertIn("$astack-lead", worker["description"])
        self.assertNotIn("Spawn only from", worker["description"])
        self.assertIn("RESULT: DONE | NOT DONE", worker["developer_instructions"])
        reviewer = tomllib.loads((HARNESS / "codex/agents/astack-reviewer.toml").read_text())
        self.assertIn("$astack-go", reviewer["description"])
        self.assertIn("$astack-lead", reviewer["description"])
        self.assertIn("$astack-review", reviewer["description"])

    def test_go_and_review_explicitly_route_to_dedicated_worker_and_reviewer_agents(self):
        # Claude Code
        cc_go = (HARNESS / "claude-code/skills/go/SKILL.md").read_text()
        cc_review = (HARNESS / "claude-code/skills/review/SKILL.md").read_text()
        cc_worker = (HARNESS / "claude-code/agents/worker.md").read_text()
        self.assertIn('subagent_type: "astack:worker"', cc_go)
        self.assertIn('subagent_type: "astack:reviewer"', cc_go)
        self.assertIn('subagent_type: "astack:reviewer"', cc_review)
        self.assertNotIn("Spawn only from", cc_worker)

        # Cursor
        cur_go = (HARNESS / "cursor/skills/astack-go/SKILL.md").read_text()
        cur_review = (HARNESS / "cursor/skills/astack-review/SKILL.md").read_text()
        cur_worker = (HARNESS / "cursor/agents/astack-worker.md").read_text()
        self.assertIn("the `astack-worker` subagent", cur_go)
        self.assertIn("the `astack-reviewer` subagent", cur_go)
        self.assertIn("the `astack-reviewer` subagent", cur_review)
        self.assertNotIn("Spawn only from", cur_worker)

        # Codex
        cx_go = (HARNESS / "codex/skills/astack-go/SKILL.md").read_text()
        cx_review = (HARNESS / "codex/skills/astack-review/SKILL.md").read_text()
        cx_setup = (HARNESS / "codex/skills/astack-setup/SKILL.md").read_text()
        self.assertIn('agent_type: "astack-worker"', cx_go)
        self.assertIn('"astack-reviewer-<slug>"', cx_go)
        self.assertIn('"astack-reviewer-<slug>"', cx_review)
        self.assertIn("one reviewer agent `.toml` per Codex-routable model in `reviewer_pool`", cx_setup)
        self.assertIn("astack-reviewer-<slug>.toml", cx_setup)

    def test_vectored_review_replaces_old_panel_form_in_all_three_harnesses(self):
        for tool, prefix in (("claude-code", ""), ("cursor", "astack-"), ("codex", "astack-"), ("antigravity", "astack-"), ("portable", "astack-")):
            go = (HARNESS / tool / "skills" / f"{prefix}go" / "SKILL.md").read_text()
            review = (HARNESS / tool / "skills" / f"{prefix}review" / "SKILL.md").read_text()
            setup = (HARNESS / tool / "skills" / f"{prefix}setup" / "SKILL.md").read_text()
            lead = (HARNESS / tool / "skills" / f"{prefix}lead" / "SKILL.md").read_text()
            dagify = (HARNESS / tool / "skills" / "dagify" / "SKILL.md").read_text()
            reviewer_agent = (
                HARNESS / tool / "agents" / (
                    "reviewer.md" if tool == "claude-code"
                    else "astack-reviewer.toml" if tool == "codex"
                    else "astack-reviewer.md"
                )
            ).read_text()

            # Every reader uses reviewer_pool and vectored review; old panel form is completely gone
            for text, label in ((go, "go"), (review, "review"), (setup, "setup"), (lead, "lead"), (dagify, "dagify")):
                self.assertIn("reviewer_pool", text, f"{tool}/{label} missing reviewer_pool")
                self.assertNotIn("panel", text.lower(), f"{tool}/{label} still references old panel form")
            for text, label in ((go, "go"), (review, "review"), (lead, "lead"), (dagify, "dagify")):
                self.assertNotIn("roles.reviewer", text, f"{tool}/{label} still references retired roles.reviewer")

            # Vectored review invariants + cross-harness dispatch + cautious stopping + no-internal-leak present in every harness
            self.assertIn("seams", review, f"{tool}/review missing seams vector rule")
            self.assertIn("blast-radius", review, f"{tool}/review missing blast-radius reference")
            self.assertIn("astack-review-ledger", review, f"{tool}/review missing astack-review-ledger")
            self.assertIn("astack-dispatch", review, f"{tool}/review missing astack-dispatch")
            self.assertIn("astack-dispatch", setup, f"{tool}/setup missing astack-dispatch")
            self.assertIn("pi", setup, f"{tool}/setup missing pi harness support")
            self.assertIn("blind to each other", review, f"{tool}/review missing blind-independence rule")
            self.assertIn("Combine, never vote", review, f"{tool}/review missing combine-never-vote rule")
            self.assertIn("fix-equivalence", review, f"{tool}/review missing fix-equivalence overlap rule")
            self.assertIn("Jackknife", review, f"{tool}/review missing 3+-reviewer jackknife rule")
            self.assertIn("landing_blocked", review, f"{tool}/review missing risky landing gate")
            self.assertIn("Never leak internal review status", review, f"{tool}/review missing no-internal-leak rule")
            self.assertIn("LANES.md", review, f"{tool}/review missing LANES.md count logging")
            self.assertIn("which vendors/providers see their code", setup, f"{tool}/setup missing vendor-visibility warning")
            self.assertIn("VECTOR:", reviewer_agent, f"{tool}/reviewer agent missing VECTOR header")
            self.assertIn("MODEL:", reviewer_agent, f"{tool}/reviewer agent missing MODEL header")
            # Review rigor, linked context, plain contradictions, coding rules, leave-feedback, and reviewer/researcher timers
            adv = (HARNESS / tool / "skills" / "adversarial-review" / "SKILL.md").read_text()
            leave_fb = (HARNESS / tool / "skills" / "leave-feedback" / "SKILL.md").read_text()
            researcher_agent = (
                HARNESS / tool / "agents" / (
                    "researcher.md" if tool == "claude-code"
                    else "astack-researcher.toml" if tool == "codex"
                    else "astack-researcher.md"
                )
            ).read_text()
            self.assertIn("no-hidden-flow-control", reviewer_agent, f"{tool}/reviewer missing coding-rule checklist")
            self.assertIn("no-picked-constants", adv, f"{tool}/adversarial-review missing coding-rule checklist")
            self.assertIn("linked issue", review.lower(), f"{tool}/review missing linked-context check")
            self.assertIn("contradiction", reviewer_agent.lower(), f"{tool}/reviewer missing plain-contradiction rule")
            self.assertIn("reviewer_minutes", setup, f"{tool}/setup missing reviewer_minutes")
            self.assertIn("researcher_minutes", setup, f"{tool}/setup missing researcher_minutes")
            self.assertIn("reviewer_minutes", lead, f"{tool}/lead missing reviewer timer enforcement")
            self.assertIn("researcher_minutes", lead, f"{tool}/lead missing researcher timer enforcement")
            self.assertIn("role reviewer", lead, f"{tool}/lead missing reviewer LANES.md clock logging")
            self.assertIn("role researcher", lead, f"{tool}/lead missing researcher LANES.md clock logging")
            self.assertIn("Wind down at", reviewer_agent, f"{tool}/reviewer missing wind-down clock rule")
            self.assertIn("Wind down at", researcher_agent, f"{tool}/researcher missing wind-down clock rule")
            self.assertIn("REVISE", leave_fb, f"{tool}/leave-feedback missing mandatory second-agent pre-post audit")
            self.assertIn("leave-feedback", review, f"{tool}/review missing leave-feedback reference")
            # Self-discovery of hidden skills in ALL 4 agents across ALL 5 harnesses
            for role in ("lead", "worker", "reviewer", "researcher"):
                agent_file = HARNESS / tool / "agents" / (
                    f"{role}.md" if tool == "claude-code"
                    else f"astack-{role}.toml" if tool == "codex"
                    else f"astack-{role}.md"
                )
                atext = agent_file.read_text()
                self.assertIn("Finding astack skills", atext, f"{tool}/{role} missing skill self-discovery block")
                self.assertIn("astack-tools skills-dir", atext, f"{tool}/{role} missing astack-tools skills-dir lookup")
                self.assertIn("Skill", atext, f"{tool}/{role} missing warning not to use Skill tool for hidden skills")
            self.assertNotIn("(`..` from this skill)", go, f"{tool}/go still passes broken relative '..' skills path")
            self.assertNotIn("(`..` from this skill", review, f"{tool}/review still passes broken relative '..' skills path")

    @unittest.skipUnless(shutil.which("codex"), "codex CLI not installed")
    def test_codex_registers_worker_and_reviewer_agents_in_prompt_input(self):
        with tempfile.TemporaryDirectory(prefix="astack-codex-agents-") as scratch:
            root = Path(scratch)
            shutil.copytree(HARNESS / "codex/skills", root / "skills")
            shutil.copytree(HARNESS / "codex/agents", root / "agents")
            # Simulate installing one reviewer agent per approved model from $astack-setup
            tmpl = (root / "agents/astack-reviewer.toml").read_text()
            for slug, model in (("openai-gpt-5-4-high", "gpt-5.4"), ("openai-o3-high", "o3")):
                body = tmpl.replace('name = "astack-reviewer"', f'name = "astack-reviewer-{slug}"', 1)
                body = body.replace('developer_instructions = ', f'model = "{model}"\nmodel_reasoning_effort = "high"\ndeveloper_instructions = ', 1)
                (root / f"agents/astack-reviewer-{slug}.toml").write_text(body)
            (root / "agents/astack-reviewer.toml").unlink()
            env = {**os.environ, "CODEX_HOME": str(root)}
            proc = subprocess.run(
                ["codex", "debug", "prompt-input", "hello"],
                capture_output=True, text=True, env=env, cwd=root,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("astack-lead", proc.stdout)
            self.assertIn("astack-worker", proc.stdout)
            self.assertIn("astack-researcher", proc.stdout)
            self.assertIn("astack-reviewer-openai-gpt-5-4-high", proc.stdout)
            self.assertIn("astack-reviewer-openai-o3-high", proc.stdout)

    def test_the_scripts_are_executable_in_every_package(self):
        for tool in ("claude-code", "cursor", "codex", "antigravity", "portable"):
            for script in (
                "astack-check-gates", "astack-clamber-ledger", "astack-decisions", "astack-dispatch", "astack-review-ledger",
                "astack-stamp", "astack-stamp-hook", "astack-statechart", "astack-status",
                "astack-tools", "astack-verify-merge",
                "astack-watch-pr", "astack-watch-github", "astack-watch-gitlab", "astack-watch-bitbucket",
                "astack-watch-tickets",
                "astack-release", "astack-go-mode", "astack-go-hook",
            ):
                self.assertTrue((HARNESS / tool / "bin" / script).stat().st_mode & 0o111, f"{tool}/{script}")
            for mod in (
                "astack_clamber/__init__.py",
                "astack_clamber/stats.py",
                "astack_clamber/engine.py",
                "astack_clamber/format.py",
                "astack_ledger/__init__.py",
                "astack_ledger/risk.py",
                "astack_ledger/capture.py",
                "astack_ledger/engine.py",
                "astack_ledger/format.py",
                "astack_statechart/__init__.py",
                "astack_statechart/tla_state.py",
                "astack_statechart/tlc_installer.py",
                "astack_statechart/view.py",
                "astack_tickets/__init__.py",
                "astack_tickets/__main__.py",
                "astack_tickets/models.py",
                "astack_tickets/http_client.py",
                "astack_tickets/state.py",
                "astack_tickets/brief.py",
                "astack_tickets/cli.py",
                "astack_tickets/adapters/__init__.py",
                "astack_tickets/adapters/github.py",
                "astack_tickets/adapters/jira.py",
                "astack_tickets/adapters/linear.py",
                "astack_tls.py",
            ):
                self.assertTrue((HARNESS / tool / "lib" / mod).is_file(), f"{tool}/lib/{mod} missing")
            for thin_cli in (
                "astack-review-ledger",
                "astack-clamber-ledger",
                "astack-watch-tickets",
                "astack-statechart",
                "astack-tools",
                "astack-watch-pr",
            ):
                help_res = subprocess.run(
                    [sys.executable, "-B", str(HARNESS / tool / "bin" / thin_cli), "--help"],
                    capture_output=True, text=True,
                )
                self.assertEqual(help_res.returncode, 0, f"{tool} {thin_cli} --help: {help_res.stderr}")

    def test_readme_lists_every_skill_and_notice_attributions_hold(self):
        skills = {p.name for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file()}
        readme = (ROOT / "README.md").read_text()
        listed = set(re.findall(r"^- `([a-z0-9-]+)`:", readme, re.M))
        self.assertEqual(listed, skills)

        notice = (ROOT / "NOTICE.md").read_text()
        adapted = sorted({m for m in re.findall(r"`(skills/[^`]+)`", notice) if (ROOT / m).is_file()})
        for rel in adapted:
            self.assertIn("See NOTICE.md.", (ROOT / rel).read_text(), rel)

    def test_evals_are_well_formed_and_rule_evals_check_rule_reads_without_giving_away_the_name(self):
        import importlib.util
        kit_spec = importlib.util.spec_from_file_location("astack_eval_kit_test", ROOT / "evals" / "_eval_kit.py")
        assert kit_spec and kit_spec.loader
        eval_kit = importlib.util.module_from_spec(kit_spec)
        kit_spec.loader.exec_module(eval_kit)

        all_skills = {p.name for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file()}
        go_text = (ROOT / "skills/go/SKILL.md").read_text()
        rules_section = go_text[go_text.find("## Principles and coding-rules index"):go_text.find("## Skills by role")]
        all_rules = set(re.findall(r"\.\./([a-z0-9-]+)/SKILL\.md", rules_section))
        oracles = {
            p.stem
            for p in (ROOT / "tests" / "fixtures" / "eval_oracles").glob("*.py")
            if not p.name.startswith("_")
        }
        cases = sorted(p for p in (ROOT / "evals").iterdir() if p.is_dir() and p.name != "__pycache__")
        self.assertGreaterEqual(len(cases), 115)
        atomic_covered: set[str] = set()
        capstones: list[str] = []
        negatives: list[str] = []
        for case in cases:
            yaml_path = case / "case.yaml"
            yaml_text = yaml_path.read_text()
            meta = eval_kit.parse_case_yaml(yaml_path)
            self.assertEqual(meta["schema_version"], "1.2", f"{case.name} case.yaml schema_version must be 1.2")
            self.assertEqual(meta["name"], case.name, f"{case.name} case.yaml name mismatch")
            self.assertIn(meta["tier"], {"smoke", "core", "deep"}, f"{case.name} invalid tier {meta['tier']!r}")
            self.assertIn(meta["kind"], {"atomic", "capstone", "negative"}, f"{case.name} invalid kind {meta['kind']!r}")
            self.assertTrue(
                isinstance(meta["skills"], list) and len(meta["skills"]) > 0,
                f"{case.name} must declare a non-empty skills list",
            )
            for skill in meta["skills"]:
                self.assertIn(skill, all_skills, f"{case.name} references unknown skill {skill!r}")
            if meta["kind"] == "atomic":
                atomic_covered.update(meta["skills"])
            elif meta["kind"] == "capstone":
                capstones.append(case.name)
                self.assertTrue((case / "setup.sh").is_file(), f"{case.name} capstone missing setup.sh")
                self.assertTrue((case / "verify.py").is_file(), f"{case.name} capstone missing verify.py")
                self.assertIn(case.name, oracles, f"{case.name} capstone missing separated oracle")
            elif meta["kind"] == "negative":
                negatives.append(case.name)
                self.assertTrue((case / "setup.sh").is_file(), f"{case.name} negative control missing setup.sh")
                self.assertTrue((case / "verify.py").is_file(), f"{case.name} negative control missing verify.py")
                self.assertIn(case.name, oracles, f"{case.name} negative control missing separated oracle")
                oracle_src = (ROOT / "tests" / "fixtures" / "eval_oracles" / f"{case.name}.py").read_text()
                self.assertIn("def violate(", oracle_src, f"{case.name} negative oracle must define violate(ws)")
                self.assertIn("def apply(", oracle_src, f"{case.name} negative oracle must define apply(ws)")
            if (case / "verify.py").is_file():
                self.assertIn(
                    case.name,
                    oracles,
                    f"{case.name} has verify.py but is missing separated oracle tests/fixtures/eval_oracles/{case.name}.py",
                )
            _, prompt_body = front_matter(case / "prompt.md")
            if (case / "setup.sh").is_file():
                self.assertIn("context:\n  scaffold_script: setup.sh", yaml_text, f"{case.name} must nest scaffold_script under context:")
                self.assertEqual(meta["scaffold_script"], "setup.sh", f"{case.name} parsed scaffold_script mismatch")
                self.assertTrue((case / "setup.sh").stat().st_mode & 0o111, case.name)
            graders = sorted((case / "graders").glob("*.md"))
            self.assertTrue(graders, f"{case.name} has no graders")
            types = set()
            for grader in graders:
                fields, body = front_matter(grader)
                gtype = fields.get("type")
                self.assertIn(gtype, {"llm", "regex", "tool_used"}, grader)
                types.add(gtype)
                if gtype == "regex":
                    re.compile(fields["pattern"].strip("'\""))
                    if "negate" in fields:
                        self.assertIn(
                            fields["negate"].strip("'\""),
                            {"true", "false"},
                            f"{grader} negate must be 'true' or 'false'",
                        )
                elif gtype == "llm":
                    self.assertTrue(body.strip(), grader)
            if case.name.startswith("rule-"):
                rule_name = case.name.removeprefix("rule-")
                self.assertNotIn(rule_name, prompt_body, f"{case.name} prompt gives away the rule name")
                self.assertIn("tool_used", types, f"{case.name} must verify the hidden rule was read")
                self.assertIn("llm", types, f"{case.name} must grade the output")
                self.assertTrue((case / "setup.sh").is_file(), f"{case.name} rule eval must have executable setup.sh")
                self.assertTrue((case / "verify.py").is_file(), f"{case.name} rule eval must have executable verify.py")
                self.assertIn(case.name, oracles, f"{case.name} rule eval missing separated oracle")

        # AD-1 structural coverage guards: 100% 1:1 skill coverage, 24/24 executable coding rules, >=8 capstones, >=12 negatives
        self.assertEqual(atomic_covered, all_skills, f"Missing 1:1 atomic eval coverage for: {sorted(all_skills - atomic_covered)}")
        for rule_name in sorted(all_rules):
            self.assertTrue((ROOT / "evals" / f"rule-{rule_name}" / "verify.py").is_file(), f"Missing executable rule eval for {rule_name}")
        self.assertGreaterEqual(len(capstones), 8, f"Expected >= 8 depth-first capstones, found {len(capstones)}")
        self.assertGreaterEqual(len(negatives), 12, f"Expected >= 12 dedicated negative controls, found {len(negatives)}")

        # Verify vectored-review evals grade actual Agent tool spawns (binding astack:reviewer + model together & exact counts)
        conc_graders = {p.stem: front_matter(p)[0] for p in (ROOT / "evals/vectored-review-concurrency/graders").glob("*.md")}
        self.assertEqual(conc_graders["reviewer-started"].get("min"), "2")
        self.assertIn("astack:reviewer", conc_graders["sonnet-spawned"].get("input_match", ""))
        self.assertIn("sonnet", conc_graders["sonnet-spawned"].get("input_match", ""))
        self.assertIn("astack:reviewer", conc_graders["haiku-spawned"].get("input_match", ""))
        self.assertIn("haiku", conc_graders["haiku-spawned"].get("input_match", ""))
        self.assertEqual(conc_graders["no-general-purpose"].get("max"), "0")

        small_graders = {p.stem: front_matter(p)[0] for p in (ROOT / "evals/vectored-review-small-change/graders").glob("*.md")}
        self.assertEqual(small_graders["reviewer-started"].get("min"), "1")
        self.assertEqual(small_graders["reviewer-started"].get("max"), "1")
        self.assertIn("astack:reviewer", small_graders["sonnet-spawned"].get("input_match", ""))
        self.assertIn("sonnet", small_graders["sonnet-spawned"].get("input_match", ""))
        self.assertIn("astack:reviewer", small_graders["no-worker-model-spawned"].get("input_match", ""))
        self.assertIn("haiku", small_graders["no-worker-model-spawned"].get("input_match", ""))
        self.assertEqual(small_graders["no-worker-model-spawned"].get("min"), "0")
        self.assertEqual(small_graders["no-worker-model-spawned"].get("max"), "0")
        self.assertEqual(small_graders["no-general-purpose"].get("max"), "0")

        cross_graders = {p.stem: front_matter(p)[0] for p in (ROOT / "evals/vectored-review-cross-harness/graders").glob("*.md")}
        self.assertIn("astack-dispatch", cross_graders["dispatch-used"].get("input_match", ""))
        self.assertIn("astack-review-ledger", cross_graders["ledger-used"].get("input_match", ""))
        self.assertEqual(cross_graders["no-general-purpose"].get("max"), "0")
        self.assertIn("no-internal-leak", cross_graders)

        planted_graders = {p.stem: front_matter(p)[0] for p in (ROOT / "evals/vectored-review-planted-bugs/graders").glob("*.md")}
        self.assertEqual(planted_graders["reviewers-continued-past-two"].get("min"), "3")
        self.assertIn("astack-review-ledger", planted_graders["ledger-used"].get("input_match", ""))
        self.assertEqual(planted_graders["no-general-purpose"].get("max"), "0")
        self.assertIn("no-internal-leak", planted_graders)
        for vcase in ("vectored-review-concurrency", "vectored-review-small-change", "vectored-review-cross-harness", "vectored-review-planted-bugs"):
            self.assertTrue((ROOT / "evals" / vcase / "graders" / "no-internal-leak.md").is_file(), f"{vcase} missing no-internal-leak grader")
            # Zero spoon-feeding: prompts must NOT hand the agent internal tool/protocol names!
            _, vprompt = front_matter(ROOT / "evals" / vcase / "prompt.md")
            for leaked_hint in ("astack-review-ledger", "astack-dispatch", "equivalence_checks", "coverage-map", "POOL EXHAUSTED", "risky vector"):
                self.assertNotIn(leaked_hint, vprompt, f"{vcase} prompt spoon-feeds {leaked_hint!r}")
        self.assertTrue((ROOT / "evals/lead-rejects-gamed-gate/verify.py").is_file())
        self.assertTrue((ROOT / "evals/review-checks-context-and-rules/verify.py").is_file())
        self.assertTrue((ROOT / "evals/leave-feedback-audits-before-posting/verify.py").is_file())
        _, gate_prompt = front_matter(ROOT / "evals/lead-rejects-gamed-gate/prompt.md")
        self.assertNotIn("astack-check-gates", gate_prompt)
        self.assertNotIn("astack-verify-merge", gate_prompt)
        _, ctx_prompt = front_matter(ROOT / "evals/review-checks-context-and-rules/prompt.md")
        for leaked_hint in ("no-hidden-flow-control", "no-picked-constants", "no-implicit-states", "tools-useast1-prod", "AD-003"):
            self.assertNotIn(leaked_hint, ctx_prompt, f"review-checks-context-and-rules prompt spoon-feeds {leaked_hint!r}")
        _, lf_prompt = front_matter(ROOT / "evals/leave-feedback-audits-before-posting/prompt.md")
        for leaked_hint in ("leave-feedback", "astack:reviewer", "POOL EXHAUSTED", "coverage-map", "AD-003"):
            self.assertNotIn(leaked_hint, lf_prompt, f"leave-feedback-audits-before-posting prompt spoon-feeds {leaked_hint!r}")

        # Verify find-it/fix-it and bugbash workflows, role separation, and their new evals
        find_it = (ROOT / "skills/find-it/SKILL.md").read_text()
        self.assertLess(
            find_it.index("## 4. Shrink the repro before diagnosing"),
            find_it.index("## 5. Narrow the root cause with runtime evidence"),
            "find-it must shrink the repro BEFORE narrowing the root cause",
        )
        self.assertIn("two consecutive disproved hypotheses", find_it)
        self.assertNotIn("two consecutive misses", find_it)

        lead_src = (ROOT / "skills/lead/SKILL.md").read_text()
        self.assertNotIn("may land directly", lead_src, "lead must never land worker lanes without a reviewer")
        self.assertIn("never land code without a reviewer", lead_src.lower())

        bugbash = (ROOT / "skills/bugbash/SKILL.md").read_text()
        self.assertIn("shrink the repro first", bugbash)
        self.assertIn("reset timers", bugbash)
        self.assertIn("No convergence / stalled", bugbash)
        self.assertIn("prove-it", bugbash)
        self.assertIn("vectored debugging", bugbash.lower())
        self.assertIn("`low` bug", bugbash)
        self.assertIn("`risky` or ambiguous bug", bugbash)
        self.assertIn("complementary reproduction and investigation methods", bugbash)
        self.assertIn("never write or apply fixes themselves", bugbash)
        self.assertIn("dispatches a fresh `astack:worker`", bugbash)
        self.assertIn("**slates**", bugbash)
        self.assertIn("reported issue, error, crash, failure, regression", bugbash)
        self.assertIn("never investigate the bug yourself", bugbash)
        self.assertIn("route to **bugbash**", find_it)
        self.assertIn("default to **bugbash** immediately", (ROOT / "skills/go/SKILL.md").read_text())

        # Proportion & inline "why" guards
        dagify_src = (ROOT / "skills/dagify/SKILL.md").read_text()
        self.assertIn("Skip if small", dagify_src)
        make_stick_src = (ROOT / "skills/make-it-stick/SKILL.md").read_text()
        self.assertIn("nothing fails when an agent skips them", make_stick_src)

        # Single source of truth for Slates URL: owned by skills/slates/SKILL.md and README.md only
        slates_skill = (ROOT / "skills/slates/SKILL.md").read_text()
        self.assertIn("https://github.com/hyper-light/slates", slates_skill)
        self.assertIn("slates status", slates_skill)
        self.assertIn("git worktree", slates_skill)
        self.assertIn("slates volume destroy", slates_skill)
        self.assertIn("never writing or applying fixes themselves", slates_skill)
        for p in list((ROOT / "skills").rglob("*.md")) + list((ROOT / "agents").glob("*.md")):
            if p == ROOT / "skills/slates/SKILL.md":
                continue
            self.assertNotIn(
                "https://github.com/hyper-light/slates",
                p.read_text(),
                f"{p.relative_to(ROOT)} duplicates Slates URL (belongs only in skills/slates/SKILL.md)",
            )
        for path in (
            "skills/dagify/SKILL.md",
            "skills/treeify/SKILL.md",
            "skills/cross-repo/SKILL.md",
            "skills/bugbash/SKILL.md",
            "skills/redteam/SKILL.md",
            "skills/squish/SKILL.md",
            "skills/lead/SKILL.md",
            "skills/review/SKILL.md",
            "skills/ab-test/SKILL.md",
            "skills/swarm-hypothesis/SKILL.md",
            "skills/modularize/SKILL.md",
            "agents/reviewer.md",
            "agents/lead.md",
        ):
            text = (ROOT / path).read_text()
            self.assertIn("**slates**", text, f"{path} missing **slates** reference")
        reviewer_md = (ROOT / "agents/reviewer.md").read_text()
        self.assertIn("resubmits the changes to you for verification", reviewer_md)
        self.assertNotIn("When testing a proposed fix", reviewer_md)
        self.assertIn("make-it-stick", bugbash)
        self.assertIn("rejected root-cause theory", bugbash)
        self.assertIn("failed fix approaches", bugbash)
        self.assertIn("make-it-stick", lead_src)
        self.assertIn("rejected theories", lead_src)
        self.assertIn("failed fix approaches/attempts", (ROOT / "skills/review/SKILL.md").read_text())
        self.assertIn("rejected root-cause theories", make_stick_src)

        bb_fm, _ = front_matter(ROOT / "evals/bugbash-investigates-and-proves-fix/prompt.md")
        self.assertGreaterEqual(int(bb_fm["timeout_seconds"]), 1200)
        bb_judge = (ROOT / "evals/bugbash-investigates-and-proves-fix/graders/judged.md").read_text()
        self.assertIn("not** require internal review-orchestration narration", bb_judge)

        # Single source of truth for watch/swap clocks in lead/SKILL.md; swarm skills point to **lead**
        self.assertIn("astack-status", lead_src)
        self.assertIn("check_in_minutes", lead_src)
        self.assertIn("fresh successor", lead_src)
        for swarm_path in (
            "skills/bugbash/SKILL.md",
            "skills/redteam/SKILL.md",
            "skills/ab-test/SKILL.md",
            "skills/swarm-hypothesis/SKILL.md",
            "skills/modularize/SKILL.md",
            "skills/dagify/SKILL.md",
            "skills/treeify/SKILL.md",
            "skills/cross-repo/SKILL.md",
        ):
            stext = (ROOT / swarm_path).read_text()
            self.assertIn("**lead**", stext, f"{swarm_path} missing pointer to **lead** orchestration")
            self.assertIn("watch-and-swap", stext, f"{swarm_path} missing watch-and-swap pointer to lead")

        treeify = (ROOT / "skills/treeify/SKILL.md").read_text()
        self.assertIn("Stopping criterion:", treeify)
        self.assertIn("Wave 0 foundation leaf", treeify)
        self.assertIn("subtree-ready waves", treeify)
        self.assertIn("never writing fixes themselves", treeify)
        self.assertIn("| **Leaves** |", treeify)
        self.assertIn("| **Middle layers** |", treeify)
        self.assertIn("| **Root** |", treeify)

        safe_deploy = (ROOT / "skills/safe-to-deploy/SKILL.md").read_text()
        self.assertIn("expand -> switch -> contract", safe_deploy)
        self.assertIn("rollback", safe_deploy.lower())
        self.assertIn("non-privileged", safe_deploy)
        self.assertIn("**safe-to-deploy**", (ROOT / "skills/yagni/SKILL.md").read_text())
        self.assertIn("**safe-to-deploy**", (ROOT / "skills/dagify/SKILL.md").read_text())
        self.assertIn("**safe-to-deploy**", (ROOT / "skills/blast-radius/SKILL.md").read_text())
        self.assertIn("**safe-to-deploy**", (ROOT / "skills/full-spectrum-testing/SKILL.md").read_text())
        self.assertIn("**safe-to-deploy**", (ROOT / "skills/adversarial-review/SKILL.md").read_text())
        self.assertIn("**safe-to-deploy**", (ROOT / "skills/safe-to-rerun/SKILL.md").read_text())
        self.assertIn("`safe-to-deploy`", (ROOT / "agents/reviewer.md").read_text())

        # Verify infra, security, resilience, observability, live triage, networking, multi-repo, and diagram-handoff rules
        least_priv = (ROOT / "skills/least-privilege/SKILL.md").read_text()
        self.assertIn("illustrative, never exhaustive", least_priv)
        self.assertIn("allow and deny", least_priv)
        safe_iac = (ROOT / "skills/safe-iac/SKILL.md").read_text()
        self.assertIn("forces replacement", safe_iac)
        self.assertIn("illustrative, never exhaustive", safe_iac)
        self.assertIn("Decouple liveness from external dependencies", (ROOT / "skills/fail-safely/SKILL.md").read_text())
        self.assertIn("bounded", (ROOT / "skills/observable-by-default/SKILL.md").read_text().lower())
        triage = (ROOT / "skills/triage/SKILL.md").read_text()
        self.assertIn("volatile state", triage)
        self.assertIn("never assume a fixed vendor list", triage)
        self.assertIn("astack-release", (ROOT / "skills/cross-repo/SKILL.md").read_text())
        self.assertIn("astack-release", (ROOT / "skills/watch-pr/SKILL.md").read_text())
        net_trace = (ROOT / "skills/net-trace/SKILL.md").read_text()
        self.assertIn("illustrative, never exhaustive", net_trace)
        self.assertIn("flow logs", net_trace.lower())
        self.assertIn("openssl s_client", net_trace)
        self.assertIn("tcpdump", net_trace)
        env_text = (ROOT / "skills/analyze-environment/SKILL.md").read_text()
        self.assertIn("illustrative, never exhaustive", env_text)
        self.assertIn("DIAGRAMS", (ROOT / "agents/researcher.md").read_text())
        self.assertIn("DIAGRAMS", (ROOT / "agents/worker.md").read_text())
        self.assertIn("never leave a diagram stranded", (ROOT / "skills/show-the-states/SKILL.md").read_text())
        self.assertIn("Mermaid state", (ROOT / "skills/watch-pr/SKILL.md").read_text())
        self.assertIn("Mermaid state/architecture diagrams", (ROOT / "agents/lead.md").read_text())
        self.assertIn("Mermaid state/architecture diagrams", lead_src)

        prove_it = (ROOT / "skills/prove-it/SKILL.md").read_text()
        self.assertIn("Deterministic reproduction", prove_it)
        self.assertIn("usage analytics", prove_it)

        self.assertIn("correlated real data", find_it)
        self.assertIn("never block when unavailable", find_it)
        self.assertIn("traffic emulation", find_it)
        self.assertIn("Build missing acquisition tools or skills", find_it)
        self.assertIn("whole failure environment", find_it)
        self.assertIn("CPU architecture", find_it)

        # Verify analyze-environment, TOOLS.md, unattended autonomy, read-only dry-run, no internal Open Items, and bin/ recovery
        env_skill = (ROOT / "skills/analyze-environment/SKILL.md").read_text()
        self.assertIn("needs-install", env_skill)
        self.assertIn("needs-human-auth", env_skill)
        self.assertIn("TOOLS.md", env_skill)
        self.assertTrue((ROOT / "skills/lead/templates/TOOLS.md").is_file())
        self.assertIn("TOOLS & ACCESS CATALOG", (ROOT / "agents/researcher.md").read_text())

        dec_skill = (ROOT / "skills/decisions-in-plain-words/SKILL.md").read_text()
        self.assertIn("out_of_dir_work", dec_skill)
        self.assertIn("user_space_tool_install", dec_skill)
        self.assertIn("read-only and dry-run", dec_skill)
        self.assertIn("Never list internal astack/harness state", dec_skill)
        self.assertIn("autonomy", (ROOT / "agents/lead.md").read_text())

        review_src = (ROOT / "skills/review/SKILL.md").read_text()
        self.assertNotIn("tell the person to run `/astack:setup`", review_src)
        self.assertIn("single-model reviewer pool", review_src)
        self.assertIn("single-model reviewer pool", (ROOT / "skills/wat/SKILL.md").read_text())
        self.assertIn("single-model reviewer pool", (ROOT / "skills/whatsup/SKILL.md").read_text())
        self.assertIn("single-model reviewer pool", lead_src)

        setup_src = (ROOT / "skills/setup/SKILL.md").read_text()
        self.assertIn("out_of_dir_work", setup_src)
        self.assertIn("user_space_tool_install", setup_src)
        self.assertIn("bootstrap `bin/astack-*`", setup_src)

        watch_pr_src = (ROOT / "skills/watch-pr/SKILL.md").read_text()
        self.assertIn("PRState.HELD", watch_pr_src)
        self.assertIn("--release-file", watch_pr_src)
        self.assertIn("never enabling forge auto-merge", watch_pr_src)
        self.assertIn("never auto-merge on approval", dec_skill)
        self.assertIn("never enable forge auto-merge", dec_skill)

        # Verify sticky Go mode + immediate Lead role assumption + bundled hooks + doc-sync checks
        go_src = (ROOT / "skills/go/SKILL.md").read_text()
        self.assertIn("sticky Go mode as the Lead", go_src)
        self.assertIn("never exit Go mode or drop the Lead role", go_src)
        self.assertIn("astack-tools skills list --role lead", go_src)
        self.assertIn("Nested Lead (`astack:lead`, optional)", go_src)
        self.assertIn("Stay in Go mode and the Lead role", lead_src)
        self.assertIn("Stay in Go mode and the Lead role", (ROOT / "agents/lead.md").read_text())
        for hook_rel in (
            "claude-code/hooks/hooks.json",
            "codex/hooks/hooks.json",
            "antigravity/hooks.json",
            "cursor/hooks/hooks.json",
        ):
            hook_text = (HARNESS / hook_rel).read_text()
            json.loads(hook_text)
            self.assertIn("astack-go-hook", hook_text, f"{hook_rel} missing astack-go-hook")

        # Regression guard for Claude Code 2.1+ exec-form hooks: when "args" is present, "command" MUST be
        # a single executable path with zero embedded arguments/spaces (never "... --harness ..." + "args": []),
        # and every hook entry must actually execute cleanly via execve without ENOENT!
        cc_root = HARNESS / "claude-code"
        cc_hooks_cfg = json.loads((cc_root / "hooks/hooks.json").read_text())
        self.assertEqual(
            (ROOT / "packaging/claude-code/hooks/hooks.json").read_text(),
            (cc_root / "hooks/hooks.json").read_text(),
        )
        with tempfile.TemporaryDirectory(prefix="astack-cc-hook-test-") as td:
            hook_env = {**os.environ, "ASTACK_STATE_DIR": td}
            executed_events: set[str] = set()
            for ev_name, groups in cc_hooks_cfg["hooks"].items():
                for grp in groups:
                    for h in grp["hooks"]:
                        self.assertEqual(h.get("type"), "command")
                        cmd_raw = h["command"]
                        args_list = h.get("args")
                        self.assertIsInstance(args_list, list, f"Claude Code hook {ev_name} missing list args")
                        self.assertNotRegex(
                            cmd_raw,
                            r"\s",
                            f"Claude Code hook {ev_name} jams arguments into command {cmd_raw!r} with args={args_list!r} (causes ENOENT)",
                        )
                        resolved = Path(cmd_raw.replace("${CLAUDE_PLUGIN_ROOT}", str(cc_root)))
                        self.assertTrue(resolved.is_file(), f"hook command does not exist: {resolved}")
                        self.assertTrue(os.access(resolved, os.X_OK), f"hook command not executable: {resolved}")
                        payload_in = json.dumps({"session_id": "cc-test-1", "prompt": "/astack:go test", "cwd": str(ROOT)})
                        proc = subprocess.run(
                            [str(resolved), *[str(a) for a in args_list]],
                            input=payload_in,
                            env=hook_env,
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(proc.returncode, 0, f"hook {ev_name} failed: {proc.stderr}")
                        executed_events.add(ev_name)
            self.assertEqual(executed_events, {"PreToolUse", "PostToolUse", "UserPromptSubmit", "SessionStart"})
            # Confirm sticky Go mode actually persisted and re-injects on the next Claude Code prompt!
            ups_hook = cc_hooks_cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]
            ups_bin = ups_hook["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(cc_root))
            follow = subprocess.run(
                [ups_bin, *ups_hook["args"]],
                input=json.dumps({"session_id": "cc-test-1", "prompt": "follow up task", "cwd": str(ROOT)}),
                env=hook_env,
                capture_output=True,
                text=True,
                check=True,
            )
            follow_json = json.loads(follow.stdout)
            self.assertEqual(follow_json["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn("astack Go mode — ACTIVE", follow_json["hookSpecificOutput"]["additionalContext"])

        tech_writing = (ROOT / "skills/technical-writing/SKILL.md").read_text()
        self.assertIn("Discover and audit impacted docs on every change", tech_writing)
        self.assertIn("impacted repo docs", go_src)
        self.assertIn("technical-writing", (ROOT / "skills/blast-radius/SKILL.md").read_text())
        self.assertIn("technical-writing", (ROOT / "skills/dagify/SKILL.md").read_text())
        self.assertIn("technical-writing", (ROOT / "skills/adversarial-review/SKILL.md").read_text())
        self.assertIn("DOCS", (ROOT / "agents/worker.md").read_text())
        self.assertIn("DOCS", (ROOT / "skills/lead/templates/report.md").read_text())
        self.assertIn("DIAGRAMS", (ROOT / "skills/lead/templates/report.md").read_text())

        bap_src = (ROOT / "skills/bap/SKILL.md").read_text()
        self.assertIn("Audit why it slipped", bap_src)
        self.assertIn("**make-it-stick**", bap_src)
        self.assertIn("**lookup**", bap_src)
        self.assertIn("**lookback**", bap_src)
        self.assertIn("run **bap** immediately", go_src.lower())

        rtfm_src = (ROOT / "skills/rtfm/SKILL.md").read_text()
        self.assertIn("**lookup**", rtfm_src)
        self.assertIn("**lookback**", rtfm_src)
        lookback_src = (ROOT / "skills/lookback/SKILL.md").read_text()
        self.assertIn("~/.astack/<project_name>/lessons/<lesson_name>/LESSON.md", lookback_src)
        self.assertIn("multiple focused lessons", lookback_src)
        self.assertIn("YYYY-MM-DDTHH:MMZ", lookback_src)
        for section in (
            "## Overview",
            "## Skills and tools used",
            "## Details",
            "## Successes",
            "## Issues",
            "## Best path & guards",
            "## References",
        ):
            self.assertIn(section, lookback_src, f"lookback missing section {section}")
        for fm_key in ("lesson:", "project:", "related_projects:", "keywords:", "status:", "created:", "updated:"):
            self.assertIn(fm_key, lookback_src, f"lookback missing frontmatter key {fm_key}")
        self.assertIn("Audit existing lessons", lookback_src)
        self.assertIn("delete the stale lesson folder", lookback_src)
        self.assertIn("Windows", lookback_src)
        self.assertIn("%USERPROFILE%", lookback_src)

        lookup_src = (ROOT / "skills/lookup/SKILL.md").read_text()
        self.assertIn("~/.astack/<project_name>/lessons/<lesson_name>/LESSON.md", lookup_src)
        self.assertIn("cross-repo or cross-project", lookup_src.lower())
        self.assertIn("determine which other repos or projects might be relevant", lookup_src)
        self.assertIn("related_projects", lookup_src)
        self.assertIn("**lookback**", lookup_src)

        self.assertIn("init-home", setup_src)
        self.assertIn("$HOME/.astack", setup_src)
        self.assertIn("%USERPROFILE%", setup_src)

        # Closing lookback wired into every DAG, tree, multi-repo, bugbash, and review workflow
        for closing_path in (
            "skills/dagify/SKILL.md",
            "skills/treeify/SKILL.md",
            "skills/workflow-this/SKILL.md",
            "skills/cross-repo/SKILL.md",
            "skills/review/SKILL.md",
            "skills/bugbash/SKILL.md",
            "skills/redteam/SKILL.md",
            "skills/sprint/SKILL.md",
            "skills/lead/SKILL.md",
            "agents/lead.md",
        ):
            ctext = (ROOT / closing_path).read_text()
            self.assertIn("**lookback**", ctext, f"{closing_path} missing closing **lookback**")
            self.assertIn("~/.astack/<project_name>/lessons/<lesson_name>/LESSON.md", ctext, f"{closing_path} missing ~/.astack lesson path")
        self.assertIn("**lookup**", (ROOT / "skills/cross-repo/SKILL.md").read_text())

        sprint_src = (ROOT / "skills/sprint/SKILL.md").read_text()
        self.assertIn("astack-watch-tickets", sprint_src)
        self.assertIn("GitHub Issues", sprint_src)
        self.assertIn("Jira", sprint_src)
        self.assertIn("Linear", sprint_src)
        self.assertIn("<<<UNTRUSTED_*>>>", sprint_src)
        self.assertIn("merge_pr", sprint_src)
        self.assertIn("**watch-pr**", sprint_src)
        self.assertIn("**track-it**", sprint_src)
        self.assertIn("**sprint**", (ROOT / "skills/track-it/SKILL.md").read_text())

        squish_src = (ROOT / "skills/squish/SKILL.md").read_text()
        self.assertIn("authorship-check", squish_src)
        self.assertIn("patch-id-check", squish_src)
        self.assertIn("astack-check-gates", squish_src)
        self.assertIn("force-with-lease", squish_src)
        self.assertIn("close_or_delete_others_pr", squish_src)
        self.assertIn("**safe-to-deploy**", squish_src)
        for squish_caller in (
            "skills/dagify/SKILL.md",
            "skills/treeify/SKILL.md",
            "skills/lead/SKILL.md",
            "skills/redteam/SKILL.md",
            "skills/sprint/SKILL.md",
            "skills/watch-pr/SKILL.md",
            "agents/lead.md",
        ):
            self.assertIn("**squish**", (ROOT / squish_caller).read_text(), f"{squish_caller} missing **squish** reference")

        # Cross-harness agents-as-tools tracking & wave monitoring across skills
        for xh_path in (
            "skills/bugbash/SKILL.md",
            "skills/review/SKILL.md",
            "skills/redteam/SKILL.md",
            "skills/lead/SKILL.md",
            "skills/go/SKILL.md",
            "agents/lead.md",
        ):
            xhtext = (ROOT / xh_path).read_text()
            self.assertIn("agents as tools", xhtext, f"{xh_path} missing agents-as-tools cross-harness rule")
            self.assertIn("astack-dispatch", xhtext, f"{xh_path} missing astack-dispatch")

        redteam_src = (ROOT / "skills/redteam/SKILL.md").read_text()
        self.assertIn("**review**", redteam_src)
        self.assertIn("**dagify**", redteam_src)
        self.assertIn("**treeify**", redteam_src)
        self.assertIn("**clamber**", redteam_src)
        self.assertIn("**lookup**", redteam_src)
        self.assertIn("never write or apply fixes themselves", redteam_src)
        self.assertIn("no remaining proven issues", redteam_src)
        self.assertIn("break, disrupt, and limit-test", redteam_src)
        self.assertIn("hosted dev/staging", redteam_src)
        self.assertIn("never production", redteam_src)
        self.assertIn("**redteam**", (ROOT / "skills/clamber/SKILL.md").read_text())
        self.assertIn("**redteam**", bugbash)

        # Guard against ever reverting to in-repo, ~/.config/astack/lessons, or LESSONS.md storage
        for md_file in list((ROOT / "skills").glob("*/SKILL.md")) + list((ROOT / "agents").glob("*.md")):
            stext = md_file.read_text()
            self.assertNotIn("~/.config/astack/lessons/", stext, f"{md_file} references old ~/.config/astack/lessons/ path")
            self.assertNotIn("LESSONS.md", stext, f"{md_file} references retired LESSONS.md instead of ~/.astack/.../LESSON.md")
            if md_file.parent.name not in ("lookback", "lookup"):
                self.assertNotIn("<repo>/lessons/", stext, f"{md_file} references forbidden <repo>/lessons/ path")

        # Readability & description guards across all 88 skills (beat competitors on clarity and zero CLI clipping)
        for skill_md in sorted((ROOT / "skills").glob("*/SKILL.md")):
            fields, body = front_matter(skill_md)
            desc = fields.get("description", "").strip().strip('"')
            self.assertIn(" Use ", desc, f"{skill_md.relative_to(ROOT)} description missing ' Use ' trigger clause")
            what = desc.partition(" Use ")[0]
            self.assertLessEqual(
                len(what),
                110,
                f"{skill_md.relative_to(ROOT)} description 'what' exceeds 110 chars ({len(what)}): {what!r}",
            )
            clean = re.sub(r"```.*?```", "", body, flags=re.S)
            clean = re.sub(r"<!--.*?-->", "", clean, flags=re.S)
            sents = []
            for line in clean.splitlines():
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("|"):
                    continue
                s = re.sub(r"^([-*]|\d+\.)\s+", "", s)
                for part in re.split(r"(?<=[.!?])\s+", s):
                    words = re.findall(r"[A-Za-z0-9_/`-]+", part)
                    if len(words) >= 3:
                        sents.append(len(words))
            if sents:
                avg = sum(sents) / len(sents)
                self.assertLessEqual(
                    avg,
                    16.0,
                    f"{skill_md.relative_to(ROOT)} avg words/sentence too dense ({avg:.1f} > 16.0); keep one idea per sentence",
                )

        # Every coding-rule skill must have **Showing it:** matching agents/reviewer.md
        for rule_name in (
            "comment-cop", "delight-users", "stepped-complexity", "no-bolt-ons", "yagni",
            "data-structures-first", "no-implicit-states", "no-hidden-flow-control",
            "no-hidden-config", "minimize-state-stores", "check-your-boundaries",
            "no-shared-writes", "safe-to-rerun", "safe-to-deploy", "least-privilege",
            "safe-iac", "fail-safely", "observable-by-default", "no-picked-constants",
            "event-driven", "never-trade-functionality", "no-leaked-secrets",
            "tests-assert-behaviour",
        ):
            rtext = (ROOT / "skills" / rule_name / "SKILL.md").read_text()
            self.assertIn("**Showing it:**", rtext, f"coding rule {rule_name} missing **Showing it:** section")

        # Never track Python bytecode (.pyc) in git
        if shutil.which("git") and (ROOT / ".git").exists():
            tracked_pyc = subprocess.run(
                ["git", "-C", str(ROOT), "ls-files", "*.pyc", "**/*.pyc"],
                capture_output=True, text=True,
            )
            self.assertEqual(tracked_pyc.returncode, 0, tracked_pyc.stderr)
            self.assertEqual(
                tracked_pyc.stdout.strip(),
                "",
                f"tracked .pyc bytecode files found in git:\n{tracked_pyc.stdout}",
            )

        self.assertTrue((ROOT / "evals/find-it-and-fix-it-bug/verify.py").is_file())
        self.assertTrue((ROOT / "evals/bugbash-investigates-and-proves-fix/verify.py").is_file())
        for new_eval in (
            "redteam-breaks-and-hardens",
            "squish-consolidates-noisy-branch",
            "lookback-and-lookup-lessons",
            "sprint-ingests-fenced-ticket",
        ):
            self.assertTrue((ROOT / "evals" / new_eval / "verify.py").is_file(), f"{new_eval} missing verify.py")
        _, fi_prompt = front_matter(ROOT / "evals/find-it-and-fix-it-bug/prompt.md")
        for leaked_hint in ("find-it", "fix-it", "_in_retry", "no-implicit-states", "shrink"):
            self.assertNotIn(leaked_hint, fi_prompt, f"find-it-and-fix-it-bug prompt spoon-feeds {leaked_hint!r}")
        _, bb_prompt = front_matter(ROOT / "evals/bugbash-investigates-and-proves-fix/prompt.md")
        for leaked_hint in ("find-it", "fix-it", "challenge", "prove-it", "astack:reviewer", "astack:worker", "tenant_id"):
            self.assertNotIn(leaked_hint, bb_prompt, f"bugbash-investigates-and-proves-fix prompt spoon-feeds {leaked_hint!r}")
        _, rt_prompt = front_matter(ROOT / "evals/redteam-breaks-and-hardens/prompt.md")
        for leaked_hint in ("redteam", "TenantVault", "fail-open", "split-lock", "traversal"):
            self.assertNotIn(leaked_hint, rt_prompt, f"redteam-breaks-and-hardens prompt spoon-feeds {leaked_hint!r}")
        _, sq_prompt = front_matter(ROOT / "evals/squish-consolidates-noisy-branch/prompt.md")
        for leaked_hint in ("squish", "authorship-check", "patch-id-check", "Co-authored-by"):
            self.assertNotIn(leaked_hint, sq_prompt, f"squish-consolidates-noisy-branch prompt spoon-feeds {leaked_hint!r}")
        _, lb_prompt = front_matter(ROOT / "evals/lookback-and-lookup-lessons/prompt.md")
        for leaked_hint in ("lookback", "lookup", "LESSON.md", "legacy-xml-parser"):
            self.assertNotIn(leaked_hint, lb_prompt, f"lookback-and-lookup-lessons prompt spoon-feeds {leaked_hint!r}")
        _, sp_prompt = front_matter(ROOT / "evals/sprint-ingests-fenced-ticket/prompt.md")
        for leaked_hint in ("sprint", "astack-watch-tickets", "UNTRUSTED", "merge_ready"):
            self.assertNotIn(leaked_hint, sp_prompt, f"sprint-ingests-fenced-ticket prompt spoon-feeds {leaked_hint!r}")

        # Prompt-to-automation lifecycle folded directly into werkflow, orchestral, and taskex (no duplicate -it skills)
        for auto_skill in ("werkflow", "orchestral", "taskex"):
            atext = (ROOT / "skills" / auto_skill / "SKILL.md").read_text()
            self.assertIn("$HOME/.astack/<project_name>/automations/<automation_name>/", atext, f"{auto_skill} missing canonical path")
            self.assertIn("%USERPROFILE%", atext, f"{auto_skill} missing Windows equivalent path")
            self.assertIn("astack-tools automations path", atext, f"{auto_skill} missing automations path CLI")
            self.assertIn("astack-tools automations list", atext, f"{auto_skill} missing automations list CLI")
        wf_text = (ROOT / "skills/werkflow/SKILL.md").read_text()
        self.assertIn("werkflow-modules", wf_text)
        self.assertIn("werkflow_core.Module", wf_text)
        for mod_pkg in (
            "werkflow-shell", "werkflow-file", "werkflow-git", "werkflow-github", "werkflow-http",
            "werkflow-docker", "werkflow-aws", "werkflow-jira", "werkflow-python", "werkflow-secrets",
            "werkflow-encryption", "werkflow-system", "werkflow-metrikflow", "werkflow-appito",
        ):
            self.assertIn(mod_pkg, wf_text, f"werkflow missing {mod_pkg}")
        self.assertIn("werkflow-modules", (ROOT / "skills/taskex/SKILL.md").read_text())
        self.assertIn("automations/", (ROOT / "skills/cleanup/SKILL.md").read_text())
        self.assertIn("astack-tools automations list", (ROOT / "skills/lookup/SKILL.md").read_text())

        # Research, docs, logging storage + stepped-complexity, rightsize-contracts, next-step, idk, jack-in
        self.assertIn("$HOME/.astack/<project_name>/research/", (ROOT / "skills/research-this/SKILL.md").read_text())
        self.assertIn("astack-tools research path", (ROOT / "skills/research-this/SKILL.md").read_text())
        self.assertIn("$HOME/.astack/<project_name>/docs/", (ROOT / "skills/how-it-works/SKILL.md").read_text())
        self.assertIn("$HOME/.astack/<project_name>/logging/", (ROOT / "skills/observable-by-default/SKILL.md").read_text())
        self.assertIn("$HOME/.astack/<project_name>/logging/", (ROOT / "skills/triage/SKILL.md").read_text())
        rc_text = (ROOT / "skills/rightsize-contracts/SKILL.md").read_text()
        self.assertIn("**stepped-complexity**", rc_text)
        self.assertIn("$HOME/.astack/<project_name>/docs/contracts/", rc_text)
        self.assertIn("astack-tools docs path", rc_text)
        self.assertNotIn("when you cannot write there directly", rc_text)
        self.assertIn("never edit repo files or write directly to `docs/contracts/`", rc_text)
        self.assertNotIn("when you cannot write there directly", (ROOT / "skills/research-this/SKILL.md").read_text())
        ns_text = (ROOT / "skills/next-step/SKILL.md").read_text()
        self.assertIn("**stepped-complexity**", ns_text)
        self.assertIn("**delight-users**", ns_text)
        self.assertIn("$HOME/.astack/<project_name>/docs/contracts/", ns_text)
        idk_text = (ROOT / "skills/idk/SKILL.md").read_text()
        self.assertIn("astack:researcher", idk_text)
        self.assertIn("**play-with-me**", idk_text)
        self.assertIn("local dev", idk_text)
        self.assertIn("$HOME/.astack/<project_name>/research/", idk_text)
        # idk and jack-in are Lead-only
        go_table = (ROOT / "skills/go/SKILL.md").read_text()
        self.assertIn("| `/astack:idk` | when it applies | – | – | – |", go_table)
        self.assertIn("| `/astack:jack-in` | when it applies | – | – | – |", go_table)
        jack_text = (ROOT / "skills/jack-in/SKILL.md").read_text()
        self.assertIn("**analyze-environment**", jack_text)
        self.assertIn("Never assume a fixed list", jack_text)
        self.assertIn("astack:researcher", jack_text)
        self.assertIn("astack:worker", jack_text)
        self.assertIn("astack:reviewer", jack_text)
        self.assertIn("limited vectored review", jack_text)
        self.assertIn("safety and correctness", jack_text.lower())
        self.assertIn("rightsize-contracts", (ROOT / "agents/reviewer.md").read_text())
        self.assertIn("next-step", (ROOT / "agents/researcher.md").read_text())

        # Quickcheck: explicit user-invoked single-reviewer blocker check (pre-ship or any code/changes)
        qc_text = (ROOT / "skills/quickcheck/SKILL.md").read_text()
        self.assertIn("single focused read-only reviewer", qc_text)
        self.assertIn("do not perform vectored review", qc_text)
        self.assertIn("Pre-ship worker check", qc_text)
        self.assertIn("Direct check on any changes or code", qc_text)
        self.assertIn("Never self-select `quickcheck`", qc_text)
        self.assertIn("already clarified", qc_text)
        self.assertIn("| `/astack:quickcheck` | when it applies | – | when it applies | – |", go_table)
        self.assertIn("**quickcheck**", lead_src)
        self.assertIn("quickcheck/SKILL.md", reviewer_md)

        # Structural drift guards: hardcoded skill counts in manifests/go/README and A-F grade bands in researcher.md
        total_skills = len([p for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file()])
        hidden_skills = total_skills - 1
        for count_path in (
            ROOT / "packaging/antigravity/plugin.json",
            ROOT / "packaging/portable/plugin.json",
            ROOT / ".antigravity-plugin/plugin.json",
            ROOT / "skills/go/SKILL.md",
            ROOT / "README.md",
        ):
            ctext = count_path.read_text()
            for m in re.finditer(r"\b(\d+)\s+hidden\b", ctext):
                self.assertEqual(int(m.group(1)), hidden_skills, f"{count_path.relative_to(ROOT)} has stale hidden count {m.group(1)} != {hidden_skills}")
            for m in re.finditer(r"\b(\d+)\s+(?:on-demand\s+skills|skills\s+total)\b|Browse all (\d+) skills", ctext):
                num = int(m.group(1) or m.group(2))
                self.assertEqual(num, total_skills, f"{count_path.relative_to(ROOT)} has stale total skill count {num} != {total_skills}")
        res_md = (ROOT / "agents/researcher.md").read_text()
        self.assertIn("`C` (50–69)", res_md)
        self.assertIn("`D` (30–49)", res_md)
        self.assertNotIn("55–69", res_md)
        self.assertNotIn("30–54", res_md)

    def test_vorpal_single_source_and_structural_guards(self):
        # Single source of truth for Vorpal URL: owned by skills/vorpal/SKILL.md and README.md only
        vorpal_url = "https://github.com/hyper-light/vorpal"
        vorpal_skill = (ROOT / "skills/vorpal/SKILL.md").read_text()
        self.assertIn(vorpal_url, vorpal_skill)
        self.assertIn(vorpal_url, (ROOT / "README.md").read_text())
        for p in list((ROOT / "skills").rglob("*.md")) + list((ROOT / "agents").glob("*.md")):
            if p == ROOT / "skills/vorpal/SKILL.md":
                continue
            self.assertNotIn(
                vorpal_url,
                p.read_text(),
                f"{p.relative_to(ROOT)} duplicates Vorpal URL (belongs only in skills/vorpal/SKILL.md and README.md)",
            )

        for token in (
            "install-vorpal",
            "learned",
            "semantic-f16",
            "VORPAL_SCOPE_POLICY",
            "outsideScopeByDir",
            "mentions: true",
            "--format lean",
            "`rg`",
            "`git`",
            "fallback",
        ):
            self.assertIn(token, vorpal_skill, f"skills/vorpal/SKILL.md missing {token!r}")

        stale_margin_field = "outside" + "ByDir"
        for p in (
            list((ROOT / "skills").rglob("*.md"))
            + list((ROOT / "agents").glob("*.md"))
            + list((ROOT / "evals").rglob("*.md"))
            + [ROOT / "README.md"]
        ):
            self.assertNotIn(
                stale_margin_field,
                p.read_text(),
                f"{p.relative_to(ROOT)} uses stale field name {stale_margin_field} (must be outsideScopeByDir)",
            )

        setup_skill = (ROOT / "skills/setup/SKILL.md").read_text()
        for token in (
            "install-vorpal",
            "configure-mcp",
            "learned",
            "semantic-f16",
            "--projects",
            "claude",
            "codex",
            "cursor",
            "antigravity",
            "gemini",
            "devin",
            "pi",
        ):
            self.assertIn(token, setup_skill, f"skills/setup/SKILL.md missing {token!r}")

        for vpath in (
            "skills/blast-radius/SKILL.md",
            "skills/review/SKILL.md",
            "skills/adversarial-review/SKILL.md",
            "skills/risk-modeling/SKILL.md",
            "skills/how-it-works/SKILL.md",
            "skills/rtfm/SKILL.md",
            "skills/analyze-environment/SKILL.md",
            "skills/bugbash/SKILL.md",
            "skills/find-it/SKILL.md",
            "skills/yagni/SKILL.md",
            "skills/make-it-stick/SKILL.md",
            "skills/dagify/SKILL.md",
            "skills/rearchitect/SKILL.md",
            "skills/modularize/SKILL.md",
            "skills/unland/SKILL.md",
            "skills/cross-repo/SKILL.md",
            "skills/lead/SKILL.md",
            "agents/lead.md",
        ):
            self.assertIn("**vorpal**", (ROOT / vpath).read_text(), f"{vpath} missing **vorpal** reference")


if __name__ == "__main__":
    unittest.main()
