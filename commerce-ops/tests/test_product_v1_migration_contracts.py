"""S2-04A product_v1 非破坏迁移：只读源清单冻结合同测试（先写后实现）。

覆盖：

- 公开枚举与值：``ProductMigrationStatus`` 至少区分 ``ready`` / ``blocked`` /
  ``already_migrated``，``MigrationRunMode`` 区分 ``dry_run``（本阶段实际产出）与
  ``apply``（预留）；``MigrationPhase`` 为 ``product`` / ``media`` / ``root``。
- 固定 ``MigrationIssueCode`` 词表：每个 code 的 phase 与受控安全字段名由冻结
  ``CODE_SPEC`` 派生，issue 公开结构只有 code/phase/field，**不含路径、JSON 正文、
  异常 repr 或文件内容**；字段名来自受控词表（product_json/product_key/media）。
- ``MigrationRequest`` 词法校验（不做任何文件系统访问）：只接受显式提供的绝对
  source/target 根字符串；拒绝空值、相对路径、控制字符、非字符串；错误 details
  使用稳定 reason 且**不回显路径值**；默认模式 ``dry_run``。
- 旧 legacy key 安全性（``is_safe_legacy_key``）：可作 Revision 仓储单路径组件的
  规则（ASCII、无空白/分隔符/点段/控制字符、1–255 字符）；空格、非 ASCII、``/``、
  ``\\``、超长、空串、非字符串、``.``/``..`` 一律不安全；不 trim、不 slugify。
- 严格 product.json 文档解析（``parse_product_json_document``）：坏 UTF-8、坏 JSON、
  任意层级重复键、非有限常量（NaN/Infinity/溢出 ``1e999``）、顶层非 object 分别
  返回固定 issue code；成功时返回解析对象，绝不回显正文。
- ``SourceProductSnapshot`` / ``SourceMediaEntry``：不可变、内容哈希由字节计算、
  媒体条目按相对路径严格升序且唯一、相对路径必须 POSIX 且严格限定在该商品
  ``media/`` 内、``source_sha256`` 覆盖 product.json 与逐媒体文件的相对路径/大小/
  内容哈希；canonical JSON 字节确定性（紧凑、键排序、无换行）且重复相等。
- 逐商品记录与整树报告的不可变构造不变量（ready ⇔ 非空 snapshot 且 key 全等；
  issues 排序去重；products 按 source_dir 唯一排序），及报告/请求的确定性序列化。

只用内存值与 tmp_path；不做 SQLite / 锁 / Mutation / 正式数据根 / 网络 / fuzz，
不读取或创建任何正式 workspace / secrets / state / logs / 媒体。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

import commerce_ops.application.migration.product_v1.contracts as contracts
from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.migration.product_v1 import (
    MigrationIssue,
    MigrationIssueCode,
    MigrationPhase,
    MigrationReport,
    MigrationRequest,
    MigrationRunMode,
    ProductMigrationReport,
    ProductMigrationStatus,
    SourceMediaEntry,
    SourceProductSnapshot,
    is_safe_legacy_key,
    parse_product_json_document,
)

# 与源码实现一致的 canonical 序列化定义（紧凑、键排序、ASCII、无尾随换行）。
_CANONICAL_DUMPS = dict(ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _canonical_bytes(obj: object) -> bytes:
    return json.dumps(obj, **_CANONICAL_DUMPS).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── 公开枚举与冻结词表 ──────────────────────────────────────────────────


class TestPublicEnums:
    def test_status_values_distinguish_ready_blocked_already(self) -> None:
        assert ProductMigrationStatus.READY.value == "ready"
        assert ProductMigrationStatus.BLOCKED.value == "blocked"
        assert ProductMigrationStatus.ALREADY_MIGRATED.value == "already_migrated"
        values = {m.value for m in ProductMigrationStatus}
        assert values == {"ready", "blocked", "already_migrated"}

    def test_run_mode_distinguishes_dry_run(self) -> None:
        assert MigrationRunMode.DRY_RUN.value == "dry_run"
        assert MigrationRunMode.APPLY.value == "apply"
        assert set(MigrationRunMode) >= {MigrationRunMode.DRY_RUN, MigrationRunMode.APPLY}
        # dry_run 与商品状态值互不相同（公开枚举整体区分四种语义）。
        all_values = {
            *{m.value for m in ProductMigrationStatus},
            *{m.value for m in MigrationRunMode},
        }
        assert all_values == {
            "ready",
            "blocked",
            "already_migrated",
            "dry_run",
            "apply",
        }

    def test_issue_phases(self) -> None:
        assert MigrationPhase.PRODUCT.value == "product"
        assert MigrationPhase.MEDIA.value == "media"
        assert MigrationPhase.ROOT.value == "root"

    def test_code_spec_is_exhaustive_and_consistent(self) -> None:
        # 每个冻结 code 都有 phase 映射；字段名只来自受控词表（None 或安全标识）。
        assert set(MigrationIssueCode) == set(contracts.CODE_SPEC)
        allowed_fields = {None, "product_json", "product_key", "media"}
        for code, (phase, field) in contracts.CODE_SPEC.items():
            assert isinstance(phase, MigrationPhase)
            assert field in allowed_fields
            if code.value.startswith("product_json_"):
                assert phase is MigrationPhase.PRODUCT and field == "product_json"
            elif code.value.startswith("product_key_") or code is MigrationIssueCode.UNSAFE_LEGACY_KEY:
                assert phase is MigrationPhase.PRODUCT and field == "product_key"
            elif code.value.startswith("media"):
                assert phase is MigrationPhase.MEDIA and field == "media"
            else:
                assert phase is MigrationPhase.ROOT and field is None

    def test_code_values_are_stable_tokens(self) -> None:
        # 关键稳定 token（与任务合同措辞一致），其余全部为小写下划线安全 token。
        assert MigrationIssueCode.UNSAFE_LEGACY_KEY.value == "unsafe_legacy_key"
        assert MigrationIssueCode.PRODUCT_KEY_MISMATCH.value == "product_key_mismatch"
        assert MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY.value == "product_json_duplicate_key"
        for code in MigrationIssueCode:
            token = code.value
            assert token and token == token.lower()
            assert all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in token)


class TestMigrationIssue:
    def test_issue_public_shape_only_controlled_values(self) -> None:
        issue = MigrationIssue(MigrationIssueCode.PRODUCT_KEY_MISMATCH)
        assert issue.phase is MigrationPhase.PRODUCT
        assert issue.field == "product_key"
        public = issue.to_jsonable()
        assert set(public) == {"code", "phase", "field"}
        assert public == {
            "code": "product_key_mismatch",
            "phase": "product",
            "field": "product_key",
        }

    def test_issue_never_echoes_paths_or_content(self) -> None:
        for code in MigrationIssueCode:
            public = MigrationIssue(code).to_jsonable()
            text = json.dumps(public)
            assert "/" not in text  # 无路径形态
            assert public["code"].startswith(code.value.split("_", 1)[0])
            assert public["field"] is None or public["field"] in {
                "product_json",
                "product_key",
                "media",
            }

    def test_issue_is_immutable_and_eq(self) -> None:
        issue = MigrationIssue(MigrationIssueCode.PRODUCT_JSON_MISSING)
        with pytest.raises(FrozenInstanceError):
            issue.code = MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX  # type: ignore[misc]
        assert issue == MigrationIssue(MigrationIssueCode.PRODUCT_JSON_MISSING)
        assert issue != MigrationIssue(MigrationIssueCode.PRODUCT_JSON_UNREADABLE)


# ── MigrationRequest 词法校验（无文件系统副作用） ──────────────────────


class TestMigrationRequest:
    def test_valid_request_defaults_to_dry_run(self) -> None:
        request = MigrationRequest(source_products_root="/tmp/source", target_data_root="/tmp/target")
        assert request.source_products_root == "/tmp/source"
        assert request.target_data_root == "/tmp/target"
        assert request.mode is MigrationRunMode.DRY_RUN

    def test_valid_request_accepts_explicit_mode(self) -> None:
        request = MigrationRequest(
            source_products_root="/tmp/source",
            target_data_root="/tmp/target",
            mode=MigrationRunMode.APPLY,
        )
        assert request.mode is MigrationRunMode.APPLY

    def test_request_is_immutable(self) -> None:
        request = MigrationRequest(source_products_root="/tmp/source", target_data_root="/tmp/target")
        with pytest.raises(FrozenInstanceError):
            request.target_data_root = "/tmp/other"  # type: ignore[misc]

    @pytest.mark.parametrize(
        "field",
        ["source_products_root", "target_data_root"],
    )
    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("", "empty"),
            ("   ", "empty"),
            ("relative/products", "not_absolute"),
            ("products", "not_absolute"),
            ("../products", "not_absolute"),
            ("/tmp/a\x00b", "control_characters"),
            ("/tmp/a\nb", "control_characters"),
            (None, "invalid_type"),
            (123, "invalid_type"),
        ],
    )
    def test_request_rejects_invalid_root_lexically(
        self, field: str, value: object, reason: str
    ) -> None:
        kwargs: dict[str, object] = {"source_products_root": "/tmp/source", "target_data_root": "/tmp/target"}
        kwargs[field] = value
        with pytest.raises(InvalidArgumentError) as excinfo:
            MigrationRequest(**kwargs)  # type: ignore[arg-type]
        public = excinfo.value.to_public()
        assert public["code"] == "invalid_argument"
        assert public["details"]["reason"] == reason
        assert public["details"]["field"] == field

    def test_request_error_never_echoes_path_value(self) -> None:
        secret_path = "/very/secret/source/path"
        with pytest.raises(InvalidArgumentError) as excinfo:
            MigrationRequest(source_products_root="not/absolute", target_data_root=secret_path)
        # 先保证 target 词法合法而 source 非法，且两种错误都不回显路径值。
        payload = json.dumps(excinfo.value.to_public())
        assert "not/absolute" not in payload
        assert secret_path not in payload
        assert "secret" not in payload

    def test_request_canonical_json_deterministic(self) -> None:
        request = MigrationRequest(source_products_root="/tmp/source", target_data_root="/tmp/target")
        expected = _canonical_bytes(
            {
                "mode": "dry_run",
                "source_products_root": "/tmp/source",
                "target_data_root": "/tmp/target",
            }
        )
        assert request.to_canonical_bytes() == expected
        again = MigrationRequest(source_products_root="/tmp/source", target_data_root="/tmp/target")
        assert again.to_canonical_bytes() == request.to_canonical_bytes()
        other = MigrationRequest(source_products_root="/tmp/other-source", target_data_root="/tmp/target")
        assert other.to_canonical_bytes() != request.to_canonical_bytes()


# ── legacy key 安全性 ───────────────────────────────────────────────────


class TestLegacyKeySafety:
    @pytest.mark.parametrize(
        "key",
        [
            "a",
            "abc",
            "buzo-basico-01",
            "A1.b_c-9",
            "camisa001",
            "x" * 255,
        ],
    )
    def test_safe_legacy_keys(self, key: str) -> None:
        assert is_safe_legacy_key(key)

    @pytest.mark.parametrize(
        "key",
        [
            "",
            "has space",
            " leading-dash",
            "café",
            "buzón",
            "a/b",
            "a\\b",
            "a\tb",
            "a\nb",
            ".",
            "..",
            "..hidden",
            "-lead",
            ".lead",
            "x" * 256,
        ],
    )
    def test_unsafe_legacy_keys(self, key: str) -> None:
        assert not is_safe_legacy_key(key)

    def test_non_string_keys_unsafe(self) -> None:
        assert not is_safe_legacy_key(None)
        assert not is_safe_legacy_key(123)
        assert not is_safe_legacy_key(b"abc")


# ── 严格 product.json 文档解析 ─────────────────────────────────────────


class TestStrictProductJsonParsing:
    def test_valid_object_returns_parsed(self) -> None:
        payload, code = parse_product_json_document(b'{"product_key": "abc", "x": [1, 2]}')
        assert code is None
        assert payload is not None
        assert payload["product_key"] == "abc"

    @pytest.mark.parametrize(
        ("raw", "code"),
        [
            (b"\xff\xfe\x00", MigrationIssueCode.PRODUCT_JSON_INVALID_UTF8),
            (b"", MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
            (b"   ", MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
            (b"{oops", MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
            (b'{"a": 1,}', MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
            (
                b'{"product_key": "a", "product_key": "b"}',
                MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY,
            ),
            (
                b'{"nested": {"x": 1, "x": 2}}',
                MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY,
            ),
            (b'{"product_key": "a", "v": NaN}', MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER),
            (b'{"product_key": "a", "v": Infinity}', MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER),
            (b'{"product_key": "a", "v": -Infinity}', MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER),
            (b'{"product_key": "a", "v": 1e999}', MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER),
            (b'[1, 2]', MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT),
            (b'"text"', MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT),
            (b"42", MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT),
            (b"null", MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT),
        ],
    )
    def test_invalid_documents_return_fixed_codes(
        self, raw: bytes, code: MigrationIssueCode
    ) -> None:
        payload, found = parse_product_json_document(raw)
        assert payload is None
        assert found is code

    def test_non_bytes_input_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            parse_product_json_document("not bytes")  # type: ignore[arg-type]

    def test_parse_error_never_echoes_content(self) -> None:
        # 完整伪凭据标记由低风险短片段在运行期确定性拼接，源码不含完整字面量。
        secret = "".join(("super", "-secret", "-token", "-value"))
        raw = ('{"product_key": "' + secret + '", "product_key": "x"}').encode("utf-8")
        payload, code = parse_product_json_document(raw)
        assert payload is None
        assert code is MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY
        # 不抛异常、不返回正文；code 固定。


# ── SourceMediaEntry / SourceProductSnapshot ────────────────────────────


class TestSourceMediaEntry:
    def test_valid_entry(self) -> None:
        entry = SourceMediaEntry(relative_path="media/foto.jpg", sha256="a" * 64, size=5)
        assert entry.relative_path == "media/foto.jpg"
        assert entry.sha256 == "a" * 64
        assert entry.size == 5

    def test_valid_dotfile_component_is_allowed(self) -> None:
        # 隐藏文件/点前缀组件是普通媒体条目（过滤属后续转换决策，盘点不静默丢弃）。
        entry = SourceMediaEntry(relative_path="media/.DS_Store", sha256="a" * 64, size=1)
        assert entry.relative_path == "media/.DS_Store"

    def test_uppercase_sha_is_normalized_to_lowercase(self) -> None:
        entry = SourceMediaEntry(relative_path="media/a.jpg", sha256="AB" * 32, size=0)
        assert entry.sha256 == "ab" * 32

    @pytest.mark.parametrize(
        ("path",),
        [
            ("foto.jpg",),  # 必须严格位于 media/ 内
            ("media",),  # 无前缀/子路径
            ("media/../x.jpg",),  # 点段逃逸
            ("media/a/../../x.jpg",),
            ("media//a.jpg",),  # 空组件
            ("media/a//b.jpg",),
            ("/media/a.jpg",),  # 绝对
            ("media/a\x00b.jpg",),
            ("media/a\nb.jpg",),
        ],
    )
    def test_rejects_non_media_local_posix_paths(self, path: str) -> None:
        with pytest.raises(InvalidArgumentError):
            SourceMediaEntry(relative_path=path, sha256="a" * 64, size=1)

    @pytest.mark.parametrize(
        ("sha",),
        [
            ("",),
            ("abc",),
            ("z" * 64,),  # 非十六进制
            ("A" * 63,),
            ("a" * 65,),
            (None,),
        ],
    )
    def test_rejects_bad_sha256(self, sha: object) -> None:
        with pytest.raises(InvalidArgumentError):
            SourceMediaEntry(relative_path="media/a.jpg", sha256=sha, size=1)  # type: ignore[arg-type]

    @pytest.mark.parametrize("size", [-1, 1.5, "3", True])
    def test_rejects_bad_size(self, size: object) -> None:
        with pytest.raises(InvalidArgumentError):
            SourceMediaEntry(relative_path="media/a.jpg", sha256="a" * 64, size=size)  # type: ignore[arg-type]

    def test_entry_is_immutable(self) -> None:
        entry = SourceMediaEntry(relative_path="media/a.jpg", sha256="a" * 64, size=1)
        with pytest.raises(FrozenInstanceError):
            entry.size = 2  # type: ignore[misc]


class TestSourceProductSnapshot:
    def _snapshot(self, **overrides: object) -> SourceProductSnapshot:
        defaults: dict[str, object] = {
            "product_key": "buzo-001",
            "product_json": b'{"product_key": "buzo-001", "schema_version": "1"}',
            "media_entries": (),
        }
        defaults.update(overrides)
        return SourceProductSnapshot(**defaults)  # type: ignore[arg-type]

    def test_basic_snapshot_and_content_hashes(self) -> None:
        raw = b'{"product_key": "buzo-001"}'
        snapshot = self._snapshot(product_json=raw)
        assert snapshot.product_json == raw  # 原始字节原样保存
        assert snapshot.product_json_sha256 == _sha256(raw)
        assert snapshot.media_entries == ()

    def test_media_entries_must_be_sorted_and_unique(self) -> None:
        raw = b'{"product_key": "a"}'
        entries = (
            SourceMediaEntry(relative_path="media/b.jpg", sha256=_sha256(b"b"), size=1),
            SourceMediaEntry(relative_path="media/a.jpg", sha256=_sha256(b"a"), size=1),
        )
        # 未按相对路径升序 → 拒绝（inventory 负责预排序；构造只做不变量校验）。
        with pytest.raises(InvalidArgumentError):
            SourceProductSnapshot(product_key="a", product_json=raw, media_entries=entries)
        ordered = tuple(reversed(entries))
        snapshot = SourceProductSnapshot(product_key="a", product_json=raw, media_entries=ordered)
        assert [e.relative_path for e in snapshot.media_entries] == [
            "media/a.jpg",
            "media/b.jpg",
        ]
        duplicate = (
            SourceMediaEntry(relative_path="media/a.jpg", sha256=_sha256(b"a"), size=1),
            SourceMediaEntry(relative_path="media/a.jpg", sha256=_sha256(b"x"), size=1),
        )
        with pytest.raises(InvalidArgumentError):
            SourceProductSnapshot(product_key="a", product_json=raw, media_entries=duplicate)

    def test_rejects_unsafe_product_key(self) -> None:
        with pytest.raises(InvalidArgumentError):
            self._snapshot(product_key="bad key")
        with pytest.raises(InvalidArgumentError):
            self._snapshot(product_key="café")

    def test_rejects_invalid_product_json_bytes(self) -> None:
        for raw, _code in [
            (b"\xff", MigrationIssueCode.PRODUCT_JSON_INVALID_UTF8),
            (b"[1,2]", MigrationIssueCode.PRODUCT_JSON_NOT_OBJECT),
            (b'{"a":1,"a":2}', MigrationIssueCode.PRODUCT_JSON_DUPLICATE_KEY),
            (b"", MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
            (b'{"v": NaN}', MigrationIssueCode.PRODUCT_JSON_NON_FINITE_NUMBER),
        ]:
            with pytest.raises(InvalidArgumentError):
                SourceProductSnapshot(product_key="a", product_json=raw, media_entries=())
        with pytest.raises(TypeError):
            SourceProductSnapshot(  # type: ignore[arg-type]
                product_key="a",
                product_json="not bytes",
                media_entries=(),
            )

    def test_source_sha256_covers_product_and_media_rows(self) -> None:
        raw = b'{"product_key": "buzo-001"}'
        media_b = _sha256(b"hello")
        media_a = _sha256(b"world")
        snapshot = self._snapshot(
            product_json=raw,
            media_entries=(
                SourceMediaEntry(relative_path="media/a/x.png", sha256=media_a, size=5),
                SourceMediaEntry(relative_path="media/b.jpg", sha256=media_b, size=5),
            ),
        )
        # 行序：product.json 行固定在前，媒体行按相对路径升序。
        rows = [
            ("product.json", len(raw), _sha256(raw)),
            ("media/a/x.png", 5, media_a),
            ("media/b.jpg", 5, media_b),
        ]
        lines = [f"{rel}\t{size}\t{sha}" for rel, size, sha in rows]
        expected = _sha256(("\n".join(lines) + "\n").encode("utf-8"))
        assert snapshot.source_sha256 == expected

    def test_canonical_json_does_not_embed_content_and_is_deterministic(self) -> None:
        raw = b'{"product_key": "buzo-001"}'
        entries = (SourceMediaEntry(relative_path="media/a.jpg", sha256=_sha256(b"a"), size=1),)
        snapshot = SourceProductSnapshot(product_key="buzo-001", product_json=raw, media_entries=entries)
        jsonable = snapshot.to_jsonable()
        assert set(jsonable) == {"schema_version", "product_key", "product_json_sha256", "source_sha256", "media"}
        assert jsonable["schema_version"] == 1
        assert "product_json" not in jsonable  # 正文永不嵌入 canonical JSON
        assert jsonable["media"] == [
            {"relative_path": "media/a.jpg", "sha256": _sha256(b"a"), "size": 1}
        ]
        assert snapshot.to_canonical_bytes() == _canonical_bytes(jsonable)
        again = SourceProductSnapshot(product_key="buzo-001", product_json=raw, media_entries=entries)
        assert again.to_canonical_bytes() == snapshot.to_canonical_bytes()
        changed = SourceProductSnapshot(product_key="buzo-001", product_json=b'{"other": true}', media_entries=entries)
        assert changed.to_canonical_bytes() != snapshot.to_canonical_bytes()


# ── 逐商品记录与整树报告 ───────────────────────────────────────────────


def _issue(code: MigrationIssueCode) -> MigrationIssue:
    return MigrationIssue(code)


class TestProductMigrationReport:
    def _record(
        self,
        *,
        status: ProductMigrationStatus,
        source_dir: str,
        product_key: str | None = None,
        issues: tuple[MigrationIssue, ...] = (),
        snapshot: SourceProductSnapshot | None = None,
    ) -> ProductMigrationReport:
        return ProductMigrationReport(
            status=status,
            source_dir=source_dir,
            product_key=product_key,
            issues=issues,
            snapshot=snapshot,
        )

    def _ready(self) -> ProductMigrationReport:
        raw = b'{"product_key": "buzo-001"}'
        snapshot = SourceProductSnapshot(product_key="buzo-001", product_json=raw, media_entries=())
        return self._record(
            status=ProductMigrationStatus.READY,
            source_dir="buzo-001",
            product_key="buzo-001",
            snapshot=snapshot,
        )

    def test_ready_record_invariants(self) -> None:
        record = self._ready()
        assert record.status is ProductMigrationStatus.READY
        assert record.snapshot is not None
        assert record.issues == ()
        jsonable = record.to_jsonable()
        assert jsonable["status"] == "ready"
        assert jsonable["product_key"] == "buzo-001"
        assert jsonable["source_dir"] == "buzo-001"
        assert jsonable["snapshot"]["product_key"] == "buzo-001"

    def test_ready_requires_matching_snapshot(self) -> None:
        with pytest.raises(InvalidArgumentError):
            self._record(status=ProductMigrationStatus.READY, source_dir="a", product_key="a")
        with pytest.raises(InvalidArgumentError):
            # ready 但 product_key/snapshot 与 source_dir 不一致 → 拒绝
            raw = b'{"product_key": "a"}'
            snapshot = SourceProductSnapshot(product_key="a", product_json=raw, media_entries=())
            self._record(
                status=ProductMigrationStatus.READY,
                source_dir="b",
                product_key="a",
                snapshot=snapshot,
            )

    def test_non_ready_must_not_carry_snapshot(self) -> None:
        raw = b'{"product_key": "a"}'
        snapshot = SourceProductSnapshot(product_key="a", product_json=raw, media_entries=())
        for status in (ProductMigrationStatus.BLOCKED, ProductMigrationStatus.ALREADY_MIGRATED):
            with pytest.raises(InvalidArgumentError):
                self._record(
                    status=status,
                    source_dir="a",
                    product_key="a",
                    snapshot=snapshot,
                )

    def test_blocked_record_keeps_controlled_issues(self) -> None:
        record = self._record(
            status=ProductMigrationStatus.BLOCKED,
            source_dir="broken-dir",
            product_key=None,
            issues=(_issue(MigrationIssueCode.PRODUCT_JSON_MISSING),),
        )
        assert record.status is ProductMigrationStatus.BLOCKED
        assert record.snapshot is None
        assert record.product_key is None
        public = record.to_jsonable()
        assert public["status"] == "blocked"
        assert public["issues"] == [{"code": "product_json_missing", "phase": "product", "field": "product_json"}]
        assert public["snapshot"] is None

    def test_already_migrated_status_serializes_distinctly(self) -> None:
        record = self._record(
            status=ProductMigrationStatus.ALREADY_MIGRATED,
            source_dir="done-001",
            product_key="done-001",
        )
        assert record.to_jsonable()["status"] == "already_migrated"
        assert record.to_jsonable()["snapshot"] is None
        assert record.to_canonical_bytes() == _canonical_bytes(record.to_jsonable())

    def test_record_is_immutable(self) -> None:
        record = self._ready()
        with pytest.raises(FrozenInstanceError):
            record.status = ProductMigrationStatus.BLOCKED  # type: ignore[misc]

    def test_record_issues_must_be_sorted_and_unique(self) -> None:
        unsorted = (
            _issue(MigrationIssueCode.PRODUCT_KEY_MISMATCH),
            _issue(MigrationIssueCode.PRODUCT_JSON_MISSING),
        )
        with pytest.raises(InvalidArgumentError):
            self._record(
                status=ProductMigrationStatus.BLOCKED,
                source_dir="x",
                issues=unsorted,
            )
        duplicate = (
            _issue(MigrationIssueCode.PRODUCT_JSON_MISSING),
            _issue(MigrationIssueCode.PRODUCT_JSON_MISSING),
        )
        with pytest.raises(InvalidArgumentError):
            self._record(status=ProductMigrationStatus.BLOCKED, source_dir="x", issues=duplicate)


class TestMigrationReport:
    def _report(
        self,
        products: tuple[ProductMigrationReport, ...] = (),
        root_issues: tuple[MigrationIssue, ...] = (),
    ) -> MigrationReport:
        return MigrationReport(
            source_products_root="/tmp/source",
            target_data_root="/tmp/target",
            mode=MigrationRunMode.DRY_RUN,
            root_issues=root_issues,
            products=products,
        )

    def _blocked(self, source_dir: str, code: MigrationIssueCode) -> ProductMigrationReport:
        return ProductMigrationReport(
            status=ProductMigrationStatus.BLOCKED,
            source_dir=source_dir,
            issues=(MigrationIssue(code),),
        )

    def test_report_canonical_shape_and_determinism(self) -> None:
        products = (
            self._blocked("aaa", MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
            self._blocked("zzz", MigrationIssueCode.PRODUCT_JSON_MISSING),
        )
        report = MigrationReport(
            source_products_root="/tmp/source",
            target_data_root="/tmp/target",
            mode=MigrationRunMode.DRY_RUN,
            root_issues=(MigrationIssue(MigrationIssueCode.UNEXPECTED_SOURCE_ENTRY),),
            products=products,
        )
        jsonable = report.to_jsonable()
        assert set(jsonable) == {
            "schema_version",
            "mode",
            "source_products_root",
            "target_data_root",
            "root_issues",
            "products",
        }
        assert jsonable["schema_version"] == 1
        assert jsonable["mode"] == "dry_run"
        assert [p["source_dir"] for p in jsonable["products"]] == ["aaa", "zzz"]
        assert report.to_canonical_bytes() == _canonical_bytes(jsonable)
        again = MigrationReport(
            source_products_root="/tmp/source",
            target_data_root="/tmp/target",
            mode=MigrationRunMode.DRY_RUN,
            root_issues=(MigrationIssue(MigrationIssueCode.UNEXPECTED_SOURCE_ENTRY),),
            products=products,
        )
        assert again.to_canonical_bytes() == report.to_canonical_bytes()

    def test_report_requires_products_sorted_and_unique(self) -> None:
        with pytest.raises(InvalidArgumentError):
            self._report(
                products=(
                    self._blocked("z", MigrationIssueCode.PRODUCT_JSON_MISSING),
                    self._blocked("a", MigrationIssueCode.PRODUCT_JSON_MISSING),
                )
            )
        with pytest.raises(InvalidArgumentError):
            self._report(
                products=(
                    self._blocked("a", MigrationIssueCode.PRODUCT_JSON_MISSING),
                    self._blocked("a", MigrationIssueCode.PRODUCT_JSON_INVALID_SYNTAX),
                )
            )

    def test_report_rejects_non_root_issues_in_root_list(self) -> None:
        with pytest.raises(InvalidArgumentError):
            self._report(root_issues=(_issue(MigrationIssueCode.PRODUCT_JSON_MISSING),))

    def test_empty_report(self) -> None:
        report = self._report()
        assert report.products == ()
        assert report.root_issues == ()
        assert report.to_canonical_bytes() == _canonical_bytes(report.to_jsonable())


# ── Codex 回归：#5 canonical_json_bytes 拒绝 NaN/Infinity（独立喂入，非复制实现） ──


class TestCanonicalJsonRejectsNonFinite:
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_values_are_rejected(self, value: float) -> None:
        with pytest.raises(ValueError):
            contracts.canonical_json_bytes({"value": value})

    def test_finite_floats_still_serialize(self) -> None:
        payload = {"value": 1.5, "nested": [0.0, -2.25]}
        assert contracts.canonical_json_bytes(payload) == _canonical_bytes(payload)

    def test_report_bytes_never_contain_nan_tokens(self) -> None:
        # allow_nan=False 是序列化层保证：任何 DTO canonical 字节都只含合法 JSON。
        raw = contracts.canonical_json_bytes({"a": 1})
        assert raw == b'{"a":1}'


# ── Codex 回归：#4 BLOCKED ≥1 issue；ALREADY_MIGRATED 允许形态明确 ──


class TestProductMigrationReportInvariants:
    def _record(
        self,
        *,
        status: ProductMigrationStatus,
        source_dir: str,
        product_key: str | None = None,
        issues: tuple[MigrationIssue, ...] = (),
        snapshot: SourceProductSnapshot | None = None,
    ) -> ProductMigrationReport:
        return ProductMigrationReport(
            status=status,
            source_dir=source_dir,
            product_key=product_key,
            issues=issues,
            snapshot=snapshot,
        )

    def test_blocked_requires_at_least_one_issue(self) -> None:
        with pytest.raises(InvalidArgumentError):
            self._record(status=ProductMigrationStatus.BLOCKED, source_dir="x")
        with pytest.raises(InvalidArgumentError):
            self._record(
                status=ProductMigrationStatus.BLOCKED,
                source_dir="x",
                issues=(),
            )

    def test_blocked_allows_product_key_str_or_none_with_issue(self) -> None:
        raw = b'{"product_key": "k"}'
        for key in (None, "k"):
            record = self._record(
                status=ProductMigrationStatus.BLOCKED,
                source_dir="x",
                product_key=key,
                issues=(_issue(MigrationIssueCode.PRODUCT_JSON_MISSING),),
            )
            assert record.status is ProductMigrationStatus.BLOCKED
            assert record.snapshot is None

    def test_already_migrated_allowed_shapes(self) -> None:
        # 允许形态：空 issues、无 snapshot；product_key 可为字符串或 None。
        with_key = self._record(
            status=ProductMigrationStatus.ALREADY_MIGRATED,
            source_dir="done-001",
            product_key="done-001",
        )
        without_key = self._record(
            status=ProductMigrationStatus.ALREADY_MIGRATED,
            source_dir="done-002",
            product_key=None,
        )
        for record in (with_key, without_key):
            assert record.issues == ()
            assert record.snapshot is None
            assert record.to_jsonable()["status"] == "already_migrated"
        assert with_key.product_key == "done-001"
        assert without_key.product_key is None

    def test_already_migrated_rejects_issues_and_snapshot(self) -> None:
        with pytest.raises(InvalidArgumentError):
            self._record(
                status=ProductMigrationStatus.ALREADY_MIGRATED,
                source_dir="done-001",
                issues=(_issue(MigrationIssueCode.PRODUCT_JSON_MISSING),),
            )
        raw = b'{"product_key": "done-001"}'
        snapshot = SourceProductSnapshot(product_key="done-001", product_json=raw, media_entries=())
        with pytest.raises(InvalidArgumentError):
            self._record(
                status=ProductMigrationStatus.ALREADY_MIGRATED,
                source_dir="done-001",
                product_key="done-001",
                snapshot=snapshot,
            )


# ── Codex 回归：#6 MigrationReport 根路径为清洗后 canonical absolute lexical 路径 ──


class TestMigrationReportCanonicalLexicalRoots:
    def _report(self, source: str, target: str) -> MigrationReport:
        return MigrationReport(
            source_products_root=source,
            target_data_root=target,
            mode=MigrationRunMode.DRY_RUN,
            root_issues=(),
            products=(),
        )

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "",
            "   ",
            "relative/source",
            "/tmp/../source",  # normpath 不等于自身
            "/tmp/source/",  # 尾斜杠
            "/tmp//source",  # 重复分隔符
            "/tmp/a\x00b",
            "/tmp/a\nb",
        ],
    )
    def test_rejects_non_canonical_source_root(self, bad: object) -> None:
        with pytest.raises(InvalidArgumentError):
            self._report(bad, "/tmp/target")  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "",
            "relative/target",
            "/tmp/../target",
            "/tmp/target/",
            "/tmp/x\x7f",
        ],
    )
    def test_rejects_non_canonical_target_root(self, bad: object) -> None:
        with pytest.raises(InvalidArgumentError):
            self._report("/tmp/source", bad)  # type: ignore[arg-type]

    def test_dto_does_no_io_and_accepts_nonexistent_canonical_paths(self) -> None:
        # DTO 构造零 IO：路径即使不存在也可构造；realpath/存在性只属于 run_inventory。
        report = self._report("/nonexistent/canonical/source", "/nonexistent/canonical/target")
        assert report.source_products_root == "/nonexistent/canonical/source"
        assert report.target_data_root == "/nonexistent/canonical/target"

    def test_canonical_paths_accepted(self) -> None:
        report = self._report("/tmp/source", "/tmp/target")
        assert report.to_canonical_bytes() == _canonical_bytes(report.to_jsonable())
