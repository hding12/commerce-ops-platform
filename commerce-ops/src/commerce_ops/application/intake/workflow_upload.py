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

- ``UploadFileInput``：一条显式上传输入（``file_ref`` / 普通文件名
  ``client_filename`` / 客户端声明 ``declared_mime`` / ``content`` bytes；无
  Path / 文件句柄）。
- ``UploadIssueCode``：确定性门禁的稳定逐文件问题码（拒绝原因机器 token；
  中文展示由 Web 映射）。
- ``AcceptedUpload`` / ``DuplicateUpload`` / ``RejectedUpload``：逐文件结果 ——
  合格媒体携带脱敏 ``MediaFact``；完全重复（被去重）输入携带既有
  ``media_id``（不凭空丢失 ``file_ref``）；拒绝项携带有序 ``UploadIssueCode``。
- ``UploadWarning``：近似重复 warning（``left_media_id`` / ``right_media_id`` /
  ``distance``，媒体 ID 必须来自 accepted、左右不同、distance 非负）。
- ``PreparedUpload``：上传成功值 —— strict JSON object ``manifest_json``
  + 逐文件 ``accepted`` / ``duplicates`` / ``rejected`` + ``warnings``。构造即
  校验 manifest 为 strict object、媒体 ID 唯一、逐文件结果自洽、warnings/
  duplicates 引用的媒体 ID 来自 accepted（Port 无法伪造非法值）。
- ``IntakeUploadPort``：上传/门禁 Port（仅 Protocol，S3-04C 实现）。
- ``CreateIntakeCommand``：创建命令（``session_id`` / 可选 ``natural_language`` /
  有序 ``uploads`` / ``context``）。
- ``CreateIntakeResult``：创建结果（``session_id`` + 逐文件结果与 warnings 原样
  随结果返回，供 Web 立即逐项展示）。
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
   服务校验返回值为合法 ``PreparedUpload``（类型 + 逐文件结果恰好覆盖本次提交
   每个 ``file_ref`` 一次、无未知/重复关联），非法 Port 结果在任何持久化前失败。
4. **可创建判定**：非空自然语言或至少一个合格媒体其一存在即可创建；全部拒绝
   且无文本 → 阻断（在 Repository 写入前失败；逐项拒绝与完整重复结果已随 Port
   返回）。
5. **持久化**：``review.create_intake_session`` 构造 DRAFT（version 0，
   ``input_manifest_json = PreparedUpload.manifest_json``，临时
   ``input_text = natural_language``），``Repository.create`` 恰一次；重复
   Session（并发竞争）不覆盖、不清理。
6. 返回 ``CreateIntakeResult``（携带逐文件结果与 warnings，供逐项展示 —— 含
   完整重复的被去重输入，不凭空丢失 ``file_ref``）。

manifest 语义：``PreparedUpload.manifest_json`` 是 **strict JSON object** bytes
（UTF-8、顶层 object、无重复键、数字只允许整数、拒绝 binary float / NaN /
Infinity / 溢出；**不**再强制另一套通用排序/紧凑序列化 —— 直接接受
product-ingest ``ManifestDocument`` 的权威确定性输出）。服务将其**原样**（逐字
节）存入 Session ``input_manifest_json``（对本层保持不透明；后续 AI/审核阶段由
product-ingest / S3-04C 解码）。合格媒体
“完全重复只保留一份”，故 accepted 的 ``media_id`` 全局唯一（构造即强制），与
``MediaFact`` 集合一一对应（“MediaFact 唯一且与 accepted 结果一致”）；被去重
的重复输入经 ``duplicates`` 显式返回给 UI（不丢失 ``file_ref``），近似重复经
``warnings`` 返回。

错误约定：参数/形状非法抛 ``InvalidArgumentError``；Viewer 缺
``product.write`` 抛 ``PermissionDeniedError``（reason ``product_write_required``）；
重复 Session 抛 ``ConflictError``；非法 Port 结果/损坏 manifest 抛
``ConfigurationError``。全部 details 只含固定 ``field`` / ``reason``，**绝不回显**
正文、文件名、bytes、repr、路径或 secret。稳定 reason（追加须 Codex 审核）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol, runtime_checkable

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
    IntakeSession,
    IntakeSessionRepository,
    _clean_opaque,
    _clean_optional_long_text,
    _decode_strict_object,
)
from .review import create_intake_session

__all__ = [
    "UploadIssueCode",
    "UploadFileInput",
    "AcceptedUpload",
    "DuplicateUpload",
    "RejectedUpload",
    "UploadWarning",
    "PreparedUpload",
    "IntakeUploadPort",
    "IntakeUploadAppendPort",
    "CreateIntakeStatus",
    "CreateIntakeCommand",
    "CreateIntakeResult",
    "AppendMediaCommand",
    "AppendMediaResult",
    "IntakeMediaUploadService",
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
#: manifest 非 strict JSON object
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


def _manifest_object_bytes(value: object) -> bytes:
    """校验 manifest 为 strict JSON object bytes（构造即校验）。

    manifest 以 UTF-8 编码；顶层 object；无重复键；数字只允许整数（拒绝 binary
    float / NaN / Infinity / 溢出形态）。**不**要求键排序或紧凑序列化：直接接受
    product-ingest ``ManifestDocument.to_json_bytes()`` 的权威确定性输出（其
    indent/sort_keys 由 product-ingest 决定），本层只做内容门禁、不再强制另一套
    通用排序/紧凑格式。通过后返回**原样** bytes（逐字节原样保存）。失败抛
    ``ConfigurationError``（不回显内容）。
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
        _decode_strict_object(text, field="manifest_json", reject_float=True)
    except InvalidArgumentError as exc:
        raise _config("manifest_json", _REASON_MANIFEST_INVALID,
                      "the upload manifest violates strict JSON object rules") from exc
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
    #: 批次总字节超过门限
    BATCH_TOO_LARGE = "batch_too_large"
    #: 超过文件数量门限
    TOO_MANY_FILES = "too_many_files"
    #: 内部处理失败（归一编码 / 隔离写入等）
    PROCESSING_FAILED = "processing_failed"


@dataclass(frozen=True, slots=True, init=False, repr=False)
class UploadFileInput:
    """一条显式上传输入（不可变；构造即校验，fail-closed）。

    只承载**显式文件 bytes**（无 Path / 文件句柄 / 客户端相对路径）与不透明
    ``file_ref``（Web 侧关联 token，用于把逐文件结果映射回原始选择），并严格
    携带普通文件名 ``client_filename`` 与客户端声明 ``declared_mime``。

    - ``client_filename``：普通文件名字符串（非 Path / 路径对象）；构造即拒绝
      空名、控制字符、路径分隔符（``/``、``\\``）以及 UTF-8 编码超过
      180 bytes 的过长名。具体扩展名/内容/声明一致性仍由 ``IntakeUploadPort``
      （S3-04C）判定，本层不做格式解释。
    - ``declared_mime``：客户端声明 MIME，构造即校验形状（``type/subtype``，
      RFC token 字符）；具体 MIME/格式一致性由 Port 判定。
    - ``content``：可为空 bytes（由门禁按 ``empty`` 拒绝，本层不在构造期拦截）。

    错误与 ``repr`` 均不回显 ``client_filename`` / ``declared_mime`` / bytes。
    ``file_ref`` 在同一命令内必须唯一（构造即校验）。
    """

    file_ref: str
    client_filename: str
    declared_mime: str
    content: bytes

    def __init__(
        self,
        *,
        file_ref: object,
        client_filename: object,
        declared_mime: object,
        content: object,
    ) -> None:
        if not isinstance(content, bytes):
            raise _invalid("content", "invalid_type", "content must be file bytes")
        cleaned_name = _clean_client_filename(client_filename)
        cleaned_mime = _clean_declared_mime(declared_mime)
        object.__setattr__(self, "file_ref", _clean_opaque(file_ref, field="file_ref"))
        object.__setattr__(self, "client_filename", cleaned_name)
        object.__setattr__(self, "declared_mime", cleaned_mime)
        object.__setattr__(self, "content", content)

    def __repr__(self) -> str:
        return _redacted_repr(self)


#: 普通文件名：拒绝路径分隔符（/、\\）与控制字符；允许空格与 Unicode。
_FILENAME_PATH_SEP_RE: Final[re.Pattern[str]] = re.compile(r"[/\\]")
_FILENAME_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
#: 普通文件名 UTF-8 编码最大长度（bytes）：adapter 可用固定短序号前缀保留原文件
#: 名，仍不超常见单组件 255-byte 限制。
_CLIENT_FILENAME_MAX_UTF8_BYTES: Final[int] = 180
#: MIME ``type/subtype``：RFC 常见 token 字符（不含空白/控制/路径分隔符）。
_MIME_TOKEN = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*"
_MIME_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{_MIME_TOKEN}/{_MIME_TOKEN}$")


def _clean_client_filename(value: object) -> str:
    """普通文件名清洗：非空、无控制字符、无路径分隔符、UTF-8 不超过 180 bytes。

    只做“普通文件名”形状与长度边界校验，不做扩展名/格式/解码判定（由 Port
    实现）。失败抛 ``InvalidArgumentError``，不回显输入值。
    """
    if not isinstance(value, str):
        raise _invalid("client_filename", "invalid_type",
                       "client_filename must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid("client_filename", "empty",
                       "client_filename must not be empty")
    if _FILENAME_PATH_SEP_RE.search(stripped) is not None:
        raise _invalid("client_filename", "invalid_filename",
                       "client_filename must be a plain name without path separators")
    if _FILENAME_CONTROL_RE.search(stripped) is not None:
        raise _invalid("client_filename", "invalid_filename",
                       "client_filename must not contain control characters")
    if len(stripped.encode("utf-8")) > _CLIENT_FILENAME_MAX_UTF8_BYTES:
        raise _invalid("client_filename", "filename_too_long",
                       "client_filename exceeds the UTF-8 byte length limit")
    return stripped


def _clean_declared_mime(value: object) -> str:
    """客户端声明 MIME 清洗：只校验 ``type/subtype`` 形状。

    具体 MIME/格式/解码一致性由 Port 判定；本层只拒绝空、非法形状。失败抛
    ``InvalidArgumentError``，不回显输入值。
    """
    if not isinstance(value, str):
        raise _invalid("declared_mime", "invalid_type",
                       "declared_mime must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid("declared_mime", "empty",
                       "declared_mime must not be empty")
    if _MIME_RE.fullmatch(stripped) is None:
        raise _invalid("declared_mime", "invalid_mime",
                       "declared_mime must be a type/subtype MIME token")
    return stripped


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


@dataclass(frozen=True, slots=True, init=False, repr=False)
class DuplicateUpload:
    """一项**完全重复**（被去重）的上传输入（不可变；构造即校验）。

    确定性门禁“完全重复只保留一份”：与已 accepted 媒体字节相同的输入不新增
    暂存媒体，而是**归入既有媒体**并返回明确结果，使 ``file_ref`` 不凭空丢失
    （Web 可展示“与 X 完全重复，仅保留一份”）。

    ``file_ref`` 为原始输入关联 token；``media_id`` 必须引用 accepted 集合中
    的既有媒体（跨集合校验由 ``PreparedUpload`` 完成）。``repr`` 恒
    ``<redacted>``。
    """

    file_ref: str
    media_id: str

    def __init__(self, *, file_ref: object, media_id: object) -> None:
        object.__setattr__(self, "file_ref", _clean_opaque(file_ref, field="file_ref"))
        object.__setattr__(self, "media_id", _clean_opaque(media_id, field="media_id"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class UploadWarning:
    """一条近似重复 warning（不可变；构造即校验，fail-closed）。

    描述两片已 accepted 媒体感知相近（不自动删除、不阻断创建）。媒体 ID 必须
    来自 accepted 集合（跨集合校验由 ``PreparedUpload`` 完成）、左右不得相同；
    ``distance`` 为**非负整数**（product-ingest 的 ``hamming_distance`` 是整数；
    拒绝 bool / float / NaN / Infinity / 负值）。返回给 UI 供逐项展示。``repr``
    恒 ``<redacted>``。
    """

    left_media_id: str
    right_media_id: str
    distance: int

    def __init__(
        self,
        *,
        left_media_id: object,
        right_media_id: object,
        distance: object,
    ) -> None:
        cleaned_left = _clean_opaque(left_media_id, field="left_media_id")
        cleaned_right = _clean_opaque(right_media_id, field="right_media_id")
        if cleaned_left == cleaned_right:
            raise _invalid("right_media_id", "invalid_warning",
                           "a warning must reference two distinct media ids")
        cleaned_distance = _clean_distance(distance)
        object.__setattr__(self, "left_media_id", cleaned_left)
        object.__setattr__(self, "right_media_id", cleaned_right)
        object.__setattr__(self, "distance", cleaned_distance)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _clean_distance(value: object) -> int:
    """warning 距离：非负整数（product-ingest hamming_distance 是整数）。

    只接受 int；拒绝 bool / float（含 NaN/Inf）与负值。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid("distance", "invalid_type",
                       "distance must be a non-negative integer")
    if value < 0:
        raise _invalid("distance", "invalid_distance",
                       "distance must be non-negative")
    return value


# ---------------------------------------------------------------------------
# PreparedUpload（上传成功值；构造即校验）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class PreparedUpload:
    """一次上传的**成功**值（不可变；构造即校验，fail-closed）。

    - ``manifest_json``：strict JSON object bytes（原样存入 Session
      ``input_manifest_json``；接受 product-ingest ``ManifestDocument`` 权威输出，
      不要求排序/紧凑序列化）。
    - ``accepted``：合格媒体逐文件结果（可读顺序；媒体已隔离暂存）。
    - ``duplicates``：与 accepted **完全重复**（被去重）的输入 —— 不凭空丢失
      ``file_ref``，逐个映射到既有 ``media_id``。
    - ``rejected``：被拒绝的上传逐文件结果。
    - ``warnings``：近似重复 warning（媒体 ID 必须来自 accepted、左右不同、
      distance 非负）。
    - ``media_facts``：accepted 的脱敏 ``MediaFact`` 集合（媒体 ID 全局唯一，
      只读推导；与 accepted 结果一一对应 —— “MediaFact 唯一且与 accepted 结果
      一致”）。

    构造即校验：manifest 必须为 strict JSON object bytes；各类成员类型合法；
    accepted 的 ``media_id`` 全局唯一（完全重复只保留一份）；``file_ref`` 在
    accepted / duplicates / rejected 之间全局唯一且不重叠；duplicates 与
    warnings 引用的 ``media_id`` 必须来自 accepted 集合。全部失败抛
    ``ConfigurationError``（不回显正文/文件名/bytes）。
    """

    manifest_json: bytes
    accepted: tuple[AcceptedUpload, ...]
    duplicates: tuple[DuplicateUpload, ...]
    rejected: tuple[RejectedUpload, ...]
    warnings: tuple[UploadWarning, ...]

    def __init__(
        self,
        *,
        manifest_json: object,
        accepted: object,
        rejected: object = (),
        duplicates: object = (),
        warnings: object = (),
    ) -> None:
        _manifest_object_bytes(manifest_json)
        cleaned_accepted = _clean_tuple(accepted, AcceptedUpload, "accepted")
        cleaned_duplicates = _clean_tuple(duplicates, DuplicateUpload, "duplicates")
        cleaned_rejected = _clean_tuple(rejected, RejectedUpload, "rejected")
        cleaned_warnings = _clean_tuple(warnings, UploadWarning, "warnings")
        # accepted 媒体 ID 全局唯一；file_ref 跨 accepted/duplicates/rejected 唯一。
        accepted_ids: set[str] = set()
        seen_ref: set[str] = set()
        for item in cleaned_accepted:
            if item.fact.media_id in accepted_ids:
                raise _config("accepted", _REASON_PREPARED_UPLOAD_INVALID,
                              "accepted media ids must be unique")
            accepted_ids.add(item.fact.media_id)
            _add_ref(seen_ref, item.file_ref)
        for item in cleaned_duplicates:
            if item.media_id not in accepted_ids:
                raise _config("duplicates", _REASON_PREPARED_UPLOAD_INVALID,
                              "a duplicate must map to an accepted media id")
            _add_ref(seen_ref, item.file_ref)
        for item in cleaned_rejected:
            _add_ref(seen_ref, item.file_ref)
        # warnings 引用的媒体 ID 必须来自 accepted。
        for item in cleaned_warnings:
            if item.left_media_id not in accepted_ids \
                    or item.right_media_id not in accepted_ids:
                raise _config("warnings", _REASON_PREPARED_UPLOAD_INVALID,
                              "a warning must reference accepted media ids only")
        object.__setattr__(self, "manifest_json", manifest_json)
        object.__setattr__(self, "accepted", cleaned_accepted)
        object.__setattr__(self, "duplicates", cleaned_duplicates)
        object.__setattr__(self, "rejected", cleaned_rejected)
        object.__setattr__(self, "warnings", cleaned_warnings)

    @property
    def media_facts(self) -> tuple[MediaFact, ...]:
        """accepted 的脱敏 ``MediaFact`` 集合（媒体 ID 唯一）。"""
        return tuple(item.fact for item in self.accepted)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _clean_tuple(value: object, cls: type, field: str) -> tuple:
    """校验为 cls 实例的可读序列并返回元组；否则 ConfigurationError。"""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise _config(field, _REASON_PREPARED_UPLOAD_INVALID,
                      f"{field} must be an iterable of {cls.__name__}")
    cleaned = tuple(value)
    if not all(isinstance(item, cls) for item in cleaned):
        raise _config(field, _REASON_PREPARED_UPLOAD_INVALID,
                      f"{field} must contain only {cls.__name__} values")
    return cleaned


def _add_ref(seen: set[str], file_ref: str) -> None:
    if file_ref in seen:
        raise _config("file_ref", _REASON_PREPARED_UPLOAD_INVALID,
                      "a file_ref must appear at most once across outcomes")
    seen.add(file_ref)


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


@runtime_checkable
class IntakeUploadAppendPort(Protocol):
    """既有 Session 的追加上传 Port（详情图编辑）。"""

    def append(
        self,
        session_id: str,
        uploads: tuple[UploadFileInput, ...],
    ) -> PreparedUpload:
        """把新媒体追加到既有 Session 暂存根，并返回合并后的 manifest。"""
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

    结果携带 ``session_id`` / ``status`` 与逐文件 ``accepted`` / ``duplicates`` /
    ``rejected`` 结果及 ``warnings``（与 ``PreparedUpload`` 相同值原样返回，供
    Web 立即逐项展示 —— 逐项拒绝与完整重复归入结果都随结果返回，不凭空丢失
    ``file_ref``）。不含正文、路径、媒体 bytes 或模型 raw text（``repr`` 恒为
    ``<redacted>``）。
    """

    session_id: str
    status: CreateIntakeStatus
    accepted: tuple[AcceptedUpload, ...]
    duplicates: tuple[DuplicateUpload, ...]
    rejected: tuple[RejectedUpload, ...]
    warnings: tuple[UploadWarning, ...]

    def __init__(
        self,
        *,
        session_id: object,
        accepted: object,
        duplicates: object = (),
        rejected: object = (),
        warnings: object = (),
    ) -> None:
        cleaned_accepted = _clean_tuple(accepted, AcceptedUpload, "accepted")
        cleaned_duplicates = _clean_tuple(duplicates, DuplicateUpload, "duplicates")
        cleaned_rejected = _clean_tuple(rejected, RejectedUpload, "rejected")
        cleaned_warnings = _clean_tuple(warnings, UploadWarning, "warnings")
        object.__setattr__(self, "session_id",
                           _clean_opaque(session_id, field="session_id"))
        object.__setattr__(self, "status", CreateIntakeStatus.CREATED)
        object.__setattr__(self, "accepted", cleaned_accepted)
        object.__setattr__(self, "duplicates", cleaned_duplicates)
        object.__setattr__(self, "rejected", cleaned_rejected)
        object.__setattr__(self, "warnings", cleaned_warnings)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AppendMediaCommand:
    """向既有 Intake Session 上传媒体，可选绑定到一个 Variant。"""

    session_id: str
    expected_version: int
    variant_id: str | None
    role: str
    uploads: tuple[UploadFileInput, ...]
    context: ExecutionContext

    def __init__(
        self,
        *,
        session_id: object,
        expected_version: object,
        variant_id: object = None,
        role: object = "detail",
        uploads: object,
        context: object,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, "context must be an ExecutionContext")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise _invalid("expected_version", _REASON_REQUEST_INVALID, "expected_version must be a non-negative integer")
        if not isinstance(uploads, (list, tuple)) or isinstance(uploads, (str, bytes)) or not uploads:
            raise _invalid("uploads", _REASON_REQUEST_INVALID, "uploads must not be empty")
        cleaned_uploads = tuple(uploads)
        if any(not isinstance(item, UploadFileInput) for item in cleaned_uploads):
            raise _invalid("uploads", _REASON_REQUEST_INVALID, "uploads must contain only UploadFileInput values")
        object.__setattr__(self, "session_id", _clean_opaque(session_id, field="session_id"))
        object.__setattr__(self, "expected_version", expected_version)
        object.__setattr__(
            self,
            "variant_id",
            None if variant_id is None else _clean_opaque(variant_id, field="variant_id"),
        )
        if role != "detail":
            raise _invalid("role", "invalid_role", "only detail media can be appended here")
        object.__setattr__(self, "role", "detail")
        object.__setattr__(self, "uploads", cleaned_uploads)
        object.__setattr__(self, "context", context)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False)
class AppendMediaResult:
    """追加上传结果（不含媒体 bytes）。"""

    session: IntakeSession
    accepted: tuple[AcceptedUpload, ...]
    duplicates: tuple[DuplicateUpload, ...]
    rejected: tuple[RejectedUpload, ...]
    warnings: tuple[UploadWarning, ...]

    def __repr__(self) -> str:
        return _redacted_repr(self)


class IntakeMediaUploadService:
    """追加上传并以一次 CAS 绑定到变体或放入未使用媒体。"""

    __slots__ = ("_sessions", "_upload")

    def __init__(self, *, sessions: IntakeSessionRepository, upload: IntakeUploadAppendPort) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        _require_dependency(upload, IntakeUploadAppendPort, "upload")
        self._sessions = sessions
        self._upload = upload

    def upload(self, command: AppendMediaCommand) -> AppendMediaResult:
        if not isinstance(command, AppendMediaCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID, "command must be an AppendMediaCommand")
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )
        session = self._sessions.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        if session.version != command.expected_version:
            raise ConflictError(
                "the intake session version drifted from the expected version",
                details={"reason": "version_mismatch"},
            )
        # 先复用审核状态机的写边界，再触碰暂存 Upload Port；AI_RUNNING、
        # APPLYING、APPLIED 等终态必须保持零上传副作用。
        from .review import _require_editable

        _require_editable(session)
        prepared = self._upload.append(command.session_id, command.uploads)
        if not isinstance(prepared, PreparedUpload):
            raise _config("upload", _REASON_UPLOAD_RESULT_INVALID, "the upload port must return a PreparedUpload")
        media_ids = [item.fact.media_id for item in prepared.accepted]
        media_ids.extend(item.media_id for item in prepared.duplicates)
        if media_ids:
            if command.variant_id is not None:
                from .review import append_media_to_variant

                try:
                    updated = append_media_to_variant(
                        session,
                        input_manifest_json=prepared.manifest_json,
                        media_ids=media_ids,
                        variant_id=command.variant_id,
                        role=command.role,
                    )
                except ConflictError as exc:
                    # 重新上传已绑定到同一详情图角色的素材是幂等重试：Adapter
                    # 已按内容寻址复用文件，Session 不需要再次递增版本。
                    if getattr(exc, "details", {}).get("reason") != "duplicate_role_media":
                        raise
                    updated = session
                else:
                    self._sessions.save(updated, expected_version=session.version)
            else:
                # 上传抽屉尚未选择变体时只登记为 unused；不改变既有绑定。
                from .review import _copy_proposal, _rebuild

                if session.proposal is None:
                    raise InvalidStateError(
                        "the intake session has no editable proposal",
                        details={"reason": "proposal_required"},
                    )
                bound = {
                    media_id
                    for style in session.proposal.styles
                    for variant in style.variants
                    for media_id in (*variant.hero_media_ids, *variant.detail_media_ids)
                }
                unused = tuple(
                    media_id
                    for media_id in media_ids
                    if media_id not in bound and media_id not in session.proposal.unused_media_ids
                )
                if unused:
                    updated = _rebuild(
                        session,
                        input_manifest_json=prepared.manifest_json,
                        proposal=_copy_proposal(
                            session.proposal,
                            unused_media_ids=session.proposal.unused_media_ids + unused,
                        ),
                    )
                    self._sessions.save(updated, expected_version=session.version)
                else:
                    updated = session
        else:
            updated = session
        return AppendMediaResult(
            session=updated,
            accepted=prepared.accepted,
            duplicates=prepared.duplicates,
            rejected=prepared.rejected,
            warnings=prepared.warnings,
        )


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
            duplicates=prepared.duplicates,
            rejected=prepared.rejected,
            warnings=prepared.warnings,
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
        """逐文件结果必须覆盖并只覆盖本次提交（不透明 token），且全局不重复。

        accepted / duplicates / rejected 三者合起来恰好覆盖每个提交 ``file_ref``
        一次：既保证不引入未知文件，也保证完整重复/被去重输入不凭空丢失
        （duplicates 显式返回、rejected 显式返回）。缺失/未知/重复关联一律判
        Port 违约，fail-closed。
        """
        submitted: set[str] = {item.file_ref for item in command.uploads}
        seen: set[str] = set()
        outcomes = (*prepared.accepted, *prepared.duplicates, *prepared.rejected)
        if len(outcomes) != len(submitted):
            raise _config("upload", _REASON_UPLOAD_RESULT_INVALID,
                          "the upload port must return exactly one outcome per file")
        for item in outcomes:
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
