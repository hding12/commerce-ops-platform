"""从精确 ProductType Definition 派生 AI 的作用域合同（纯函数）。"""
from __future__ import annotations

from copy import deepcopy

from core.product_types import ProductTypeDefinition, definition_to_dict
from core.v2.enums import FieldScope


def scoped_proposal_schema(schema: dict, definition: ProductTypeDefinition) -> tuple[dict, dict]:
    """同一份 Registry 决定各容器可用键；完整值类型在合同上下文中声明。

    Schema 子集不支持按 field_key 分支；领域校验仍负责每个键对应的值。
    空 enum 明确禁止在无可用字段的容器生成字段，不能退回任意键。
    """
    result = deepcopy(schema)
    root = result["properties"]
    style = root["styles"]["items"]["properties"]
    variant = style["variants"]["items"]["properties"]
    contract = {}
    serialized = {item["field_key"]: item for item in definition_to_dict(definition)["fields"]}
    for scope, container, name in (
        (FieldScope.PRODUCT, root, "product_fields"),
        (FieldScope.STYLE, style, "fields"),
        (FieldScope.VARIANT, variant, "fields"),
    ):
        fields = []
        for field in definition.fields:
            policy = next((item for item in field.scope_policies if item.scope == scope), None)
            if policy is not None:
                fields.append({
                    "field_key": field.field_key,
                    "value_type": field.field_type.value,
                    "constraints": serialized[field.field_key]["constraints"],
                    "required": policy.required,
                    "allowed_empty_states": sorted(state.value for state in policy.allowed_states),
                })
        fields.sort(key=lambda item: item["field_key"])
        contract[scope.value] = fields
        container[name]["items"] = deepcopy(container[name]["items"])
        container[name]["items"]["properties"]["field_key"] = {
            "type": "string", "enum": [item["field_key"] for item in fields],
        }
    contract["dimensions"] = {
        "color": definition.dimension_policy.color.value,
        "size": definition.dimension_policy.size.value,
        "shape": {"code": "stable controlled code", "label_es": "Spanish label"},
        "meaning": "Variant identity only. Descriptive text belongs to fields. Omit absent dimensions.",
    }
    return result, contract


def scope_contract_prompt(contract: dict) -> str:
    # Provider 已将完整 context 序列化进同一请求；这里仅引用，避免合同重复传输。
    return (
        "\nContrato obligatorio por contenedor (PRODUCT=product_fields, STYLE=styles[].fields, "
        "VARIANT=styles[].variants[].fields): usa target_scope_contract del contexto estructurado."
        "\nNo copies nombres de variantes a dimensiones. Color descriptivo no sustituye "
        "color/size de identidad. Si no hay dimensión confirmada, omite la propiedad.\n"
    )


class IntakeReviewableSchemaValidator:
    """保留可审核的字段位置/未知键；值形状错误仍由基础 Schema 拒绝。

    发给模型的 enum 是生成约束。字段键的合法性由精确 Definition 的 REVIEW
    校验与 compile 再次权威检查，以免可整理事实只剩一次失败 AI 运行。
    仅 Intake 组合注入，不能用于渠道或通用 AI 校验。
    """
    def validate(self, *, value: object, schema: object):
        import re
        from commerce_ops.application.ai.validation import PureSchemaValidator
        path = re.compile(
            r"(?:product_fields\[\d+\]|styles\[\d+\]\.fields\[\d+\]|"
            r"styles\[\d+\]\.variants\[\d+\]\.fields\[\d+\])\.field_key"
        )
        return [issue for issue in PureSchemaValidator().validate(value=value, schema=schema)
                if not (issue.code == "value_not_allowed" and path.fullmatch(issue.field))]
