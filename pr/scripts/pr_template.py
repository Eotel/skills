#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Pick the PR body template for a checkout, and check a body against its headings.

pick: the repository's own pull request template wins. Otherwise the repository a PR goes to
(a fork's parent, else origin) gets review-first when the signed-in GitHub account or one of its
organizations owns it, and show-me, the upstream template, when anyone else does.

check: the body must contain the template's top-level headings in order, none empty.
With --base, it must also name dependencies and features added since the merge-base.

Exit status: 0 ok, 1 the body fails a check, 2 the template or diff cannot be checked.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, get_args

Kind = Literal["repo", "review-first", "show-me"]
BuiltinKind = Literal["review-first", "show-me"]

ASSETS = Path(__file__).resolve().parent.parent / "assets"
# GitHub reads the default PR template from the root, docs/, or .github/, in any letter case.
TEMPLATE_DIRS = (".", "docs", ".github")
TEMPLATE_NAME = "pull_request_template.md"

_REMOTE_RE = re.compile(r"github\.com[:/](?P<repo>[^/]+/[^/]+)$")
_REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_NAME_SEPARATORS_RE = re.compile(r"[-_.]+")
# A manifest entry is (where, name): where is "dependency", "feature" for a declared
# feature or extra, or "feature of <dependency>" for a feature requested on a dependency.
type ManifestEntry = tuple[str, str]
# CommonMark fenced code: up to 3 spaces of indent, closed by the same character at least as
# long; an unclosed fence runs to the end. A backtick fence line holds no other backtick.
_FENCE_RE = re.compile(
    r"^ {0,3}(?P<fence>(?P<char>[`~])(?P=char){2,})(?!(?<=`)[^\n]*`)[^\n]*$.*?"
    r"(?:^ {0,3}(?P=fence)(?P=char)*[ \t]*$|\Z)",
    re.DOTALL | re.MULTILINE,
)
_HEADING_RE = re.compile(
    r"^ {0,3}(?P<marks>#{1,6})[ \t]+(?P<title>.+?)(?:[ \t]+#+)?[ \t]*$", re.MULTILINE
)
_ISSUE = r"(?:(?:https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/)|(?:(?P<repo>[\w.-]+/[\w.-]+)?#))(?P<number>[1-9]\d*)\b"
_CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s*:?\s+(?P<issue>" + _ISSUE + ")", re.I)
_INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
_IMAGE = re.compile(r"!\[[^\]\n]*\]\(\s*(?:<([^>\n]+)>|([^\s)]+))")
_REFERENCE_IMAGE = re.compile(r"!\[([^\]\n]+)\](?:\[([^\]\n]*)\]|(?![\[(]))")
_REFERENCE_DEFINITION = re.compile(r"(?m)^ {0,3}\[([^\]\n]+)\]:[ \t]*(?:<([^>\n]+)>|([^\s]+))")
_URL = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_HEADER = _PNG_SIGNATURE + b"\0\0\0\x0dIHDR"
_PNG_END = b"\0\0\0\0IEND\xaeB`\x82"
_MAX_IMAGE_BYTES = 10 * 1024 * 1024


class Undecided(Exception):
    """The template or manifest diff cannot be checked."""


@dataclass(frozen=True)
class Section:
    title: str
    body: str


@dataclass(frozen=True)
class Template:
    kind: Kind
    path: Path

    @property
    def level(self) -> int | None:
        """The shallowest heading level the template uses, if it has headings."""
        levels = [len(heading["marks"]) for heading in _headings(self.text)]
        return min(levels, default=None)

    @property
    def headings(self) -> tuple[str, ...]:
        """The template's headings at its shallowest level, in order."""
        level = self.level
        if level is None:
            return ()
        return tuple(section.title for section in parse_sections(self.text, level))

    @property
    def text(self) -> str:
        return self.path.read_text(encoding="utf-8")


def _visible(markdown: str) -> str:
    text = markdown.replace("\r\n", "\n")
    return _FENCE_RE.sub("\0code\0", _COMMENT_RE.sub("", text))


def _headings(markdown: str) -> tuple[re.Match[str], ...]:
    return tuple(_HEADING_RE.finditer(_visible(markdown)))


def parse_sections(markdown: str, level: int) -> tuple[Section, ...]:
    """Sections headed at `level`; a deeper heading stays inside its section.

    Code blocks never open a section.
    """
    visible = _visible(markdown)
    headings = tuple(
        heading
        for heading in _HEADING_RE.finditer(visible)
        if len(heading["marks"]) <= level
    )
    ends = (*(heading.start() for heading in headings[1:]), len(visible))
    return tuple(
        Section(heading["title"], visible[heading.end() : end].strip())
        for heading, end in zip(headings, ends[: len(headings)], strict=True)
        if len(heading["marks"]) == level
    )


def _run(command: tuple[str, ...], cwd: Path) -> str:
    try:
        result = subprocess.run(
            command, cwd=cwd, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as error:
        raise Undecided(f"{command[0]} is not installed") from error
    if result.returncode != 0:
        raise Undecided(f"{' '.join(command)}: {result.stderr.strip()}")
    return result.stdout


def repo_template(repo_dir: Path) -> Path | None:
    """The repository's default PR template, if it has one."""
    found = sorted(
        path
        for directory in (repo_dir / name for name in TEMPLATE_DIRS)
        if directory.is_dir()
        for path in directory.iterdir()
        if path.is_file() and path.name.lower() == TEMPLATE_NAME
    )
    return found[0] if found else None


def target_repository(repo_dir: Path) -> str:
    """The repository a PR from this checkout goes to: a fork's parent, else origin."""
    url = _run(("git", "remote", "get-url", "origin"), repo_dir).strip()
    match = _REMOTE_RE.search(url.removesuffix("/").removesuffix(".git"))
    if match is None:
        raise Undecided(f"origin is not a GitHub repository: {url}")
    output = _run(
        ("gh", "api", f"repos/{match['repo']}", "--jq", '.parent.full_name // ""'),
        repo_dir,
    )
    # gh can print debug lines to stdout; keep only an owner/name line.
    parents = [
        line.strip() for line in output.splitlines() if _REPO_RE.fullmatch(line.strip())
    ]
    return parents[0] if parents else match["repo"]


def recent_pr_titles(repo_dir: Path, target: str) -> list[str]:
    """Five recent PR titles, including closed and merged PRs, at the destination."""
    output = _run(
        ("gh", "pr", "list", "--repo", target, "--state", "all", "--limit", "5",
         "--json", "title", "--jq", ".[].title | @json"),
        repo_dir,
    )
    # JSON strings keep multiline titles intact and distinguish gh's debug lines.
    return [json.loads(line) for line in output.splitlines() if line.startswith('"')]


def own_owners(repo_dir: Path) -> frozenset[str]:
    """The signed-in account and its organizations, lowercased."""
    output = _run(("gh", "api", "user", "--jq", ".login"), repo_dir) + _run(
        ("gh", "api", "user/orgs", "--paginate", "--jq", ".[].login"), repo_dir
    )
    # gh can print debug lines to stdout; keep only lines that are logins.
    return frozenset(
        line.strip().lower()
        for line in output.splitlines()
        if _LOGIN_RE.fullmatch(line.strip())
    )


def builtin(kind: BuiltinKind) -> Template:
    return Template(kind, ASSETS / f"{kind}.md")


def pick(repo_dir: Path, target: str | None = None) -> Template:
    """Choose the template the body must follow."""
    path = repo_template(repo_dir)
    if path is not None:
        return Template("repo", path)
    owner = (target or target_repository(repo_dir)).split("/")[0]
    owned = owner.lower() in own_owners(repo_dir)
    return builtin("review-first" if owned else "show-me")


def check(body: str, template: Template) -> list[str]:
    """Report missing, misordered, and empty template headings."""
    level = template.level
    if level is None:
        raise Undecided(f"{template.path} has no headings to check against")
    required = template.headings
    marks = "#" * level
    sections = parse_sections(body, level)
    titles = [section.title for section in sections]
    missing = [title for title in required if title not in titles]
    if missing:
        return [f"missing heading: {marks} {title}" for title in missing]
    problems = []
    positions = [titles.index(title) for title in required]
    if positions != sorted(positions):
        problems.append(
            "headings out of template order: "
            + " → ".join(f"{marks} {title}" for title in required)
        )
    bodies = {section.title: section.body for section in reversed(sections)}
    problems += [
        f"empty section: {marks} {title}" for title in required if not bodies[title]
    ]
    return problems


def read_package_json(content: str) -> set[ManifestEntry]:
    document = json.loads(content)
    return {
        ("dependency", name)
        for group in (
            "dependencies", "devDependencies", "peerDependencies", "optionalDependencies"
        )
        for name in document.get(group, {})
    }


def read_cargo_toml(content: str) -> set[ManifestEntry]:
    document = tomllib.loads(content)
    entries: set[ManifestEntry] = set()
    packages: dict[str, str] = {}
    tables = [
        document,
        document.get("workspace", {}),
        *document.get("target", {}).values(),
    ]
    for table in tables:
        for group in ("dependencies", "dev-dependencies", "build-dependencies"):
            for alias, spec in table.get(group, {}).items():
                details = spec if isinstance(spec, dict) else {}
                name = packages[alias] = details.get("package", alias)
                entries.add(("dependency", name))
                entries.update((f"feature of {name}", feature) for feature in details.get("features", ()))
    features = document.get("features", {})
    entries.update(("feature", feature) for feature in features)
    # A feature can turn on a dependency's feature: json = ["serde_json/preserve_order"].
    for enabled in features.values():
        for item in enabled:
            alias, slash, feature = item.partition("/")
            if slash:
                alias = alias.removesuffix("?")
                entries.add((f"feature of {packages.get(alias, alias)}", feature))
    return entries


def normalize_python_name(name: str) -> str:
    """PEP 503 normalization for package and extra names."""
    return _NAME_SEPARATORS_RE.sub("-", name).lower()


def read_pyproject_toml(content: str) -> set[ManifestEntry]:
    document = tomllib.loads(content)
    entries: set[ManifestEntry] = set()
    project = document.get("project", {})
    optional = project.get("optional-dependencies", {})
    groups = [
        project.get("dependencies", []),
        *optional.values(),
        *document.get("dependency-groups", {}).values(),
        document.get("build-system", {}).get("requires", []),
    ]
    for group in groups:
        for requirement in group:
            # dependency-groups can also contain { include-group = "..." }.
            if not isinstance(requirement, str):
                continue
            match = re.match(
                r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\s*\[(?P<extras>[^]]*)\])?",
                requirement.strip(),
            )
            if match is None:
                raise ValueError(f"cannot read dependency: {requirement!r}")
            name = normalize_python_name(match["name"])
            entries.add(("dependency", name))
            entries.update(
                (f"feature of {name}", normalize_python_name(extra.strip()))
                for extra in (match["extras"] or "").split(",")
                if extra.strip()
            )
    poetry = document.get("tool", {}).get("poetry", {})
    for table in (poetry, *poetry.get("group", {}).values()):
        for name, spec in table.get("dependencies", {}).items():
            normalized = normalize_python_name(name)
            if normalized == "python":
                continue
            # A Poetry spec is a version string, a table, or a list of tables.
            specs = spec if isinstance(spec, list) else [spec]
            entries.add(("dependency", normalized))
            entries.update(
                (f"feature of {normalized}", normalize_python_name(extra))
                for item in specs if isinstance(item, dict)
                for extra in item.get("extras", ())
            )
    extras = (*optional, *poetry.get("extras", {}))
    entries.update(("feature", normalize_python_name(name)) for name in extras)
    return entries


MANIFEST_READERS: dict[str, Callable[[str], set[ManifestEntry]]] = {
    "package.json": read_package_json,
    "Cargo.toml": read_cargo_toml,
    "pyproject.toml": read_pyproject_toml,
}


def manifest_names(path: str, content: str) -> set[ManifestEntry]:
    """Read a supported manifest, keeping its path in parse errors."""
    try:
        return MANIFEST_READERS[Path(path).name](content)
    except ValueError as error:
        raise Undecided(f"cannot parse {path}: {error}") from error


def added_manifest_names(repo_dir: Path, base: str) -> set[str]:
    """Names added in committed manifests between the merge-base and HEAD.

    A branch name that origin also has means origin's copy: the PR merges into that one.
    """
    remote_branch = f"refs/remotes/origin/{base}"
    branches = _run(("git", "for-each-ref", "--format=%(refname)", remote_branch), repo_dir)
    if remote_branch in branches.splitlines():
        base = remote_branch
    ancestor = _run(("git", "merge-base", "--", base, "HEAD"), repo_dir).strip()
    changes = iter(_run(
        ("git", "diff", "--name-status", "-z", "--find-renames", "--diff-filter=AMR",
         ancestor, "HEAD", "--"),
        repo_dir,
    ).split("\0")[:-1])
    added: set[str] = set()
    for status in changes:
        old_path = next(changes)
        path = next(changes) if status.startswith("R") else old_path
        if Path(path).name not in MANIFEST_READERS:
            continue
        before: set[ManifestEntry] = set()
        if status != "A" and Path(old_path).name in MANIFEST_READERS:
            before = manifest_names(
                old_path, _run(("git", "show", f"{ancestor}:{old_path}"), repo_dir)
            )
        after = manifest_names(path, _run(("git", "show", f"HEAD:{path}"), repo_dir))
        added.update(name for _, name in after - before)
    return added


def body_mentions_name(body: str, name: str) -> bool:
    """Match a complete name, including next to Japanese text or Markdown punctuation.

    Runs of -, _ and . match each other, so typing_extensions names the normalized typing-extensions.
    """
    spelling = "[-_.]+".join(re.escape(part) for part in _NAME_SEPARATORS_RE.split(name))
    return re.search(
        rf"(?<![A-Za-z0-9_.-]){spelling}(?![A-Za-z0-9_.-])",
        body,
        re.IGNORECASE | re.ASCII,
    ) is not None


def issue_key(match: re.Match[str], target: str) -> str:
    return f"{(match['repo'] or match['url_repo'] or target).lower()}#{match['number']}"


def closing_problems(body: str, target: str, closes: list[str], keeps: list[str]) -> list[str]:
    expected, continuing = set(), set()
    for argument, keys in ((closes, expected), (keeps, continuing)):
        for value in argument:
            match = re.fullmatch(_ISSUE, value)
            if match is None:
                raise Undecided(f"invalid issue reference: {value}")
            keys.add(issue_key(match, target))
    if expected & continuing:
        raise Undecided("an issue cannot appear in both --closes and --keeps")
    actual = {issue_key(match, target) for match in _CLOSING.finditer(_INLINE_CODE.sub(" ", body))}
    return [
        *(f"missing closing keyword for {issue}" for issue in sorted(expected - actual)),
        *(f"remove closing keyword for {issue}" for issue in sorted(continuing & actual)),
        *(f"closing keyword for undeclared issue {issue}" for issue in sorted(actual - expected - continuing)),
    ]


def local_path(value: str, body_dir: Path) -> Path:
    path = Path(value)
    in_body_dir = body_dir / path
    return (in_body_dir if in_body_dir.exists() else path).resolve()


def image_destinations(body: str) -> set[str]:
    text = _INLINE_CODE.sub(" ", body)
    destinations = {angle or bare for angle, bare in _IMAGE.findall(text)}
    definitions = {}
    for label, angle, bare in _REFERENCE_DEFINITION.findall(text):
        definitions.setdefault(" ".join(label.lower().split()), angle or bare)
    for alt, label in _REFERENCE_IMAGE.findall(text):
        if destination := definitions.get(" ".join((label or alt).lower().split())):
            destinations.add(destination)
    return destinations


def attachment_path(argument: str) -> Path:
    if Path(argument).exists():
        return Path(argument).resolve()
    candidate, delimiter, _ = argument.rpartition("#")
    longest_candidate = candidate
    while delimiter and candidate:
        if Path(candidate).exists():
            return Path(candidate).resolve()
        candidate, delimiter, _ = candidate.rpartition("#")
    return Path(longest_candidate or argument).resolve()


def screen_problems(body: str, body_dir: Path, attachments: list[str], minimum: int) -> list[str]:
    references = {local_path(value, body_dir) for value in image_destinations(body)
                  if not _URL.match(value) and Path(value).suffix.lower() == ".png"}
    paths = [attachment_path(argument) for argument in attachments]
    checked = set()
    seen_files = set()
    problems = [f"screenshot in the body is missing --attach: {path}" for path in sorted(references - set(paths))]
    if len(paths) > 50:
        problems.append("gh --attach accepts at most 50 values")
    for path in sorted(paths):
        if path not in references:
            problems.append(f"screenshot attachment is not referenced in the body: {path}")
            continue
        try:
            with path.open("rb") as image:
                info = os.fstat(image.fileno())
                identity = info.st_dev, info.st_ino
                if identity in seen_files:
                    problems.append(f"duplicate screenshot attachment: {path}")
                    continue
                seen_files.add(identity)
                if image.seek(0, 2) > _MAX_IMAGE_BYTES:
                    problems.append(f"screenshot exceeds 10 MiB: {path}")
                    continue
                image.seek(0)
                header = image.read(24)
                image.seek(-len(_PNG_END), 2)
                if (path.suffix.lower() == ".png" and len(header) == 24
                        and header.startswith(_PNG_HEADER)
                        and int.from_bytes(header[16:20]) and int.from_bytes(header[20:24])
                        and image.read() == _PNG_END):
                    checked.add(path)
                    continue
        except OSError:
            pass
        problems.append(f"screenshot is not a readable PNG: {path}")
    if len(checked) < minimum:
        problems.append(f"expected at least {minimum} referenced PNG attachments, found {len(checked)}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    pick_parser = commands.add_parser("pick", help="print the template and recent destination PR titles as JSON")
    pick_parser.add_argument("--repo-dir", type=Path, default=Path.cwd())
    check_parser = commands.add_parser(
        "check",
        help="check a body file, - for stdin",
        description=(
            "Check the template headings and, with --base, added dependency/feature/extra names.\n"
            f"Read changed manifests ({', '.join(MANIFEST_READERS)}) at the merge-base\n"
            "of REF and HEAD and at committed HEAD. A branch REF that origin also has is read as\n"
            "origin/REF. Version-only changes and removals do not count.\n"
            "Python package and extra names are normalized (lowercase; runs of -, _, . become -).\n"
            "Names in the body are case-insensitive, treat runs of -, _, . as the same, and must be\n"
            "delimited by characters other than ASCII letters, digits, _, -, or . An unresolved base or unreadable\n"
            "manifest exits with status 2."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check_parser.add_argument("body")
    check_parser.add_argument("--repo-dir", type=Path, default=Path.cwd())
    check_parser.add_argument(
        "--base",
        metavar="REF",
        help="require names of dependencies/features/extras added in REF...HEAD (merge-base diff)",
    )
    check_parser.add_argument(
        "--kind",
        choices=get_args(BuiltinKind),
        help="use this built-in template instead of picking one",
    )
    check_parser.add_argument("--session", help="require this exact session name as the last nonblank body line")
    check_parser.add_argument("--closes", action="append", default=[], help="issue the PR resolves (repeatable)")
    check_parser.add_argument("--keeps", action="append", default=[], help="continuing issue the PR must not close (repeatable)")
    check_parser.add_argument("--screens", choices=("changed", "new"),
                              help="require four PNG attachments for a changed screen, two for a new one")
    check_parser.add_argument("--attach", action="append", default=[], help="PNG passed to gh --attach (repeatable)")
    check_parser.add_argument("--receipt", type=Path, help="create a JSON receipt for this head and body on success")
    args = parser.parse_args(argv)
    if getattr(args, "receipt", None) is not None and args.base is None:
        parser.error("--receipt requires --base")
    try:
        target = None
        titles: list[str] = []
        history_error = None
        if args.command == "pick":
            try:
                target = target_repository(args.repo_dir)
                titles = recent_pr_titles(args.repo_dir, target)
            except Undecided as error:
                history_error = str(error)
        template = (
            builtin(args.kind) if getattr(args, "kind", None) else pick(args.repo_dir, target)
        )
        if args.command == "pick":
            print(
                json.dumps(
                    {
                        "kind": template.kind,
                        "template": str(template.path),
                        "headings": template.headings,
                        "target_repository": target,
                        "recent_pr_titles": titles,
                        "recent_pr_titles_error": history_error,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        body = (
            sys.stdin.read()
            if args.body == "-"
            else Path(args.body).read_bytes().decode("utf-8")
        )
        problems = check(body, template)
        if args.session is not None and (not args.session.strip()
                                         or body.rstrip().splitlines()[-1:] != [args.session]):
            problems.append(f"missing session attribution on final line: {args.session}")
        if args.closes or args.keeps:
            target = target_repository(args.repo_dir)
            problems.extend(closing_problems(_visible(body), target, args.closes, args.keeps))
        if args.screens or args.attach:
            body_dir = Path.cwd() if args.body == "-" else Path(args.body).resolve().parent
            minimum = {"changed": 4, "new": 2}.get(args.screens, 0)
            problems.extend(screen_problems(_visible(body), body_dir, args.attach, minimum))
        if args.base is not None:
            visible = _COMMENT_RE.sub("", body)
            problems += [
                f"missing added dependency/feature in body: {name}"
                for name in sorted(added_manifest_names(args.repo_dir, args.base))
                if not body_mentions_name(visible, name)
            ]
        if not problems and args.receipt is not None:
            head = _run(("git", "rev-parse", "--verify", "HEAD"), args.repo_dir).strip()
            with args.receipt.open("x", encoding="utf-8") as receipt:
                json.dump({"head": head, "body_sha256": sha256(body.encode()).hexdigest()}, receipt)
                receipt.write("\n")
    except (Undecided, OSError, UnicodeError) as error:
        print(f"cannot check PR: {error}", file=sys.stderr)
        return 2
    print("\n".join(problems) or f"ok: the body follows {template.path}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
