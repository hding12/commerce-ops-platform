"""商品编辑。字段修改在同一商品的一个 Revision 中提交。"""
from collections import OrderedDict
from dataclasses import dataclass, replace
import json
import secrets
from threading import Lock
import time
from hashlib import sha256

from core.product_types import FieldType, TextConstraint
from core.v2 import (Confidence, FieldScope, FieldState, FieldValue, FormalText,
                     ItemStatus, ProductStatus, SupplementalFact)
from core.v2.errors import DomainError
from core.v2.serialization import field_value_to_dict
from ..contracts import (Capability, ConflictError, InvalidArgumentError,
                         InvalidStateError, PermissionDeniedError)
from ..contracts._tokens import clean_free_text, clean_required_token
from ..intake.generic_adapter import GENERIC_FACT_PRIMARY_FIELDS
from ..mutation.contracts import MutationRequest
from ..system.product_access import MCP_EDITS
from .management import ProductManagementCommand
from .source_description import SourceDescriptionCommand
from .type_correction import corrected_product, TypeCorrectionPrecondition, OPERATION
from .variant_dimensions import VariantDimensionsCommand

BATCH = "product.fields.batch"
FACT_KEYS = frozenset(row[0] for row in GENERIC_FACT_PRIMARY_FIELDS)


def require(condition, message):
    if not condition:
        raise InvalidArgumentError(message)


def scope_for(change, definition):
    kind = change["kind"]
    if kind == "field":
        if change.get("style_id") or change["key"] in FACT_KEYS:
            return "facts"
        if definition and any(x.field_key == change["key"] and x.field_type is FieldType.TEXT
                              for x in definition.fields):
            return "copy"
        return "facts"
    return {"name": "copy", "supplement": "facts", "dimensions": "dimensions",
            "source": "source", "type": "type", "status": "status"}[kind]


def _field(product, definition, c):
    style_id = c.get("style_id")
    entity = product
    scope = FieldScope.PRODUCT
    if style_id is not None:
        scope = FieldScope.STYLE
        entity = next((s for s in product.styles if s.style_id == style_id
                       and s.status is ItemStatus.ACTIVE), None)
        require(entity is not None, "款式不存在或已归档")
    key = c["key"]
    entry = next((f for f in definition.fields if f.field_key == key), None)
    require(entry is not None, "未注册的商品属性")
    policy = next((p for p in entry.scope_policies if p.scope is scope), None)
    require(policy is not None, "属性不属于该层级")
    require(key in entity.fields or key in FACT_KEYS or key == "descripcion_factual"
            or c["action"] == "inherit", "只能修改已有文本属性")
    if c["action"] == "set":
        require(entry.field_type is FieldType.TEXT and isinstance(entry.constraints, TextConstraint),
                "仅可设置文本属性")
        text = FormalText(c["value"])
        require(len(text.value) <= entry.constraints.max_length, "属性内容过长")
        new = FieldValue(FieldState.VALUE, value=text)
    else:
        state = {"clear": FieldState.UNSET, "inherit": FieldState.INHERIT}[c["action"]]
        require(state in policy.allowed_states, "商品类型不允许该状态")
        if state is FieldState.INHERIT:
            parent = product.fields.get(key)
            require(style_id and parent and parent.state is FieldState.VALUE, "没有可继承的商品属性")
        else:
            require(not policy.required, "不能清空必填属性")
            if not style_id:
                require(not any(s.fields.get(key) and s.fields[key].state is FieldState.INHERIT
                                for s in product.styles), "请先处理继承此值的款式")
        new = FieldValue(state)
    updated = replace(entity, fields={**entity.fields, key: new})
    if not style_id:
        return updated
    return replace(product, styles=tuple(updated if s is entity else s for s in product.styles))


def _supplement(product, definition, c):
    key = c["key"]
    require(not any(f.field_key == key for f in definition.fields), "补充事实不能覆盖正式属性")
    facts = {f.key: f for f in product.supplementary_facts}
    if c["action"] == "clear":
        require(key in facts, "补充事实不存在")
        del facts[key]
    else:
        facts[key] = SupplementalFact(key, c["name_es"], c["value_es"],
                                      c.get("explanation_zh"), source="user",
                                      confidence=Confidence(c["confidence"]))
    return replace(product, supplementary_facts=tuple(facts.values()))


def apply_fields(product, registry, changes):
    definition = registry.require(product.product_type_key, product.adapter_version)
    seen = set()
    for c in changes:
        target = (c["kind"], c.get("style_id"), c.get("key"))
        require(target not in seen, "同一字段不能重复修改")
        seen.add(target)
        if c["kind"] == "name":
            product = replace(product, name=FormalText(c["value"]))
        elif c["kind"] == "field":
            product = _field(product, definition, c)
        elif c["kind"] == "supplement":
            product = _supplement(product, definition, c)
        else:
            raise InvalidArgumentError("不支持混合提交此操作")
    return product


@dataclass(frozen=True)
class BatchCheck:
    facts: object
    changes: tuple
    key: str
    revision: str

    def check(self, request, latest):
        if (request.operation != BATCH or not latest or latest.product_key != self.key
                or latest.revision_id != self.revision or request.parent_revision_id != self.revision
                or request.revision_number != latest.revision_number + 1):
            raise ConflictError("商品版本已变化")
        product = self.facts.reader.get(self.key, self.revision)
        if not product or product.status is ProductStatus.ARCHIVED:
            raise InvalidStateError("商品不可编辑")
        expected = apply_fields(product, self.facts.product_types, self.changes)
        if (request.snapshot != self.facts.snapshots.make_snapshot(expected, request.snapshot.revision_id)
                or request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256):
            raise ConflictError("变更范围不符")


def _value(field):
    if not field:
        return None
    return field_value_to_dict(field)


def project(product, c):
    kind = c["kind"]
    if kind == "name":
        return product.name.value
    if kind == "field":
        obj = next(s for s in product.styles if s.style_id == c["style_id"]) if c.get("style_id") else product
        return _value(obj.fields.get(c["key"]))
    if kind == "supplement":
        fact = next((f for f in product.supplementary_facts if f.key == c["key"]), None)
        return None if not fact else dict(name_es=fact.name_es.value, value_es=fact.value_es.value,
                                           confidence=fact.confidence.value)
    if kind == "type":
        return [product.product_type_key, product.adapter_version]
    if kind == "status":
        return product.status.value
    if kind == "dimensions":
        dims = next(v.dimensions for s in product.styles for v in s.variants if v.variant_id == c["variant_id"])
        return dict(color=dims.color, size=dims.size)
    return "已填写" if product.source_description else "空"


class PreviewCache:
    """短时保存申请摘要，不保存商品资料。重启、过期或超出容量后须重新预览。"""

    def __init__(self):
        self.entries = OrderedDict()
        self.lock = Lock()

    def bind(self, identifier, digest, *, preview):
        with self.lock:
            now = time.monotonic()
            while self.entries and next(iter(self.entries.values()))[0] <= now:
                self.entries.popitem(last=False)
            if not preview:
                if self.entries.get(identifier, (None, None))[1] != digest:
                    raise ConflictError("预览已失效或内容不一致，请重新预览")
                return
            if len(self.entries) >= 512:
                self.entries.popitem(last=False)
            self.entries[identifier] = (now + 300, digest)


class ProductEdits:
    def __init__(self, facts, management, dimensions, source):
        self.facts, self.management = facts, management
        self.dimensions, self.source = dimensions, source
        self.previews = PreviewCache()

    def edit(self, ctx, scopes, proposal, confirmation_id=None):
        preview = confirmation_id is None
        identifier = secrets.token_hex(24) if preview else confirmation_id
        mutation_key = sha256((ctx.actor + "\0" + identifier).encode()).hexdigest()
        ctx = replace(ctx, request_id=mutation_key[:32], idempotency_key=mutation_key)
        digest = sha256(json.dumps([ctx.actor, proposal], sort_keys=True).encode()).digest()
        if not preview:
            self.previews.bind(identifier, digest, preview=False)
        key = proposal["product_key"]
        revision = proposal["expected_revision_id"]
        changes = proposal["changes"]
        old, new, request, checker, factory = self.prepare(
            ctx, scopes, key, revision, proposal["change_reason"], changes, preview=preview)
        if preview:
            checker.check(request, self.facts.metadata.latest(key))
            differences = [
                dict(index=i, kind=c["kind"], key=c.get("key"), style_id=c.get("style_id"),
                     before=project(old, c), after=project(new, c))
                for i, c in enumerate(changes)
            ]
            self.previews.bind(identifier, digest, preview=True)
            return dict(product_key=key, expected_revision_id=revision, differences=differences,
                        confirmation_id=identifier, expires_in_seconds=300)
        result = factory(checker).execute(request)
        return dict(product_key=key, revision_id=result.revision_id, replayed=result.replayed)

    def prepare(self, ctx, scopes, key, revision, reason, changes, *, preview):
        if not ctx.has_capability(Capability.PRODUCT_WRITE) or not ctx.idempotency_key:
            raise PermissionDeniedError("需要商品写入权限和幂等键")
        require(1 <= len(changes) <= 20, "一次修改 1 至 20 项")
        key = clean_required_token(key, field="product_key")
        revision = clean_required_token(revision, field="expected_revision_id")
        reason = clean_free_text(reason, field="change_reason")
        require(reason, "请填写修改原因")
        f = self.facts
        meta = f.metadata.latest(key) if preview else f.metadata.get(revision)
        if not meta or meta.product_key != key or meta.revision_id != revision:
            raise ConflictError("请重新读取商品版本")
        product = f.reader.get(key, revision)
        require(product is not None, "商品不存在")
        definition = f.product_types.get(product.product_type_key, product.adapter_version)
        for change in changes:
            if "product.mcp." + scope_for(change, definition) not in scopes:
                raise PermissionDeniedError("未授权此编辑操作")
        c = changes[0]
        kind = c["kind"]
        if product.status is ProductStatus.ARCHIVED and kind != "status":
            raise InvalidStateError("请先取消归档")
        if kind in ("status", "dimensions", "source", "type"):
            require(len(changes) == 1, "状态、变体、备注和类型需单独提交")
        try:
            if kind == "status":
                cmd = ProductManagementCommand(key, revision, c["action"], reason)
                return self.management.prepare_edit(cmd, ctx)
            if kind == "dimensions":
                cmd = VariantDimensionsCommand(key, c["variant_id"], revision, c["dimensions"], reason)
                return self.dimensions.prepare_edit(cmd, ctx)
            if kind == "source":
                cmd = SourceDescriptionCommand(key, revision, c["value"], reason)
                return self.source.prepare_edit(cmd, ctx)
            if kind == "type":
                updated = corrected_product(product, f.product_types, c["target_key"], c["target_version"])
                checker = TypeCorrectionPrecondition(products=f.reader, registry=f.product_types, snapshots=f.snapshots)
                operation = OPERATION
            else:
                updated = apply_fields(product, f.product_types, changes)
                checker = BatchCheck(f, tuple(changes), key, revision)
                operation = BATCH
        except DomainError:
            raise InvalidArgumentError("请检查商品类型、字段及西语内容") from None
        digest = sha256((ctx.actor+"\0"+ctx.idempotency_key).encode()).hexdigest()
        request = MutationRequest(mutation_id="edit-"+digest[:32], operation=operation, context=ctx,
                                  snapshot=f.snapshots.make_snapshot(updated, digest),
                                  revision_number=meta.revision_number+1, parent_revision_id=revision,
                                  change_reason=reason, restored_from_revision_id=None)
        return product, updated, request, checker, f.executor_factory

    def capabilities(self, ctx, scopes, key):
        """按当前 Revision 返回允许构造的字段动作；提交仍需预览及锁内校验。"""
        if not ctx.has_capability(Capability.READ):
            raise PermissionDeniedError("需要商品读取权限")
        key = clean_required_token(key, field="product_key")
        meta = self.facts.metadata.latest(key)
        if meta is None:
            raise InvalidArgumentError("商品不存在")
        product = self.facts.reader.get(key, meta.revision_id)
        registry = self.facts.product_types
        definition = registry.get(product.product_type_key, product.adapter_version)
        fields = []
        editable = product.status is not ProductStatus.ARCHIVED
        if definition and editable:
            for entity, style_id, scope in [(product, None, FieldScope.PRODUCT)] + [
                (s, s.style_id, FieldScope.STYLE) for s in product.styles if s.status is ItemStatus.ACTIVE
            ]:
                for entry in definition.fields:
                    policy = next((p for p in entry.scope_policies if p.scope is scope), None)
                    if not policy:
                        continue
                    c = dict(kind="field", key=entry.field_key, style_id=style_id)
                    permission = "product.mcp." + scope_for(c, definition)
                    if permission not in scopes:
                        continue
                    actions = []
                    present = entry.field_key in entity.fields or entry.field_key in FACT_KEYS or entry.field_key == "descripcion_factual"
                    if present and entry.field_type is FieldType.TEXT and isinstance(entry.constraints, TextConstraint):
                        actions.append("set")
                    inherited = not style_id and any(
                        s.fields.get(entry.field_key) and s.fields[entry.field_key].state is FieldState.INHERIT
                        for s in product.styles)
                    if present and FieldState.UNSET in policy.allowed_states and not policy.required and not inherited:
                        actions.append("clear")
                    parent = product.fields.get(entry.field_key)
                    if style_id and FieldState.INHERIT in policy.allowed_states and parent and parent.state is FieldState.VALUE:
                        actions.append("inherit")
                    if actions:
                        fields.append(dict(key=entry.field_key, style_id=style_id, type=entry.field_type.value,
                                           actions=actions, required_scope=permission,
                                           max_length=getattr(entry.constraints, "max_length", None)))
        targets = []
        if editable and "product.mcp.type" in scopes:
            for target in registry.type_keys():
                for version in registry.versions(target):
                    try:
                        corrected_product(product, registry, target, version)
                    except (InvalidStateError, DomainError):
                        continue
                    targets.append(dict(target_key=target, target_version=version))
        # 状态仅声明候选动作，引用、完整性等条件交由原服务预览检查。
        states = {"active":["archive"], "stopped":["archive","resume"], "archived":["restore"]}
        return dict(product_key=key, revision_id=meta.revision_id,
                    product_type_key=product.product_type_key, adapter_version=product.adapter_version,
                    fields=fields, type_targets=targets,
                    status_candidates=states.get(product.status.value, []) if "product.mcp.status" in scopes else [],
                    permissions={k:k in scopes for k in MCP_EDITS},
                    editable=editable, definition_available=definition is not None,
                    note="动作清单不代表提交已获准。先预览，按当时版本、引用及维护状态检查。")
