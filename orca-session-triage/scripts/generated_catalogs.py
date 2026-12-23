"""Recognize gettext output without discarding edits to translations."""

from ast import literal_eval
from dataclasses import dataclass
from gettext import GNUTranslations
from io import BytesIO
from pathlib import Path
import re
from struct import error as StructError

CATALOG_PATH = re.compile(r"(?:.*/)?locale/[^/]+/LC_MESSAGES/[^/]+\.(po|mo)\Z")
FIELD = re.compile(r'(msgctxt|msgid|msgid_plural|msgstr(?:\[\d+\])?)\s+(".*")\Z')
TEMPLATE_COMMENTS = frozenset({
    "# SOME DESCRIPTIVE TITLE.",
    "# Copyright (C) YEAR THE PACKAGE'S COPYRIGHT HOLDER",
    "# This file is distributed under the same license as the PACKAGE package.",
    "# FIRST AUTHOR <EMAIL@ADDRESS>, YEAR.",
})
TEMPLATE_FIELDS = {
    "Project-Id-Version": "PACKAGE VERSION",
    "Report-Msgid-Bugs-To": "",
    "PO-Revision-Date": "YEAR-MO-DA HO:MI+ZONE",
    "Last-Translator": "FULL NAME <EMAIL@ADDRESS>",
    "Language-Team": "LANGUAGE <LL@li.org>",
    "MIME-Version": "1.0",
    "Content-Type": "text/plain; charset=UTF-8",
    "Content-Transfer-Encoding": "8bit",
}


@dataclass(frozen=True)
class Catalog:
    header: dict[str, str]
    header_comments: tuple[str, ...]
    translations: dict[tuple[str, str, str], tuple[tuple[tuple[str, str], ...], tuple[str, ...], bool]]

    def generated_template(self) -> bool:
        return (not self.translations and "# SOME DESCRIPTIVE TITLE." in self.header_comments
                and self.header.get("Last-Translator") == TEMPLATE_FIELDS["Last-Translator"]
                and set(self.header_comments).issubset(TEMPLATE_COMMENTS)
                and all(value == TEMPLATE_FIELDS.get(name, value) for name, value in self.header.items())
                and set(self.header).issubset(TEMPLATE_FIELDS.keys() | {"Language", "Plural-Forms"}))


def parse_catalog(source: str) -> Catalog:
    header: dict[str, str] = {}
    header_comments: tuple[str, ...] = ()
    translations = {}
    seen = set()
    for block in re.split(r"\n[ \t]*\n", source):
        fields: dict[str, str] = {}
        comments = []
        key = ""
        fuzzy = False
        for raw in block.splitlines():
            line = raw.removeprefix("#~ ").strip()
            if line == "#" or line.startswith(("#:", "#.", "#|", "#~|")):
                continue
            if line.startswith("#,"):
                fuzzy = "fuzzy" in {item.strip() for item in line[2:].split(",")}
                continue
            if line.startswith("# "):
                comments.append(line)
                continue
            if match := FIELD.fullmatch(line):
                key, value = match.groups()
                if key in fields:
                    raise ValueError("duplicate gettext field")
                fields[key] = literal_eval(value)
            elif key and line.startswith('"') and line.endswith('"'):
                fields[key] += literal_eval(line)
            elif line:
                raise ValueError("unrecognized gettext catalog line")
        if not fields and not comments:
            continue
        translations_by_form = tuple(sorted((field, value) for field, value in fields.items()
                                            if field.startswith("msgstr")))
        if "msgid" not in fields or not translations_by_form:
            raise ValueError("incomplete gettext message")
        identity = (fields.get("msgctxt", ""), fields["msgid"], fields.get("msgid_plural", ""))
        if identity in seen:
            raise ValueError("duplicate gettext message")
        seen.add(identity)
        if identity == ("", "", ""):
            if "msgstr" not in fields:
                raise ValueError("invalid gettext header")
            header_comments = tuple(comments)
            for line in fields["msgstr"].splitlines():
                field, sep, value = line.partition(":")
                if not sep or field in header:
                    raise ValueError("invalid gettext header")
                if field != "POT-Creation-Date":
                    header[field] = value.strip()
        elif comments or any(value for _, value in translations_by_form):
            translations[identity] = (translations_by_form, tuple(comments), fuzzy)
    if not seen:
        raise ValueError("empty gettext catalog")
    return Catalog(header, header_comments, translations)


def generated_po(file: Path, previous: str | None, indexed: str | None) -> bool:
    try:
        current = parse_catalog(file.read_text(encoding="utf-8"))
        if previous is None:
            return current.generated_template()
        expected = parse_catalog(previous)
        return current == expected and (indexed is None or parse_catalog(indexed) == expected)
    except (OSError, SyntaxError, TypeError, ValueError):
        return False


def compiled_mo(file: Path, source: Path, indexed: bytes | None = None) -> bool:
    try:
        catalog = parse_catalog(source.read_text(encoding="utf-8"))
        expected: dict[str | tuple[str, int], str] = {}
        for (context, message, _), (values, _, _) in catalog.translations.items():
            key = f"{context}\x04{message}" if context else message
            for form, translation in values:
                identifier = key if form == "msgstr" else (key, int(form[7:-1]))
                expected[identifier] = translation
        with file.open("rb") as stream:
            compiled = [GNUTranslations(stream)]
        if indexed is not None:
            compiled.append(GNUTranslations(BytesIO(indexed)))
        translations = [getattr(entry, "_catalog", None) for entry in compiled]
        return all(isinstance(values, dict) and all(key == "" or expected.get(key) == value
                                                    for key, value in values.items())
                   for values in translations)
    except (OSError, LookupError, SyntaxError, ValueError, StructError):
        return False
