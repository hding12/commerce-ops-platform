"""统一安全 Credential File Store / Resolver 包（S7-01c1）。

范围（Stage 7 生产闭环，凭证侧只处理显式临时假凭证）：

- ``CredentialStore``：统一安全凭证文件存储——显式 ``initialize`` 创建 0700
  ``credentials`` 目录；``put``/``rotate`` 原子提交（同目录 0600 临时文件 +
  fsync + ``os.replace`` + 目录 fsync）；``read``/``inspect`` 严格读取。
- ``FileCredentialResolver``：公开读取解析器，同时满足三个窄接口——
  ``resolve(ref)``（AI Bearer API key）、``token_for(ref)``（Mercado
  ``MercadoToken``）、``paris_credentials_for(ref)``（Paris ``ParisCredential``）。
  对应的窄接口 Protocol：``AICredentialResolver`` / ``MercadoTokenProvider`` /
  ``ParisCredentialResolver``。
- 数据模型：``CredentialKind``（只允许 ``ai``/``mercado``/``paris``）、不可变
  DTO（``AICredential``/``MercadoToken``/``ParisCredential``）、
  ``CredentialMetadata``（inspect 非敏感输出）。

物理布局与安全边界（全部位于真实 secrets_root 之下；不触碰数据根，不导入
``paths.py``/``sqlite``/CLI/Web/Worker，不读取环境变量）：

- ``secrets_root/credentials/<credential_ref>.json``；``credential_ref`` 为单路径
  组件不透明 token（穿越/绝对路径/斜杠/反斜杠/空白/超长一律拒绝）。
- 目录 0700、文件 0600；符号链接、非当前用户、权限过宽、未初始化一律 fail-closed。
- 读取上限 64 KiB；严格校验 UTF-8 / JSON object / 重复键 / 字段白名单 /
  schema/kind/secret 类型漂移。
- 所有公开错误为稳定配置/输入错误，**不回显 ref/路径/secret**；DTO/Store/
  Resolver 的 repr 不泄漏 secret。
- 本包只处理测试自建的临时假凭证；不读取、不修改任何真实 secrets/正式运行态。

测试入口：``commerce-ops/tests/test_credential_store.py``（只用 tmp_path）。
"""

from __future__ import annotations

from ._common import (
    CREDENTIALS_DIRNAME,
    MAX_CREDENTIAL_FILE_BYTES,
    MAX_SECRET_CHARS,
)
from .model import (
    AICredential,
    CREDENTIAL_SCHEMA,
    CredentialDocument,
    CredentialKind,
    CredentialMetadata,
    MercadoToken,
    ParisCredential,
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
    "CREDENTIAL_SCHEMA",
    "CREDENTIALS_DIRNAME",
    "MAX_CREDENTIAL_FILE_BYTES",
    "MAX_SECRET_CHARS",
    # kind 与 DTO
    "CredentialKind",
    "AICredential",
    "MercadoToken",
    "ParisCredential",
    "CredentialDocument",
    "CredentialMetadata",
    # 存储与解析
    "CredentialStore",
    "FileCredentialResolver",
    "AICredentialResolver",
    "MercadoTokenProvider",
    "ParisCredentialResolver",
]
