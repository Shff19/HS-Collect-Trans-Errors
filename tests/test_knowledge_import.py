"""Research ingestion preserves evidence meaning and rejects unsafe input rows."""
import csv
import hashlib
import io
import json
import unittest
import zipfile
from unittest.mock import patch
from xml.sax.saxutils import escape

from collector.knowledge_import import DETAIL_HEADERS, LIVE_HEADERS, parse_csv, parse_jsonl, parse_workbook


LIVE_ROW = [
    "N1", "英语", "中文", "英→中", "术语误译", "金融术语", "金融", "equity",
    "正义", "股权", "领域不同导致词义选择错误。", "示例模型 (2025)", "研究论文 (2025)",
    "https://example.com/paper", "2025-06", "高", "严重", "类型重构", "v2.0", "现行",
]
DETAIL_ROW = [
    1, "2025-06", "英→中", "金融财会", "多模型对比", "术语", "术语误译", "重大",
    "equity", "正义", "股权", "领域不同导致词义选择错误。", "语言对错误模式", "模式整理",
    "https://example.com/taxonomy",
]


def csv_bytes(headers, rows, bom=False):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig" if bom else "utf-8")


def xlsx_bytes(sheets, formula=None):
    """Make minimal test fixtures using OOXML bytes; no source workbook is edited."""
    stream = io.BytesIO()
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    relns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        types = ['<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
                 '<Default Extension="xml" ContentType="application/xml"/>',
                 '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>']
        names, relationships = [], []
        for index, (name, rows) in enumerate(sheets, 1):
            names.append(f'<sheet name="{escape(name)}" sheetId="{index}" r:id="rId{index}"/>')
            relationships.append(f'<Relationship Id="rId{index}" Type="{relns}/worksheet" Target="worksheets/sheet{index}.xml"/>')
            types.append(f'<Override PartName="/xl/worksheets/sheet{index}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
            body = []
            for row_index, values in enumerate(rows, 1):
                cells = []
                for column_index, value in enumerate(values, 1):
                    number, letters = column_index, ""
                    while number:
                        number, rest = divmod(number - 1, 26)
                        letters = chr(65 + rest) + letters
                    address = letters + str(row_index)
                    if formula == (name, row_index, column_index):
                        cells.append(f'<c r="{address}"><f>1+1</f><v>2</v></c>')
                    elif value is not None:
                        cells.append(f'<c r="{address}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>')
                body.append(f'<row r="{row_index}">{"".join(cells)}</row>')
            archive.writestr(f"xl/worksheets/sheet{index}.xml",
                             f'<worksheet xmlns="{ns}"><sheetData>{"".join(body)}</sheetData></worksheet>')
        archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' + "".join(types) + '</Types>')
        archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="' + relns + '/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{ns}" xmlns:r="{relns}"><sheets>{"".join(names)}</sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(relationships) + '</Relationships>')
    return stream.getvalue()


class KnowledgeImportTests(unittest.TestCase):
    def test_jsonl_keeps_physical_rows_and_does_not_promote_non_observations(self):
        common = {"source": "two\u2028lines", "hypothesis": "output"}
        rows = [{**common, "entry_type": kind} for kind in ("statistical", "source_note", "unrecognized")]
        rows.extend([{**common, "instance_kind": "production"}, {**common, "hypothesis": {"text": "wrong shape"}}, common])
        content = "\r\n".join(json.dumps(row, ensure_ascii=False) for row in rows).encode("utf-8-sig")
        result = parse_jsonl(content, "eval.jsonl")
        self.assertEqual(result["summary"]["rows"], 6)
        self.assertEqual([row["row"] for row in result["errors"]], [3, 4, 5])
        self.assertEqual(result["summary"]["entry_types"], {"statistical": 1, "source_note": 1, "observed": 1})
        self.assertEqual(result["items"][-1]["source_text"], common["source"])
        self.assertEqual(result["items"][-1]["provenance"]["row"], 6)

    def test_live_header_at_row_one_keeps_provenance_and_pending(self):
        content = xlsx_bytes([("案例库", [list(LIVE_HEADERS) + ["入库版本", "状态"], LIVE_ROW])])
        result = parse_workbook(content, "C:\\private\\research.xlsx")
        self.assertEqual(result["summary"]["accepted"], 1)
        item = result["items"][0]
        self.assertEqual(item["entry_type"], "reconstructed")
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["source_status"], "现行")
        self.assertEqual(item["model_reported"], LIVE_ROW[11])
        self.assertNotIn("confirmed", item)
        self.assertEqual(item["pair"], "en>zh")
        self.assertEqual(item["original_pair"], "英→中")
        self.assertEqual(item["source_language_original"], "英语")
        self.assertEqual(item["provenance"], {"file": "research.xlsx", "sheet": "案例库", "row": 2,
                                               "file_sha256": hashlib.sha256(content).hexdigest()})

    def test_detail_header_at_row_two_ignores_summary_and_template(self):
        content = xlsx_bytes([
            ("统计总览", [["案例统计"], ["=COUNT(A:A)"]]),
            ("错误明细", [["明细表"], DETAIL_HEADERS, DETAIL_ROW]),
            ("增补模板", [DETAIL_HEADERS, DETAIL_ROW]),
        ])
        result = parse_workbook(content, "research.xlsx")
        self.assertEqual(result["summary"]["accepted"], 1)
        self.assertEqual(result["summary"]["ignored_sheets"], ["统计总览", "增补模板"])
        item = result["items"][0]
        self.assertEqual(item["entry_type"], "pattern")
        self.assertEqual(item["provenance"]["row"], 3)
        self.assertEqual(item["severity_original"], "重大")
        self.assertEqual(item["source_status"], "")

    def test_citation_types_are_distinct_and_all_require_review(self):
        kinds = ["逐字引用事实", "类型重构（矩阵扩展）", "统计结论", "逐字引用分类", "逐字引用+类型重构"]
        rows = []
        for index, citation in enumerate(kinds):
            row = list(LIVE_ROW[:18])
            row[0], row[17] = "N" + str(index), citation
            rows.append(row)
        result = parse_csv(csv_bytes(LIVE_HEADERS, rows, bom=True), "append.csv")
        self.assertEqual([item["entry_type"] for item in result["items"]],
                         ["reported", "reconstructed", "statistical", "pattern", "reconstructed"])
        self.assertEqual({item["status"] for item in result["items"]}, {"pending"})

    def test_compound_and_bidirectional_languages_are_not_guessed(self):
        rows = []
        for pair in ("英→西/中", "英⇄毛利语", "多语种"):
            row = list(DETAIL_ROW)
            row[2] = pair
            rows.append(row)
        result = parse_csv(csv_bytes(DETAIL_HEADERS, rows), "append.csv")
        for item, original in zip(result["items"], rows):
            self.assertEqual(item["source_lang"], "unknown")
            self.assertEqual(item["target_lang"], "unknown")
            self.assertEqual(item["pair"], original[2])

    def test_simple_low_resource_pair_gets_codes(self):
        row = list(DETAIL_ROW)
        row[2] = "卡纳达语→英"
        item = parse_csv(csv_bytes(DETAIL_HEADERS, [row]), "append.csv")["items"][0]
        self.assertEqual((item["source_lang"], item["target_lang"], item["pair"]), ("kn", "en", "kn>en"))

    def test_reported_does_not_convert_general_example_or_metric(self):
        rows = []
        for source, model in (("equity", "Google Translate"), ("equity", "通用示例"), ("总体准确率", "DeepL")):
            row = list(DETAIL_ROW)
            row[4], row[8], row[12] = model, source, "行业报告"
            rows.append(row)
        result = parse_csv(csv_bytes(DETAIL_HEADERS, rows), "append.csv")
        self.assertEqual([item["entry_type"] for item in result["items"]],
                         ["reported", "reconstructed", "statistical"])

    def test_invalid_required_field_url_and_formula_are_row_errors(self):
        rows = [list(DETAIL_ROW) for _ in range(4)]
        rows[0][8] = ""
        rows[1][14] = "https://"
        rows[2][9] = "=1+1"
        result = parse_csv(csv_bytes(DETAIL_HEADERS, rows), "append.csv")
        self.assertEqual(result["summary"]["accepted"], 1)
        self.assertEqual(result["summary"]["rejected"], 3)
        self.assertEqual([error["row"] for error in result["errors"]], [2, 3, 4])
        self.assertIn("必填", result["errors"][0]["message"])
        self.assertIn("HTTP", result["errors"][1]["message"])
        self.assertIn("公式", result["errors"][2]["message"])

    def test_actual_xlsx_formula_is_rejected_without_using_cached_result(self):
        content = xlsx_bytes([("错误明细", [DETAIL_HEADERS, DETAIL_ROW, DETAIL_ROW])],
                             formula=("错误明细", 2, 10))
        result = parse_workbook(content, "research.xlsx")
        self.assertEqual(result["summary"]["accepted"], 1)
        self.assertEqual(result["errors"][0]["row"], 2)
        self.assertIn("公式", result["errors"][0]["message"])

    def test_input_and_archive_limits_are_enforced(self):
        valid = csv_bytes(DETAIL_HEADERS, [DETAIL_ROW, DETAIL_ROW])
        with patch("collector.knowledge_import.MAX_FILE_BYTES", 10):
            with self.assertRaisesRegex(ValueError, "20 MiB"):
                parse_csv(valid, "append.csv")
        with patch("collector.knowledge_import.MAX_ROWS", 1):
            with self.assertRaisesRegex(ValueError, "20,000"):
                parse_csv(valid, "append.csv")
        content = xlsx_bytes([("错误明细", [DETAIL_HEADERS, DETAIL_ROW])])
        with patch("collector.knowledge_import.MAX_EXPANDED_BYTES", 10):
            with self.assertRaisesRegex(ValueError, "80 MiB"):
                parse_workbook(content, "research.xlsx")

    def test_dtd_xml_and_malformed_input_are_rejected(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("xl/workbook.xml", '<!DOCTYPE x [<!ENTITY a "boom">]><x/>')
        with self.assertRaisesRegex(ValueError, "实体"):
            parse_workbook(stream.getvalue(), "research.xlsx")
        with self.assertRaisesRegex(ValueError, "压缩包"):
            parse_workbook(b"not xlsx", "research.xlsx")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            parse_csv(b"\xff", "append.csv")

    def test_missing_or_duplicate_headers_and_invalid_citation_fail_explicitly(self):
        with self.assertRaisesRegex(ValueError, "表头"):
            parse_csv(b"not,a,case,table\n1,2,3,4", "append.csv")
        with self.assertRaisesRegex(ValueError, "重复"):
            parse_csv(csv_bytes(list(DETAIL_HEADERS) + ["编号"], [DETAIL_ROW]), "append.csv")
        row = list(LIVE_ROW[:18])
        row[17] = "来源未说明"
        result = parse_csv(csv_bytes(LIVE_HEADERS, [row]), "append.csv")
        self.assertEqual(result["summary"]["accepted"], 0)
        self.assertIn("引用性质", result["errors"][0]["message"])


if __name__ == "__main__":
    unittest.main()
