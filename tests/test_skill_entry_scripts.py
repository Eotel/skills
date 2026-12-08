"""Skill scripts run by their path even where the first python3 on PATH is macOS's 3.9."""

import ast
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# yomiyasu/scripts is an imported upstream snapshot (README.md); it keeps its own shebang.
SNAPSHOTS = {"yomiyasu"}


def entry_scripts() -> list[Path]:
    scripts = []
    for script in ROOT.glob("*/scripts/**/*.py"):
        if script.relative_to(ROOT).parts[0] in SNAPSHOTS:
            continue
        module = ast.parse(script.read_text(encoding="utf-8"))
        if any(isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"
               for node in module.body):
            scripts.append(script)
    return sorted(scripts)


def find_python(request: str) -> str | None:
    uv = shutil.which("uv")
    if uv is None:
        return None
    found = subprocess.run([uv, "python", "find", "--no-project", request], capture_output=True, text=True,
                           timeout=60, check=False)
    return found.stdout.strip() if found.returncode == 0 else None


class EntryScriptTests(unittest.TestCase):
    def test_entry_points_select_supported_python_and_keep_sibling_imports(self) -> None:
        for script in entry_scripts():
            with self.subTest(script=str(script.relative_to(ROOT))):
                lines = script.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines[0], "#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12")
                self.assertNotIn("# /// script", lines)
                self.assertTrue(os.access(script, os.X_OK), "entry point must be executable")

    def test_help_exits_zero_with_python39_first_on_path(self) -> None:
        old = find_python("3.9")
        if old is None:
            self.skipTest("no Python 3.9 (uv python install 3.9)")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "python3").symlink_to(old)
            env = {**os.environ, "PATH": os.pathsep.join((tmp, os.environ.get("PATH", "")))}
            self.assertTrue(subprocess.run(["python3", "--version"], env=env, capture_output=True,
                                           text=True, check=False).stdout.startswith("Python 3.9"))
            for script in entry_scripts():
                with self.subTest(script=str(script.relative_to(ROOT))):
                    result = subprocess.run([script, "--help"], env=env, stdin=subprocess.DEVNULL,
                                            capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_help_exits_zero_where_uv_sees_only_a_newer_system_python(self) -> None:
        newer, uv = find_python(">=3.13"), shutil.which("uv")
        if newer is None or uv is None:
            self.skipTest("no Python 3.13 or later (uv python install 3.13)")
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, no_managed = Path(tmp, "bin"), Path(tmp, "managed")
            bin_dir.mkdir()
            no_managed.mkdir()
            Path(bin_dir, "python3").symlink_to(newer)
            Path(bin_dir, "uv").symlink_to(uv)
            env = {**os.environ, "PATH": str(bin_dir),
                   "UV_PYTHON_INSTALL_DIR": str(no_managed), "UV_PYTHON_PREFERENCE": "only-system",
                   "UV_PYTHON_DOWNLOADS": "never"}
            for script in entry_scripts():
                with self.subTest(script=str(script.relative_to(ROOT))):
                    result = subprocess.run([script, "--help"], env=env, stdin=subprocess.DEVNULL,
                                            capture_output=True, text=True, timeout=60, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
