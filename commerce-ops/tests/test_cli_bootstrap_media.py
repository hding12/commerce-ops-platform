"""S7-01 A2 Media 生产组合定向测试（``cli.media_composition`` + bootstrap media 组）。

范围与边界（覆盖 S7-01 A2 验收标准）：

- ``cli.media_composition.build_media_api_services`` 从真实 ``Runtime``（初始化
  的临时数据根）构造**字段完整**的 ``web.api.MediaApiServices``：六字段全部为真实
  生产 Application 服务（DetailMediaService / GalleryUploadService /
  GalleryQueryService / HeroQueryService / HeroMutationService /
  MediaWorkspaceQueryService），不使用 fake / None / unconditional allow checker；
  detail 提交器为 ``MutationExecutor``，其 ``precondition_checker`` 为真实
  ``DetailMediaPreconditionChecker``；Gallery/Hero/Workspace 复用同一 Runtime 的
  数据库与文件仓库单例（身份断言）。
- 六字段逐一通过既有 Router runtime Protocol 校验（与 ``web.app`` 组合校验同词表）；
  构造零 IO/env/secrets/网络副作用、不创建锁文件、不绕过
  ``MAINTENANCE_READ_ONLY``。
- ``Runtime.web_dependencies`` 未显式注入 ``media_services`` 时**默认装配真实
  bundle**；显式合法注入仍可覆盖；media 已从 ``require_all_groups`` 缺组错误中
  移除。inventory 组同样为真实默认装配。S7-01ae 起 intake/channel 也已有生产
  组合实现，陈旧阻塞符号表 ``web_group_blockers`` 已整体删除（不允许空成功），
  缺组错误不再携带/声称“生产实现缺失”的 ``blockers`` 诊断——四组完整性要求不
  放宽（``require_all_groups=True`` 缺组仅 intake/channel，仍稳定 fail-closed）。
- ``create_app`` 用默认依赖时媒体页面与五个媒体 API Router 完整注册（openapi 路径
  + 真实端点行为），inventory 随默认装配给出、intake/channel 整组关闭不受影响。

测试只用 ``tmp_path`` 显式临时数据根与合成身份；不读取/写入任何正式运行态或
secrets。
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.media.detail_precondition import (
    DetailMediaPreconditionChecker,
)
from commerce_ops.application.media.detail_service import DetailMediaService
from commerce_ops.application.media.gallery_service import (
    GalleryQueryService,
    GalleryUploadService,
)
from commerce_ops.application.media.hero_query_service import HeroQueryService
from commerce_ops.application.media.hero_service import HeroMutationService
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceQueryService,
)
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.system import SystemRuntimeMode
from commerce_ops.application.system.users import UserAccount
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.cli.media_composition import build_media_api_services
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.media.image_probe import PillowGalleryImageProbe
from commerce_ops.infrastructure.sqlite.gallery_mutation_submitter import (
    SQLiteGalleryMutationSubmitter,
)
from commerce_ops.infrastructure.sqlite.gallery_repository import (
    SQLiteProductGalleryRepository,
)
from commerce_ops.infrastructure.sqlite.hero_mutation_submitter import (
    SQLiteHeroMutationSubmitter,
)
from commerce_ops.infrastructure.sqlite.hero_repository import (
    SQLiteHeroVersionRepository,
)
from commerce_ops.infrastructure.sqlite.media_mutation_ledger import (
    SQLiteMediaMutationLedger,
)

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_CSRF = "media-composition-test-csrf-0123456789abcdef"
_KEY = "cal-0001"
_MEDIA_ROOT = f"/products/{_KEY}/media"
_MEDIA_SECTION = f"{_MEDIA_ROOT}/gallery"
_GALLERY_LIST = f"/api/v1/products/{_KEY}/gallery"
_WORKSPACE = f"/api/v1/products/{_KEY}/media-workspace"


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _config(tmp_path, name: str = "root") -> RuntimeConfig:
    """一个显式临时数据根配置（data/secrets 分置、绝不嵌套）。"""
    return RuntimeConfig(
        data_root=str(tmp_path / f"{name}-data"),
        secrets_root=str(tmp_path / f"{name}-secrets"),
    )


def _account(username: str, role: Role) -> UserAccount:
    return UserAccount(
        username=username,
        role=role,
        enabled=True,
        created_at=_T0,
        created_by="media-composition-test",
        updated_at=_T0,
        updated_by="media-composition-test",
    )


def _seeded_runtime(tmp_path) -> "bootstrap.Runtime":
    """初始化数据根并打开真实 Runtime；预置 alice(viewer)/bob(editor) 用户。"""
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    runtime.user_repository.add(_account("alice", Role.VIEWER))
    runtime.user_repository.add(_account("bob", Role.EDITOR))
    return runtime


def _router_protocols():
    """六字段 Router runtime Protocol 词表（惰性导入 web 模块；同 create_app）。"""
    from commerce_ops.web.api.media_detail import DetailMediaActionService
    from commerce_ops.web.api.media_gallery import (
        GalleryQueryService as GalleryQueryProtocol,
    )
    from commerce_ops.web.api.media_gallery import (
        GalleryUploadService as GalleryUploadProtocol,
    )
    from commerce_ops.web.api.media_hero import HeroQueryProtocol
    from commerce_ops.web.api.media_hero_actions import HeroMutationActionService
    from commerce_ops.web.api.media_workspace import WorkspaceQueryProtocol

    return (
        ("detail_action", DetailMediaActionService),
        ("gallery_upload", GalleryUploadProtocol),
        ("gallery_query", GalleryQueryProtocol),
        ("hero_query", HeroQueryProtocol),
        ("hero_mutation", HeroMutationActionService),
        ("workspace_query", WorkspaceQueryProtocol),
    )


# ---------------------------------------------------------------------------
# 1. 导入零副作用 / 真实 bundle 字段完整
# ---------------------------------------------------------------------------


def test_media_composition_module_import_has_zero_env_file_network_side_effects(
    tmp_path,
) -> None:
    """隔离子进程验证：导入 bootstrap + media_composition 不拉入 web/FastAPI。"""
    src = str(Path(__file__).resolve().parents[2] / "src")
    script = (
        "import sys;"
        " import commerce_ops.cli.bootstrap as b;"
        " import commerce_ops.cli.media_composition as m;"
        " assert callable(m.build_media_api_services);"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " assert 'httpx' not in sys.modules;"
        " print('import-ok')"
    )
    probe_dir = tmp_path / "probe"
    env = {
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.environ.get("PATH", ""),
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout
    assert not probe_dir.exists()


def test_runtime_builds_field_complete_real_media_api_services(tmp_path) -> None:
    """真实 Runtime → 六字段全部为真实生产服务（无 fake/None）。"""
    runtime = _seeded_runtime(tmp_path)
    bundle = build_media_api_services(runtime)
    from commerce_ops.web.api import MediaApiServices

    assert isinstance(bundle, MediaApiServices)
    for field, value in (
        ("detail_action", bundle.detail_action),
        ("gallery_upload", bundle.gallery_upload),
        ("gallery_query", bundle.gallery_query),
        ("hero_query", bundle.hero_query),
        ("hero_mutation", bundle.hero_mutation),
        ("workspace_query", bundle.workspace_query),
    ):
        assert value is not None, field
    assert isinstance(bundle.detail_action, DetailMediaService)
    assert isinstance(bundle.gallery_upload, GalleryUploadService)
    assert isinstance(bundle.gallery_query, GalleryQueryService)
    assert isinstance(bundle.hero_query, HeroQueryService)
    assert isinstance(bundle.hero_mutation, HeroMutationService)
    assert isinstance(bundle.workspace_query, MediaWorkspaceQueryService)
    # detail 提交器 = 通用 MutationExecutor（真实前置检查器，绝不 unconditional allow）
    executor = bundle.detail_action._submitter
    assert isinstance(executor, MutationExecutor)
    assert isinstance(executor._precondition_checker, DetailMediaPreconditionChecker)
    # Gallery/Hero 提交器与解码器均为真实生产实现
    assert isinstance(bundle.gallery_upload._submitter, SQLiteGalleryMutationSubmitter)
    assert isinstance(bundle.gallery_upload._image_probe, PillowGalleryImageProbe)
    assert isinstance(bundle.hero_mutation._submitter, SQLiteHeroMutationSubmitter)
    assert isinstance(bundle.gallery_upload._submitter._ledger, SQLiteMediaMutationLedger)


def test_media_bundle_fields_satisfy_router_runtime_protocols(tmp_path) -> None:
    """六字段逐一通过既有 Router runtime Protocol（与 web.app 组合校验同词表）。"""
    bundle = build_media_api_services(_seeded_runtime(tmp_path))
    for field, protocol in _router_protocols():
        assert isinstance(getattr(bundle, field), protocol), field
    # 构造返回类型非 Runtime → 明确 TypeError（编程错误，非静默）
    with pytest.raises(TypeError):
        build_media_api_services(object())  # type: ignore[arg-type]


def test_media_services_share_runtime_database_and_file_repositories(tmp_path) -> None:
    """Gallery/Hero/Workspace/Detail 复用同一 Runtime 数据库与文件仓库单例。"""
    runtime = _seeded_runtime(tmp_path)
    bundle = build_media_api_services(runtime)
    # 媒体 Blob / Revision 文件仓库与 Runtime 同一实例
    assert bundle.detail_action._media_blobs is runtime.media_blob_files
    assert bundle.gallery_upload._media_blobs is runtime.media_blob_files
    assert bundle.gallery_query._media_blobs is runtime.media_blob_files
    assert bundle.hero_mutation._media_blobs is runtime.media_blob_files
    assert bundle.detail_action._loader is bundle.workspace_query._products._revision_reader
    assert bundle.detail_action._loader._repository is runtime.revision_files
    # Gallery 仓库 / Hero 仓库 / Revision 元数据仓库与 Runtime 同一实例
    assert isinstance(bundle.gallery_query._gallery, SQLiteProductGalleryRepository)
    assert bundle.gallery_query._gallery is runtime.product_gallery
    assert isinstance(bundle.hero_query._repository, SQLiteHeroVersionRepository)
    assert bundle.hero_query._repository is runtime.hero_versions
    assert bundle.hero_mutation._versions is runtime.hero_versions
    assert bundle.workspace_query._metadata is runtime.revision_metadata_repository
    # 维护门禁 / 全局锁 / Journal 与 Runtime 同一实例（Detail 全链路门禁复用）
    assert bundle.detail_action._maintenance_gate is runtime.maintenance_gate
    assert bundle.gallery_upload._maintenance_gate is runtime.maintenance_gate
    executor = bundle.detail_action._submitter
    assert executor._write_lock is runtime.lock
    assert executor._maintenance_gate is runtime.maintenance_gate
    assert executor._journal_repository is runtime.journal_repository
    assert executor._snapshot_repository is runtime.revision_files


def test_composition_construction_has_zero_side_effects(tmp_path) -> None:
    """构造不读 secrets、不启动网络、不建锁文件、不绕过 MAINTENANCE_READ_ONLY。"""
    config = _config(tmp_path)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    lock_path = runtime.data_paths.db_path + ".lock"
    assert not os.path.exists(lock_path)
    build_media_api_services(runtime)
    runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    # secrets_root 从不创建；锁文件只在真正进入锁区间时创建（构造绝不创建）
    assert not os.path.exists(config.secrets_root)
    assert not os.path.exists(lock_path)
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY


# ---------------------------------------------------------------------------
# 2. web_dependencies 默认装配 / 缺组 fail-closed / 显式覆盖
# ---------------------------------------------------------------------------


def test_web_dependencies_defaults_to_real_media_bundle(tmp_path) -> None:
    """未显式注入 media_services → 自动装配真实 bundle；inventory 同样默认装配。"""
    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    kwargs = deps.to_create_app_kwargs()
    from commerce_ops.web.api import InventoryApiServices, MediaApiServices

    assert isinstance(kwargs["media_services"], MediaApiServices)
    assert isinstance(kwargs["media_services"].detail_action, DetailMediaService)
    assert isinstance(kwargs["media_services"].workspace_query, MediaWorkspaceQueryService)
    # inventory 组同样默认装配真实 bundle（非 None/fake；见 test_cli_bootstrap_inventory）
    assert isinstance(kwargs["inventory_services"], InventoryApiServices)
    # 未注入的 intake/channel 保持 None（显式 require_all_groups=False）
    assert kwargs["intake_services"] is None
    assert kwargs["channel_services"] is None
    # 每次调用都得到字段完整的真实 bundle（构造零副作用，可安全重复）
    again = runtime.web_dependencies(require_all_groups=False).to_create_app_kwargs()
    assert isinstance(again["media_services"], MediaApiServices)


def test_web_group_blockers_stale_symbols_removed(tmp_path) -> None:
    """陈旧 ``web_group_blockers`` 阻塞符号表已整体删除（不允许空成功）。

    media/inventory 与 intake/channel 生产组合均已落地（见
    ``test_cli_bootstrap_inventory``），不再有“生产实现缺失”的阻塞符号表；缺组
    诊断也不再携带 blockers（见下方 require_all_groups 测试）。
    """
    assert not hasattr(bootstrap, "web_group_blockers")
    assert "web_group_blockers" not in bootstrap.__all__
    assert not hasattr(bootstrap, "_BLOCKED_GROUP_SYMBOLS")
    blob = f"{bootstrap.__all__}"
    assert _config(tmp_path).data_root not in blob


def test_web_dependencies_require_all_missing_groups_exclude_media(tmp_path) -> None:
    """require_all_groups=True 缺组错误只含 intake/channel（media/inventory 已默认装配）。"""
    runtime = _seeded_runtime(tmp_path)
    with pytest.raises(ConfigurationError) as exc_info:
        runtime.web_dependencies(csrf_secret=_CSRF)
    error = exc_info.value
    assert error.details["reason"] == "unavailable_dependencies"
    assert sorted(error.details["groups"]) == [
        "channel_services",
        "intake_services",
    ]
    assert "media_services" not in error.details["groups"]
    assert "inventory_services" not in error.details["groups"]
    # S7-01ae：诊断不再携带已删除的 blockers（不再声称生产实现缺失）
    assert "blockers" not in error.details
    blob = f"{error} | {error.details}"
    assert _config(tmp_path).data_root not in blob
    # 显式注入 media_services 时其它缺组仍 fail-closed（不因 media 解阻而放宽）
    bundle = build_media_api_services(runtime)
    with pytest.raises(ConfigurationError) as exc_partial:
        runtime.web_dependencies(media_services=bundle, csrf_secret=_CSRF)
    assert exc_partial.value.details["reason"] == "unavailable_dependencies"
    assert sorted(exc_partial.value.details["groups"]) == [
        "channel_services",
        "intake_services",
    ]
    assert "media_services" not in exc_partial.value.details["groups"]
    assert "blockers" not in exc_partial.value.details


def test_web_dependencies_explicit_media_injection_overrides_default(tmp_path) -> None:
    """显式合法注入 media_services 仍可覆盖默认装配（同一对象透传）。"""
    runtime = _seeded_runtime(tmp_path)
    explicit = build_media_api_services(runtime)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        media_services=explicit,
    )
    assert deps.media_services is explicit
    # 显式注入非 MediaApiServices → 既有窄校验 fail-closed（形状不符）
    with pytest.raises(ConfigurationError) as exc:
        runtime.web_dependencies(
            require_all_groups=False, csrf_secret=_CSRF, media_services=object()
        )
    assert exc.value.details["reason"] == "dependency_invalid"
    assert exc.value.details["field"] == "media_services"


# ---------------------------------------------------------------------------
# 3. create_app 媒体路由完整注册（真实 bundle 默认依赖）
# ---------------------------------------------------------------------------


def _build_default_media_app(tmp_path):
    """默认依赖（真实 media/inventory bundle；intake/channel 整组关闭）的 app。"""
    from commerce_ops.web import create_app

    runtime = _seeded_runtime(tmp_path)
    deps = runtime.web_dependencies(
        require_all_groups=False,
        csrf_secret=_CSRF,
        allowed_hosts={"testserver"},
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
    )
    return runtime, create_app(**deps.to_create_app_kwargs())


def test_create_app_registers_media_routes_with_default_real_bundle(tmp_path) -> None:
    """create_app 默认依赖 → 媒体页面与五个 API Router 完整注册。"""
    from fastapi.testclient import TestClient

    runtime, app = _build_default_media_app(tmp_path)
    # openapi：五个媒体 Router 的全部端点路径均已注册
    paths = set(app.openapi()["paths"])
    expected = {
        "/api/v1/products/{product_key}/detail-media/actions",
        "/api/v1/products/{product_key}/gallery",
        "/api/v1/products/{product_key}/gallery/{sha256}",
        "/api/v1/products/{product_key}/hero-versions",
        "/api/v1/products/{product_key}/hero-versions/actions",
        "/api/v1/products/{product_key}/hero-versions/{hero_version_id}",
        "/api/v1/products/{product_key}/media-workspace",
    }
    assert expected <= paths
    # 匿名一律 401（页面与 API 都在既有安全门禁之后）
    from commerce_ops.web import (
        X_AUTHENTICATED_USER,
        X_CSRF_TOKEN,
        X_IDEMPOTENCY_KEY,
    )

    with TestClient(app) as anonymous:
        assert anonymous.get(_MEDIA_SECTION).status_code == 401
        assert anonymous.get(_GALLERY_LIST).status_code == 401
        assert anonymous.get(_WORKSPACE).status_code == 401
    # 媒体页面页壳可达（真实用户）；API 读取对不存在商品返回稳定 404 not_found
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
        page = client.get(_MEDIA_SECTION)
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert f'data-product-key="{_KEY}"' in page.text
        gallery = client.get(_GALLERY_LIST)
        assert gallery.status_code == 404
        body = gallery.json()
        assert set(body) == {"error"}
        assert body["error"]["code"] == "not_found"
        assert body["error"]["details"]["reason"] == "product_missing"
    # 写端点可达（真实 detail 服务在门禁后）：合法安全头 + 空载荷 → 400（解析层
    # 拒绝，零服务调用），而非 404 —— 证明 detail/hero 写 Router 已注册。
    token = app.state.csrf.issue(actor="bob", host="testserver")
    write_headers = {
        X_AUTHENTICATED_USER: "bob",
        X_CSRF_TOKEN: token,
        X_IDEMPOTENCY_KEY: "media-composition-route-probe-1",
        "Origin": "http://testserver",
    }
    with TestClient(app, headers=write_headers) as client:
        detail = client.post(
            f"/api/v1/products/{_KEY}/detail-media/actions", json={}
        )
        assert detail.status_code == 400
        assert detail.json()["error"]["code"] == "invalid_argument"
        hero = client.post(
            f"/api/v1/products/{_KEY}/hero-versions/actions", json={}
        )
        assert hero.status_code == 400
        assert hero.json()["error"]["code"] == "invalid_argument"
    # 运行时仍为 maintenance_read_only（构造/装配未绕过写门禁）
    assert runtime.runtime_mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
