"""仅追加结构和配置尺码，沿用正式 Application 命令。"""
from dataclasses import replace
from hashlib import sha256
import json
import secrets
from typing import Annotated, Any, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from ..application.contracts import Role
from ..application.product.edit import PreviewCache
from ..application.product.structure import StructureCreateCommand, SizeConfigurationCommand
from .edit import Key, Strict

Name = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^\S(?:.*\S)?$")]
READ = {"readOnlyHint": True, "openWorldHint": False}


class Base(Strict):
    product_key: Key
    expected_revision_id: Key = Field(description="structure_options 返回的 revision_id")


class Addition(Base):
    name_es: Name = Field(description="新增对象的正式西语名称")
    dimensions: dict[Literal["color", "size"], Key | None] = Field(default_factory=dict)
    fields: dict[str, Any] = Field(default_factory=dict, description="使用 structure_options.fields 的完整键")
    media_sha256: list[Annotated[str, Field(pattern="^[0-9a-f]{64}$")]] = Field(default_factory=list)
    change_reason: Key


class Style(Addition):
    kind: Literal["style"]
    variant_name_es: Name = Field(description="首个变体的正式西语名称")
    style_key: Key | None = None


class Variant(Addition):
    kind: Literal["variant"]
    style_id: Key = Field(description="已有活动款式 ID")


class Sizes(Base):
    kind: Literal["sizes"]
    source_variant_ids: list[Key] = Field(min_length=1, max_length=200, description="每组款式和颜色选一个来源变体")
    sizes: list[Key] = Field(min_length=1, max_length=200)
    hero_version_id: Key = Field(description="商品媒体中已就绪的主图版本")
    source_colors: dict[Key, Key] = Field(default_factory=dict)
    retire_variant_ids: list[Key] = Field(default_factory=list, max_length=200, description="仅明确确认随尺码调整归档的变体")


Proposal = Annotated[Style | Variant | Sizes, Field(discriminator="kind")]


def permissions(state):
    scopes = state.machine_scopes
    read = "product.structure.read" in scopes
    grant = read and bool(getattr(state, "grant_owner", None)) and state.actor.startswith("machine:grant:")
    return dict(read=read, append=grant and state.role is Role.ADMIN and "product.structure.write" in scopes,
                sizes=grant and state.role in (Role.ADMIN, Role.EDITOR) and "product.sizes.write" in scopes)


def register(server, service, call):
    cache = PreviewCache()

    def readable(_):
        return permissions(get_http_request().state)["read"]

    def writable(_):
        rights = permissions(get_http_request().state)
        return rights["append"] or rights["sizes"]

    @server.tool(auth=readable, annotations=READ)
    def structure_options(product_key: Key) -> dict:
        """读取商品最新版本、款式、变体 ID、维度政策、可填字段和结构权限。主图版本从 product_get(include=["media"]) 获取。"""
        return call("structure_options", lambda ctx, state: dict(service.options(product_key, ctx), permissions=permissions(state)))

    def execute(ctx, state, proposal, code=None):
        sizes = isinstance(proposal, Sizes)
        if not permissions(state)["sizes" if sizes else "append"]:
            raise ToolError("没有该结构操作的授权")
        body = proposal.model_dump()
        digest = sha256(json.dumps([ctx.actor, body], sort_keys=True, allow_nan=False).encode()).digest()
        if code is None:
            current = service.options(proposal.product_key, ctx)
            if current["revision_id"] != proposal.expected_revision_id:
                raise ToolError("商品版本已改变，请重新读取 structure_options")
            styles = {s["style_id"]: s for s in current["styles"] if s["status"] == "active"}
            variants = {v["variant_id"]: v for s in styles.values() for v in s["variants"] if v["status"] == "active"}
            if isinstance(proposal, Variant) and proposal.style_id not in styles:
                raise ToolError("请选择活动款式")
            retiring = []
            if sizes:
                ids = proposal.source_variant_ids + proposal.retire_variant_ids
                if set(ids) - variants.keys() or any(len(set(group)) != len(group) for group in (proposal.source_variant_ids, proposal.retire_variant_ids)):
                    raise ToolError("请选择有效且不重复的来源和待归档变体")
                retiring = list(dict.fromkeys(proposal.retire_variant_ids + [
                    i for i in proposal.source_variant_ids if variants[i]["size"] is None]))
                if len(proposal.source_variant_ids) * len(set(proposal.sizes)) > 200:
                    raise ToolError("单次尺码组合不得超过 200")
            code = secrets.token_hex(24)
            cache.bind(code, digest, preview=True)
            return dict(proposal=body, confirmation_id=code, expires_in_seconds=300,
                        retiring=[variants[i] for i in retiring],
                        effect="按尺码复用或新增 SKU，归档无尺码来源及指定旧尺码" if sizes else "新增变体并分配内部 SKU",
                        validation="提交时校验维度、主图、SKU 唯一性和归档占用")
        cache.bind(code, digest, preview=False)
        ctx = replace(ctx, idempotency_key=sha256((ctx.actor + ":" + code).encode()).hexdigest())
        if sizes:
            body.pop("kind")
            for key in ("source_variant_ids", "sizes", "retire_variant_ids"):
                body[key] = tuple(body[key])
            return service.configure_sizes(SizeConfigurationCommand(**body), ctx).to_public()
        body["media_sha256"] = tuple(body["media_sha256"])
        return service.create(StructureCreateCommand(**body), ctx).to_public()

    @server.tool(auth=writable, annotations=READ)
    def structure_preview(proposal: Proposal) -> dict:
        """预览新增款式及首个变体(style)、已有款式新增变体(variant)、批量尺码配置(sizes)。展示提案和待归档清单，等待运营确认。"""
        return call("structure_preview", lambda ctx, state: execute(ctx, state, proposal))

    @server.tool(auth=writable, annotations={"readOnlyHint": False, "destructiveHint": True,
                                            "idempotentHint": True, "openWorldHint": False})
    def structure_apply(proposal: Proposal, confirmation_id: Annotated[str, Field(pattern="^[a-f0-9]{48}$")]) -> dict:
        """运营确认后原样提交提案与五分钟内的预览编号。返回版本及 SKU 分配结果。超时先回读，勿换编号重发。"""
        return call("structure_apply", lambda ctx, state: execute(ctx, state, proposal, confirmation_id))
