"""final-gate 报告 canonical JSON 与 SHA-256 原语（S7-03，纯标准库）。

规则（沿用项目既有 JSON 约定并冻结为 schema v1 报告存储/哈希的唯一定义）：

- canonical JSON：UTF-8 编码、对象键按 code point 排序、紧凑分隔符
  （``,`` / ``:``）、无尾随空白、无重复键、无 ``NaN``/``Infinity``/``-Infinity``
  （含 ``1e999`` 溢出形态，解析时经 ``parse_constant`` 拒绝）。
- 自哈希 ``report_sha256`` = 去掉该字段后的 canonical JSON 的小写 SHA-256
  （64 位十六进制）。
- 本模块只做字节级确定性转换；**不读取文件、不读取 env、不触碰任何数据根**。

本模块属于 ``commerce_ops.application.acceptance`` 纯领域内核，只用 Python 标准库。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


class CanonicalJsonError(ValueError):
    """canonical JSON 解析失败；``reason`` 为稳定机器 token，不含输入内容。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def sha256_hex(content: bytes) -> str:
    """对给定字节计算小写 SHA-256（64 位十六进制）。"""
    return hashlib.sha256(content).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CanonicalJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_nonfinite(value: str) -> Any:
    raise CanonicalJsonError("nonfinite_number")


def _reject_nonfinite_values(value: Any) -> Any:
    """递归拒绝任意层级的非有限浮点（含 ``1e999`` 溢出形态，解析为 inf）。"""
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise CanonicalJsonError("nonfinite_number")
        return value
    if isinstance(value, list):
        return [_reject_nonfinite_values(item) for item in value]
    if isinstance(value, dict):
        return {key: _reject_nonfinite_values(item) for key, item in value.items()}
    return value


def canonical_dumps(value: Any) -> bytes:
    """把值编码为 canonical JSON 字节（确定性、可复算）。

    - ``sort_keys=True`` 保证键序稳定；``separators=(",", ":")`` 无冗余空白；
      ``ensure_ascii=False`` 直接输出 UTF-8（中文说明原样保留）；
      ``allow_nan=False`` 拒绝非有限浮点。
    - 顶层与嵌套对象键必须为 ``str``（由 ``json.dumps`` 强制），失败抛
      ``TypeError``；本报告不使用 float 字段。
    """
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return text.encode("utf-8")


def canonical_loads(data: bytes | str) -> Any:
    """严格解析 canonical JSON 字节/文本。

    拒绝：非 UTF-8、重复键（``duplicate_key``）、非有限数值
    （``nonfinite_number``）、畸形 JSON（``invalid_json``）。失败抛
    ``CanonicalJsonError``，错误信息不含输入内容。
    """
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CanonicalJsonError("invalid_utf8") from exc
    elif isinstance(data, str):
        text = data
    else:
        raise TypeError("canonical_loads expects bytes or str")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonfinite,
        )
    except CanonicalJsonError:
        raise
    except json.JSONDecodeError as exc:
        raise CanonicalJsonError("invalid_json") from exc
    return _reject_nonfinite_values(parsed)


def canonical_object_hash(body: dict[str, Any]) -> str:
    """对“去掉 report_sha256 后的报告体对象”计算 canonical 自哈希。"""
    return sha256_hex(canonical_dumps(body))
