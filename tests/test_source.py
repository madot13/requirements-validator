import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from docx import Document as WordDocument
from openpyxl import Workbook

from validator.source import read_document


class DocumentFormats(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_docx_keeps_paragraphs_and_tables_in_order(self):
        path = self.directory / "ТЗ.DOCX"
        word = WordDocument()
        word.core_properties.title = "Выдача пропуска"
        word.add_paragraph("Заявка\nсодержит номер.")
        table = word.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Ф-1"
        table.cell(0, 1).text = "Сохранить номер"
        word.add_paragraph("Уведомить заявителя.")
        word.save(path)

        document = read_document(path)
        self.assertEqual("Выдача пропуска", document.title)
        self.assertEqual(
            ("абзац 1, строка 1 — абзац 1, строка 2", "Заявка\nсодержит номер."),
            document.quote(1, 2),
        )
        self.assertEqual(("таблица 1, строка 1", "Ф-1 | Сохранить номер"), document.quote(3, 3))
        self.assertEqual(("абзац 2, строка 1", "Уведомить заявителя."), document.quote(4, 4))

    def test_xlsx_keeps_sheet_names_and_skipped_row_numbers(self):
        path = self.directory / "ТЗ.xlsx"
        workbook = Workbook()
        workbook.active.title = "Требования"
        workbook.active["A3"] = "Ф-1"
        workbook.active["C3"] = "Сохранить номер"
        workbook.create_sheet("Приёмка").append(["Ф-1", "Проверить номер", 0])
        workbook.save(path)
        workbook.close()

        document = read_document(path)
        self.assertEqual("ТЗ", document.title)
        self.assertEqual(("лист «Требования», строка 3", "Ф-1 |  | Сохранить номер"), document.quote(1, 1))
        self.assertEqual(("лист «Приёмка», строка 1", "Ф-1 | Проверить номер | 0"), document.quote(2, 2))

    def test_delimited_rows_and_markdown_extension(self):
        files = {
            "ТЗ.csv": (
                'ID;Текст\nФ-1;"строка первая\nстрока вторая"\n',
                ("строки 2–3", "Ф-1 | строка первая строка вторая"),
            ),
            "ТЗ.tsv": (
                "ID\tТекст\nФ-1\tОтправить ответ\n",
                ("строка 2", "Ф-1 | Отправить ответ"),
            ),
            "ТЗ.markdown": (
                "# ТЗ\nФ-1. Отправить ответ\n",
                ("строка 2", "Ф-1. Отправить ответ"),
            ),
        }
        for name, (content, expected) in files.items():
            with self.subTest(name=name):
                path = self.directory / name
                path.write_text(content, encoding="utf-16" if name.endswith(".tsv") else "utf-8")
                self.assertEqual(expected, read_document(path).quote(2, 2))

    def test_invalid_office_file_has_a_readable_error(self):
        for extension in ("docx", "xlsx"):
            with self.subTest(extension=extension):
                path = self.directory / f"invalid.{extension}"
                path.write_bytes(b"not an Office document")
                self.assertRaisesRegex(ValueError, extension.upper(), read_document, path)
