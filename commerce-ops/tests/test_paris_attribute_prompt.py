from commerce_ops.application.channel.attribute_advisory import (
    CONTEXT_TEXT_PROMPT,
    PARIS_COMPLETE_ADVISORY_PROMPT,
)


def test_paris_prompt_is_standalone_and_shorter_than_shared_context_prompt():
    assert len(PARIS_COMPLETE_ADVISORY_PROMPT) < len(CONTEXT_TEXT_PROMPT)
    assert "Mercado Libre" not in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "UNITS_PER_PACK" not in PARIS_COMPLETE_ADVISORY_PROMPT
    assert "COLOR 不要求唯一" not in PARIS_COMPLETE_ADVISORY_PROMPT


def test_paris_prompt_keeps_bounded_targets_review_and_complete_output_contract():
    prompt = PARIS_COMPLETE_ADVISORY_PROMPT

    for required_text in (
        "仅处理 request 列出的目标和实际 variant_key",
        "不得跨 SKU 借用信息",
        "所有建议都必须标为 suggested、confidence=medium，并由人工审核",
        "evidence_ids 可为空数组",
        "每个目标恰好输出一行，ID/key 原样不变",
        "candidate_retrieval_incomplete",
        "conflicts 只列真实的未解决冲突",
    ):
        assert required_text in prompt
    assert "不得仅凭属性名称/required 状态编造事实" in prompt


def test_paris_prompt_allows_grounded_qualitative_inference_for_human_review():
    prompt = PARIS_COMPLETE_ADVISORY_PROMPT

    for required_text in (
        "可以根据常识推理，不要因缺少内部 evidence_id、eligible_targets 或轴名唯一对应而放弃建议",
        "所有建议都必须标为 suggested、confidence=medium，并由人工审核",
        "推断不是已确认事实",
        "品牌/商标、标识/编码、认证/证书、产地、尺码不得由常识猜造",
        "材质建议不得编造精确成分百分比或纤维比例",
        "包装尺寸与重量不可由商品尺寸推断",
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
        "必须返回已有官方 domain ID",
        "value_labels",
        "任何 attribute domain 非空时必须返回已有官方 domain ID",
        "按 value_labels 识别官方标签",
        "商品尺寸 AxB 可按常见次序给 Largo/Ancho 提议",
        "保持原数值单位，不换算",
        "多组件/多维尺寸不得只取最大值或只留一个组成",
        "文本字段应保留所有原始组成与单位",
        "包装尺寸与重量不可由商品尺寸推断",
        "source_description 原文不属于输入",
    ):
        assert required_text in prompt
