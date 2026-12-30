#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
from __future__ import annotations

import argparse
from collections.abc import Iterator
from itertools import groupby
from pathlib import Path
import posixpath
import re
import sys
from xml.etree import ElementTree as ET
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile

import check_japanese

Rules = list[tuple[check_japanese.Rule, re.Pattern[str]]]


SLIDE = re.compile(r"ppt/slides/slide[0-9]+\.xml")
NOTES = re.compile(r"ppt/notesSlides/notesSlide[0-9]+\.xml")
NAMESPACES = (
    {"a": "http://schemas.openxmlformats.org/drawingml/2006/main",
     "p": "http://schemas.openxmlformats.org/presentationml/2006/main"},
    {"a": "http://purl.oclc.org/ooxml/drawingml/main",
     "p": "http://purl.oclc.org/ooxml/presentationml/main"},
)
NOTES_CHROME = {"dt", "hdr", "ftr", "sldNum", "sldImg"}
SHEET_NAMESPACES = (
    ("http://schemas.openxmlformats.org/spreadsheetml/2006/main",
     "http://schemas.openxmlformats.org/officeDocument/2006/relationships"),
    ("http://purl.oclc.org/ooxml/spreadsheetml/main",
     "http://purl.oclc.org/ooxml/officeDocument/relationships"),
)
THREADED_COMMENT = "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment"
THREADED_NS = "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments"
INTERNAL_TERMS = re.compile("仮定|前提|未確認|計算用|社内|メモ(?!リ)")
NOTE_PREFIX = re.compile(r"(?:\s|注[：:）)]|[※【（(・*＊])*")
XML_TRUE = {"true", "1"}


def name_pattern(path: Path) -> re.Pattern[str] | None:
    names = {value.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
             if not line.lstrip().startswith("#") for value in line.split("\t") if value.strip()}
    if not names:
        return None
    patterns = []
    for name in sorted(names, key=lambda value: (-len(value), value)):
        before = r"(?<![A-Za-z0-9_])" if name[0].isascii() and name[0].isalnum() else ""
        after = r"(?![A-Za-z0-9_])" if name[-1].isascii() and name[-1].isalnum() else ""
        patterns.append(before + re.escape(name) + after)
    return re.compile("|".join(patterns), re.IGNORECASE)


def paragraphs(root: ET.Element, ns: dict[str, str]) -> Iterator[str]:
    line_break = "{" + ns["a"] + "}br"
    for paragraph in root.findall(".//a:p", ns):
        text = "".join("\n" if node.tag == line_break else node.findtext("a:t", "", ns) for node in paragraph)
        yield from (line.strip() for line in text.splitlines() if line.strip())


def wording(line: str, rules: Rules) -> Iterator[str]:
    for finding in check_japanese.scan(line, "", rules, markdown=False):
        yield (f"見直し候補 [{finding['rule_id']}] {finding['match']}（{line}）"
               f"言い換えの例: {' / '.join(finding['alternatives'])}")


def honorifics(line: str, names: re.Pattern[str] | None) -> Iterator[str]:
    if names:
        for name in names.finditer(line):
            if not line[name.end():].lstrip().startswith("様"):
                yield f"「様」が続かない名前 {name[0]}（{line}）"


def inspect_part(part: str, root: ET.Element, names: re.Pattern[str] | None, rules: Rules) -> Iterator[str]:
    for ns in NAMESPACES:
        for extent in root.findall(".//a:ext", ns):
            negative = [f'{axis}="{value}"' for axis in ("cx", "cy")
                        if (value := extent.get(axis)) is not None and int(value) < 0]
            if negative:
                yield f"負の寸法 a:ext {' '.join(negative)}"
        if SLIDE.fullmatch(part):
            for line in paragraphs(root, ns):
                yield from wording(line, rules)
                if line.startswith("※"):
                    yield f"※ で始まる注記 {line}"
                yield from honorifics(line, names)
        elif NOTES.fullmatch(part):
            for shape in root.findall(".//p:sp", ns):
                placeholder = shape.find("p:nvSpPr/p:nvPr/p:ph", ns)
                if placeholder is None or placeholder.get("type") not in NOTES_CHROME:
                    for line in paragraphs(shape, ns):
                        yield f"ノートに残ったテキスト {line}"
                        yield from wording(line, rules)


def lint_presentation(deck: Path, names: re.Pattern[str] | None) -> Iterator[str]:
    rules = check_japanese.load_rules()
    with ZipFile(deck) as archive:
        parts = sorted(part for part in archive.namelist() if part.startswith("ppt/") and part.endswith(".xml"))
        if not any(SLIDE.fullmatch(part) for part in parts):
            raise ValueError("スライドの XML がありません。")
        for part in parts:
            try:
                root = ET.fromstring(archive.read(part))
                for finding in inspect_part(part, root, names, rules):
                    yield f"{part}: {finding}"
            except (ET.ParseError, ValueError) as error:
                raise ValueError(f"{part}: {error}") from error


def read_xml(archive: ZipFile, part: str) -> ET.Element:
    try:
        return ET.fromstring(archive.read(part))
    except (ET.ParseError, KeyError) as error:
        raise ValueError(f"{part}: {error}") from error


def relationships(archive: ZipFile, source: str) -> dict[str, tuple[str, str]]:
    directory, filename = posixpath.split(source)
    path = posixpath.join(directory, "_rels", filename + ".rels")
    try:
        archive.getinfo(path)
    except KeyError:
        return {}
    result = {}
    for relation in read_xml(archive, path):
        if relation.get("TargetMode") != "External":
            target = unquote(relation.attrib["Target"])
            part = posixpath.normpath(posixpath.join("/", directory, target)).lstrip("/")
            result[relation.attrib["Id"]] = (relation.attrib["Type"], part)
    return result


def rich_text(element: ET.Element, ns: dict[str, str]) -> str:
    plain = element.findtext("t", None, ns)
    if plain is not None:
        return plain
    return "".join(run.text or "" for run in element.iterfind("r/t", ns))


def cell_text(cell: ET.Element, strings: list[str], ns: dict[str, str]) -> str:
    value = cell.findtext("v", "", ns)
    match cell.get("t"):
        case "s":
            if not value:
                return ""
            index = int(value)
            if not 0 <= index < len(strings):
                raise ValueError(f"{cell.get('r', '?')}: 共有文字列の参照が無効です: {value}")
            return strings[index]
        case "inlineStr":
            inline = cell.find("is", ns)
            return rich_text(inline, ns) if inline is not None else ""
        case "str":
            return value
    return ""


def column_label(index: int) -> str:
    letters = []
    while index > 0:
        index, offset = divmod(index - 1, 26)
        letters.append(chr(ord("A") + offset))
    return "".join(reversed(letters))


def range_label(first: str, last: str) -> str:
    return first if first == last else f"{first}–{last}"


def inspect_worksheet(
    root: ET.Element, sheet: str, strings: list[str], ns: dict[str, str], names: re.Pattern[str] | None
) -> Iterator[str]:
    sheet_format = root.find("sheetFormatPr", ns)
    if sheet_format is not None and sheet_format.get("zeroHeight") in XML_TRUE:
        yield f"{sheet}: 既定で行が非表示"
    for column in root.iterfind("cols/col", ns):
        if column.get("hidden") in XML_TRUE:
            first = column_label(int(column.attrib["min"]))
            last = column_label(int(column.attrib["max"]))
            yield f"{sheet}: 非表示の列 {range_label(first, last)}"
    hidden_rows = []
    number = 0
    for row in root.iterfind("sheetData/row", ns):
        number = int(row.get("r", str(number + 1)))
        if row.get("hidden") in XML_TRUE:
            hidden_rows.append(number)
        for cell in row.iterfind("c", ns):
            value = cell_text(cell, strings, ns).strip()
            location = f"{sheet}!{cell.get('r', '?')}"
            for line in value.splitlines():
                if INTERNAL_TERMS.match(NOTE_PREFIX.sub("", line, count=1)):
                    yield f"{location}: 内部用の注記 {line.strip()}"
            for finding in honorifics(value, names):
                yield f"{location}: {finding}"
    for _, consecutive in groupby(enumerate(hidden_rows), key=lambda item: item[1] - item[0]):
        rows = [str(number) for _, number in consecutive]
        yield f"{sheet}: 非表示の行 {range_label(rows[0], rows[-1])}"


def lint_workbook(workbook: Path, names: re.Pattern[str] | None) -> Iterator[str]:
    with ZipFile(workbook) as archive:
        source = "xl/workbook.xml"
        root = read_xml(archive, source)
        for schema, office_rel in SHEET_NAMESPACES:
            if root.tag == f"{{{schema}}}workbook":
                break
        else:
            raise ValueError(f"{source}: ブックの XML が無効です。")
        ns = {"": schema}
        workbook_rels = relationships(archive, source)
        strings = [
            rich_text(item, ns)
            for kind, part in workbook_rels.values()
            if kind == f"{office_rel}/sharedStrings"
            for item in read_xml(archive, part).iterfind("si", ns)
        ]
        for sheet in root.iterfind("sheets/sheet", ns):
            title = sheet.attrib["name"]
            if sheet.get("state") in {"hidden", "veryHidden"}:
                yield f"{title}: 非表示のシート"
            if INTERNAL_TERMS.search(title):
                yield f"{title}: 内部用のシート名"
            kind, part = workbook_rels[sheet.attrib[f"{{{office_rel}}}id"]]
            if kind != f"{office_rel}/worksheet":
                continue
            yield from inspect_worksheet(read_xml(archive, part), title, strings, ns, names)
            for kind, comment_part in relationships(archive, part).values():
                if kind == f"{office_rel}/comments":
                    for note in read_xml(archive, comment_part).iterfind("commentList/comment", ns):
                        yield f"{title}!{note.get('ref', '?')}: セルのメモ"
                elif kind == THREADED_COMMENT:
                    for comment in read_xml(archive, comment_part).iterfind(f"{{{THREADED_NS}}}threadedComment"):
                        yield f"{title}!{comment.get('ref', '?')}: セルのコメント"


def main() -> int:
    parser = argparse.ArgumentParser(description="PPTX の注記、ノート、負の寸法、スライドとノートの表現、"
                                                 "XLSX のコメント、メモ、非表示項目、内部用のシート名と注記、"
                                                 "両形式の敬称を検査します。")
    parser.add_argument("deck", type=Path, metavar="PPTX|XLSX")
    parser.add_argument("--names-file", required=True, type=Path, metavar="FILE",
                        help="UTF-8 の名前一覧。1行に1つの正式名称と、必要に応じてタブ区切りの別表記")
    args = parser.parse_args()
    workbook = args.deck.suffix.lower() == ".xlsx"
    try:
        lint = lint_workbook if workbook else lint_presentation
        findings = list(lint(args.deck, name_pattern(args.names_file)))
    except (OSError, ValueError, KeyError, TypeError, re.error, BadZipFile, RuntimeError) as error:
        print(f"deck_lint: {error}", file=sys.stderr)
        return 2
    if findings:
        print("\n".join(findings))
        return 1
    print("XLSX の検査に指摘はありません。" if workbook else "PPTX の検査5項目に指摘はありません。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
