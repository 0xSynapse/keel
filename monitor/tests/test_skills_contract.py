"""Contract and CLI tests for bundled Keel Agent Skills."""

from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import re
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
_REPO_ROOT = _MONITOR_DIR.parent
_SKILLS_DIR = _REPO_ROOT / "skills"
_MARKETPLACE_PATH = _REPO_ROOT / ".claude-plugin" / "marketplace.json"

if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))

import cli  # noqa: E402

EXPECTED_SKILLS = {
    "keel-research",
    "keel-ic-debate",
    "keel-portfolio",
    "keel-daily-monitor",
    "keel-setup",
}


def _collect_parser_spec(parser: argparse.ArgumentParser) -> dict[tuple[str, ...], set[str]]:
    """Map each CLI command tuple (e.g. ('eval', 'run')) to its valid --long flags."""
    specs: dict[tuple[str, ...], set[str]] = {}

    def walk(p: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
        subs = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            flags = {
                opt
                for act in p._actions
                for opt in act.option_strings
                if opt.startswith("--")
            }
            specs[prefix] = flags
            return
        for sub in subs:
            for name, child in sub.choices.items():
                walk(child, prefix + (name,))

    walk(parser, ())
    return specs


def _iter_skill_command_tokens(skill_md: pathlib.Path) -> list[list[str]]:
    text = skill_md.read_text(encoding="utf-8")
    candidates: list[str] = []

    for block in re.findall(r"```(?:bash|sh|shell)?\n(.*?)```", text, flags=re.DOTALL):
        for raw_line in block.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if line.startswith("keel "):
                candidates.append(line)

    for snippet in re.findall(r"`(keel [^`\n]+)`", text):
        cleaned = snippet.strip()
        if cleaned.startswith("keel "):
            candidates.append(cleaned)

    tokenized: list[list[str]] = []
    for cmd in candidates:
        # Split multi-action shorthand like `keel db init|migrate|status` into the first token
        normalized = cmd.replace("...", " ")
        try:
            parts = shlex.split(normalized)
        except ValueError:
            parts = normalized.split()
        if len(parts) >= 2 and parts[0] == "keel":
            tokenized.append(parts[1:])
    return tokenized


class TestSkillsContract(unittest.TestCase):
    def test_all_five_skills_have_valid_frontmatter_and_line_budget(self) -> None:
        found = {p.name for p in _SKILLS_DIR.iterdir() if p.is_dir()}
        self.assertEqual(found, EXPECTED_SKILLS)

        for name in sorted(EXPECTED_SKILLS):
            sdir = _SKILLS_DIR / name
            smd = sdir / "SKILL.md"
            self.assertTrue(smd.is_file(), f"Missing {smd}")
            text = smd.read_text(encoding="utf-8")
            lines = text.splitlines()
            self.assertLessEqual(len(lines), 200, f"{name}/SKILL.md exceeds 200 lines ({len(lines)})")

            meta = cli._parse_skill_frontmatter(smd)
            self.assertEqual(meta.get("name"), name)
            desc = meta.get("description") or ""
            self.assertGreater(len(desc), 20)
            self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in desc), f"{name} description should include ZH triggers")

            for ref_match in re.findall(r"\((references/[^)]+\.md)\)", text):
                self.assertTrue((sdir / ref_match).is_file(), f"Missing reference {sdir / ref_match}")

    def test_claude_marketplace_manifest_matches_skills(self) -> None:
        self.assertTrue(_MARKETPLACE_PATH.is_file())
        data = json.loads(_MARKETPLACE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(data.get("name"), "keel")
        plugins = data.get("plugins") or []
        self.assertTrue(plugins)
        declared = set()
        for rel in plugins[0].get("skills") or []:
            p = (_REPO_ROOT / rel).resolve()
            self.assertTrue((p / "SKILL.md").is_file(), f"Declared plugin skill missing: {rel}")
            declared.add(p.name)
        self.assertEqual(declared, EXPECTED_SKILLS)

    def test_every_keel_cli_command_in_skills_exists_in_parser(self) -> None:
        parser_specs = _collect_parser_spec(cli.build_parser())
        top_cmds = {path[0] for path in parser_specs}
        nested_actions: dict[str, set[str]] = {}
        for path in parser_specs:
            if len(path) == 2:
                nested_actions.setdefault(path[0], set()).add(path[1])

        checked_count = 0
        for name in sorted(EXPECTED_SKILLS):
            smd = _SKILLS_DIR / name / "SKILL.md"
            for tokens in _iter_skill_command_tokens(smd):
                cmd = tokens[0]
                if cmd in ("--version", "-V", "--help", "-h"):
                    continue
                self.assertIn(cmd, top_cmds, f"Unknown command `keel {cmd}` in {smd.name}")

                cmd_path: tuple[str, ...]
                rest: list[str]
                if cmd in nested_actions:
                    if len(tokens) == 1:
                        checked_count += 1
                        continue
                    raw_act = tokens[1].split("|")[0]
                    self.assertIn(
                        raw_act,
                        nested_actions[cmd],
                        f"Unknown action `keel {cmd} {raw_act}` in {name}/SKILL.md",
                    )
                    cmd_path = (cmd, raw_act)
                    rest = tokens[2:]
                else:
                    cmd_path = (cmd,)
                    rest = tokens[1:]

                valid_flags = parser_specs[cmd_path]
                for tok in rest:
                    if tok.startswith("--") and tok != "--":
                        flag = tok.split("=", 1)[0]
                        self.assertIn(
                            flag,
                            valid_flags,
                            f"Unknown flag `{flag}` for `keel {' '.join(cmd_path)}` in {name}/SKILL.md",
                        )
                checked_count += 1

        self.assertGreaterEqual(checked_count, 25)

    def test_keel_skills_cli_path_list_and_install(self) -> None:
        path_buf = io.StringIO()
        with redirect_stdout(path_buf):
            self.assertEqual(cli.main(["skills", "path", "--json"]), 0)
        resolved = json.loads(path_buf.getvalue())["skills_dir"]
        self.assertEqual(pathlib.Path(resolved).resolve(), _SKILLS_DIR.resolve())

        list_buf = io.StringIO()
        with redirect_stdout(list_buf):
            self.assertEqual(cli.main(["skills", "list", "--json"]), 0)
        listed = json.loads(list_buf.getvalue())
        self.assertEqual({row["name"] for row in listed}, EXPECTED_SKILLS)

        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "agent_skills"

            # 1. Symlink install into custom dir
            inst1 = io.StringIO()
            with redirect_stdout(inst1):
                self.assertEqual(cli.main(["skills", "install", "--dir", str(dest), "--json"]), 0)
            payload1 = json.loads(inst1.getvalue())
            self.assertEqual(payload1["mode"], "symlink")
            self.assertEqual(len(payload1["skills"]), 5)
            for sname in EXPECTED_SKILLS:
                self.assertTrue((dest / sname).is_symlink())
                self.assertTrue((dest / sname / "SKILL.md").is_file())

            # 2. Idempotent re-run reports unchanged
            inst2 = io.StringIO()
            with redirect_stdout(inst2):
                self.assertEqual(cli.main(["skills", "install", "--dir", str(dest), "--json"]), 0)
            statuses2 = {r["name"]: r["status"] for r in json.loads(inst2.getvalue())["skills"]}
            self.assertTrue(all(st == "unchanged" for st in statuses2.values()))

            # 3. Copy mode refuses overwrite without --force, succeeds with --force
            copy_dir = pathlib.Path(tmp) / "copied_skills"
            inst3 = io.StringIO()
            with redirect_stdout(inst3):
                self.assertEqual(
                    cli.main(
                        [
                            "skills",
                            "install",
                            "--dir",
                            str(copy_dir),
                            "--copy",
                            "--skill",
                            "keel-research",
                            "--skill",
                            "keel-portfolio",
                            "--json",
                        ]
                    ),
                    0,
                )
            p3 = json.loads(inst3.getvalue())
            self.assertEqual({r["name"] for r in p3["skills"]}, {"keel-research", "keel-portfolio"})
            self.assertFalse((copy_dir / "keel-research").is_symlink())
            self.assertTrue((copy_dir / "keel-research" / "SKILL.md").is_file())

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                self.assertEqual(
                    cli.main(
                        [
                            "skills",
                            "install",
                            "--dir",
                            str(copy_dir),
                            "--copy",
                            "--skill",
                            "keel-research",
                        ]
                    ),
                    2,
                )
            self.assertIn("--force", err_buf.getvalue())

            inst4 = io.StringIO()
            with redirect_stdout(inst4):
                self.assertEqual(
                    cli.main(
                        [
                            "skills",
                            "install",
                            "--dir",
                            str(copy_dir),
                            "--copy",
                            "--force",
                            "--skill",
                            "keel-research",
                            "--json",
                        ]
                    ),
                    0,
                )
            self.assertEqual(json.loads(inst4.getvalue())["skills"][0]["status"], "copied")

            # 4. KEEL_SHARE_DIR resolution (Homebrew pkgshare layout)
            share_root = pathlib.Path(tmp) / "share_keel"
            (share_root / "skills" / "keel-demo").mkdir(parents=True)
            (share_root / "skills" / "keel-demo" / "SKILL.md").write_text(
                "---\nname: keel-demo\ndescription: Demo\n---\n\n# Demo\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"KEEL_SHARE_DIR": str(share_root)}, clear=False):
                sh_buf = io.StringIO()
                with redirect_stdout(sh_buf):
                    self.assertEqual(cli.main(["skills", "path", "--json"]), 0)
                self.assertEqual(
                    pathlib.Path(json.loads(sh_buf.getvalue())["skills_dir"]).resolve(),
                    (share_root / "skills").resolve(),
                )


if __name__ == "__main__":
    unittest.main()
