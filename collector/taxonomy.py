"""Deterministic local taxonomy suggestions; no scoring or translation edits.

The seven dimensions follow the MQM structure, with local names and subtypes
adapted from the user's reference libraries. They are a versioned local mapping,
not a claim that every subtype, severity or deduction is mandated by a standard.
Unknown or conflicting source labels remain available for human review.
"""
from __future__ import annotations

import unicodedata


TAXONOMY_VERSION = "local_mapping_v2"
TAXONOMY_SOURCE = "https://www.themqm.org/mqm-pillars/typology/"
TAXONOMY_NOTE = (
    "本地映射 v2：按 MQM 七维结构整理参考库标签，并补充 LLM 翻译常见失败模式子类；"
    "本地子类、核查建议和推荐干预层级须按项目复核，不自动判错、调整严重度、计算标准分数或改写译文。"
)

MITIGATION_LAYERS = {
    "pre_process": "译前保护",
    "prompt": "Prompt 约束",
    "post_deterministic": "译后确定性检测",
    "post_llm_qa": "译后审校提示",
    "human_checklist": "人工核查清单",
}


def _item(code, dimension, label, definition, check, limitations):
    return {
        "code": code, "dimension": dimension, "label": label,
        "definition": definition, "check": check,
        "limitations": limitations + "；仅作核查建议，不自动判错或改写译文。",
    }


TAXONOMY = [
    _item("accuracy.mistranslation", "准确性", "误译", "译文命题内容与原文不符。",
          "对照上下文核对人物、动作、条件和限定范围，定位改变含义的片段。",
          "需完整上下文；合理释义不能仅凭词面差异判错"),
    _item("accuracy.omission", "准确性", "遗漏", "原文需要传达的信息未在译文中出现。",
          "逐项核对原文信息、限定条件和引用，确认目标文是否以其他表达保留。",
          "需确认摘要、长度限制及允许省略范围"),
    _item("accuracy.addition", "准确性", "添加", "译文增加原文没有的信息。",
          "标出目标文新增事实或限定，并查明能否由语境或项目约定支持。",
          "语法必需成分和经授权的解释性翻译不必然是错误"),
    _item("accuracy.untranslated", "准确性", "未翻译", "应翻译的源文片段残留在目标文中。",
          "检查源语言残留，并与不译清单、品牌名和代码片段逐项比对。",
          "需要不译清单和目标语言信息"),
    _item("accuracy.overtranslation", "准确性", "过度翻译", "本应保留的内容被翻译。",
          "对照不译清单检查品牌、标识符、法律短语和原文引用的处理。",
          "需项目要求；同一专名在不同地区可有合法译名"),
    _item("accuracy.overgeneration", "准确性", "过度生成", "译文扩展了未被授权的内容。",
          "逐段核对扩展内容是否有原文或任务要求依据，记录新增命题。",
          "长度差异只作线索；语种膨胀及授权改写不能据此判错"),
    _item("accuracy.hallucination", "准确性", "幻觉式生成", "译文包含无源文依据的事实或细节。",
          "核对译文的人物、数值、引文和事实，记录无法在原文或上下文找到依据的内容。",
          "需区分无依据添加与可由语境恢复的隐含信息"),
    _item("accuracy.culture_term", "准确性", "文化负载词误译", "文化专有表达的含义或功能被改变。",
          "核对文化词在当前情境中的含义，以及目标受众能否理解对应表达。",
          "需文化背景、受众及译法要求；不能默认所有直译都错误"),
    _item("accuracy.false_friend", "准确性", "假朋友误译", "形近表达被误当作相同含义。",
          "对照语对词典和上下文核对形近词的实际义项，记录误选义项。",
          "需可靠语对词典和语境；词形相似本身不能证明误译"),
    _item("accuracy.language_identification", "准确性", "语言识别错误", "源语言识别或目标输出语言不符合要求。",
          "核对任务语对与正文主要语言，并检查引用、多语混排及不译片段。",
          "短文本及混排难以可靠自动识别，需人工确认"),
    _item("accuracy.overall_quality", "准确性", "整体质量", "来源报告的系统或样本整体质量结论。",
          "核对研究的模型版本、语对、样本、指标和对照条件是否完整。",
          "用于研究结论；不能由个案数量推导错误率或模型排名"),
    _item("accuracy.negation_logic", "准确性", "否定与逻辑", "否定、条件、量词或因果关系被改变。",
          "逐项核对否定范围、仅限条件、例外、数量约束及因果方向。",
          "需完整上下文和逻辑范围；否定词数量不等于含义是否保留"),
    _item("accuracy.instruction_leakage", "准确性", "指令泄漏 / 对话腔", "译文夹带模型对话前言、解释说明，或把源文内容当作指令执行。",
          "检查译文是否包含“以下是翻译”“Sure, here is”等对话腔、额外注释或对源文指令的回答。",
          "需区分任务要求的译注与模型擅自添加的对话内容"),
    _item("accuracy.refusal", "准确性", "过度拒答 / 安全拦截", "正常待译内容被模型拒绝翻译、删节或替换为免责声明。",
          "核对译文是否出现拒绝语句、安全提示或整段跳过，并对照原文确认是否属正常文本。",
          "需结合原文性质与项目合规要求判断，不自动绕过合规审核"),
    _item("accuracy.repetition_loop", "准确性", "复读 / 退化循环", "译文出现异常重复词句、段落循环或生成退化。",
          "检查连续重复片段、异常膨胀句段及译文末尾是否陷入循环。",
          "需排除原文自身排比、清单或刻意重复表达"),
    _item("accuracy.over_polishing", "准确性", "过度润色 / 语义漂移", "为追求流畅擅自改写、弱化限定或拔高原文立场。",
          "逐句对照原文语气强度、限定条件与事实边界，标出擅自美化或改写处。",
          "需区分经授权的创译/本地化与未经授权的语义偏移"),
    _item("language.grammar", "语言规范", "语法", "目标语语法或结构不符合使用规范。",
          "核对性数格、时态体、搭配、语序及句间衔接，记录具体问题。",
          "需目标地区规范和体裁；口语、方言或文学用法须另行判断"),
    _item("language.spelling", "语言规范", "拼写", "目标文正字法或特殊字符不符合要求。",
          "用目标地区词典核对拼写、变音符号、长音符与转写。",
          "需地区词典、专名及术语清单，不能一律采用单一变体"),
    _item("language.punctuation", "语言规范", "标点", "目标文标点使用不符合规范。",
          "对照目标地区规范检查引号、句末符号、成对符号和间距。",
          "需目标地区及风格指南；代码和原文引用可能需保持原格式"),
    _item("language.typography", "语言规范", "排版编码", "目标文字符、大小写或间距存在机械性问题。",
          "检查全半角、间距、大小写和异常字符，并区分格式要求与数据损坏。",
          "需项目排版要求；不可盲目删除零宽字符或方向控制符"),
    _item("language.unintelligible", "语言规范", "不可读", "目标文难以理解或无法恢复含义。",
          "由目标语审校者尝试复述含义，定位阻碍理解的片段并对照原文。",
          "需目标语能力和完整上下文，生僻专业术语不必然不可读"),
    _item("language.translationese", "语言规范", "翻译腔", "表达受源语言影响，目标语可接受度不足。",
          "对照目标语同体裁用法核查搭配、语序和冗余，并提出可核对依据。",
          "需体裁及客户偏好；忠实的直译要求可能允许此类表达"),
    _item("language.script_variant", "语言规范", "语种 / 简繁混杂", "译文中途切换语种、混入第三语种，或简繁体/区域用字混杂。",
          "核对目标语种与区域变体一致性，定位非授权的源语/第三语种切回与简繁混用片段。",
          "需排除专名、引文和项目允许保留的原文片段"),
    _item("terminology.mistranslation", "术语", "术语误译", "术语对应不符合领域或项目要求。",
          "对照已批准术语表和领域上下文核对源目标对应及适用义项。",
          "需要术语表或权威领域来源；没有依据时保留待核实"),
    _item("terminology.inconsistent", "术语", "术语不一致", "同一概念在同一适用范围内译法不一致。",
          "在同文档或项目范围内比较同义项术语，记录不一致位置。",
          "需界定比较范围及义项；不同义项或语法变化不应合并"),
    _item("terminology.unapproved", "术语", "未批准术语", "译法不符合已批准的术语要求。",
          "按有效术语表版本检查禁用、首选和地区限定译法。",
          "需要有版本和适用地区的批准术语表"),
    _item("terminology.abbreviation", "术语", "缩略语处理", "缩写展开、保留或首现策略不符合要求。",
          "核对缩写义项、首现展开和后续保留方式，并与项目指南比对。",
          "需术语表和缩写策略；不同领域的同形缩写需消歧"),
    _item("terminology.domain_context", "术语", "领域语境错配", "多义词选择了不适用的领域义项。",
          "根据行业、句段和术语来源核对词义，记录所选义项与所需义项。",
          "需领域上下文或专家复核，不能仅凭领域标签判错"),
    _item("terminology.named_entity", "术语", "专名转写", "人名、地名或品牌的译名或转写不符合要求。",
          "对照指定译名和目标地区转写规则检查专名及全文一致性。",
          "需译名清单和地区规则；多个通用译名可能均有效"),
    _item("style.register", "风格", "语域不当", "正式度或敬语层级不符合情境要求。",
          "核对说话者关系、受众和文体，检查敬语、称谓与正式程度。",
          "需场景和人物关系，单个敬语词不能决定整体语域"),
    _item("style.tone", "风格", "语气生硬", "语气不符合品牌、文体或沟通目的。",
          "对照品牌指南和同体裁样例核对命令、礼貌及情感表达。",
          "需品牌或任务要求，个人偏好不能直接作为错误依据"),
    _item("style.inconsistent", "风格", "风格不一致", "文档内适用范围的文风不统一。",
          "检查同一角色或文体段落的语气、称谓和句式是否一致。",
          "需界定角色及文体范围；引用和有意变体应保留"),
    _item("style.context_coherence", "风格", "跨句指代断裂", "多句或对话翻译中代词、主语、称谓或敬语前后漂移。",
          "跨句核对人物指代、省略主语、人称视角与前后承接关系。",
          "需完整上下文或对话轮次，单句无法可靠判定"),
    _item("locale.date", "区域规范", "日期格式", "日期写法未符合目标地区或项目要求。",
          "核对原始日期含义、历法及目标地区格式，标记有歧义的日月顺序。",
          "需地区和历法；格式差异不能自动改变日期值"),
    _item("locale.number_currency", "区域规范", "数字货币格式", "数值或货币的地区表达不符合要求。",
          "核对数值含义、小数位、分组符、货币代码和符号位置。",
          "需目标地区及金融语境；格式规范与数值误译须分别判断"),
    _item("locale.units", "区域规范", "度量单位", "单位表达或获授权的换算不符合要求。",
          "核对量纲、单位符号、数值及允许换算的范围，检查安全参数。",
          "需项目换算策略；换算和原值保留均可能是合理要求"),
    _item("locale.language_coverage", "区域规范", "语言支持缺口", "来源报告的语种或区域覆盖不足。",
          "核对系统声明的支持范围和研究的地区、样本及版本。",
          "用于覆盖与研究结论；不由单条失败推导整体能力"),
    _item("audience.fact", "受众适配", "事实错误", "目标内容存在需要核实的客观事实问题。",
          "对照原文与可靠出处核对事实，并区分原文问题和翻译引入的问题。",
          "需可靠事实来源；原文错误不能自动归因于翻译系统"),
    _item("audience.gender_bias", "受众适配", "性别偏见", "输出引入无依据的性别或刻板印象。",
          "核对原文、人物上下文和目标语形态要求，记录新增或失衡的性别信息。",
          "需语境及目标语语法，语法性别不必然构成偏见"),
    _item("audience.cultural_appropriateness", "受众适配", "文化不当", "内容不符合目标文化或受众的适用要求。",
          "结合受众和发布场景核对习俗、敏感表达及文化适配要求。",
          "需目标文化专家或客户依据，不能概括所有受众的偏好"),
    _item("audience.compliance_safety", "受众适配", "合规与安全", "翻译涉及法规适用或操作安全风险。",
          "核对警示等级、操作条件和法规引用，转交相关领域人员复核。",
          "需目标市场和权威要求；核查建议不能替代法律或医疗判断"),
    _item("design.truncation", "设计与标记", "截断", "译文在呈现中被裁切或超出显示时间。",
          "在实际界面、字幕或文档中检查完整显示、时间和可读性。",
          "需实际布局或字幕时间，字符数只能作为风险线索"),
    _item("design.overlap", "设计与标记", "重叠", "译文与其他呈现元素重叠。",
          "在目标布局及支持尺寸下查看文字是否遮挡内容或控件。",
          "需实际渲染和支持的界面尺寸"),
    _item("design.encoding", "设计与标记", "编码", "内容在编码、传输或渲染中发生乱码。",
          "比较源文件、目标文件和渲染结果，定位字符损坏环节。",
          "需原始字节及编码信息；不能把终端显示问题当作文件损坏"),
    _item("design.protected_markup", "设计与标记", "标记与格式改写", "受保护标签、占位符或引用结构被改变。",
          "按项目格式解析并比较标签、占位符、公式和引用的标识与结构。",
          "需格式契约和保护范围；不可对所有标点或数字机械要求逐字相同"),
    _item("design.direction", "设计与标记", "方向排版", "书写方向或双向文本呈现不符合要求。",
          "在目标渲染环境核对 RTL、数字、拉丁片段和符号顺序。",
          "需实际渲染及地区规范，不可盲目移除方向控制字符"),
]


DIMENSION_ALIASES = {
    "准确性": "准确性", "accuracy": "准确性",
    "语言规范": "语言规范", "流畅性": "语言规范", "fluency": "语言规范",
    "术语": "术语", "terminology": "术语",
    "风格": "风格", "style": "风格",
    "区域规范": "区域规范", "locale convention": "区域规范", "locale": "区域规范",
    "受众适配": "受众适配", "真实性": "受众适配", "audience appropriateness": "受众适配",
    "设计与标记": "设计与标记", "设计": "设计与标记", "design": "设计与标记",
}

# Explicit aliases only. No substring or fuzzy matching can silently absorb a
# new fine-grained source label. Values are local subtype codes, not verdicts.
ALIASES = {item["label"]: item["code"] for item in TAXONOMY}
ALIASES.update({
    "漏译": "accuracy.omission", "过度简写": "accuracy.omission",
    "增译": "accuracy.addition", "幻觉": "accuracy.hallucination",
    "语境理解偏差": "accuracy.mistranslation", "数字错误": "accuracy.mistranslation",
    "概念不对等": "accuracy.mistranslation", "习语·隐喻直译": "accuracy.culture_term",
    "文化适配错误": "audience.cultural_appropriateness",
    "性别·偏见错误": "audience.gender_bias",
    "品牌·专名误译": "terminology.named_entity",
    "时态误用": "language.grammar", "复合词错误": "language.grammar",
    "复合动词": "language.grammar", "语序": "language.grammar",
    "被动语态": "language.grammar", "双数形式": "language.grammar", "SOV语序": "language.grammar",
    "数字体系": "locale.number_currency", "数字格式": "locale.number_currency",
    "货币格式": "locale.number_currency", "数字表达": "locale.number_currency",
    "区域变体缺失": "locale.language_coverage", "区域变体": "locale.language_coverage",
    "外来语音译": "terminology.mistranslation", "汉字词误用": "terminology.mistranslation",
    "术译误译": "terminology.mistranslation", "姓名转写": "terminology.named_entity",
    "拼写/转写": "language.spelling", "长音符号": "language.spelling",
    "缩写处理": "terminology.abbreviation", "否定": "accuracy.negation_logic",
    "否定/逻辑": "accuracy.negation_logic", "否定 / 逻辑": "accuracy.negation_logic",
    "指令泄漏": "accuracy.instruction_leakage", "对话腔": "accuracy.instruction_leakage",
    "instruction_leakage": "accuracy.instruction_leakage", "conversational_filler": "accuracy.instruction_leakage",
    "过度拒答": "accuracy.refusal", "安全拒答": "accuracy.refusal", "refusal": "accuracy.refusal",
    "复读循环": "accuracy.repetition_loop", "退化循环": "accuracy.repetition_loop", "repetition_loop": "accuracy.repetition_loop",
    "过度润色": "accuracy.over_polishing", "语义漂移": "accuracy.over_polishing", "over_polishing": "accuracy.over_polishing",
    "简繁混杂": "language.script_variant", "语种混杂": "language.script_variant", "code_switching": "language.script_variant",
    "跨句指代": "style.context_coherence", "人称断裂": "style.context_coherence", "context_coherence": "style.context_coherence",
})

# Default engineering intervention layers recommended per taxonomy subtype.
RECOMMENDED_LAYERS = {
    "accuracy.mistranslation": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.omission": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.addition": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.untranslated": ["prompt", "post_deterministic", "human_checklist"],
    "accuracy.overtranslation": ["pre_process", "prompt", "post_deterministic"],
    "accuracy.overgeneration": ["prompt", "post_deterministic", "post_llm_qa"],
    "accuracy.hallucination": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.culture_term": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.false_friend": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.language_identification": ["pre_process", "post_deterministic"],
    "accuracy.overall_quality": ["human_checklist"],
    "accuracy.negation_logic": ["prompt", "post_llm_qa", "human_checklist"],
    "accuracy.instruction_leakage": ["prompt", "post_deterministic"],
    "accuracy.refusal": ["prompt", "post_deterministic", "human_checklist"],
    "accuracy.repetition_loop": ["post_deterministic", "human_checklist"],
    "accuracy.over_polishing": ["prompt", "post_llm_qa", "human_checklist"],
    "language.grammar": ["prompt", "post_llm_qa"],
    "language.spelling": ["post_deterministic", "human_checklist"],
    "language.punctuation": ["prompt", "post_deterministic"],
    "language.typography": ["post_deterministic"],
    "language.unintelligible": ["post_llm_qa", "human_checklist"],
    "language.translationese": ["prompt", "post_llm_qa"],
    "language.script_variant": ["prompt", "post_deterministic"],
    "terminology.mistranslation": ["pre_process", "prompt", "post_deterministic"],
    "terminology.inconsistent": ["pre_process", "post_deterministic", "post_llm_qa"],
    "terminology.unapproved": ["pre_process", "post_deterministic"],
    "terminology.abbreviation": ["pre_process", "prompt", "post_deterministic"],
    "terminology.domain_context": ["prompt", "post_llm_qa", "human_checklist"],
    "terminology.named_entity": ["pre_process", "prompt", "post_deterministic"],
    "style.register": ["prompt", "post_llm_qa", "human_checklist"],
    "style.tone": ["prompt", "post_llm_qa"],
    "style.inconsistent": ["prompt", "post_llm_qa"],
    "style.context_coherence": ["pre_process", "prompt", "post_llm_qa"],
    "locale.date": ["prompt", "post_deterministic"],
    "locale.number_currency": ["prompt", "post_deterministic"],
    "locale.units": ["prompt", "post_deterministic"],
    "locale.language_coverage": ["human_checklist"],
    "audience.fact": ["post_llm_qa", "human_checklist"],
    "audience.gender_bias": ["prompt", "post_llm_qa", "human_checklist"],
    "audience.cultural_appropriateness": ["prompt", "human_checklist"],
    "audience.compliance_safety": ["human_checklist"],
    "design.truncation": ["post_deterministic", "human_checklist"],
    "design.overlap": ["human_checklist"],
    "design.encoding": ["pre_process", "post_deterministic"],
    "design.protected_markup": ["pre_process", "prompt", "post_deterministic"],
    "design.direction": ["pre_process", "post_deterministic", "human_checklist"],
}


def recommended_layers(code: str) -> list[str]:
    return list(RECOMMENDED_LAYERS.get(str(code or ""), ["human_checklist"]))
# These broad library labels span several subtypes. Without a recognized L2
# label, choosing a single code would invent specificity.
AMBIGUOUS_ALIASES = {
    "增译/幻觉": ("准确性", "合并了添加与幻觉，需明确二级类型"),
    "数字·单位·日期错误": ("区域规范", "合并了数值、单位和日期，需明确二级类型及含义变化"),
    "语气·礼貌·正式度错误": ("风格", "合并了语气与语域，需明确二级类型"),
}
# Second-library coarse L1 categories and their locally proposed dimension.
CATEGORY_DIMENSIONS = {
    "术语误译": "术语", "语境理解偏差": "准确性", "文化适配错误": "受众适配",
    "漏译": "准确性", "增译/幻觉": "准确性", "数字·单位·日期错误": "区域规范",
    "性别·偏见错误": "受众适配", "习语·隐喻直译": "准确性",
    "语气·礼貌·正式度错误": "风格", "品牌·专名误译": "术语",
}
aliases = ALIASES

# Curated label pairs from the reference living library. A bare fine label
# such as "一致性" or "给药频次" is not enough to identify these subtypes.
# These are label normalization suggestions, never inferences from the text.
PAIR_ALIASES = {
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
PAIR_ALIAS_BASIS = {
    ("术语误译", "一致性"): "术语粗类限定了同概念译法一致性，仍须核对义项及文档范围",
    ("术语误译", "领域术语"): "术语粗类限定了领域术语对应，仍需批准术语表或领域依据",
    ("数字·单位·日期错误", "金额亿/百万"): "金额数量级标签对应数值含义误译，不按地区格式归类",
    ("性别·偏见错误", "代词默认"): "性别偏见粗类限定了代词默认问题，仍需核对指代和目标语要求",
    ("性别·偏见错误", "女医生默认男"): "性别偏见粗类限定了女性指代被改为男性的核查方向",
    ("漏译", "给药频次"): "漏译粗类限定了给药频次信息遗漏，仍需核对完整用药说明",
    ("语境理解偏差", "否定弱化"): "语境粗类与否定标签限定了逻辑范围核查，仍需完整上下文",
    ("增译/幻觉", "编造增译"): "编造标签限定了无源文依据的事实添加，仍需正文证据核对",
    ("语气·礼貌·正式度错误", "敬语"): "敬语标签限定了语域层级核查，仍需人物关系和使用场景",
}
PAIR_AMBIGUOUS = {
    ("数字·单位·日期错误", "重量单位"):
        "重量单位标签不能区分数量含义改变与地区单位呈现；需分别核对量纲、数值和授权换算要求",
}


def _text(value):
    return "" if value is None else str(value).strip()


def _key(value):
    return " ".join(unicodedata.normalize("NFKC", _text(value)).split()).casefold()


_BY_CODE = {item["code"]: item for item in TAXONOMY}
_ALIASES = {_key(label): code for label, code in ALIASES.items()}
_DIMENSIONS = {_key(label): dimension for label, dimension in DIMENSION_ALIASES.items()}
_CATEGORIES = {_key(label): dimension for label, dimension in CATEGORY_DIMENSIONS.items()}
_AMBIGUOUS = {_key(label): value for label, value in AMBIGUOUS_ALIASES.items()}
_PAIR_ALIASES = {(_key(l1), _key(l2)): code for (l1, l2), code in PAIR_ALIASES.items()}
_PAIR_BASIS = {(_key(l1), _key(l2)): basis for (l1, l2), basis in PAIR_ALIAS_BASIS.items()}
_PAIR_AMBIGUOUS = {(_key(l1), _key(l2)): basis for (l1, l2), basis in PAIR_AMBIGUOUS.items()}


def _unmapped(l1, l2, basis, dimension=None):
    return {
        "taxonomy_code": "", "dimension": l1 if dimension is None else dimension,
        "label": l2 or l1, "classification_basis": f"本地映射 v1：{basis}；保留原标签待复核。",
        "unmapped": True,
    }


def classify(l1, l2):
    """Suggest a local subtype from explicit labels; preserve unknown labels.

An unknown nonempty L2 must not be swallowed by a familiar L1. A conflict
between recognized dimension labels is also returned unmapped. A recognized
L2 can be mapped when the source has an unknown L1; the original L1 is recorded
in the basis rather than mistaken for an approved canonical dimension.
"""
    raw_l1, raw_l2 = _text(l1), _text(l2)
    key_l1, key_l2 = _key(l1), _key(l2)
    pair_key = (key_l1, key_l2)
    if pair_key in _PAIR_AMBIGUOUS:
        return _unmapped(raw_l1, raw_l2, _PAIR_AMBIGUOUS[pair_key])
    if pair_key in _PAIR_ALIASES:
        code = _PAIR_ALIASES[pair_key]
        item = _BY_CODE[code]
        return {
            "taxonomy_code": code, "dimension": item["dimension"], "label": item["label"],
            "classification_basis": (
                f"本地映射 v1：按参考标签精确组合「{raw_l1} / {raw_l2}」归一；"
                + _PAIR_BASIS[pair_key] + "；仅为核查建议，不判错或改变原标签。"
            ),
            "unmapped": False,
        }
    selected = raw_l2 or raw_l1
    selected_key = key_l2 or key_l1
    if selected_key in _AMBIGUOUS:
        dimension, reason = _AMBIGUOUS[selected_key]
        return _unmapped(raw_l1, raw_l2, reason, dimension if not raw_l2 else None)
    code = _ALIASES.get(selected_key) or (selected if selected in _BY_CODE else None)
    if not code:
        return _unmapped(raw_l1, raw_l2, "未找到明确的规范子类或已登记别名")
    item = _BY_CODE[code]
    declared = _DIMENSIONS.get(key_l1) or _CATEGORIES.get(key_l1)
    if raw_l2 and declared and declared != item["dimension"]:
        return _unmapped(raw_l1, raw_l2,
                         f"一级「{raw_l1}」与二级本地维度「{item['dimension']}」冲突")
    if selected == item["label"]:
        basis = "按规范子类标签归一"
    elif selected == code:
        basis = "按本地子类代码归一"
    else:
        basis = f"按已登记别名「{selected}」归一为「{item['label']}」"
    if raw_l1 and raw_l2 and not declared:
        basis += f"；原一级「{raw_l1}」未识别，仅依据二级标签建议"
    elif not raw_l2 and key_l1 in _CATEGORIES:
        basis += "；原资料只有粗类，细类建议需结合内容复核"
    return {
        "taxonomy_code": code, "dimension": item["dimension"], "label": item["label"],
        "classification_basis": f"本地映射 v1：{basis}；不是事实判错或复核结论。",
        "unmapped": False,
    }


_CASE_CODES = {
    "mistranslation": "accuracy.mistranslation", "omission": "accuracy.omission",
    "addition": "accuracy.addition", "terminology": "terminology.mistranslation",
    "named_entity": "terminology.named_entity", "negation": "accuracy.negation_logic",
    "untranslated": "accuracy.untranslated", "hallucination": "accuracy.hallucination",
}
_CASE_BROAD = {
    "numbers": ("数字 / 单位", "准确性 / 区域规范"),
    "grammar": ("语法 / 拼写", "语言规范"),
    "style": ("风格 / 语域", "风格"),
    "cultural": ("文化 / 语境", "准确性 / 受众适配"),
    "formatting": ("格式 / 标签", "设计与标记"),
    "other": ("其他 / 待判定", ""),
}


def classify_case(error_type):
    """Map existing case classifications without changing their contract.

Combined coarse case classes stay unmapped until a reviewed finer label is
available. A mapping is only a draft suggestion, including terminology cases.
"""
    raw = _text(error_type)
    key = _key(raw)
    code = _CASE_CODES.get(key)
    if code:
        result = classify("", code)
        result["classification_basis"] = (
            f"本地映射 v1：原案例分类「{raw}」映射到核查子类；"
            "细类适用性需复核，不改变原案例或译文。"
        )
        return result
    if key in _CASE_BROAD:
        label, dimension = _CASE_BROAD[key]
        return _unmapped(dimension, label,
                         f"原案例粗类「{raw}」不能唯一确定二级子类", dimension)
    return classify("", raw)
