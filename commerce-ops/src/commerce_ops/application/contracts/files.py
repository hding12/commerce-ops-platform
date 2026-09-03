"""文件侧 Application Port 合同（S1-01b；V2 4.1、6.3、10.1）。

S1-01 只冻结了 SQLite 侧两个 Repository Port（``repositories.py``）与 Revision
**元数据** DTO；本模块补齐文件侧遗漏的 Application Port：不可变
``RevisionSnapshot`` / ``StagedRevisionArtifact`` 与
``RevisionSnapshotRepository`` / ``MediaBlobRepository`` 两个 runtime_checkable
Protocol，使 S1-03（Files Repository 实现）实现本层抽象、S1-04（Mutation /
journal / 崩溃恢复执行器）只消费本层抽象合同，二者都不依赖具体文件实现或路径。

本模块**不含任何实现 / IO**：不创建目录、不写文件、不解析路径、不做符号链接检查、
无 SQLite / 锁 / journal 执行器 / 渠道调用。合同层只用 Python 标准库。

内容权威与两阶段写入（物理布局属 S1-03，本层只冻结语义）：

- Revision 的权威内容 = ``product.json`` + ``media-manifest.json`` 两份完整 JSON
  快照（V2 6.3：每次成功 Apply 生成完整 JSON 快照 + 不可变媒体 Blob Manifest）。
- 媒体本体以 SHA-256 内容寻址单份存放（V2 10.1），由 ``MediaBlobRepository``
  承载；manifest 只引用 blob 的 sha256，不复制内容。
- ``RevisionSnapshotRepository`` 采用 ``stage → promote → discard_staged`` 两阶段
  写入：``stage`` 只创建**非权威**临时产物并返回可恢复引用，``promote`` 才把内容
  原子落为权威 Revision；崩溃后由 S1-04 依 ``MutationJournalRecord.payload_ref``
  恢复（见各方法 docstring 与 ``StagedRevisionArtifact``）。
- ``plan(snapshot)``（S1-04C1 加法式扩展）：在任何文件写入前**零 IO / 无副作用**
  地确定 ``StagedRevisionArtifact``（不创建目录、不读取/写入文件、不要求 data
  root 已初始化）；``stage(snapshot)`` 必须复用同一规则并返回与 ``plan(snapshot)``
  **完全相同的 artifact**（含同内容幂等命中），使 Mutation 可在写入前获得与 stage
  一致的 ``payload_ref``。

``payload_ref`` 约定（本层最重要的安全边界）：

- ``payload_ref`` 是**真正不透明 token**（opaque token；模式
  ``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``）：不含 ``/``、``\\``、``:``、空白，
  **不可能是绝对路径或目录遍历形态**（not an absolute path，no path traversal）；
  应用层不得解析、拼接或信任其为文件系统路径。示例：``stage-rev-0001``。
- S1-04 可把 ``artifact.payload_ref`` 原样写入 ``MutationJournalRecord.payload_ref``，
  崩溃恢复时用 ``get_staged(payload_ref)`` 取回 artifact，再按内容哈希与权威侧
  ``get`` 结果决定 promote / 判定已完成（幂等恢复，不重复写正式数据）。
- 本层公开错误永不携带路径或输入值。

SHA-256 统一小写 64 位十六进制，规则与 ``revisions.py`` 一致（本模块复制同一校验
逻辑；若出现第三处使用，应把规则收敛到共享内部模块，改动须 Codex 审核）。

JSON 文档校验为**严格 JSON object**：拒绝非有限常量（``NaN`` / ``Infinity`` /
``-Infinity``，经 ``parse_constant``）与**任意层级**重复键（经 ``object_pairs_hook``），
其余非法 JSON / 非 object 顶层同样拒绝；仍按传入原始 bytes 存储并按原字节计算哈希
（不做重新序列化或规范化）。

公开序列化说明：快照与暂存引用是 Application ↔ Infrastructure 之间的内部合同值，
**不经 Web/CLI 入口公开序列化**（``as_public`` 有意拒绝 bytes；内容与内部引用
不进入公开结构），故本模块 DTO 不提供 ``to_public()``。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ._tokens import clean_required_token
from .errors import InvalidArgumentError

# 不透明 token（payload_ref）：字母/数字开头，仅含 [A-Za-z0-9._-]，总长 1–256；
# 不含 /、\、:、空白与控制字符，天然排除绝对路径与目录遍历形态。
_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


def _normalize_sha256(value: object, *, field: str) -> str:
    """统一 sha256 校验：必填 token → 小写 → 64 位十六进制。

    与 ``revisions._normalize_sha256`` 保持同一规则（有意复制，避免私有符号跨模块
    耦合）；大写输入归一为小写。失败抛 ``InvalidArgumentError``，不携带输入值。
    """
    token = clean_required_token(value, field=field)
    lowered = token.lower()
    if len(lowered) != 64 or any(char not in "0123456789abcdef" for char in lowered):
        raise InvalidArgumentError(
            f"{field} must be a 64-character lowercase hex sha256",
            details={"field": field, "reason": "invalid_sha256"},
        )
    return lowered


def _normalize_opaque_ref(value: object, *, field: str) -> str:
    """不透明 token 校验（payload_ref）：模式 ``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``。

    拒绝非字符串、空串、任意空白、``/``、``\\``、``:`` 与控制字符，因此不可能形如
    绝对路径或目录遍历引用；不做首尾空白剥离（带空白即非法）。公开错误不含输入值。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    if not value:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _OPAQUE_TOKEN_RE.fullmatch(value) is None:
        raise InvalidArgumentError(
            f"{field} must be an opaque token without path separators, colons or whitespace",
            details={"field": field, "reason": "invalid_token"},
        )
    return value


def _content_sha256(content: bytes) -> str:
    """对给定字节内容计算小写 SHA-256（确定性内容寻址）。"""
    return hashlib.sha256(content).hexdigest()


class _StrictJsonError(Exception):
    """内部：严格 JSON 校验失败。只携带稳定 reason，不携带文档内容或输入值。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reject_json_constant(constant: str) -> Any:
    """``parse_constant``：任何非有限常量（NaN/Infinity/-Infinity）一律拒绝。"""
    raise _StrictJsonError("non_finite_number")


def _unique_key_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook``：拒绝**任意层级**重复键（重复即抛内部异常）。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictJsonError("duplicate_key")
        result[key] = value
    return result


def _reject_non_finite_values(value: Any) -> None:
    """递归拒绝解析结果中的非有限 float（如 ``1e999`` 溢出产生的 inf）。"""
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite_values(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite_values(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _StrictJsonError("non_finite_number")


def _validate_json_object_document(value: object, *, field: str) -> bytes:
    """要求 ``field`` 为不可变 bytes，且内容为**严格** UTF-8 JSON object。

    拒绝：非 bytes、空文档、非 UTF-8、非法 JSON、非有限常量（``NaN``/``Infinity``/
    ``-Infinity``/溢出为 inf 的极大指数）、任意层级重复键、顶层不是 object
    （``[]`` / ``"x"`` / ``42`` / ``null`` 等一律拒绝）。校验通过后原样返回传入的
    bytes（不做重新序列化或规范化，保证 SHA-256 是对实际存储内容计算的）。
    """
    if not isinstance(value, bytes):
        raise InvalidArgumentError(
            f"{field} must be bytes",
            details={"field": field, "reason": "invalid_type"},
        )
    if not value:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    try:
        decoded = value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidArgumentError(
            f"{field} must be UTF-8 encoded JSON",
            details={"field": field, "reason": "invalid_utf8"},
        ) from exc
    try:
        parsed = json.loads(
            decoded,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_key_object,
        )
        _reject_non_finite_values(parsed)
    except _StrictJsonError as exc:
        if exc.reason == "duplicate_key":
            message = f"{field} must not contain duplicate keys"
        else:
            message = f"{field} must not contain non-finite numbers"
        raise InvalidArgumentError(
            message,
            details={"field": field, "reason": exc.reason},
        ) from None
    except json.JSONDecodeError as exc:
        raise InvalidArgumentError(
            f"{field} must contain a valid JSON document",
            details={"field": field, "reason": "invalid_json"},
        ) from exc
    if not isinstance(parsed, dict):
        raise InvalidArgumentError(
            f"{field} must decode to a JSON object",
            details={"field": field, "reason": "not_json_object"},
        )
    return value


@dataclass(frozen=True, slots=True)
class RevisionSnapshot:
    """一份已校验的完整 Revision 内容快照（不可变；V2 6.3/10.1）。

    对应正式布局 ``revisions/<product_key>/<revision_id>/`` 下的
    ``product.json`` 与 ``media-manifest.json`` 两份文档内容：

    - ``product_json``：商品完整 JSON 快照（不可变 bytes，构造时校验）。
    - ``media_manifest_json``：不可变媒体 Blob Manifest（不可变 bytes，校验同上）。
    - ``product_sha256`` / ``media_manifest_sha256``：**由内容计算**的小写 SHA-256
      （只读属性，等于对传入原始 bytes 的 sha256）。构造参数中不存在任何哈希字段，
      **不接受**调用方提供或覆盖哈希，从结构上杜绝「哈希与内容不一致」进入权威侧。
    """

    product_key: str
    revision_id: str
    product_json: bytes
    media_manifest_json: bytes

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(
            self, "product_json", _validate_json_object_document(self.product_json, field="product_json")
        )
        object.__setattr__(
            self,
            "media_manifest_json",
            _validate_json_object_document(self.media_manifest_json, field="media_manifest_json"),
        )

    @property
    def product_sha256(self) -> str:
        """由 ``product_json`` 原始字节计算的小写 SHA-256（确定性；不接受覆盖）。"""
        return _content_sha256(self.product_json)

    @property
    def media_manifest_sha256(self) -> str:
        """由 ``media_manifest_json`` 原始字节计算的小写 SHA-256（确定性；不接受覆盖）。"""
        return _content_sha256(self.media_manifest_json)


@dataclass(frozen=True, slots=True)
class StagedRevisionArtifact:
    """暂存 Revision 的可恢复引用（不可变；V2 6.2/6.3 崩溃恢复用）。

    由 ``RevisionSnapshotRepository.stage`` 返回：携带 stage 产物的不透明
    ``payload_ref`` 与内容哈希。S1-04 在 promote 完成、journal 标记 completed
    之前把 ``payload_ref`` 原样写入 ``MutationJournalRecord.payload_ref``；
    崩溃恢复时经 ``get_staged(payload_ref)`` 取回本引用，再依哈希与权威侧
    ``get`` 结果决定 promote / 判定已完成（幂等）。

    ``payload_ref`` 是**真正不透明 token**（模式 ``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``）：
    不含 ``/``、``\\``、``:``、空白，**不可能是绝对路径或目录遍历引用**；应用层不得
    把它当文件系统路径解析或拼接。实现生成的示例：``stage-rev-0001``。哈希字段与
    ``RevisionSnapshot`` 内容哈希为同一规则（64 位小写十六进制，大写输入归一为小写）。
    """

    payload_ref: str
    product_key: str
    revision_id: str
    product_sha256: str
    media_manifest_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload_ref", _normalize_opaque_ref(self.payload_ref, field="payload_ref"))
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(self, "product_sha256", _normalize_sha256(self.product_sha256, field="product_sha256"))
        object.__setattr__(
            self,
            "media_manifest_sha256",
            _normalize_sha256(self.media_manifest_sha256, field="media_manifest_sha256"),
        )


@runtime_checkable
class RevisionSnapshotRepository(Protocol):
    """Revision 内容快照的文件侧存储 Port（S1-03 实现，S1-04 消费）。

    只冻结零 IO 预计算 + 两阶段写入语义（``plan → stage → promote → discard_staged``），
    **不含任何实现 / 路径知识**：正式布局
    ``revisions/<product_key>/<revision_id>/``、暂存区位置、符号链接防护、原子写
    与 fsync 全部属于 S1-03 实现职责；应用层（S1-04）不得接触路径。

    ``payload_ref`` 为**真正不透明 token**（opaque token，模式
    ``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``），不是绝对路径（not an absolute
    path），也不可能是目录遍历形态；应用层不得解析或拼接。

    错误约定（实现抛出；码见 ``errors.py``）：

    - 权威侧已有同 ``(product_key, revision_id)`` 修订且内容不同 → ``ConflictError``。
    - 暂存内容缺失但语义要求存在（如 promote） → ``NotFoundError``；
      ``discard_staged`` 例外：幂等，不存在视为已清理。
    - sha256 / token 参数非法 → ``InvalidArgumentError``。
    """

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        """零 IO / 无副作用地预计算 ``snapshot`` 的 artifact（S1-04C1 加法扩展）。

        **不创建目录、不读取或写入任何文件、不要求 data root 已初始化**，也不触碰
        任何受管布局；同一 snapshot 重复调用返回严格相等的 artifact（确定性）。
        ``payload_ref`` 由 ``(product_key, revision_id)`` 稳定派生，保持 ``stage-``
        前缀的 **opaque token**（不含路径内容，不是绝对路径、不可能是目录遍历形态；
        应用层不得当路径解析），哈希只来自 snapshot 内容。

        ``stage(snapshot)`` 必须复用本方法作为**唯一 artifact 规则**，并返回与
        ``plan(snapshot)`` **完全相同的 artifact**（含同内容幂等命中）；Mutation
        可在任何文件写入前获得与 stage 完全一致的 payload_ref/哈希。
        """
        ...

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        """把 ``snapshot`` 写入**非权威**暂存区并返回可恢复引用。

        只创建临时产物与解析记录：不触碰权威 Revision 区、不产生 Revision 元数据、
        对任何读取面不可见。同一 ``(product_key, revision_id)`` 已存在**内容不同**
        的暂存产物时抛 ``ConflictError``（调用方先 ``discard_staged`` 再重试）；
        内容相同视为幂等，返回对应 artifact。
        """
        ...

    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None:
        """按不透明 ``payload_ref`` 取回暂存引用；不存在返回 None。

        幂等恢复语义：``promote`` 完成之后、``discard_staged`` 之前，本方法仍应
        返回同一 artifact（即使暂存内容已迁移到权威侧），使 S1-04 能依 artifact
        内 ``(product_key, revision_id, 哈希)`` 调 ``get`` 判定 promote 是否已完成，
        从而在「promote 成功但 journal 未 completed」的崩溃窗口内不重复写正式数据。
        """
        ...

    def promote(self, artifact: StagedRevisionArtifact) -> None:
        """把暂存内容提升为权威 Revision（S1-04 在 pending journal 之后调用）。

        实现**必须**保证：

        - **原子**：成功前读取面不得看到部分内容；失败不得留下半成品（要么仍是
          旧状态，要么已是完整新状态）。
        - **幂等同内容**：权威侧已有同 ``(product_key, revision_id)`` 且两份文档
          哈希与 artifact 一致 → 直接成功返回（不重复写入、不报错）。
        - **冲突拒绝**：权威侧已有同 ``(product_key, revision_id)`` 但哈希不一致
          → 抛 ``ConflictError``（不允许覆盖既有 Revision）。
        - 暂存内容缺失（从未 stage 或已被 discard）→ 抛 ``NotFoundError``。

        媒体 blob 的可用性由编排方经 ``MediaBlobRepository`` 先行保证（V2 9.5 /
        10.1：素材复制与哈希校验先于 Revision 提交）；本 Port 不负责 blob 写入。
        调用方在 journal 标记 completed 之后调用 ``discard_staged`` 清理暂存区。
        """
        ...

    def discard_staged(self, payload_ref: str) -> None:
        """丢弃 ``payload_ref`` 对应的暂存内容与解析记录（幂等清理）。

        调用方在 journal 标记 completed **之后**清理。不存在的引用同样成功返回，
        以容忍「journal 完成与清理之间崩溃」留下的孤儿暂存记录（幂等、无副作用）。
        """
        ...

    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None:
        """读取已提交的**权威** Revision 内容快照；不存在返回 None。

        返回快照的两份 JSON 与权威侧存储内容一致；调用方可比较其内容哈希与
        artifact 哈希以判定 promote 是否已完成（崩溃恢复幂等判定），但不得修改
        返回的不可变快照。
        """
        ...


@runtime_checkable
class MediaBlobRepository(Protocol):
    """媒体 Blob 内容寻址存储 Port（V2 10.1；本阶段只含 put/get/contains，**无 delete**）。

    以 blob 字节的 SHA-256 作为寻址键，单份存储、内容去重；manifest 只引用 sha256，
    不复制内容。物理实现（目录、Blob Store、垃圾回收策略）属 S1-03 及后续媒体阶段，
    本层无实现。sha256 统一 64 位小写十六进制（可接受大写输入，实现归一为小写）。
    """

    def put(self, blob: bytes) -> str:
        """写入 blob 并返回由**内容**计算的小写 SHA-256。

        不接受调用方提供哈希；相同内容的重复 put 幂等（返回相同哈希，不重复占用）。
        实现须保证 put 成功返回后，``get`` / ``contains`` 能解析该内容（可见性）；
        媒体格式 / 尺寸 / 最小边等校验属上层确定性门禁，不属本 Port。
        """
        ...

    def get(self, sha256: str) -> bytes | None:
        """按 sha256 取回已存入的 blob；不存在返回 None。非法 sha256 抛 InvalidArgumentError。"""
        ...

    def contains(self, sha256: str) -> bool:
        """判断给定 sha256 的 blob 是否已存在。非法 sha256 抛 InvalidArgumentError。"""
        ...
