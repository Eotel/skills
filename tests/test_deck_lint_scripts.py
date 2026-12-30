from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

SCRIPT = Path(__file__).resolve().parents[1] / "natural-japanese/scripts/deck_lint.py"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_R = "http://schemas.openxmlformats.org/package/2006/relationships"
THREADED = "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments"
NAMES = "架空テスト工業株式会社\t架空テスト工業\tFictionalTest Industries\n"


def xml_part(root: str, shapes: str) -> str:
    return f'<p:{root} xmlns:a="{A}" xmlns:p="{P}"><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:{root}>'


def text_shape(*runs: str, placeholder: str = "") -> str:
    properties = f'<p:nvSpPr><p:nvPr><p:ph type="{placeholder}"/></p:nvPr></p:nvSpPr>' if placeholder else ""
    text = "".join(f"<a:r><a:t>{run}</a:t></a:r>" for run in runs)
    return f"<p:sp>{properties}<p:txBody><a:p>{text}</a:p></p:txBody></p:sp>"


def lint_package(filename: str, parts: dict[str, str]) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        names = root / "names.txt"
        names.write_text(NAMES, encoding="utf-8")
        document = root / filename
        with ZipFile(document, "w") as archive:
            for path, xml in parts.items():
                archive.writestr(path, xml)
        return subprocess.run([sys.executable, str(SCRIPT), "--names-file", str(names), str(document)],
                              text=True, capture_output=True, check=False)


class DeckLintTests(unittest.TestCase):
    def lint(self, slides: str, notes: str) -> subprocess.CompletedProcess[str]:
        return lint_package("deck.pptx", {
            "ppt/slides/slide1.xml": xml_part("sld", slides),
            "ppt/notesSlides/notesSlide1.xml": xml_part("notes", notes),
        })

    def test_reports_four_checks_with_a_part_location_and_exit_one(self) -> None:
        result = self.lint(
            text_shape("　※", "注記") + text_shape("FictionalTest ", "Industries への提案")
            + '<p:cxnSp><p:spPr><a:xfrm><a:ext cx="1" cy="-502920"/></a:xfrm></p:spPr></p:cxnSp>',
            text_shape("提出前のメモ", placeholder="body"),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        for item in ("※", "ノート", 'cy="-502920"', "様", "ppt/slides/slide1.xml", "ppt/notesSlides/notesSlide1.xml"):
            self.assertIn(item, result.stdout)

    def test_reports_system_actions_in_everyday_verbs_on_slides_and_notes(self) -> None:
        # 12/02: the Numazu Day 1 slides, edited in PowerPoint, used these verbs for system actions.
        result = self.lint(text_shape("結果をメールで送ります。", "データの受け渡しを確認します。"),
                           text_shape("画面でログを見ます。", placeholder="body"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ppt/slides/slide1.xml: 見直し候補 [system-send] 送り", result.stdout)
        self.assertIn("ppt/notesSlides/notesSlide1.xml: 見直し候補 [system-view] 見ま", result.stdout)
        self.assertIn("送信する", result.stdout)
        self.assertNotIn("system-pass", result.stdout)

    def test_allows_qualified_names_nonnegative_sizes_and_notes_slide_numbers(self) -> None:
        result = self.lint(
            text_shape("架空テスト工業株式会社", " 様") + text_shape("参照先は FictionalTest Industries様です。")
            + '<p:cxnSp><p:spPr><a:xfrm><a:ext cx="0" cy="2"/></a:xfrm></p:spPr></p:cxnSp>',
            text_shape("1", placeholder="sldNum") + text_shape("　", placeholder="body"),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class WorkbookLintTests(unittest.TestCase):
    def lint(self, estimate: str, schedule: str, *, internal: bool = False) -> subprocess.CompletedProcess[str]:
        schedule_name = 'name="工程リスト（社内）" state="veryHidden"' if internal else 'name="工程リスト"'
        parts = {
            "xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>'
                               '<sheet name="見積書" sheetId="2" r:id="rId1"/>'
                               f'<sheet {schedule_name} sheetId="1" r:id="rId2"/>'
                               '</sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{PACKAGE_R}">'
                                         f'<Relationship Id="rId1" Type="{R}/worksheet" Target="worksheets/sheet2.xml"/>'
                                         f'<Relationship Id="rId2" Type="{R}/worksheet" Target="/xl/worksheets/sheet1.xml"/>'
                                         f'<Relationship Id="rId3" Type="{R}/sharedStrings" Target="sharedStrings.xml"/>'
                                         '</Relationships>',
            "xl/sharedStrings.xml": f'<sst xmlns="{S}"><si><r><t>前</t></r><r><t>提：暫定金額</t></r></si>'
                                    '<si><t>架空テスト工業株式会社 様</t></si></sst>',
            "xl/worksheets/sheet2.xml": f'<worksheet xmlns="{S}">{estimate}</worksheet>',
            "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{S}">{schedule}</worksheet>',
        }
        if internal:
            parts.update({
                "xl/worksheets/_rels/sheet2.xml.rels": f'<Relationships xmlns="{PACKAGE_R}">'
                    f'<Relationship Id="legacy" Type="{R}/comments" Target="../comments/comment1.xml"/>'
                    '<Relationship Id="thread" Type="http://schemas.microsoft.com/office/2017/10/relationships/threadedComment" '
                    'Target="../threadedComments/threadedComment1.xml"/></Relationships>',
                "xl/comments/comment1.xml": f'<comments xmlns="{S}"><commentList>'
                    '<comment ref="E1" authorId="0"><text><t>確認中</t></text></comment></commentList></comments>',
                "xl/threadedComments/threadedComment1.xml": f'<ThreadedComments xmlns="{THREADED}">'
                    '<threadedComment ref="F1"><text>要確認</text></threadedComment></ThreadedComments>',
            })
        return lint_package("estimate.xlsx", parts)

    def test_reports_internal_material_and_honorific_with_locations_and_exit_one(self) -> None:
        result = self.lint(
            '<cols><col min="26" max="28" hidden="true"/></cols><sheetData><row r="1" hidden="1">'
            '<c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>　※メモ：確認中</t></is></c>'
            '<c r="C1" t="str"><f>"仮定：暫定"</f><v>仮定：暫定</v></c>'
            '<c r="D1" t="inlineStr"><is><t>架空テスト工業株式会社</t></is></c>'
            '<c r="G1" t="inlineStr"><is><t>公開用の表題&#10;【前提】暫定</t></is></c>'
            '<c r="H1" t="inlineStr"><is><t>注）未確認：数量</t></is></c></row>'
            '<row r="2" hidden="true"/><row r="4" hidden="1"/></sheetData>',
            '<sheetData/>',
            internal=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        for finding in (
            "工程リスト（社内）: 非表示のシート",
            "工程リスト（社内）: 内部用のシート名",
            "見積書: 非表示の列 Z–AB",
            "見積書: 非表示の行 1–2",
            "見積書: 非表示の行 4",
            "見積書!A1: 内部用の注記 前提：暫定金額",
            "見積書!B1: 内部用の注記 ※メモ：確認中",
            "見積書!C1: 内部用の注記 仮定：暫定",
            "見積書!D1: 「様」が続かない名前",
            "見積書!E1: セルのメモ",
            "見積書!F1: セルのコメント",
            "見積書!G1: 内部用の注記 【前提】暫定",
            "見積書!H1: 内部用の注記 注）未確認：数量",
        ):
            self.assertIn(finding, result.stdout)

    def test_accepts_clean_estimate_and_schedule(self) -> None:
        result = self.lint(
            '<cols><col min="2" max="3" hidden="false"/></cols><sheetData><row r="1" hidden="0">'
            '<c r="A1" t="s"><v>1</v></c><c r="B1"><v>1000</v></c>'
            '<c r="C1" t="inlineStr"><is><t>メモリ32GB</t></is></c></row></sheetData>',
            '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>作業前提を確認</t></is></c></row></sheetData>',
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
