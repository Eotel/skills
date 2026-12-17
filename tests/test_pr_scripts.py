"""Offline tests for pr/scripts/pr_template.py: real git checkouts, a fake gh on PATH."""

from __future__ import annotations

import importlib.util
from base64 import b64decode
from hashlib import sha256
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "pr" / "scripts" / "pr_template.py"
spec = importlib.util.spec_from_file_location("pr_template", SCRIPT)
assert spec is not None and spec.loader is not None
pr_template = importlib.util.module_from_spec(spec)
# dataclasses resolve string annotations through sys.modules.
sys.modules[spec.name] = pr_template
spec.loader.exec_module(pr_template)

# gh in this setup can print debug lines to stdout; the fake does too.
FAKE_GH = """#!/bin/sh
echo '* Request at 2026-10-27 15:46:00 +0900 JST'
if [ "$1 $2" = "pr list" ]; then
  if [ "$FAKE_GH_TITLES_FAIL" = "1" ]; then
    echo 'history unavailable' >&2
    exit 1
  fi
  [ "$3 $5 $6 $7 $8" = "--repo --state all --limit 5" ] || exit 2
  printf '"fix(%s): recent title"\\n' "$4"
  printf '%s\\n' '"docs: second"' '"feat: third"' '"fix: fourth"' '"chore: fifth"'
  exit 0
fi
case "$2" in
  user) echo Eotel ;;
  user/orgs) echo acme ;;
  repos/*) echo "${FAKE_GH_PARENT:-}" ;;
esac
"""

REVIEW_FIRST_BODY = "\n\n".join(
    f"## {title}\n\n1. 書いた。"
    for title in (
        "何が問題だったか",
        "この PR で変わること",
        "reviewer に見てほしいこと",
        "確かめたこと・確かめていないこと",
        "戻すときの注意",
    )
)
SHOW_ME_BODY = "## Summary\n\n```text\nsave → retry\n```\n\n## Evidence\n\n- 30 passed\n\n## Merge Danger\n\n**Door:** one-way\n"


class PrTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        git_environment = subprocess.check_output(
            ["git", "rev-parse", "--local-env-vars"], text=True
        ).splitlines()
        environment = patch.dict(
            os.environ,
            {
                key: value
                for key, value in os.environ.items()
                if key not in git_environment
            } | {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
            clear=True,
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.body = root / "body.md"

    def clone_of(self, url: str) -> None:
        subprocess.run(
            ["git", "remote", "add", "origin", url], cwd=self.repo, check=True
        )

    def test_preflight_rejects_wrong_attribution_and_closing_a_continuing_issue(self) -> None:
        self.clone_of("https://github.com/Eotel/harness.git")
        base = self.commit_files({"tool.py": "print(1)\n"})
        head = self.commit_files({"tool.py": "print(2)\n"})
        receipt = self.body.with_suffix(".json")
        args = ["check", str(self.body), "--repo-dir", str(self.repo), "--base", base,
                "--session", "actual-session", "--closes", "#8", "--keeps", "#9",
                "--receipt", str(receipt)]
        self.body.write_text(REVIEW_FIRST_BODY + "\n\nMention `Closes #8` in the guide.\n\nCloses #9\n\nother-session\n")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(pr_template.main(args), 1)
        for fragment in ("actual-session", "#8", "#9"):
            self.assertIn(fragment, output.getvalue())
        self.assertFalse(receipt.exists())

        complete = REVIEW_FIRST_BODY + "\n\nCloses #8\n\nRefs #9\n\nactual-session\n"
        self.body.write_text(complete.replace("Closes #8", "Closes #8, closes #19"))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pr_template.main(args), 1)
        self.assertIn("#19", output.getvalue())
        self.assertFalse(receipt.exists())

        self.body.write_text(complete)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main(args), 0)
        self.assertEqual(json.loads(receipt.read_text()), {
            "head": head, "body_sha256": sha256(self.body.read_bytes()).hexdigest(),
        })

    def test_preflight_requires_referenced_pngs_for_a_screen_change(self) -> None:
        after = self.body.parent / "after.png"
        after.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.body.write_text(REVIEW_FIRST_BODY + f"\n\n![after]({after})\n")
        args = ["check", str(self.body), "--kind", "review-first", "--screens", "new", "--attach", str(after)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main(args), 1)
        crop = self.body.parent / "after crop.png"
        with self.body.open("a") as body:
            body.write(f"![crop](<{crop}>)\n")
        png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")
        crop.write_bytes(png)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main([*args, "--attach", str(crop)]), 1)
        after.write_bytes(png)
        original_body = self.body.read_text()
        self.body.write_text(original_body + "![second screen](second.png)\n")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pr_template.main([*args, "--attach", str(crop)]), 1)
        self.assertIn("second.png", output.getvalue())
        self.body.write_text(original_body)
        with after.open("r+b") as oversized:
            oversized.seek(10 * 1024 * 1024)
            oversized.write(png[-12:])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main([*args, "--attach", str(crop)]), 1)
        after.write_bytes(png)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main([*args, "--attach", f"{crop}#Crop text"]), 0)

        self.body.write_text(original_body + "\n![extra][more]\n\n[more]: after#2.png\n")
        named = self.body.parent / "after#2.png"
        named.write_bytes(png)
        attach = [*args, "--attach", str(crop)]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pr_template.main(attach), 1)
        self.assertIn("after#2.png", output.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main([*attach, "--attach", named.name]), 1)
            self.assertEqual(pr_template.main([*attach, "--attach", f"{named}#Alt #2", "--attach", str(crop)]), 1)
        with self.body.open("a") as body:
            body.write("\nExample: `![example](example.png)`\n")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(pr_template.main([*attach, "--attach", f"{named}#Alt #2"]), 0)

    def commit_files(self, files: dict[str, str]) -> str:
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", "--", *files], cwd=self.repo, check=True)
        subprocess.run(
            [
                "git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                "commit", "-qm", "manifest fixture",
            ],
            cwd=self.repo,
            check=True,
        )
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, text=True
        ).strip()

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = pr_template.main([*argv, "--repo-dir", str(self.repo)])
        return status, out.getvalue(), err.getvalue()

    def test_owned_and_outside_repositories_get_different_templates(self) -> None:
        self.clone_of("git@github.com:acme/api.git")
        status, out, _ = self.run_main("pick")
        self.assertEqual((status, json.loads(out)["kind"]), (0, "review-first"))
        result = json.loads(out)
        self.assertEqual(result["target_repository"], "acme/api")
        self.assertEqual(len(result["recent_pr_titles"]), 5)
        self.assertEqual(result["recent_pr_titles"][0], "fix(acme/api): recent title")

        subprocess.run(
            ["git", "remote", "set-url", "origin", "https://github.com/someone/oss"],
            cwd=self.repo,
            check=True,
        )
        status, out, _ = self.run_main("pick")
        self.assertEqual(
            (status, json.loads(out)["headings"]),
            (0, ["Summary", "Evidence", "Merge Danger"]),
        )

        # A fork of an outside project sends its PR to the parent.
        subprocess.run(
            ["git", "remote", "set-url", "origin", "https://github.com/Eotel/oss"],
            cwd=self.repo,
            check=True,
        )
        with patch.dict(os.environ, {"FAKE_GH_PARENT": "someone/oss"}):
            status, out, _ = self.run_main("pick")
        self.assertEqual((status, json.loads(out)["kind"]), (0, "show-me"))
        self.assertEqual(json.loads(out)["recent_pr_titles"][0], "fix(someone/oss): recent title")

    def test_local_template_keeps_destination_titles_and_survives_history_failure(self) -> None:
        self.clone_of("https://github.com/Eotel/skills.git")
        (self.repo / "pull_request_template.md").write_text("## Summary\n", encoding="utf-8")
        status, out, _ = self.run_main("pick")
        result = json.loads(out)
        self.assertEqual((status, result["kind"]), (0, "repo"))
        self.assertEqual(result["recent_pr_titles"][0], "fix(Eotel/skills): recent title")

        with patch.dict(os.environ, {"FAKE_GH_TITLES_FAIL": "1"}):
            status, out, _ = self.run_main("pick")
        result = json.loads(out)
        self.assertEqual((status, result["kind"], result["recent_pr_titles"]), (0, "repo", []))
        self.assertIn("history unavailable", result["recent_pr_titles_error"])

    def test_check_rejects_the_upstream_shape_in_an_owned_repository(self) -> None:
        self.clone_of("https://github.com/Eotel/skills.git")
        self.body.write_text(SHOW_ME_BODY, encoding="utf-8")
        status, out, _ = self.run_main("check", str(self.body))
        self.assertEqual(status, 1)
        self.assertIn("missing heading: ## 何が問題だったか", out)

        # Bodies edited on GitHub keep CRLF when piped in.
        with patch("sys.stdin", io.StringIO(REVIEW_FIRST_BODY.replace("\n", "\r\n"))):
            self.assertEqual(self.run_main("check", "-")[0], 0)

    def test_repository_template_outranks_the_builtin_ones(self) -> None:
        self.clone_of("https://github.com/Eotel/skills.git")
        (self.repo / ".github").mkdir()
        (self.repo / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text(
            "### 概要\n\n<!-- ここに書く -->\n\n### 検証\n", encoding="utf-8"
        )
        self.body.write_text(REVIEW_FIRST_BODY, encoding="utf-8")
        status, out, _ = self.run_main("check", str(self.body))
        self.assertEqual(status, 1)
        self.assertEqual(
            out.splitlines(), ["missing heading: ### 概要", "missing heading: ### 検証"]
        )

        self.body.write_text("", encoding="utf-8")
        self.assertEqual(self.run_main("check", str(self.body))[0], 1)
        self.body.write_text(
            "### 概要\n\n#### 詳細\n\n書いた。\n\n### 検証\n\n通った。\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_main("check", str(self.body))[0], 0)

    def test_a_checkout_without_a_github_origin_is_undecided(self) -> None:
        self.clone_of("https://gitlab.com/someone/project.git")
        status, _, err = self.run_main("pick")
        self.assertEqual(status, 2)
        self.assertIn("not a GitHub repository", err)

    def test_check_requires_added_npm_packages_but_not_versions_or_removals(self) -> None:
        base = self.commit_files({
            "web/package.json": json.dumps({"dependencies": {"old": "1", "removed": "1"}}),
        })
        self.commit_files({
            "web/package.json": json.dumps({
                "dependencies": {"old": "2", "@scope/runtime": "1"},
                "devDependencies": {"dev-tool": "1"},
                "peerDependencies": {"peer-lib": "1"},
                "optionalDependencies": {"optional-lib": "1"},
            }),
        })
        self.body.write_text(REVIEW_FIRST_BODY, encoding="utf-8")
        argv = ("check", str(self.body), "--kind", "review-first", "--base", base)
        status, out, _ = self.run_main(*argv)
        self.assertEqual(status, 1)
        expected = {"@scope/runtime", "dev-tool", "peer-lib", "optional-lib"}
        self.assertEqual({line.rsplit(": ", 1)[1] for line in out.splitlines()}, expected)
        self.body.write_text(
            REVIEW_FIRST_BODY + "\n\n" + " ".join(expected),
            encoding="utf-8",
        )
        self.assertEqual(self.run_main(*argv)[0], 0)

    def test_check_reads_cargo_dependency_tables_and_declared_features(self) -> None:
        base = self.commit_files({"crates/app/Cargo.toml": '''
[dependencies]
serde = { version = "1", features = ["derive"] }
serde_json = "1"
[features]
old_feature = []
'''})
        self.commit_files({"crates/app/Cargo.toml": '''
[dependencies]
serde = { version = "2", features = ["derive"] }
serde_json = { version = "1", features = ["preserve_order"] }
[dev-dependencies.test_alias]
package = "test-crate"
version = "1"
[build-dependencies]
build-crate = { version = "1", features = ["build_feature"] }
[target.'cfg(unix)'.dependencies]
unix-crate = "1"
[target.'cfg(windows)'.dev-dependencies]
windows-test = "1"
[target.'cfg(unix)'.build-dependencies]
unix-build = "1"
[workspace.dependencies]
workspace-crate = "1"
[features]
old_feature = ["serde?/rc"]
new_feature = []
'''})
        self.body.write_text(REVIEW_FIRST_BODY, encoding="utf-8")
        argv = ("check", str(self.body), "--kind", "review-first")
        self.assertEqual(self.run_main(*argv)[0], 0)
        status, out, _ = self.run_main(*argv, "--base", base)
        self.assertEqual(status, 1)
        expected = {
            "test-crate", "build-crate", "unix-crate", "windows-test", "unix-build",
            "workspace-crate", "new_feature", "preserve_order", "build_feature", "rc",
        }
        self.assertEqual({line.rsplit(": ", 1)[1] for line in out.splitlines()}, expected)
        self.body.write_text(REVIEW_FIRST_BODY + "\n\n" + " ".join(expected), encoding="utf-8")
        self.assertEqual(self.run_main(*argv, "--base", base)[0], 0)

    def test_check_matches_whole_names_ignoring_case(self) -> None:
        base = self.commit_files({"Cargo.toml": ""})
        self.commit_files({"Cargo.toml": '[dependencies]\nlog = "1"\nrand = "1"\n'})
        argv = ("check", str(self.body), "--kind", "review-first", "--base", base)
        self.body.write_text(
            REVIEW_FIRST_BODY + "\n\nlogin random clog brand log1 rand2 1log 2rand\n"
            "log_name rand_name name_log name_rand\n"
            "log-name rand-name name-log name-rand\n"
            "log.name rand.name name.log name.rand\n<!-- log rand -->",
            encoding="utf-8",
        )
        status, out, _ = self.run_main(*argv)
        self.assertEqual(status, 1)
        self.assertEqual({line.rsplit(": ", 1)[1] for line in out.splitlines()}, {"log", "rand"})
        self.body.write_text(REVIEW_FIRST_BODY + "\n\n`LOG` と (RaNd)。", encoding="utf-8")
        self.assertEqual(self.run_main(*argv)[0], 0)

    def test_check_reads_python_dependencies_extras_and_normalized_names(self) -> None:
        base = self.commit_files({"pyproject.toml": '''
[project]
dependencies = ["PyYAML>=6", "Foo._Bar>=1", "requests", "removed==1"]
[tool.poetry.dependencies]
existing = "1"
'''})
        self.commit_files({"pyproject.toml": '''
[project]
dependencies = ["pyyaml>=7", "foo-bar>=2", "requests[socks]>=2", "typing_extensions>=4", "new-package[fast]>=1; python_version >= '3.12'"]
[project.optional-dependencies]
gpu = ["requests", "test_package~=2"]
[dependency-groups]
dev = ["dev.package @ https://example.invalid/dev.whl", { include-group = "test" }]
test = []
[tool.poetry.dependencies]
python = "^3.12"
existing = { version = "2", extras = ["Poetry_Extra"] }
httpx = "^0.28"
[tool.poetry.group.dev.dependencies]
pytest = { version = "^8" }
[tool.poetry.extras]
Network = ["httpx"]
[build-system]
requires = ["hatchling>=1"]
'''})
        self.body.write_text(REVIEW_FIRST_BODY, encoding="utf-8")
        argv = ("check", str(self.body), "--kind", "review-first", "--base", base)
        status, out, _ = self.run_main(*argv)
        self.assertEqual(status, 1)
        expected = {
            "new-package", "test-package", "dev-package", "socks", "gpu", "httpx", "pytest",
            "fast", "poetry-extra", "network", "hatchling", "typing-extensions",
        }
        self.assertEqual({line.rsplit(": ", 1)[1] for line in out.splitlines()}, expected)
        # The manifest's own spelling also names a normalized Python name.
        named = " ".join(expected - {"typing-extensions"}) + " typing_extensions"
        self.body.write_text(REVIEW_FIRST_BODY + "\n\n" + named, encoding="utf-8")
        self.assertEqual(self.run_main(*argv)[0], 0)

    def test_check_uses_the_merge_base_and_committed_head(self) -> None:
        base = self.commit_files({"package.json": "{}"})
        head = self.commit_files({"package.json": '{"dependencies": {"new-package": "1"}}'})
        subprocess.run(["git", "checkout", "-q", "--detach", base], cwd=self.repo, check=True)
        self.commit_files({
            "package.json": '{"dependencies": {"new-package": "2"}}',
            "base-only/package.json": '{"dependencies": {"base-only": "1"}}',
        })
        subprocess.run(["git", "branch", "base"], cwd=self.repo, check=True)
        subprocess.run(["git", "checkout", "-q", "--detach", head], cwd=self.repo, check=True)
        # Uncommitted changes must not replace HEAD's manifest in the comparison.
        (self.repo / "package.json").write_text("{}", encoding="utf-8")
        self.body.write_text(REVIEW_FIRST_BODY, encoding="utf-8")
        status, out, _ = self.run_main(
            "check", str(self.body), "--kind", "review-first", "--base", "base"
        )
        self.assertEqual(status, 1)
        self.assertIn("new-package", out)
        self.assertNotIn("base-only", out)

    def test_check_compares_a_base_branch_with_its_origin_copy(self) -> None:
        stale = self.commit_files({"package.json": "{}"})
        merged = self.commit_files({"package.json": '{"dependencies": {"pool": "1"}}'})
        self.commit_files({"package.json": '{"dependencies": {"pool": "1", "new-package": "1"}}'})
        subprocess.run(["git", "checkout", "-q", "--detach"], cwd=self.repo, check=True)
        subprocess.run(["git", "update-ref", "refs/heads/main", stale], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", merged], cwd=self.repo, check=True
        )
        self.body.write_text(REVIEW_FIRST_BODY, encoding="utf-8")
        status, out, _ = self.run_main(
            "check", str(self.body), "--kind", "review-first", "--base", "main"
        )
        self.assertEqual(status, 1)
        self.assertEqual(out.splitlines(), ["missing added dependency/feature in body: new-package"])


if __name__ == "__main__":
    unittest.main()
