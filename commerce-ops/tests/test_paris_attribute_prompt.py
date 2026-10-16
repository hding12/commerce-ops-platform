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
    assert "不得根据类目、常识、必填状态或属性名称补造事实" not in prompt


def test_paris_prompt_allows_grounded_qualitative_inference_for_human_review():
    prompt = PARIS_COMPLETE_ADVISORY_PROMPT

    for required_text in (
        "结合常识提出适用人群、风格或使用场景等定性语义建议",
        "eligible_targets 明确包含该目标的 exact context_evidence",
        "confidence=medium，并留待人工复核",
        "不得把推断说成直接事实",
        "不得因为 required 或资料缺失而填不适用",
        "也不得任意选择官方选项",
        "不得用于品牌/商标、材质或成分比例、认证/证书、条码、产地、精确尺码/测量、包装尺寸或重量",
    ):
        assert required_text in prompt


def test_paris_prompt_context_suggestion_uses_parser_accepted_medium_confidence():
    from commerce_ops.application.channel.adapter import CategoryAttribute
    from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
    from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence

    attribute_id = "target-audience-uuid"
    evidence = AttributeContextEvidence(
        evidence_id="cx_synthetic_evidence", source_type="product_fact",
        source_field="categoria", source_scope="product", source_variant_key=None,
        value="Calcetines para bebé", eligible_targets=((attribute_id, "product", None),),
    )
    attribute = CategoryAttribute(
        attribute_id, name="Público objetivo", value_type="string", allow_custom_value=True,
    )
    parsed = parse_advisory_output(
        {"schema_version": "attribute-advisory.v1", "product_attributes": [{
            "attribute_id": attribute_id, "value": "Adecuado para bebé",
            "evidence_ids": [evidence.evidence_id], "confidence": "medium",
            "state": "suggested", "blank_reason": "",
        }], "variant_attributes": [], "conflicts": []},
        product_attributes=(attribute,), variant_attributes=(), variant_keys=(), claims=(),
        context_evidence={evidence.evidence_id: evidence}, lenient_value_validation=True,
        paris_text_attribute_types=True,
    )

    assert parsed[0] == {attribute_id: "Adecuado para bebé"}
    assert parsed[1:] == ({}, {}, {})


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
