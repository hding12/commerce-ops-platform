"""统一安全 Credential File Store / Resolver 包（S7-01c1/S7-01l，合同 §2）。

范围（Stage 7 生产闭环，凭证侧只处理显式临时假凭证）：

- ``CredentialStore``：管理员写面统一安全凭证文件存储——显式 ``initialize``
  就绪 ``credentials`` 目录；``put``/``rotate`` 原子提交（同目录矩阵临时文件 +
  fsync + ``os.replace`` + 目录 fsync）；``read`` 严格读取；``inspect`` 返回
  合同 metadata。安全模式二选一：缺省**严格私有**（0700/0600、owner==当前
  euid、无组/其他位；单用户本地开发）；显式 ``service_group_profile`` 为
  **服务组模式**（root:commerce-ops：目录 0750/文件 0640，属主与组精确校验，
  管理员写入后目录与文件 group/模式恒符合矩阵）。
- ``ServiceCredentialReader``：**服务只读解析面**（S7-01l）——Web/Worker 专用，
  只提供 ``read``/``inspect``；initialize/put/rotate 调用即 TypeError（零文件
  副作用），与 OS 层组只读位共同保证服务进程不能创建/轮换/覆盖凭证。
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
- 安全矩阵两种显式模式（S7-01l）：私有模式目录 0700、文件 0600（无组/其他位）；
  服务组模式目录 0750、文件 0640（root:commerce-ops，组只读）。符号链接、非常规
  文件、错误属主/组、组写位、other 位、未初始化一律 fail-closed；每次公开操作
  重新验证路径链与矩阵（防 TOCTOU）。
- 单文件上限 64 KiB；严格校验 UTF-8 / JSON object / **任意层级**重复键 / 顶层与
  secret 字段白名单 / schema_version、kind、字段类型与内容漂移。
- 所有公开错误为稳定配置/输入错误，**不回显 ref/路径/secret/正文/未知键原文**；
  DTO/Store/Reader/Resolver 的 repr 不泄漏 secret。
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
from .store import (
    CredentialSecurityProfile,
    CredentialStore,
    ServiceCredentialReader,
    private_owner_profile,
    service_group_profile,
)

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
    # 安全模式（S7-01l）
    "CredentialSecurityProfile",
    "private_owner_profile",
    "service_group_profile",
    # 存储与解析（管理员写面 / 服务只读面）
    "CredentialStore",
    "ServiceCredentialReader",
    "FileCredentialResolver",
    "parse_document",
    "AICredentialResolver",
    "MercadoTokenProvider",
    "ParisCredentialResolver",
]
