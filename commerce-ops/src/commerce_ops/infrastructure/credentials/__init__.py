"""统一安全 Credential File Store / Resolver 包（S7-01c1，合同 §2）。

范围（Stage 7 生产闭环，凭证侧只处理显式临时假凭证）：

- ``CredentialStore``：统一安全凭证文件存储——显式 ``initialize`` 创建 0700
  ``credentials`` 目录；``put``/``rotate`` 原子提交（同目录 0600 临时文件 +
  fsync + ``os.replace`` + 目录 fsync）；``read`` 严格读取；``inspect`` 返回
  合同 metadata。
- ``FileCredentialResolver``：公开读取解析器，同时满足三个窄接口——
  ``resolve(ref)``（kind=``ai_api_key``，返回 Bearer API key）、
  ``token_for(ref)``（kind=``mercado_libre_oauth``，返回 ``MercadoToken``）、
  ``paris_credentials_for(ref)``（kind=``paris_api``，返回 ``ParisCredential``）。
  对应窄接口 Protocol：``AICredentialResolver`` / ``MercadoTokenProvider`` /
  ``ParisCredentialResolver``。
- ``parse_document(raw: bytes)``：公开窄解析接口（供 Admin CLI 写入口校验，避免
  复制 JSON schema），复用唯一严格解码规则，失败为不泄密的 InvalidArgumentError。
- 数据模型：``CredentialKind``（合同冻结：``ai_api_key`` / ``mercado_libre_oauth``
  / ``paris_api``）、文档外壳 ``{"schema_version": 1, "kind": ..., "secret": {...}}``、
  不可变 DTO（``AICredential``/``MercadoToken``/``ParisCredential``）、
  ``CredentialMetadata``（inspect 非敏感输出）与 ``CredentialPermissionStatus``。

物理布局与安全边界（全部位于真实 secrets_root 之下；不触碰数据根，不导入
``paths.py``/``sqlite``/CLI/Web/Worker，不读取环境变量）：

- ``secrets_root/credentials/<credential_ref>.json``；``credential_ref`` 为单路径
  组件不透明 token（模式 ``[A-Za-z0-9][A-Za-z0-9._-]{0,127}``，显式拒绝 ``.``/
  ``..``；穿越/绝对路径/斜杠/反斜杠/空白/超长一律拒绝）。
- 目录 0700、文件 0600；符号链接、非当前用户、权限过宽、未初始化一律 fail-closed。
- 单文件上限 64 KiB；严格校验 UTF-8 / JSON object / **任意层级**重复键 / 顶层与
  secret 字段白名单 / schema_version、kind、字段类型与内容漂移。
- 所有公开错误为稳定配置/输入错误，**不回显 ref/路径/secret/正文/未知键原文**；
  DTO/Store/Resolver 的 repr 不泄漏 secret。
- 本包只处理测试自建的临时假凭证；不读取、不修改任何真实 secrets/正式运行态。

测试入口：``commerce-ops/tests/test_credential_store.py``（只用 tmp_path）。
"""

from __future__ import annotations

from ._common import (
    CREDENTIALS_DIRNAME,
    MAX_CREDENTIAL_FILE_BYTES,
    MAX_CREDENTIAL_REF_CHARS,
    MAX_SECRET_CHARS,
    REF_FINGERPRINT_HEX_CHARS,
)
from .model import (
    AICredential,
    CREDENTIAL_SCHEMA_VERSION,
    CredentialDocument,
    CredentialKind,
    CredentialMetadata,
    CredentialPermissionStatus,
    MercadoToken,
    ParisCredential,
    parse_document,
)
from .resolver import (
    AICredentialResolver,
    FileCredentialResolver,
    MercadoTokenProvider,
    ParisCredentialResolver,
)
from .store import CredentialStore

__all__ = [
    # 常量
    "CREDENTIAL_SCHEMA_VERSION",
    "CREDENTIALS_DIRNAME",
    "MAX_CREDENTIAL_FILE_BYTES",
    "MAX_CREDENTIAL_REF_CHARS",
    "MAX_SECRET_CHARS",
    "REF_FINGERPRINT_HEX_CHARS",
    # kind 与 DTO
    "CredentialKind",
    "AICredential",
    "MercadoToken",
    "ParisCredential",
    "CredentialDocument",
    "CredentialMetadata",
    "CredentialPermissionStatus",
    # 存储与解析
    "CredentialStore",
    "FileCredentialResolver",
    "parse_document",
    "AICredentialResolver",
    "MercadoTokenProvider",
    "ParisCredentialResolver",
]
