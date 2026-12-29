"""Local classification must retain uncertainty and usable review guidance."""
import unittest

from collector.taxonomy import (
    ALIASES, MITIGATION_LAYERS, PAIR_ALIASES, RECOMMENDED_LAYERS, TAXONOMY,
    TAXONOMY_NOTE, TAXONOMY_VERSION, classify, classify_case, recommended_layers,
)


class TaxonomyTests(unittest.TestCase):
    def test_catalog_is_seven_local_dimensions_with_unique_subtypes(self):
        self.assertEqual(len(TAXONOMY), 46)
        self.assertEqual(len({item["code"] for item in TAXONOMY}), len(TAXONOMY))
        self.assertEqual({item["dimension"] for item in TAXONOMY}, {
            "准确性", "语言规范", "术语", "风格", "区域规范", "受众适配", "设计与标记",
        })
        self.assertEqual(TAXONOMY_VERSION, "local_mapping_v2")
        self.assertIn("本地映射", TAXONOMY_NOTE)
        for item in TAXONOMY:
            self.assertEqual(set(item), {"code", "dimension", "label", "definition", "check", "limitations"})
            self.assertTrue(all(isinstance(value, str) and value for value in item.values()))
            self.assertIn("不自动判错或改写译文", item["limitations"])
            layers = recommended_layers(item["code"])
            self.assertTrue(layers and set(layers) <= set(MITIGATION_LAYERS))
        self.assertEqual(set(RECOMMENDED_LAYERS), {item["code"] for item in TAXONOMY})

    def test_llm_specific_subtypes_and_aliases_map_cleanly(self):
        cases = [
            ("准确性", "指令泄漏", "accuracy.instruction_leakage"),
            ("", "conversational_filler", "accuracy.instruction_leakage"),
            ("准确性", "过度拒答", "accuracy.refusal"),
            ("", "repetition_loop", "accuracy.repetition_loop"),
            ("准确性", "过度润色", "accuracy.over_polishing"),
            ("语言规范", "简繁混杂", "language.script_variant"),
            ("风格", "跨句指代", "style.context_coherence"),
        ]
        for l1, l2, expected in cases:
            with self.subTest(l1=l1, l2=l2):
                result = classify(l1, l2)
                self.assertFalse(result["unmapped"])
                self.assertEqual(result["taxonomy_code"], expected)

    def test_every_canonical_subtype_round_trips_under_its_dimension(self):
        for item in TAXONOMY:
            with self.subTest(code=item["code"]):
                result = classify(item["dimension"], item["label"])
                self.assertFalse(result["unmapped"])
                self.assertEqual(result["taxonomy_code"], item["code"])
                self.assertEqual(result["label"], item["label"])

    def test_original_dimensions_are_named_explicitly_in_local_mapping(self):
        self.assertEqual(classify("流畅性", "语法")["dimension"], "语言规范")
        self.assertEqual(classify("真实性", "性别偏见")["dimension"], "受众适配")
        self.assertEqual(classify("设计", "编码")["dimension"], "设计与标记")

    def test_reference_aliases_are_explicit_and_target_existing_codes(self):
        codes = {item["code"] for item in TAXONOMY}
        self.assertTrue(set(ALIASES.values()) <= codes)
        expected = {
            "时态误用": "language.grammar", "复合词错误": "language.grammar",
            "复合动词": "language.grammar", "语序": "language.grammar",
            "被动语态": "language.grammar", "双数形式": "language.grammar", "SOV语序": "language.grammar",
            "数字错误": "accuracy.mistranslation", "概念不对等": "accuracy.mistranslation",
            "数字体系": "locale.number_currency", "数字格式": "locale.number_currency",
            "货币格式": "locale.number_currency", "数字表达": "locale.number_currency",
            "区域变体缺失": "locale.language_coverage", "区域变体": "locale.language_coverage",
            "外来语音译": "terminology.mistranslation", "汉字词误用": "terminology.mistranslation",
            "术译误译": "terminology.mistranslation", "姓名转写": "terminology.named_entity",
            "拼写/转写": "language.spelling", "长音符号": "language.spelling",
            "过度简写": "accuracy.omission", "缩写处理": "terminology.abbreviation",
        }
        for label, code in expected.items():
            with self.subTest(label=label):
                self.assertEqual(classify("", label)["taxonomy_code"], code)
                self.assertIn(label, classify("", label)["classification_basis"])

    def test_unknown_fine_label_is_preserved_instead_of_coarse_fallback(self):
        result = classify("术语", "新造的合同限定范围错误")
        self.assertTrue(result["unmapped"])
        self.assertEqual(result["taxonomy_code"], "")
        self.assertEqual(result["dimension"], "术语")
        self.assertEqual(result["label"], "新造的合同限定范围错误")

    def test_dimension_conflict_stays_unmapped_with_original_labels(self):
        result = classify("术语", "语法")
        self.assertTrue(result["unmapped"])
        self.assertEqual(result["dimension"], "术语")
        self.assertEqual(result["label"], "语法")
        self.assertIn("冲突", result["classification_basis"])

    def test_unknown_first_label_is_recorded_when_second_is_recognized(self):
        result = classify("原库自定义第一维", "术语不一致")
        self.assertFalse(result["unmapped"])
        self.assertEqual(result["taxonomy_code"], "terminology.inconsistent")
        self.assertIn("原库自定义第一维", result["classification_basis"])

    def test_second_library_coarse_labels_do_not_invent_specific_subtypes(self):
        result = classify("增译/幻觉", "")
        self.assertTrue(result["unmapped"])
        self.assertEqual(result["label"], "增译/幻觉")
        self.assertEqual(result["dimension"], "准确性")
        self.assertEqual(classify("增译/幻觉", "添加")["taxonomy_code"], "accuracy.addition")
        self.assertEqual(classify("数字·单位·日期错误", "度量单位")["taxonomy_code"], "locale.units")
        self.assertEqual(classify("语气·礼貌·正式度错误", "语气生硬")["taxonomy_code"], "style.tone")

    def test_second_library_unambiguous_coarse_categories_have_review_basis(self):
        expected = {
            "术语误译": "terminology.mistranslation", "语境理解偏差": "accuracy.mistranslation",
            "文化适配错误": "audience.cultural_appropriateness", "漏译": "accuracy.omission",
            "性别·偏见错误": "audience.gender_bias", "习语·隐喻直译": "accuracy.culture_term",
            "品牌·专名误译": "terminology.named_entity",
        }
        for label, code in expected.items():
            with self.subTest(label=label):
                result = classify(label, "")
                self.assertEqual(result["taxonomy_code"], code)
                self.assertIn("粗类", result["classification_basis"])

    def test_case_mapping_is_a_suggestion_and_keeps_combined_classes_unmapped(self):
        self.assertEqual(classify_case("negation")["taxonomy_code"], "accuracy.negation_logic")
        self.assertIn("不改变原案例或译文", classify_case("mistranslation")["classification_basis"])
        for name in ("numbers", "grammar", "style", "cultural", "formatting", "other"):
            with self.subTest(name=name):
                result = classify_case(name)
                self.assertTrue(result["unmapped"])
                self.assertIn(name, result["classification_basis"])
        self.assertEqual(classify_case("unknown_custom_code")["label"], "unknown_custom_code")

    def test_blank_unknown_and_punctuation_variants_are_safe(self):
        result = classify(None, None)
        self.assertTrue(result["unmapped"])
        self.assertEqual(result["label"], "")
        self.assertEqual(classify("", " 拼写／转写 ")["taxonomy_code"], "language.spelling")
        self.assertTrue(classify("准确性", "部分误译待确认")["unmapped"])
        self.assertEqual(classify("", "language.grammar")["taxonomy_code"], "language.grammar")

    def test_guidance_retains_context_requirements_and_evidence_limits(self):
        items = {item["code"]: item for item in TAXONOMY}
        self.assertIn("术语表", items["terminology.mistranslation"]["limitations"])
        self.assertIn("地区", items["locale.date"]["limitations"])
        self.assertIn("上下文", items["accuracy.negation_logic"]["limitations"])
        self.assertIn("不能由个案数量推导错误率", items["accuracy.overall_quality"]["limitations"])
        self.assertIn("原文错误不能自动归因", items["audience.fact"]["limitations"])

    def test_reference_fine_labels_only_map_under_their_exact_first_label(self):
        expected = {
            ("术语误译", "一致性"): "terminology.inconsistent",
            ("术语误译", "领域术语"): "terminology.mistranslation",
            ("数字·单位·日期错误", "金额亿/百万"): "accuracy.mistranslation",
            ("性别·偏见错误", "代词默认"): "audience.gender_bias",
            ("性别·偏见错误", "女医生默认男"): "audience.gender_bias",
            ("漏译", "给药频次"): "accuracy.omission",
            ("语境理解偏差", "否定弱化"): "accuracy.negation_logic",
            ("增译/幻觉", "编造增译"): "accuracy.hallucination",
            ("语气·礼貌·正式度错误", "敬语"): "style.register",
        }
        self.assertEqual(PAIR_ALIASES, expected)
        for (l1, l2), code in expected.items():
            with self.subTest(l1=l1, l2=l2):
                result = classify(l1, l2)
                self.assertFalse(result["unmapped"])
                self.assertEqual(result["taxonomy_code"], code)
                self.assertIn("精确组合", result["classification_basis"])
                self.assertIn(l1, result["classification_basis"])
                self.assertIn(l2, result["classification_basis"])
                self.assertTrue(classify("", l2)["unmapped"])
                self.assertTrue(classify("其他自定义一级", l2)["unmapped"])

    def test_quantity_error_is_not_silently_treated_as_regional_format(self):
        result = classify("数字·单位·日期错误", "金额亿/百万")
        self.assertEqual(result["dimension"], "准确性")
        self.assertIn("数值含义", result["classification_basis"])
        self.assertIn("不按地区格式", result["classification_basis"])
        ambiguous = classify("数字·单位·日期错误", "重量单位")
        self.assertTrue(ambiguous["unmapped"])
        self.assertEqual(ambiguous["label"], "重量单位")
        self.assertEqual(ambiguous["dimension"], "数字·单位·日期错误")
        self.assertIn("不能区分", ambiguous["classification_basis"])

    def test_pair_aliases_do_not_use_text_similarity_or_expand_to_other_dimensions(self):
        for l1, l2 in (
            ("术语", "一致性"), ("风格", "一致性"), ("误译", "给药频次"),
            ("准确性", "给药频次"), ("漏译", "给药频次变化"),
            ("数字·单位·日期错误", "金额亿 / 百万"),
            ("性别·偏见错误", "代词默认需要人工判断"),
        ):
            with self.subTest(l1=l1, l2=l2):
                result = classify(l1, l2)
                self.assertTrue(result["unmapped"])
                self.assertEqual(result["label"], l2)
                self.assertEqual(result["dimension"], l1)


if __name__ == "__main__":
    unittest.main()
