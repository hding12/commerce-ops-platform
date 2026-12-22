"""持续授权专用。预览只缓存摘要，不缓存商品、备注或访问凭证。"""
from dataclasses import replace
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .results import CAPABILITIES, PREVIEW, APPLY

from ..application.contracts import Capability, Role
from ..application.product.edit import ProductEdits
from ..application.system.product_access import MCP_EDITS

Key = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S(?:.*\S)?$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Name(Strict):
    kind: Literal["name"] = Field(description='修改类型，决定其余参数结构')
    value: str = Field(description='要设置的新值，正式商品文本须为 es-CL；source 可传 null 清空')


class Attribute(Strict):
    kind: Literal["field"] = Field(description='修改类型，决定其余参数结构')
    key: Key = Field(description='属性或补充事实键，从 product_edit_capabilities 获取正式字段')
    style_id: Key | None = Field(default=None, description='款式 ID，省略表示商品级字段')
    action: Literal["set", "clear", "inherit"] = Field(description='set 设置，clear 清空，inherit 恢复款式继承；状态动作 archive/restore/resume')
    value: str | None = Field(default=None, description='要设置的新值，正式商品文本须为 es-CL；source 可传 null 清空')

    @model_validator(mode="after")
    def validate_action(self):
        if (self.action == "set") != (self.value is not None):
            raise ValueError("仅 set 需要 value")
        return self


class Supplement(Strict):
    kind: Literal["supplement"] = Field(description='修改类型，决定其余参数结构')
    key: Key = Field(description='属性或补充事实键，从 product_edit_capabilities 获取正式字段')
    action: Literal["set", "clear"] = Field(description='set 设置，clear 清空，inherit 恢复款式继承；状态动作 archive/restore/resume')
    name_es: str | None = Field(default=None, description='补充事实西语名称')
    value_es: str | None = Field(default=None, description='补充事实西语值')
    explanation_zh: str | None = Field(default=None, description='可选中文解释，不作为正式商品文案')
    confidence: Literal["high", "medium", "low"] | None = Field(default=None, description='运营确认的事实置信度 high/medium/low')

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "set" and not (self.name_es and self.value_es and self.confidence):
            raise ValueError("需要西语名称、事实值与置信度")
        if self.action == "clear" and self.model_fields_set - {"kind", "key", "action"}:
            raise ValueError("清空只需 key")
        return self


class Dimensions(Strict):
    kind: Literal["dimensions"] = Field(description='修改类型，决定其余参数结构')
    variant_id: Key = Field(description='product_get 的 styles[].variants[].variant_id')
    dimensions: dict[Literal["color", "size"], str | None] = Field(description='仅接受 color 和 size，保留 SKU 身份')


class SourceNote(Strict):
    kind: Literal["source"] = Field(description='修改类型，决定其余参数结构')
    value: str | None = Field(description='要设置的新值，正式商品文本须为 es-CL；source 可传 null 清空')


class CorrectType(Strict):
    kind: Literal["type"] = Field(description='修改类型，决定其余参数结构')
    target_key: Key = Field(description='从 product_edit_capabilities.type_targets 选择目标类型')
    target_version: Key = Field(description='与 target_key 配对的类型版本')


class Status(Strict):
    kind: Literal["status"] = Field(description='修改类型，决定其余参数结构')
    action: Literal["archive", "restore", "resume"] = Field(description='set 设置，clear 清空，inherit 恢复款式继承；状态动作 archive/restore/resume')


Change = Annotated[Name | Attribute | Supplement | Dimensions | SourceNote | CorrectType | Status,
                   Field(discriminator="kind")]


class Proposal(Strict):
    product_key: Key = Field(description="product_search 返回的商品键，不能填 SKU")
    expected_revision_id: Key = Field(description="product_get 最近返回的 revision_id，用于并发检查")
    change_reason: Annotated[str, Field(min_length=1, max_length=500, description="运营确认的修改原因，进入审计")]
    changes: list[Change] = Field(min_length=1, max_length=20, description="按 kind 区分修改类型，业务规则见 product_help(edit)")


def authorized(state):
    return (getattr(state, "role", None) is Role.ADMIN and bool(getattr(state, "grant_owner", None))
            and state.actor.startswith("machine:grant:") and bool(state.machine_scopes.intersection(MCP_EDITS)))


def register(server, app, call):
    services = (app.state.product_facts_write, app.state.product_management,
                app.state.product_variant_dimensions, app.state.source_description)
    if any(s is None for s in services):
        return
    editor = ProductEdits(*services)

    def allowed(_):
        return authorized(get_http_request().state)

    @server.tool(auth=allowed, output_schema=CAPABILITIES, annotations={"readOnlyHint": True, "openWorldHint": False})
    def product_edit_capabilities(product_key: Key) -> dict:
        """编辑前调用，获取此商品当前 revision_id、允许编辑的字段及 set/clear/inherit 动作、
        兼容类型 target_key/target_version 和状态候选。只列当前授权可用的字段，不返回内部备注。
        变体 ID 从 product_get(include=["variants"]) 获取。状态候选仍须预览检查引用及完整性。"""
        return call("product_edit_capabilities", lambda ctx, state:
                    editor.capabilities(ctx, state.machine_scopes, product_key))

    def handle(ctx, state, proposal, code):
        if not authorized(state):
            raise ToolError("无商品编辑权限")
        ctx = replace(ctx, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}))
        return editor.edit(ctx, state.machine_scopes, proposal.model_dump(), code)

    @server.tool(auth=allowed, output_schema=PREVIEW, annotations={"readOnlyHint": True, "openWorldHint": False})
    def product_edit_preview(proposal: Proposal) -> dict:
        """预览同一商品的修改。主描述用 field 的 descripcion_factual。名称、文本和事实可组合。
        备注、变体、类型、状态分别单独提交。正式内容使用 es-CL。请向运营展示完整提案和差异并等待确认。"""
        return call("product_edit_preview", lambda ctx, state: handle(ctx, state, proposal, None))

    @server.tool(auth=allowed, output_schema=APPLY, annotations={"readOnlyHint": False, "destructiveHint": True,
                                            "idempotentHint": True, "openWorldHint": False})
    def product_edit_apply(proposal: Proposal, confirmation_id: Annotated[str, Field(pattern="^[0-9a-f]{48}$", description="原始预览返回的编号，5分钟内有效；proposal 必须完全一致")]) -> dict:
        """仅在运营确认后提交原始提案及其预览编号。超时先核对版本，不要创建新提案重发。"""
        return call("product_edit_apply", lambda ctx, state: handle(ctx, state, proposal, confirmation_id))
