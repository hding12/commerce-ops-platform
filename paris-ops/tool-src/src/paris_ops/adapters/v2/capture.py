"""渠道请求/响应脱敏快照捕获（S6-03；S6-03E 独立镜像）。

复用 ``contracts`` 模块镜像的**白名单 + 结构化脱敏**两级 fail-closed 边界（与
S6-01 ``commerce_ops…channel.exchange`` 同构，不 import ``commerce_ops``）：

- header：只允许 ``content-type``/``accept``/``x-request-id``；``authorization``/
  ``cookie``/``x-api-key``/任意自定义凭证 header 一律丢弃（白名单，不做黑名单
  猜测）。
- body（``SanitizedBody``）：严格 JSON object 按敏感键递归固定占位脱敏后保存
  canonical bytes；无法安全解析/脱敏的非空正文整体不保存（``not_saved``，只保留
  原始长度元数据）。

Adapter 每次渠道交互结束后调用 ``capture_exchange``（若注入 recorder），把
脱敏快照交给 Worker/诊断侧；快照本身不携带任何正文内容或敏感值。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from paris_ops.clients.http import ApiResult

from .contracts import SanitizedExchange, sanitize_body

# 一个可注入的脱敏快照收集器（测试/诊断常用 list.append；生产侧由 Worker 接线）。
ExchangeRecorder = Callable[[SanitizedExchange], None]


def capture_exchange(
    recorder: ExchangeRecorder | None,
    *,
    method: str,
    path: str,
    request_headers: Mapping[str, Any] | None = None,
    request_body: str | bytes | None = None,
    response: ApiResult | None = None,
    occurred_at: datetime | None = None,
) -> None:
    """把一次渠道交互转为脱敏快照并交给 recorder（无 recorder 时为空操作）。

    - ``request_headers`` 可为完整请求 header（含 Authorization 等）——构造
      ``SanitizedExchange`` 时自动按白名单过滤，敏感 header 永不进入快照。
    - ``request_body`` 为请求正文（如冻结 payload bytes）；``response`` 为
      ``ApiResult``（响应正文取 ``raw_body``）。两者都经 ``sanitize_body``
      结构化脱敏，无法键控脱敏的内容不保存正文。
    - Adapter 只能记录它自己知道的内容：真实 client 内部附加的鉴权 header
      从不传给本函数，因此也不存在泄漏路径。

    失败（如 body 无法安全处理）按 fail-closed 忽略单次记录，不影响主流程。
    """
    if recorder is None:
        return
    request_headers = dict(request_headers or {})
    response_headers: Mapping[str, str] = {}
    response_body: str | bytes | None = None
    if response is not None:
        raw = response.raw_body
        response_body = raw.encode("utf-8") if raw else None
    try:
        exchange = SanitizedExchange(
            request_headers=request_headers,
            request_body=sanitize_body(request_body),
            response_headers=response_headers,
            response_body=sanitize_body(response_body),
            occurred_at=occurred_at,
        )
    except Exception:  # 记录失败不阻断渠道交互（防御路径）
        return
    # noqa: E501 — method/path 只作为调试上下文存在（不进入快照结构）
    _ = method, path
    recorder(exchange)
