"""S7-05B 启动复验基础设施证据源（``infrastructure.system``）。

实现 ``application.system.write_authorization.StartupEvidenceSource``：给定
一条活动授权记录（``ActiveAuthorization``），**只读**完成两件事：

- 按授权时记录的 ``bundle_dir`` 用 ``EvidenceBundleReader`` 重新安全读取证据
  bundle（限长、拒绝符号链接/非普通文件/重复 JSON 键/NaN/路径逃逸；manifest 内
  每个 artifact 都按声明 sha256 重新哈希复核）。bundle/artifact 缺失、损坏或被
  改写一律抛稳定 ``ConfigurationError``（fail-closed），绝不返回部分证据。
- 用 ``RuntimeBindingProbe`` 从当前 release/runtime/config/数据根**独立生成**
  当前绑定（git/uv.lock/包版本/python/配置/数据根实时来源；manifest 指纹取
  授权记录的 ``bundle_manifest_sha256``，使绑定 ``fixture_hash`` 成为「授权时
  归档证据指纹」的确定性表达，从而把 bundle 被改写表现为绑定-证据不一致）。

本证据源**不携带任何降级/授权判定策略**：漂移归类、报告/健康判定与原子降级
全部由 ``application.system.StartupWriteAuthorizationService`` 完成。本模块
只读、零写副作用；不读取 env/secrets/正式业务内容（repo_root/config 由调用方
显式传入；``RuntimeConfig`` 词法校验后此处只做形状窄校验）。
"""

from __future__ import annotations

import os

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system.write_authorization import (
    ActiveAuthorization,
    StartupEvidence,
    StartupEvidenceSource,
)
from commerce_ops.config import RuntimeConfig

from .binding_probe import RuntimeBindingProbe
from .evidence_bundle import EvidenceBundleReader


class RuntimeStartupEvidenceSource:
    """生产缺省启动复验证据源（构造即冻结 repo_root/config；文件来源实时读取）。

    参数：

    - ``repo_root``：被测源码根（含 ``.git`` 与 ``uv.lock``；绝对路径）。
    - ``config``：已校验的 ``RuntimeConfig``（数据根/secrets 根词法值）。
    - ``reader``：可选的安全 bundle 读取器（缺省 ``EvidenceBundleReader``）。

    ``collect(authorization)`` 每次调用都重新读取 bundle 文件与绑定文件型来源，
    反映调用时刻的真实状态；缺源/损坏/被改写一律抛稳定 ``ConfigurationError``。
    """

    def __init__(
        self,
        *,
        repo_root: str,
        config: RuntimeConfig,
        reader: EvidenceBundleReader | None = None,
    ) -> None:
        if not isinstance(repo_root, str) or not os.path.isabs(os.path.normpath(repo_root)):
            raise ConfigurationError(
                "repo_root must be an absolute path",
                details={"field": "repo_root", "reason": "not_absolute"},
            )
        if not isinstance(config, RuntimeConfig):
            raise TypeError("config must be a RuntimeConfig instance")
        if reader is not None and not isinstance(reader, EvidenceBundleReader):
            raise TypeError("reader must be an EvidenceBundleReader instance")
        self._repo_root = os.path.normpath(repo_root)
        self._config = config
        self._reader = reader if reader is not None else EvidenceBundleReader()

    # ------------------------------------------------------------ collect

    def collect(self, authorization: ActiveAuthorization) -> StartupEvidence:
        """返回给定授权的重读证据 + 当前绑定（只读；来源缺失 → 稳定错误）。"""
        if not isinstance(authorization, ActiveAuthorization):
            raise InvalidArgumentError(
                "startup evidence source requires an ActiveAuthorization",
                details={"field": "authorization", "reason": "invalid_type"},
            )
        # —— 按授权记录的 bundle_dir 安全重读证据 bundle（artifact 逐项重哈希）——
        bundle = self._reader.read(authorization.bundle_dir)
        # —— 独立生成当前绑定（manifest 指纹取授权记录的归档指纹）——
        probe = RuntimeBindingProbe(
            repo_root=self._repo_root,
            config=self._config,
            manifest_sha256=authorization.bundle_manifest_sha256,
        )
        current_binding = probe.current_binding()
        return StartupEvidence(
            authorization=authorization,
            bundle=bundle,
            current_binding=current_binding,
        )
