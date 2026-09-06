"""S4-02B3 Hero 版本只读查询服务测试（application/media/hero_query_service.py）。

覆盖（全部为内存 fake，零 IO；不读取正式 data root / workspace / state /
secrets / 日志 / 媒体 / 路径 / 环境变量）：

- 公共导出与导入纪律（AST）：hero_query_service.py 只允许标准库 +
  ``commerce_ops.application.*``（contracts / media.hero / media.repository /
  product.hero），不导入 infrastructure / adapters / cli / web / intake /
  sqlite / files / os / pathlib / 网络 / 环境变量。
- 构造期依赖校验（runtime_checkable Protocol）fail-closed。
- ``list(product_key, context)``：先 READ + Product 存在（任何 Repository 读取
  之前）；空列表 / 多版本 + 绑定安全投影 / 顺序透传；逐项核验类型与
  ``product_key``（坏返回类型 / 元素非 HeroVersion / product_key 漂移）全部
  fail-closed。
- ``get(product_key, hero_version_id, context)``：只读指定版本；缺失或属于其它
  Product 一律稳定 ``NotFoundError``（不泄露其它 Product 是否拥有该版本）；
  Repository 返回非 None 非 HeroVersion / 身份漂移 → ``InvalidStateError``。
- 无 READ → ``PermissionDeniedError`` 且零 Repository 调用、零 Product 查询；
  Product 缺失 → ``NotFoundError`` 且零 Repository 调用。
- DTO：``HeroVersionView`` / ``HeroBindingView`` 不可变、``repr`` 脱敏、
  ``to_public()`` 只含安全公开字段（含 variant_id+sha256 稳定顺序），不含 bytes /
  路径 / Repository / source mutation / 异常 / current-default 语义。
- 错误与投影不回显非法 product/version/name/variant/sha/时间正文。

本文件只用内存对象与模块源码 AST 静态检查，不做任何 IO。
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Source,
    to_iso8601,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.hero_query_service import (
    HeroBindingView,
    HeroQueryService,
    HeroVersionView,
    ProductExistenceQuery,
)
from commerce_ops.application.media.repository import HeroVersionRepository
from commerce_ops.application.product.hero import HeroVersionBinding

_SRC = Path(__file__).resolve().parents[1] / "src"
_SERVICE_PATH = _SRC / "commerce_ops" / "application" / "media" \
    / "hero_query_service.py"

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)


# ================================================================ helpers


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def binding(variant_id: str = "v1", tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=sha(tag))


def make_version(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = "calzas-rojas",
    version_name: str = "首版主图",
    status: HeroVersionStatus = HeroVersionStatus.DRAFT,
    bindings: tuple[HeroVersionBinding, ...] = (),
    created_by: str = "alice",
    created_at: dt.datetime = T0,
    updated_at: dt.datetime | None = None,
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        status=status,
        bindings=bindings,
        created_by=created_by,
        created_at=created_at,
        updated_at=updated_at,
    )


def viewer(*, actor: str = "alice",
           capabilities: frozenset[Capability] | None = None) -> ExecutionContext:
    """Viewer/默认上下文（未显式提供 capabilities → fail-closed 取 viewer 集含 read）。"""
    return ExecutionContext(
        actor=actor, source=Source.WEB, capabilities=capabilities)


def no_read_context() -> ExecutionContext:
    """显式空能力集：无任何能力（含无 read），保持显式语义。"""
    return viewer(capabilities=frozenset())


class FakeHeroRepository:
    """conform ``HeroVersionRepository`` 的内存 fake（只实现读，写方法不调用）。"""

    def __init__(self, rows: tuple[HeroVersion, ...] = ()) -> None:
        self._rows = list(rows)
        self._by_id = {item.hero_version_id: item for item in self._rows}
        self.list_calls = 0
        self.get_calls = 0
        self.list_impl = None  # 可选覆盖：list(product_key) -> object
        self.get_impl = None   # 可选覆盖：get(hero_version_id) -> object

    # 读方法（计数器用于证明「零 Repository 调用」）。
    def list(self, product_key: str) -> object:
        self.list_calls += 1
        if self.list_impl is not None:
            return self.list_impl(product_key)
        return tuple(item for item in self._rows
                     if item.product_key == product_key)

    def get(self, hero_version_id: str) -> object:
        self.get_calls += 1
        if self.get_impl is not None:
            return self.get_impl(hero_version_id)
        return self._by_id.get(hero_version_id)

    # 写方法：查询服务绝不调用；为满足 runtime_checkable 结构校验而存在。
    def create_draft(self, version: HeroVersion, *,
                     source_mutation_id: str) -> HeroVersion:
        raise NotImplementedError("query service must never call write methods")

    def save(self, previous: HeroVersion, current: HeroVersion) -> HeroVersion:
        raise NotImplementedError("query service must never call write methods")

    def delete_draft(self, previous: HeroVersion) -> None:
        raise NotImplementedError("query service must never call write methods")


class FakeProductExistence:
    """conform ``ProductExistenceQuery`` 的内存 fake。"""

    def __init__(self, present: tuple[str, ...] = ()) -> None:
        self._present = set(present)
        self.calls = 0
        self.exists_impl = None  # 可选覆盖：exists(product_key) -> object

    def exists(self, product_key: str) -> object:
        self.calls += 1
        if self.exists_impl is not None:
            return self.exists_impl(product_key)
        return product_key in self._present


def make_service(
    *, rows: tuple[HeroVersion, ...] = (),
    present: tuple[str, ...] = ("calzas-rojas",),
) -> tuple[HeroQueryService, FakeHeroRepository, FakeProductExistence]:
    repo = FakeHeroRepository(rows=rows)
    existence = FakeProductExistence(present=present)
    service = HeroQueryService(repository=repo, existence=existence)
    return service, repo, existence


def _not_echoed(value: object, error: Exception) -> bool:
    """公开错误/投影不回显给定输入值（非字符串/空串天然不可能被 echo）。"""
    if not isinstance(value, str) or not value:
        return True
    return value not in json.dumps(
        getattr(error, "to_public", lambda: {})(), ensure_ascii=False)


def _assert_is_error(error: Exception, exc_type: type[Exception],
                     reason: str) -> None:
    assert isinstance(error, exc_type)
    assert error.details.get("reason") == reason


# ================================================================ 公共导出与纪律


def test_module_public_surface_and_import_discipline() -> None:
    import commerce_ops.application.media.hero_query_service as mod

    expected = {
        "HeroBindingView", "HeroQueryService", "HeroVersionView",
        "ProductExistenceQuery",
    }
    assert expected == set(mod.__all__)
    for name in expected:
        assert getattr(mod, name) is getattr(
            __import__("commerce_ops.application.media.hero_query_service",
                       fromlist=[name]), name)

    tree = ast.parse(_SERVICE_PATH.read_text(encoding="utf-8"),
                     filename=str(_SERVICE_PATH))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
    forbidden_prefixes = (
        "commerce_ops.infrastructure",
        "commerce_ops.adapters",
        "commerce_ops.cli",
        "commerce_ops.web",
        "commerce_ops.application.intake",
        "commerce_ops.application.product.apply",
        "commerce_ops.application.product.sku",
        "sqlite",
        "os",
        "pathlib",
        "io",
        "socket",
        "http",
        "urllib",
        "subprocess",
        "requests",
    )
    # 本模块允许的非 commerce_ops 顶层标准库导入（仅 stdlib；无第三方）。
    allowed_stdlib = {
        "re", "abc", "typing", "datetime", "dataclasses", "collections",
        "collections.abc", "__future__",
    }
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden_prefixes), \
            f"forbidden import: {name}"
        if name.startswith("commerce_ops"):
            # 只允许 application 合同/领域子模块（含 _tokens 等 contracts 内部）。
            assert name.startswith("commerce_ops.application"), \
                f"unexpected import: {name}"
        else:
            assert name in allowed_stdlib, \
                f"unexpected third-party import: {name}"
    assert any(name.startswith("commerce_ops") for name in resolved)


# ================================================================ 依赖校验


def test_construction_requires_dependencies() -> None:
    repo = FakeHeroRepository()
    existence = FakeProductExistence(present=("calzas-rojas",))
    # 既有 HeroVersionRepository 注入 + 最小 ProductExistenceQuery 注入。
    service = HeroQueryService(repository=repo, existence=existence)
    assert isinstance(service, HeroQueryService)
    # runtime_checkable 构造校验：缺依赖/坏类型 fail-closed。
    with pytest.raises(InvalidArgumentError) as exc:
        HeroQueryService(repository=None, existence=existence)
    _assert_is_error(exc.value, InvalidArgumentError, "dependency_invalid")
    with pytest.raises(InvalidArgumentError) as exc:
        HeroQueryService(repository=repo, existence=object())
    _assert_is_error(exc.value, InvalidArgumentError, "dependency_invalid")


# ================================================================ list


def test_list_empty_product_returns_empty_tuple() -> None:
    service, repo, existence = make_service(
        rows=(), present=("calzas-rojas",))
    ctx = viewer()
    assert service.list("calzas-rojas", ctx) == ()
    assert repo.list_calls == 1
    assert existence.calls == 1


def test_list_projects_multi_versions_and_bindings_stable_order() -> None:
    rows = (
        make_version(hero_version_id="hv-a", version_name="alpha",
                     created_at=T0),
        make_version(
            hero_version_id="hv-b", version_name="beta", status=HeroVersionStatus.READY,
            bindings=(binding("v2", 2), binding("v1", 1)),
            created_by="bob", created_at=T0 + dt.timedelta(minutes=1),
            updated_at=T0 + dt.timedelta(minutes=2)),
        make_version(
            hero_version_id="hv-c", version_name="gamma", status=HeroVersionStatus.ARCHIVED,
            bindings=(binding("v3", 3),),
            created_by="carol", created_at=T0 + dt.timedelta(minutes=3),
            updated_at=T0 + dt.timedelta(minutes=4)),
    )
    service, repo, _ = make_service(rows=rows, present=("calzas-rojas",))
    views = service.list("calzas-rojas", viewer())

    # 顺序透传 Repository 稳定顺序。
    assert [v.hero_version_id for v in views] == ["hv-a", "hv-b", "hv-c"]

    v_a, v_b, v_c = views
    # 每条 view 是 HeroVersionView，含安全公开字段。
    assert isinstance(v_a, HeroVersionView)
    assert v_a.hero_version_id == "hv-a"
    assert v_a.product_key == "calzas-rojas"
    assert v_a.version_name == "alpha"
    assert v_a.status is HeroVersionStatus.DRAFT
    assert v_a.created_by == "alice"
    assert v_a.created_at == T0
    assert v_a.updated_at == T0
    assert v_a.bindings == ()

    # READY 版本绑定投影：variant_id 稳定升序（v1 < v2），sha256 一一对应。
    assert [b.variant_id for b in v_b.bindings] == ["v1", "v2"]
    assert [b.sha256 for b in v_b.bindings] == [sha(1), sha(2)]
    assert v_b.status is HeroVersionStatus.READY
    assert v_b.created_by == "bob"

    assert v_c.status is HeroVersionStatus.ARCHIVED
    assert [b.variant_id for b in v_c.bindings] == ["v3"]

    # to_public 只含安全公开字段（JSON 安全标量）。
    pub = v_b.to_public()
    assert set(pub) == {
        "hero_version_id", "product_key", "version_name", "status",
        "created_by", "created_at", "updated_at", "bindings",
    }
    assert pub["status"] == "ready"
    assert pub["created_at"] == to_iso8601(v_b.created_at)
    assert pub["updated_at"] == to_iso8601(v_b.updated_at)
    assert pub["bindings"] == [
        {"variant_id": "v1", "sha256": sha(1)},
        {"variant_id": "v2", "sha256": sha(2)},
    ]


def test_list_preserves_repository_stable_order() -> None:
    # Repository 以非字典序/非创建序给出：list 必须原样透传，不重排。
    rows = (
        make_version(hero_version_id="z-last", created_at=T0),
        make_version(hero_version_id="m-mid", created_at=T0
                     + dt.timedelta(minutes=5)),
        make_version(hero_version_id="a-first", created_at=T0
                     + dt.timedelta(minutes=9)),
    )
    service, repo, _ = make_service(rows=rows, present=("calzas-rojas",))
    views = service.list("calzas-rojas", viewer())
    assert [v.hero_version_id for v in views] == \
        ["z-last", "m-mid", "a-first"]
    assert repo.list_calls == 1


def test_list_drift_bad_return_type_fail_closed() -> None:
    # 坏返回类型 1：list 返回非 Sequence。
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    repo.list_impl = lambda pk: make_version()  # 单对象，非 Sequence
    with pytest.raises(InvalidStateError) as exc:
        service.list("calzas-rojas", viewer())
    _assert_is_error(exc.value, InvalidStateError, "hero_repository_invalid")

    # 坏返回类型 2：Sequence 内混入非 HeroVersion 元素。
    service2, repo2, _ = make_service(rows=(), present=("calzas-rojas",))
    repo2.list_impl = lambda pk: [object()]  # type: ignore[list-item]
    with pytest.raises(InvalidStateError) as exc:
        service2.list("calzas-rojas", viewer())
    _assert_is_error(exc.value, InvalidStateError, "hero_repository_invalid")


def test_list_product_drift_fail_closed() -> None:
    # Repository 为请求 Product 返回了属于其它 Product 的版本（归属漂移）。
    foreign = make_version(hero_version_id="hv-x",
                           product_key="pantalon-azul")
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    repo.list_impl = lambda pk: (foreign,)  # 坏实现：跨商品返回版本
    with pytest.raises(InvalidStateError) as exc:
        service.list("calzas-rojas", viewer())
    _assert_is_error(exc.value, InvalidStateError, "hero_repository_invalid")
    assert repo.list_calls == 1


# ================================================================ get


def test_get_returns_specified_version() -> None:
    rows = (
        make_version(hero_version_id="hv-a", version_name="alpha",
                     created_at=T0),
        make_version(
            hero_version_id="hv-b", version_name="beta", status=HeroVersionStatus.READY,
            bindings=(binding("v1", 1), binding("v2", 2)),
            created_by="bob",
            created_at=T0 + dt.timedelta(minutes=1),
            updated_at=T0 + dt.timedelta(minutes=2)),
    )
    service, repo, _ = make_service(rows=rows, present=("calzas-rojas",))
    view = service.get("calzas-rojas", "hv-b", viewer())
    assert isinstance(view, HeroVersionView)
    assert view.hero_version_id == "hv-b"
    assert view.product_key == "calzas-rojas"
    assert view.version_name == "beta"
    assert view.status is HeroVersionStatus.READY
    assert view.created_by == "bob"
    assert [b.variant_id for b in view.bindings] == ["v1", "v2"]
    assert repo.get_calls == 1


def test_get_missing_version_not_found() -> None:
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    with pytest.raises(NotFoundError) as exc:
        service.get("calzas-rojas", "no-such-hero", viewer())
    _assert_is_error(exc.value, NotFoundError, "hero_version_not_found")
    assert repo.get_calls == 1
    # 稳定 not_found 不回显请求的 version 值。
    assert _not_echoed("no-such-hero", exc.value)


def test_get_cross_product_does_not_leak_ownership() -> None:
    # Repository.get 返回属于**其它 Product** 的版本：本查询服务必须稳定 not_found，
    # 不得泄露其它 Product 是否拥有该版本，也不得抛 InvalidStateError 暗示归属。
    foreign = make_version(hero_version_id="hv-b",
                           product_key="pantalon-azul", version_name="secreto")
    service, repo, _ = make_service(rows=(foreign,),
                                    present=("calzas-rojas",))
    with pytest.raises(NotFoundError) as exc:
        service.get("calzas-rojas", "hv-b", viewer())
    _assert_is_error(exc.value, NotFoundError, "hero_version_not_found")
    assert repo.get_calls == 1
    # 错误不得泄露其它 Product 名 / 版本名 / 版本 id 正文。
    assert _not_echoed("pantalon-azul", exc.value)
    assert _not_echoed("secreto", exc.value)
    assert _not_echoed("hv-b", exc.value)

    # 与「该 Product 根本没有该版本」返回完全相同的稳定 not_found（无法区分）。
    service2, repo2, _ = make_service(rows=(), present=("calzas-rojas",))
    with pytest.raises(NotFoundError) as exc2:
        service2.get("calzas-rojas", "hv-b", viewer())
    _assert_is_error(exc2.value, NotFoundError, "hero_version_not_found")
    assert exc.value.code == exc2.value.code
    assert exc.value.to_public() == exc2.value.to_public()


def test_get_bad_return_type_fail_closed() -> None:
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    repo.get_impl = lambda vid: object()  # 非 None 且非 HeroVersion
    with pytest.raises(InvalidStateError) as exc:
        service.get("calzas-rojas", "hv-a", viewer())
    _assert_is_error(exc.value, InvalidStateError, "hero_repository_invalid")
    assert repo.get_calls == 1


def test_get_identity_drift_fail_closed() -> None:
    # Repository.get(hv-a) 返回了不同 hero_version_id 的版本 → fail-closed。
    wrong = make_version(hero_version_id="hv-b")
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    repo.get_impl = lambda vid: wrong
    with pytest.raises(InvalidStateError) as exc:
        service.get("calzas-rojas", "hv-a", viewer())
    _assert_is_error(exc.value, InvalidStateError, "hero_repository_invalid")
    assert repo.get_calls == 1


# ================================================================ 授权 / 存在性 / context


def test_no_read_denies_with_zero_repository_and_zero_query_calls() -> None:
    rows = (make_version(hero_version_id="hv-a", created_at=T0),)
    service, repo, existence = make_service(rows=rows, present=("calzas-rojas",))
    ctx = no_read_context()
    with pytest.raises(PermissionDeniedError) as exc:
        service.list("calzas-rojas", ctx)
    _assert_is_error(exc.value, PermissionDeniedError, "read_required")
    with pytest.raises(PermissionDeniedError) as exc:
        service.get("calzas-rojas", "hv-a", ctx)
    _assert_is_error(exc.value, PermissionDeniedError, "read_required")
    # 授权在 Repository 读取 / Product 查询之前：零 Repository 调用、零 Product 查询。
    assert repo.list_calls == 0
    assert repo.get_calls == 0
    assert existence.calls == 0
    # 错误不回显请求的 product/version 正文。
    assert _not_echoed("calzas-rojas", exc.value)


def test_product_missing_denies_with_zero_repository_calls() -> None:
    service, repo, existence = make_service(
        rows=(), present=("calzas-rojas",))
    ctx = viewer()
    # 请求一个不存在（未在 ProductExistenceQuery 中）的 Product。
    with pytest.raises(NotFoundError) as exc:
        service.list("otro-producto", ctx)
    _assert_is_error(exc.value, NotFoundError, "product_missing")
    with pytest.raises(NotFoundError) as exc:
        service.get("otro-producto", "hv-a", ctx)
    _assert_is_error(exc.value, NotFoundError, "product_missing")
    assert repo.list_calls == 0
    assert repo.get_calls == 0
    assert _not_echoed("otro-producto", exc.value)


def test_existence_query_bad_return_fail_closed() -> None:
    service, repo, existence = make_service(
        rows=(), present=("calzas-rojas",))
    existence.exists_impl = lambda pk: "yes"  # type: ignore[return-value]
    with pytest.raises(InvalidStateError) as exc:
        service.list("calzas-rojas", viewer())
    _assert_is_error(exc.value, InvalidStateError, "product_query_invalid")
    assert repo.list_calls == 0


def test_context_must_be_execution_context() -> None:
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    with pytest.raises(InvalidArgumentError) as exc:
        service.list("calzas-rojas", "not-a-context")
    _assert_is_error(exc.value, InvalidArgumentError, "request_invalid")
    with pytest.raises(InvalidArgumentError) as exc:
        service.get("calzas-rojas", "hv-a", "not-a-context")
    _assert_is_error(exc.value, InvalidArgumentError, "request_invalid")
    assert repo.list_calls == 0
    assert repo.get_calls == 0


def test_invalid_tokens_are_rejected_without_echo() -> None:
    service, repo, _ = make_service(rows=(), present=("calzas-rojas",))
    for bad in ("", "   ", "has\nnewline", None, 42):
        with pytest.raises(InvalidArgumentError):
            service.list(bad, viewer())  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            service.get("calzas-rojas", bad, viewer())  # type: ignore[arg-type]
    assert repo.list_calls == 0
    assert repo.get_calls == 0


# ================================================================ 不可变 / 脱敏 / 投影边界


def test_views_are_frozen_and_repr_redacted() -> None:
    row = make_version(hero_version_id="hv-a", version_name="alpha",
                       bindings=(binding("v2", 2), binding("v1", 1)),
                       created_at=T0, updated_at=T0 + dt.timedelta(minutes=1))
    view = HeroVersionView.from_hero(row)
    assert dataclasses.is_dataclass(view)
    with pytest.raises(dataclasses.FrozenInstanceError):
        view.version_name = "mutated"  # type: ignore[misc]
    b = view.bindings[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        b.sha256 = "deadbeef"  # type: ignore[misc]

    # repr 恒脱敏：绝不包含任何动态值/内容。
    assert "alpha" not in repr(view)
    assert "calzas-rojas" not in repr(view)
    assert "alice" not in repr(view)
    assert sha(1) not in repr(view)
    assert "<redacted>" in repr(view)
    assert "<redacted>" in repr(b)

    # to_public 为可安全消费的 JSON 结构（无可变对象、无 bytes/路径/Repo）。
    assert json.dumps(view.to_public(), ensure_ascii=False)


def test_public_projection_excludes_sensitive_semantics() -> None:
    row = make_version(hero_version_id="hv-a", version_name="alpha",
                       status=HeroVersionStatus.READY,
                       bindings=(binding("v1", 1),),
                       created_at=T0, updated_at=T0 + dt.timedelta(minutes=1))
    view = HeroVersionView.from_hero(row)
    pub = view.to_public()
    # 不含 source mutation / bytes / 路径 / Repository / name_key / 敏感正文。
    assert "source_mutation_id" not in pub
    assert "bytes" not in json.dumps(pub)
    assert "Repository" not in json.dumps(pub)
    assert "repository" not in json.dumps(pub)
    assert "name_key" not in pub
    assert "current" not in pub
    assert "default" not in pub
    # status 为稳定机器值，无 current/default 语义。
    assert pub["status"] == "ready"
    assert "alpha" not in json.dumps({k: v for k, v in pub.items()
                                      if k != "version_name"})


def test_error_redaction_no_echo_of_any_input() -> None:
    # 各失败路径的公开错误不回显非法 product/version/name 等输入正文。
    secret_product = "calzas-rojas-secreto"
    secret_version = "hero-secreto-01"

    # 缺少 read（授权在存在性/Repository 之前）：不回显 product/version。
    s_perm, repo_perm, _ = make_service(rows=(), present=("otro",))
    with pytest.raises(PermissionDeniedError) as exc:
        s_perm.get(secret_product, secret_version, no_read_context())
    assert _not_echoed(secret_product, exc.value)
    assert _not_echoed(secret_version, exc.value)
    assert repo_perm.get_calls == 0

    # Product 缺失 not_found：不回显 product 正文。
    s_missing, _, _ = make_service(rows=(), present=("otro",))
    with pytest.raises(NotFoundError) as exc:
        s_missing.list(secret_product, viewer())
    _assert_is_error(exc.value, NotFoundError, "product_missing")
    assert _not_echoed(secret_product, exc.value)

    # 版本缺失 not_found（Product 存在但无该版本）：不回显 product/version。
    s_nover, _, _ = make_service(rows=(), present=(secret_product,))
    with pytest.raises(NotFoundError) as exc:
        s_nover.get(secret_product, secret_version, viewer())
    _assert_is_error(exc.value, NotFoundError, "hero_version_not_found")
    assert _not_echoed(secret_product, exc.value)
    assert _not_echoed(secret_version, exc.value)


def test_no_write_methods_on_query_service() -> None:
    # 查询服务只暴露 list/get 两个查询方法与构造；不存在任何写方法。
    service = HeroQueryService(repository=FakeHeroRepository(),
                               existence=FakeProductExistence(
                                   present=("calzas-rojas",)))
    public_methods = {name for name in dir(service)
                      if not name.startswith("_")}
    assert {"list", "get"}.issubset(public_methods)
    for write_name in ("create_draft", "save", "delete_draft",
                       "upload", "put", "archive", "promote", "clone"):
        assert not hasattr(service, write_name), \
            f"query service must not expose write method {write_name}"


def test_view_from_hero_drops_name_key_and_matches_domain_fields() -> None:
    row = make_version(
        hero_version_id="hv-a", version_name="Primera-Versión-Hero",
        status=HeroVersionStatus.READY,
        bindings=(binding("v2", 2), binding("v1", 1)),
        created_by="bob", created_at=T0, updated_at=T0 + dt.timedelta(minutes=1))
    view = HeroVersionView.from_hero(row)
    # name_key 是领域派生键，不进公开投影。
    assert not hasattr(view, "name_key")
    pub = view.to_public()
    assert pub["version_name"] == "Primera-Versión-Hero"
    assert pub["status"] == "ready"
    # 绑定保留领域 canonical variant_id 升序。
    assert [b["variant_id"] for b in pub["bindings"]] == ["v1", "v2"]
    assert [b["sha256"] for b in pub["bindings"]] == [sha(1), sha(2)]
