"""S7-01ad Channel 生产 Web 组合测试（``test_channel_production_composition``）。

覆盖（对应任务验收标准；全部使用临时 Runtime / 合成 ProfileSnapshot / 测试自建
假凭证与假媒体 / 可记录 resolver / fake transport，不访问网络 / 真实凭证 / 媒体
内容 / 正式运行态）：

- 导入纪律：导入 ``cli.channel_composition`` 零 env/文件/网络副作用（隔离子进
  程），不拉入 bootstrap/web/mercado_ops/paris_ops/fastapi 等；顶层只 import
  stdlib/typing。
- 窄工厂边界：``build_channel_api_services`` 只接受已打开真实 ``Runtime``
  （``None``/任意对象 → ``TypeError``）；``ai_profile`` 非冻结 ``ProfileSnapshot``
  → 稳定 ``ConfigurationError``；resolver 缺任一窄只读接口（``token_for`` /
  ``paris_credentials_for`` / ``resolve``）→ 稳定 ``ConfigurationError``。
- 完整真实对象图：返回 ``ChannelApiServices`` 且十字段 + ``clock`` 逐字段满足
  Web Protocol（同 ``web.app`` 校验词表）；query/commands 复用
  ``runtime.channel_store`` 与同一 ``runtime.maintenance_gate``；
  account_checks/catalog/live_queries 为**同一** ``ChannelReadServices``（真实
  ``SQLiteObservedSnapshotRepository`` 保存最近成功快照）；plan_checks 使用
  ``ChannelAccountReader``/``CurrentPriceReader``/``ProductCoreHeroSelectionChecker``
  / 真实 ``InventoryAvailabilityAdapter`` 与**同一**双渠道 Adapter 注册表（经
  ``cli.worker_composition.build_channel_adapters`` 单一来源；Mercado 真实
  Adapter/Bridge、Paris 同一 resolver 注入的 ``ParisAccountRouter``，Web 只读面
  包装同一 router）；media_preparation 使用
  ``ProductCoreRevisionAdapter`` + ``ProductCorePlanMediaSelectionResolver`` +
  ``runtime.hero_versions`` + ``SQLiteChannelMediaUploadRepository`` +
  ``ContentAddressedMediaBlobSource`` + 真实 ``PillowGalleryImageProbe``，上传路
  由同时注册 ``MercadoMediaUploader`` 与 ``ParisAccountMediaUploader``；
  payload_composer = ``ProductionPlanPayloadComposer`` 注入**同一**
  media_preparation；ai = 真实 ``ChannelAiSuggestionService``（注入的冻结
  ai_profile + 统一 resolver/OpenAI-compatible provider/AiService）。
- 构造零副作用：默认 resolver 在**不存在**的 secrets_root 上构造成功（零目录
  创建）；注入可记录 resolver 时零调用；fake transport 零调用；只读本地查询
  不发送（空库 list_accounts → ``()``，resolver/transport 仍零调用）。
- 双渠道真实分派：Mercado 账号检查经真实 read services 恰一次凭证解析 + 恰一次
  HTTP（Authorization 只在该调用进入）；Paris 路由门禁在任何凭证/网络之前稳定
  fail-closed（记录 resolver 零调用）。
- 显式媒体准备才上传：构造与只读路径不读媒体/凭证/渠道；把真实账号 + 真实
  content-addressed blob（合成 Pillow PNG）放入临时根后**只在上传调用时刻**读取
  凭证（恰一次）并访问渠道（恰一次 POST，Bearer 进入 header）→ READY + 外部
  picture id；媒体选择解析失败（源 Revision 缺失）在任何上传/凭证/网络之前以
  ``NotFoundError`` fail-closed。
- upload_id 默认工厂：唯一且符合既有不透明 token 规则。
- 断言只做 isinstance/identity 检查或可复现的安全事实，不回显任何值。

Mercado/真实 Adapter/真实 MeliClient 装配用例在渠道包不可导入时自动跳过
（``importorskip``，与既有 worker/渠道测试惯例一致）。只读检查私有槽位仅用于核
验既有服务/适配器的**冻结内部组合**（这些类无公开 introspection 面）。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import timezone
from io import BytesIO
from pathlib import Path

import pytest

from commerce_ops.application.ai import (
    AiCapability,
    ProfileSnapshot,
    ProviderKind,
)
from commerce_ops.application.channel import Channel
from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.contracts.context import ExecutionContext, Source
from commerce_ops.cli.channel_composition import (
    build_channel_api_services,
    default_run_id_factory,
    default_upload_id_factory,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.credentials import MercadoToken, ParisCredential

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

# 测试自建假凭证值 / 合成 id（非真实 secret；只进入测试临时根）
FAKE_ML_ACCESS = "APP_USR-test-channel-composition-token"
FAKE_PARIS_PUBLIC = "pk-test-channel-composition-0001"
FAKE_AI_KEY = "sk-test-channel-composition-0001"
VALID_PICTURE_ID = "884728-MLC999999999999_1"
_FUTURE = _dt.datetime(2099, 1, 1, tzinfo=_dt.timezone.utc)

# 不透明 token 规则（upload_id / 各种渠道 id 同形）。
_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


# ---------------------------------------------------------------------------
# helpers：临时 Runtime / ProfileSnapshot / 记录 resolver / fakes
# ---------------------------------------------------------------------------


def _config(tmp_path) -> RuntimeConfig:
    """显式临时数据根（data/secrets 分置、绝不嵌套）。"""
    data_root = str(tmp_path / "channel-data")
    secrets_root = str(tmp_path / "channel-secrets")
    return RuntimeConfig(data_root=data_root, secrets_root=secrets_root)


def _init_root(tmp_path, *, write_enabled: bool = False):
    """初始化数据根并打开真实 Runtime。"""
    from commerce_ops.cli import bootstrap

    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    if write_enabled:
        from commerce_ops.application.system import (
            SystemRuntimeMode,
            SystemRuntimeState,
        )
        from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

        state = SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=_dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc),
            updated_by="channel-composition-test",
            reason="write-enabled-test",
        )
        SQLiteSystemStateRepository(runtime.database).replace(state)
    return config, runtime


def _ai_profile(**overrides: object) -> ProfileSnapshot:
    values: dict[str, object] = {
        "profile_key": "channel_suggest",
        "task_type": "channel",
        "provider_kind": ProviderKind.OPENAI_COMPATIBLE,
        "base_url": "https://api.example.com/v1",
        "model": "channel-suggest-model",
        "prompt_version": "2026-09-07",
        "schema_version": "2026-09-07",
        "capabilities": frozenset({AiCapability.TEXT}),
        "parameters": {"temperature": 0.2},
        "credential_ref": "ai-channel-ref-0001",
    }
    values.update(overrides)
    return ProfileSnapshot(**values)  # type: ignore[arg-type]


def _mercado(**overrides: object) -> MercadoToken:
    values: dict[str, object] = {"access_token": FAKE_ML_ACCESS}
    values.update(overrides)
    return MercadoToken(**values)  # type: ignore[arg-type]


def _account(
    channel: Channel,
    credential_ref: str,
    *,
    key: str | None = None,
    config_profile: object | None = None,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=key if key is not None else f"{channel.value}-seller-001",
        display_name="Tienda Demo",
        credential_ref=credential_ref,
        config_profile=config_profile if config_profile is not None else {},
        status="enabled",
    )


class _RecordingResolver:
    """可记录统一 resolver：只统计调用（不读任何文件/网络）。

    与 ``FileCredentialResolver`` 同构的三个窄只读面（``token_for`` /
    ``paris_credentials_for`` / ``resolve``），返回测试合成 DTO/key。
    """

    def __init__(self) -> None:
        self.mercado_calls: list[str] = []
        self.paris_calls: list[str] = []
        self.ai_calls: list[str] = []

    def token_for(self, credential_ref: str) -> MercadoToken:
        self.mercado_calls.append(credential_ref)
        return _mercado(expires_at=_FUTURE)

    def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
        self.paris_calls.append(credential_ref)
        return ParisCredential(public_api_key=FAKE_PARIS_PUBLIC)

    def resolve(self, credential_ref: str) -> str:
        self.ai_calls.append(credential_ref)
        return FAKE_AI_KEY

    @property
    def calls(self) -> list[str]:
        return self.mercado_calls + self.paris_calls + self.ai_calls


class _FakeAiTransport:
    """fake OpenAI-compatible transport（记录请求；不联网）。

    ``post_json`` 返回 200 + OpenAI 响应形状（``choices[0].message.content`` 为
    proposal 文档的 JSON 文本）；与 ``OpenAICompatibleProvider`` 的
    ``HttpTransport`` Port 同形。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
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
        assert self.proposal_doc is not None, "fake ai transport requires a proposal"
        body = json.dumps(
            {"choices": [{"message": {"content": json.dumps(
                self.proposal_doc, ensure_ascii=False)}}]},
            ensure_ascii=False,
        ).encode("utf-8")
        return TransportResponse(status=200, body=body)


def _viewer_ctx() -> ExecutionContext:
    """Viewer 只读执行上下文（只读查询面；写命令需更高能力）。"""
    return ExecutionContext(
        actor="reader", source=Source.WEB,
        capabilities=["read", "channel.sync"],
        request_id="req-channel-composition-0001",
    )


def _synthetic_png() -> bytes:
    """Pillow 内存生成合成 PNG（测试例外允许的合成媒体；非真实图片内容）。"""
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (8, 8), (18, 34, 56)).save(buffer, format="PNG")
    return buffer.getvalue()


def _build_default(
    runtime: object,
    *,
    profile: object | None = None,
    resolver: object | None = None,
    mercado_transport: object | None = None,
    ai_transport: object | None = None,
) -> object:
    """构造完整真实 ``ChannelApiServices``（默认 seam = 真实装配）。"""
    return build_channel_api_services(
        runtime,  # type: ignore[arg-type]
        ai_profile=profile if profile is not None else _ai_profile(),
        credential_resolver=resolver,
        mercado_transport=mercado_transport,
        ai_transport=ai_transport,
    )


# ---------------------------------------------------------------------------
# 1. 导入纪律与窄工厂边界
# ---------------------------------------------------------------------------


def test_channel_composition_import_is_side_effect_free(tmp_path) -> None:
    """隔离子进程导入验证：零 env/文件/网络副作用，不拉入重依赖/渠道包。"""
    src = str(Path(__file__).resolve().parents[1] / "src")
    script = (
        "import os, sys, threading;"
        " env_before = dict(os.environ);"
        " modules_before = set(sys.modules);"
        " import importlib;"
        " module = importlib.import_module('commerce_ops.cli.channel_composition');"
        " assert env_before == dict(os.environ), 'env changed on import';"
        " assert threading.active_count() == 1, 'thread started on import';"
        " assert callable(module.build_channel_api_services);"
        " assert callable(module.default_upload_id_factory);"
        " assert callable(module.default_run_id_factory);"
        " assert 'commerce_ops.cli.bootstrap' not in sys.modules;"
        " assert 'commerce_ops.cli.worker_composition' not in sys.modules;"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'mercado_ops' not in sys.modules and 'paris_ops' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " third = {name for name in set(sys.modules) - modules_before"
        "          if not name.startswith('commerce_ops')"
        "          and name.split('.')[0] not in sys.stdlib_module_names"
        "          and not name.startswith('_')};"
        " assert third == set(), f'third-party imported: {third}';"
        " print('import-ok')"
    )
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTHON")
        and not key.startswith("COMMERCE_OPS_")
        and key not in ("VIRTUAL_ENV", "PYTHONHOME")
    }
    clean_env.update(
        {
            "PYTHONPATH": src,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": os.environ.get("PATH", ""),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout


def test_build_requires_an_opened_runtime(tmp_path) -> None:
    """窄工厂边界：非已打开 ``Runtime``（含 None/任意对象）→ TypeError。"""
    with pytest.raises(TypeError):
        build_channel_api_services(None, ai_profile=_ai_profile())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        build_channel_api_services(object(), ai_profile=_ai_profile())  # type: ignore[arg-type]


def test_build_rejects_non_frozen_ai_profile(tmp_path) -> None:
    """``ai_profile`` 非冻结 ``ProfileSnapshot`` → 稳定 ConfigurationError。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    config, runtime = _init_root(tmp_path)
    with pytest.raises(ConfigurationError) as exc_info:
        build_channel_api_services(runtime, ai_profile=object())  # type: ignore[arg-type]
    assert exc_info.value.details["field"] == "ai_profile"
    assert exc_info.value.details["reason"] == "dependency_invalid"


def test_build_rejects_unusable_credential_resolver_shape(tmp_path) -> None:
    """注入 resolver 缺任一窄只读接口（Mercado/Paris/AI）→ 稳定 ConfigurationError。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    config, runtime = _init_root(tmp_path)

    class _BrokenResolver:
        def token_for(self, credential_ref: str) -> MercadoToken:  # pragma: no cover
            return _mercado()

    with pytest.raises(ConfigurationError) as exc_info:
        build_channel_api_services(
            runtime, ai_profile=_ai_profile(), credential_resolver=_BrokenResolver()
        )
    assert exc_info.value.details["field"] == "credential_resolver"
    assert exc_info.value.details["reason"] == "dependency_invalid"
    assert set(exc_info.value.details["missing"]) == {
        "paris_credentials_for", "resolve"}


# ---------------------------------------------------------------------------
# 2. 完整真实对象图（bundle 类型 + 逐字段 Web Protocol；真实仓库/门禁/Adapter）
# ---------------------------------------------------------------------------


def test_full_bundle_satisfies_web_protocol_field_by_field(tmp_path) -> None:
    """返回 ``ChannelApiServices``：十字段 + clock 逐字段满足 Web Router Protocol
    （与 ``web.app._validate_channel_composition`` 同一词表）。"""
    config, runtime = _init_root(tmp_path)
    bundle = _build_default(runtime)
    from commerce_ops.web.api import ChannelApiServices
    from commerce_ops.web.api.channel import (
        ChannelAccountCheckService,
        ChannelAiSuggestionService,
        ChannelCatalogService,
        ChannelClock,
        ChannelCommandProtocol,
        ChannelListingLiveQueryService,
        ChannelMediaPreparationService,
        ChannelPlanChecksService,
        ChannelQueryProtocol,
        PlanPayloadComposer,
    )

    assert isinstance(bundle, ChannelApiServices)
    for field, protocol in (
        ("query", ChannelQueryProtocol),
        ("commands", ChannelCommandProtocol),
        ("account_checks", ChannelAccountCheckService),
        ("live_queries", ChannelListingLiveQueryService),
        ("catalog", ChannelCatalogService),
        ("plan_checks", ChannelPlanChecksService),
        ("payload_composer", PlanPayloadComposer),
        ("ai", ChannelAiSuggestionService),
        ("media_preparation", ChannelMediaPreparationService),
    ):
        assert isinstance(getattr(bundle, field, None), protocol), field
    assert bundle.media_preparation is not None
    assert isinstance(bundle.clock, ChannelClock)


def test_production_composition_object_graph_from_runtime(tmp_path) -> None:
    """真实 Runtime → 完整真实对象图（复用同一 store/门禁/database/Adapter 注册表）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.bridge import ChannelAdapterBridge
    from commerce_ops.adapters.channel.credential_injection import (
        MercadoStringTokenProvider,
    )
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter
    from commerce_ops.adapters.channel.production_support import (
        ChannelAccountReader,
        ChannelAdapterRegistry,
        CurrentPriceReader,
        ProductCoreHeroSelectionChecker,
    )
    from commerce_ops.adapters.inventory.channel_availability import (
        InventoryAvailabilityAdapter,
    )
    from commerce_ops.adapters.product_core.channel_media_selection import (
        ProductCorePlanMediaSelectionResolver,
    )
    from commerce_ops.application.channel.media_preparation_service import (
        ChannelMediaPreparationService,
    )
    from commerce_ops.application.channel.plan_checks import ChannelPlanChecksService
    from commerce_ops.application.channel.services import (
        ChannelCommandService,
        ChannelQueryService,
    )
    from commerce_ops.infrastructure.sqlite import (
        SQLiteChannelMediaUploadRepository,
        SQLiteChannelPriceRepository,
        SQLiteChannelStore,
        SQLiteHeroVersionRepository,
        SQLiteObservedSnapshotRepository,
        SQLiteSkuRegistryRepository,
    )
    from commerce_ops.infrastructure.sqlite.allocation_repository import (
        SQLiteChannelAllocationRepository,
    )

    config, runtime = _init_root(tmp_path)
    profile = _ai_profile(parameters={
        "temperature": 0.2, "max_completion_tokens": 1536, "reasoning": {"effort": "low"},
    })
    bundle = _build_default(runtime, profile=profile)

    # —— 本地查询/命令：同一 channel_store 与同一维护门禁 ——
    assert isinstance(bundle.query, ChannelQueryService)
    assert isinstance(bundle.commands, ChannelCommandService)
    assert bundle.query._store is runtime.channel_store
    assert isinstance(bundle.query._store, SQLiteChannelStore)
    assert bundle.commands._store is runtime.channel_store
    assert bundle.commands._write_gate is runtime.maintenance_gate

    # Listing copy uses the same account/catalog/AI wiring but a text-only formal
    # projection; packaging lookup and SKU resolution are read-only dependencies.
    from commerce_ops.application.channel.listing_copy import ChannelListingCopyService
    assert isinstance(bundle.optional_attributes._copy_service, ChannelListingCopyService)
    assert bundle.optional_attributes._copy_service._inputs._source_descriptions is None
    assert bundle.optional_attributes._copy_service._packaging is runtime.sales_packaging
    assert bundle.optional_attributes._copy_service._profile.parameters == {
        "temperature": 0.7, "max_completion_tokens": 1536, "reasoning": {"effort": "low"},
    }
    assert "top_p" not in bundle.optional_attributes._copy_service._profile.parameters
    assert bundle.optional_attributes._profile.parameters == profile.parameters

    # —— account_checks/catalog/live_queries = 同一 ChannelReadServices ——
    assert bundle.account_checks is bundle.live_queries
    assert bundle.live_queries is bundle.catalog
    read_services = bundle.account_checks
    snapshot_store = read_services._snapshot_store
    assert isinstance(snapshot_store, SQLiteObservedSnapshotRepository)
    assert snapshot_store._database is runtime.database
    # 同一双渠道 Adapter 注册表（Paris 只读面包装同一 router）。
    adapters = read_services._adapters
    assert set(adapters) == {Channel.MERCADO_LIBRE, Channel.PARIS}
    assert isinstance(adapters[Channel.MERCADO_LIBRE], MercadoChannelAdapterBridge)
    paris_read_bridge = adapters[Channel.PARIS]
    assert isinstance(paris_read_bridge, ChannelAdapterBridge)
    paris_router = paris_read_bridge._adapter
    assert isinstance(paris_router, ParisAccountRouter)

    # —— plan_checks：全真实只读依赖 + 同一 Adapter 注册表 ——
    checks = bundle.plan_checks
    assert isinstance(checks, ChannelPlanChecksService)
    assert isinstance(checks._accounts, ChannelAccountReader)
    assert isinstance(checks._accounts._accounts, SQLiteChannelStore)
    assert isinstance(checks._prices, CurrentPriceReader)
    assert isinstance(checks._prices._prices, SQLiteChannelPriceRepository)
    assert checks._prices._prices._database is runtime.database
    assert isinstance(checks._heroes, ProductCoreHeroSelectionChecker)
    assert isinstance(checks._heroes._skus, SQLiteSkuRegistryRepository)
    assert checks._heroes._skus._database is runtime.database
    assert checks._heroes._heroes is runtime.hero_versions
    assert isinstance(checks._inventory, InventoryAvailabilityAdapter)
    assert checks._inventory._ledger is runtime.inventory_ledger
    assert checks._sku_eligibility is checks._inventory
    assert checks._inventory._revision_metadata is runtime.revision_metadata_repository
    assert checks._inventory._products._repository is runtime.revision_files
    assert checks._inventory._sku_registry is checks._heroes._skus
    assert isinstance(
        checks._inventory._allocations, SQLiteChannelAllocationRepository)
    assert checks._inventory._allocations._database is runtime.database
    assert isinstance(checks._resolver, ChannelAdapterRegistry)
    # 同一注册表：plan_checks 的 Paris Adapter 与只读面包装的是同一 router 实例。
    assert checks._resolver._adapters[Channel.PARIS] is paris_router
    mercado_bridge = adapters[Channel.MERCADO_LIBRE]
    assert checks._resolver._adapters[Channel.MERCADO_LIBRE] is mercado_bridge
    # 与 Worker 窄面同一结构（Mercado real bridge；Paris real router）。
    assert isinstance(mercado_bridge, MercadoChannelAdapterBridge)
    assert isinstance(paris_router, ParisAccountRouter)
    token_provider = mercado_bridge._adapter._token_provider
    assert isinstance(token_provider, MercadoStringTokenProvider)
    assert token_provider._resolver is paris_router._resolver  # 单一统一 resolver

    # —— media_preparation：真实选择/落账/上传链 ——
    media = bundle.media_preparation
    assert isinstance(media, ChannelMediaPreparationService)
    selection_resolver = media._resolver
    assert isinstance(
        selection_resolver, ProductCorePlanMediaSelectionResolver)
    assert selection_resolver._products.__class__.__name__ == "_InventoryWorkspaceSkuOverlay"
    assert selection_resolver._products is not None
    assert selection_resolver._heroes is runtime.hero_versions
    assert isinstance(selection_resolver._heroes, SQLiteHeroVersionRepository)
    assert isinstance(media._repository, SQLiteChannelMediaUploadRepository)
    assert media._repository._database is runtime.database
    # 上传路由同时注册 Mercado + Paris 上传器（同一账号 reader / blob source）。
    from commerce_ops.adapters.channel.media_upload_router import (
        ChannelMediaUploadRouter,
    )
    from commerce_ops.adapters.channel.mercado_media_upload import (
        MercadoMediaUploader,
    )
    from commerce_ops.adapters.channel.paris_account_media_upload import (
        ParisAccountMediaUploader,
    )

    router = media._uploader
    assert isinstance(router, ChannelMediaUploadRouter)
    # 路由账号解析面 = 同一 ChannelAccountReader（plan_checks 账号面；bound 方法
    # 只取 __self__ 做身份断言）。
    assert router._account_reader.__self__ is checks._accounts
    uploaders = dict(router._uploaders)
    assert set(uploaders) == {Channel.MERCADO_LIBRE, Channel.PARIS}
    mercado_uploader = uploaders[Channel.MERCADO_LIBRE]
    paris_uploader = uploaders[Channel.PARIS]
    assert isinstance(mercado_uploader, MercadoMediaUploader)
    assert isinstance(paris_uploader, ParisAccountMediaUploader)
    blob_source = mercado_uploader._blob_source
    assert paris_uploader._blob_source is blob_source  # 共享同一内容寻址 Source
    assert blob_source._repository is runtime.media_blob_files
    from commerce_ops.infrastructure.media import PillowGalleryImageProbe

    assert isinstance(blob_source._probe, PillowGalleryImageProbe)

    # —— payload_composer 复用同一 media_preparation（inspect 只读面） ——
    from commerce_ops.adapters.channel.production_payload import (
        ProductionPlanPayloadComposer,
    )

    composer = bundle.payload_composer
    assert isinstance(composer, ProductionPlanPayloadComposer)
    assert composer._media is media

    # —— ai：真实 AiService 链 + 注入冻结 profile（同一对象，非重解析） ——
    assert isinstance(bundle.ai._profile, ProfileSnapshot)
    assert bundle.ai._profile is profile


# ---------------------------------------------------------------------------
# 3. 构造零 IO / 零凭证解析 / 零网络；只读查询不发送
# ---------------------------------------------------------------------------


def test_build_rejects_unusable_transport_and_clock_seams(tmp_path) -> None:
    """坏 seam（AI transport 缺 ``post_json`` / clock 无 ``now``）→ 稳定
    ``ConfigurationError`` fail-closed（不回显输入值）。"""
    from commerce_ops.application.contracts.errors import ConfigurationError

    config, runtime = _init_root(tmp_path)

    # OpenAICompatibleProvider 构造要求 post_json 面 → 装配阶段 ConfigurationError。
    with pytest.raises(ConfigurationError) as exc_info:
        build_channel_api_services(
            runtime,
            ai_profile=_ai_profile(),
            ai_transport=object(),  # type: ignore[arg-type]
        )
    assert exc_info.value.details["field"] == "channel_services"
    assert exc_info.value.details["reason"] == "dependency_invalid"
    # clock 无 now 面（装配需取 .now）→ 同样 ConfigurationError。
    with pytest.raises(ConfigurationError):
        build_channel_api_services(
            runtime,
            ai_profile=_ai_profile(),
            clock=object(),  # type: ignore[arg-type]
        )


def test_default_resolver_construction_is_zero_io_without_secrets_root(
    tmp_path,
) -> None:
    """默认 resolver（真实 FileCredentialResolver）在**不存在**的 secrets_root 上
    构造成功：零文件读/零目录创建。"""
    config, runtime = _init_root(tmp_path)
    assert not os.path.exists(config.secrets_root)
    bundle = _build_default(runtime)
    assert bundle.query is not None
    assert not os.path.exists(config.secrets_root)  # 构造从不创建 secrets 根


def test_construction_is_zero_io_zero_credential_zero_network(tmp_path) -> None:
    """注入可记录 resolver + fake transport：构造期不解析任何 credential_ref、
    不读取 secret、不发网络请求；resolver/transport 零调用。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport()  # 无应答：一旦被调用即测试失败
    ai_transport = _FakeAiTransport()
    ai_transport.proposal_doc = {"terms": ["uno"]}
    bundle = _build_default(
        runtime,
        resolver=spy,
        mercado_transport=transport,
        ai_transport=ai_transport,
    )
    assert bundle.ai is not None and bundle.media_preparation is not None
    assert spy.calls == []
    assert transport.calls == []
    assert ai_transport.calls == []


def test_read_only_local_query_never_sends_nor_reads_credentials(tmp_path) -> None:
    """只读本地查询（空库 list_accounts）零发送：不读取凭证、不调用渠道/媒体/AI。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport()
    ai_transport = _FakeAiTransport()
    ai_transport.proposal_doc = {"terms": ["uno"]}
    bundle = _build_default(
        runtime,
        resolver=spy,
        mercado_transport=transport,
        ai_transport=ai_transport,
    )
    accounts = bundle.query.list_accounts(_viewer_ctx())
    assert isinstance(accounts, tuple)
    assert len(accounts) == 0
    assert spy.calls == [] and transport.calls == [] and ai_transport.calls == []
    # 媒体仓库零行（构造与查询都不产生任何 claim）。
    rows = bundle.media_preparation._repository
    from commerce_ops.application.channel.media_preparation import (
        ChannelMediaUploadRepository,
    )

    assert isinstance(rows, ChannelMediaUploadRepository)
    assert rows.find_content(channel_account_key="acct-none", sha256="0" * 64) is None


# ---------------------------------------------------------------------------
# 4. 双渠道真实分派（同一 ChannelReadServices；Mercado/Paris 各自规则单一来源）
# ---------------------------------------------------------------------------


def test_mercado_account_check_dispatches_once_with_credentials_only_on_call(
    tmp_path,
) -> None:
    """Mercado 账号检查经真实 read services：恰一次凭证解析 + 恰一次 HTTP；
    Authorization 只在请求时进入 header；错误面不回显 ref/token。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport(
        responses=[
            (200, {"content-type": "application/json"},
             {"id": 4321, "nickname": "tienda"})
        ]
    )
    bundle = _build_default(
        runtime, resolver=spy, mercado_transport=transport
    )
    result = bundle.account_checks.check(
        _account(Channel.MERCADO_LIBRE, "ml_main")
    )
    assert result.ok is True and result.authorized is True
    assert spy.mercado_calls == ["ml_main"]  # 恰一次按 ref 解析
    assert len(transport.calls) == 1  # 恰一次 HTTP
    headers = transport.calls[0]["headers"]
    assert headers["authorization"] == f"Bearer {FAKE_ML_ACCESS}"
    assert FAKE_ML_ACCESS not in repr(spy)
    assert "ml_main" not in str(result.to_public())


def test_paris_dispatch_fails_closed_before_any_io(tmp_path) -> None:
    """Paris 只读面包装的是**同一** ParisAccountRouter：账号门禁（缺 HTTPS
    public_base_url）在任何凭证解析/网络之前稳定 fail-closed（记录 resolver 零
    调用；transport 零调用）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.application.contracts.errors import ConfigurationError
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport()
    bundle = _build_default(
        runtime, resolver=spy, mercado_transport=transport
    )
    with pytest.raises(ConfigurationError) as exc_info:
        bundle.account_checks.check(
            _account(
                Channel.PARIS, "pa_any",
                config_profile={"pais": "CL"},
            )
        )
    assert exc_info.value.details["field"] == "public_base_url"
    assert spy.calls == [] and transport.calls == []


def test_live_query_dispatches_once_without_auto_retry(tmp_path) -> None:
    """单 Listing 实时查询走**同一** read services：渠道失败（5xx）恰一次 HTTP、
    不自动重试，归一为 failed + 无历史（从未成功过）；快照仓库为真实 SQLite
    仓库（成功保存语义由既有 read-services/快照单元覆盖，本测试不重复造数）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.application.channel.listings import (
        ChannelListing,
        ListingLifecycleStatus,
        ListingMember,
    )
    from commerce_ops.application.channel.snapshots import QueryStatus
    from commerce_ops.infrastructure.sqlite import SQLiteObservedSnapshotRepository
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport(
        responses=[(500, {"content-type": "application/json"}, {})]
    )
    bundle = _build_default(
        runtime, resolver=spy, mercado_transport=transport
    )
    account = _account(Channel.MERCADO_LIBRE, "ml_live", key="ml-live-account-01")
    member = ListingMember(
        member_key="mem-rojas-0001",
        product_key="prod-rojas",
        variant_key="var-rojas-0001",
        internal_sku="sku-rojas-0001",
    )
    listing = ChannelListing(
        listing_key="lst-pln-live",
        channel=Channel.MERCADO_LIBRE,
        channel_account_key=account.channel_account_key,
        listing_mode="one_listing_with_variations",
        members=(member,),
        product_key="prod-rojas",
        source_revision_id="rev-rojas-0001",
        created_from_plan_id="pln-live",
        created_by="bob",
        created_at=_dt.datetime(2026, 1, 1, tzinfo=timezone.utc),
        lifecycle_status=ListingLifecycleStatus.ACTIVE,
        external_listing_id="MLC1",
    )
    # 快照仓库 = 同一真实 SQLite 仓库（最近成功快照的真实落库语义由既有
    # read-services/快照单元覆盖；此处只核验组合注入的是真实实现）。
    assert isinstance(bundle.live_queries._snapshot_store,
                      SQLiteObservedSnapshotRepository)
    assert bundle.live_queries._snapshot_store._database is runtime.database
    result = bundle.live_queries.query(account, listing)
    assert result.query_status is QueryStatus.FAILED  # 5xx 不确定：失败 + 不伪装
    assert result.snapshot is None  # 从未成功过 → 无历史（绝不伪装实时）
    assert result.failure is not None
    assert len(transport.calls) == 1  # 恰一次尝试，不自动重试
    assert spy.mercado_calls == ["ml_live"]  # 凭证只在实时调用时按账号解析恰一次
    assert "ml_live" not in str(result.failure.to_public())
    assert "MLC1" not in str(result.failure.to_public())


# ---------------------------------------------------------------------------
# 5. AI 建议：构造零凭证解析/远端；调用才解析 key 与访问远端（恰一次、不重试）
# ---------------------------------------------------------------------------


def test_ai_suggestion_only_resolves_and_sends_on_explicit_call(tmp_path) -> None:
    """AI 建议服务：构造期零凭证解析/零远端访问；实际调用才读取 key（恰一次）并
    访问远端（恰一次 POST、Bearer 进入 header），返回已校验搜索词；不重试。"""
    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    ai_transport = _FakeAiTransport()
    ai_transport.proposal_doc = {"terms": ["deportivas", "compresion"]}
    bundle = _build_default(
        runtime, resolver=spy, ai_transport=ai_transport
    )
    assert spy.ai_calls == [] and ai_transport.calls == []
    terms = bundle.ai.suggest_category_search_terms(
        _account(Channel.MERCADO_LIBRE, "ml_ai"),
        "calzas rojas",
    )
    assert terms == ("deportivas", "compresion")
    assert spy.ai_calls == ["ai-channel-ref-0001"]  # 恰一次按 profile ref 解析
    assert len(ai_transport.calls) == 1  # 恰一次 POST（不重试）
    headers = ai_transport.calls[0]["headers"]
    assert headers["Authorization"] == f"Bearer {FAKE_AI_KEY}"
    # 只输出短搜索词文本（无类目 ID / 价格 / 库存 / 发布决定）。
    assert all(isinstance(term, str) and 0 < len(term) <= 200 for term in terms)


# ---------------------------------------------------------------------------
# 6. 显式媒体准备才上传（真实上传链只在上传调用时刻读凭证/媒体/访问渠道）
# ---------------------------------------------------------------------------


def test_media_upload_only_happens_on_explicit_upload_call(tmp_path) -> None:
    """真实媒体上传链（账号 reader + ContentAddressedMediaBlobSource + 真实 Pillow
    probe + 真实 MeliClient）：构造与本地路径零读取/零发送；显式上传调用才恰一次
    读凭证 + 恰一次渠道 POST（Authorization 进入 header）→ READY + 外部 id。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.media_upload_router import (
        ChannelMediaUploadRouter,
    )
    from commerce_ops.application.channel.media_preparation import UploadStatus
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    # 真实账号落库（Mercado；记录 resolver 提供凭证）——
    account_key = "ml-media-account-01"
    runtime.channel_store.save_account(
        _account(Channel.MERCADO_LIBRE, "ml-media-cred-01", key=account_key)
    )
    # 真实内容寻址 blob 落库（合成 Pillow PNG bytes；probe 须真实解码）。
    image_bytes = _synthetic_png()
    digest = runtime.media_blob_files.put(image_bytes)
    assert digest == hashlib.sha256(image_bytes).hexdigest()

    spy = _RecordingResolver()
    transport = FakeHttpTransport(
        responses=[(200, {"content-type": "application/json"},
                    {"id": VALID_PICTURE_ID})]
    )
    bundle = _build_default(
        runtime, resolver=spy, mercado_transport=transport
    )
    # 构造后零凭证读取 / 零渠道访问 / 零媒体读取。
    assert spy.calls == [] and transport.calls == []
    router = bundle.media_preparation._uploader
    assert isinstance(router, ChannelMediaUploadRouter)
    outcome = router.upload(
        channel_account_key=account_key, media_id=digest, sha256=digest,
    )
    assert outcome.status is UploadStatus.READY
    assert outcome.external_picture_id == VALID_PICTURE_ID
    assert spy.mercado_calls == ["ml-media-cred-01"]  # 恰一次按账号 ref 解析
    assert len(transport.calls) == 1  # 恰一次 POST（不自动重试）
    headers = transport.calls[0]["headers"]
    assert headers["authorization"] == f"Bearer {FAKE_ML_ACCESS}"
    assert VALID_PICTURE_ID not in str(bundle.media_preparation)
    # 后续只读本地查询仍零发送（不因上传成功缓存/重发：仍只有上传那一次 POST）。
    assert bundle.query.list_accounts(_viewer_ctx())[0].channel_account_key \
        == account_key
    assert len(transport.calls) == 1 and len(spy.calls) == 1


def test_media_prepare_fails_closed_before_any_upload_side_effect(tmp_path) -> None:
    """显式 ``prepare`` 只在媒体选择解析成功后上传；源 Revision 缺失（本临时根无
    任何 Revision）在任何上传/凭证解析/网络之前以 ``NotFoundError`` fail-closed
    （绝不静默跳过、绝不半上传）。"""
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.application.channel.plans import (
        ListingContent,
        ListingMode,
        ListingPlan,
        PlanMember,
    )
    from commerce_ops.application.contracts.errors import NotFoundError
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    config, runtime = _init_root(tmp_path)
    spy = _RecordingResolver()
    transport = FakeHttpTransport()
    bundle = _build_default(
        runtime, resolver=spy, mercado_transport=transport
    )
    now = _dt.datetime(2026, 1, 1, tzinfo=timezone.utc)
    member = PlanMember(
        internal_sku="sku-std-0001", variant_key="var-sku-std-0001",
        price_clp=15990,
    )
    content = ListingContent(
        category_id="MLC00000",
        title="Calzas rojas de compresión",
        description="descripción",
        attributes={"COLOR": "rojo"},
    )
    plan = ListingPlan(
        plan_id="pln-draft-media-01",
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="ml-media-account-01",
        product_key="prod-rojas",
        source_revision_id="rev-missing-0001",
        listing_mode=ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(member,),
        content=content,
        account_config_snapshot={},
        adapter_version="mercado-v2-0001",
        rules_version="channel-rules-0001",
        schema_version="listing-plan-0001",
        created_by="bob",
        created_at=now,
        hero_version_refs=("hero-missing-0001",),
    )
    # 无渠道/媒体/凭证副作用之前即解析阻断（Revision 缺失 → NotFoundError）。
    with pytest.raises(NotFoundError):
        bundle.media_preparation.prepare(plan)
    assert spy.calls == [] and transport.calls == []


def test_default_upload_id_factory_is_unique_and_token_shaped() -> None:
    """默认 upload_id 工厂：**同一 ``now``** 连续/重复调用也唯一（uuid4 后缀独立
    保证，不依赖时钟精度、不 sleep、不随机碰撞重试）；每个值满足既有不透明 token
    规则且带可读前缀/时间 + 32 位 hex 唯一后缀。"""
    fixed = _dt.datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = default_upload_id_factory(fixed)
    second = default_upload_id_factory(fixed)
    assert first != second  # 同一 now 两次调用 → 不同合法 ID（确定性反例）
    many = {default_upload_id_factory(fixed) for _ in range(2000)}
    assert len(many) == 2000  # 同一 now 批量调用全唯一（无碰撞重试）
    for value in (first, second, *many):
        assert _OPAQUE_TOKEN_RE.fullmatch(value) is not None
        assert value.startswith("ch-up-")
        _assert_factory_token_shape(value, prefix="ch-up-")


def test_default_run_id_factory_is_unique_and_token_shaped() -> None:
    """默认 run_id 工厂：同一 ``now`` 连续调用也唯一且每次合法（可读前缀/时间 +
    uuid4 后缀）；输出为 AI run_id 合法 token（无空白）。"""
    fixed = _dt.datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = default_run_id_factory(fixed)
    second = default_run_id_factory(fixed)
    assert first != second
    many = {default_run_id_factory(fixed) for _ in range(2000)}
    assert len(many) == 2000
    for value in (first, second, *many):
        assert _OPAQUE_TOKEN_RE.fullmatch(value) is not None
        assert " " not in value
        assert value.startswith("ch-ai-")
        _assert_factory_token_shape(value, prefix="ch-ai-")


def _assert_factory_token_shape(value: str, *, prefix: str) -> None:
    """校验工厂输出形状：前缀 + 20 位 UTC 时间戳 + ``-`` + 32 位小写 hex。

    只做结构断言（不回显/固定任何随机值），锁定可读时间与 uuid4 后缀同时存在。
    """
    tail = value[len(prefix):]
    timestamp, separator, suffix = tail.rpartition("-")
    assert separator == "-"
    assert len(timestamp) == 20 and timestamp.isdigit()
    assert len(suffix) == 32
    int(suffix, 16)  # 32 位 hex（值不回显）
