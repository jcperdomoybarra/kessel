"""Validate the multi-harness bundles (Antigravity plugin, portable skill, docs) against the MCP contract."""

import json
import re
import unittest
from pathlib import Path

from kessel.adapters.mcp.server import TOOL_DEFINITIONS

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "kessel" / "adapters" / "antigravity"
ALLOWED_PLUGIN_KEYS = {"name", "displayName", "version", "description", "logo", "suggestedPrompts",
                       "author", "homepage", "repository", "disabled"}


def _frontmatter(text: str) -> dict[str, str]:
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, "missing YAML frontmatter"
    fields: dict[str, str] = {}
    key = None
    for line in match.group(1).splitlines():
        top = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if top:
            key = top.group(1)
            fields[key] = top.group(2).strip()
        elif key and line.startswith(" "):
            fields[key] = (fields[key] + " " + line.strip()).strip()
    return fields


class PluginManifestTests(unittest.TestCase):
    def setUp(self):
        self.plugin = json.loads((BUNDLE / "plugin.json").read_text(encoding="utf-8"))

    def test_identity(self):
        self.assertEqual(self.plugin["name"], "kessel")
        self.assertTrue(self.plugin["description"].strip())

    def test_only_allowed_keys(self):
        self.assertLessEqual(set(self.plugin), ALLOWED_PLUGIN_KEYS)

    def test_suggested_prompts(self):
        prompts = self.plugin["suggestedPrompts"]
        self.assertIsInstance(prompts, list)
        self.assertTrue(1 <= len(prompts) <= 3)
        self.assertTrue(all(isinstance(p, str) and p.strip() for p in prompts))


class McpConfigTests(unittest.TestCase):
    def test_server_entry(self):
        cfg = json.loads((BUNDLE / "mcp_config.json").read_text(encoding="utf-8"))
        server = cfg["mcpServers"]["kessel"]
        self.assertIsInstance(server["command"], str)
        self.assertIsInstance(server["args"], list)
        self.assertIn("serve-mcp", server["args"])


class SkillTests(unittest.TestCase):
    def setUp(self):
        self.text = (BUNDLE / "skills" / "kessel" / "SKILL.md").read_text(encoding="utf-8")

    def test_frontmatter(self):
        meta = _frontmatter(self.text)
        self.assertEqual(meta["name"], "kessel")
        self.assertTrue(meta["description"].strip(">- "))

    def test_mentions_every_mcp_tool(self):
        for tool in TOOL_DEFINITIONS:
            self.assertIn(tool["name"], self.text)

    def test_mentions_cli_commands(self):
        for cmd in ("kessel doctor", "kessel inspect", "kessel press", "kessel fill"):
            self.assertIn(cmd, self.text)

    def test_mentions_safety_rules(self):
        for term in ("confirmation_required", "delivery_mode", "stale_element"):
            self.assertIn(term, self.text)


class DocsAndPackagingTests(unittest.TestCase):
    def test_harnesses_doc(self):
        text = (ROOT / "docs" / "HARNESSES.md").read_text(encoding="utf-8")
        for name in ("Antigravity", "Claude Code", "Codex CLI", "OpenCode", "Claude Desktop", "Hermes",
                     "serve-mcp"):
            self.assertIn(name, text)
        self.assertIn("Overview", text)
        self.assertNotRegex(text, r"[áéíóúñ¿¡]")

    def test_package_data(self):
        self.assertIn("kessel.adapters.antigravity", (ROOT / "pyproject.toml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
