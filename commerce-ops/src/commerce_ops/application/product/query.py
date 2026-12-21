"""普通商品只读投影。独立于渠道、入库及来源备注权限。"""
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from ..contracts import (
    Capability, ConflictError, ExecutionContext, InvalidStateError,
    NotFoundError, PermissionDeniedError,
)


def _pick(row, *names):
    return {key: row[key] for key in names if key in row}


def ordinary_product(product):
    """保留正式事实，排除内部解释、导入渠道及尺码表标识。"""
    return {
        **_pick(product, "product_id", "product_key", "product_type_key", "adapter_version",
                "name", "status", "fields"),
        "size_measurements": [
            _pick(m, "record_key", "sku_refs", "size_label", "measurement_type", "values")
            for m in product.get("size_measurements", ())
        ],
        "supplementary_facts": [
            _pick(f, "key", "name_es", "value_es", "confidence")
            for f in product.get("supplementary_facts", ())
        ],
    }


def _read(ctx):
    if not isinstance(ctx, ExecutionContext) or not ctx.has_capability(Capability.READ):
        raise PermissionDeniedError("需要商品读取权限")


def _classification(snapshot):
    return {item["product_key"]: _pick(item, "category_id", "category_path")
            for item in snapshot["items"]}


@dataclass(frozen=True)
class ProductQuery:
    catalog: Any
    classification: Any
    structure: Any
    packaging: Any
    workspace: Any
    gallery: Any
    hero: Any

    def search(self, ctx, *, q="", category_id="", status="", sku="", limit=100, offset=0):
        _read(ctx)
        match = self.structure.find_sku(sku, ctx) if sku else None
        snapshot = self.classification.list_classifications(ctx)
        categories = _classification(snapshot)
        rows = []
        term = q.strip().casefold()
        if not sku or match:
            for item in self.catalog.list_products(ctx).to_public()["items"]:
                key = item["product_key"]
                if key not in categories or (match and key != match[0]):
                    continue
                if status and item["status"] != status:
                    continue
                if term not in f"{key} {item['name']}".casefold():
                    continue
                category = categories[key]
                if category_id == "__unclassified__":
                    if category["category_id"] is not None:
                        continue
                elif category_id and category_id not in category["category_path"]:
                    continue
                row = _pick(item, "product_key", "name", "status", "product_type_key",
                            "revision_id", "thumbnail_sha256", "style_count", "variant_count")
                if match:
                    current = self.workspace.query(key, ctx).to_public()
                    if current["product_key"] != key or current["revision_id"] != row["revision_id"]:
                        raise ConflictError("商品版本已变化，请重新查询")
                    if not any(v["variant_id"] == match[1] and v["internal_sku"] == sku
                               for style in current["styles"] for v in style["variants"]):
                        continue
                    row["matched_variant_id"] = match[1]
                rows.append({**row, **category})
        rows.sort(key=lambda item: item["product_key"])
        end = offset + limit
        return dict(items=rows[offset:end], total=len(rows), offset=offset, limit=limit,
                    next_offset=end if end < len(rows) else None,
                    categories=[_pick(c, "category_id", "parent_id", "label", "sort_order")
                                for c in snapshot["categories"]],
                    taxonomy_version=snapshot["taxonomy_version"])

    def details(self, keys, ctx):
        _read(ctx)
        snapshot = self.classification.list_classifications(ctx)
        categories = _classification(snapshot)
        if any(key not in categories for key in keys):
            raise NotFoundError("商品不存在")
        return {"items": [self._detail(key, categories[key], ctx) for key in keys],
                "taxonomy_version": snapshot["taxonomy_version"]}

    def _detail(self, key, category, ctx):
        facts = self.structure.facts(key, ctx)
        workspace = self.workspace.query(key, ctx).to_public()
        packages = self.packaging.list(key, ctx)
        revision = facts["revision_id"]
        if (facts["product"]["product_key"] != key or workspace["product_key"] != key
                or packages["product_key"] != key or workspace["revision_id"] != revision
                or packages["current_product_revision_id"] != revision):
            raise ConflictError("商品版本已变化，请重新查询")
        variants = {v["variant_id"]: v for s in workspace["styles"] for v in s["variants"]}
        styles = []
        for style in facts["styles"]:
            items = []
            for variant in style["variants"]:
                v = variants.get(variant["variant_id"])
                if not v or v["variant_key"] != variant["variant_key"]:
                    raise ConflictError("商品变体已变化，请重新查询")
                items.append({
                    **_pick(variant, "variant_id", "variant_key", "name", "status", "dimensions", "fields"),
                    **_pick(v, "internal_sku", "media_group_id", "shared_detail_media"),
                    "detail_sha256s": [m["sha256"] for m in v["detail_media"]],
                })
            styles.append({**_pick(style, "style_id", "style_key", "name", "status", "fields"),
                           "variants": items})
        heroes = []
        for version in self.hero.list(key, ctx):
            data = version.to_public()
            if data["product_key"] != key:
                raise InvalidStateError("主图版本归属不一致")
            heroes.append({**_pick(data, "hero_version_id", "version_name", "status"),
                           "bindings": [_pick(b, "variant_id", "sha256") for b in data["bindings"]]})
        packaging = []
        for item in packages["items"]:
            row = _pick(item, "packaging_id", "kind", "name", "units_per_sale", "internal_skus",
                        "hero_version_id", "hero_sha256", "detail_sha256s", "active", "version")
            if "components" in item:
                row["components"] = [_pick(c, "internal_sku", "quantity") for c in item["components"]]
            packaging.append(row)
        return {
            "revision_id": revision, **category,
            "product": ordinary_product(facts["product"]),
            "styles": styles, "hero_versions": heroes, "packaging": packaging,
            "gallery": [dict(sha256=a.sha256, width=a.width, height=a.height)
                        for a in self.gallery.list(key, ctx)],
        }

    def preview(self, key, digest, ctx):
        _read(ctx)
        image = self.gallery.read_thumbnail(key, digest, ctx)
        if image.image_format != "webp" or sha256(image.content).hexdigest() != image.sha256:
            raise InvalidStateError("商品预览图无效")
        return image.content
