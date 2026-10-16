from commerce_ops.application.channel.attribute_advisory import (
    CONTEXT_TEXT_PROMPT,
    PARIS_COMPLETE_ADVISORY_PROMPT,
)


def test_paris_prompt_is_standalone_and_shorter_than_shared_context_prompt():
    assert len(PARIS_COMPLETE_ADVISORY_PROMPT) < len(CONTEXT_TEXT_PROMPT)
    assert "Mercado Libre" not in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "UNITS_PER_PACK" not in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "COLOR 不要求唯一" not in PARIS_COMPLETE_ADVISORY_PROMPT


def test_paris_prompt_keeps_scoped_evidence_and_complete_output_contract():
    prompt = PARIS_COMPLETE_ADVISORY_PROMPT

    for required_text in (
        "evidence_ledger",
        "context_evidence",
        "visual_evidence",
        "eligible_targets",
        "scope",
        "variant_key",
        "confidence 必须为 medium",
        "每行只选一条证据路径",
        "不得遗漏、重复",
        "candidate_retrieval_incomplete",
        "conflicting_evidence",
    ):
        assert required_text in prompt


def test_paris_prompt_preserves_official_value_and_measurement_rules():
    prompt = PARIS_COMPLETE_ADVISORY_PROMPT

    for required_text in (
        "官方值 ID",
        "value_labels",
        "required=true 只表示优先尝试",
        "缺少证据不等于不适用",
        "number_unit",
        "不换算、不补造",
        "仅有 AxB 时可按常见尺寸书写约定提出 medium 待确认建议",
        "复合商品尺寸可按明确对应关系映射到官方 Largo/Length、Ancho/Width 字符串字段",
        "若正式尺寸为 AxA，两边同值可分别支持 Largo 与 Ancho",
        "若 AxB 数值不同且原文未标注维度对应，该建议不得当作确定映射",
        "商品尺寸不得用于填写包装/包裹尺寸或重量字段",
        "多个正式测量可保留各原值与单位",
        "source_description 原文不属于输入",
    ):
        assert required_text in prompt
