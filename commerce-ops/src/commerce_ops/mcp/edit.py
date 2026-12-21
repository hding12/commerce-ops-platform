"""持续授权专用。预览只缓存摘要，不缓存商品、备注或访问凭证。"""
from dataclasses import replace
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..application.contracts import Capability, Role
from ..application.product.edit import ProductEdits
from ..application.system.product_access import MCP_EDITS

Key = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S(?:.*\S)?$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Name(Strict):
    kind: Literal["name"]
    value: str


class Attribute(Strict):
    kind: Literal["field"]
    key: Key
    style_id: Key | None = None
    action: Literal["set", "clear", "inherit"]
    value: str | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if (self.action == "set") != (self.value is not None):
            raise ValueError("仅 set 需要 value")
        return self


class Supplement(Strict):
    kind: Literal["supplement"]
    key: Key
    action: Literal["set", "clear"]
    name_es: str | None = None
    value_es: str | None = None
    explanation_zh: str | None = None
    confidence: Literal["high", "medium", "low"] | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "set" and not (self.name_es and self.value_es and self.confidence):
            raise ValueError("需要西语名称、事实值与置信度")
        if self.action == "clear" and self.model_fields_set - {"kind", "key", "action"}:
            raise ValueError("清空只需 key")
        return self


class Dimensions(Strict):
    kind: Literal["dimensions"]
    variant_id: Key
    dimensions: dict[Literal["color", "size"], str | None]


class SourceNote(Strict):
    kind: Literal["source"]
    value: str | None


class CorrectType(Strict):
    kind: Literal["type"]
    target_key: Key
    target_version: Key


class Status(Strict):
    kind: Literal["status"]
    action: Literal["archive", "restore", "resume"]


Change = Annotated[Name | Attribute | Supplement | Dimensions | SourceNote | CorrectType | Status,
                   Field(discriminator="kind")]


class Proposal(Strict):
    product_key: Key
    expected_revision_id: Key
    change_reason: Annotated[str, Field(min_length=1, max_length=500)]
    changes: list[Change] = Field(min_length=1, max_length=20)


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

    def handle(ctx, state, proposal, code):
        if not authorized(state):
            raise ToolError("无商品编辑权限")
        ctx = replace(ctx, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}))
        return editor.edit(ctx, state.machine_scopes, proposal.model_dump(), code)

    @server.tool(auth=allowed, annotations={"readOnlyHint": True, "openWorldHint": False})
    def product_edit_preview(proposal: Proposal) -> dict:
        """预览同一商品的修改。主描述用 field 的 descripcion_factual。名称、文本和事实可组合。
        备注、变体、类型、状态分别单独提交。正式内容使用 es-CL。请向运营展示完整提案和差异并等待确认。"""
        return call("product_edit_preview", lambda ctx, state: handle(ctx, state, proposal, None))

    @server.tool(auth=allowed, annotations={"readOnlyHint": False, "destructiveHint": True,
                                            "idempotentHint": True, "openWorldHint": False})
    def product_edit_apply(proposal: Proposal, confirmation_id: Annotated[str, Field(pattern="^[0-9a-f]{48}$")]) -> dict:
        """仅在运营确认后提交原始提案及其预览编号。超时先核对版本，不要创建新提案重发。"""
        return call("product_edit_apply", lambda ctx, state: handle(ctx, state, proposal, confirmation_id))
