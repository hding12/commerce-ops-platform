"""Paris V2 Adapter 独立性测试（S6-03E）。

验证 Paris 包不再反向依赖 ``commerce_ops``：

- **隔离子进程**：只把 ``paris-ops/tool-src/src`` 加入 ``sys.path`` 的隔离
  Python（``-S``，不含 site-packages）中导入 ``paris_ops.adapters.v2`` 全部模块
  并构造 Adapter 合同（Policy/镜像 DTO/ChannelError/传输异常/脱敏快照/Paris
  V2 Adapter 与 duck 输入）；``commerce_ops`` 在该进程不可导入——不依赖已安装
  commerce_ops。
- **源码门禁**：``adapters/v2`` 下没有任何 ``from/import commerce_ops`` 语句。
- **镜像冻结结构**：镜像 DTO/枚举/脱敏快照的 ``to_public`` 字段集与取值稳定
  （与 S6-01 精确一致的交叉验证见 test_v2_adapter.py 末段，需 commerce_ops
  环境；本文件自身**不 import** ``commerce_ops``，可在纯 Paris 环境运行）。
- **只读输入协议**：同名字段 duck 对象可被 Adapter/协议读取，不读真实凭据、
  不调用网络。

运行本文件不需要能 import ``commerce_ops``（只要求 paris-ops ``tool-src/src``
在 path 上）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

from paris_ops.adapters.v2 import contracts
from paris_ops.adapters.v2.adapter import ParisAdapterPolicy, ParisV2Adapter
from paris_ops.adapters.v2.contracts import (
    AccountCheckResult,
    BodySnapshotKind,
    ChannelError,
    ChannelFailureKind,
    ErrorScope,
    InvalidArgumentError,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    SanitizedBody,
    SanitizedExchange,
    UncertainReason,
    is_paris_channel,
    sanitize_body,
)
from paris_ops.adapters.v2.errors import ParisChannelFailure, ParisTransportError
from paris_ops.adapters.v2.session import ParisSession

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
V2_DIR = SRC_DIR / "paris_ops" / "adapters" / "v2"
TOOL_SRC_DIR = SRC_DIR.parent
_T = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)


# ── 打包配置门禁（S6-03E 安装验收修复） ───────────────────────────────────
#
# 原 ``setuptools.backends._legacy:_Backend`` 不是合法 PEP 517 backend，uv 作为
# commerce-ops 本地路径依赖构建时失败（ModuleNotFoundError: setuptools.backends）。
# 恢复标准 ``setuptools.build_meta``；只声明构建期依赖，不新增运行时依赖。


def test_pyproject_uses_standard_setuptools_build_backend():
    import tomllib

    pyproject = tomllib.loads(
        (TOOL_SRC_DIR / "pyproject.toml").read_text(encoding="utf-8")
    )
    build_system = pyproject["build-system"]
    assert build_system["build-backend"] == "setuptools.build_meta"

    def _base_name(req: str) -> str:
        """剥离 extras/版本说明符，取规范包名（如 ``setuptools[foo]>=64`` → setuptools）。"""
        head = req.split("[", 1)[0]
        for marker in (">=", "==", "~=", "!=", "<", ">"):
            head = head.split(marker, 1)[0]
        return head.strip().lower()

    requires = build_system["requires"]
    assert any(isinstance(item, str) and _base_name(item) == "setuptools" for item in requires)
    # 运行时零依赖：构建修复不新增运行时依赖。
    assert pyproject["project"]["dependencies"] == []



def _subprocess_script() -> str:
    """隔离子进程脚本：仅 paris src 在 sys.path，commerce_ops 不可导入。"""
    return textwrap.dedent(
        """
        import importlib.abc
        import json
        import sys

        class _Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "commerce_ops" or fullname.startswith("commerce_ops."):
                    raise ModuleNotFoundError(f"commerce_ops blocked: {fullname}")

        sys.meta_path.insert(0, _Blocker())
        sys.path.insert(0, __PARIS_SRC__)

        # 1) commerce_ops 在隔离进程不可导入（负向证明）
        try:
            import commerce_ops  # noqa: F401
        except ImportError:
            print("COMMERCE_OPS_NOT_IMPORTABLE_OK")
        else:
            raise SystemExit("commerce_ops unexpectedly importable")

        # 2) 导入 v2 全部模块（包/镜像/异常/捕获/解析/会话）
        import paris_ops.adapters.v2 as v2pkg
        from paris_ops.adapters.v2 import adapter as adapter_mod
        from paris_ops.adapters.v2 import capture as capture_mod
        from paris_ops.adapters.v2 import contracts as c
        from paris_ops.adapters.v2 import errors as errors_mod
        from paris_ops.adapters.v2 import parse as parse_mod
        from paris_ops.adapters.v2 import session as session_mod

        # 3) 构造镜像合同（to_public 与 S6-01 冻结结构一致）
        err = c.ChannelError(
            kind=c.ChannelFailureKind.LISTING, message="m", code="c", details={"http_status": 400}
        )
        assert set(err.to_public()) == {"kind", "scope", "code", "message", "details", "occurred_at", "no_remote_side_effect"}
        assert err.to_public()["scope"] == "local"
        stock = c.InventoryChannelRead("unsupported", 10, "item-1", None, c.utc_now(), "inventory_sync_unsupported")
        assert stock.quantity == 10 and stock.status == "unsupported"
        pub = c.ListingPublishResult(
            external_listing_id="1000123",
            external_variant_ids={"m1": "2000001"},
            platform_status="pending",
        ).to_public()
        assert set(pub) == {"external_listing_id", "external_variant_ids", "platform_status"}
        status = c.ListingStatusResult(
            found=True,
            external_listing_id="1000123",
            values={"channel_status": "approved", "variants": 2},
        )
        assert dict(status.values)["channel_status"] == "approved"

        # 4) 构造异常与脱敏快照
        transport = errors_mod.ParisTransportError("timeout")
        assert transport.to_public()["reason"] == "timeout"
        assert transport.to_public()["kind"] == "transport"
        body = c.sanitize_body(json.dumps({"secretKey": "leak"}).encode())
        assert body is not None and body.redacted is True
        assert b"[REDACTED]" in (body.stored_bytes or b"")
        exchange = c.SanitizedExchange(
            request_headers={"Authorization": "Bearer x", "content-type": "application/json"},
            request_body=body,
            response_headers={},
            response_body=None,
        )
        assert set(exchange.request_headers) == {"content-type"}

        # 5) 构造 ParisV2Adapter（duck session + Policy），不触发任何 IO/网络/凭据
        class _StubPublic:
            def authenticate(self):  # pragma: no cover
                raise AssertionError("no client call expected")

            def create_product(self, payload):  # pragma: no cover
                raise AssertionError("no client call expected")

            def update_product(self, product_id, payload):  # pragma: no cover
                raise AssertionError("no client call expected")

            def get_product(self, product_id):  # pragma: no cover
                raise AssertionError("no client call expected")

            def get_families(self, limit=500, offset=0):  # pragma: no cover
                raise AssertionError("no client call expected")

            def get_family_attributes(self, family_id):  # pragma: no cover
                raise AssertionError("no client call expected")

            def get_categories(self, family_id):  # pragma: no cover
                raise AssertionError("no client call expected")

            def get_stock_by_sku(self, sku):  # pragma: no cover
                raise AssertionError("no client call expected")

        session = session_mod.ParisSession(public=_StubPublic(), bff=None, channel_account_key="store-a")
        adapter = adapter_mod.ParisV2Adapter(session, policy=adapter_mod.ParisAdapterPolicy())
        expected = {
            "check_account", "search_categories", "get_attribute_schema", "preflight",
            "publish", "update", "sync_status", "read_listing",
        }
        assert expected.issubset({name for name in dir(adapter) if callable(getattr(adapter, name))})

        # 6) 同名字段 duck 输入被只读协议接受（字段同名 Protocol / duck typing）
        class DuckAccount:
            channel = "paris"
            channel_account_key = "store-a"
            display_name = "Account store-a"
            credential_ref = "cred-store-a"
            status = "enabled"
            config_profile = None
            created_at = None
            enabled = True

        assert isinstance(DuckAccount(), c.ChannelAccount)
        assert adapter._account_enabled(DuckAccount()) is True
        assert not c.is_paris_channel("mercado_libre")
        print("ISOLATED_ADAPTER_CONTRACT_OK")
        """
    ).replace("__PARIS_SRC__", repr(str(SRC_DIR)))


# ── 隔离子进程：只把 paris src 加入 sys.path；commerce_ops 不可导入 ────────


def test_import_and_construct_adapter_contract_in_isolated_subprocess():
    """在无 site-packages、仅 paris src 的隔离子进程中导入并构造 Adapter 合同。

    子进程带 commerce_ops 导入阻断器（双保险：即使父环境有 commerce_ops，子进程
    也不可导入）；完成后逐项断言标记输出。
    """
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-S", "-c", _subprocess_script()],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"subprocess failed:\n{proc.stdout}\n{proc.stderr}"
    assert "COMMERCE_OPS_NOT_IMPORTABLE_OK" in proc.stdout
    assert "ISOLATED_ADAPTER_CONTRACT_OK" in proc.stdout


# ── 源码门禁：v2 包没有任何 commerce_ops import 语句 ───────────────────────


def test_v2_package_source_has_no_commerce_ops_imports():
    pattern = re.compile(r"^\s*(from|import)\s+commerce_ops\b")
    offending: list[str] = []
    for path in sorted(V2_DIR.rglob("*.py")):
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.match(line):
                offending.append(f"{path.relative_to(V2_DIR)}:{line_number}: {line.strip()}")
    assert not offending, "adapters/v2 源码不得 import commerce_ops:\n" + "\n".join(offending)


# ── 镜像冻结结构（独立于 commerce_ops 的字段集/取值规范） ─────────────────


def test_mirror_error_contract_frozen_public_structure():
    error = ChannelError(
        kind=ChannelFailureKind.SKU,
        message="channel rejected a product variant",
        code="http_400",
        details={"http_status": 400, "affected_skus": ["SKU-1"]},
        occurred_at=_T,
    )
    public = error.to_public()
    assert set(public) == {"kind", "scope", "code", "message", "details", "occurred_at", "no_remote_side_effect"}
    assert public["kind"] == "sku"
    assert public["scope"] == "local"
    assert public["occurred_at"] == _T.astimezone(timezone.utc).isoformat()
    assert error.scope is ErrorScope.LOCAL and error.is_global is False
    # kind → scope 冻结：sku/listing → local；其余 → global（无法分类按全局风险）。
    for kind, scope in (
        (ChannelFailureKind.SKU, ErrorScope.LOCAL),
        (ChannelFailureKind.LISTING, ErrorScope.LOCAL),
        (ChannelFailureKind.ACCOUNT, ErrorScope.GLOBAL),
        (ChannelFailureKind.AUTHENTICATION, ErrorScope.GLOBAL),
        (ChannelFailureKind.RATE_LIMIT, ErrorScope.GLOBAL),
        (ChannelFailureKind.CHANNEL_UNAVAILABLE, ErrorScope.GLOBAL),
    ):
        assert kind.value  # 非空稳定 token
        assert ChannelError(kind=kind, message="m", code="c", occurred_at=_T).scope is scope

    failure = ParisChannelFailure(error)
    assert failure.kind is ChannelFailureKind.SKU
    assert failure.scope == "local"
    assert failure.to_public() == public


def test_mirror_uncertain_reason_tokens_are_frozen():
    assert [member.value for member in UncertainReason] == [
        "timeout",
        "connection_dropped",
        "response_parse_failed",
        "response_lost",
    ]
    for token in ("timeout", "connection_dropped", "response_parse_failed", "response_lost"):
        error = ParisTransportError(token)
        public = error.to_public()
        assert set(public) == {"kind", "reason", "code", "message", "details", "occurred_at"}
        assert public["kind"] == "transport"
        assert public["reason"] == token
    with pytest.raises(ValueError):
        ParisTransportError("  timeout  ")  # 精确匹配，不 strip
    with pytest.raises(ValueError):
        ParisTransportError("unknown")


def test_mirror_result_dtos_frozen_public_structure():
    assert set(AccountCheckResult(ok=True, authorized=True).to_public()) == {
        "ok", "authorized", "credential_expires_at", "message", "publishing_model",
    }
    assert set(
        ListingPublishResult(
            external_listing_id="1000123",
            external_variant_ids={"m1": "2000001"},
            platform_status="pending",
        ).to_public()
    ) == {"external_listing_id", "external_variant_ids", "platform_status"}
    assert set(
        ListingUpdateResult(external_listing_id="1000123", platform_status="approved").to_public()
    ) == {"external_listing_id", "platform_status"}
    assert set(
        ListingStatusResult(
            found=True,
            external_listing_id="1000123",
            observed_at=_T,
            values={"variants": 2, "stock_visible": "false"},
        ).to_public()
    ) == {"found", "external_listing_id", "observed_at", "values"}
    # values 只读观测标量（int/str），不允许 bool（与平台同为 InvalidArgumentError）。
    with pytest.raises(InvalidArgumentError):
        ListingStatusResult(
            found=True,
            external_listing_id="1000123",
            observed_at=_T,
            values={"flag": True},
        )


def test_mirror_sanitized_exchange_frozen_public_structure():
    body = sanitize_body(b'{"secretKey": "leaked-value", "variants": [1, 2]}')
    assert body is not None and body.kind is BodySnapshotKind.JSON and body.redacted is True
    assert b"[REDACTED]" in (body.stored_bytes or b"")
    assert b"leaked-value" not in (body.stored_bytes or b"")
    assert set(body.to_public()) == {
        "original_byte_length", "kind", "redacted", "stored_byte_length", "stored_sha256",
    }
    html = sanitize_body("<html>not json secret=abc")
    assert html is not None and html.kind is BodySnapshotKind.NOT_SAVED
    assert html.stored_bytes is None and html.redacted is False
    assert isinstance(html, SanitizedBody)
    exchange = SanitizedExchange(
        request_headers={"authorization": "Bearer x", "accept": "application/json"},
        request_body=body,
        response_headers={},
        response_body=None,
        occurred_at=_T,
    )
    assert set(exchange.to_public()) == {
        "request_headers", "request_body", "response_headers", "response_body",
        "occurred_at", "request_id",
    }
    assert set(exchange.request_headers) == {"accept"}


def test_duck_typed_read_only_inputs_accepted():
    """同名字段 duck 输入满足只读 Protocol；渠道/状态 token 按值判等。"""

    class DuckAccount:
        channel = "paris"
        channel_account_key = "store-a"
        display_name = "Account store-a"
        credential_ref = "cred-store-a"
        status = "enabled"
        config_profile = None
        created_at = None
        enabled = True

    class DuckDisabledAccount(DuckAccount):
        status = "disabled"
        enabled = False

    class DuckListing:
        listing_key = "listing-1"
        channel = "paris"
        channel_account_key = "store-a"
        listing_mode = "one_listing_with_variations"

        class Member:
            member_key = "m1"
            product_key = "product-1"
            variant_key = "variant-1"
            internal_sku = "internal-sku-1"
            seller_sku = "SKU-1"
            external_variant_id = None

        members = (Member(),)
        product_key = "product-1"
        source_revision_id = "revision-1"
        created_from_plan_id = "plan-1"
        created_by = "user-1"
        created_at = _T
        lifecycle_status = "active"
        external_listing_id = None
        supersedes_listing_key = None

    class DuckPlan:
        plan_id = "plan-1"
        channel = "paris"
        channel_account_key = "store-a"

        class Content:
            category_id = "fam-1"
            attributes = {"attr-1": "x"}

        content = Content()

    class DuckPayload:
        payload_bytes = b'{"product": {"name": "x"}}'
        payload_schema_version = "paris.publish.v1"

    assert isinstance(DuckAccount(), contracts.ChannelAccount)
    assert isinstance(DuckDisabledAccount(), contracts.ChannelAccount)
    assert isinstance(DuckListing(), contracts.ChannelListing)
    assert isinstance(DuckListing.Member(), contracts.ListingMember)
    assert isinstance(DuckPlan(), contracts.ListingPlan)
    assert isinstance(DuckPlan.Content(), contracts.ListingContent)
    assert isinstance(DuckPayload(), contracts.FrozenPayload)
    assert is_paris_channel(DuckListing().channel)
    assert not is_paris_channel("mercado_libre")

    # Adapter 构造（duck 输入不需要真实平台类型）；只读规则读取不改输入。
    class _StubPublic:
        def authenticate(self):  # pragma: no cover
            raise AssertionError("no client call expected")

        def create_product(self, payload):  # pragma: no cover
            raise AssertionError("no client call expected")

        def update_product(self, product_id, payload):  # pragma: no cover
            raise AssertionError("no client call expected")

        def get_product(self, product_id):  # pragma: no cover
            raise AssertionError("no client call expected")

        def get_families(self, limit=500, offset=0):  # pragma: no cover
            raise AssertionError("no client call expected")

        def get_family_attributes(self, family_id):  # pragma: no cover
            raise AssertionError("no client call expected")

        def get_categories(self, family_id):  # pragma: no cover
            raise AssertionError("no client call expected")

        def get_stock_by_sku(self, sku):  # pragma: no cover
            raise AssertionError("no client call expected")

    adapter = ParisV2Adapter(
        ParisSession(public=_StubPublic(), bff=None, channel_account_key="store-a"),
        policy=ParisAdapterPolicy(),
    )
    assert adapter._account_enabled(DuckAccount()) is True
    assert adapter._account_enabled(DuckDisabledAccount()) is False
    # 平台规则：effective seller SKU = seller_sku or internal_sku。
    assert adapter._effective_seller_sku(DuckListing.Member()) == "SKU-1"
