"""Behavior tests for data-model-review/scripts/model_decisions.py; Jev is the only fake."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "data-model-review/scripts/model_decisions.py"
SPEC = importlib.util.spec_from_file_location("model_decisions", SCRIPT)
assert SPEC and SPEC.loader
model_decisions = importlib.util.module_from_spec(SPEC)
sys.modules["model_decisions"] = model_decisions
SPEC.loader.exec_module(model_decisions)

GIT_ENV = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
HEADER = "| モデル | 根拠 | なくした場合 | ほかの形 |\n| --- | --- | --- | --- |\n"
GOOD = {"request": 0.9, "measured": 0.0, "used": 0.1, "loss": 0.9, "compared": 0.9}
BASE = "from django.db import models\n\n\nclass Book(models.Model):\n    title = models.TextField()\n"


class ModelDecisionsTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit({"library/models.py": BASE})
        self.git("switch", "-q", "-c", "topic")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=GIT_ENV, capture_output=True)

    def commit(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text), encoding="utf-8")
            self.git("add", name)
        self.git("commit", "-q", "-m", "change")

    def check(self, body: str, answers: dict[str, float] | Exception | None = None) -> tuple[int, str]:
        path = self.repo.parent / "body.md"
        path.write_text(body, encoding="utf-8")
        judge = mock.Mock(side_effect=answers) if isinstance(answers, Exception) else mock.Mock(
            return_value=answers or GOOD)
        output = io.StringIO()
        with mock.patch.object(model_decisions, "ask_jev", judge), \
             mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test"}), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = model_decisions.main(["check", str(path), "--repo-dir", str(self.repo), "--base", "main", "--jev"])
        return status, output.getvalue()

    def test_an_added_model_needs_a_row_with_a_citation(self) -> None:
        self.commit({"library/models.py": BASE + "\n\nclass Loan(models.Model):\n    due = models.DateField()\n"})
        self.assertEqual(self.check("## 変更\n")[0], 1)
        status, output = self.check(HEADER + "| `Loan` | 現行にある | 貸出を記録できない | 列では足りない |\n")
        self.assertEqual(status, 1)
        self.assertIn("「根拠」", output)
        self.assertEqual(self.check(HEADER + "| `Loan` | LIB-3で依頼された | 貸出を記録できない | 列では足りない |\n")[0], 0)

    def test_a_named_model_must_weigh_text_choices(self) -> None:
        self.commit({"library/models.py": BASE + "\n\nclass Genre(models.Model):\n    name = models.TextField()\n"})
        row = "| `Genre` | 要望（LIB-4） | 分類を追加できない | {} |\n"
        self.assertEqual(self.check(HEADER + row.format("列では足りない"))[0], 1)
        self.assertEqual(self.check(HEADER + row.format("管理者が追加するため TextChoices にしない"))[0], 0)

    def test_models_in_a_design_document_are_checked(self) -> None:
        self.commit({"docs/data-models/target.md": "| モデル | 列 |\n| --- | --- |\n| Seat（座席） | floor |\n"
                     "| `Room`、`Floor` | `code`、`name` |\n"})
        body = HEADER + "".join(f"| `{name}` | 340 件 | 座席を予約できない | 列では足りない |\n"
                                for name in ("Seat", "Room", "Floor"))
        status, output = self.check(body)
        self.assertEqual(status, 1)
        self.assertNotIn("Seat", output)
        self.assertIn("Room", output)
        self.assertIn("Floor", output)

    def test_django_models_are_told_apart_from_other_classes(self) -> None:
        self.commit({"library/models.py": BASE, "loans/models.py": """
            from pydantic import BaseModel as PydanticModel
            from rest_framework import serializers

            from core.base import BaseModel


            class Loan(BaseModel):
                pass


            class LoanSummary(PydanticModel):
                total: int


            class LoanSerializer(serializers.Serializer):
                due = serializers.DateField()
            """, "archive/models.py": BASE})
        status, output = self.check("")
        self.assertEqual(status, 1)
        self.assertIn("Loan（", output)
        self.assertIn("Book（archive/models.py）", output)
        self.assertNotIn("LoanSummary", output)
        self.assertNotIn("LoanSerializer", output)

    def test_an_example_in_a_code_block_is_not_a_decision(self) -> None:
        self.commit({"loans/models.py": BASE})
        row = HEADER + "| `Book` | 要望（LIB-5） | 登録できない | 列では足りない |\n"
        self.assertEqual(self.check(f"```markdown\n{row}```\n")[0], 1)
        self.assertEqual(self.check(row)[0], 0)

    def test_moving_a_model_or_adding_an_abstract_base_needs_no_row(self) -> None:
        self.commit({"library/models.py": "", "library/models/book.py": BASE, "library/models/base.py": """
            from django.db import models


            class Stamped(models.Model):
                created = models.DateTimeField()

                class Meta:
                    abstract = True
            """})
        self.assertEqual(self.check("")[0], 0)

    def test_jev_decides_whether_the_reasons_are_reasons(self) -> None:
        self.commit({"library/models.py": BASE + "\n\nclass Loan(models.Model):\n    due = models.DateField()\n"})
        body = HEADER + "| `Loan` | 現行の `docs/old.md` にある | 困る | 列では足りない |\n"
        status, output = self.check(body, {**GOOD, "request": 0.1})
        self.assertEqual(status, 1)
        self.assertIn("「根拠」が理由になっていない", output)
        status, output = self.check(body, {**GOOD, "loss": 0.5})
        self.assertEqual(status, 0)
        self.assertIn("note:", output)
        self.assertEqual(self.check(body, model_decisions.Undecided("timeout"))[0], 2)

    def test_a_malformed_key_is_not_printed(self) -> None:
        with self.assertRaises(model_decisions.Undecided) as raised:
            model_decisions.ask_jev("Loan", dict.fromkeys(model_decisions.CELLS, "x"), "secret\nkey")
        self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
