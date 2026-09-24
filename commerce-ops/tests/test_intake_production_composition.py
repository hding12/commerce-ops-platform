"""S7-01e2 Intake 生产组合集成测试（真实 bootstrap.Runtime 组合面）。

范围与边界：

- 从**显式临时 data/secrets 根**经 ``bootstrap.initialize_runtime`` /
  ``open_runtime`` 打开真实 Runtime；用 ``cli.intake_composition.
  build_intake_api_services`` 构造九字段全真实 ``IntakeApiServices``（真实
  SQLite Session Repository / IntakeUploadAdapter / IntakeAiInputAdapter /
  OpenAICompatibleProvider + 统一 FileCredentialResolver / 真实 Review /
  Validation / Submission / Apply 服务与 product-core ProductTypeRegistry）；
  **不引用 tests/support fixture、不使用内存仓库、不访问真实网络/凭证/媒体**。
- 覆盖：构造零副作用 + 九字段 Protocol；受控生成配置 fail-closed（remote 非
  HTTPS / 缺注册类型 / 空配置）；manifest strict 读取与提交准备确定性/幂等/漂移
  反例；服务级生成成功与失败（失败不重试、保留旧 Proposal、回到可审核状态）；
  维护只读阻断 Apply；写启用后经真实 Web（TestClient + 默认
  InProcessAiBackgroundScheduler）创建上传→AI 生成（fake transport）→人工
  校验→Apply→刷新后持久化与同请求幂等重放，以及重新打开 Runtime 后 APPLIED
  重放不产生新行。
- AI transport 为测试注入 fake（不联网）；合成凭证只写入临时 secrets 根。

测试例外声明：仅使用 ``tmp_path`` 下的临时 data/secrets 根、合成图片（Pillow
内存生成）与假凭证；未读取/修改任何真实敏感或运行态路径。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.product_types import (
    CopyRules,
    DimensionPolicy,
    DimensionUsage,
    EnumConstraint,
    EnumOptionDefinition,
    FieldDefinition,
    FieldType,
    MediaRequirements,
    ProductTypeDefinition,
    ProductTypeRegistry,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)
from core.v2 import DEFAULT_KEY
from core.v2.enums import DimensionKey, FieldScope
from core.v2.fields import FormalText

from commerce_ops.application.contracts import ExecutionContext, Role, Source
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.intake import IntakeSessionStatus
from commerce_ops.application.intake.compile import compile_intake_apply
from commerce_ops.application.intake.workflow_generation import (
    StartGenerationCommand,
)
from commerce_ops.application.system.contracts import SystemRuntimeMode
from commerce_ops.application.system.write_gate import (
    MaintenanceWriteGate,
    WriteEnablePreconditions,
)
from commerce_ops.cli.bootstrap import (
    initialize_runtime,
    open_runtime,
)
from commerce_ops.cli.intake_composition import build_intake_api_services
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.credentials import CredentialStore
from commerce_ops.infrastructure.credentials.model import AICredential
from commerce_ops.infrastructure.intake import (
    ConfiguredIntakeGenerationResolver,
    IntakeGenerationSettings,
    IntakeProposalValidationAdapter,
    IntakeSubmissionPreparationAdapter,
    intake_manifest_media,
)
from commerce_ops.infrastructure.intake.production_ports import (
    PENDING_PRODUCT_TYPE_KEY,
    REASON_FEATURE_CODE_UNSAFE,
    REASON_NAMED_STYLES_UNCONFIRMED,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteIntakeSessionRepository,
)
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.api.intake import (
    IntakeApiServices,
    derive_intake_token,
)

UTC = timezone.utc
NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=UTC)

# CSRF / Host 测试常量（全部为合成值）。
SECRET = "s7-01e2-intake-composition-secret-0123456789abcdef"
TRUSTED = {"testclient", "127.0.0.1", "::1"}
ALLOWED = {"testserver"}
HOST = "testserver"

PT_KEY = "calzas_deportivas"
ADAPTER_VERSION = "1.0.0"
REMOTE_BASE_URL = "https://models.example.invalid/v1"
MODEL = "proposal-model-e2e"
CREDENTIAL_REF = "ai-e2e-key"


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _es(text: str) -> FormalText:
    return FormalText(text)


# ---------------------------------------------------------------------------
# Product Type Definition（合成 calzas；与既有集成测试同形）
# ---------------------------------------------------------------------------


def _pol(scope: FieldScope, required: bool) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset())


def _field(key: str, field_type: FieldType, constraints: object, *,
           label_es: str, label_zh: str) -> FieldDefinition:
    return FieldDefinition(
        field_key=key, field_type=field_type, constraints=constraints,
        label_es=_es(label_es), label_zh=label_zh, explanation_zh="说明",
        scope_policies=(_pol(FieldScope.PRODUCT, True),)
        if key == "marca" else (_pol(FieldScope.VARIANT, True),))


def calzas_definition() -> ProductTypeDefinition:
    fields = (
        _field("marca", FieldType.TEXT, TextConstraint(max_length=120),
               label_es="Marca", label_zh="品牌"),
        _field(
            "nivel_compresion", FieldType.ENUM,
            EnumConstraint(options=(
                EnumOptionDefinition(code="baja", label_es=_es("Baja")),
                EnumOptionDefinition(code="media", label_es=_es("Media")),
                EnumOptionDefinition(code="alta", label_es=_es("Alta")),
            )),
            label_es="Nivel de compresión", label_zh="压缩等级"),
    )
    return ProductTypeDefinition(
        product_type_key=PT_KEY,
        sku_category_code="CZD",
        name_es="Calzas deportivas",
        name_zh="运动紧身裤",
        adapter_version=ADAPTER_VERSION,
        fields=fields,
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",)),
        media_requirements=MediaRequirements(),
    )


def build_registry() -> ProductTypeRegistry:
    return ProductTypeRegistry((calzas_definition(),))


def build_settings(
    *,
    capabilities: tuple[str, ...] = ("text", "vision"),
    base_url: str = REMOTE_BASE_URL,
    model: str = MODEL,
    credential_ref: str | None = CREDENTIAL_REF,
    adapter_versions: dict[str, str] | None = None,
    prompt: str = "Eres un asistente de alta de productos. Devuelve el "
                  "Proposal JSON conforme al esquema.\n",
) -> IntakeGenerationSettings:
    return IntakeGenerationSettings(
        profile_key="intake_proposal_e2e",
        provider_kind="openai_compatible",
        base_url=base_url,
        model=model,
        capabilities=capabilities,
        credential_ref=credential_ref,
        prompt=prompt,
        adapter_versions=adapter_versions or {PT_KEY: ADAPTER_VERSION},
    )


# ---------------------------------------------------------------------------
# 合成图片 / fake AI transport
# ---------------------------------------------------------------------------


def _png(size=(1000, 1200), color=(200, 30, 30)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class FakeTransport:
    """fake OpenAI-compatible transport（记录请求；可脚本化失败；不联网）。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.fail_with: Exception | None = None
        self.status: int | None = None
        self.proposal_doc: dict[str, object] | None = None

    def post_json(
        self, url: str, headers: dict[str, str], payload_bytes: bytes,
        timeout_seconds: float,
    ) -> object:
        from commerce_ops.infrastructure.ai import TransportResponse

        self.calls.append({
            "url": url,
            "headers": dict(headers),
            "payload_bytes": payload_bytes,
            "timeout_seconds": timeout_seconds,
        })
        if self.fail_with is not None:
            raise self.fail_with
        if self.status is not None:
            return TransportResponse(status=self.status, body=b"{}")
        if self.proposal_doc is None:
            raise AssertionError("fake transport requires a proposal_doc")
        body = _canon({
            "choices": [{"message": {"content": json.dumps(
                self.proposal_doc, ensure_ascii=False)}}],
        }).encode("utf-8")
        return TransportResponse(status=200, body=body)


def _context_media(payload: dict[str, object]) -> list[dict[str, object]]:
    """从 Provider 请求体解析 Structured context 的 media 清单（fake 用）。"""
    messages = payload["messages"]
    assert isinstance(messages, list) and messages
    user_content = messages[-1]["content"]
    if isinstance(user_content, str):
        user_text = user_content
    elif isinstance(user_content, list):
        texts = [part["text"] for part in user_content
                 if isinstance(part, dict) and part.get("type") == "text"
                 and isinstance(part.get("text"), str)]
        assert texts
        # Vision requests now place an opaque media label immediately before
        # every image, so the structured context is the text part containing
        # its marker rather than necessarily the last text part.
        user_text = next(
            (text for text in texts if "\n\nStructured context:\n" in text),
            texts[0],
        )
    else:
        raise AssertionError("unexpected user content shape")
    marker = "\n\nStructured context:\n"
    index = user_text.find(marker)
    assert index >= 0, "expected structured context in the user message"
    parsed = json.loads(user_text[index + len(marker):])
    assert isinstance(parsed, dict)
    media = parsed.get("media", [])
    assert isinstance(media, list)
    return media  # type: ignore[return-value]


def build_proposal_doc(media: list[dict[str, object]]) -> dict[str, object]:
    """按受控上下文媒体派生脚本化 Proposal（hero/detail 绑定真实 media_id）。"""
    assert media, "the e2e ai flow requires uploaded media"
    hero = media[0]["media_id"]
    detail = media[1]["media_id"] if len(media) > 1 else None
    assert isinstance(hero, str)
    assert detail is None or isinstance(detail, str)
    return {
        "name_es": "Calzas rojas",
        "product_key_candidate": "calzas-rojas",
        "initial_hero_version_name": "Portada_inicial",
        "product_fields": [{
            "field_key": "marca",
            "value": {"state": "value",
                      "value": {"locale": "es-CL", "value": "Nike"}},
            "label_zh": "品牌",
            "explanation_zh": "来源描述。",
            "confidence": "high",
            "evidence": [],
            "warning_codes": [],
        }],
        "styles": [{
            "style_id": "st_1",
            "name_es": "Único",
            "fields": [],
            "variants": [{
                "variant_id": "va_1",
                "review_name": "Rojo / M",
                "color": {"code": "rojo", "label_es": "Rojo"},
                "size": {"code": "m", "label_es": "M"},
                "fields": [{
                    "field_key": "nivel_compresion",
                    "value": {"state": "value",
                              "value": {"kind": "enum", "code": "media",
                                        "label_es": {"locale": "es-CL",
                                                     "value": "Media"}}},
                    "label_zh": "压缩等级",
                    "explanation_zh": "来源描述。",
                    "confidence": "high",
                    "evidence": [],
                    "warning_codes": [],
                }],
                "hero_media_ids": [hero],
                "detail_media_ids": [] if detail is None else [detail],
            }],
        }],
        "unused_media_ids": [],
    }


# ---------------------------------------------------------------------------
# 临时数据根 / 真实 Runtime 栈
# ---------------------------------------------------------------------------


def _enable_writes(runtime: object, *, event_id: str = "evt-e2e-0001") -> None:
    gate: MaintenanceWriteGate = runtime.maintenance_gate  # type: ignore[attr-defined]
    admin = ExecutionContext(
        actor="admin", source=Source.CLI,
        capabilities=["read", "product.write", "pricing.write", "ai.invoke",
                      "channel.sync", "channel.publish", "admin"],
        request_id="req-admin-0001",
    )
    gate.enable_writes(
        admin,
        reason="integration test enables writes",
        event_id=event_id,
        occurred_at=NOW,
        preconditions=WriteEnablePreconditions(
            migration_complete=True,
            migration_report_sha256="ab" * 32,
            schema_current=True,
            data_root_verified=True,
            write_lock_verified=True,
        ),
    )


@pytest.fixture(autouse=True)
def isolated_service_group(monkeypatch):
    """假凭证使用当前用户私有矩阵，与宿主机是否部署平台无关。

    服务组解析器专项测试在测试内覆盖此 fixture，仍验证生产矩阵。
    """
    import grp

    original = grp.getgrnam

    def lookup(name):
        if name == "commerce-ops":
            raise KeyError(name)
        return original(name)

    monkeypatch.setattr(grp, "getgrnam", lookup)


def seed_fake_credential(secrets_root: str, *, ref: str = CREDENTIAL_REF) -> None:
    """在临时 secrets 根写入合成 AI 凭证（测试例外；不触真实 secrets）。"""
    import os

    os.chmod(secrets_root, 0o700)  # CredentialStore 要求私有目录
    store = CredentialStore(secrets_root)
    store.initialize()
    store.put(ref, AICredential(api_key="e2e-fake-ai-key-0123456789"))


class Stack:
    """一次测试的临时 Runtime + 组合 bundle（同一数据/secret 根）。"""

    def __init__(self, tmp_path: Path, *, enable_writes: bool = True) -> None:
        self.config = RuntimeConfig(
            data_root=str(tmp_path / "data-root"),
            secrets_root=str(tmp_path / "secrets-root"),
        )
        Path(self.config.secrets_root).mkdir(exist_ok=True)
        seed_fake_credential(self.config.secrets_root)
        initialize_runtime(self.config)
        self.registry = build_registry()
        self.transport = FakeTransport()
        self.open(enable_writes=enable_writes)

    def open(self, *, enable_writes: bool = True) -> None:
        self.runtime = open_runtime(self.config)
        if enable_writes:
            _enable_writes(self.runtime)

    def build(self) -> IntakeApiServices:
        settings = build_settings()
        return build_intake_api_services(
            self.runtime,
            product_types=self.registry,
            generation_settings=settings,
            transport=self.transport,
        )


# ---------------------------------------------------------------------------
# 数据库只读断言助手
# ---------------------------------------------------------------------------


def _rows(db: SQLiteDatabase, sql: str,
          params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _count(db: SQLiteDatabase, table: str) -> int:
    return len(_rows(db, f"SELECT 1 FROM {table}"))


def _session(db: SQLiteDatabase, session_id: str):
    return SQLiteIntakeSessionRepository(SQLiteDatabase(db.path)).get(session_id)


def assert_single_durable_apply(db: SQLiteDatabase) -> None:
    """唯一持久 Product Apply：journal completed + 1 revision + 1 sku allocation
    + 1 assignment + 1 初始 Hero 版本 + 1 绑定；无 pending。"""
    rows = _rows(
        db, "SELECT status FROM mutation_journal WHERE status='completed'")
    assert len(rows) == 1
    assert _count(db, "product_revisions") == 1
    assert _count(db, "sku_product_allocations") == 1
    assert _count(db, "sku_assignments") == 1
    assert _count(db, "mutation_intents") == 1
    assert _count(db, "product_apply_intents") == 1
    assert _count(db, "product_initial_hero_intents") == 1
    assert _count(db, "hero_versions") == 1
    assert _count(db, "hero_version_bindings") == 1
    assert _rows(db, "SELECT 1 FROM mutation_journal WHERE status='pending'") == []


# ---------------------------------------------------------------------------
# 1. 受控生成配置 fail-closed 与 Resolver 语义
# ---------------------------------------------------------------------------


def test_generation_settings_and_resolver_fail_closed() -> None:
    # 缺 adapter_versions → 拒绝
    with pytest.raises(ConfigurationError):
        IntakeGenerationSettings(
            profile_key="p1", provider_kind="openai_compatible",
            base_url=REMOTE_BASE_URL, model=MODEL, prompt="prompt",
            adapter_versions={},
        )
    # remote HTTP（非 HTTPS）→ 拒绝（构造即校验，无缺省 key/model/prompt）
    with pytest.raises(ConfigurationError):
        IntakeGenerationSettings(
            profile_key="p1", provider_kind="openai_compatible",
            base_url="http://models.example.invalid/v1", model=MODEL,
            prompt="prompt", adapter_versions={PT_KEY: ADAPTER_VERSION},
        )
    # 空 prompt / 非法 model / 非法 credential_ref → 拒绝
    with pytest.raises(ConfigurationError):
        IntakeGenerationSettings(
            profile_key="p1", provider_kind="openai_compatible",
            base_url=REMOTE_BASE_URL, model=MODEL, prompt="   ",
            adapter_versions={PT_KEY: ADAPTER_VERSION},
        )
    with pytest.raises(ConfigurationError):
        IntakeGenerationSettings(
            profile_key="p1", provider_kind="openai_compatible",
            base_url=REMOTE_BASE_URL, model="", prompt="prompt",
            adapter_versions={PT_KEY: ADAPTER_VERSION},
        )
    with pytest.raises(ConfigurationError):
        IntakeGenerationSettings(
            profile_key="p1", provider_kind="openai_compatible",
            base_url=REMOTE_BASE_URL, model=MODEL, prompt="prompt",
            credential_ref="bad ref",
            adapter_versions={PT_KEY: ADAPTER_VERSION},
        )
    # capabilities 不含 text / 保留 parameters 键 → 拒绝
    with pytest.raises(ConfigurationError):
        build_settings(capabilities=("vision",))
    with pytest.raises(ConfigurationError):
        IntakeGenerationSettings(
            profile_key="p1", provider_kind="openai_compatible",
            base_url=REMOTE_BASE_URL, model=MODEL, prompt="prompt",
            parameters={"model": "x"},
            adapter_versions={PT_KEY: ADAPTER_VERSION},
        )
    # 合法配置可解析
    settings = build_settings()
    assert settings.profile.provider_kind.value == "openai_compatible"
    assert settings.profile.supports_vision is True
    assert settings.adapter_rows == ((PT_KEY, ADAPTER_VERSION),)

    # Resolver：未配置 product type / 无 vision 但有媒体 → fail-closed
    resolver = ConfiguredIntakeGenerationResolver(settings)
    with pytest.raises(ConfigurationError):
        resolver.resolve(product_type_key="otro_tipo", has_media=False)
    # 未在受控配置行中的通用入口也 fail-closed（无 pending 回退；生产目录会把
    # 通用兼容定义注册进 adapter_versions 并精确解析，见下方专用测试）
    with pytest.raises(ConfigurationError):
        resolver.resolve(product_type_key=PENDING_PRODUCT_TYPE_KEY,
                         has_media=False)
    text_only = build_settings(capabilities=("text",))
    resolver_text = ConfiguredIntakeGenerationResolver(text_only)
    with pytest.raises(ConfigurationError):
        resolver_text.resolve(product_type_key=PT_KEY, has_media=True)
    # 同一 vision 能力门禁对通用 token 也生效（在 resolve 前先判未配置）
    with pytest.raises(ConfigurationError):
        resolver_text.resolve(product_type_key=PENDING_PRODUCT_TYPE_KEY,
                              has_media=True)
    config = resolver.resolve(product_type_key=PT_KEY, has_media=False)
    assert config.adapter_version == ADAPTER_VERSION
    assert config.profile.profile_key == settings.profile.profile_key


# ---------------------------------------------------------------------------
# 2. manifest strict 读取与提交准备（确定性/幂等/漂移反例）
# ---------------------------------------------------------------------------


def _manifest_bytes(*, media: list[dict[str, object]]) -> bytes:
    from product_ingest.contracts import MANIFEST_KIND, MANIFEST_SCHEMA_VERSION

    doc = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "manifest_kind": MANIFEST_KIND,
        "media": media,
        "exact_duplicates": [],
        "near_duplicates": [],
    }
    return _canon(doc).encode("utf-8")


def _media_entry(index: int, media_id: str, *, mime: str = "image/png",
                 sha: str | None = None,
                 original: str = "foto.png") -> dict[str, object]:
    digest = sha or _sha(b"blob-" + media_id.encode("utf-8"))
    return {
        "index": index,
        "media_id": media_id,
        "original_path": f"{index:02d}-{original}",
        "staging_relative_path": f"media/{media_id}.png",
        "detected_mime": mime,
        "width": 1000,
        "height": 1200,
        "raw_sha256": "a" * 64,
        "normalized_sha256": digest,
    }


def test_manifest_media_strict_reads_and_rejects_drift() -> None:
    from commerce_ops.application.intake import IntakeSession

    entry = _media_entry(0, "m_aaa")
    session = IntakeSession(
        session_id="isn-1", created_by="bob",
        input_manifest_json=_manifest_bytes(media=[entry]),
        status=IntakeSessionStatus.DRAFT, version=0,
        created_at=NOW, updated_at=NOW,
    )
    records = intake_manifest_media(session)
    assert len(records) == 1
    record = records[0]
    assert record.media_id == "m_aaa"
    assert record.filename == "foto.png"      # 序号前缀已剥离
    assert record.mime_type == "image/png"
    assert record.width == 1000 and record.height == 1200
    assert re.fullmatch(r"[0-9a-f]{64}", record.sha256)

    # 漂移反例：未知顶层键 / 重复键 / 未知 media 键 / 非法 MIME / 非法哈希
    def corrupt(mutator):
        doc = {
            "schema_version": 1, "manifest_kind": "intake",
            "media": [dict(entry)], "exact_duplicates": [],
            "near_duplicates": [],
        }
        mutator(doc)
        return doc

    bad_docs = [
        corrupt(lambda d: d.update(extra_key=1)),
        corrupt(lambda d: d["media"][0].update(detected_mime="text/plain")),
        corrupt(lambda d: d["media"][0].update(normalized_sha256="xyz")),
        corrupt(lambda d: d["media"][0].update(width=0)),
        corrupt(lambda d: d["media"].append(dict(d["media"][0]))),
    ]
    for doc in bad_docs:
        bad = IntakeSession(
            session_id="isn-2", created_by="bob",
            input_manifest_json=_canon(doc).encode("utf-8"),
            status=IntakeSessionStatus.DRAFT, version=0,
            created_at=NOW, updated_at=NOW,
        )
        with pytest.raises(InvalidStateError):
            intake_manifest_media(bad)
    # duplicate key（strict JSON 层）
    dup = _canon({
        "schema_version": 1, "schema_version": 1, "manifest_kind": "intake",
        "media": [], "exact_duplicates": [], "near_duplicates": [],
    })
    dup_session = IntakeSession(
        session_id="isn-3", created_by="bob", input_manifest_json=dup.encode("utf-8"),
        status=IntakeSessionStatus.DRAFT, version=0,
        created_at=NOW, updated_at=NOW,
    )
    with pytest.raises(InvalidStateError):
        intake_manifest_media(dup_session)


def _profile_summary() -> str:
    """冻结 Profile 摘要（与 PROFILE_SUMMARY_KEYS 白名单一致；合成值）。"""
    return _canon({
        "profile_key": "intake_proposal_e2e",
        "task_type": "intake_proposal",
        "provider_kind": "openai_compatible",
        "base_url": REMOTE_BASE_URL,
        "model": MODEL,
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    })


def _review_session_state(
    session_id: str,
    manifest: bytes,
    proposal: object = None,
) -> object:
    """经 review 状态机（纯函数）构造带匹配 SUCCESS 审计的 REVIEW Session。"""
    from commerce_ops.application.intake import (
        IntakeSession,
        IntakeSessionStatus,
    )
    from commerce_ops.application.intake.review import (
        finish_ai_run_success,
        start_ai_run,
    )

    draft = IntakeSession(
        session_id=session_id, created_by="bob",
        input_manifest_json=manifest,
        status=IntakeSessionStatus.DRAFT, version=0,
        created_at=NOW, updated_at=NOW,
    )
    resolved = proposal if proposal is not None else _review_proposal()
    started = NOW + timedelta(minutes=1)
    finished = NOW + timedelta(minutes=2)
    running = start_ai_run(draft, run_id=resolved.ai_run_id,
                           profile_summary=_profile_summary(), at=started)
    return finish_ai_run_success(
        running, run_id=resolved.ai_run_id, proposal=resolved,
        raw_text="synthetic proposal text",
        finished_at=finished, at=finished)


def _review_proposal(*, color_code: str = "rojo", size_code: str = "m",
                     hero: tuple[str, ...] = ("m_aaa",),
                     detail: tuple[str, ...] = ("m_bbb",),
                     style_count: int = 1,
                     variants_per_style: int = 1,
                     empty_dimensions: bool = False,
                     product_type_key: str = PT_KEY,
                     adapter_version: str = ADAPTER_VERSION):
    from commerce_ops.application.intake import (
        Confidence,
        ControlledValue,
        DraftStyle,
        DraftVariant,
        ProposalDimension,
        ProposalDraft,
        ProposalField,
    )

    def pfield(key: str, doc: object) -> ProposalField:
        text = _canon(doc)
        return ProposalField(
            field_key=key, value_json=text, original_ai_value_json=text,
            label_zh="字段", explanation_zh="说明", confidence=Confidence.HIGH,
            evidence=(), manually_edited=False)

    def variant_for(style_index: int, variant_index: int) -> DraftVariant:
        variant_id = (
            ("va_1" if style_index == 0 else "va_2")
            if variants_per_style == 1
            else f"va_{variant_index + 1}"
        )
        return DraftVariant(
            variant_id=variant_id,
            review_name=(f"Patrón {variant_index + 1}"
                         if empty_dimensions else "Rojo / M"),
            color_dimension=None if empty_dimensions else ProposalDimension(
                current=ControlledValue(code=color_code, label_es="Rojo"),
                original_ai_value=ControlledValue(code=color_code,
                                                  label_es="Rojo"),
                confidence=Confidence.HIGH),
            size_dimension=None if empty_dimensions else ProposalDimension(
                current=ControlledValue(code=size_code, label_es="M"),
                original_ai_value=ControlledValue(code=size_code,
                                                  label_es="M"),
                confidence=Confidence.HIGH),
            fields=(pfield("nivel_compresion", {
                "state": "value",
                "value": {"kind": "enum", "code": "media",
                          "label_es": {"locale": "es-CL",
                                        "value": "Media"}}}),),
            hero_media_ids=hero, detail_media_ids=detail)

    styles = tuple(
        DraftStyle(style_id=f"st_{index}", name_es="Único",
                   variants=tuple(
                       variant_for(index, variant_index)
                       for variant_index in range(variants_per_style)
                   ))
        for index in range(style_count)
    )
    return ProposalDraft(
        ai_run_id="run_1", product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_key_candidate="calzas-rojas", name_es="Calzas rojas",
        initial_hero_version_name="Portada_inicial",
        product_fields=(pfield("marca", {
            "state": "value",
            "value": {"locale": "es-CL", "value": "Nike"}}),),
        styles=styles, unused_media_ids=(), generated_at=NOW + timedelta(minutes=2),
    )


def test_submission_preparation_is_deterministic_idempotent_and_fail_closed() -> None:
    manifest = _manifest_bytes(
        media=[_media_entry(0, "m_aaa", original="roja.png"),
               _media_entry(1, "m_bbb", original="detalle.png")])
    session = _review_session_state("isn-prep-0001", manifest)
    adapter = IntakeSubmissionPreparationAdapter()
    first = adapter.prepare(session=session, idempotency_key="ik-e2e-0001")
    again = adapter.prepare(session=session, idempotency_key="ik-e2e-0001")
    assert first == again  # 同请求重复准备逐字节一致
    other_key = adapter.prepare(session=session, idempotency_key="ik-e2e-0002")
    assert first.mutation_id != other_key.mutation_id
    plan = first.identity_plan
    assert plan.styles[0].style_key == DEFAULT_KEY
    assert plan.styles[0].style_code is None
    assert len(plan.variants) == 1
    assert plan.variants[0].color_code == "ROJO"
    assert plan.variants[0].size_code == "M"
    assert plan.variants[0].variant_key == "rojo-m"
    assert len(first.media_facts) == 2

    # AI 的默认尺寸值及尺寸字典机器别名必须映射为 SKU 允许的稳定短码 OS，
    # 否则提交准备会把 ONESIZE（7 位）误判为不安全并返回泛化 409。
    for index, size_code in enumerate((
        "one_size", "one_size_fits_all", "talla_unica", "talla-unica",
    )):
        one_size_session = _review_session_state(
            f"isn-prep-one-size-{index}", manifest,
            proposal=_review_proposal(size_code=size_code),
        )
        one_size_prepared = adapter.prepare(
            session=one_size_session, idempotency_key="ik-e2e-0001")
        assert one_size_prepared.identity_plan.variants[0].size_code == "OS"

    # mutation 幂等语义：同幂等键 → 同 mutation_id（Apply 幂等重放的身份锚点）
    assert first.mutation_id == again.mutation_id
    # 会话漂移（新 session id）→ 全新身份，不与其它会话冲突
    drifted = _review_session_state("isn-prep-0002", manifest)
    assert adapter.prepare(session=drifted, idempotency_key="ik-e2e-0001"
                           ).mutation_id != first.mutation_id

    # Natural-language dimensions keep their facts and receive stable SKU codes.
    for color in ("azul_celeste", "negrobrillante", "marron_oscuro"):
        long_session = _review_session_state(
            "isn-prep-0003", manifest,
            proposal=_review_proposal(color_code=color))
        prepared = adapter.prepare(session=long_session, idempotency_key="ik-e2e-0001")
        row = prepared.identity_plan.variants[0]
        assert 1 <= len(row.color_code) <= 5
        assert row.color_code.isascii() and row.color_code.isalnum()
        assert row.variant_key == color + "-m"
        assert prepared == adapter.prepare(session=long_session, idempotency_key="ik-e2e-0001")

    # 反例：多命名 Style（无款式代码确认接缝）→ fail-closed
    multi = _review_session_state(
        "isn-prep-0004", manifest,
        proposal=_review_proposal(style_count=2))
    with pytest.raises(InvalidStateError) as exc:
        adapter.prepare(session=multi, idempotency_key="ik-e2e-0001")
    assert exc.value.details.get("reason") == REASON_NAMED_STYLES_UNCONFIRMED

    # 通用待适配类型的 AI singleton Style 若维度身份重复，不能折叠进
    # 同一 Style（Product core 会判定重复可售身份）；准备阶段为两个图案
    # 派生稳定 Style/SKU 身份，同时保留 Variant 与媒体绑定。
    generic_multi = _review_session_state(
        "isn-prep-generic-multi", manifest,
        proposal=_review_proposal(
            style_count=2,
            product_type_key=PENDING_PRODUCT_TYPE_KEY,
            adapter_version="pending",
        ),
    )
    generic_prepared = adapter.prepare(
        session=generic_multi, idempotency_key="ik-e2e-0001")
    assert len(generic_prepared.identity_plan.styles) == 2
    assert all(row.style_key.startswith("style-")
               and row.style_code is not None
               for row in generic_prepared.identity_plan.styles)
    assert [row.draft_variant_id for row in generic_prepared.identity_plan.variants] == [
        "va_1", "va_2"
    ]
    assert len({row.variant_key for row in generic_prepared.identity_plan.variants}) == 2


def test_submission_preparation_keeps_multiple_unknown_variants_distinct() -> None:
    manifest = _manifest_bytes(
        media=[_media_entry(0, "m_aaa"), _media_entry(1, "m_bbb")])
    session = _review_session_state(
        "isn-prep-empty-variants", manifest,
        proposal=_review_proposal(variants_per_style=5, empty_dimensions=True),
    )
    prepared = IntakeSubmissionPreparationAdapter().prepare(
        session=session, idempotency_key="ik-empty-variants")
    assert [row.variant_key for row in prepared.identity_plan.variants] == [
        DEFAULT_KEY,
        "variant-va_2",
        "variant-va_3",
        "variant-va_4",
        "variant-va_5",
    ]
    assert all(row.color_code is None and row.size_code is None
               for row in prepared.identity_plan.variants)


def test_preparation_compile_chain_and_final_apply_guard(tmp_path) -> None:
    """提交准备产物可直接被既有编译器消费；最终模式复核按真实门禁拒绝/放行。"""
    from commerce_ops.cli.intake_composition import _FinalApplyModeGuard
    from commerce_ops.infrastructure.intake import (
        IntakeProductKeyAllocator,
        build_snapshot_factory,
    )

    stack = Stack(tmp_path, enable_writes=False)  # 保持 MAINTENANCE_READ_ONLY
    manifest = _manifest_bytes(
        media=[_media_entry(0, "m_aaa"), _media_entry(1, "m_bbb")])
    session = _review_session_state("isn-comp-0001", manifest)
    adapter = IntakeSubmissionPreparationAdapter()
    prepared = adapter.prepare(session=session, idempotency_key="ik-e2e-0001")
    command = _compile_request(session, prepared)
    assert command.mutation_id == prepared.mutation_id
    from commerce_ops.application.intake.compile import IntakeCompileRequest

    compile_request = IntakeCompileRequest(
        session=session,
        mutation_id=command.mutation_id,
        context=command.context,
        identity_plan=command.identity_plan,
        media_facts=command.media_facts,
        warnings_confirmed=command.warnings_confirmed,
        change_reason=command.change_reason,
    )
    compiled = compile_intake_apply(
        request=compile_request,
        product_types=stack.registry,
        product_keys=IntakeProductKeyAllocator(
            stack.runtime.revision_metadata_repository),
        snapshot_factory=build_snapshot_factory(stack.runtime.revision_files),
    )
    assert compiled.mutation_id == prepared.mutation_id
    assert compiled.hero_version_id == prepared.identity_plan.hero_version_id
    assert compiled.product_key == "calzas-rojas"

    guard = _FinalApplyModeGuard(stack.runtime)
    # 维护只读：guard 在最终提交前按真实门禁拒绝
    with pytest.raises(PermissionDeniedError):
        guard.check(compiled.apply_request, None)
    # 写启用后同一请求放行（门禁语义不变）
    _enable_writes(stack.runtime, event_id="evt-e2e-0002")
    guard.check(compiled.apply_request, None)
    assert stack.runtime.runtime_mode is SystemRuntimeMode.WRITE_ENABLED


def _compile_request(session, prepared):
    from commerce_ops.application.intake.apply import IntakeApplyCommand

    return IntakeApplyCommand(
        session_id=session.session_id,
        expected_version=session.version,
        mutation_id=prepared.mutation_id,
        context=ExecutionContext(
            actor="bob", source=Source.WEB,
            capabilities=["read", "product.write", "pricing.write",
                          "ai.invoke", "channel.sync"],
            request_id="req-e2e-0001", idempotency_key="ik-e2e-0001"),
        identity_plan=prepared.identity_plan,
        media_facts=prepared.media_facts,
        warnings_confirmed=True,
    )


# ---------------------------------------------------------------------------
# 3. 组合构造：零副作用 + 九字段 Protocol + 配置违约
# ---------------------------------------------------------------------------


def test_build_bundle_full_protocol_and_zero_side_effects(tmp_path) -> None:
    from commerce_ops.web.api.intake import (
        IntakeCreateService,
        IntakeGenerationCompleteService,
        IntakeGenerationStartService,
        IntakeMediaService,
        IntakeProductTypesQuery,
        IntakeQueryService,
        IntakeReviewService,
        IntakeSubmissionService,
        IntakeValidationService,
    )

    stack = Stack(tmp_path)
    runtime = stack.runtime
    db_path = runtime.database.path
    before_files = sorted(p.relative_to(runtime.data_paths.real_data_root)
                          for p in Path(runtime.data_paths.real_data_root).rglob("*"))
    before_threads = {t.name for t in threading.enumerate()}
    bundle = build_intake_api_services(
        runtime,
        product_types=stack.registry,
        generation_settings=build_settings(),
        transport=stack.transport,
    )
    assert isinstance(bundle, IntakeApiServices)
    # 构造零副作用：无新文件 / 无新线程 / DB 无新行（schema_migrations 只读复核）
    after_files = sorted(p.relative_to(runtime.data_paths.real_data_root)
                         for p in Path(runtime.data_paths.real_data_root).rglob("*"))
    assert after_files == before_files
    assert {t.name for t in threading.enumerate()} == before_threads
    assert _count(runtime.database, "intake_sessions") == 0
    # 九字段逐一满足 Router runtime Protocol
    expected = (
        ("query", IntakeQueryService),
        ("create", IntakeCreateService),
        ("generation_start", IntakeGenerationStartService),
        ("generation_complete", IntakeGenerationCompleteService),
        ("review", IntakeReviewService),
        ("validation", IntakeValidationService),
        ("submission", IntakeSubmissionService),
        ("media", IntakeMediaService),
        ("product_types", IntakeProductTypesQuery),
    )
    for field, protocol in expected:
        assert isinstance(getattr(bundle, field), protocol), field
    # 真实仓库/适配器身份断言（非内存/fixture）
    from commerce_ops.infrastructure.sqlite import SQLiteIntakeSessionRepository
    from commerce_ops.infrastructure.intake import IntakeUploadAdapter
    from commerce_ops.infrastructure.ai import OpenAICompatibleProvider

    assert isinstance(bundle.create._sessions, SQLiteIntakeSessionRepository)
    assert isinstance(bundle.submission._apply._temporary_storage,
                      IntakeUploadAdapter)
    provider = bundle.generation_start._workflow._ai_service._provider
    assert isinstance(provider, OpenAICompatibleProvider)
    # 受控选项 = 配置行精确解析（不再追加任何 pending 阻断项）
    options = bundle.product_types.list_product_types()
    assert [o.product_type_key for o in options] == [PT_KEY]
    assert options[0].adapter_version == ADAPTER_VERSION

    # 配置违约 fail-closed：类型不在 Registry / 空配置 / 非 Registry 目录
    with pytest.raises(ConfigurationError):
        build_intake_api_services(
            runtime, product_types=stack.registry,
            generation_settings=build_settings(
                adapter_versions={"otro_tipo": ADAPTER_VERSION}))
    with pytest.raises(ConfigurationError):
        build_intake_api_services(runtime, product_types=stack.registry,
                                  generation_settings=object())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        build_intake_api_services(runtime, product_types=object(),  # type: ignore[arg-type]
                                  generation_settings=build_settings())
    with pytest.raises(TypeError):
        build_intake_api_services(object(),  # type: ignore[arg-type]
                                  product_types=stack.registry,
                                  generation_settings=build_settings())


# ---------------------------------------------------------------------------
# 4. Web E2E 主链路（TestClient + InProcessAiBackgroundScheduler + 真 Apply）
# ---------------------------------------------------------------------------


def _app_for(bundle: IntakeApiServices, *, product_catalog: Any | None = None):
    return create_app(
        resolve_user_role=FixedUserAccessResolver(
            {"bob": Role.EDITOR, "carol": Role.VIEWER}),
        csrf_secret=SECRET,
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
        intake_services=bundle,
        product_catalog=product_catalog,
    )


def _client(app: Any, user: str = "bob") -> TestClient:
    return TestClient(app, headers={X_AUTHENTICATED_USER: user})


def _csrf(app: Any, actor: str) -> str:
    token = app.state.csrf.issue(actor=actor, host=HOST)
    assert token is not None
    return token


def _write_headers(app: Any, actor: str = "bob", *, idem: str) -> dict[str, str]:
    return {
        X_CSRF_TOKEN: _csrf(app, actor),
        X_IDEMPOTENCY_KEY: idem,
        "Origin": "http://testserver",
    }


def _post_json(client: TestClient, path: str, payload: dict[str, object],
               headers: dict[str, str]) -> dict[str, object]:
    response = client.post(path, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _get_json(client: TestClient, path: str) -> dict[str, object]:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _poll_until(client: TestClient, session_id: str, status: str,
                timeout: float = 15.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        data = _get_json(client, f"/api/v1/intake/sessions/{session_id}")
        last = data
        if data.get("status") == status:
            return data
        time.sleep(0.02)
    raise AssertionError(f"session did not reach {status!r}: {last}")


@pytest.mark.parametrize("omit_brand", [False, True])
def test_web_e2e_create_generate_review_apply_and_reopen_persistence(
    tmp_path, omit_brand,
) -> None:
    stack = Stack(tmp_path, enable_writes=True)
    bundle = stack.build()
    # 注入脚本化 Proposal（从真实请求上下文的 media 清单派生）
    stack.transport.proposal_doc = None  # 由 builder 动态生成

    def dynamic_proposal(payload: dict[str, object]) -> dict[str, object]:
        doc = build_proposal_doc(_context_media(payload))
        if omit_brand:
            doc["product_fields"] = []
        return doc

    original_post = stack.transport.post_json

    def posting(url, headers, payload_bytes, timeout_seconds):
        payload = json.loads(payload_bytes)
        stack.transport.proposal_doc = dynamic_proposal(payload)
        return original_post(url, headers, payload_bytes, timeout_seconds)

    stack.transport.post_json = posting  # type: ignore[method-assign]

    app = _app_for(bundle, product_catalog=stack.runtime.product_catalog_query)
    client = _client(app)

    # ---- 创建（multipart：描述 + 2 张合成 PNG） ----------------------------
    png_red = _png(color=(200, 30, 30))
    png_blue = _png(color=(30, 60, 200))
    create_headers = _write_headers(app, idem="req-create-0001")
    response = client.post(
        "/api/v1/intake/sessions",
        headers=create_headers,
        data={"description": "Calzas rojas deportivas para mujer, talle M."},
        files=[
            ("files", ("roja.png", png_red, "image/png")),
            ("files", ("detalle.png", png_blue, "image/png")),
        ],
    )
    assert response.status_code == 200, response.text
    created = response.json()["data"]
    session_id = created["session_id"]
    assert created["status"] == "created"
    accepted = created["files"]["accepted"]
    assert len(accepted) == 2
    media_ids = [item["media_id"] for item in accepted]
    assert all(re.fullmatch(r"m_[0-9a-f]{64}", m) for m in media_ids)
    assert {item["filename"] for item in accepted} == {"roja.png", "detalle.png"}

    # ---- AI 生成（默认 InProcessAiBackgroundScheduler → AI_RUNNING → REVIEW）
    draft = _get_json(client, f"/api/v1/intake/sessions/{session_id}")
    assert draft["status"] == "draft"
    assert len(draft["media"]["assets"]) == 2
    start = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/ai-runs",
        {"expected_version": draft["version"], "product_type_key": PT_KEY},
        _write_headers(app, idem="req-ai-0001"),
    )
    assert start["status"] == "ai_running"
    reviewed = _poll_until(client, session_id, "review")
    assert reviewed["proposal"] is not None
    assert reviewed["ai"]["status"] == "success"
    assert reviewed["ai"]["errors"] == []
    # Proposal 绑定的是真实上传的 media_id（受控媒体事实来源）
    assert reviewed["proposal"]["styles"][0]["variants"][0][
        "hero_media_ids"] == [media_ids[0]]

    # ---- 受控媒体 GET（真实 bytes；ETag = 内容哈希） -----------------------
    media_url = f"/api/v1/intake/sessions/{session_id}/media/{media_ids[0]}"
    media_response = client.get(media_url)
    assert media_response.status_code == 200
    content = media_response.content
    assert content and media_response.headers["content-type"] == "image/png"
    etag = media_response.headers.get("etag", "")
    assert etag == f'"{_sha(content)}"'
    # AI 调用时 API key 经统一 resolver 实际解析（fake transport 记录请求头）
    assert len(stack.transport.calls) >= 1
    authorization = stack.transport.calls[0]["headers"].get("Authorization")
    assert authorization == "Bearer e2e-fake-ai-key-0123456789"

    # ---- 人工校验（refresh_validation 经真实 ProposalValidationAdapter） ----
    validated = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/validate",
        {"expected_version": reviewed["version"]},
        _write_headers(app, idem="req-validate-0001"),
    )
    assert validated["diagnostics"]["errors"] == []
    assert validated["status"] == "review"

    # ---- Apply（写启用；真实 ProductApplyExecutor 全原子落地） ---------------
    applied = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/apply",
        {"expected_version": validated["version"],
         "warnings_confirmed": True},
        _write_headers(app, idem="req-apply-0001"),
    )
    assert applied["status"] == "applied"
    product_key = applied["product_key"]
    assert product_key == "calzas-rojas"
    assert applied["product_url"] == f"/products/{product_key}"

    # 真实落地页：入库 Apply 返回的 product_url 可真实打开（同一生产
    # ``create_app`` 商品目录页面组 + 真实 Runtime 活动 Revision），而不是 404 /
    # fixture 专属页。
    product_page = client.get(applied["product_url"])
    assert product_page.status_code == 200, product_page.text
    assert "text/html" in product_page.headers["content-type"]
    assert product_key in product_page.text
    assert "商品资料" in product_page.text

    # 唯一持久化结果 + 真实文件落盘 + Blob 内容寻址（正式身份读回自持久 Session）
    db = stack.runtime.database
    assert_single_durable_apply(db)
    stored = _session(db, session_id)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.product_key == product_key
    revision_id = stored.revision_id
    hero_version_id = stored.hero_version_id
    assert revision_id and hero_version_id
    revision_dir = (Path(stack.runtime.data_paths.revisions_root)
                    / product_key / revision_id)
    assert (revision_dir / "product.json").is_file()
    if omit_brand:
        assert "Genérica" in (revision_dir / "product.json").read_text()
        assert len(stack.transport.calls) == 1  # 缺省不增加模型调用
    assert (revision_dir / "media-manifest.json").is_file()
    # 暂存命名空间已清理；Blob 落盘（2 张归一化图片）
    staging = Path(stack.runtime.data_paths.intake_staging_root) / session_id
    assert not staging.exists()
    media_blobs = list(
        (Path(stack.runtime.data_paths.media_blobs_root)).iterdir())
    assert len(media_blobs) == 2

    # ---- 刷新持久化：同一 idempotency 的 APPLIED 重放（幂等，无新行） ------
    refreshed = _get_json(client, f"/api/v1/intake/sessions/{session_id}")
    assert refreshed["status"] == "applied"
    replay = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/apply",
        {"expected_version": refreshed["version"],
         "warnings_confirmed": True},
        _write_headers(app, idem="req-apply-0001"),
    )
    assert replay["status"] == "applied"
    assert replay["product_key"] == product_key
    assert_single_durable_apply(db)
    replayed_session = _session(db, session_id)
    assert replayed_session is not None
    assert (replayed_session.revision_id == revision_id
            and replayed_session.hero_version_id == hero_version_id
            and replayed_session.product_key == product_key)

    # ---- 重新打开 Runtime（同一数据根）后重放：持久身份一致、无新行 ----------
    stack.open(enable_writes=True)
    bundle2 = build_intake_api_services(
        stack.runtime,
        product_types=stack.registry,
        generation_settings=build_settings(),
        transport=FakeTransport(),
    )
    current = _session(stack.runtime.database, session_id)
    assert current is not None
    result = bundle2.submission.execute(
        _submission_command(current, "req-apply-0001"))
    assert result.status.value == "applied"
    assert result.product_key == product_key
    assert result.revision_id == revision_id
    assert_single_durable_apply(stack.runtime.database)
    assert stack.runtime.runtime_mode is SystemRuntimeMode.WRITE_ENABLED


def _submission_command(session, idempotency_key: str):
    from commerce_ops.application.intake.workflow_submission import (
        IntakeSubmissionCommand,
    )

    return IntakeSubmissionCommand(
        session_id=session.session_id,
        expected_version=session.version,
        warnings_confirmed=True,
        context=ExecutionContext(
            actor="bob", source=Source.WEB,
            capabilities=["read", "product.write", "pricing.write",
                          "ai.invoke", "channel.sync"],
            request_id="req-e2e-0001", idempotency_key=idempotency_key),
    )


# ---------------------------------------------------------------------------
# 5. 维护只读阻断 Apply / AI 失败回到可审核态并保留旧 Proposal
# ---------------------------------------------------------------------------


def test_maintenance_read_only_blocks_apply_and_ai_failure_keeps_proposal(
    tmp_path,
) -> None:
    """RO：AI 启动→成功 REVIEW→Apply 被维护只读拒绝；再次生成失败→仍 REVIEW
    且保留旧 Proposal（不重试/不切模型由 AiService 语义保证）。"""
    stack = Stack(tmp_path, enable_writes=False)
    assert stack.runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    bundle = stack.build()

    # 服务级驱动：创建（描述文本，无媒体）→ 生成（脚本化 Proposal）→ REVIEW
    actor = "bob"
    capabilities = ["read", "product.write", "pricing.write", "ai.invoke",
                    "channel.sync"]
    session_id = derive_intake_token("session", actor=actor,
                                     idempotency_key="req-ro-0001")
    from commerce_ops.application.intake.workflow_upload import (
        CreateIntakeCommand,
    )

    create_result = bundle.create.create(CreateIntakeCommand(
        session_id=session_id,
        natural_language="Calza deportiva roja talle M.",
        uploads=(),
        context=ExecutionContext(
            actor=actor, source=Source.WEB, capabilities=capabilities,
            request_id="req-ro-0001", idempotency_key="req-ro-0001"),
    ))
    assert create_result.status.value == "created"

    # 文本会话 → resolver 文本 Profile；proposal 无媒体绑定（AI 失败用例足够）
    start = bundle.generation_start.start(StartGenerationCommand(
        session_id=session_id,
        expected_version=0,
        context=ExecutionContext(
            actor=actor, source=Source.WEB, capabilities=capabilities,
            request_id="req-ro-0002", idempotency_key="req-ro-0002"),
        run_id=derive_intake_token("ai-run", actor=actor,
                                   idempotency_key="req-ro-0002"),
        product_type_key=PT_KEY,
    ))
    assert start.running_session.status is IntakeSessionStatus.AI_RUNNING
    # 注入一次成功：无媒体 Proposal（不绑定媒体，仅用于审核态）
    stack.transport.proposal_doc = {
        "name_es": "Calzas rojas",
        "product_key_candidate": "calzas-rojas",
        "product_fields": [{
            "field_key": "marca",
            "value": {"state": "value",
                      "value": {"locale": "es-CL", "value": "Nike"}},
            "label_zh": "品牌", "explanation_zh": "来源描述。",
            "confidence": "high", "evidence": [], "warning_codes": []}],
        "styles": [{
            "style_id": "st_1", "name_es": "Único", "fields": [],
            "variants": [{
                "variant_id": "va_1", "review_name": "Rojo / M",
                "color": {"code": "rojo", "label_es": "Rojo"},
                "size": {"code": "m", "label_es": "M"},
                "fields": [{
                    "field_key": "nivel_compresion",
                    "value": {"state": "value",
                              "value": {"kind": "enum", "code": "media",
                                        "label_es": {"locale": "es-CL",
                                                     "value": "Media"}}},
                    "label_zh": "压缩等级", "explanation_zh": "来源描述。",
                    "confidence": "high", "evidence": [],
                    "warning_codes": []}],
                "hero_media_ids": [], "detail_media_ids": []}],
        }],
        "unused_media_ids": [],
    }
    reviewed = bundle.generation_complete.complete(
        job=start,
        context=ExecutionContext(
            actor=actor, source=Source.WEB, capabilities=capabilities,
            request_id="req-ro-0002", idempotency_key="req-ro-0002"),
    )
    assert reviewed.status is IntakeSessionStatus.REVIEW
    assert reviewed.proposal is not None
    old_name = reviewed.proposal.name_es

    # Apply 在 MAINTENANCE_READ_ONLY 被真实门禁拒绝（零正式写入）
    with pytest.raises(PermissionDeniedError):
        bundle.submission.execute(
            _submission_command(reviewed, "req-ro-apply-0001"))
    assert _count(stack.runtime.database, "mutation_journal") == 0
    assert _count(stack.runtime.database, "product_revisions") == 0

    # 第二次生成：transport 失败（Provider 超时；不重试/不切模型）
    calls_before = len(stack.transport.calls)
    stack.transport.fail_with = TimeoutError("model provider timed out")
    second_run_id = derive_intake_token("ai-run", actor=actor,
                                        idempotency_key="req-ro-0003")
    started = bundle.generation_start.start(StartGenerationCommand(
        session_id=session_id,
        expected_version=reviewed.version,
        context=ExecutionContext(
            actor=actor, source=Source.WEB, capabilities=capabilities,
            request_id="req-ro-0003", idempotency_key="req-ro-0003"),
        run_id=second_run_id,
        product_type_key=PT_KEY,
    ))
    assert started.running_session.status is IntakeSessionStatus.AI_RUNNING
    after_failure = bundle.generation_complete.complete(
        job=started,
        context=ExecutionContext(
            actor=actor, source=Source.WEB, capabilities=capabilities,
            request_id="req-ro-0003", idempotency_key="req-ro-0003"),
    )
    # 回到可审核状态并保留旧 Proposal（失败不重试、不切模型）
    assert after_failure.status is IntakeSessionStatus.REVIEW
    assert after_failure.proposal is not None
    assert after_failure.proposal.name_es == old_name
    assert after_failure.ai_run_audit is not None
    assert after_failure.ai_run_audit.status.value == "failed"
    assert len(stack.transport.calls) == calls_before + 1  # 恰一次调用；无重试


# ---------------------------------------------------------------------------
# 5B. 通用兼容 Product Type Adapter（历史类目 + ai-unclassified）
# ---------------------------------------------------------------------------


def _generic_catalog() -> ProductTypeRegistry:
    """运行时目录 = 正式内置定义 + 历史类目/通用入口的通用兼容定义。"""
    from commerce_ops.cli.intake_settings import load_intake_product_types

    return load_intake_product_types()


def _generic_settings() -> IntakeGenerationSettings:
    """以运行时目录的权威派生行构造受控生成配置（含通用类目行）。"""
    from commerce_ops.cli.intake_settings import (
        INTAKE_PRODUCTION_PROMPT,
        derive_intake_adapter_rows,
    )

    registry = _generic_catalog()
    return IntakeGenerationSettings(
        profile_key="intake_proposal_generic",
        provider_kind="openai_compatible",
        base_url=REMOTE_BASE_URL,
        model=MODEL,
        capabilities=("text", "vision"),
        credential_ref=CREDENTIAL_REF,
        prompt=INTAKE_PRODUCTION_PROMPT,
        adapter_versions=dict(derive_intake_adapter_rows(registry)),
    )


def _generic_text_field(key: str, value: str, label_zh: str) -> dict[str, object]:
    return {
        "field_key": key,
        "value": {"state": "value",
                  "value": {"locale": "es-CL", "value": value}},
        "label_zh": label_zh,
        "explanation_zh": "来源描述。",
        "confidence": "high",
        "evidence": [],
        "warning_codes": [],
    }


def _generic_proposal_doc(media: list[dict[str, object]]) -> dict[str, object]:
    """通用类目脚本化 Proposal：只给部分事实（触发 generic_missing_facts）。"""
    assert media, "the generic e2e ai flow requires uploaded media"
    hero = media[0]["media_id"]
    detail = media[1]["media_id"] if len(media) > 1 else None
    return {
        "name_es": "Alfombra de entrada",
        "product_key_candidate": "alfombra-entrada",
        "product_type_candidate": "alfombras",
        "product_type_candidate_label_es": "Alfombra de entrada",
        "product_fields": [
            _generic_text_field("categoria", "Alfombra de entrada", "类别"),
            _generic_text_field("material_visual", "Microfibra",
                                "视觉材质/纹理"),
            _generic_text_field("informacion_desconocida",
                                "medidas: faltante", "未知信息"),
        ],
        "styles": [{
            "style_id": "st_1",
            "name_es": "Único",
            "fields": [],
            "variants": [{
                "variant_id": "va_1",
                "review_name": "Único",
                "fields": [],
                "hero_media_ids": [hero],
                "detail_media_ids": [] if detail is None else [detail],
            }],
        }],
        "unused_media_ids": [],
    }


def _review_generic_proposal(
    *,
    product_type_key: str = "alfombras",
    fact_keys: tuple[str, ...] = ("categoria",),
) -> object:
    """内存通用审核稿（无维度变体；仅声明给定事实 key）。"""
    from commerce_ops.application.intake import (
        Confidence,
        DraftStyle,
        DraftVariant,
        ProposalDraft,
        ProposalField,
    )
    from commerce_ops.application.intake.generic_adapter import (
        GENERIC_ADAPTER_VERSION,
    )

    def pfield(key: str) -> ProposalField:
        text = _canon({"state": "value",
                       "value": {"locale": "es-CL", "value": "Hecho " + key}})
        return ProposalField(
            field_key=key, value_json=text, original_ai_value_json=text,
            label_zh="字段", explanation_zh="说明", confidence=Confidence.HIGH,
            evidence=(), manually_edited=False)

    variant = DraftVariant(
        variant_id="va_1", review_name="Único", fields=(),
        hero_media_ids=("m_aaa",), detail_media_ids=("m_bbb",))
    return ProposalDraft(
        ai_run_id="run_1", product_type_key=product_type_key,
        adapter_version=GENERIC_ADAPTER_VERSION,
        product_key_candidate="alfombra-entrada", name_es="Alfombra de entrada",
        product_fields=tuple(pfield(key) for key in fact_keys),
        styles=(DraftStyle(style_id="st_1", name_es="Único",
                           variants=(variant,)),),
        unused_media_ids=(), warnings=(), errors=(), generated_at=NOW)


def test_generic_catalog_resolver_options_and_validation_warning(tmp_path) -> None:
    """通用兼容类目：options/resolver/validation 全部精确解析且只给 warning。

    - 组合选项 = 受控配置行（正式 + 通用），**不**再追加 pending 阻断项；
    - ``ConfiguredIntakeGenerationResolver`` 对 ``ai-unclassified`` 与历史类目
      都精确解析到通用 adapter 版本；未知类型仍 fail-closed；
    - 通用类目缺失事实只产出 ``generic_missing_facts`` warning，绝不产生
      ``product_type_not_registered`` 或其它阻断 error。
    """
    from commerce_ops.application.intake.category_catalog import (
        INTAKE_CATEGORY_CATALOG,
    )
    from commerce_ops.application.intake.generic_adapter import (
        GENERIC_ADAPTER_VERSION,
        GENERIC_FACT_FIELD_KEYS,
        GENERIC_MISSING_FACTS_WARNING,
    )

    stack = Stack(tmp_path)
    registry = _generic_catalog()
    settings = _generic_settings()
    bundle = build_intake_api_services(
        stack.runtime, product_types=registry,
        generation_settings=settings, transport=stack.transport)

    options = bundle.product_types.list_product_types()
    by_key = {o.product_type_key: o for o in options}
    assert list(by_key) == [key for key, _ in settings.adapter_rows]
    for hint in INTAKE_CATEGORY_CATALOG:
        assert hint.key in by_key, hint.key
    assert PENDING_PRODUCT_TYPE_KEY in by_key
    assert by_key[PENDING_PRODUCT_TYPE_KEY].adapter_version == \
        GENERIC_ADAPTER_VERSION
    for key, version in settings.adapter_rows:
        assert registry.get(key, version) is not None
        assert by_key[key].adapter_version == version

    resolver = ConfiguredIntakeGenerationResolver(settings)
    for key in (PENDING_PRODUCT_TYPE_KEY, "alfombras", "poncho",
                "boys_briefs"):
        resolved = resolver.resolve(product_type_key=key, has_media=False)
        assert resolved.adapter_version == GENERIC_ADAPTER_VERSION
        assert resolved.profile == settings.profile
        assert resolved.prompt == settings.prompt
    with pytest.raises(ConfigurationError):
        resolver.resolve(product_type_key="no_such_type", has_media=False)

    adapter = IntakeProposalValidationAdapter(product_types=registry)
    session = _review_session_state(
        "isn-generic-min-0001", _manifest_bytes(media=[]),
        proposal=_review_generic_proposal(fact_keys=("categoria",)))
    findings = adapter.validate(session)
    assert findings.errors == ()
    assert findings.warnings == (GENERIC_MISSING_FACTS_WARNING,)

    # 全部事实补齐 → 不再有缺失 warning，仍无 error。
    full = adapter.validate(_review_session_state(
        "isn-generic-min-0002", _manifest_bytes(media=[]),
        proposal=_review_generic_proposal(
            fact_keys=GENERIC_FACT_FIELD_KEYS)))
    assert full.errors == ()
    assert full.warnings == ()

    # 真正未登记的类型仍以 product_type_not_registered 阻断（防御不变）。
    unregistered = adapter.validate(_review_session_state(
        "isn-generic-min-0003", _manifest_bytes(media=[]),
        proposal=_review_generic_proposal(
            product_type_key="no_such_type")))
    assert unregistered.errors == ("product_type_not_registered",)


@pytest.mark.parametrize(
    "product_type_key", ["alfombras", PENDING_PRODUCT_TYPE_KEY])
def test_generic_category_draft_persists_validates_and_applies(
    tmp_path, product_type_key: str,
) -> None:
    """历史类目 / ai-unclassified 经通用兼容 Adapter 生成→校验→Apply 全链路成功。

    - AI start 使用通用类目 key，Resolver 精确解析到通用 adapter 版本；
    - REVIEW 草稿持久化通用事实字段；
    - 校验只给 ``generic_missing_facts`` warning（errors 为空）；
    - Apply 在 ``warnings_confirmed`` 后真实落地（不再被
      ``product_type_not_registered`` 阻断）。
    """
    from commerce_ops.cli.intake_settings import derive_intake_adapter_rows
    from commerce_ops.application.intake.generic_adapter import (
        GENERIC_ADAPTER_VERSION,
        GENERIC_MISSING_FACTS_WARNING,
    )

    stack = Stack(tmp_path, enable_writes=True)
    registry = _generic_catalog()
    bundle = build_intake_api_services(
        stack.runtime, product_types=registry,
        generation_settings=_generic_settings(), transport=stack.transport)

    def dynamic_proposal(payload: dict[str, object]) -> dict[str, object]:
        return _generic_proposal_doc(_context_media(payload))

    original_post = stack.transport.post_json

    def posting(url, headers, payload_bytes, timeout_seconds):
        payload = json.loads(payload_bytes)
        stack.transport.proposal_doc = dynamic_proposal(payload)
        return original_post(url, headers, payload_bytes, timeout_seconds)

    stack.transport.post_json = posting  # type: ignore[method-assign]

    app = _app_for(bundle, product_catalog=stack.runtime.product_catalog_query)
    client = _client(app)

    png = _png(color=(120, 80, 40))
    png_detail = _png(color=(40, 80, 120))
    create_headers = _write_headers(app, idem="req-gen-create-0001")
    response = client.post(
        "/api/v1/intake/sessions",
        headers=create_headers,
        data={"description":
              "Alfombra de entrada de microfibra, medidas no informadas."},
        files=[
            ("files", ("alfombra.png", png, "image/png")),
            ("files", ("detalle.png", png_detail, "image/png")),
        ],
    )
    assert response.status_code == 200, response.text
    created = response.json()["data"]
    session_id = created["session_id"]
    assert created["status"] == "created"

    draft = _get_json(client, f"/api/v1/intake/sessions/{session_id}")
    # 受控选项与目录均为通用适配器：历史类目标记为已有 Adapter；
    # ai-unclassified 选项文案明确为通用适配器（不得再出现待补暗示）。
    by_key = {o["product_type_key"]: o for o in draft["product_types"]}
    assert by_key[product_type_key]["label_es"]
    assert "待补" not in by_key[product_type_key]["label_es"]
    if product_type_key == PENDING_PRODUCT_TYPE_KEY:
        assert "genérico" in by_key[product_type_key]["label_es"]
    else:
        catalog_row = next(
            row for row in draft["category_catalog"]
            if row["key"] == product_type_key)
        assert catalog_row["adapter_available"] is True

    start = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/ai-runs",
        {"expected_version": draft["version"],
         "product_type_key": product_type_key},
        _write_headers(app, idem="req-gen-ai-0001"),
    )
    assert start["status"] == "ai_running"
    reviewed = _poll_until(client, session_id, "review")
    assert reviewed["proposal"] is not None
    expected_type_key = (
        "alfombras" if product_type_key == PENDING_PRODUCT_TYPE_KEY
        else product_type_key
    )
    assert reviewed["proposal"]["product_type_key"] == expected_type_key
    assert reviewed["proposal"]["adapter_version"] == GENERIC_ADAPTER_VERSION
    assert reviewed["ai"]["status"] == "success"

    validated = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/validate",
        {"expected_version": reviewed["version"]},
        _write_headers(app, idem="req-gen-validate-0001"),
    )
    assert validated["diagnostics"]["errors"] == []
    assert GENERIC_MISSING_FACTS_WARNING in validated["diagnostics"]["warnings"]

    applied = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/apply",
        {"expected_version": validated["version"],
         "warnings_confirmed": True},
        _write_headers(app, idem="req-gen-apply-0001"),
    )
    assert applied["status"] == "applied"
    assert applied["product_key"] == "alfombra-entrada"
    assert_single_durable_apply(stack.runtime.database)
    stored = _session(stack.runtime.database, session_id)
    assert stored is not None
    assert stored.status is IntakeSessionStatus.APPLIED
    assert stored.product_key == "alfombra-entrada"
    assert derive_intake_adapter_rows(registry)  # 受控行可重复派生（确定性）


def test_bundle_groups_inject_into_runtime_web_dependencies(tmp_path) -> None:
    """组合 bundle 可通过 bootstrap.Runtime.web_dependencies 显式注入 Intake 组
    （其余组默认真实装配；channel 缺省 fail-closed 由 bootstrap 自身保证）。"""
    stack = Stack(tmp_path, enable_writes=True)
    bundle = build_intake_api_services(
        stack.runtime,
        product_types=stack.registry,
        generation_settings=build_settings(),
        transport=stack.transport,
    )
    deps = stack.runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=SECRET,
        trusted_proxy_hosts=set(TRUSTED),
        allowed_hosts=set(ALLOWED),
        intake_services=bundle,
    )
    assert deps.intake_services is bundle
    assert deps.media_services is not None  # 生产默认装配真实 MediaApiServices
    assert deps.inventory_services is not None


# ---------------------------------------------------------------------------
# S7-01ac：默认生产设置解析 → 默认真实 bundle（内置目录 + 受控 prompt/profile）
# ---------------------------------------------------------------------------

#: 合成 Intake env（example.invalid / 占位形态；非敏感引用值）。
_INTAKE_ENV = {
    "INTAKE_AI_BASE_URL": "https://intake-models.example.invalid/v1",
    "INTAKE_AI_MODEL": "intake-production-model-01",
    "INTAKE_AI_CREDENTIAL_REF": "ai-intake-production-ref",
}


def test_default_production_settings_resolve_full_configuration() -> None:
    """``resolve_intake_production_settings``：真实内置目录 + 权威派生行 + 受控
    prompt/profile（env 只提供三个引用值；repr 不含值）。"""
    from commerce_ops.cli import intake_settings as intake_settings_mod

    production = intake_settings_mod.resolve_intake_production_settings(_INTAKE_ENV)
    assert type(production) is intake_settings_mod.IntakeProductionSettings
    registry = production.product_types
    assert type(registry) is ProductTypeRegistry
    keys = registry.type_keys()
    assert keys  # 非空（内置 leggings/shawl 等）
    assert production.adapter_rows == tuple(
        (key, registry.versions(key)[-1]) for key in keys
    )
    # 真实受控生成设置（与代码内常量一致；profile 无 secret 面）
    settings = production.generation_settings
    assert settings.prompt == intake_settings_mod.INTAKE_PRODUCTION_PROMPT.strip()
    assert settings.profile.profile_key == intake_settings_mod.INTAKE_PROFILE_KEY
    assert settings.profile.base_url == _INTAKE_ENV["INTAKE_AI_BASE_URL"]
    assert settings.profile.model == _INTAKE_ENV["INTAKE_AI_MODEL"]
    assert settings.profile.credential_ref == _INTAKE_ENV["INTAKE_AI_CREDENTIAL_REF"]
    assert settings.profile.supports_vision is True
    assert settings.adapter_rows == production.adapter_rows
    assert "credential_ref" not in settings.profile.to_public()
    blob = f"{production!r}"
    assert _INTAKE_ENV["INTAKE_AI_BASE_URL"] not in blob
    assert _INTAKE_ENV["INTAKE_AI_MODEL"] not in blob


def test_default_bundle_real_object_graph_from_production_settings(tmp_path) -> None:
    """默认真实 bundle：同一真实 Runtime + 已解析设置 → 九字段真实对象图、内置
    目录选项（每个内置类型一行）；构造零 secret IO（secrets 根不存在也不读写）、
    不发网络、不写运行态。"""
    from commerce_ops.cli import intake_composition
    from commerce_ops.cli import intake_settings as intake_settings_mod
    from commerce_ops.web.api.intake import IntakeApiServices

    production = intake_settings_mod.resolve_intake_production_settings(_INTAKE_ENV)
    config = RuntimeConfig(
        data_root=str(tmp_path / "data-root"),
        secrets_root=str(tmp_path / "secrets-root"),
    )
    # secrets 根故意不创建：默认装配（含 FileCredentialResolver）必须零 IO
    initialize_runtime(config)
    runtime = open_runtime(config)
    before = sorted(
        p.relative_to(runtime.data_paths.real_data_root)
        for p in Path(runtime.data_paths.real_data_root).rglob("*")
    )
    bundle = intake_composition.build_default_intake_api_services(
        runtime, settings=production
    )
    assert isinstance(bundle, IntakeApiServices)
    after = sorted(
        p.relative_to(runtime.data_paths.real_data_root)
        for p in Path(runtime.data_paths.real_data_root).rglob("*")
    )
    assert after == before  # 构造零写运行态
    assert not Path(config.secrets_root).exists()  # 构造零 secret IO
    # 真实仓储身份（与显式注入路径同一内核）
    from commerce_ops.infrastructure.sqlite import SQLiteIntakeSessionRepository

    assert isinstance(bundle.create._sessions, SQLiteIntakeSessionRepository)
    # 受控选项 = 运行时目录确定性派生行（正式内置 + 通用兼容；无额外 pending 项）
    from commerce_ops.application.intake.generic_adapter import (
        GENERIC_ADAPTER_VERSION,
    )

    options = bundle.product_types.list_product_types()
    assert [o.product_type_key for o in options] == [
        *(key for key, _ in production.adapter_rows),
    ]
    assert [o.adapter_version for o in options] == [
        *(version for _, version in production.adapter_rows),
    ]
    for option, (key, version) in zip(options, production.adapter_rows):
        definition = production.product_types.get(key, version)
        assert option.label_es == getattr(getattr(definition, "name_es", None),
                                          "value", None)
    # 通用入口已作为普通受控行注册进 registry（不再是 pending 阻断项）
    by_key = {o.product_type_key: o for o in options}
    assert by_key[PENDING_PRODUCT_TYPE_KEY].adapter_version == \
        GENERIC_ADAPTER_VERSION
    assert production.product_types.get(
        PENDING_PRODUCT_TYPE_KEY, GENERIC_ADAPTER_VERSION) is not None
    assert dict(production.adapter_rows)[PENDING_PRODUCT_TYPE_KEY] == \
        GENERIC_ADAPTER_VERSION
    # 类型不匹配的设置对象 → 稳定 dependency_invalid（不静默接受任意配置）
    with pytest.raises(ConfigurationError):
        intake_composition.build_default_intake_api_services(  # type: ignore[arg-type]
            runtime, settings=object()
        )


def test_intake_default_resolver_uses_service_group_reader(monkeypatch, tmp_path) -> None:
    """生产 root:service-group 凭证必须由 Web 服务只读面解析。"""
    from types import SimpleNamespace

    import grp

    from commerce_ops.cli import intake_composition
    from commerce_ops.infrastructure.credentials import ServiceCredentialReader

    monkeypatch.setattr(grp, "getgrnam", lambda _name: SimpleNamespace(gr_gid=4242))
    runtime = SimpleNamespace(
        config=SimpleNamespace(secrets_root=str(tmp_path / "secrets"))
    )
    resolver = intake_composition._default_credential_resolver(runtime)  # noqa: SLF001

    assert isinstance(resolver._store, ServiceCredentialReader)  # type: ignore[attr-defined]
    profile = resolver._store._profile  # type: ignore[attr-defined]
    assert profile.owner_uid == 0
    assert profile.group_gid == 4242
    assert profile.dir_mode == 0o750
    assert profile.file_mode == 0o640


def test_default_settings_with_http_remote_fails_closed() -> None:
    """解析期 HTTP remote → 稳定 configuration_error（不回显 URL），不降级。"""
    from commerce_ops.cli import intake_settings as intake_settings_mod

    env = dict(_INTAKE_ENV)
    env["INTAKE_AI_BASE_URL"] = "http://models.example.invalid/v1"
    with pytest.raises(ConfigurationError) as err:
        intake_settings_mod.resolve_intake_production_settings(env)
    assert err.value.details["reason"] == "intake_ai_base_url_invalid"
    assert env["INTAKE_AI_BASE_URL"] not in str(err.value)
    assert "\n" not in err.value.message
