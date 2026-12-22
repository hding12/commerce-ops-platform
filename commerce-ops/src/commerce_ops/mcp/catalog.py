"""导航分类 MCP，复用分类 Application 的事务、版本、审计和重放。"""
from dataclasses import replace
from hashlib import sha256
import json
import secrets
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from ..application.contracts import Role
from ..application.product.edit import PreviewCache
from .edit import Key, Strict

Category = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
READ = {"readOnlyHint": True, "openWorldHint": False}


class Assignment(Strict):
    product_key: Key
    category_id: Category | None = Field(description="目标类目，null 表示人工标记待分类")
    expected_version: int = Field(ge=0, description="来自 catalog_list 的 classification_version")


class Classify(Strict):
    kind: Literal["classify"]
    updates: list[Assignment] = Field(min_length=1, max_length=100)
    change_reason: Key


class CategoryEdit(Strict):
    kind: Literal["category"]
    category_id: Category
    parent_id: Category | None = Field(description="顶级填 null")
    label: str = Field(min_length=1, max_length=120)
    sort_order: int = Field(ge=0)
    expected_taxonomy_version: int = Field(ge=1, description="来自 catalog_list 的 taxonomy_version")


Proposal = Annotated[Classify | CategoryEdit, Field(discriminator="kind")]


def permissions(state):
    scopes = state.machine_scopes
    read = "catalog.read" in scopes
    grant = read and bool(getattr(state, "grant_owner", None)) and state.actor.startswith("machine:grant:")
    return {"read": read,
            "classify": grant and state.role in (Role.EDITOR, Role.ADMIN) and "catalog.classify" in scopes,
            "category": grant and state.role is Role.ADMIN and "catalog.manage" in scopes}


def register(server, service, call):
    previews = PreviewCache()

    def readable(_):
        return permissions(get_http_request().state)["read"]

    def writable(_):
        rights = permissions(get_http_request().state)
        return rights["classify"] or rights["category"]

    @server.tool(auth=readable, annotations=READ)
    def catalog_list(product_keys: Annotated[list[Key], Field(min_length=1, max_length=100)] | None = None,
                     offset: Annotated[int, Field(ge=0)] = 0,
                     limit: Annotated[int, Field(ge=1, le=100)] = 100) -> dict:
        """返回导航树 categories、taxonomy_version 和归属 items（来源、路径、classification_version）。
        可按商品键筛选。next_offset 为 null 表示末页。permissions 为本授权的分类权限。"""
        def run(ctx, state):
            data = service.list_classifications(ctx)
            keys = set(product_keys or [])
            rows = [i for i in data["items"] if not keys or i["product_key"] in keys]
            return dict(categories=data["categories"], taxonomy_version=data["taxonomy_version"],
                        items=rows[offset:offset+limit], permissions=permissions(state),
                        next_offset=offset+limit if offset+limit < len(rows) else None)
        return call("catalog_list", run)

    @server.tool(auth=readable, annotations=READ)
    def catalog_suggest(name: Key, product_type_key: Key | None = None) -> dict:
        """按名称和可选商品类型建议导航类目。仅返回建议，不保存、不覆盖人工分类。"""
        return call("catalog_suggest", lambda ctx, _: service.suggest(name, product_type_key, ctx))

    def execute(ctx, state, proposal, code=None):
        if not permissions(state)[proposal.kind]:
            raise ToolError("缺少该分类操作的授权")
        body = proposal.model_dump(exclude={"kind"})
        digest = sha256(json.dumps([ctx.actor, proposal.model_dump()], sort_keys=True).encode()).digest()
        if code is not None:
            previews.bind(code, digest, preview=False)
            key = sha256((ctx.actor + ":" + code).encode()).hexdigest()
            method = service.apply_classifications if isinstance(proposal, Classify) else service.update_category
            return method(context=replace(ctx, idempotency_key=key), **body)
        data = service.list_classifications(ctx)
        nodes = {c["category_id"]: c for c in data["categories"]}
        if isinstance(proposal, Classify):
            rows = {i["product_key"]: i for i in data["items"]}
            if len({u.product_key for u in proposal.updates}) != len(proposal.updates):
                raise ToolError("商品键不能重复")
            before = []
            for u in proposal.updates:
                row = rows.get(u.product_key)
                if not row or row["classification_version"] != u.expected_version:
                    raise ToolError("商品不存在或分类版本已变化，请重新查询")
                if u.category_id is not None and u.category_id not in nodes:
                    raise ToolError("目标类目不存在")
                before.append(row)
        else:
            if data["taxonomy_version"] != proposal.expected_taxonomy_version:
                raise ToolError("分类树已变化，请重新查询")
            before = nodes.get(proposal.category_id)
            if proposal.parent_id is not None and proposal.parent_id not in nodes:
                raise ToolError("父类目不存在")
        identifier = secrets.token_hex(24)
        previews.bind(identifier, digest, preview=True)
        return dict(before=before, proposal=proposal.model_dump(), confirmation_id=identifier, expires_in_seconds=300)

    @server.tool(auth=writable, annotations=READ)
    def catalog_preview(proposal: Proposal) -> dict:
        """预览导航分类变更。classify 单件或批量归类，category 按 ID 新建或完整更新名称、父级和排序。
        before 为原归属或原节点，新建为 null。展示前后差异并等待运营确认，提交时再次校验业务规则。"""
        return call("catalog_preview", lambda ctx, state: execute(ctx, state, proposal))

    @server.tool(auth=writable, annotations={"readOnlyHint": False, "destructiveHint": True,
                                           "idempotentHint": True, "openWorldHint": False})
    def catalog_apply(proposal: Proposal, confirmation_id: Annotated[str, Field(pattern="^[a-f0-9]{48}$")]) -> dict:
        """仅在运营确认后提交相同提案和预览编号。5 分钟内同编号可重放，超时先查归属或树版本。"""
        return call("catalog_apply", lambda ctx, state: execute(ctx, state, proposal, confirmation_id))
