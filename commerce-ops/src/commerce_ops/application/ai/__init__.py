"""AI Application 合同与编排服务（V2 S3-02）。

本包冻结统一 AI Application Service：``application/ai/contracts.py``（DTO 与
Port）、``application/ai/validation.py``（纯确定性校验）、``application/ai/service.py``
（``AiService`` 单次调用编排）。Provider 实现位于 ``infrastructure.ai``；本包
**不导入** HTTP 客户端 / 文件 / secrets 实现 / product-ingest / 渠道代码 /
``application.intake`` / ``application.product`` / ``application.mutation``。
"""

from __future__ import annotations

from .contracts import (
    AiCapability,
    AiProviderError,
    AiRunMedia,
    AiRunRequest,
    AiRunResult,
    AiRunStatus,
    CredentialResolver,
    ModelProvider,
    OutputValidator,
    ProfileSnapshot,
    ProviderConfigurationError,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
)
from .service import AiService, DEFAULT_TIMEOUT_SECONDS
from .validation import PureSchemaValidator

__all__ = [
    "AiCapability",
    "AiProviderError",
    "AiRunMedia",
    "AiRunRequest",
    "AiRunResult",
    "AiRunStatus",
    "AiService",
    "CredentialResolver",
    "DEFAULT_TIMEOUT_SECONDS",
    "ModelProvider",
    "OutputValidator",
    "ProfileSnapshot",
    "ProviderConfigurationError",
    "ProviderCredentialError",
    "ProviderKind",
    "ProviderTextResponse",
    "ProviderTimeoutError",
    "ProviderTransportError",
    "PureSchemaValidator",
]
