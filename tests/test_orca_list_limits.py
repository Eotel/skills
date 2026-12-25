from __future__ import annotations

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
LISTS = {("worktree", "list"), ("worktree", "ps"), ("terminal", "list")}


def cut_off_lists(source: str) -> list[int]:
    """Lines that ask Orca for a list without --limit, which returns only the first 200 rows."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.List, ast.Tuple)):
            words = node.elts
        elif isinstance(node, ast.Call) and ast.unparse(node.func).rpartition(".")[2] != "git":
            words = node.args
        else:
            continue
        values = [word.value if isinstance(word, ast.Constant) else None for word in words]
        if (LISTS.intersection(zip(values, values[1:])) and values[0] != "git"
                and not any(isinstance(part, ast.Constant) and part.value == "--limit" for part in ast.walk(node))):
            found.append(node.lineno)
    return found


class OrcaListLimitTest(unittest.TestCase):
    def test_only_an_orca_list_without_a_limit_is_found(self) -> None:
        source = """
run(["orca", "worktree", "list", *scope, "--json"])
orca("terminal", "list", "--json")
run(["orca", "worktree", "ps", "--limit", "10000"])
orca("terminal", "list", *(("--limit", "10000") if complete else ()))
git(folder, "worktree", "list", "--porcelain")
run(["git", "worktree", "list"])
"""
        self.assertEqual(sorted(cut_off_lists(source)), [2, 3])

    def test_every_script_reads_orca_lists_to_the_end(self) -> None:
        sources = sorted(ROOT.glob("*/scripts/**/*.py"))
        self.assertIn(ROOT / "orca-session-triage/scripts/scan_sessions.py", sources)
        cut_off = [f"{path.relative_to(ROOT)}:{line}" for path in sources
                   for line in cut_off_lists(path.read_text(encoding="utf-8"))]
        self.assertEqual(cut_off, [], "orca の一覧は 200 件で打ち切られます。--limit 10000 を付けてください")


if __name__ == "__main__":
    unittest.main()
