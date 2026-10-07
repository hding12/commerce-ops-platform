"""IntakeReviewService / ReviewAction 白名单 + CAS 服务（S3-04）定向单元测试。

全部内存 fake（线性 CAS Session Repository），不触碰正式 state / secrets /
媒体 / 网络 / 数据库。

覆盖（任务合同 + 验收点；状态机深层语义已由 test_intake_review.py 覆盖，
这里只做服务层白名单 / 参数校验 / 门禁 / 单次 CAS 的代表性正反例）：

- 公开面：``ReviewAction`` 白名单成员与稳定字符串码；``ReviewCommand`` 构造即
  fail-closed（缺 context / 非映射 params / 非字符串 key / 未知 action /
  非法 session_id / 负 expected_version）；repr 不泄漏内容。
- 每类动作的**正向**代表性执行：结构/字段编辑、Style/Variant 创建重命名删除
  移动合并拆分、媒体分配/解绑/排序、未采用排序、Product Type 切换、
  refresh_validation —— 均 CAS 一次、version+1、持久化生效。
- fail-closed 反例：未知键 / 缺必填 / 错误类型在过渡前拒绝且零保存；Viewer
  （无 product.write）在任何 Session IO 前拒绝且零保存；Session 缺失 / 版本
  漂移拒绝且零保存；白名单动作过渡失败（状态/冲突/未知 id）零保存；并发 CAS
  冲突原样抛回、不覆盖并发状态。
- 错误不回显业务值：details 只含 field / reason（抽样断言）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.intake import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
)
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.workflow_review import (
    IntakeReviewService,
    ReviewAction,
    ReviewCommand,
)

UTC = timezone.utc

SECRET_MARKER = "texto-original-secreto"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _times() -> tuple[datetime, datetime]:
    base = _now() - timedelta(minutes=3)
    return base, base + timedelta(minutes=1)


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


SUMMARY = json.dumps(
    {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": "lm_studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "intake-model",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    },
    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
)

PRODUCT_FIELD_VALUE = _canon({"locale": "es-CL", "value": "Nike"})


def _pfield(key: str, value: str | None = None) -> ProposalField:
    value = PRODUCT_FIELD_VALUE if value is None else value
    return ProposalField(
        field_key=key,
        value_json=value,
        original_ai_value_json=value,
        label_zh="品牌",
        explanation_zh="品牌说明",
        confidence=Confidence.HIGH,
        evidence=(EvidenceItem("adapter", "src_1", "抽取自原始内容"),),
    )


def _variant(
    variant_id: str,
    review_name: str,
    *,
    hero: tuple[str, ...] = (),
    detail: tuple[str, ...] = (),
    fields: tuple[ProposalField, ...] = (),
) -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id,
        review_name=review_name,
        hero_media_ids=hero,
        detail_media_ids=detail,
        fields=fields,
    )


def _style(
    style_id: str,
    name_es: str,
    variants: tuple[DraftVariant, ...],
    *,
    fields: tuple[ProposalField, ...] = (),
) -> DraftStyle:
    return DraftStyle(style_id=style_id, name_es=name_es, variants=variants, fields=fields)


def _proposal() -> ProposalDraft:
    """代表性两 Style / 三 Variant / 含媒体与容器字段的审核稿。"""
    va_1 = _variant(
        "va_1", "Rojo / M", hero=("h_1", "h_2"), detail=("d_1",),
        fields=(_pfield("v_field_1", _canon({"locale": "es-CL", "value": "poliamida"})),),
    )
    va_2 = _variant("va_2", "Rojo / L", hero=("h_3",), detail=("d_2",))
    va_3 = _variant("va_3", "Azul / M", hero=("h_4",), detail=("d_3",))
    return ProposalDraft(
        ai_run_id="run_1",
        product_type_key="calzas_deportivas",
        adapter_version="1.0.0",
        product_key_candidate="calzas-rojas",
        name_es="Calzas rojas",
        initial_hero_version_name="首版主图",
        product_fields=(_pfield("marca"),),
        styles=(
            _style("st_1", "Único", (va_1, va_2), fields=(_pfield("s_field_1"),)),
            _style("st_2", "Segundo", (va_3,)),
        ),
        unused_media_ids=("u_1",),
        generated_at=datetime(2026, 9, 5, 9, 0, 0, tzinfo=UTC),
    )


def _proposal_single() -> ProposalDraft:
    """单 Style 单 Variant 最小稿（供删除唯一 Style 等状态机拒绝测试）。"""
    return ProposalDraft(
        ai_run_id="run_1",
        product_type_key="calzas_deportivas",
        adapter_version="1.0.0",
        product_key_candidate="calzas-rojas",
        name_es="Calzas rojas",
        product_fields=(),
        styles=(_style("only_st", "Único", (_variant("only_va", "Rojo / M"),)),),
        unused_media_ids=(),
        generated_at=datetime(2026, 9, 5, 9, 0, 0, tzinfo=UTC),
    )


def _audit() -> AiRunAudit:
    t0, t1 = _times()
    return AiRunAudit(
        run_id="run_1", profile_summary=SUMMARY, status=AiRunAuditStatus.SUCCESS,
        started_at=t0, finished_at=t1,
    )


def review_session(
    *,
    proposal: ProposalDraft | None = None,
    session_id: str = "isn-0001",
    version: int = 3,
    input_text: str | None = f"input {SECRET_MARKER}",
) -> IntakeSession:
    resolved = proposal if proposal is not None else _proposal()
    t0, t1 = _times()
    return IntakeSession(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=_canon({"lang": "es-CL"}).encode("utf-8"),
        status=IntakeSessionStatus.REVIEW,
        version=version,
        proposal=resolved,
        proposal_ai_run_audit=_audit(),
        input_text=input_text,
        created_at=t0,
        updated_at=t1,
    )


def _editor_context(actor: str = "alice") -> ExecutionContext:
    return ExecutionContext(
        actor=actor, source=Source.WEB,
        capabilities=["read", "product.write", "ai.invoke", "pricing.write", "channel.sync"],
        request_id="req-0001",
    )


def _viewer_context() -> ExecutionContext:
    return ExecutionContext(
        actor="bob", source=Source.WEB, capabilities=["read", "channel.sync"],
        request_id="req-0002",
    )


def make_command(
    *,
    action: ReviewAction,
    params: Mapping[str, object] | None = None,
    session: IntakeSession | None = None,
    expected_version: int | None = None,
    context: ExecutionContext | None = None,
) -> ReviewCommand:
    return ReviewCommand(
        session_id=(session.session_id if session is not None else "isn-0001"),
        expected_version=(expected_version if expected_version is not None
                          else (session.version if session is not None else 3)),
        action=action,
        params={} if params is None else params,
        context=context if context is not None else _editor_context(),
    )


# ---------------------------------------------------------------------------
# 内存 IntakeSessionRepository（线性 CAS）
# ---------------------------------------------------------------------------


class _FakeSessions:
    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.get_count = 0
        self.save_count = 0
        self.fail_next_save = False

    def seed(self, session: IntakeSession) -> None:
        self._store[session.session_id] = session

    def create(self, session: IntakeSession) -> None:
        if session.session_id in self._store:
            raise ConflictError("duplicate", details={"reason": "duplicate"})
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.get_count += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if self.fail_next_save:
            self.fail_next_save = False
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        stored = self._store.get(session.session_id)
        if stored is None:
            raise NotFoundError("missing", details={"reason": "missing"})
        if stored.version != expected_version or session.version != expected_version + 1:
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        self.save_count += 1
        self._store[session.session_id] = session

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None

    def current(self, session_id: str) -> IntakeSession | None:
        return self._store.get(session_id)


def _service(repo: _FakeSessions) -> IntakeReviewService:
    return IntakeReviewService(sessions=repo)


def _style_ids(proposal: ProposalDraft) -> list[str]:
    return [s.style_id for s in proposal.styles]


def _variant_ids(proposal: ProposalDraft) -> list[str]:
    return [v.variant_id for s in proposal.styles for v in s.variants]


def _variant_of(proposal: ProposalDraft, variant_id: str) -> Any:
    for s in proposal.styles:
        for v in s.variants:
            if v.variant_id == variant_id:
                return v
    raise AssertionError(f"variant {variant_id} not found")


def _style_of(proposal: ProposalDraft, style_id: str) -> Any:
    for s in proposal.styles:
        if s.style_id == style_id:
            return s
    raise AssertionError(f"style {style_id} not found")


def _controlled(code: str, label_es: str) -> ControlledValue:
    return ControlledValue(code=code, label_es=label_es)


def _ai_color_dimension() -> ProposalDimension:
    """未人工编辑的 AI color 建议（含置信度/依据/警告样例）。"""
    value = _controlled("rojo", "Rojo")
    return ProposalDimension(
        current=value,
        original_ai_value=value,
        confidence=Confidence.MEDIUM,
        evidence=(EvidenceItem("image", "src_dim_rojo", "主图可见红色。"),),
        warning_codes=("w_dim_low_confidence",),
        manually_edited=False,
    )


def _dimension_proposal() -> ProposalDraft:
    """基线 proposal 且 va_1 已带 AI color 建议（size 维度不适用）。"""
    base = _proposal()
    style = base.styles[0]
    variant = style.variants[0]
    new_variant = DraftVariant(
        variant_id=variant.variant_id,
        review_name=variant.review_name,
        color_dimension=_ai_color_dimension(),
        size_dimension=None,
        fields=variant.fields,
        hero_media_ids=variant.hero_media_ids,
        detail_media_ids=variant.detail_media_ids,
    )
    new_style = DraftStyle(
        style_id=style.style_id,
        name_es=style.name_es,
        fields=style.fields,
        variants=(new_variant,) + style.variants[1:],
    )
    return ProposalDraft(
        ai_run_id=base.ai_run_id,
        product_type_key=base.product_type_key,
        adapter_version=base.adapter_version,
        product_key_candidate=base.product_key_candidate,
        name_es=base.name_es,
        initial_hero_version_name=base.initial_hero_version_name,
        product_fields=base.product_fields,
        styles=(new_style,) + base.styles[1:],
        unused_media_ids=base.unused_media_ids,
        warnings=base.warnings,
        errors=base.errors,
        generated_at=base.generated_at,
    )


# ---------------------------------------------------------------------------
# 公开面与构造校验
# ---------------------------------------------------------------------------


def test_action_whitelist_string_tokens_are_stable():
    expected = {
        "edit_field", "edit_product_name", "edit_product_key_candidate",
        "edit_initial_hero_version_name", "create_style", "rename_style",
        "delete_style", "create_variant", "rename_variant", "delete_variant",
        "move_variant", "merge_variants", "split_variant",
        "edit_variant_color", "edit_variant_size",
        "assign_media", "assign_detail_media_batch", "unassign_media", "reorder_media", "reorder_unused_media",
        "switch_product_type", "refresh_validation", "recover_proposal",
        "create_manual_proposal", "auto_repair_fields", "resolve_field",
    }
    assert {member.value for member in ReviewAction} == expected


def test_each_action_has_a_declared_parameter_schema():
    # 白名单覆盖的任务点动作都存在；恢复动作的空参数合同是有意的。
    from commerce_ops.application.intake.workflow_review import _ACTION_SPECS
    for action in ReviewAction:
        assert action in _ACTION_SPECS
    assert _ACTION_SPECS[ReviewAction.RECOVER_PROPOSAL] == {}
    assert _ACTION_SPECS[ReviewAction.CREATE_MANUAL_PROPOSAL]


def test_command_repr_is_redacted():
    cmd = make_command(action=ReviewAction.EDIT_PRODUCT_NAME,
                       params={"name_es": SECRET_MARKER})
    assert SECRET_MARKER not in repr(cmd)
    assert repr(cmd) == "ReviewCommand(<redacted>)"


def test_command_rejects_non_context():
    with pytest.raises(InvalidArgumentError):
        ReviewCommand(session_id="isn-0001", expected_version=3,
                      action=ReviewAction.EDIT_PRODUCT_NAME,
                      params={"name_es": "x"}, context="not-context")  # type: ignore


def test_command_rejects_non_mapping_params():
    with pytest.raises(InvalidArgumentError):
        make_command(action=ReviewAction.EDIT_PRODUCT_NAME, params="nope")  # type: ignore


def test_command_rejects_non_string_param_keys():
    with pytest.raises(InvalidArgumentError):
        make_command(action=ReviewAction.EDIT_PRODUCT_NAME, params={1: "x"})  # type: ignore


def test_command_rejects_unknown_action_token():
    with pytest.raises(InvalidArgumentError) as exc:
        make_command(action="not_a_real_action")  # type: ignore
    assert exc.value.details["reason"] == "unknown_action"


def test_command_rejects_negative_expected_version():
    with pytest.raises(InvalidArgumentError):
        make_command(action=ReviewAction.DELETE_STYLE, params={"style_id": "st_1"},
                     expected_version=-1)


def test_command_rejects_bad_session_token():
    with pytest.raises(InvalidArgumentError):
        ReviewCommand(session_id="has space!", expected_version=3,
                      action=ReviewAction.DELETE_STYLE,
                      params={"style_id": "st_1"}, context=_editor_context())


# ---------------------------------------------------------------------------
# 正向：每类动作一次 CAS 并生效
# ---------------------------------------------------------------------------


def test_edit_field_product_scope_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_FIELD,
        params={"field_key": "marca", "scope": "product",
                "value_json": _canon({"locale": "es-CL", "value": "Adidas"})},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert repo.save_count == 1
    stored = repo.current("isn-0001").proposal
    assert stored.product_fields[0].value_json == _canon({"locale": "es-CL", "value": "Adidas"})
    assert stored.product_fields[0].manually_edited is True


def test_edit_field_style_scope_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    _service(repo).execute(make_command(
        action=ReviewAction.EDIT_FIELD,
        params={"field_key": "s_field_1", "scope": "style", "style_id": "st_1",
                "value_json": _canon({"locale": "es-CL", "value": "acabado"})},
        session=repo.current("isn-0001")))
    style = _style_of(repo.current("isn-0001").proposal, "st_1")
    assert style.fields[0].value_json == _canon({"locale": "es-CL", "value": "acabado"})


def test_edit_field_variant_scope_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    _service(repo).execute(make_command(
        action=ReviewAction.EDIT_FIELD,
        params={"field_key": "v_field_1", "scope": "variant", "variant_id": "va_1",
                "value_json": _canon({"locale": "es-CL", "value": "algodón"})},
        session=repo.current("isn-0001")))
    variant = _variant_of(repo.current("isn-0001").proposal, "va_1")
    assert variant.fields[0].value_json == _canon({"locale": "es-CL", "value": "algodón"})


def test_edit_product_name_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_PRODUCT_NAME,
        params={"name_es": "Calzas rojas premium"}, session=repo.current("isn-0001")))
    assert updated.proposal.name_es == "Calzas rojas premium"


def test_edit_product_key_candidate_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_PRODUCT_KEY_CANDIDATE,
        params={"product_key_candidate": "calzas-rojas-premium"},
        session=repo.current("isn-0001")))
    assert updated.proposal.product_key_candidate == "calzas-rojas-premium"


def test_edit_hero_version_name_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_HERO_VERSION_NAME,
        params={"initial_hero_version_name": "Vista principal v2"},
        session=repo.current("isn-0001")))
    assert updated.proposal.initial_hero_version_name == "Vista principal v2"


def test_create_style_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.CREATE_STYLE,
        params={"style_id": "st_9", "name_es": "Nuevo estilo"},
        session=repo.current("isn-0001")))
    assert "st_9" in _style_ids(updated.proposal)


def test_rename_style_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.RENAME_STYLE,
        params={"style_id": "st_2", "name_es": "Renombrado"},
        session=repo.current("isn-0001")))
    assert _style_of(updated.proposal, "st_2").name_es == "Renombrado"


def test_delete_style_positive_moves_orphan_to_unused():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.DELETE_STYLE, params={"style_id": "st_2"},
        session=repo.current("isn-0001")))
    assert "st_2" not in _style_ids(updated.proposal)
    # 删除的 va_3 媒体 h_4 / d_3 成为孤儿并追加到 unused
    assert "h_4" in updated.proposal.unused_media_ids
    assert "d_3" in updated.proposal.unused_media_ids


def test_create_variant_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.CREATE_VARIANT,
        params={"style_id": "st_1", "variant_id": "va_9", "review_name": "Verde / S"},
        session=repo.current("isn-0001")))
    assert "va_9" in _variant_ids(updated.proposal)


def test_rename_variant_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.RENAME_VARIANT,
        params={"variant_id": "va_2", "review_name": "Rojo / XL"},
        session=repo.current("isn-0001")))
    assert _variant_of(updated.proposal, "va_2").review_name == "Rojo / XL"


def test_delete_variant_positive_moves_orphan():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.DELETE_VARIANT, params={"variant_id": "va_2"},
        session=repo.current("isn-0001")))
    assert "va_2" not in _variant_ids(updated.proposal)
    assert "h_3" in updated.proposal.unused_media_ids


def test_move_variant_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.MOVE_VARIANT,
        params={"variant_id": "va_2", "to_style_id": "st_2"},
        session=repo.current("isn-0001")))
    assert "va_2" in [v.variant_id for v in _style_of(updated.proposal, "st_2").variants]
    assert "va_2" not in [v.variant_id for v in _style_of(updated.proposal, "st_1").variants]


def test_merge_variants_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.MERGE_VARIANTS,
        params={"target_variant_id": "va_1", "source_variant_id": "va_2"},
        session=repo.current("isn-0001")))
    assert "va_1" in _variant_ids(updated.proposal)
    assert "va_2" not in _variant_ids(updated.proposal)
    # 媒体有序并集：va_1 hero(h_1,h_2) + va_2 hero(h_3)
    assert _variant_of(updated.proposal, "va_1").hero_media_ids == ("h_1", "h_2", "h_3")


def test_split_variant_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.SPLIT_VARIANT,
        params={"variant_id": "va_1", "new_variant_id": "va_8",
                "new_review_name": "Rojo / M (extra)", "move_hero_media": ["h_2"]},
        session=repo.current("isn-0001")))
    assert "va_8" in _variant_ids(updated.proposal)
    assert _variant_of(updated.proposal, "va_1").hero_media_ids == ("h_1",)
    assert _variant_of(updated.proposal, "va_8").hero_media_ids == ("h_2",)


def test_assign_media_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.ASSIGN_MEDIA,
        params={"media_id": "u_1", "variant_id": "va_3", "role": "hero"},
        session=repo.current("isn-0001")))
    assert _variant_of(updated.proposal, "va_3").hero_media_ids == ("h_4", "u_1")
    assert "u_1" not in updated.proposal.unused_media_ids


def test_unassign_media_positive_moves_to_unused():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.UNASSIGN_MEDIA,
        params={"media_id": "h_3", "variant_id": "va_2", "role": "hero"},
        session=repo.current("isn-0001")))
    assert "h_3" not in _variant_of(updated.proposal, "va_2").hero_media_ids
    assert "h_3" in updated.proposal.unused_media_ids


def test_reorder_media_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.REORDER_MEDIA,
        params={"media_id": "h_2", "variant_id": "va_1", "role": "hero", "position": 0},
        session=repo.current("isn-0001")))
    assert _variant_of(updated.proposal, "va_1").hero_media_ids == ("h_2", "h_1")


def test_reorder_unused_media_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.REORDER_UNUSED_MEDIA,
        params={"media_id": "u_1", "position": 0}, session=repo.current("isn-0001")))
    assert updated.proposal.unused_media_ids == ("u_1",)


def test_switch_product_type_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.SWITCH_PRODUCT_TYPE,
        params={"product_type_key": "pantalones", "adapter_version": "2.0.0"},
        session=repo.current("isn-0001")))
    assert updated.status is IntakeSessionStatus.NEEDS_REGENERATION
    assert updated.proposal.product_type_key == "pantalones"
    assert updated.proposal.product_fields == ()
    assert updated.proposal.errors == ()


def test_refresh_validation_positive():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.REFRESH_VALIDATION,
        params={"errors": ["e_missing_field"], "warnings": ["w_duplicate"]},
        session=repo.current("isn-0001")))
    assert updated.proposal.errors == ("e_missing_field",)
    assert updated.proposal.warnings == ("w_duplicate",)


def test_needs_regeneration_status_is_editable_positive():
    # NEEDS_REGENERATION 同样可被白名单动作编辑（代表性：rename）
    proposal = _proposal()
    t0, t1 = _times()
    session = IntakeSession(
        session_id="isn-0001", created_by="user-42",
        input_manifest_json=_canon({"lang": "es-CL"}).encode("utf-8"),
        status=IntakeSessionStatus.NEEDS_REGENERATION, version=3,
        proposal=proposal, proposal_ai_run_audit=_audit(),
        created_at=t0, updated_at=t1,
    )
    repo = _FakeSessions(); repo.seed(session)
    updated = _service(repo).execute(make_command(
        action=ReviewAction.RENAME_STYLE,
        params={"style_id": "st_2", "name_es": "Renombrado NR"},
        session=repo.current("isn-0001")))
    assert _style_of(updated.proposal, "st_2").name_es == "Renombrado NR"
    assert repo.save_count == 1


# ---------------------------------------------------------------------------
# fail-closed 反例：参数（未知 / 缺参 / 类型）
# ---------------------------------------------------------------------------


def test_unknown_param_fails_before_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_PRODUCT_NAME,
            params={"name_es": "x", "extra": "boom"},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "unknown_param"
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0


def test_missing_required_param_fails_before_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.CREATE_STYLE, params={"style_id": "st_9"},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "missing_param"
    assert repo.save_count == 0


def test_wrong_type_param_fails_before_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.REORDER_MEDIA,
            params={"media_id": "h_1", "variant_id": "va_1", "role": "hero",
                    "position": "top"},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "invalid_type"
    assert repo.save_count == 0


def test_error_does_not_echo_business_value():
    repo = _FakeSessions(); repo.seed(review_session())
    secret = f"valor-secreto-{SECRET_MARKER}"
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_PRODUCT_NAME,
            params={"name_es": secret, "leak": secret},
            session=repo.current("isn-0001")))
    text = f"{exc.value}{exc.value.details}"
    assert secret not in text


# ---------------------------------------------------------------------------
# 门禁 / 版本 / 会话 / 并发
# ---------------------------------------------------------------------------


def test_viewer_denied_before_session_io_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    gets_before = repo.get_count
    with pytest.raises(PermissionDeniedError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.DELETE_STYLE, params={"style_id": "st_2"},
            session=repo.current("isn-0001"), context=_viewer_context()))
    assert exc.value.details["reason"] == "product_write_required"
    assert repo.get_count == gets_before
    assert repo.save_count == 0
    assert repo.current("isn-0001").version == 3


def test_missing_session_not_found():
    repo = _FakeSessions()
    with pytest.raises(NotFoundError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.DELETE_STYLE, params={"style_id": "st_2"}))
    assert exc.value.details["reason"] == "session_not_found"
    assert repo.save_count == 0


def test_version_mismatch_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(ConflictError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.RENAME_VARIANT,
            params={"variant_id": "va_1", "review_name": "Otro"},
            session=repo.current("isn-0001"), expected_version=2))
    assert exc.value.details["reason"] == "version_mismatch"
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0


def test_concurrent_cas_conflict_propagates_without_overwrite():
    repo = _FakeSessions(); repo.seed(review_session())
    repo.fail_next_save = True
    with pytest.raises(ConflictError):
        _service(repo).execute(make_command(
            action=ReviewAction.RENAME_VARIANT,
            params={"variant_id": "va_1", "review_name": "Otro"},
            session=repo.current("isn-0001")))
    assert repo.current("isn-0001").version == 3
    assert repo.current("isn-0001").proposal is not None


def test_exactly_one_save_per_successful_action():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.RENAME_STYLE,
        params={"style_id": "st_1", "name_es": "Renombrado Único"},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert repo.save_count == 1


def test_batch_detail_media_assigns_all_targets_in_one_cas_and_skips_existing():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.ASSIGN_DETAIL_MEDIA_BATCH,
        params={"media_id": "d_1", "variant_ids": ["va_1", "va_2"]},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert _variant_of(updated.proposal, "va_1").detail_media_ids == ("d_1",)
    assert _variant_of(updated.proposal, "va_2").detail_media_ids == ("d_2", "d_1")
    assert repo.save_count == 1


@pytest.mark.parametrize(
    "params,reason",
    [
        ({"media_id": "d_1", "variant_ids": []}, "empty"),
        ({"media_id": "d_1", "variant_ids": ["va_1", "va_1"]}, "duplicate_variant"),
    ],
)
def test_batch_detail_media_rejects_empty_or_duplicate_targets_without_save(params, reason):
    repo = _FakeSessions(); repo.seed(review_session())
    error = ConflictError if reason == "duplicate_variant" else InvalidArgumentError
    with pytest.raises(error) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.ASSIGN_DETAIL_MEDIA_BATCH,
            params=params,
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == reason
    assert repo.save_count == 0


def test_batch_detail_media_resolves_every_target_before_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(NotFoundError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.ASSIGN_DETAIL_MEDIA_BATCH,
            params={"media_id": "d_1", "variant_ids": ["va_1", "forged"]},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "unknown_variant"
    assert repo.save_count == 0


def test_batch_detail_media_rejects_unknown_media_without_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(NotFoundError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.ASSIGN_DETAIL_MEDIA_BATCH,
            params={"media_id": "forged-media", "variant_ids": ["va_1", "va_2"]},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "unknown_media"
    assert repo.save_count == 0


def test_batch_detail_media_obeys_viewer_and_expected_version_gates():
    repo = _FakeSessions(); repo.seed(review_session())
    command_args = {
        "action": ReviewAction.ASSIGN_DETAIL_MEDIA_BATCH,
        "params": {"media_id": "d_1", "variant_ids": ["va_1"]},
        "session": repo.current("isn-0001"),
    }
    with pytest.raises(PermissionDeniedError):
        _service(repo).execute(make_command(**command_args, context=_viewer_context()))
    with pytest.raises(ConflictError) as exc:
        _service(repo).execute(make_command(**command_args, expected_version=2))
    assert exc.value.details["reason"] == "version_mismatch"
    assert repo.save_count == 0


# ---------------------------------------------------------------------------
# 过渡函数失败（状态机拒绝）零保存
# ---------------------------------------------------------------------------


def test_transition_state_failure_zero_save_last_style():
    repo = _FakeSessions(); repo.seed(review_session(proposal=_proposal_single(), version=5))
    with pytest.raises(InvalidStateError):
        _service(repo).execute(make_command(
            action=ReviewAction.DELETE_STYLE, params={"style_id": "only_st"},
            session=repo.current("isn-0001")))
    assert repo.current("isn-0001").version == 5
    assert repo.save_count == 0


def test_transition_not_found_failure_zero_save_unknown_field():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(NotFoundError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_FIELD,
            params={"field_key": "no_such", "scope": "product",
                    "value_json": _canon({"v": 1})},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "field_not_found"
    assert repo.save_count == 0


def test_transition_conflict_failure_zero_save_duplicate_media():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(ConflictError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.ASSIGN_MEDIA,
            params={"media_id": "h_1", "variant_id": "va_1", "role": "hero"},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "duplicate_role_media"
    assert repo.save_count == 0


def test_transition_same_product_type_failure_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.SWITCH_PRODUCT_TYPE,
            params={"product_type_key": "calzas_deportivas", "adapter_version": "1.0.0"},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "same_product_type"
    assert repo.save_count == 0


def test_review_transition_is_the_unique_backing_state_machine():
    # 抽查：白名单过渡映射指向 review 包内公开函数（同一对象）。
    from commerce_ops.application.intake.workflow_review import _TRANSITIONS
    assert _TRANSITIONS[ReviewAction.SWITCH_PRODUCT_TYPE] is review_mod.switch_product_type
    assert _TRANSITIONS[ReviewAction.EDIT_FIELD] is review_mod.edit_field
    assert _TRANSITIONS[ReviewAction.MERGE_VARIANTS] is review_mod.merge_variants
    assert _TRANSITIONS[ReviewAction.EDIT_VARIANT_COLOR] is review_mod.edit_variant_color
    assert _TRANSITIONS[ReviewAction.EDIT_VARIANT_SIZE] is review_mod.edit_variant_size


# ---------------------------------------------------------------------------
# Variant color/size 维度人工编辑（Codex follow-up #3；正向 + fail-closed）
# ---------------------------------------------------------------------------


def test_edit_variant_color_sets_dimension_from_not_applicable():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_VARIANT_COLOR,
        params={"variant_id": "va_2", "current": {"code": "rojo", "label_es": "Rojo"}},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert repo.save_count == 1
    dim = _variant_of(updated.proposal, "va_2").color_dimension
    assert dim is not None
    assert dim.current == _controlled("rojo", "Rojo")
    assert dim.original_ai_value is None  # 从“不适用”人工设置：无 AI 原建议
    assert dim.confidence is None
    assert dim.manually_edited is True


def test_edit_variant_size_sets_dimension_from_not_applicable():
    repo = _FakeSessions(); repo.seed(review_session())
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_VARIANT_SIZE,
        params={"variant_id": "va_2", "current": {"code": "m", "label_es": "M"}},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert repo.save_count == 1
    dim = _variant_of(updated.proposal, "va_2").size_dimension
    assert dim is not None
    assert dim.current == _controlled("m", "M")
    assert dim.original_ai_value is None
    assert dim.manually_edited is True


def test_edit_variant_color_keeps_ai_original_and_audit_fields():
    """人工改 current 后保留 AI 原建议 / 置信度 / 依据 / 警告 / manual 标记。"""
    repo = _FakeSessions(); repo.seed(review_session(proposal=_dimension_proposal()))
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_VARIANT_COLOR,
        params={"variant_id": "va_1", "current": {"code": "azul", "label_es": "Azul"}},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert repo.save_count == 1
    dim = _variant_of(updated.proposal, "va_1").color_dimension
    assert dim.current == _controlled("azul", "Azul")
    assert dim.original_ai_value == _controlled("rojo", "Rojo")  # AI 原建议保留
    assert dim.confidence is Confidence.MEDIUM
    assert dim.evidence == (EvidenceItem("image", "src_dim_rojo", "主图可见红色。"),)
    assert dim.warning_codes == ("w_dim_low_confidence",)
    assert dim.manually_edited is True


def test_edit_variant_color_clear_to_not_applicable_keeps_ai_original():
    repo = _FakeSessions(); repo.seed(review_session(proposal=_dimension_proposal()))
    updated = _service(repo).execute(make_command(
        action=ReviewAction.EDIT_VARIANT_COLOR,
        params={"variant_id": "va_1", "current": None},
        session=repo.current("isn-0001")))
    assert updated.version == 4
    assert repo.save_count == 1
    dim = _variant_of(updated.proposal, "va_1").color_dimension
    assert dim.current is None  # 清空为不适用
    assert dim.original_ai_value == _controlled("rojo", "Rojo")
    assert dim.manually_edited is True


def test_edit_variant_dimension_duplicate_value_rejected_zero_save():
    repo = _FakeSessions(); repo.seed(review_session(proposal=_dimension_proposal()))
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_COLOR,
            params={"variant_id": "va_1", "current": {"code": "rojo", "label_es": "Rojo"}},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "dimension_unchanged"
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0


def test_edit_variant_dimension_clear_when_already_not_applicable_rejected_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_COLOR,
            params={"variant_id": "va_2", "current": None},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "dimension_unchanged"
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0


def test_edit_variant_dimension_unknown_variant_rejected_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(NotFoundError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_SIZE,
            params={"variant_id": "va_missing", "current": {"code": "m", "label_es": "M"}},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "unknown_variant"
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0


def test_edit_variant_dimension_viewer_denied_before_session_io_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    gets_before = repo.get_count
    with pytest.raises(PermissionDeniedError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_COLOR,
            params={"variant_id": "va_1", "current": {"code": "rojo", "label_es": "Rojo"}},
            session=repo.current("isn-0001"), context=_viewer_context()))
    assert exc.value.details["reason"] == "product_write_required"
    assert repo.get_count == gets_before
    assert repo.save_count == 0
    assert repo.current("isn-0001").version == 3


def test_edit_variant_dimension_version_mismatch_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(ConflictError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_SIZE,
            params={"variant_id": "va_1", "current": {"code": "m", "label_es": "M"}},
            session=repo.current("isn-0001"), expected_version=2))
    assert exc.value.details["reason"] == "version_mismatch"
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0


@pytest.mark.parametrize("current", [
    {"code": "rojo", "label_es": "Rojo", "extra": "boom"},  # 额外键
    {"code": "rojo"},                                        # 缺 label_es
    {"label_es": "Rojo"},                                    # 缺 code
    "rojo",                                                  # 非对象（字符串）
    ["rojo"],                                                # 非对象（列表）
    42,                                                      # 非对象（数字）
    True,                                                    # 非对象（布尔）
    {"code": 7, "label_es": "Rojo"},                         # code 类型错误
    {"code": "ROJO rojo", "label_es": "Rojo"},               # 非法 code token（空白）
    {"code": "rojo", "label_es": "   "},                     # 空 label_es
    {"code": "rojo", "label_es": "x" * 3000},                # label_es 过长
])
def test_edit_variant_color_rejects_bad_current_shapes_zero_save(current):
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_COLOR,
            params={"variant_id": "va_2", "current": current},
            session=repo.current("isn-0001")))
    details = exc.value.details
    assert details["reason"] in {
        "unknown_param", "missing_param", "invalid_type", "invalid_token", "empty", "too_long",
    }
    assert repo.current("isn-0001").version == 3
    assert repo.save_count == 0
    text = f"{exc.value}{details}"
    assert "boom" not in text and "ROJO rojo" not in text


def test_edit_variant_dimension_missing_required_keys_fail_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    for params in (
        {},  # 缺 variant_id + current
        {"variant_id": "va_1"},  # 缺 current
        {"current": {"code": "rojo", "label_es": "Rojo"}},  # 缺 variant_id
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            _service(repo).execute(make_command(
                action=ReviewAction.EDIT_VARIANT_COLOR, params=params,
                session=repo.current("isn-0001")))
        assert exc.value.details["reason"] == "missing_param"
        assert repo.save_count == 0
    assert repo.current("isn-0001").version == 3


def test_edit_variant_dimension_wrong_variant_id_type_fail_zero_save():
    repo = _FakeSessions(); repo.seed(review_session())
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_COLOR,
            params={"variant_id": 42, "current": {"code": "rojo", "label_es": "Rojo"}},
            session=repo.current("isn-0001")))
    assert exc.value.details["reason"] == "invalid_type"
    assert repo.save_count == 0


def test_edit_variant_dimension_error_does_not_echo_value():
    repo = _FakeSessions(); repo.seed(review_session())
    secret = f"valor-dim-secreto-{SECRET_MARKER}"
    with pytest.raises(InvalidArgumentError) as exc:
        _service(repo).execute(make_command(
            action=ReviewAction.EDIT_VARIANT_COLOR,
            params={"variant_id": "va_1", "current": {"code": "rojo", "label_es": secret, "leak": secret}},
            session=repo.current("isn-0001")))
    text = f"{exc.value}{exc.value.details}"
    assert secret not in text
    assert repo.save_count == 0


def test_edit_variant_size_dimension_spec_uses_exactly_two_params():
    # 维度动作只接受 variant_id + current：其余键（含 evidence/confidence/scope 等）一律拒绝。
    repo = _FakeSessions(); repo.seed(review_session())
    for extra in (
        {"evidence": [], "confidence": "high"},
        {"scope": "variant"},
        {"original_ai_value": {"code": "m", "label_es": "M"}},
    ):
        params = {"variant_id": "va_1", "current": {"code": "m", "label_es": "M"}}
        params.update(extra)
        with pytest.raises(InvalidArgumentError) as exc:
            _service(repo).execute(make_command(
                action=ReviewAction.EDIT_VARIANT_SIZE, params=params,
                session=repo.current("isn-0001")))
        assert exc.value.details["reason"] == "unknown_param"
        assert repo.save_count == 0
