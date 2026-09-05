"""S2-04C4 product_v1 迁移 dry-run CLI 集成测试（先写后实现；只读）。

被测入口固定为 ``python -m commerce_ops.cli.product_v1_migration dry-run
--source-products-root <abs> --target-data-root <abs> --mapping-file <path>``。
本文件只使用 ``tmp_path`` 与合成/脱敏 product_v1 fixture，绝不读取正式
workspace/state/secrets/媒体/日志，不设置数据根环境变量，不调用网络/渠道 API。

覆盖（对应任务合同验收清单）：

- ready 成功（完整 model doc + 媒体 + 完整映射，所有 config 键走通）→ 单行稳定
  canonical JSON + 退出码 0；目标根不被创建（零写）。
- 同输入重复运行 stdout 字节完全一致；单行 + 尾部换行；stdout 无源/目标/映射路径
  与正文/媒体标记。
- 盘点后改写磁盘 product.json（源变化）→ 转换仍用盘点快照，输出与未变化一致。
- blocked：转换 blocked（status 未映射 / 引用媒体缺失）、坏 product.json、根/媒体
  symlink 逃逸、不安全 key → 退出码 2，不伪造 READY，root_issues 按需出现。
- 受控错误退出码 64（code=invalid_argument、reason 稳定、不回显路径/正文/异常）：
  目标非空、源 symlink、根嵌套、mapping 文件缺/链接/非普通/过大/非UTF-8/坏JSON/
  重复键/NaN、schema_version 非 1、顶层未知键、products 非对象、READY 映射缺失/
  额外、商品配置未知键/非对象/definition 坏/重复显式 type 映射。
- ``--help`` 退出 0；缺参/未知命令退出 64；意外内部错误退出 70。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from core.product_types import (
    CopyRules,
    DimensionPolicy,
    DimensionUsage,
    FieldDefinition,
    FieldType,
    MediaRequirements,
    ProductTypeDefinition,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
    definition_to_dict,
)
from core.product_types.definition import DimensionKey as DK
from core.v2 import FieldScope, FormalText

CLI_MODULE = "commerce_ops.cli.product_v1_migration"

_EXIT_READY = 0
_EXIT_BLOCKED = 2
_EXIT_USAGE = 64
_EXIT_INTERNAL = 70


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"),
    )


def _write_mapping(path: Path, products: dict[str, object], *,
                   schema_version: object = 1) -> None:
    _write_json(path, {"schema_version": schema_version, "products": products})


def _cli_env() -> dict[str, str]:
    here = Path(__file__).resolve()
    src = here.parents[1] / "src"
    env = dict(os.environ)
    prior = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(src) + (os.pathsep + prior if prior else "")
    return env


def _run_cli(*, src: Path, tgt: Path, mapping: Path
             ) -> subprocess.CompletedProcess[bytes]:
    argv = [sys.executable, "-m", CLI_MODULE, "dry-run",
            "--source-products-root", os.fspath(src),
            "--target-data-root", os.fspath(tgt),
            "--mapping-file", os.fspath(mapping)]
    return subprocess.run(argv, capture_output=True, env=_cli_env(), check=False)


def _run_cli_argv(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([sys.executable, "-m", CLI_MODULE, *argv],
                          capture_output=True, env=_cli_env(), check=False)


def _out_json(out: bytes) -> dict[str, Any]:
    assert out.endswith(b"\n")
    assert out.count(b"\n") == 1  # 单行 canonical JSON
    return json.loads(out.decode("utf-8"))


# ── 合成 ProductTypeDefinition（chal）与 product_v1 fixture ─────────────


def _chal_definition() -> ProductTypeDefinition:
    field = FieldDefinition(
        field_key="main_material", field_type=FieldType.TEXT,
        constraints=TextConstraint(max_length=200),
        label_es=FormalText("Material principal"), label_zh="主材质",
        explanation_zh="说明",
        scope_policies=(ScopeFieldPolicy(
            scope=FieldScope.PRODUCT, required=False, allowed_states=frozenset()),),
    )
    return ProductTypeDefinition(
        product_type_key="chal", sku_category_code="CHA",
        name_es=FormalText("Chal"), name_zh="披肩", adapter_version="1.0",
        fields=(field,),
        dimension_policy=DimensionPolicy(color=DimensionUsage.OPTIONAL,
                                         size=DimensionUsage.OPTIONAL),
        uniqueness=UniquenessPolicy(identity_dimensions=[DK.COLOR, DK.SIZE],
                                    multiple_styles_allowed=True),
        copy_rules=CopyRules(), media_requirements=MediaRequirements(),
    )


def _chal_definition_dict() -> dict[str, object]:
    return definition_to_dict(_chal_definition())


def _plain_doc(product_key: str, *, status: str = "archived",
               name_es: str = "Chal de lana azul") -> dict[str, object]:
    """双结构块缺省、无变体、无媒体的简单源商品（归档 → 隐藏 DEFAULT）。"""
    return {
        "product_key": product_key, "version": 1, "status": status,
        "product_type": "chal", "sale_format": "unit", "units_per_pack": 1,
        "source_language": "zh-CN",
        "localized_texts": {"title": {"es-CL": name_es, "zh-CN": "蓝色羊毛披肩"}},
        "attributes": {}, "variants": [], "media_assets": [],
    }


def _size(size_key: str, size_label: str, variant_key: str, color_label: str,
          hero: list[str], detail: list[str]) -> dict[str, object]:
    return {"size_key": size_key, "size_label": size_label,
            "variant_key": variant_key,
            "axes": {"color": color_label, "size": size_label},
            "hero_asset_keys": list(hero), "detail_asset_keys": list(detail),
            "size_chart_asset_keys": []}


def _variant_asset(key: str, rel: str) -> dict[str, object]:
    return {"asset_key": key,
            "source_path": f"/data/products/chal-azul-001/media/{rel}",
            "sub_role": "hero" if key == "a1" else "detail",
            "variant_key": "azul-m"}


def _full_doc() -> dict[str, object]:
    """catalog_model-only 命名 Style + color Azul + M/L 变体，引用媒体 a1/a2/a3。"""
    return {
        "product_key": "chal-azul-001", "version": 1, "status": "active",
        "product_type": "chal", "sale_format": "unit", "units_per_pack": 1,
        "source_language": "zh-CN",
        "localized_texts": {"title": {"es-CL": "Chal de lana azul"}},
        "attributes": {"main_material": {"value": "lana", "raw_value": "lana"}},
        "variants": [],
        "catalog_model": {
            "schema_version": "2", "catalog_version": "1",
            "category_key": "chal", "product_key": "chal-azul-001",
            "axes_order": ["color", "size"],
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": [{
                "style_key": "style-1", "style_code": "8137",
                "style_label": "Estilo clasico", "sort_order": 1,
                "colors": [{
                    "color_key": "azul", "color_label": "Azul", "sort_order": 1,
                    "hero_asset_keys": [], "detail_asset_keys": [],
                    "sizes": [
                        _size("m", "M", "azul-m", "Azul", ["a1"], ["a2", "a3"]),
                        _size("l", "L", "azul-l", "Azul", ["a1"], ["a2", "a3"]),
                    ],
                }],
            }],
        },
        "media_assets": [
            _variant_asset("a1", "raw/a1.png"),
            _variant_asset("a2", "raw/a2.png"),
            _variant_asset("a3", "raw/a3.png"),
        ],
    }


def _full_media() -> dict[str, bytes]:
    return {"media/raw/a1.png": b"png-a1", "media/raw/a2.png": b"png-a2",
            "media/raw/a3.png": b"png-a3"}


def _write_product(src: Path, product_key: str, doc: dict[str, object],
                   media: dict[str, bytes] | None = None) -> None:
    pdir = src / product_key
    pdir.mkdir(parents=True, exist_ok=True)
    _write_json(pdir / "product.json", doc)
    for rel, data in (media or {}).items():
        target = pdir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _plain_config(status: str = "archived") -> dict[str, object]:
    return {
        "product_type_mappings": [
            {"legacy_product_type": "chal", "definition": _chal_definition_dict()},
        ],
        "status_mappings": [{"legacy_status": status, "product_status": status}],
        "dimension_mappings": [], "style_code_mappings": [],
        "field_rules": [], "supplementary_rules": [],
        "media_metadata": [], "name_localized_key": "title",
    }


def _full_config() -> dict[str, object]:
    media = _full_media()
    return {
        "product_type_mappings": [
            {"legacy_product_type": "chal", "definition": _chal_definition_dict()},
        ],
        "status_mappings": [{"legacy_status": "active", "product_status": "active"}],
        "dimension_mappings": [
            {"legacy_label": "Azul", "dimension": "color", "fact": "azul", "code": "AZU"},
            {"legacy_label": "M", "dimension": "size", "fact": "m", "code": "M"},
            {"legacy_label": "L", "dimension": "size", "fact": "l", "code": "L"},
        ],
        "style_code_mappings": [{"style_key": "style-1", "code": "EST"}],
        "field_rules": [{"legacy_key": "main_material", "field_key": "main_material"}],
        "supplementary_rules": [],
        "media_metadata": [
            {"sha256": _sha256(media["media/raw/a1.png"]), "image_format": "png",
             "width": 1200, "height": 1600},
            {"sha256": _sha256(media["media/raw/a2.png"]), "image_format": "png",
             "width": 1200, "height": 1600},
            {"sha256": _sha256(media["media/raw/a3.png"]), "image_format": "png",
             "width": 1200, "height": 1600},
        ],
        "name_localized_key": "title",
    }


# ── ready 成功 ──────────────────────────────────────────────────────────


class TestReady:
    def test_plain_archived_ready_and_target_not_created(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        tgt = tmp_path / "target-missing"
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})

        proc = _run_cli(src=src, tgt=tgt, mapping=mapping)
        assert proc.returncode == _EXIT_READY, proc.stderr.decode()
        assert proc.stderr == b""
        report = _out_json(proc.stdout)
        assert report["schema_version"] == 1
        assert report["mode"] == "dry_run"
        assert report["status"] == "ready"
        assert report["product_count"] == 1
        assert report["ready_count"] == 1
        assert report["blocked_count"] == 0
        assert report["root_issues"] == []
        assert report["products"] == [
            {"product_key": "chal-azul-001", "status": "ready", "issues": []},
        ]
        assert not tgt.exists()  # 目标根绝不被创建（零写）

    def test_full_model_doc_with_complete_mapping_ready(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _full_doc(), media=_full_media())
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _full_config()})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_READY, proc.stderr.decode()
        report = _out_json(proc.stdout)
        assert report["status"] == "ready"
        assert report["ready_count"] == 1 and report["blocked_count"] == 0
        assert report["products"][0]["status"] == "ready"

    def test_repeat_run_bytes_identical(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        first = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        second = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        third = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert first.returncode == second.returncode == third.returncode == _EXIT_READY
        assert first.stdout == second.stdout == third.stdout
        assert first.stderr == b""

    def test_stdout_has_no_paths_or_body(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        doc = _plain_doc("chal-azul-001")
        doc["detail_debug"] = "SECRETBODYMARKER"   # 允许但被忽略（不转换）
        doc["title_debug"] = "sneaky/leak/path.png"
        _write_product(src, "chal-azul-001", doc)
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_READY
        out = proc.stdout.decode("utf-8")
        for marker in (str(src), str(tmp_path / "t"), str(mapping),
                       "SECRETBODYMARKER", "sneaky/leak/path.png",
                       "Chal de lana azul"):
            assert marker not in out

    def test_help_exits_zero(self) -> None:
        proc = _run_cli_argv(["--help"])
        assert proc.returncode == _EXIT_READY
        assert b"usage" in proc.stdout


# ── blocked（退出码 2，稳定报告，不伪造 READY） ────────────────────────


class TestBlocked:
    def test_conversion_blocked_by_unmapped_status(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001",
                       _plain_doc("chal-azul-001", status="on_hold"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        report = _out_json(proc.stdout)
        assert report["status"] == "blocked"
        assert report["ready_count"] == 0 and report["blocked_count"] == 1
        row = report["products"][0]
        assert row["product_key"] == "chal-azul-001"
        assert row["status"] == "blocked"
        assert any(i["code"] == "product_status_unmapped" for i in row["issues"])

    def test_bad_product_json_inventory_blocked(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        pdir = src / "chal-azul-001"
        pdir.mkdir(parents=True)
        (pdir / "product.json").write_bytes(b"{ not valid json ::: ")
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        report = _out_json(proc.stdout)
        row = report["products"][0]
        assert row["product_key"] is None
        assert row["status"] == "blocked"
        assert [i["code"] for i in row["issues"]] == ["product_json_invalid_syntax"]
        assert report["ready_count"] == 0 and report["blocked_count"] == 1

    def test_missing_product_json_blocked(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        (src / "chal-azul-001").mkdir(parents=True)
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        row = _out_json(proc.stdout)["products"][0]
        assert row["product_key"] is None
        assert [i["code"] for i in row["issues"]] == ["product_json_missing"]

    def test_media_referenced_but_absent_conversion_blocked(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _full_doc())  # 无 media/ 目录
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _full_config()})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        row = _out_json(proc.stdout)["products"][0]
        assert row["status"] == "blocked"
        assert any(i["code"] == "media_path_unmapped" for i in row["issues"])

    def test_media_symlink_escape_inventory_blocked(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"not media")
        src = tmp_path / "products"
        pdir = src / "chal-azul-001"
        pdir.mkdir(parents=True)
        _write_json(pdir / "product.json", _plain_doc("chal-azul-001"))
        link = pdir / "media" / "raw" / "x.png"
        link.parent.mkdir(parents=True)
        link.symlink_to(outside)
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        row = _out_json(proc.stdout)["products"][0]
        assert [i["code"] for i in row["issues"]] == ["media_entry_symlink"]

    def test_root_product_dir_symlink_is_root_issue(self, tmp_path: Path) -> None:
        outside = tmp_path / "real-prod"
        outside.mkdir()
        _write_product(outside, "chal-azul-001", _plain_doc("chal-azul-001"))
        src = tmp_path / "products"
        src.mkdir()
        (src / "chal-azul-001").symlink_to(outside, target_is_directory=True)
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        report = _out_json(proc.stdout)
        assert any(i["code"] == "source_entry_symlink" for i in report["root_issues"])
        assert report["status"] == "blocked"
        assert report["products"] == []

    def test_mixed_ready_and_blocked_counts(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        _write_product(src, "chal-rojo-002",
                       _plain_doc("chal-rojo-002", status="on_hold"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived"),
                                 "chal-rojo-002": _plain_config("archived")})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        report = _out_json(proc.stdout)
        assert report["status"] == "blocked"
        assert report["product_count"] == 2
        assert report["ready_count"] == 1 and report["blocked_count"] == 1
        assert [p["product_key"] for p in report["products"]] == [
            "chal-azul-001", "chal-rojo-002"]
        by_key = {p["product_key"]: p for p in report["products"]}
        assert by_key["chal-azul-001"]["status"] == "ready"
        assert by_key["chal-rojo-002"]["status"] == "blocked"
        assert any(i["code"] == "product_status_unmapped"
                   for i in by_key["chal-rojo-002"]["issues"])

    def test_unsafe_legacy_key_row_is_null(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        pdir = src / "chal-azul-001"
        pdir.mkdir(parents=True)
        _write_json(pdir / "product.json", {"product_key": "not safe key", "version": 1})
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {})
        proc = _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)
        assert proc.returncode == _EXIT_BLOCKED
        row = _out_json(proc.stdout)["products"][0]
        assert row["product_key"] is None
        codes = [i["code"] for i in row["issues"]]
        assert "unsafe_legacy_key" in codes and "product_key_mismatch" in codes


# ── 盘点后源变化（进程内、确定性）→ fail-closed 源漂移拒绝 ──────────


class TestSourceChangeDuringRun:
    def _run_after_inventory_mutation(
            self, cli_module: Any, mutate_after_inventory: Any, *, src: Path,
            tgt: Path, mapping: Path, monkeypatch: pytest.MonkeyPatch,
            capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
        real = cli_module.run_inventory

        def patched(request: object) -> object:
            report = real(request)
            mutate_after_inventory()  # 盘点快照已入内存后改写/增删源条目
            return report

        monkeypatch.setattr(cli_module, "run_inventory", patched)
        argv = ["dry-run", "--source-products-root", os.fspath(src),
                "--target-data-root", os.fspath(tgt),
                "--mapping-file", os.fspath(mapping)]
        code = int(cli_module.main(argv))
        out = capsys.readouterr().out
        assert out.count("\n") == 1 and out.endswith("\n")
        return code, out

    @staticmethod
    def _assert_drift(code: int, out: str, *, tgt: Path) -> None:
        assert code == _EXIT_USAGE
        err = json.loads(out)
        assert set(err.keys()) == {"code", "message", "reason"}
        assert err["code"] == "invalid_argument"
        assert err["reason"] == "source_tree_drift"
        # 漂移错误绝不回显源/目标/映射路径或正文/异常 repr
        assert "on_hold" not in out and str(tgt) not in out
        assert not tgt.exists()  # 目标根绝不被创建（零写）

    def test_product_json_change_after_inventory_is_rejected(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
            capsys: pytest.CaptureFixture[str]) -> None:
        import commerce_ops.cli.product_v1_migration as cli_module
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        tgt = tmp_path / "t"
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        pj = src / "chal-azul-001" / "product.json"
        original = pj.read_bytes()

        def mutate() -> None:
            pj.write_text(json.dumps({
                "product_key": "chal-azul-001", "version": 1,
                "status": "on_hold", "product_type": "chal",
                "localized_texts": {"title": {"es-CL": "x"}},
                "attributes": {}, "variants": [], "media_assets": [],
            }))

        code, out = self._run_after_inventory_mutation(
            cli_module, mutate, src=src, tgt=tgt, mapping=mapping,
            monkeypatch=monkeypatch, capsys=capsys)
        self._assert_drift(code, out, tgt=tgt)
        assert pj.read_bytes() != original  # 磁盘确实被改写 → 复核失败

    def test_media_file_removal_after_inventory_is_rejected(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
            capsys: pytest.CaptureFixture[str]) -> None:
        # 证明漂移检测不只检查 product.json 单点：删除一个媒体文件同样拒绝。
        import commerce_ops.cli.product_v1_migration as cli_module
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _full_doc(), media=_full_media())
        tgt = tmp_path / "t"
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _full_config()})
        media_path = src / "chal-azul-001" / "media" / "raw" / "a3.png"
        assert media_path.exists()

        def mutate() -> None:
            media_path.unlink()

        code, out = self._run_after_inventory_mutation(
            cli_module, mutate, src=src, tgt=tgt, mapping=mapping,
            monkeypatch=monkeypatch, capsys=capsys)
        self._assert_drift(code, out, tgt=tgt)
        assert not media_path.exists()  # 源确实变化 → 复核失败

    def test_product_entry_added_after_inventory_is_rejected(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
            capsys: pytest.CaptureFixture[str]) -> None:
        # 源条目新增同样漂移（不是单点 product.json 复核）。
        import commerce_ops.cli.product_v1_migration as cli_module
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        tgt = tmp_path / "t"
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})

        def mutate() -> None:
            _write_product(src, "chal-nuevo-999", _plain_doc("chal-nuevo-999"))

        code, out = self._run_after_inventory_mutation(
            cli_module, mutate, src=src, tgt=tgt, mapping=mapping,
            monkeypatch=monkeypatch, capsys=capsys)
        self._assert_drift(code, out, tgt=tgt)
        assert (src / "chal-nuevo-999" / "product.json").exists()

    def test_stable_source_returns_ready_with_rescan(self, tmp_path: Path) -> None:
        # 正常（源稳定）时新加的重扫复核不改变 ready 结果，也不创建目标。
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        tgt = tmp_path / "t"
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        proc = _run_cli(src=src, tgt=tgt, mapping=mapping)
        assert proc.returncode == _EXIT_READY, proc.stderr.decode()
        assert _out_json(proc.stdout)["status"] == "ready"
        assert not tgt.exists()


class TestInternalErrorBoundary:
    def test_unexpected_internal_is_70(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
            capsys: pytest.CaptureFixture[str]) -> None:
        import commerce_ops.cli.product_v1_migration as cli_module
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})

        def boom(_request: object) -> object:
            raise RuntimeError("boom")

        monkeypatch.setattr(cli_module, "run_inventory", boom)
        argv = ["dry-run", "--source-products-root", os.fspath(src),
                "--target-data-root", os.fspath(tmp_path / "t"),
                "--mapping-file", os.fspath(mapping)]
        code = cli_module.main(argv)
        out = capsys.readouterr().out
        assert code == _EXIT_INTERNAL
        err = json.loads(out)
        assert set(err.keys()) == {"code", "message", "reason"}
        assert err["code"] == "internal_error"
        assert err["reason"] == "internal_error"
        assert "boom" not in out


# ── 受控错误（退出码 64，reason 稳定，无泄露） ─────────────────────────


def _assert_usage_error(proc: subprocess.CompletedProcess[bytes],
                        reason: str) -> dict[str, Any]:
    assert proc.returncode == _EXIT_USAGE, proc.stderr.decode()
    assert proc.stderr == b""
    err = _out_json(proc.stdout)
    assert set(err.keys()) == {"code", "message", "reason"}
    assert err["code"] == "invalid_argument"
    assert err["reason"] == reason
    return err


class TestInventoryControlledErrors:
    def test_target_not_empty(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        tgt = tmp_path / "t"
        tgt.mkdir()
        (tgt / "file").write_text("x")
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        err = _assert_usage_error(_run_cli(src=src, tgt=tgt, mapping=mapping),
                                  "target_not_empty")
        assert str(src) not in str(err) and str(tgt) not in str(err)

    def test_source_root_symlink(self, tmp_path: Path) -> None:
        real = tmp_path / "real-src"
        real.mkdir()
        _write_product(real, "chal-azul-001", _plain_doc("chal-azul-001"))
        src = tmp_path / "products-link"
        src.symlink_to(real, target_is_directory=True)
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=mapping),
                            "source_symlink")

    def test_roots_nested_escape(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived")})
        _assert_usage_error(_run_cli(src=src, tgt=src / "nested", mapping=mapping),
                            "roots_nested")

    def test_usage_missing_required_arg(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        src.mkdir()
        proc = _run_cli_argv(["dry-run", "--source-products-root", os.fspath(src),
                              "--target-data-root", os.fspath(tmp_path / "t")])
        _assert_usage_error(proc, "invalid_arguments")

    def test_usage_unknown_command(self) -> None:
        _assert_usage_error(_run_cli_argv(["bogus"]), "invalid_arguments")


class TestMappingFileErrors:
    def _write_and_run(self, tmp_path: Path, mapping_bytes: bytes
                       ) -> subprocess.CompletedProcess[bytes]:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        mapping.write_bytes(mapping_bytes)
        return _run_cli(src=src, tgt=tmp_path / "t", mapping=mapping)

    def test_mapping_missing(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        proc = _run_cli(src=src, tgt=tmp_path / "t",
                        mapping=tmp_path / "no-such-mapping.json")
        _assert_usage_error(proc, "mapping_file_missing")

    def test_mapping_symlink(self, tmp_path: Path) -> None:
        real = tmp_path / "real.json"
        _write_mapping(real, {"chal-azul-001": _plain_config("archived")})
        link = tmp_path / "mapping.json"
        link.symlink_to(real)
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=link),
                            "mapping_file_symlink")

    def test_mapping_not_regular_file(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        d = tmp_path / "mapping-dir"
        d.mkdir()
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=d),
                            "mapping_file_not_regular_file")

    def test_mapping_too_large(self, tmp_path: Path) -> None:
        import commerce_ops.cli.product_v1_migration as cli_module
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        mapping.write_bytes(b"{" + b" " * cli_module.MAPPING_FILE_MAX_BYTES)
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=mapping),
                            "mapping_file_too_large")

    def test_mapping_invalid_utf8(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path, b'\xff\xfe{"schema_version":1}'),
                            "mapping_invalid_utf8")

    def test_mapping_invalid_json(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path, b'{ not valid json ]'),
                            "mapping_invalid_json")

    def test_mapping_duplicate_key(self, tmp_path: Path) -> None:
        body = b'{"schema_version":1,"schema_version":1,"products":{}}'
        _assert_usage_error(self._write_and_run(tmp_path, body), "mapping_duplicate_key")

    def test_mapping_nan(self, tmp_path: Path) -> None:
        body = b'{"schema_version":1,"products":{"chal-azul-001":{"w":NaN}}}'
        _assert_usage_error(self._write_and_run(tmp_path, body), "mapping_non_finite_number")

    def test_mapping_schema_version_unsupported(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path, b'{"schema_version":2,"products":{}}'),
                            "mapping_schema_unsupported")

    def test_mapping_schema_version_not_int(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path, b'{"schema_version":"1","products":{}}'),
                            "mapping_schema_unsupported")

    def test_mapping_products_not_object(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path, b'{"schema_version":1,"products":[]}'),
                            "mapping_products_invalid")

    def test_mapping_missing_products_key(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path, b'{"schema_version":1}'),
                            "mapping_products_invalid")

    def test_mapping_unknown_top_level_key(self, tmp_path: Path) -> None:
        _assert_usage_error(self._write_and_run(tmp_path,
                                                b'{"schema_version":1,"products":{},"extra":true}'),
                            "mapping_top_level_unknown")

    def test_mapping_product_missing_for_ready(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {})
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=mapping),
                            "mapping_product_missing")

    def test_mapping_product_extra(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": _plain_config("archived"),
                                 "ghost-key-999": _plain_config("archived")})
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=mapping),
                            "mapping_product_extra")

    def test_mapping_product_config_not_object(self, tmp_path: Path) -> None:
        body = b'{"schema_version":1,"products":{"chal-azul-001":[]}}'
        _assert_usage_error(self._write_and_run(tmp_path, body),
                            "mapping_product_config_invalid")

    def test_mapping_config_unknown_key(self, tmp_path: Path) -> None:
        body = (b'{"schema_version":1,"products":{"chal-azul-001":'
                b'{"bogus_rule":[]}}}')
        _assert_usage_error(self._write_and_run(tmp_path, body),
                            "mapping_config_unknown_key")

    def test_mapping_config_type_error(self, tmp_path: Path) -> None:
        body = (b'{"schema_version":1,"products":{"chal-azul-001":'
                b'{"product_type_mappings":{},"status_mappings":['
                b'{"legacy_status":"archived","product_status":"archived"}]}}}')
        _assert_usage_error(self._write_and_run(tmp_path, body),
                            "mapping_config_invalid")

    def test_mapping_definition_invalid(self, tmp_path: Path) -> None:
        body = (b'{"schema_version":1,"products":{"chal-azul-001":'
                b'{"product_type_mappings":[{"legacy_product_type":"chal",'
                b'"definition":{"product_type_key":"chal"}}]}}}')
        _assert_usage_error(self._write_and_run(tmp_path, body),
                            "mapping_definition_invalid")

    def test_duplicate_explicit_type_mapping(self, tmp_path: Path) -> None:
        src = tmp_path / "products"
        _write_product(src, "chal-azul-001", _plain_doc("chal-azul-001"))
        config = _plain_config("archived")
        config["product_type_mappings"] = [
            {"legacy_product_type": "chal", "definition": _chal_definition_dict()},
            {"legacy_product_type": "chal", "definition": _chal_definition_dict()},
        ]
        mapping = tmp_path / "mapping.json"
        _write_mapping(mapping, {"chal-azul-001": config})
        _assert_usage_error(_run_cli(src=src, tgt=tmp_path / "t", mapping=mapping),
                            "mapping_config_invalid")

    def test_error_output_has_no_path_or_body(self, tmp_path: Path) -> None:
        body = (b'{"schema_version":1,"products":{"chal-azul-001":'
                b'{"weird_secret_key_XYZ":"SECRETTOKEN"}}}')
        err = _assert_usage_error(self._write_and_run(tmp_path, body),
                                  "mapping_config_unknown_key")
        text = json.dumps(err)
        for marker in ("SECRETTOKEN", str(tmp_path), "weird_secret_key_XYZ",
                       "mapping.json", "product.json"):
            assert marker not in text
