"""``commerce_ops.application.intake.workflow_upload``：Intake 上传 + 创建 Session（S3-04B1）。

本模块实现 S3-04 网页入库第一步的 **Application 侧**上传合同与创建 Intake
Session 用例（plans/2026-09-06-v2-s3-04-web-intake.md §2 步骤 1–2、§5 S3-04B1）。
Web 只提交**原始自然语言**与**显式文件 bytes**；服务经注入的
``IntakeUploadPort``（由 S3-04C 的 ``infrastructure.intake`` 用 product-ingest
实现，做隔离暂存与确定性图片门禁）**一次**获得 canonical JSON manifest 与脱敏
``MediaFact`` 集合、逐文件 accepted/rejected 结果，随后经
``review.create_intake_session`` 创建 **DRAFT** Session 并 ``Repository.create``
**一次**。本模块**不实现** AI、审核、Web、文件基础设施或媒体解码（这些都是
其它阶段/层）；**不出现 Path / 文件句柄**，媒体一律以显式 bytes 传递。

纯 Application 纪律（与同包 apply/compile/review 一致）：只用 Python 标准库 +
已冻结 ``application.contracts`` + 同包 ``contracts`` / ``review`` / ``compile``
public API；不导入 infrastructure / adapters / product-ingest / web / worker /
SQLite / 渠道实现，不读取或写入数据根、环境变量或路径，媒体内容只经注入 Port
传递。错误 details 一律不回显正文、文件名或 bytes；``repr`` 一律 ``<redacted>``。

公开对象（冻结）：

- ``UploadFileInput``：一条显式上传输入（不透明 ``file_ref`` 关联 token +
  内容 ``content`` bytes）。
- ``UploadIssueCode``：确定性门禁的稳定逐文件问题码（拒绝原因机器 token；
  中文展示由 Web 映射）。
- ``AcceptedUpload`` / ``RejectedUpload``：逐文件结果。合格项携带脱敏
  ``MediaFact``；拒绝项携带有序 ``UploadIssueCode``。
- ``PreparedUpload``：上传成功值 —— canonical JSON object ``manifest_json``
  （bytes，将原样存入 Session ``input_manifest_json``）+ 逐文件
  ``accepted`` / ``rejected``。构造即校验 manifest 为 canonical object、媒体
  ID 唯一且逐文件结果自洽（Port 无法伪造非法值）。
- ``IntakeUploadPort``：上传/门禁 Port（仅 Protocol，S3-04C 实现）。
- ``CreateIntakeCommand``：创建命令（``session_id`` / 可选 ``natural_language`` /
  有序 ``uploads`` / ``context``）。
- ``CreateIntakeResult``：创建结果（``session_id`` + 逐文件结果原样随结果返回，
  供 Web 立即逐项展示）。
- ``IntakeSessionCreationService``：服务（``create`` 入口）。依赖注入
  ``IntakeSessionRepository`` + ``IntakeUploadPort``。

固定流程（顺序不可调换，``create`` 入口）：

1. **前置门禁（任何 IO/Port 调用之前）**：命令类型/形状、capability
   ``PRODUCT_WRITE``（Viewer 与维护只读不得创建）、“至少非空自然语言或一项
   上传”。
2. **重复防护（任何写入/Port 调用之前）**：``Repository.get(session_id)`` 已存在
   → ``ConflictError``（不覆盖既有 Session、不做任何 staging / Repository 写入；
   = 重复 ID 的**零额外写入**）。并发竞争时 ``Repository.create`` 自身抛
   ``ConflictError`` 亦原样透传（不覆盖、不清理）。
3. **上传**：``IntakeUploadPort.upload(session_id, uploads)`` 只调用**一次**；
   服务校验返回值为合法 ``PreparedUpload``（类型 + 逐文件结果 file_ref 均来自
   本次提交、无未知/重复关联），非法 Port 结果在任何持久化前失败。
4. **可创建判定**：非空自然语言或至少一个合格媒体其一存在即可创建；全部拒绝
   且无文本 → 阻断（在 Repository 写入前失败；逐项拒绝已随 Port 结果返回）。
5. **持久化**：``review.create_intake_session`` 构造 DRAFT（version 0，
   ``input_manifest_json = PreparedUpload.manifest_json``，临时
   ``input_text = natural_language``），``Repository.create`` 恰一次；重复
   Session（并发竞争）不覆盖、不清理。
6. 返回 ``CreateIntakeResult``（携带逐文件结果，供逐项拒绝随结果返回）。

manifest 语义：``PreparedUpload.manifest_json`` 是 **canonical JSON object**
文本（UTF-8、顶层 object、键按码点排序、无重复键、数字只允许整数、拒绝
NaN/Infinity/溢出）。服务将其**原样**存入 Session ``input_manifest_json``（对
本层保持不透明；后续 AI/审核阶段由 product-ingest / S3-04C 解码）。合格媒体
“完全重复只保留一份”，故 accepted 的 ``media_id`` 全局唯一（构造即强制），与
``MediaFact`` 集合一一对应（“MediaFact 唯一且与 accepted 结果一致”）。

错误约定：参数/形状非法抛 ``InvalidArgumentError``；Viewer 缺
``product.write`` 抛 ``PermissionDeniedError``（reason ``product_write_required``）；
重复 Session 抛 ``ConflictError``；非法 Port 结果/损坏 manifest 抛
``ConfigurationError``。全部 details 只含固定 ``field`` / ``reason``，**绝不回显**
正文、文件名、bytes、repr、路径或 secret。稳定 reason（追加须 Codex 审核）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)

from .compile import MediaFact
from .contracts import (
    MAX_INPUT_TEXT,
    IntakeSessionRepository,
    _canonical_dumps,
    _clean_opaque,
    _clean_optional_long_text,
    _decode_strict_object,
)
from .review import create_intake_session

__all__ = [
    "UploadIssueCode",
    "UploadFileInput",
    "AcceptedUpload",
    "RejectedUpload",
    "PreparedUpload",
    "IntakeUploadPort",
    "CreateIntakeStatus",
    "CreateIntakeCommand",
    "CreateIntakeResult",
    "IntakeSessionCreationService",
]

# ---------------------------------------------------------------------------
# 稳定 reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 命令类型/形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 缺少 product.write 能力（与 Apply 门禁同一 reason）
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: 没有自然语言且没有一项上传
_REASON_EMPTY_INPUT = "empty_input"
#: 全部媒体被拒绝且没有自然语言（阻断创建）
_REASON_ALL_REJECTED_NO_TEXT = "all_rejected_no_text"
#: 依赖注入不满足契约
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
#: 重复 Session（不覆盖、不清理）
_REASON_DUPLICATE_SESSION = "duplicate_session"
#: Port 返回了非 PreparedUpload / 引用未知或重复 file_ref（Port 违约）
_REASON_UPLOAD_RESULT_INVALID = "upload_result_invalid"
#: manifest 非 canonical JSON object
_REASON_MANIFEST_INVALID = "manifest_invalid"
#: PreparedUpload 结构/媒体唯一性违约
_REASON_PREPARED_UPLOAD_INVALID = "prepared_upload_invalid"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _config(field: str, reason: str, message: str) -> ConfigurationError:
    """稳定 ConfigurationError（details 只含 field+reason）。"""
    return ConfigurationError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"the service requires a {field} dependency")


def _canonical_manifest_bytes(value: object) -> bytes:
    """校验 manifest 为 canonical JSON object bytes（构造即校验）。

    manifest 以 UTF-8 编码；顶层 object；键按码点排序（canonical）；无重复键；
    数字只允许整数（拒绝 binary float / NaN / Infinity / 溢出形态）。通过后
    返回**原样** bytes（含逐字节等价）。失败抛 ``ConfigurationError``（不回显
    内容）。
    """
    if not isinstance(value, bytes):
        raise _config("manifest_json", _REASON_MANIFEST_INVALID,
                      "the upload manifest must be bytes")
    if not value:
        raise _config("manifest_json", _REASON_MANIFEST_INVALID,
                      "the upload manifest must not be empty")
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        raise _config("manifest_json", _REASON_MANIFEST_INVALID,
                      "the upload manifest must be UTF-8 encoded") from None
    try:
        parsed = _decode_strict_object(text, field="manifest_json", reject_float=True)
    except InvalidArgumentError as exc:
        raise _config("manifest_json", _REASON_MANIFEST_INVALID,
                      "the upload manifest violates strict JSON object rules") from exc
    if _canonical_dumps(parsed) != text:
        raise _config("manifest_json", _REASON_MANIFEST_INVALID,
                      "the upload manifest must be canonical JSON text")
    return value


# ---------------------------------------------------------------------------
# 逐文件问题码 / 输入 / 逐文件结果
# ---------------------------------------------------------------------------


class UploadIssueCode(StrEnum):
    """确定性媒体门禁的稳定逐文件问题码（拒绝原因机器 token）。

    由 S3-04C 的 ``IntakeUploadPort`` 实现（product-ingest 适配）按 S3-01
    确定性门禁产生；本层只冻结稳定码集合，**不**解释图片格式/解码/尺寸，也不
    映射中文（中文展示由 Web 层处理）。追加/改码须 Codex 审核。
    """

    #: 文件为空（0 bytes）
    EMPTY = "empty"
    #: 无法完整解码为受支持图片
    DECODE_FAILED = "decode_failed"
    #: 格式不受支持 / 扩展名-声明-检测不一致
    FORMAT_UNSUPPORTED = "format_unsupported"
    #: 应用 EXIF 方向后宽 > 高（只接受竖图 width <= height）
    ORIENTATION_INVALID = "orientation_invalid"
    #: 最小边小于门限（>= 800px）
    DIMENSIONS_TOO_SMALL = "dimensions_too_small"
    #: 单文件超过大小门限
    TOO_LARGE = "too_large"
    #: 超过文件数量/总字节门限
    TOO_MANY_FILES = "too_many_files"


@dataclass(frozen=True, slots=True, init=False, repr=False)
class UploadFileInput:
    """一条显式上传输入（不可变；构造即校验，fail-closed）。

    只承载**显式文件 bytes**（无 Path / 文件句柄 / 客户端相对路径）与不透明
    ``file_ref``（Web 侧关联 token，用于把逐文件结果映射回原始选择）。内容可为
    空 bytes（此时由门禁按 ``empty`` 拒绝，本层不在构造期拦截）。
    ``file_ref`` 在同一命令内必须唯一（构造即校验）。
    """

    file_ref: str
    content: bytes

    def __init__(self, *, file_ref: object, content: object) -> None:
        if not isinstance(content, bytes):
            raise _invalid("content", "invalid_type", "content must be file bytes")
        object.__setattr__(self, "file_ref", _clean_opaque(file_ref, field="file_ref"))
        object.__setattr__(self, "content", content)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AcceptedUpload:
    """一项合格媒体（不可变）：``file_ref`` + 脱敏 ``MediaFact``。

    ``fact.media_id`` 为 Infra 分配的临时媒体 ID（映射键）；媒体已进入隔离暂存。
    不接受 decode_failed 媒体为 accepted（门禁合格项必然是完整元数据媒体）。
    """

    file_ref: str
    fact: MediaFact

    def __init__(self, *, file_ref: object, fact: object) -> None:
        if not isinstance(fact, MediaFact):
            raise _invalid("fact", "invalid_type", "an accepted upload must carry a MediaFact")
        if fact.decode_failed:
            raise _invalid("fact", "invalid_type",
                           "an accepted media must not be marked decode_failed")
        object.__setattr__(self, "file_ref", _clean_opaque(file_ref, field="file_ref"))
        object.__setattr__(self, "fact", fact)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class RejectedUpload:
    """一项被拒绝的上传（不可变）：``file_ref`` + 有序问题码（至少一项）。

    逐项拒绝**随结果返回**，由 Web 立即展示中文原因。问题码为稳定机器 token。
    """

    file_ref: str
    issues: tuple[UploadIssueCode, ...]

    def __init__(self, *, file_ref: object, issues: object) -> None:
        cleaned_ref = _clean_opaque(file_ref, field="file_ref")
        if isinstance(issues, (str, bytes)) or not isinstance(issues, (list, tuple)):
            raise _invalid("issues", "invalid_type", "issues must be an iterable of UploadIssueCode")
        cleaned: list[UploadIssueCode] = []
        for item in issues:
            if not isinstance(item, UploadIssueCode):
                raise _invalid("issues", "invalid_type",
                               "issues must contain only UploadIssueCode values")
            cleaned.append(item)
        if not cleaned:
            raise _invalid("issues", "empty", "a rejected upload must carry at least one issue")
        object.__setattr__(self, "file_ref", cleaned_ref)
        object.__setattr__(self, "issues", tuple(cleaned))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# PreparedUpload（上传成功值；构造即校验）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class PreparedUpload:
    """一次上传的**成功**值（不可变；构造即校验，fail-closed）。

    - ``manifest_json``：canonical JSON object bytes（原样存入 Session
      ``input_manifest_json``）。
    - ``accepted`` / ``rejected``：逐文件结果（可读顺序）。
    - ``media_facts``：accepted 的脱敏 ``MediaFact`` 集合（媒体 ID 全局唯一，
      只读推导；与 accepted 结果一一对应 —— “MediaFact 唯一且与 accepted 结果
      一致”）。

    构造即校验：manifest 必须为 canonical object bytes；accepted / rejected 成员
    类型合法；accepted 的 ``media_id`` 全局唯一（完全重复只保留一份）；同一
    ``file_ref`` 不得同时出现在 accepted 与 rejected、也不得重复。全部失败抛
    ``ConfigurationError``（不回显正文/文件名/bytes）。
    """

    manifest_json: bytes
    accepted: tuple[AcceptedUpload, ...]
    rejected: tuple[RejectedUpload, ...]

    def __init__(
        self,
        *,
        manifest_json: object,
        accepted: object,
        rejected: object,
    ) -> None:
        _canonical_manifest_bytes(manifest_json)
        if isinstance(accepted, (str, bytes)) or not isinstance(accepted, (list, tuple)):
            raise _config("accepted", _REASON_PREPARED_UPLOAD_INVALID,
                          "accepted must be an iterable of AcceptedUpload")
        if isinstance(rejected, (str, bytes)) or not isinstance(rejected, (list, tuple)):
            raise _config("rejected", _REASON_PREPARED_UPLOAD_INVALID,
                          "rejected must be an iterable of RejectedUpload")
        cleaned_accepted = tuple(accepted)
        cleaned_rejected = tuple(rejected)
        if not all(isinstance(item, AcceptedUpload) for item in cleaned_accepted):
            raise _config("accepted", _REASON_PREPARED_UPLOAD_INVALID,
                          "accepted must contain only AcceptedUpload values")
        if not all(isinstance(item, RejectedUpload) for item in cleaned_rejected):
            raise _config("rejected", _REASON_PREPARED_UPLOAD_INVALID,
                          "rejected must contain only RejectedUpload values")
        # 媒体 ID 全局唯一（完全重复只保留一份）；file_ref 全局唯一且 accepted /
        # rejected 不重叠。
        seen_media: set[str] = set()
        seen_ref: set[str] = set()
        for item in cleaned_accepted:
            if item.fact.media_id in seen_media:
                raise _config("accepted", _REASON_PREPARED_UPLOAD_INVALID,
                              "accepted media ids must be unique")
            seen_media.add(item.fact.media_id)
            if item.file_ref in seen_ref:
                raise _config("file_ref", _REASON_PREPARED_UPLOAD_INVALID,
                              "a file_ref must appear at most once across outcomes")
            seen_ref.add(item.file_ref)
        for item in cleaned_rejected:
            if item.file_ref in seen_ref:
                raise _config("file_ref", _REASON_PREPARED_UPLOAD_INVALID,
                              "a file_ref must appear at most once across outcomes")
            seen_ref.add(item.file_ref)
        object.__setattr__(self, "manifest_json", manifest_json)
        object.__setattr__(self, "accepted", cleaned_accepted)
        object.__setattr__(self, "rejected", cleaned_rejected)

    @property
    def media_facts(self) -> tuple[MediaFact, ...]:
        """accepted 的脱敏 ``MediaFact`` 集合（媒体 ID 唯一）。"""
        return tuple(item.fact for item in self.accepted)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# IntakeUploadPort（仅 Protocol，S3-04C 实现）
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeUploadPort(Protocol):
    """上传 + 确定性门禁 Port（S3-04C 用 product-ingest 实现；本层无实现）。

    一次调用处理一个 ``session_id`` 下的一批显式上传 bytes：完成确定性门禁
    （解码/格式/方向/尺寸/去重/限流），合格媒体进入隔离暂存并分配唯一临时
    ``media_id``，返回带 canonical manifest 与逐文件结果的 ``PreparedUpload``。
    完全重复只保留一份；感知相近只 warning（后续由 Web 展示，不属本步骤阻断）。

    实现须遵守（S3-04C 验收）：失败不得留下部分/孤立媒体；错误不得回显路径/
    文件名/bytes/正文；**一次调用只调用一次**（本服务保证）。
    """

    def upload(
        self,
        session_id: str,
        uploads: tuple[UploadFileInput, ...],
    ) -> PreparedUpload:
        """处理 ``session_id`` 下的一批上传；返回 ``PreparedUpload``。"""
        ...


# ---------------------------------------------------------------------------
# CreateIntakeCommand / Result
# ---------------------------------------------------------------------------


class CreateIntakeStatus(StrEnum):
    """``IntakeSessionCreationService.create`` 的终态。"""

    #: Session 已创建为 DRAFT（version 0）
    CREATED = "created"


@dataclass(frozen=True, slots=True, init=False, repr=False)
class CreateIntakeCommand:
    """一次创建 Intake Session 的命令（不可变；构造即校验，fail-closed）。

    只承载调度输入：``session_id``（Web/入口生成的不透明 token；Port 与
    Repository 共用）、可选 ``natural_language``（原始自然语言，临时值，不入
    正式 Revision）、有序 ``uploads``（显式文件 bytes；``file_ref`` 唯一）与
    ``context``（``ExecutionContext``；``created_by`` 取 ``context.actor``）。
    本命令不含 Path / 文件句柄 / 客户端相对路径 / 正文路径 / 模型文本。
    """

    session_id: str
    natural_language: str | None
    uploads: tuple[UploadFileInput, ...]
    context: ExecutionContext

    def __init__(
        self,
        *,
        session_id: object,
        natural_language: object = None,
        uploads: object = (),
        context: object,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           "context must be an ExecutionContext")
        if isinstance(uploads, (str, bytes)) or not isinstance(uploads, (list, tuple)):
            raise _invalid("uploads", _REASON_REQUEST_INVALID,
                           "uploads must be an iterable of UploadFileInput")
        cleaned_uploads = tuple(uploads)
        seen_ref: set[str] = set()
        for index, item in enumerate(cleaned_uploads):
            if not isinstance(item, UploadFileInput):
                raise _invalid(f"uploads[{index}]", _REASON_REQUEST_INVALID,
                               "uploads must contain only UploadFileInput values")
            if item.file_ref in seen_ref:
                raise _invalid("uploads", _REASON_REQUEST_INVALID,
                               "uploads must not repeat a file_ref")
            seen_ref.add(item.file_ref)
        cleaned_text = _clean_optional_long_text(
            natural_language, field="natural_language", max_length=MAX_INPUT_TEXT)
        object.__setattr__(self, "session_id",
                           _clean_opaque(session_id, field="session_id"))
        object.__setattr__(self, "natural_language", cleaned_text)
        object.__setattr__(self, "uploads", cleaned_uploads)
        object.__setattr__(self, "context", context)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class CreateIntakeResult:
    """一次 ``IntakeSessionCreationService.create`` 的**终态**结果（不可变）。

    结果携带 ``session_id`` / ``status`` 与逐文件 ``accepted`` / ``rejected``
    结果（与 ``PreparedUpload`` 相同值原样返回，供 Web 立即逐项展示 —— 逐项
    拒绝随结果返回）。不含正文、路径、媒体 bytes 或模型 raw text（``repr``
    恒为 ``<redacted>``）。
    """

    session_id: str
    status: CreateIntakeStatus
    accepted: tuple[AcceptedUpload, ...]
    rejected: tuple[RejectedUpload, ...]

    def __init__(
        self,
        *,
        session_id: object,
        accepted: object,
        rejected: object,
    ) -> None:
        if not isinstance(accepted, tuple) or not isinstance(rejected, tuple):
            raise _invalid("outcome", _REASON_REQUEST_INVALID,
                           "create result outcome must be tuples")
        if not all(isinstance(item, AcceptedUpload) for item in accepted) \
                or not all(isinstance(item, RejectedUpload) for item in rejected):
            raise _invalid("outcome", _REASON_REQUEST_INVALID,
                           "create result outcome contains invalid values")
        object.__setattr__(self, "session_id",
                           _clean_opaque(session_id, field="session_id"))
        object.__setattr__(self, "status", CreateIntakeStatus.CREATED)
        object.__setattr__(self, "accepted", accepted)
        object.__setattr__(self, "rejected", rejected)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# IntakeSessionCreationService
# ---------------------------------------------------------------------------


class IntakeSessionCreationService:
    """创建 DRAFT Intake Session 的组合服务（固定流程见模块 docstring）。

    依赖全部为 Application Port/服务实例：

    - ``sessions``：``IntakeSessionRepository``（读取重复检查 + ``create``）。
    - ``upload``：``IntakeUploadPort``（S3-04C 的 product-ingest 适配）。

    本服务**不导入**任何基础设施实现，不读取环境变量/路径，不解析 manifest
    业务内容，不复制 S3-04C 的媒体解码/暂存。capability ``PRODUCT_WRITE``、
    空输入与重复 Session 在任何 Port / Repository 写入前判定。
    """

    __slots__ = ("_sessions", "_upload")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        upload: IntakeUploadPort,
    ) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        _require_dependency(upload, IntakeUploadPort, "upload")
        self._sessions = sessions
        self._upload = upload

    # ------------------------------------------------------------ create

    def create(self, command: CreateIntakeCommand) -> CreateIntakeResult:
        """执行一次 Intake Session 创建（固定流程见模块 docstring）。

        capability ``PRODUCT_WRITE``、空输入与重复 Session 在**任何 IO/写入前**
        判定；随后 ``IntakeUploadPort`` 只调用一次；非法 Port 结果与“全部拒绝且
        无文本”在 Repository 写入前失败。成功时 ``review.create_intake_session``
        构造 DRAFT 并经 ``Repository.create`` 恰一次。
        """
        if not isinstance(command, CreateIntakeCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID,
                           "command must be a CreateIntakeCommand")
        self._require_product_write(command.context)
        self._require_non_empty_input(command)
        self._require_not_duplicate(command.session_id)
        prepared = self._upload_once(command)
        self._require_createable(command, prepared)
        session = create_intake_session(
            session_id=command.session_id,
            created_by=command.context.actor,
            input_manifest_json=prepared.manifest_json,
            input_text=command.natural_language,
        )
        # 并发竞争下的重复 ID 由 Repository 自身抛 ConflictError（原样透传；
        # 不覆盖既有 Session、不清理暂存）。
        self._sessions.create(session)
        return CreateIntakeResult(
            session_id=session.session_id,
            accepted=prepared.accepted,
            rejected=prepared.rejected,
        )

    # ------------------------------------------------------------ 共享门禁

    def _require_product_write(self, context: ExecutionContext) -> None:
        """capability PRODUCT_WRITE 在任何 IO / Port 调用前判定。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    def _require_non_empty_input(self, command: CreateIntakeCommand) -> None:
        """命令必须至少含非空自然语言或一项上传（否则无物可入库）。"""
        if command.natural_language is None and not command.uploads:
            raise InvalidArgumentError(
                "a create requires natural language or at least one upload",
                details={"reason": _REASON_EMPTY_INPUT},
            )

    def _require_not_duplicate(self, session_id: str) -> None:
        """重复防护：既有同名 Session → 冲突，**不做任何写入/Port 调用**。

        这让重复 Session 的失败是零额外写入的（不 staging、不 create、不清理），
        也不覆盖既有会话。并发竞争由 ``Repository.create`` 的 ``ConflictError``
        兜底（原样透传）。
        """
        if self._sessions.get(session_id) is not None:
            raise ConflictError(
                "an intake session with this id already exists; not overwriting it",
                details={"field": "session_id", "reason": _REASON_DUPLICATE_SESSION},
            )

    # ------------------------------------------------------------ 上传

    def _upload_once(self, command: CreateIntakeCommand) -> PreparedUpload:
        """把本次上传委托给 ``IntakeUploadPort`` **一次**，并校验其返回值。

        返回非 ``PreparedUpload``（或 Port 抛未知异常）→ 在任何持久化前以稳定
        ``ConfigurationError`` 失败。逐文件结果引用的 ``file_ref`` 必须来自本次
        提交、且不重复（未知/重复关联 = Port 违约，fail-closed）。
        """
        try:
            prepared = self._upload.upload(command.session_id, command.uploads)
        except (InvalidArgumentError, PermissionDeniedError, NotFoundError,
                InvalidStateError, ConfigurationError, ConflictError) as exc:
            # 稳定 commerce-ops 错误原样透传（含 PreparedUpload 构造拒绝）。
            raise
        except Exception as exc:
            raise _config("upload", _REASON_UPLOAD_RESULT_INVALID,
                          "the upload port failed") from exc
        if not isinstance(prepared, PreparedUpload):
            raise _config("upload", _REASON_UPLOAD_RESULT_INVALID,
                          "the upload port must return a PreparedUpload")
        self._require_known_file_refs(command, prepared)
        return prepared

    @staticmethod
    def _require_known_file_refs(
        command: CreateIntakeCommand,
        prepared: PreparedUpload,
    ) -> None:
        """逐文件结果必须引用本次提交的文件（不透明 token），且全局不重复。

        只校验“不引用未知文件 / 不重复”，不做覆盖式完整性要求（完全重复门禁可
        由 Port 内部折叠映射）。重复/未知关联一律判 Port 违约。
        """
        submitted: set[str] = {item.file_ref for item in command.uploads}
        seen: set[str] = set()
        for item in (*prepared.accepted, *prepared.rejected):
            if item.file_ref not in submitted:
                raise _config("file_ref", _REASON_UPLOAD_RESULT_INVALID,
                              "the upload port referenced an unsubmitted file")
            if item.file_ref in seen:
                raise _config("file_ref", _REASON_UPLOAD_RESULT_INVALID,
                              "the upload port repeated a file_ref")
            seen.add(item.file_ref)

    @staticmethod
    def _require_createable(
        command: CreateIntakeCommand,
        prepared: PreparedUpload,
    ) -> None:
        """非空自然语言或至少一个合格媒体其一存在即可创建。

        “全部拒绝且无文本”→ 阻断创建（在任何 Repository 写入前失败）；逐项拒绝
        已随 ``prepared`` 由调用方返回（本层不丢弃）。合格媒体存在即可（含自然
        语言为空、仅媒体合格的情况）。
        """
        if command.natural_language is None and not prepared.accepted:
            raise InvalidArgumentError(
                "no qualified media and no natural language; nothing to create",
                details={"reason": _REASON_ALL_REJECTED_NO_TEXT},
            )
