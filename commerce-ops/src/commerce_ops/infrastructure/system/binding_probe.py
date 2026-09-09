"""确定性生产绑定探针（S7-05A；``infrastructure.system``）。

实现 ``application.system.write_authorization.BindingProbe`` 的**生产缺省**：

- ``current_binding()`` 从当前 release / runtime / config / 数据根与本次授权
  的已归档证据 manifest 指纹**独立生成**完整 ``Binding``（绝不信任报告内
  binding）；任一来源缺失/不可读即抛稳定 ``ConfigurationError``（fail-closed，
  消息不含路径/正文/输入值）。
- 字段来源（确定性、可复算；S7-04 final-gate 报告生成器应复用同一派生函数）：

  - ``source_commit``：``<repo_root>/.git`` 的 HEAD（支持 detached HEAD /
    ``ref:`` 间接引用 / gitdir 指针（worktree）与 packed-refs 兜底；**不执行
    git 命令**，只读受管 git 元数据）。
  - ``package_version``：本包 ``commerce_ops.__version__``。
  - ``python_version``：``platform.python_version()``（运行 Python 基线）。
  - ``deps_lock_sha``：``<repo_root>/uv.lock``（或 ``<repo_root>/commerce-ops/
    uv.lock``，取先存在者）内容的 sha256（限长流式哈希）。
  - ``config_hash``：运行配置输入的 canonical 哈希——平台只解析
    ``COMMERCE_OPS_DATA_ROOT`` / ``COMMERCE_OPS_SECRETS_ROOT`` 两个数据根变量
    （词法规范化值；realpath 指纹另由 ``data_root`` 绑定字段表达）。
  - ``fixture_hash``：**已归档 S7-04 输入事实**指纹 = 本次证据 bundle 的
    ``evidence-manifest.json`` canonical 哈希（授权时由读取侧算出后注入）。
  - ``data_root``：``realpath_hash`` = 数据根 realpath 的 sha256；
    ``data_root_id`` = ``root-`` + realpath_hash 前 24 位（同一根多次运行不变；
    根位置/内容被替换 → id 漂移 → fail-closed）；``db_schema_version`` = 当前
    迁移注册表尾版；``migration_head`` = ``<版本>:<注册表尾版名>``（追加任一
    迁移即漂移，必须重新人工授权）。

- ``current_binding()`` 每次调用都**重新读取**文件型来源（git HEAD / uv.lock /
  数据根 realpath），保证反映调用时刻的真实状态；测试用冻结探针注入服务层，
  生产缺省恒为真实探针、绝不 fake。
"""

from __future__ import annotations

import hashlib
import os
import platform
import stat

from commerce_ops import __version__ as _PACKAGE_VERSION
from commerce_ops.application.acceptance import Binding, normalize_sha256
from commerce_ops.application.acceptance.canonical import canonical_dumps
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.system.write_authorization import BindingProbe
from commerce_ops.config import RuntimeConfig, ENV_DATA_ROOT, ENV_SECRETS_ROOT
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite.migrations import get_migrations

#: uv.lock 读取/哈希上限。
_MAX_LOCK_BYTES = 64 * 1024 * 1024
#: git 元数据文件读取上限。
_MAX_GIT_FILE_BYTES = 8 * 1024 * 1024

_HEX_CHARS = frozenset("0123456789abcdef")


def _probe_error(reason: str) -> ConfigurationError:
    # 消息不含路径/正文/输入值（fail-closed 且不泄漏底层细节）
    return ConfigurationError(
        "current binding source is not available",
        details={"reason": reason},
    )


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def data_root_realpath_hash(data_root: str) -> str:
    """数据根 realpath 的 sha256（同一根每次解析一致）。"""
    return sha256_hex(os.path.realpath(data_root).encode("utf-8"))


def data_root_id_of(realpath_hash: str) -> str:
    """数据根稳定标识：``root-`` + realpath_hash 前 24 位（迁移/初始化生成语义的
    确定性派生；同一根多次运行不变，根被替换/移动 → 漂移 fail-closed）。"""
    return f"root-{realpath_hash[:24]}"


def config_hash_of(config: RuntimeConfig) -> str:
    """运行配置输入的 canonical 哈希（平台解析的两个数据根环境变量的词法值）。"""
    inputs = {
        ENV_DATA_ROOT: config.data_root,
        ENV_SECRETS_ROOT: config.secrets_root,
    }
    return sha256_hex(canonical_dumps(inputs))


def migration_head_of(registry_version: int) -> str:
    """迁移头 token：``<版本>:<注册表尾版名>``（追加迁移 → 漂移 → 需重新授权）。"""
    migrations = get_migrations()
    if not migrations or migrations[-1].version != registry_version:
        raise _probe_error("registry_version_mismatch")
    return f"{registry_version}:{migrations[-1].name}"


def _read_regular_limited(path: str, *, limit: int, reason: str) -> bytes:
    """限长读取普通文件（O_NOFOLLOW + fstat 复核）；问题 → 稳定探针错误。"""
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _probe_error(reason) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _probe_error(reason)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _probe_error(reason) from exc
    try:
        try:
            file_info = os.fstat(fd)
        except OSError as exc:
            raise _probe_error(reason) from exc
        if not stat.S_ISREG(file_info.st_mode) or file_info.st_size > limit:
            raise _probe_error(reason)
        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                chunk = os.read(fd, 1 << 20)
            except OSError as exc:
                raise _probe_error(reason) from exc
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > limit:
                raise _probe_error(reason)
            chunks.append(chunk)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _git_dir(repo_root: str) -> str:
    """解析仓库 git 目录（支持普通 ``.git`` 目录与 worktree ``gitdir:`` 指针）。"""
    dot_git = os.path.join(repo_root, ".git")
    try:
        info = os.lstat(dot_git)
    except OSError as exc:
        raise _probe_error("release_source_missing") from exc
    if stat.S_ISDIR(info.st_mode):
        return dot_git
    if not stat.S_ISREG(info.st_mode):
        raise _probe_error("release_source_missing")
    raw = _read_regular_limited(dot_git, limit=_MAX_GIT_FILE_BYTES, reason="release_source_missing")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise _probe_error("release_source_missing") from exc
    if not text.startswith("gitdir:"):
        raise _probe_error("release_source_missing")
    target = text[len("gitdir:") :].strip()
    if not target or not os.path.isabs(target):
        target = os.path.join(repo_root, target)
    gitdir = os.path.normpath(target)
    try:
        info = os.lstat(gitdir)
    except OSError as exc:
        raise _probe_error("release_source_missing") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise _probe_error("release_source_missing")
    return gitdir


def _read_head_ref(git_dir: str) -> str:
    """读取 HEAD 并解析为提交 sha（小写 40/64 位十六进制）；失败 fail-closed。"""
    head_path = os.path.join(git_dir, "HEAD")
    try:
        raw = _read_regular_limited(head_path, limit=_MAX_GIT_FILE_BYTES, reason="release_source_missing")
        head_text = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise _probe_error("release_source_missing") from exc
    if not head_text:
        raise _probe_error("release_source_missing")
    if head_text.startswith("ref:"):
        ref = head_text[len("ref:") :].strip()
        if not ref:
            raise _probe_error("release_source_missing")
        sha = _resolve_ref(git_dir, ref)
        if sha is None:
            raise _probe_error("release_source_missing")
        return sha
    # detached HEAD：直接是提交 sha
    return _validate_commit_sha(head_text)


def _resolve_ref(git_dir: str, ref: str) -> str | None:
    """解析 ``ref:`` 目标：gitdir/ref → commondir/ref → packed-refs → None。"""
    candidates = [os.path.join(git_dir, ref)]
    common_dir = git_dir
    common_file = os.path.join(git_dir, "commondir")
    try:
        raw = _read_regular_limited(common_file, limit=_MAX_GIT_FILE_BYTES, reason="release_source_missing")
        common_dir = os.path.normpath(os.path.join(git_dir, raw.decode("utf-8").strip()))
    except ConfigurationError:
        pass
    if common_dir != git_dir:
        candidates.append(os.path.join(common_dir, ref))
    for candidate in candidates:
        try:
            content = _read_regular_limited(
                candidate, limit=_MAX_GIT_FILE_BYTES, reason="release_source_missing"
            )
        except ConfigurationError:
            continue
        try:
            text = content.decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if text:
            return _validate_commit_sha(text)
    packed = os.path.join(common_dir, "packed-refs")
    try:
        content = _read_regular_limited(packed, limit=_MAX_GIT_FILE_BYTES, reason="release_source_missing")
    except ConfigurationError:
        return None
    try:
        for line in content.decode("utf-8", errors="strict").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("^"):
                continue
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref:
                return _validate_commit_sha(parts[0])
    except UnicodeDecodeError:
        return None
    return None


def _validate_commit_sha(value: str) -> str:
    lowered = value.lower()
    if len(lowered) not in (40, 64) or any(ch not in _HEX_CHARS for ch in lowered):
        raise _probe_error("release_source_missing")
    return lowered


def _find_lock_file(repo_root: str) -> str:
    """定位 uv.lock：``<repo_root>/uv.lock`` 或 ``<repo_root>/commerce-ops/uv.lock``。"""
    for candidate in (
        os.path.join(repo_root, "uv.lock"),
        os.path.join(repo_root, "commerce-ops", "uv.lock"),
    ):
        try:
            info = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise _probe_error("lock_file_invalid")
        return candidate
    raise _probe_error("lock_file_missing")


class RuntimeBindingProbe:
    """生产缺省确定性绑定探针（构造即冻结非文件参数；文件来源调用时实时读取）。

    参数：

    - ``repo_root``：被测源码根（含 ``.git`` 与 ``uv.lock``；绝对路径）。
    - ``config``：已校验的 ``RuntimeConfig``（数据根/secrets 根词法值）。
    - ``manifest_sha256``：本次授权证据 manifest 的 canonical 哈希
      （已归档 S7-04 输入事实指纹；读取侧 ``EvidenceBundleData.manifest_sha256``）。

    任一来源缺失/不可读 → ``current_binding()`` 抛稳定 ``ConfigurationError``。
    """

    def __init__(
        self,
        *,
        repo_root: str,
        config: RuntimeConfig,
        manifest_sha256: str,
    ) -> None:
        if not isinstance(repo_root, str) or not os.path.isabs(os.path.normpath(repo_root)):
            raise ConfigurationError(
                "repo_root must be an absolute path",
                details={"field": "repo_root", "reason": "not_absolute"},
            )
        if not isinstance(config, RuntimeConfig):
            raise TypeError("config must be a RuntimeConfig instance")
        normalized = normalize_sha256(manifest_sha256, field="manifest_sha256")
        self._repo_root = os.path.normpath(repo_root)
        self._config = config
        self._manifest_sha256 = normalized
        self._registry_version = get_migrations()[-1].version
        self._migration_head = migration_head_of(self._registry_version)

    def current_binding(self) -> Binding:
        """独立生成当前生产绑定（实时重读 git/lock/data root；缺源 fail-closed）。"""
        # —— release / runtime ——
        source_commit = _read_head_ref(_git_dir(self._repo_root))
        lock_path = _find_lock_file(self._repo_root)
        lock_bytes = _read_regular_limited(
            lock_path, limit=_MAX_LOCK_BYTES, reason="lock_file_unavailable"
        )
        # —— config / 数据根 ——
        paths = DataPaths(self._config)  # 构造时 realpath 相同/嵌套防护
        real_path = paths.real_data_root
        realpath_hash = data_root_realpath_hash(self._config.data_root)
        # DataPaths 已对 config.data_root 解析 realpath；hash 必须与真实路径一致。
        if sha256_hex(real_path.encode("utf-8")) != realpath_hash:
            raise _probe_error("data_root_unavailable")
        return Binding.from_mapping(
            {
                "source_commit": source_commit,
                "package_version": _PACKAGE_VERSION,
                "python_version": platform.python_version(),
                "deps_lock_sha": sha256_hex(lock_bytes),
                "config_hash": config_hash_of(self._config),
                "fixture_hash": self._manifest_sha256,
                "data_root": {
                    "realpath_hash": realpath_hash,
                    "data_root_id": data_root_id_of(realpath_hash),
                    "db_schema_version": str(self._registry_version),
                    "migration_head": self._migration_head,
                },
            }
        )
