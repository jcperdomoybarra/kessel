"""``kessel setup``: harness wiring, safe writes, uninstall and the Omarchy dependency opt-in.

Everything runs in temporary directories with an injected environment and fake subprocesses; the real
``$HOME`` and the real package manager are never touched.
"""

import io
import json
import os
import sys
import tempfile
import tomllib
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from kessel.cli import main as cli_main
from kessel.cli import setup_cmd as sc


class Proc:
    def __init__(self, returncode=0):
        self.returncode = returncode


class Env:
    """A throwaway home with fake binaries and a fake ``omarchy-pkg-missing`` / ``omarchy pkg add``."""

    def __init__(self, test, *, binaries=(), installed=sc.BASE_PACKAGES, lang="en_US.UTF-8", tty=False, answer="n"):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.binaries = set(binaries)
        self.installed = set(installed)
        self.calls = []
        self.prompts = []
        self.out, self.err = io.StringIO(), io.StringIO()
        self.ctx = sc.Context(
            home=self.home, config_home=self.home / ".config",
            env={"HOME": str(self.home), "LANG": lang},
            which=lambda name: f"/usr/bin/{name}" if name in self.binaries else None,
            run=self._run, input_fn=self._input, is_tty=lambda: tty, out=self.out, err=self.err,
            platform="linux")
        self.answer = answer

    def _run(self, cmd, **_kw):
        self.calls.append(cmd)
        if cmd[0] == "omarchy-pkg-missing":
            return Proc(0 if cmd[1] not in self.installed else 1)  # 0 = missing
        return Proc(0)

    def _input(self, prompt):
        self.prompts.append(prompt)
        return self.answer

    def args(self, **kw):
        base = dict(harness=None, dry_run=False, uninstall=False, install_deps=False, ocr_lang=[])
        base.update(kw)
        return Namespace(**base)

    def run(self, **kw):
        return sc.run_setup(self.args(**kw), self.ctx)

    def tree(self):
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*") if p.is_file())

    def omarchy(self):
        self.binaries |= {"omarchy", "omarchy-pkg-missing"}


class Detection(unittest.TestCase):
    def test_detects_by_config_dir_or_binary(self):
        e = Env(self, binaries={"opencode"})
        (e.home / ".claude").mkdir()
        (e.home / ".codex").mkdir()
        self.assertEqual(sc.detect_harnesses(e.ctx), ["claude", "opencode", "codex"])

    def test_nothing_detected_changes_nothing(self):
        e = Env(self)
        self.assertEqual(e.run(), 0)
        self.assertEqual(e.tree(), [])
        self.assertIn("No supported harness", e.out.getvalue())

    def test_only_detected_harnesses_are_wired(self):
        e = Env(self)
        (e.home / ".claude").mkdir()
        e.run()
        self.assertTrue((e.home / ".claude.json").is_file())
        self.assertFalse((e.home / ".codex").exists())
        self.assertFalse((e.home / ".gemini").exists())

    def test_explicit_harness_is_repeatable_and_ignores_detection(self):
        e = Env(self)
        (e.home / ".claude").mkdir()
        e.run(harness=["codex", "hermes", "codex"])
        self.assertTrue((e.home / ".codex" / "config.toml").is_file())
        self.assertTrue((e.home / ".hermes" / "config.yaml").is_file())
        self.assertFalse((e.home / ".claude.json").exists())

    def test_cli_rejects_unknown_harness(self):
        with self.assertRaises(cli_main.UsageError):
            cli_main.build_parser().parse_args(["setup", "--harness", "vim"])

    def test_cli_wires_setup_subcommand(self):
        args = cli_main.build_parser().parse_args(["setup", "--harness", "claude", "--ocr-lang", "spa", "--dry-run"])
        self.assertEqual((args.command, args.harness, args.ocr_lang, args.dry_run), ("setup", ["claude"], ["spa"], True))


class McpMerge(unittest.TestCase):
    def test_claude_preserves_existing_keys_and_servers(self):
        e = Env(self)
        cfg = e.home / ".claude.json"
        cfg.write_text(json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "x"}}}))
        e.run(harness=["claude"])
        data = json.loads(cfg.read_text())
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["mcpServers"]["other"], {"command": "x"})
        self.assertEqual(data["mcpServers"]["kessel"]["command"], "kessel")
        self.assertEqual(data["mcpServers"]["kessel"]["args"], ["serve-mcp", "--tools", "kessel_run,kessel_windows,kessel_media,kessel_doctor"])

    def test_opencode_shape(self):
        e = Env(self)
        cfg = e.home / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"model": "m", "mcp": {"a": {"type": "remote"}}}))
        e.run(harness=["opencode"])
        data = json.loads(cfg.read_text())
        self.assertEqual(data["model"], "m")
        self.assertIn("a", data["mcp"])
        self.assertEqual(data["mcp"]["kessel"], {"type": "local", "command": ["kessel", "serve-mcp", "--tools", "kessel_run,kessel_windows,kessel_media,kessel_doctor"], "enabled": True})

    def test_new_opencode_config_gets_schema(self):
        e = Env(self)
        e.run(harness=["opencode"])
        data = json.loads((e.home / ".config" / "opencode" / "opencode.json").read_text())
        self.assertIn("$schema", data)

    def test_antigravity_shape(self):
        e = Env(self)
        e.run(harness=["antigravity"])
        data = json.loads((e.home / ".gemini" / "config" / "mcp_config.json").read_text())
        self.assertEqual(data, {"mcpServers": {"kessel": {"command": "kessel", "args": ["serve-mcp", "--tools", "kessel_run,kessel_windows,kessel_media,kessel_doctor"]}}})

    def test_codex_toml_block_keeps_user_config_and_parses(self):
        e = Env(self)
        cfg = e.home / ".codex" / "config.toml"
        cfg.parent.mkdir()
        original = 'model = "gpt"\n\n[mcp_servers.other]\ncommand = "y"\n# my comment\n'
        cfg.write_text(original)
        e.run(harness=["codex"])
        text = cfg.read_text()
        self.assertTrue(text.startswith(original))
        data = tomllib.loads(text)
        self.assertEqual(data["model"], "gpt")
        self.assertEqual(data["mcp_servers"]["other"], {"command": "y"})
        self.assertEqual(data["mcp_servers"]["kessel"], {"command": "kessel", "args": ["serve-mcp", "--tools", "kessel_run,kessel_windows,kessel_media,kessel_doctor"]})

    def test_codex_hand_written_kessel_table_is_respected(self):
        e = Env(self)
        cfg = e.home / ".codex" / "config.toml"
        cfg.parent.mkdir()
        cfg.write_text('[mcp_servers.kessel]\ncommand = "/opt/kessel"\n')
        e.run(harness=["codex"])
        self.assertEqual(cfg.read_text(), '[mcp_servers.kessel]\ncommand = "/opt/kessel"\n')
        self.assertEqual(tomllib.loads(cfg.read_text())["mcp_servers"]["kessel"]["command"], "/opt/kessel")

    def test_hermes_appends_section_when_missing(self):
        e = Env(self)
        cfg = e.home / ".hermes" / "config.yaml"
        cfg.parent.mkdir()
        cfg.write_text("model: x\n")
        e.run(harness=["hermes"])
        text = cfg.read_text()
        self.assertTrue(text.startswith("model: x\n"))
        self.assertIn("mcp_servers:\n", text)
        self.assertIn('  kessel:\n    command: kessel\n    args: ["serve-mcp", "--tools", '
                      '"kessel_run,kessel_windows,kessel_media,kessel_doctor"]\n', text)

    def test_hermes_inserts_into_existing_section(self):
        e = Env(self)
        cfg = e.home / ".hermes" / "config.yaml"
        cfg.parent.mkdir()
        cfg.write_text("mcp_servers:\n  other:\n    command: y\nmodel: x\n")
        e.run(harness=["hermes"])
        text = cfg.read_text()
        self.assertEqual(text.count("mcp_servers:"), 1)
        self.assertIn("  other:\n    command: y\n", text)
        self.assertTrue(text.endswith("model: x\n"))
        self.assertLess(text.index("mcp_servers:"), text.index("kessel:"))
        self.assertLess(text.index("kessel:"), text.index("model: x"))

    def test_hermes_inline_section_is_refused_untouched(self):
        e = Env(self)
        cfg = e.home / ".hermes" / "config.yaml"
        cfg.parent.mkdir()
        cfg.write_text("mcp_servers: {}\n")
        self.assertEqual(e.run(harness=["hermes"]), 1)
        self.assertEqual(cfg.read_text(), "mcp_servers: {}\n")
        self.assertFalse((cfg.parent / "config.yaml.kessel.bak").exists())

    def test_invalid_json_is_never_clobbered(self):
        e = Env(self)
        cfg = e.home / ".claude.json"
        cfg.write_text("{not json")
        self.assertEqual(e.run(harness=["claude"]), 1)
        self.assertEqual(cfg.read_text(), "{not json")
        self.assertIn("not valid JSON", e.err.getvalue())

    def test_invalid_toml_is_never_clobbered(self):
        e = Env(self)
        cfg = e.home / ".codex" / "config.toml"
        cfg.parent.mkdir()
        cfg.write_text("[broken")
        self.assertEqual(e.run(harness=["codex"]), 1)
        self.assertEqual(cfg.read_text(), "[broken")

    def test_jsonc_opencode_config_is_not_shadowed(self):
        e = Env(self)
        d = e.home / ".config" / "opencode"
        d.mkdir(parents=True)
        (d / "opencode.jsonc").write_text("{ // hi\n}")
        self.assertEqual(e.run(harness=["opencode"]), 1)
        self.assertFalse((d / "opencode.json").exists())

    def test_idempotent_second_run_changes_nothing_and_makes_no_backup(self):
        e = Env(self)
        e.run(harness=["claude", "codex", "hermes", "opencode", "antigravity"])
        before = {p: (e.home / p).read_bytes() for p in e.tree()}
        self.assertEqual(e.run(harness=["claude", "codex", "hermes", "opencode", "antigravity"]), 0)
        self.assertEqual({p: (e.home / p).read_bytes() for p in e.tree()}, before)
        self.assertFalse([p for p in e.tree() if ".kessel.bak" in p])

    def test_skill_is_the_canonical_file(self):
        e = Env(self)
        e.run(harness=["claude"])
        self.assertEqual((e.home / ".claude" / "skills" / "kessel" / "SKILL.md").read_bytes(), sc.SKILL_SOURCE.read_bytes())
        self.assertTrue(sc.SKILL_SOURCE.is_file())

    def test_symlinked_skill_dir_is_left_alone(self):
        e = Env(self)
        target = e.home / "checkout"
        target.mkdir()
        (target / "SKILL.md").write_text("mine")
        skills = e.home / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "kessel").symlink_to(target)
        e.run(harness=["claude"])
        e.run(harness=["claude"], uninstall=True)
        self.assertEqual((target / "SKILL.md").read_text(), "mine")

    def test_foreign_skill_is_not_overwritten(self):
        e = Env(self)
        dest = e.home / ".claude" / "skills" / "kessel" / "SKILL.md"
        dest.parent.mkdir(parents=True)
        dest.write_text("---\nname: something-else\n---\n")
        self.assertEqual(e.run(harness=["claude"]), 1)
        self.assertEqual(dest.read_text(), "---\nname: something-else\n---\n")


class SafeWrites(unittest.TestCase):
    def test_backup_made_before_modifying_existing_config(self):
        e = Env(self)
        cfg = e.home / ".claude.json"
        cfg.write_text('{"keep": 1}')
        e.run(harness=["claude"])
        bak = e.home / ".claude.json.kessel.bak"
        self.assertEqual(bak.read_text(), '{"keep": 1}')
        self.assertIn("backup:", e.out.getvalue())

    def test_existing_backup_is_never_overwritten(self):
        e = Env(self)
        cfg = e.home / ".claude.json"
        cfg.write_text('{"v": 2}')
        (e.home / ".claude.json.kessel.bak").write_text("ORIGINAL")
        e.run(harness=["claude"])
        self.assertEqual((e.home / ".claude.json.kessel.bak").read_text(), "ORIGINAL")
        stamped = [p for p in e.tree() if p.startswith(".claude.json.kessel.bak.")]
        self.assertEqual(len(stamped), 1)
        self.assertEqual((e.home / stamped[0]).read_text(), '{"v": 2}')

    def test_no_backup_for_a_new_file(self):
        e = Env(self)
        e.run(harness=["claude"])
        self.assertFalse([p for p in e.tree() if ".kessel.bak" in p])

    def test_write_is_atomic_temp_in_same_dir_then_replace(self):
        e = Env(self)
        target = e.home / "d" / "f.json"
        seen = {}
        real_replace = os.replace

        def spy(src, dst):
            seen["src"], seen["dst"] = Path(src), Path(dst)
            self.assertTrue(Path(src).exists())
            return real_replace(src, dst)

        with mock.patch("kessel.cli.setup_cmd.os.replace", spy):
            sc.atomic_write(target, b"x")
        self.assertEqual(seen["src"].parent, target.parent)
        self.assertEqual(seen["dst"], target)
        self.assertEqual(target.read_bytes(), b"x")
        self.assertEqual(os.listdir(target.parent), ["f.json"])

    def test_failed_write_keeps_original_and_leaves_no_temp(self):
        e = Env(self)
        target = e.home / "f.json"
        target.write_text("old")
        with mock.patch("kessel.cli.setup_cmd.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                sc.atomic_write(target, b"new")
        self.assertEqual(target.read_text(), "old")
        self.assertEqual(os.listdir(e.home), ["f.json"])

    def test_existing_mode_is_kept_and_symlink_written_through(self):
        e = Env(self)
        real = e.home / "dotfiles" / "claude.json"
        real.parent.mkdir()
        real.write_text("{}")
        real.chmod(0o640)
        (e.home / ".claude.json").symlink_to(real)
        e.run(harness=["claude"])
        self.assertTrue((e.home / ".claude.json").is_symlink())
        self.assertIn("kessel", json.loads(real.read_text())["mcpServers"])
        if os.name != "nt":
            self.assertEqual(real.stat().st_mode & 0o777, 0o640)

    @unittest.skipIf(sys.platform == "win32", "Linux-only: POSIX file permission bits")
    def test_new_config_is_private(self):
        e = Env(self)
        e.run(harness=["claude"])
        self.assertEqual((e.home / ".claude.json").stat().st_mode & 0o777, 0o600)


class DryRun(unittest.TestCase):
    def test_dry_run_prints_plan_and_touches_nothing(self):
        e = Env(self)
        (e.home / ".claude").mkdir()
        (e.home / ".claude.json").write_text('{"a": 1}')
        before = e.tree()
        self.assertEqual(e.run(dry_run=True), 0)
        self.assertEqual(e.tree(), before)
        self.assertEqual((e.home / ".claude.json").read_text(), '{"a": 1}')
        out = e.out.getvalue()
        self.assertIn("[dry-run] claude: update the Kessel MCP entry", out)
        self.assertIn(str(e.home / ".claude" / "skills" / "kessel" / "SKILL.md"), out)
        self.assertIn("nothing was changed", out)

    def test_dry_run_uninstall_touches_nothing(self):
        e = Env(self)
        e.run(harness=["claude"])
        before = {p: (e.home / p).read_bytes() for p in e.tree()}
        e.run(harness=["claude"], uninstall=True, dry_run=True)
        self.assertEqual({p: (e.home / p).read_bytes() for p in e.tree()}, before)
        self.assertIn("[dry-run] claude: remove the Kessel MCP entry", e.out.getvalue())

    def test_dry_run_never_installs_packages_even_with_flag(self):
        e = Env(self, installed=(), tty=True, answer="y")
        e.omarchy()
        e.run(dry_run=True, install_deps=True)
        self.assertFalse([c for c in e.calls if c[0] == "omarchy"])
        self.assertEqual(e.prompts, [])
        self.assertIn("Omarchy packages missing", e.out.getvalue())


class Uninstall(unittest.TestCase):
    HARNESSES = ["claude", "opencode", "codex", "antigravity", "hermes"]

    def test_roundtrip_restores_user_content(self):
        e = Env(self)
        (e.home / ".claude.json").write_text(json.dumps({"x": 1, "mcpServers": {"o": {"command": "c"}}}))
        (e.home / ".codex").mkdir()
        (e.home / ".codex" / "config.toml").write_text('model = "m"\n')
        (e.home / ".hermes").mkdir()
        (e.home / ".hermes" / "config.yaml").write_text("mcp_servers:\n  o:\n    command: c\n")
        e.run(harness=self.HARNESSES)
        self.assertEqual(e.run(harness=self.HARNESSES, uninstall=True), 0)
        self.assertEqual(json.loads((e.home / ".claude.json").read_text()), {"x": 1, "mcpServers": {"o": {"command": "c"}}})
        self.assertEqual((e.home / ".codex" / "config.toml").read_text(), 'model = "m"\n')
        self.assertEqual((e.home / ".hermes" / "config.yaml").read_text(), "mcp_servers:\n  o:\n    command: c\n")
        self.assertFalse(list(e.home.rglob("SKILL.md")))
        # only the backup of the removed skill stays behind
        self.assertEqual(os.listdir(e.home / ".claude" / "skills" / "kessel"), ["SKILL.md.kessel.bak"])

    def test_uninstall_makes_a_backup_before_editing(self):
        e = Env(self)
        e.run(harness=["claude"])
        with_kessel = (e.home / ".claude.json").read_text()
        e.run(harness=["claude"], uninstall=True)
        bak = [p for p in e.tree() if ".claude.json.kessel.bak" in p]
        self.assertTrue(bak)
        self.assertIn(with_kessel, [(e.home / p).read_text() for p in bak])

    def test_uninstall_when_nothing_installed_is_a_noop(self):
        e = Env(self)
        (e.home / ".claude.json").write_text('{"a": 1}')
        self.assertEqual(e.run(harness=["claude"], uninstall=True), 0)
        self.assertEqual(e.tree(), [".claude.json"])

    def test_uninstall_keeps_hand_written_entries_and_user_skill_files(self):
        e = Env(self)
        cfg = e.home / ".codex" / "config.toml"
        cfg.parent.mkdir()
        cfg.write_text('[mcp_servers.kessel]\ncommand = "/mine"\n')
        e.run(harness=["codex", "claude"])
        extra = e.home / ".claude" / "skills" / "kessel" / "notes.md"
        extra.write_text("keep me")
        e.run(harness=["codex", "claude"], uninstall=True)
        self.assertEqual(cfg.read_text(), '[mcp_servers.kessel]\ncommand = "/mine"\n')
        self.assertEqual(extra.read_text(), "keep me")
        self.assertFalse((extra.parent / "SKILL.md").exists())

    def test_uninstall_does_not_touch_packages(self):
        e = Env(self, installed=())
        e.omarchy()
        e.run(harness=["claude"], uninstall=True, install_deps=True)
        self.assertEqual(e.calls, [])


class OcrLanguage(unittest.TestCase):
    def test_lang_mapping(self):
        cases = {"es_ES.UTF-8": "spa", "fr_FR.UTF-8": "fra", "de_DE": "deu", "pt_BR.UTF-8": "por", "it_IT": "ita",
                 "nl_NL": "nld", "pl_PL": "pol", "ru_RU": "rus", "ja_JP.UTF-8": "jpn", "ko_KR": "kor",
                 "zh_CN.UTF-8": "chi_sim", "zh_TW.UTF-8": "chi_tra", "sv_SE": "swe", "da_DK": "dan", "fi_FI": "fin",
                 "nb_NO": "nor", "no_NO": "nor", "cs_CZ": "ces", "tr_TR": "tur", "uk_UA": "ukr", "ca_ES": "cat",
                 "gl_ES": "glg", "eu_ES": "eus", "es": "spa"}
        for lang, iso3 in cases.items():
            self.assertEqual(sc.detect_ocr_lang({"LANG": lang}), iso3, lang)

    def test_english_c_and_unset_add_nothing(self):
        for lang in ("en_US.UTF-8", "C", "POSIX", "C.UTF-8", ""):
            self.assertIsNone(sc.detect_ocr_lang({"LANG": lang}), lang)
        self.assertIsNone(sc.detect_ocr_lang({}))

    def test_packages_keep_eng_base_and_add_detected_language(self):
        pkgs = sc.wanted_packages({"LANG": "es_ES.UTF-8"}, [])
        self.assertEqual(pkgs[:5], list(sc.BASE_PACKAGES))
        self.assertIn("tesseract-data-eng", pkgs)
        self.assertEqual(pkgs[5:], ["tesseract-data-spa"])

    def test_extra_langs_repeatable_deduped_in_order(self):
        pkgs = sc.wanted_packages({"LANG": "es_ES.UTF-8"}, ["deu", "spa", "chi_sim", "deu", "eng"])
        self.assertEqual(pkgs[5:], ["tesseract-data-spa", "tesseract-data-deu", "tesseract-data-chi_sim"])

    def test_ocr_lang_validation(self):
        for good in ("spa", "deu", "chi_sim", "chi_tra", "ab", "abcd_abcd"):
            self.assertTrue(sc.OCR_LANG_RE.fullmatch(good), good)
        for bad in ("", "a", "ABC", "spa ", "spa;rm", "../x", "chi-sim", "abcde", "spa_ab", "spa_abcde", "$(x)", "spa\n"):
            self.assertFalse(sc.OCR_LANG_RE.fullmatch(bad), repr(bad))

    def test_invalid_ocr_lang_aborts_before_any_change(self):
        e = Env(self)
        e.omarchy()
        (e.home / ".claude").mkdir()
        self.assertEqual(e.run(ocr_lang=["spa", "x;reboot"]), 1)
        self.assertEqual(e.tree(), [])
        self.assertEqual(e.calls, [])
        self.assertIn("invalid --ocr-lang", e.err.getvalue())


class OmarchyDeps(unittest.TestCase):
    def test_not_omarchy_skips_everything(self):
        e = Env(self, installed=())
        e.binaries = {"omarchy"}  # pkg-missing absent
        e.run()
        self.assertEqual(e.calls, [])
        self.assertNotIn("Omarchy", e.out.getvalue())

    def test_all_present_runs_no_install(self):
        e = Env(self)
        e.omarchy()
        e.run()
        self.assertFalse([c for c in e.calls if c[0] == "omarchy"])
        self.assertTrue(all(c[0] == "omarchy-pkg-missing" for c in e.calls))

    def test_checks_each_package_and_reports_only_missing(self):
        e = Env(self, installed=set(sc.BASE_PACKAGES) - {"tesseract", "python-numpy"}, lang="es_ES.UTF-8")
        e.omarchy()
        e.run()
        self.assertEqual([c[1] for c in e.calls], list(sc.BASE_PACKAGES) + ["tesseract-data-spa"])
        self.assertIn("python-numpy tesseract tesseract-data-spa", e.out.getvalue())

    def test_never_installs_silently_without_tty(self):
        e = Env(self, installed=(), tty=False)
        e.omarchy()
        self.assertEqual(e.run(), 0)
        self.assertFalse([c for c in e.calls if c[0] == "omarchy"])
        self.assertEqual(e.prompts, [])
        self.assertIn("omarchy pkg add", e.out.getvalue())

    def test_tty_default_and_no_do_not_install(self):
        for answer in ("", "n", "N", "no", "maybe"):
            e = Env(self, installed=(), tty=True, answer=answer)
            e.omarchy()
            e.run()
            self.assertEqual(len(e.prompts), 1, answer)
            self.assertIn("[y/N]", e.prompts[0])
            self.assertFalse([c for c in e.calls if c[0] == "omarchy"], answer)

    def test_tty_yes_installs_only_missing(self):
        e = Env(self, installed={"python-gobject", "python-pillow"}, tty=True, answer="y")
        e.omarchy()
        self.assertEqual(e.run(), 0)
        self.assertIn(["omarchy", "pkg", "add", "python-numpy", "tesseract", "tesseract-data-eng"], e.calls)

    def test_eof_on_prompt_is_a_no(self):
        e = Env(self, installed=(), tty=True)
        e.omarchy()
        e.ctx.input_fn = mock.Mock(side_effect=EOFError)
        e.run()
        self.assertFalse([c for c in e.calls if c[0] == "omarchy"])

    def test_install_deps_flag_installs_without_prompt(self):
        e = Env(self, installed=(), tty=False, lang="de_DE.UTF-8")
        e.omarchy()
        self.assertEqual(e.run(install_deps=True, ocr_lang=["fra"]), 0)
        self.assertEqual(e.prompts, [])
        self.assertEqual(e.calls[-1], ["omarchy", "pkg", "add", *sc.BASE_PACKAGES, "tesseract-data-deu", "tesseract-data-fra"])

    def test_install_failure_is_reported(self):
        e = Env(self, installed=())
        e.omarchy()
        base = e._run
        e._run = lambda cmd, **kw: Proc(1) if cmd[0] == "omarchy" else base(cmd, **kw)
        e.ctx.run = e._run
        self.assertEqual(e.run(install_deps=True), 1)
        self.assertIn("failed", e.err.getvalue())

    def test_wiring_still_happens_when_packages_are_declined(self):
        e = Env(self, installed=(), tty=True, answer="n")
        e.omarchy()
        e.run(harness=["claude"])
        self.assertTrue((e.home / ".claude.json").is_file())


class OmarchyInstaller(unittest.TestCase):
    """The bar-widget installer shares the same guarantees."""

    def test_dry_run_uninstall_and_atomic_install(self):
        from kessel.adapters.omarchy import install as oi

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "plugin"
            with mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(oi.main(["--dry-run", "--target-dir", str(target)]), 0)
                self.assertFalse(target.exists())
                self.assertEqual(oi.main(["--target-dir", str(target)]), 0)
                self.assertTrue((target / "manifest.json").is_file())
                self.assertFalse([p for p in target.rglob(".*") if p.suffix == ".tmp"])
                (target / "mine.txt").write_text("keep")
                self.assertEqual(oi.main(["--uninstall", "--dry-run", "--target-dir", str(target)]), 0)
                self.assertTrue((target / "manifest.json").exists())
                self.assertEqual(oi.main(["--uninstall", "--target-dir", str(target)]), 0)
            self.assertFalse((target / "manifest.json").exists())
            self.assertEqual((target / "mine.txt").read_text(), "keep")


if __name__ == "__main__":
    unittest.main()


class HermesSchemaCache(unittest.TestCase):
    def _env(self):
        e = Env(self)
        cache = e.home / ".hermes" / "cache" / "mcp_schema_cache.json"
        cache.parent.mkdir(parents=True)
        cache.write_text("{}")
        (e.home / ".hermes" / "config.yaml").write_text("model: x\n")
        return e, cache

    def test_wiring_hermes_deletes_stale_cache(self):
        e, cache = self._env()
        self.assertEqual(e.run(harness=["hermes"]), 0)
        self.assertFalse(cache.exists())
        self.assertFalse(any("mcp_schema_cache" in p for p in e.tree()))  # no .kessel.bak litter
        self.assertIn("stale MCP schema cache", e.out.getvalue())

    def test_uninstall_hermes_deletes_stale_cache(self):
        e, cache = self._env()
        e.run(harness=["hermes"])
        cache.write_text("{}")
        self.assertEqual(e.run(harness=["hermes"], uninstall=True), 0)
        self.assertFalse(cache.exists())

    def test_dry_run_reports_but_keeps_cache(self):
        e, cache = self._env()
        e.run(harness=["hermes"], dry_run=True)
        self.assertTrue(cache.exists())
        self.assertIn("[dry-run] hermes: remove the stale MCP schema cache", e.out.getvalue())

    def test_missing_cache_is_a_clean_noop(self):
        e, cache = self._env()
        cache.unlink()
        self.assertEqual(e.run(harness=["hermes"]), 0)
        self.assertNotIn("schema cache", e.out.getvalue())

    def test_other_harnesses_leave_hermes_cache_alone(self):
        e, cache = self._env()
        e.run(harness=["codex"])
        self.assertTrue(cache.exists())
