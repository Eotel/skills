#!/usr/bin/env python3
"""Check that a pull request body records why each data model it adds is needed.

check: compare a checkout's HEAD with its merge-base. check-pr: read an open pull request with gh.
Code finds the added models and incomplete rows; Jev judges whether the reasons are reasons.

Exit status: 0 recorded, 1 a decision is missing or gives no reason, 2 the check could not finish.
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import TYPE_CHECKING
import urllib.error
import urllib.request

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

# Questions and thresholds: Jev judges, `verdict` decides.
JEV_MODEL = "jev-1.16.0"
YES_FROM = 0.7
NO_BELOW = 0.3
QUESTIONS: dict[str, dict[str, object]] = {
    "request": {
        "instructions": "Does `evidence` say that a user or customer asked for this or decided it?",
        "criteria": {"true": "It mentions a request, a complaint, or a decision someone made",
                     "false": "It describes the system or the author's own idea, with nobody asking"}},
    "measured": {
        "instructions": "Does `evidence` state how much real data or real usage exists?",
        "criteria": {"true": "It gives a count of existing records, users, or uses",
                     "false": "It gives no observed amount, or says the amount is unknown"}},
    "used": {
        "instructions": "Does `evidence` name a specific screen, document, or process that uses this data?",
        "criteria": {"true": "It names what the data is used for, such as printing a seal or choosing an approver",
                     "false": "It says only that the data exists, is common, or may be useful"}},
    "loss": {
        "instructions": "Does `if_removed` describe something specific that can no longer be done?",
        "criteria": {"true": "It names a lost ability, such as registering viewers for each route",
                     "false": "It says that nothing changes, or only that it would be inconvenient"}},
    "compared": {
        "instructions": "Does `alternative` give a reason for not using a simpler form than a separate model?",
        "criteria": {"true": "It explains why a column, a fixed list of choices, or free text does not fit",
                     "false": "It names no reason, or says that no alternative was considered"}},
}
EVIDENCE = ("request", "measured", "used")

JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_KEY_FILE = Path("~/.config/typesafe/api_key")
JEV_SECONDS = 5
HEADERS = {"モデル": "model", "根拠": "evidence", "なくした場合": "if_removed", "ほかの形": "alternative",
           "model": "model", "evidence": "evidence", "if removed": "if_removed", "alternative": "alternative"}
CELLS = {"evidence": "根拠", "if_removed": "なくした場合", "alternative": "ほかの形"}
PLACEHOLDER = re.compile(r"[-–—\s.。]*|(?:なし|未定|不明|未記入|TBD|TODO|N/?A|none|unknown)[.。]?", re.I)
CITATION = re.compile(r"\b[A-Z][A-Z0-9_]*-\d+\b|#\d+\b|https?://|\]\([^)]+\)|`[^`]*[./][^`]*`"
                      r"|\d[\d,]*\s*(?:件|行|人|種類|か所|rows?\b|records?\b|users?\b|uses?\b)")
CODE_NAME = re.compile(r"`([A-Z][A-Za-z0-9]+)`")
LABELS = {"name", "label", "display_name", "名称", "表示名"}
SKIPPED_PARTS = {"migrations", "tests", "test", "node_modules", ".venv"}
FIELD = re.compile(r"(?:Field|ForeignKey|GenericRelation)$")


class Undecided(Exception):
    """The change or its decisions could not be judged."""


@dataclass(frozen=True)
class Model:
    name: str
    path: str
    labelled: bool = False


@dataclass
class Report:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unjudged: list[str] = field(default_factory=list)


def is_python_models(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return (path.endswith(".py") and not SKIPPED_PARTS & set(parts)
            and (parts[-1] == "models.py" or "models" in parts[:-1]))


def is_design(path: str) -> bool:
    return path.endswith(".md") and "docs/data-models/" in f"/{path}"


def last_name(node: ast.expr) -> str:
    if isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Call):
        node = node.func
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def meta_flag(node: ast.ClassDef, flag: str) -> bool:
    return any(isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Constant)
               and statement.value.value is True
               and any(isinstance(target, ast.Name) and target.id == flag for target in statement.targets)
               for meta in node.body if isinstance(meta, ast.ClassDef) and meta.name == "Meta"
               for statement in meta.body)


def python_models(path: str, source: str) -> list[Model]:
    """Concrete Django models a file declares; abstract bases and proxies add no table."""
    if "django" not in source:
        return []
    try:
        classes = [node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)]
    except SyntaxError as error:
        raise Undecided(f"cannot parse {path}: {error}") from error
    models: dict[str, bool] = {}
    labels: dict[str, set[str]] = {}
    for node in classes:
        fields = {target.id
                  for statement in node.body if isinstance(statement, (ast.Assign, ast.AnnAssign))
                  if isinstance(statement.value, ast.Call) and FIELD.search(last_name(statement.value))
                  for target in (statement.targets if isinstance(statement, ast.Assign) else [statement.target])
                  if isinstance(target, ast.Name)}
        bases = [last_name(base) for base in node.bases]
        if not (fields or any(base in models or base.endswith("Model") for base in bases)):
            continue
        models[node.name] = not (meta_flag(node, "abstract") or meta_flag(node, "proxy"))
        labels[node.name] = fields.union(*(labels.get(base, set()) for base in bases))
    return [Model(name, path, bool(LABELS & labels[name])) for name, concrete in models.items() if concrete]


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def tables(markdown: str) -> Iterable[tuple[list[str], list[list[str]]]]:
    """Each pipe table's header and rows."""
    block: list[str] = []
    for line in [*markdown.splitlines(), ""]:
        if line.lstrip().startswith("|"):
            block.append(line)
            continue
        if len(block) > 2 and re.fullmatch(r"[\s|:-]+", block[1]):
            yield cells(block[0]), [cells(row) for row in block[2:]]
        block = []


def design_models(path: str, text: str) -> list[Model]:
    found: dict[str, Model] = {}
    for header, rows in tables(text):
        if header[0].lower() not in {"モデル", "model"}:
            continue
        for row in rows:
            if match := CODE_NAME.search(row[0]):
                columns = set(re.split(r"[、,]\s*", row[1])) if len(row) > 1 else set()
                found.setdefault(match[1], Model(match[1], path, bool(LABELS & columns)))
    return list(found.values())


def read_models(path: str, text: str) -> list[Model]:
    return python_models(path, text) if is_python_models(path) else design_models(path, text)


def added_models(changes: Iterable[tuple[str, str, str]]) -> list[Model]:
    """Models present after the change and absent before it; moving one between files adds nothing."""
    before: set[str] = set()
    after: dict[str, Model] = {}
    for path, old, new in changes:
        before.update(model.name for model in read_models(path, old))
        for model in read_models(path, new):
            known = after.get(model.name)
            after[model.name] = Model(model.name, known.path if known else path,
                                      model.labelled or bool(known and known.labelled))
    return sorted((model for name, model in after.items() if name not in before), key=lambda model: model.name)


def decisions(body: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for header, rows in tables(re.sub(r"<!--.*?-->", "", body, flags=re.S)):
        keys = [HEADERS.get(title.lower()) for title in header]
        if not {"model", *CELLS} <= set(keys):
            continue
        for row in rows:
            record = {key: value for key, value in zip(keys, row) if key}
            for name in CODE_NAME.findall(record["model"]):
                found[name] = {key: record.get(key, "") for key in CELLS}
    return found


def row_problems(model: Model, row: dict[str, str] | None) -> list[str]:
    if row is None:
        return [f"{model.name}（{model.path}）: 判断の表に行がない"]
    problems = [f"{model.name}: 「{title}」が未記入" for key, title in CELLS.items()
                if PLACEHOLDER.fullmatch(row[key])]
    if problems:
        return problems
    if not CITATION.search(row["evidence"]):
        problems.append(f"{model.name}: 「根拠」に、課題番号・リンク・ファイルのパス・件数のどれもない")
    if model.labelled and "TextChoices" not in row["alternative"]:
        problems.append(f"{model.name}: 名称を持つモデルなので、「ほかの形」に TextChoices にしない理由を書く")
    return problems


def verdict(name: str, answers: dict[str, float]) -> Report:
    """The truth table over Jev's answers."""
    report = Report()
    for score, title, advice in (
        (max(answers[key] for key in EVIDENCE), "根拠",
         "要望・実データの件数・使う処理のどれかを書く。現行や兄弟システムにあることは根拠にならない"),
        (answers["loss"], "なくした場合", "できなくなることを具体的に書く"),
        (answers["compared"], "ほかの形", "列・TextChoices・自由入力にしない理由を書く"),
    ):
        if score < NO_BELOW:
            report.problems.append(f"{name}: 「{title}」が理由になっていない（{score:.2f}）。{advice}")
        elif score < YES_FROM:
            report.notes.append(f"{name}: 「{title}」が理由になっているか判定できない（{score:.2f}）。{advice}")
    return report


def jev_key() -> str:
    """The TypeSafe API key, or "" on a machine without one."""
    if key := os.environ.get("TYPESAFE_API_KEY", "").strip():
        return key
    try:
        return JEV_KEY_FILE.expanduser().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def ask_jev(name: str, row: dict[str, str], key: str) -> dict[str, float]:
    payload = {"model": JEV_MODEL, "state": {"model": name, **row},
               "questions": {question: {"type": "noul", **content} for question, content in QUESTIONS.items()}}
    request = urllib.request.Request(JEV_URL, data=json.dumps(payload, ensure_ascii=False).encode(), headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=JEV_SECONDS) as response:
            answers = json.load(response)["answers"]
        scores = {question: float(answers[question]["noul"]) for question in QUESTIONS}
    except (OSError, ValueError, KeyError, TypeError) as error:
        reason = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else type(error).__name__
        raise Undecided(f"Jev が {name} を判定できない: {reason}") from None
    if not all(0 <= score <= 1 for score in scores.values()):
        raise Undecided(f"Jev が {name} に範囲外の値を返した: {scores}")
    return scores


def review(models: list[Model], body: str, judge: Callable[[str, dict[str, str]], dict[str, float]] | None) -> Report:
    report = Report()
    rows = decisions(body)
    complete = []
    for model in models:
        problems = row_problems(model, rows.get(model.name))
        report.problems += problems
        if not problems:
            complete.append(model.name)
    if judge is not None and complete:
        def judged(name: str) -> Report:
            try:
                return verdict(name, judge(name, rows[name]))
            except Undecided as error:
                return Report(unjudged=[str(error)])

        with ThreadPoolExecutor(max_workers=8) as pool:
            for result in pool.map(judged, complete):
                report.problems += result.problems
                report.notes += result.notes
                report.unjudged += result.unjudged
    return report


def run(command: list[str], cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as error:
        raise Undecided(f"{command[0]}: {error}") from error
    if result.returncode:
        raise Undecided(f"{' '.join(command[:4])}: {result.stderr.strip()}")
    return result.stdout


def local_changes(repo: Path, base: str) -> list[tuple[str, str, str]]:
    remote = f"refs/remotes/origin/{base}"
    if run(["git", "for-each-ref", "--format=%(refname)", remote], repo).strip() == remote:
        base = remote
    ancestor = run(["git", "merge-base", base, "HEAD"], repo).strip()
    names = run(["git", "diff", "--name-status", "-z", "--no-renames", ancestor, "HEAD"], repo).split("\0")[:-1]

    def show(revision: str, path: str, present: bool) -> str:
        return run(["git", "show", f"{revision}:{path}"], repo) if present else ""

    return [(path, show(ancestor, path, status != "A"), show("HEAD", path, status != "D"))
            for status, path in zip(names[::2], names[1::2]) if is_python_models(path) or is_design(path)]


def pull_request(repository: str, number: int, mine: bool) -> tuple[str, list[tuple[str, str, str]]]:
    """A pull request's body and model changes, read at its merge-base and head."""
    pull = json.loads(run(["gh", "api", f"repos/{repository}/pulls/{number}"]))
    if mine and pull["user"]["login"] != run(["gh", "api", "user", "--jq", ".login"]).strip():
        return "", []
    files = [json.loads(line) for line in run(
        ["gh", "api", "--paginate", f"repos/{repository}/pulls/{number}/files?per_page=100",
         "--jq", ".[] | {filename, status, previous_filename}"]).splitlines() if line.startswith("{")]
    wanted = [file for file in files
              if any(is_python_models(path) or is_design(path)
                     for path in (file["filename"], file.get("previous_filename") or ""))]
    if not wanted:
        return pull["body"] or "", []
    head, base = pull["head"]["sha"], pull["base"]["sha"]
    ancestor = run(["gh", "api", f"repos/{repository}/compare/{base}...{head}",
                    "--jq", ".merge_base_commit.sha"]).split()[-1]

    def content(path: str, revision: str) -> str:
        return run(["gh", "api", f"repos/{repository}/contents/{path}?ref={revision}",
                    "-H", "Accept: application/vnd.github.raw"])

    def change(file: dict[str, str]) -> list[tuple[str, str, str]]:
        path, status = file["filename"], file["status"]
        old = file.get("previous_filename") or path
        before = "" if status == "added" else content(old, ancestor)
        after = "" if status == "removed" else content(path, head)
        return [(name, before if name == old else "", after if name == path else "")
                for name in {old, path} if is_python_models(name) or is_design(name)]

    with ThreadPoolExecutor(max_workers=8) as pool:
        return pull["body"] or "", [item for items in pool.map(change, wanted) for item in items]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    local = commands.add_parser("check", help="check a draft body against a checkout's commits")
    local.add_argument("body", type=Path)
    local.add_argument("--repo-dir", type=Path, default=Path.cwd())
    local.add_argument("--base", default="main", help="the pull request's base branch (default: main)")
    remote = commands.add_parser("check-pr", help="check a pull request on GitHub")
    remote.add_argument("repository", help="OWNER/REPO")
    remote.add_argument("number", type=int)
    remote.add_argument("--mine", action="store_true", help="pass a pull request that someone else opened")
    for command in (local, remote):
        command.add_argument("--no-jev", action="store_true", help="run only the checks in code")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            body, changes = args.body.read_text(encoding="utf-8"), local_changes(args.repo_dir, args.base)
        else:
            body, changes = pull_request(args.repository, args.number, args.mine)
        models = added_models(changes)
        if not models:
            print("ok: 追加するモデルはない")
            return 0
        judge = None
        if not args.no_jev:
            if key := jev_key():
                judge = partial(ask_jev, key=key)
            else:
                print("note: Jev の API キーがないため、理由の中身は判定していない")
        report = review(models, body, judge)
    except (Undecided, OSError, ValueError) as error:
        print(f"model_decisions: 検査を完了できない: {error}", file=sys.stderr)
        return 2
    for note in report.notes:
        print(f"note: {note}")
    if report.problems:
        print("\n".join(report.problems))
        print("PR 本文の表の書き方: data-model-review skill の references/record.md")
        return 1
    if report.unjudged:
        print("\n".join(f"model_decisions: 検査を完了できない: {reason}" for reason in report.unjudged), file=sys.stderr)
        return 2
    print(f"ok: 追加する {len(models)} モデルの判断を記録済み")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
