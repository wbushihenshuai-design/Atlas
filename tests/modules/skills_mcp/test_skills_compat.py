"""Wave 1 additive regression: spec §5.6 skill compatibility + G0 #13 gates.

Covers: SKILL.md compat frontmatter (R8), plugin.json / marketplace.json
three source formats (R8/R9, remote disabled), nested discovery (R7),
unsigned-install disabled-by-default + first-use confirmation, static
toolpack validation (R1/R2) and isolated .venv worker JSON in/out (R3/R4).
All fixtures are synthetic; no remote module is ever fetched or installed.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from services.skills import (
    ApprovalRequiredError, ManifestError, SQLiteSkillStore, SkillConflictError,
    SkillError, SkillManager, SkillSecurityError, discover_skills, find_plugin_manifest,
    parse_marketplace_json, parse_plugin_json, parse_skill_md, parse_skill_json,
    run_skill_worker, top_level_functions, validate_toolpack,
)
from tests.modules.skills_mcp.test_skills import GitFixture

USER = "usr_00000000-0000-4000-8000-000000000001"
SVC = "svc_00000000-0000-4000-8000-000000000001"


def write_skill(directory: Path, name: str, body: str = "# Fixture\n") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Nested fixture skill\n---\n{body}", encoding="utf-8")
    return directory


class FrontmatterCompatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def parse(self, text: str):
        path = self.base / "SKILL.md"
        path.write_text(text, encoding="utf-8")
        return parse_skill_md(path)

    def test_optional_compat_fields_are_parsed(self):
        manifest_obj = self.parse(
            "---\nname: compat.skill\nversion: 1.2.3\ndescription: Compat fixture\n"
            "license: MIT\ntags: [writing, demo-tag]\ntools_required: [file_tool, ns__remote-tool]\n"
            "permissions: [workspace:read]\n---\n# Body\n")
        self.assertEqual(manifest_obj.license, "MIT")
        self.assertEqual(manifest_obj.tags, ("writing", "demo-tag"))
        self.assertEqual(manifest_obj.tools_required, ("file_tool", "ns__remote-tool"))
        self.assertEqual(manifest_obj.as_dict()["license"], "MIT")
        self.assertEqual(manifest_obj.permissions, ("workspace:read",))

    def test_claude_style_frontmatter_without_version_defaults(self):
        # agentskills.io shape: name/description required, license optional,
        # no version field. Atlas stages it as 0.0.0 (documented default).
        manifest_obj = self.parse("---\nname: third.party\ndescription: Imported skill\nlicense: Apache-2.0\n---\n")
        self.assertEqual(manifest_obj.version, "0.0.0")
        self.assertEqual(manifest_obj.license, "Apache-2.0")
        self.assertEqual(manifest_obj.permissions, ())

    def test_bad_compat_shapes_fail_closed(self):
        bad_shapes = [
            "---\nname: x.y\ndescription: d\ntags: not-a-list\n---\n",
            "---\nname: x.y\ndescription: d\ntags: [dup, dup]\n---\n",
            "---\nname: x.y\ndescription: d\ntools_required: ['bad name!']\n---\n",
            "---\nname: x.y\ndescription: d\nlicense: ''\n---\n",
            "---\nname: x.y\ndescription: d\nunknown_field: 1\n---\n",
            "---\nname: x.y\ndescription: d\nversion: 1.0\n---\n",
        ]
        for text in bad_shapes:
            with self.assertRaises(ManifestError, msg=text):
                self.parse(text)


class PluginCompatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write_plugin(self, data: dict, *, claude_dir: bool = False) -> Path:
        target = self.base / (".claude-plugin" if claude_dir else "") / "plugin.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data), encoding="utf-8")
        return target

    def test_plugin_json_r8_fields_and_inert_paths(self):
        path = self.write_plugin({
            "name": "fixture-plugin", "description": "Plugin fixture", "version": "2.1.0",
            "author": {"name": "Fixture", "email": "fixture@example.invalid"},
            "category": "demo", "homepage": "https://example.invalid/plugin", "license": "MIT",
            "commands": ["commands/demo.md"], "mcpServers": "mcp.json",
        })
        manifest_obj = parse_plugin_json(path)
        self.assertEqual(manifest_obj.name, "fixture-plugin")
        self.assertEqual(manifest_obj.version, "2.1.0")
        self.assertEqual(manifest_obj.license, "MIT")
        self.assertEqual(manifest_obj.permissions, ())  # least privilege projection

    def test_plugin_json_location_preference(self):
        root_path = self.write_plugin({"name": "root.plugin", "description": "root"})
        self.assertEqual(find_plugin_manifest(self.base), root_path)
        root_path.unlink()
        claude_path = self.write_plugin({"name": "claude.plugin", "description": "claude"}, claude_dir=True)
        self.assertEqual(find_plugin_manifest(self.base), claude_path)
        self.assertIsNone(find_plugin_manifest(self.base / "missing"))

    def test_plugin_json_required_and_unknown_fields(self):
        with self.assertRaises(ManifestError):
            parse_plugin_json(self.write_plugin({"name": "no.description"}))
        with self.assertRaises(ManifestError):
            parse_plugin_json(self.write_plugin({"name": "x.y", "description": "d", "surprise": True}))
        with self.assertRaises(ManifestError):
            parse_plugin_json(self.write_plugin({"name": "x.y", "description": "d",
                                                 "homepage": "https://user:pass@example.invalid/"}))

    def test_marketplace_three_source_formats_remote_disabled(self):
        path = self.base / "marketplace.json"
        path.write_text(json.dumps({
            "name": "fixture-market", "owner": {"name": "Fixture"},
            "plugins": [
                {"name": "alpha", "source": "./plugins/alpha", "description": "local"},
                {"name": "beta", "source": {"source": "url", "url": "https://example.invalid/beta.git"}},
                {"name": "gamma", "source": {"source": "github", "repo": "owner/gamma"}},
                {"name": "delta", "source": {"source": "git", "url": "https://example.invalid/delta.git",
                                              "path": "plugins/delta", "ref": "v1.0.0", "sha": "a" * 40}},
            ],
        }), encoding="utf-8")
        market = parse_marketplace_json(path)
        self.assertEqual(market.name, "fixture-market")
        kinds = {plugin.name: plugin.source_kind for plugin in market.plugins}
        self.assertEqual(kinds, {"alpha": "local_subpath", "beta": "repo_url",
                                 "gamma": "repo_url", "delta": "git_subdir"})
        installable = {plugin.name: plugin.installable for plugin in market.plugins}
        self.assertEqual(installable, {"alpha": True, "beta": False, "gamma": False, "delta": False})
        delta = next(plugin for plugin in market.plugins if plugin.name == "delta")
        self.assertEqual(delta.ref, "v1.0.0")
        self.assertEqual(delta.sha, "a" * 40)

    def test_marketplace_invalid_sources_fail_closed(self):
        bad_sources = [
            "../escape",                                        # traversal
            "/absolute/path",                                   # absolute
            {"source": "git", "url": "https://example.invalid/x.git", "ref": "v1"},  # no sha lock
            {"source": "git", "url": "https://example.invalid/x.git", "sha": "zz"},  # bad sha
            {"source": "url", "url": "https://user:pass@example.invalid/x.git"},     # credentials
            {"source": "mystery"},                              # unknown kind
        ]
        for source in bad_sources:
            path = self.base / "marketplace.json"
            path.write_text(json.dumps({"name": "m", "plugins": [{"name": "p", "source": source}]}),
                            encoding="utf-8")
            with self.assertRaises(ManifestError, msg=str(source)):
                parse_marketplace_json(path)

    def test_marketplace_duplicate_plugin_names_rejected(self):
        path = self.base / "marketplace.json"
        path.write_text(json.dumps({"name": "m", "plugins": [
            {"name": "p", "source": "./a"}, {"name": "p", "source": "./b"}]}), encoding="utf-8")
        with self.assertRaises(ManifestError):
            parse_marketplace_json(path)


class NestedDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_plugin_layout_registers_nested_skills_with_namespace(self):
        repo = self.base / "fixture-plugin"
        (repo / ".claude-plugin").mkdir(parents=True)
        (repo / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "fixture-plugin", "description": "Plugin fixture"}), encoding="utf-8")
        write_skill(repo / "skills" / "alpha", "alpha")
        write_skill(repo / "skills" / "group" / "beta", "beta")
        # Excluded directories may even contain invalid manifests (R7).
        write_skill(repo / "skills" / "tests", "ignored")
        (repo / "skills" / "tests" / "SKILL.md").write_text("not frontmatter", encoding="utf-8")
        write_skill(repo / "examples", "ignored-too")
        (repo / "examples" / "SKILL.md").write_text("not frontmatter", encoding="utf-8")
        discovered = discover_skills(repo)
        self.assertEqual([item.qualified_name for item in discovered],
                         ["fixture-plugin/alpha", "fixture-plugin/beta"])
        self.assertEqual([item.manifest.name for item in discovered], ["alpha", "beta"])

    def test_bare_skills_dir_uses_root_name_as_namespace(self):
        repo = self.base / "bare-repo"
        write_skill(repo / "skills" / "alpha", "alpha")
        discovered = discover_skills(repo)
        self.assertEqual(discovered[0].qualified_name, "bare-repo/alpha")

    def test_empty_plugin_layout_fails_closed(self):
        repo = self.base / "empty-plugin"
        repo.mkdir()
        (repo / "plugin.json").write_text(json.dumps({"name": "empty.plugin", "description": "d"}),
                                          encoding="utf-8")
        with self.assertRaises(ManifestError):
            discover_skills(repo)

    def test_legacy_direct_children_keep_flat_names(self):
        repo = self.base / "legacy"
        write_skill(repo / "one", "one")
        write_skill(repo / "two", "two")
        discovered = discover_skills(repo)
        self.assertEqual([item.qualified_name for item in discovered], ["one", "two"])
        self.assertTrue(all(item.namespace is None for item in discovered))


class FirstConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.repo = GitFixture(self.base / "repo")
        self.repo.write("2.0.0")
        self.repo.commit("v2")
        self.store = SQLiteSkillStore(self.base / "skills-test.sqlite")
        self.manager = SkillManager(self.base / "installed", self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def audit_actions(self) -> list[str]:
        rows = self.store._db.execute("SELECT action FROM skill_audit ORDER BY id").fetchall()
        return [row["action"] for row in rows]

    def test_unsigned_install_is_disabled_until_user_confirms(self):
        installed = self.manager.install(self.repo.root, ref="v1")
        self.assertEqual(installed.status, "installed")
        self.assertFalse(installed.skill.enabled)  # G0 #13 default-disabled
        with self.assertRaises(ApprovalRequiredError):
            self.manager.confirm("fixture.writer", approver=SVC)  # no service self-confirm
        self.assertFalse(self.store.get_skill("fixture.writer").enabled)
        confirmed = self.manager.confirm("fixture.writer", approver=USER)
        self.assertTrue(confirmed.enabled)
        self.assertIn("first_confirmed", self.audit_actions())

    def test_confirm_revalidates_staged_bytes(self):
        installed = self.manager.install(self.repo.root, ref="v1")
        (Path(installed.version.path) / "templates" / "note.txt").write_text("tampered", encoding="utf-8")
        with self.assertRaises(SkillSecurityError):
            self.manager.confirm("fixture.writer", approver=USER)
        self.assertFalse(self.store.get_skill("fixture.writer").enabled)

    def test_upgrade_keeps_disabled_state_until_confirm(self):
        self.manager.install(self.repo.root, ref="v1")
        upgraded = self.manager.upgrade("fixture.writer", self.repo.root, ref="v2")
        self.assertEqual(upgraded.status, "upgraded")
        self.assertFalse(upgraded.skill.enabled)
        self.assertTrue(self.manager.confirm("fixture.writer", approver=USER).enabled)

    def test_confirm_unknown_skill_conflicts(self):
        with self.assertRaises(SkillConflictError):
            self.manager.confirm("never.installed", approver=USER)


class ToolpackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def pack(self, tools_py: str, skill_json: dict) -> Path:
        (self.base / "tools.py").write_text(tools_py, encoding="utf-8")
        (self.base / "skill.json").write_text(json.dumps(skill_json), encoding="utf-8")
        return self.base

    def test_valid_top_level_toolpack(self):
        base = self.pack(
            "def echo(message):\n    return {'text': message}\n\n"
            "def get_tools():\n    return [{'name': 'echo', 'function': echo, 'description': 'Echo'}]\n",
            {"tools": [{"name": "echo", "function": "echo", "description": "Echo"}]})
        declarations = validate_toolpack(base)
        self.assertEqual(declarations, [{"name": "echo", "function": "echo", "description": "Echo"}])
        self.assertIn("get_tools", top_level_functions(base / "tools.py"))

    def test_missing_function_field_is_rejected(self):
        with self.assertRaises(ManifestError):
            parse_skill_json({"tools": [{"name": "echo", "description": "no function key"}]})

    def test_class_based_exposure_is_rejected(self):
        base = self.pack(
            "class Tools:\n    def echo(self, message):\n        return {'text': message}\n"
            "    def get_tools(self):\n        return []\n",
            {"tools": [{"name": "echo", "function": "echo"}]})
        with self.assertRaises(ManifestError):
            validate_toolpack(base)

    def test_missing_get_tools_is_rejected(self):
        base = self.pack("def echo(message):\n    return {}\n",
                         {"tools": [{"name": "echo", "function": "echo"}]})
        with self.assertRaises(ManifestError):
            validate_toolpack(base)

    def test_nested_and_async_defs_are_not_top_level(self):
        base = self.pack(
            "def outer():\n    def echo(message):\n        return {}\n    return echo\n\n"
            "async def get_tools():\n    return []\n",
            {"tools": [{"name": "echo", "function": "echo"}]})
        with self.assertRaises(ManifestError):
            validate_toolpack(base)

    def test_syntax_error_and_duplicate_names_rejected(self):
        base = self.pack("def broken(:\n", {"tools": []})
        with self.assertRaises(ManifestError):
            validate_toolpack(base)
        with self.assertRaises(ManifestError):
            parse_skill_json({"tools": [{"name": "t", "function": "f"}, {"name": "t", "function": "g"}]})


class WorkerIsolationTests(unittest.TestCase):
    """R3/R4: .venv isolation + _worker.py JSON in/out, scrubbed environment."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.skill = Path(cls.temp.name) / "fixture-skill"
        cls.skill.mkdir()
        # --without-pip: no network, no package installation (wave discipline).
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(cls.skill / ".venv")],
                       check=True, capture_output=True, timeout=120)
        (cls.skill / "_worker.py").write_text(
            "import json, os, sys\n"
            "sys.stdout.reconfigure(encoding='utf-8')\n"
            "sys.stderr.reconfigure(encoding='utf-8')\n"
            "payload = json.loads(sys.argv[1])\n"
            "op = payload.get('op')\n"
            "if op == 'sleep':\n"
            "    import time; time.sleep(payload.get('seconds', 30))\n"
            "if op == 'badjson':\n"
            "    print('not json'); sys.exit(0)\n"
            "if op == 'fail':\n"
            "    sys.exit(3)\n"
            "print(json.dumps({'echo': payload, 'env_keys': sorted(os.environ)}, ensure_ascii=False))\n",
            encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_json_roundtrip_unicode_and_credential_free_env(self):
        secrets = {"DATABASE_URL": "postgres://synthetic", "OPENAI_API_KEY": "synthetic",
                   "ATLAS_DB_PASSWORD": "synthetic"}
        with patch.dict("os.environ", secrets):
            result = run_skill_worker(self.skill, {"message": "技能-✓"}, timeout_s=30)
        self.assertEqual(result["echo"], {"message": "技能-✓"})
        for name in secrets:
            self.assertNotIn(name, result["env_keys"])
        self.assertIn("PYTHONIOENCODING", result["env_keys"])

    def test_timeout_kills_worker_and_reports_unconfirmed(self):
        with self.assertRaises(SkillError) as caught:
            run_skill_worker(self.skill, {"op": "sleep", "seconds": 30}, timeout_s=0.5)
        self.assertEqual(caught.exception.code, "UPSTREAM_TIMEOUT")
        self.assertIn("unconfirmed", caught.exception.message)

    def test_non_json_stdout_is_rejected(self):
        with self.assertRaises(SkillError) as caught:
            run_skill_worker(self.skill, {"op": "badjson"}, timeout_s=30)
        self.assertEqual(caught.exception.code, "VALIDATION_FAILED")

    def test_nonzero_exit_is_rejected_without_stderr_echo(self):
        with self.assertRaises(SkillError) as caught:
            run_skill_worker(self.skill, {"op": "fail"}, timeout_s=30)
        self.assertEqual(caught.exception.code, "INTERNAL")

    def test_missing_venv_never_falls_back_to_global_python(self):
        other = Path(self.temp.name) / "no-venv"
        other.mkdir()
        (other / "_worker.py").write_text("print('{}')\n", encoding="utf-8")
        with self.assertRaises(SkillSecurityError):
            run_skill_worker(other, {}, timeout_s=5)

    def test_worker_path_traversal_is_rejected(self):
        with self.assertRaises(SkillSecurityError):
            run_skill_worker(self.skill, {}, worker_name="../evil.py", timeout_s=5)


if __name__ == "__main__":
    unittest.main()
