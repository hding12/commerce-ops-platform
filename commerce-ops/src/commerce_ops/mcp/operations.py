"""商品媒体、测量、包装与手工入库的显式 MCP 操作。"""
from dataclasses import replace
from hashlib import sha256
import json
import secrets
from typing import Annotated, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from ..application.contracts import Role, CommerceOpsError
from ..application.product.edit import PreviewCache
from ..application.product.size_measurements import SizeMeasurementsCommand
from ..web.api import media_detail as detail, media_hero_actions as hero, media_gallery as gallery
from .edit import Key, Strict
from .transfer import Transfers, File, Digest, download, MAX_FILE

READ = {"readOnlyHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}
Code = Annotated[str, Field(pattern="^[0-9a-f]{48}$", description="省略仅预览，运营确认后原样重传参数和编号，5 分钟有效")]
Offset = Annotated[int, Field(ge=0)]


class Value(Strict):
    dimension: Key
    label_es: Key
    unit: Literal["cm", "mm", "in"]
    minimum: Key
    maximum: Key


class Record(Strict):
    record_key: Key
    sku_refs: list[Key] = Field(min_length=1, max_length=64)
    size_label: Key
    measurement_type: Literal["body", "garment", "flat"]
    values: list[Value] = Field(min_length=1, max_length=32)


class Pack(Strict):
    expected_version: int = Field(ge=0, description="新建为 0，修改使用包装当前版本")
    expected_product_revision_id: Key
    base_unit_confirmed: bool = False


class Uniform(Pack):
    kind: Literal["uniform"]
    packaging_id: Key | None = None
    units_per_sale: int = Field(ge=2)
    internal_skus: list[Key] = Field(min_length=1)
    hero_version_id: Key


class Component(Strict):
    internal_sku: Key
    quantity: int = Field(ge=1)


class Bundle(Pack):
    kind: Literal["fixed_bundle"]
    packaging_id: Key | None = None
    name: Key
    components: list[Component] = Field(min_length=1)
    hero_sha256: Digest | None
    detail_sha256s: list[Digest]


class Toggle(Pack):
    kind: Literal["active"]
    packaging_id: Key
    active: bool


def permits(state, scope):
    return (bool(getattr(state, "grant_owner", None)) and state.actor.startswith("machine:grant:")
            and scope in state.machine_scopes
            and (not scope.startswith("intake.") or state.role is Role.ADMIN))


def allowed(scope):
    return lambda _: permits(get_http_request().state, scope)


def register(server, app, call, media, intake):
    cache = PreviewCache()
    files = Transfers()

    def confirm(ctx, code, operation, target, body, apply, **info):
        digest = sha256(json.dumps([ctx.actor, operation, target, body], sort_keys=True,
                                   allow_nan=False).encode()).digest()
        if code is None:
            identifier = secrets.token_hex(24)
            cache.bind(identifier, digest, preview=True)
            return dict(operation=operation, target=target, proposal=body, confirmation_id=identifier,
                        expires_in_seconds=300, **info)
        cache.bind(code, digest, preview=False)
        idem = sha256((ctx.actor + ":" + code).encode()).hexdigest()
        return apply(replace(ctx, idempotency_key=idem))

    if media or intake:
        @server.tool(auth=lambda _: any(permits(get_http_request().state, k) for k in
                     ("product.media.write", "intake.write")), annotations={**WRITE, "destructiveHint": False})
        def image_stage(digest: Digest, total: Annotated[int, Field(ge=1, le=MAX_FILE)],
                        offset: Offset, data: Annotated[str, Field(min_length=4, max_length=24576)]) -> dict:
            """暂存 JPEG/PNG/WebP。digest 为整图 SHA256，total 和 offset 为字节数。每块最多 18432 字节后转 Base64。
            从 0 顺序上传，complete=true 后用摘要引用。仅本授权可用，空闲 15 分钟失效，不写正式图库。"""
            return call("image_stage", lambda ctx, _: files.put(ctx.actor, digest, offset, data, total))

    if media:
        @server.tool(auth=allowed("product.mcp.media.read"), annotations=READ)
        def media_workspace(product_key: Key, hero_version_id: Key | None = None) -> dict:
            """查询工作区、图库及主图版本。指定 hero_version_id 时仅返回该版本详情。"""
            def read(ctx, _):
                if hero_version_id:
                    version = media.hero_query.get(product_key, hero_version_id, ctx).to_public()
                    if version["product_key"] != product_key or version["hero_version_id"] != hero_version_id:
                        raise ToolError("主图版本归属不符")
                    return version
                return dict(workspace=media.workspace_query.query(product_key, ctx).to_public(),
                            gallery=gallery._project_listing(media.gallery_query.list(product_key, ctx)),
                            heroes=[v.to_public() for v in media.hero_query.list(product_key, ctx)])
            return call("media_workspace", read)

        @server.tool(auth=allowed("product.mcp.media.read"), annotations=READ)
        def image_original(product_key: Key, digest: Digest, offset: Offset = 0) -> dict:
            """按商品归属读取原图 Base64 分块。依次取 next_offset 直至 null，解码拼接后核对 SHA256。"""
            def read(ctx, _):
                blob = media.gallery_query.read(product_key, digest, ctx)
                return download(blob.content, offset, "image/" + blob.image_format, digest)
            return call("image_original", read)

        @server.tool(auth=allowed("product.media.write"), annotations=WRITE)
        def gallery_upload(product_key: Key, images: Annotated[list[File], Field(min_length=1, max_length=30)],
                           confirmation_id: Code | None = None) -> dict:
            """将 image_stage 暂存图片加入商品图库。省略编号预览，确认后按顺序逐图提交，非整批事务。核对每项结果。"""
            def run(ctx, _):
                if len({i.sha256 for i in images}) != len(images):
                    raise ToolError("同批不能重复图片")
                for image in images:
                    files.get(ctx.actor, image.sha256)

                def save(c):
                    results = []
                    for image in images:
                        idem = sha256((c.idempotency_key + image.sha256).encode()).hexdigest()
                        command = gallery.GalleryUploadCommand(context=replace(c, idempotency_key=idem),
                            mutation_id=gallery.derive_gallery_mutation_id(actor=c.actor, idempotency_key=idem),
                            product_key=product_key, basename=image.name, content=files.get(c.actor, image.sha256))
                        try:
                            result = gallery._project_upload_result(media.gallery_upload.upload(command))
                        except CommerceOpsError as exc:
                            results.append(dict(digest=image.sha256, error=exc.code.value))
                            break
                        results.append(dict(digest=image.sha256, result=result))
                    return dict(items=results, requested=len(images), completed=sum("result" in r for r in results))
                return confirm(ctx, confirmation_id, "gallery_upload", product_key,
                               [i.model_dump() for i in images], save)
            return call("gallery_upload", run)

        @server.tool(auth=allowed("product.media.write"), annotations=WRITE)
        def hero_change(product_key: Key, proposal: hero._HeroActionBody, confirmation_id: Code | None = None) -> dict:
            """主图草稿新建、复制、改名、单变体或款色组绑定与解除、定稿、归档或删除草稿。先预览，运营确认后传编号。"""
            def run(ctx, _):
                body = proposal.model_dump()
                return confirm(ctx, confirmation_id, "hero_change", product_key, body,
                    lambda c: json.loads(hero._execute_action(media.hero_mutation, product_key=product_key,
                                                               payload=body, ctx=c).body)["data"])
            return call("hero_change", run)

        @server.tool(auth=allowed("product.media.write"), annotations=WRITE)
        def detail_change(product_key: Key, proposal: detail._DetailActionBody, confirmation_id: Code | None = None) -> dict:
            """设置详情图顺序、共享组、替换、移动或应用至全部。版本取 media_workspace。空数组清空，先预览再确认。"""
            def run(ctx, _):
                body = proposal.model_dump()
                return confirm(ctx, confirmation_id, "detail_change", product_key, body,
                    lambda c: json.loads(detail._execute_action(media.detail_action, product_key=product_key,
                                                               payload=body, ctx=c).body)["data"])
            return call("detail_change", run)

    pack = app.state.sales_packaging
    if pack:
        @server.tool(auth=allowed("product.packaging.read"), annotations=READ)
        def packaging_list(product_key: Key) -> dict:
            """查询销售包装、组成、版本、状态和基础销售单位确认要求。"""
            def read(ctx, state):
                return {**pack.list(product_key, ctx), "can_write": permits(state, "product.packaging.write")}
            return call("packaging_list", read)

        @server.tool(auth=allowed("product.packaging.write"), annotations=WRITE)
        def packaging_change(product_key: Key, proposal: Annotated[Uniform | Bundle | Toggle, Field(discriminator="kind")],
                             confirmation_id: Code | None = None) -> dict:
            """uniform 多件装，fixed_bundle 同商品固定组合，active 启停。先预览后确认。仅运营明确确认单件基础时设置 base_unit_confirmed。"""
            def run(ctx, _):
                body = proposal.model_dump()
                def save(c):
                    if isinstance(proposal, Toggle):
                        return pack.set_active(product_key, context=c, **proposal.model_dump(exclude={"kind"}))
                    return pack.save(product_key, context=c, **body)
                return confirm(ctx, confirmation_id, "packaging_change", product_key, body, save)
            return call("packaging_change", run)

    measures = app.state.size_measurements
    if measures:
        @server.tool(auth=allowed("product.mcp.measurements"), annotations=READ)
        def measurement_options(product_key: Key) -> dict:
            """查询测量记录、商品版本及本商品可选 SKU，写入只选活动 SKU。"""
            return call("measurement_options", lambda ctx, _: measures.get(product_key, ctx).to_public())

        @server.tool(auth=allowed("product.mcp.measurements"), annotations=WRITE)
        def measurement_change(product_key: Key, expected_revision_id: Key, change_reason: Key,
                               records: Annotated[list[Record], Field(min_length=1, max_length=128)],
                               confirmation_id: Code | None = None) -> dict:
            """按 record_key 新增或整条更新，保留未提交记录。values 为该行全部测量值，正小数字符串。先预览再确认。"""
            def run(ctx, _):
                current = measures.get(product_key, ctx).to_public()
                if current["revision_id"] != expected_revision_id:
                    raise ToolError("请回读测量记录和最新版本，核实是否已保存")
                merged = {r["record_key"]: r for r in current["records"]}
                if len({r.record_key for r in records}) != len(records):
                    raise ToolError("测量记录键重复")
                before = [merged.get(r.record_key) for r in records]
                for r in records:
                    merged[r.record_key] = {**merged.get(r.record_key, {}), **r.model_dump()}
                command = SizeMeasurementsCommand(product_key, expected_revision_id, list(merged.values()), change_reason)
                return confirm(ctx, confirmation_id, "measurement_change", product_key,
                    dict(expected_revision_id=expected_revision_id, change_reason=change_reason,
                         records=[r.model_dump() for r in records]),
                    lambda c: measures.update(command, c).to_public(), before=before)
            return call("measurement_change", run)

    if intake:
        from .manual import register_manual
        register_manual(server, call, intake, files, confirm)
