import test from "node:test";
import assert from "node:assert/strict";
import {
  normalized,
  isGroundedInText,
  safeCsvCell,
  stripPreview,
  createProductionRecord,
  validateDetector,
  evaluateDetector,
  dryRunDetector,
  benchmarkDetectors,
  generateChallengeSeeds,
} from "./rulesEngine";

test("normalized collapses mixed unicode whitespace consistently", () => {
  assert.equal(normalized("  hello\u3000\n\tworld  "), "hello world");
  assert.equal(isGroundedInText("hello world", "Prefix  hello\n\tworld  suffix"), true);
  assert.equal(isGroundedInText("missing phrase", "Prefix hello world suffix"), false);
});

test("safeCsvCell neutralizes spreadsheet formula prefixes", () => {
  assert.equal(safeCsvCell("=SUM(A1:A2)"), "'=SUM(A1:A2)");
  assert.equal(safeCsvCell("+cmd|' /C calc'!A0"), "'+cmd|' /C calc'!A0");
  assert.equal(safeCsvCell('a,"b"'), '"a,""b"""');
});

test("stripPreview masks secrets, emails, file paths, and client names longest-first", () => {
  const raw =
    "Contact alice@acme.test with key sk-1234567890abcdef1234 at C:\\Users\\alice\\doc.txt for Acme Corp and Acme.";
  const preview = stripPreview(raw, ["Acme", "Acme Corp"]);
  assert.equal(preview.redactions.length, 5);
  assert.ok(!preview.text.includes("alice@acme.test"));
  assert.ok(!preview.text.includes("sk-1234567890abcdef1234"));
  assert.ok(!preview.text.includes("C:\\Users\\alice\\doc.txt"));
  assert.ok(!preview.text.includes("Acme"));
  assert.ok(preview.text.includes("[密钥]"));
  assert.ok(preview.text.includes("[邮箱]"));
  assert.ok(preview.text.includes("[路径]"));
  assert.ok(preview.text.includes("[客户名]"));

  const record = createProductionRecord(preview, true, "en->zh", ["Acme Corp"]);
  assert.equal(record.language_pair, "en>zh");
  assert.equal(record.approval, "pending");
  assert.equal(record.instance_kind, "production");
});

test("deterministic detectors catch instruction leakage, placeholder mismatch, numbers, and terminology", () => {
  const leak = validateDetector({ mode: "instruction_leakage" })!;
  assert.equal(evaluateDetector(leak, "Save file", "以下是翻译结果：保存文件"), true);
  assert.equal(evaluateDetector(leak, "Save file", "保存文件"), false);

  const ph = validateDetector({ mode: "placeholder_mismatch" })!;
  assert.equal(evaluateDetector(ph, "Hello {{user_name}}", "你好 {{用户名}}"), true);
  assert.equal(evaluateDetector(ph, "Hello {{user_name}}", "你好 {{user_name}}"), false);

  const num = validateDetector({ mode: "number_mismatch" })!;
  assert.equal(evaluateDetector(num, "Take 50 mg daily (2%)", "每日服用 500 毫克（2%）"), true);
  assert.equal(evaluateDetector(num, "Take 50 mg daily (2%)", "每日服用 50 毫克（2%）"), false);

  const term = validateDetector({
    mode: "terminology_violation",
    source_term: "commit",
    required_terms: ["提交"],
    forbidden_terms: ["承诺"],
  })!;
  assert.equal(evaluateDetector(term, "Revert the commit", "撤销这次承诺"), true);
  assert.equal(evaluateDetector(term, "Revert the commit", "撤销这次提交"), false);
});

test("dryRunDetector and benchmarkDetectors compute recall, FP rate, and FN hotspots accurately", () => {
  const samples = [
    {
      id: "k1",
      pair: "en>zh",
      domain: "software",
      taxonomy_code: "design.protected_markup",
      source_text: "Open {{file_name}} now",
      translated_text: "立即打开 {{文件名}}",
      corrected_text: "立即打开 {{file_name}}",
      severity: "critical",
    },
    {
      id: "k2",
      pair: "en>zh",
      domain: "medical",
      taxonomy_code: "accuracy.negation_logic",
      source_text: "Do not administer intravenously.",
      translated_text: "可以静脉注射给药。",
      corrected_text: "切勿静脉注射给药。",
      severity: "critical",
    },
  ];
  const det = validateDetector({ mode: "placeholder_mismatch" })!;
  const report = dryRunDetector(det, [samples[0]], [samples[1]]);
  assert.equal(report.evaluated_bad, 1);
  assert.equal(report.caught_errors, 1);
  assert.equal(report.false_positives, 0);
  assert.equal(report.recall_hint, 1);

  const bench = benchmarkDetectors(
    [
      {
        id: "r1",
        status: "active",
        taxonomy_code: "design.protected_markup",
        scope: { pair: "en>zh", domain: "software" },
        detector: det,
      },
    ],
    samples,
    false,
  );
  assert.equal(bench.summary.evaluated_bad, 2);
  assert.equal(bench.summary.caught_errors, 1);
  assert.equal(bench.summary.missed_errors, 1);
  assert.equal(bench.fn_hotspots.length, 1);
  assert.equal(bench.fn_hotspots[0].taxonomy_code, "accuracy.negation_logic");

  const seeds = generateChallengeSeeds(samples, 4);
  assert.equal(seeds.count, 4);
  assert.ok(seeds.items.every((s) => s.synthetic === true));
});
