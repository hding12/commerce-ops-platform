"""SQLite 时间序列化（S1-02 内部模块，非公共面）。

存储约定：

- 所有时间统一以 UTC 表示并序列化为固定宽度文本
  ``%Y-%m-%dT%H:%M:%S.%f+00:00``（年/月/日/时/分/秒/微秒全部定宽补零）。
- 因此 SQLite 对该列的**文本比较即时间比较**（跨年/月/日/秒边界一致），
  DB 级 ``CHECK`` 的时间线约束与 ``ORDER BY`` 都基于这一确定性。
- 时间只接受 timezone-aware datetime（与 S1-01 DTO 约定一致）；naive 时间抛错，
  错误信息不含值。

本模块实现细节不属于 ``commerce_ops.infrastructure.sqlite`` 公共面。
"""

from __future__ import annotations

from datetime import datetime, timezone

from commerce_ops.application.contracts.dto import ensure_aware_datetime

# 定宽 UTC 存储格式：微秒恒为 6 位，时区恒为 +00:00。
_DB_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%f+00:00"


def encode_datetime(value: datetime) -> str:
    """把 timezone-aware datetime 序列化为定宽 UTC 文本（DB 存储/绑定用）。"""
    aware = ensure_aware_datetime(value, field="value")
    return aware.astimezone(timezone.utc).strftime(_DB_TIME_FORMAT)


def decode_datetime(value: str) -> datetime:
    """把定宽 UTC 文本解析回 timezone-aware datetime（读行用）。

    解析失败（如存储被外部篡改）抛 ``ValueError``，由调用方转换为稳定公开错误。
    """
    parsed = datetime.strptime(value, _DB_TIME_FORMAT)
    return parsed.replace(tzinfo=timezone.utc)
