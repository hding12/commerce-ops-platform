"""AI Provider 基础设施包（V2 S3-02）。

- ``OpenAICompatibleProvider``：LM Studio / OpenAI-compatible Remote 共用的
  Provider 实现（``application.ai.ModelProvider`` Port 实现），只经注入
  ``HttpTransport`` 发送 /chat/completions；API key 只在调用瞬间按
  ``credential_ref`` 经注入 ``CredentialResolver`` 解析。
- ``HttpTransport`` / ``UrllibHttpTransport`` / ``TransportResponse``：可注入
  HTTP 传输 Port 与默认 urllib 实现（测试注入 fake transport，不访问网络）。

本包**不实现** secrets 解析 Repository（正式 CredentialResolver 由后续阶段按
``COMMERCE_OPS_SECRETS_ROOT`` 提供），不导入文件 / SQLite / 渠道 / Web 层。
"""

from __future__ import annotations

from .openai_compatible import (
    HttpTransport,
    OpenAICompatibleProvider,
    TransportResponse,
    UrllibHttpTransport,
)

__all__ = [
    "HttpTransport",
    "OpenAICompatibleProvider",
    "TransportResponse",
    "UrllibHttpTransport",
]
