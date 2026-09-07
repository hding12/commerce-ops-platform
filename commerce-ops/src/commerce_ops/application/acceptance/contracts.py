"""S7-03 final-gate 机器报告 schema v1 冻结合同（纯领域，只用 Python 标准库）。

本模块把 S7-03 最终验收合同（schema v1，canonical JSON）冻结为代码：13 个验收
维度、五种 evidence 状态、报告/evidence 共用统一 binding 对象、artifact hash、
canonical 自哈希；未知字段、重复 evidence、坏 hash、绑定漂移一律 fail-closed。
本模块只组装和验证调用方显式提供的证据，**不读取 env、不访问文件/数据根、
不运行 shell、不改变运行模式、不调用 enable-writes**。

冻结 schema v1（权威字段集，逐层严格；任何表外字段即拒绝）：

- 报告：``schema_version``（=1）/``gate``（=``s7-final``）/``report_id``/
  ``generated_at``/``generated_by{actor,source}``/``target{kind,binding,
  runtime_mode}``/``evidence[]``/``summary{...}``/``report_sha256``。
- ``target.kind``：``synthetic_gate_root``（S7-03 合成 pre-gate，绝不构成 Stage 7
  Barrier）或 ``migration_replica``（S7-04 最终报告，13 维齐全且
  failed/unknown/missing/stale 全零才可形成最终通过候选）。
- ``target.runtime_mode`` 必须为 ``maintenance_read_only``（报告不得声称可写）。
- binding（报告与 evidence 共用唯一绑定对象）：``source_commit`` /
  ``package_version`` / ``python_version`` / ``deps_lock_sha`` / ``config_hash`` /
  ``fixture_hash`` / ``data_root{realpath_hash, data_root_id, db_schema_version,
  migration_head}``。evidence 显式 ``bound`` 必须与 ``target.binding`` 逐字段一致，
  任何字段不一致 → 该项 ``stale``。
- evidence：``evidence_id``（``s7.<维度>.<序号>`` 且维度部件必须等于
  ``dimension``）/``dimension``/``contract_ref``/``test_type``/``command``/
  ``exit_code``/``status``/``artifacts[]``/``bound``（可选）/``reused_from``
  （可选）/``note``/``duration_ms``。
- evidence ``status`` 闭集五种：``passed``/``failed``/``unknown``/``missing``/
  ``stale``。``reused_from`` 仅当同绑定原 evidence 为 ``passed`` 时可填。
- artifact：``path``（报告内相对路径，拒绝绝对/``..``/反斜杠/冒号/控制字符）、
  ``sha256``（64 位小写十六进制，接受大写输入归一）、``kind``
  （``log``/``capture``/``report``/``fixture``）。
- 哈希形状：报告/artifact/绑定中的哈希字段统一小写十六进制；sha256 型字段
  64 位，``source_commit`` 40 或 64 位（兼容 sha1/sha256 git 对象）。

本模块只定义合同与 DTO；报告组装/校验/复用决策在 ``report.py``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping

from commerce_ops.application.contracts.errors import InvalidArgumentError

# --------------------------------------------------------------------------- #
# 冻结常量
# --------------------------------------------------------------------------- #

SCHEMA_VERSION = 1
GATE = "s7-final"
RUNTIME_MODE_MAINTENANCE_READ_ONLY = "maintenance_read_only"

# 13 个验收维度（V2 最终验收矩阵，顺序冻结）。
DIMENSION_ORDER: tuple[str, ...] = (
    "git",
    "data",
    "consistency",
    "product",
    "ai",
    "media",
    "inventory",
    "channel",
    "security",
    "deploy",
    "compat",
    "web",
    "rollback",
)

REPORT_KIND_ORDER: tuple[str, ...] = ("synthetic_gate_root", "migration_replica")
EVIDENCE_STATUS_ORDER: tuple[str, ...] = ("passed", "failed", "unknown", "missing", "stale")
TEST_TYPE_ORDER: tuple[str, ...] = (
    "unit",
    "integration",
    "cli",
    "config_parse",
    "static_scan",
    "fault_injection",
    "browser",
    "report",
)
ARTIFACT_KIND_ORDER: tuple[str, ...] = ("log", "capture", "report", "fixture")
GENERATED_BY_SOURCE_ORDER: tuple[str, ...] = ("cli", "codex_manual")

# 结论 token（派生值，不写入报告 JSON）。
CONCLUSION_PRE_GATE_PASSED = "pre_gate_passed"
CONCLUSION_PRE_GATE_BLOCKED = "pre_gate_blocked"
CONCLUSION_FINAL_PASS_CANDIDATE = "final_pass_candidate"
CONCLUSION_FINAL_BLOCKED = "final_blocked"


class ReportKind(StrEnum):
    SYNTHETIC_GATE_ROOT = "synthetic_gate_root"
    MIGRATION_REPLICA = "migration_replica"


class Dimension(StrEnum):
    GIT = "git"
    DATA = "data"
    CONSISTENCY = "consistency"
    PRODUCT = "product"
    AI = "ai"
    MEDIA = "media"
    INVENTORY = "inventory"
    CHANNEL = "channel"
    SECURITY = "security"
    DEPLOY = "deploy"
    COMPAT = "compat"
    WEB = "web"
    ROLLBACK = "rollback"


class EvidenceStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    MISSING = "missing"
    STALE = "stale"


class TestType(StrEnum):
    UNIT = "unit"
    INTEGRATION = "integration"
    CLI = "cli"
    CONFIG_PARSE = "config_parse"
    STATIC_SCAN = "static_scan"
    FAULT_INJECTION = "fault_injection"
    BROWSER = "browser"
    REPORT = "report"


class ArtifactKind(StrEnum):
    LOG = "log"
    CAPTURE = "capture"
    REPORT = "report"
    FIXTURE = "fixture"


class GeneratedBySource(StrEnum):
    CLI = "cli"
    CODEX_MANUAL = "codex_manual"


# 每层允许的字段集合（冻结；未知字段 fail-closed）。
REPORT_FIELDS = frozenset(
    {
        "schema_version",
        "gate",
        "report_id",
        "generated_at",
        "generated_by",
        "target",
        "evidence",
        "summary",
        "report_sha256",
    }
)
GENERATED_BY_FIELDS = frozenset({"actor", "source"})
TARGET_FIELDS = frozenset({"kind", "binding", "runtime_mode"})
BINDING_FIELDS = frozenset(
    {
        "source_commit",
        "package_version",
        "python_version",
        "deps_lock_sha",
        "config_hash",
        "fixture_hash",
        "data_root",
    }
)
DATA_ROOT_FIELDS = frozenset(
    {"realpath_hash", "data_root_id", "db_schema_version", "migration_head"}
)
EVIDENCE_FIELDS = frozenset(
    {
        "evidence_id",
        "dimension",
        "contract_ref",
        "test_type",
        "command",
        "exit_code",
        "status",
        "artifacts",
        "bound",
        "reused_from",
        "note",
        "duration_ms",
    }
)
ARTIFACT_FIELDS = frozenset({"path", "sha256", "kind"})
REUSE_FIELDS = frozenset({"report_id", "evidence_id"})
SUMMARY_FIELDS = frozenset(
    {"passed", "failed", "unknown", "missing", "stale", "total", "blocked", "blocking_reasons"}
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_EVIDENCE_ID_RE = re.compile(r"^s7\.[a-z][a-z0-9]*\.[0-9]{1,4}$")
_HEX_SET = frozenset("0123456789abcdef")


def _raise(field: str, reason: str, message: str) -> None:
    raise InvalidArgumentError(message, details={"field": field, "reason": reason})


def _check_only_fields(mapping: Mapping[str, Any], allowed: frozenset[str], field: str) -> None:
    for key in mapping:
        if key not in allowed:
            _raise(f"{field}.{key}", "unknown_field", f"{field} has unknown field")


def _require_mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _raise(field, "invalid_type", f"{field} must be an object")
    return dict(value)


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str):
        _raise(field, "invalid_type", f"{field} must be a string")
    return value


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _raise(field, "invalid_type", f"{field} must be an integer")
    return value


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        _raise(field, "invalid_type", f"{field} must be a boolean")
    return value


def _require_list(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list) or isinstance(value, (str, bytes)):
        _raise(field, "invalid_type", f"{field} must be a list")
    return value


def normalize_text(value: Any, *, field: str) -> str:
    """必填文本：非空、去首尾空白、拒绝控制字符。"""
    text = _require_str(value, field)
    if not text.strip():
        _raise(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(text):
        _raise(field, "control_char", f"{field} must not contain control characters")
    return text.strip()


def normalize_loose_token(value: Any, *, field: str, max_len: int = 128) -> str:
    """宽松 token（标识/版本/根标识）：非空、无空白/控制字符、长度受限。"""
    text = _require_str(value, field)
    if not text:
        _raise(field, "empty", f"{field} must not be empty")
    if text != text.strip() or _WHITESPACE_RE.search(text) or _CONTROL_RE.search(text):
        _raise(field, "invalid_token", f"{field} must not contain whitespace or control characters")
    if len(text) > max_len:
        _raise(field, "too_long", f"{field} exceeds maximum length")
    return text


def normalize_sha256(value: Any, *, field: str) -> str:
    """sha256 归一：字符串 → 小写 → 必须 64 位十六进制。大写输入归一为小写。"""
    text = _require_str(value, field)
    lowered = text.lower()
    if len(lowered) != 64 or any(char not in _HEX_SET for char in lowered):
        _raise(field, "invalid_sha256", f"{field} must be a 64-character lowercase hex sha256")
    return lowered


def normalize_commit_sha(value: Any, *, field: str) -> str:
    """source_commit：小写十六进制，40 或 64 位（sha1 / sha256 git 对象）。"""
    text = _require_str(value, field)
    lowered = text.lower()
    if len(lowered) not in (40, 64) or any(char not in _HEX_SET for char in lowered):
        _raise(field, "invalid_commit_sha", f"{field} must be a 40 or 64-character lowercase hex sha")
    return lowered


def normalize_artifact_path(value: Any, *, field: str) -> str:
    """报告内相对路径：拒绝绝对路径、``..``、反斜杠、冒号、空白边界与控制字符。"""
    text = _require_str(value, field)
    if not text:
        _raise(field, "empty", f"{field} must not be empty")
    if text != text.strip():
        _raise(field, "invalid_path", f"{field} must not start or end with whitespace")
    if _CONTROL_RE.search(text) or "\\" in text or ":" in text:
        _raise(field, "invalid_path", f"{field} must be a relative path without backslashes or colons")
    if text.startswith("/") or text.endswith("/"):
        _raise(field, "invalid_path", f"{field} must be a report-relative path")
    for part in text.split("/"):
        if part in ("", ".", ".."):
            _raise(field, "invalid_path", f"{field} must be a report-relative path without traversal")
    return text


# --------------------------------------------------------------------------- #
# 冻结 DTO（frozen + slots，构造即校验）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class DataRootBinding:
    """数据根绑定（binding.data_root 冻结字段）。"""

    realpath_hash: str
    data_root_id: str
    db_schema_version: str
    migration_head: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "realpath_hash",
            normalize_sha256(self.realpath_hash, field="data_root.realpath_hash"),
        )
        object.__setattr__(
            self, "data_root_id", normalize_loose_token(self.data_root_id, field="data_root.data_root_id")
        )
        object.__setattr__(
            self,
            "db_schema_version",
            normalize_loose_token(self.db_schema_version, field="data_root.db_schema_version", max_len=64),
        )
        object.__setattr__(
            self,
            "migration_head",
            normalize_loose_token(self.migration_head, field="data_root.migration_head", max_len=64),
        )

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any], *, field: str = "data_root") -> "DataRootBinding":
        data = _require_mapping(mapping, field)
        _check_only_fields(data, DATA_ROOT_FIELDS, field)
        return cls(
            realpath_hash=data["realpath_hash"],
            data_root_id=data["data_root_id"],
            db_schema_version=data["db_schema_version"],
            migration_head=data["migration_head"],
        )

    def to_mapping(self) -> dict[str, str]:
        return {
            "realpath_hash": self.realpath_hash,
            "data_root_id": self.data_root_id,
            "db_schema_version": self.db_schema_version,
            "migration_head": self.migration_head,
        }


@dataclass(frozen=True, slots=True)
class Binding:
    """统一绑定对象（``target.binding`` 与 evidence ``bound`` 共用；冻结字段集）。"""

    source_commit: str
    package_version: str
    python_version: str
    deps_lock_sha: str
    config_hash: str
    fixture_hash: str
    data_root: DataRootBinding

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_commit", normalize_commit_sha(self.source_commit, field="binding.source_commit"))
        object.__setattr__(
            self, "package_version", normalize_loose_token(self.package_version, field="binding.package_version", max_len=64)
        )
        object.__setattr__(
            self, "python_version", normalize_loose_token(self.python_version, field="binding.python_version", max_len=256)
        )
        object.__setattr__(self, "deps_lock_sha", normalize_sha256(self.deps_lock_sha, field="binding.deps_lock_sha"))
        object.__setattr__(self, "config_hash", normalize_sha256(self.config_hash, field="binding.config_hash"))
        object.__setattr__(self, "fixture_hash", normalize_sha256(self.fixture_hash, field="binding.fixture_hash"))

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any], *, field: str = "binding") -> "Binding":
        data = _require_mapping(mapping, field)
        _check_only_fields(data, BINDING_FIELDS, field)
        return cls(
            source_commit=data["source_commit"],
            package_version=data["package_version"],
            python_version=data["python_version"],
            deps_lock_sha=data["deps_lock_sha"],
            config_hash=data["config_hash"],
            fixture_hash=data["fixture_hash"],
            data_root=DataRootBinding.from_mapping(data["data_root"], field=f"{field}.data_root"),
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "source_commit": self.source_commit,
            "package_version": self.package_version,
            "python_version": self.python_version,
            "deps_lock_sha": self.deps_lock_sha,
            "config_hash": self.config_hash,
            "fixture_hash": self.fixture_hash,
            "data_root": self.data_root.to_mapping(),
        }

    def diff(self, other: "Binding") -> tuple[str, ...]:
        """返回与 ``other`` 不一致的绑定字段点分路径（空 = 完全一致）。"""
        drifted: list[str] = []
        for field in ("source_commit", "package_version", "python_version", "deps_lock_sha", "config_hash", "fixture_hash"):
            if getattr(self, field) != getattr(other, field):
                drifted.append(field)
        if self.data_root != other.data_root:
            for field in ("realpath_hash", "data_root_id", "db_schema_version", "migration_head"):
                if getattr(self.data_root, field) != getattr(other.data_root, field):
                    drifted.append(f"data_root.{field}")
        return tuple(drifted)


@dataclass(frozen=True, slots=True)
class GeneratedBy:
    actor: str
    source: GeneratedBySource

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor", normalize_loose_token(self.actor, field="generated_by.actor"))
        if not isinstance(self.source, GeneratedBySource):
            _raise("generated_by.source", "invalid_value", "generated_by.source must be cli or codex_manual")

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "GeneratedBy":
        data = _require_mapping(mapping, "generated_by")
        _check_only_fields(data, GENERATED_BY_FIELDS, "generated_by")
        source = data["source"]
        if source not in GENERATED_BY_SOURCE_ORDER:
            _raise("generated_by.source", "invalid_value", "generated_by.source must be cli or codex_manual")
        return cls(actor=data["actor"], source=GeneratedBySource(source))

    def to_mapping(self) -> dict[str, str]:
        return {"actor": self.actor, "source": self.source.value}


@dataclass(frozen=True, slots=True)
class ReportTarget:
    kind: ReportKind
    binding: Binding
    runtime_mode: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ReportKind):
            _raise("target.kind", "invalid_value", "target.kind is not a frozen report kind")
        if self.runtime_mode != RUNTIME_MODE_MAINTENANCE_READ_ONLY:
            _raise(
                "target.runtime_mode",
                "invalid_value",
                "target.runtime_mode must be maintenance_read_only",
            )

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "ReportTarget":
        data = _require_mapping(mapping, "target")
        _check_only_fields(data, TARGET_FIELDS, "target")
        kind = data["kind"]
        if kind not in REPORT_KIND_ORDER:
            _raise("target.kind", "invalid_value", "target.kind is not a frozen report kind")
        return cls(
            kind=ReportKind(kind),
            binding=Binding.from_mapping(data["binding"], field="target.binding"),
            runtime_mode=_require_str(data["runtime_mode"], "target.runtime_mode"),
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "binding": self.binding.to_mapping(),
            "runtime_mode": self.runtime_mode,
        }


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    path: str
    sha256: str
    kind: ArtifactKind

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", normalize_artifact_path(self.path, field="artifact.path"))
        object.__setattr__(self, "sha256", normalize_sha256(self.sha256, field="artifact.sha256"))
        if not isinstance(self.kind, ArtifactKind):
            _raise("artifact.kind", "invalid_value", "artifact.kind is not a frozen artifact kind")

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any], *, field: str = "artifact") -> "ArtifactRef":
        data = _require_mapping(mapping, field)
        _check_only_fields(data, ARTIFACT_FIELDS, field)
        kind = data["kind"]
        if kind not in ARTIFACT_KIND_ORDER:
            _raise(f"{field}.kind", "invalid_value", "artifact.kind is not a frozen artifact kind")
        return cls(
            path=normalize_artifact_path(data["path"], field=f"{field}.path"),
            sha256=normalize_sha256(data["sha256"], field=f"{field}.sha256"),
            kind=ArtifactKind(kind),
        )

    def to_mapping(self) -> dict[str, str]:
        return {"path": self.path, "sha256": self.sha256, "kind": self.kind.value}


@dataclass(frozen=True, slots=True)
class ReuseRef:
    report_id: str
    evidence_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "report_id", normalize_loose_token(self.report_id, field="reused_from.report_id"))
        object.__setattr__(
            self, "evidence_id", normalize_evidence_id(self.evidence_id, field="reused_from.evidence_id")
        )

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "ReuseRef":
        data = _require_mapping(mapping, "reused_from")
        _check_only_fields(data, REUSE_FIELDS, "reused_from")
        return cls(report_id=data["report_id"], evidence_id=data["evidence_id"])

    def to_mapping(self) -> dict[str, str]:
        return {"report_id": self.report_id, "evidence_id": self.evidence_id}


def normalize_evidence_id(value: Any, *, field: str = "evidence_id") -> str:
    """evidence_id 形状：``s7.<维度token>.<序号>``。维度一致性由 Evidence 校验。"""
    text = _require_str(value, field)
    if _EVIDENCE_ID_RE.fullmatch(text) is None:
        _raise(field, "invalid_evidence_id", f"{field} must look like s7.<dimension>.<sequence>")
    return text


def evidence_id_dimension(value: str) -> str:
    """从已校验的 evidence_id 取维度部件（``s7.<dim>.<seq>`` → ``<dim>``）。"""
    return value.split(".")[1]


@dataclass(frozen=True, slots=True)
class Evidence:
    evidence_id: str
    dimension: Dimension
    contract_ref: str
    test_type: TestType
    command: tuple[str, ...]
    exit_code: int | None
    status: EvidenceStatus
    artifacts: tuple[ArtifactRef, ...]
    bound: Binding | None
    reused_from: ReuseRef | None
    note: str
    duration_ms: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_id", normalize_evidence_id(self.evidence_id))
        if not isinstance(self.dimension, Dimension):
            _raise("evidence.dimension", "invalid_value", "evidence.dimension is not a frozen dimension")
        if evidence_id_dimension(self.evidence_id) != self.dimension.value:
            _raise(
                "evidence.evidence_id",
                "evidence_id_dimension_mismatch",
                "evidence_id dimension part must equal the dimension field",
            )
        if not isinstance(self.test_type, TestType):
            _raise("evidence.test_type", "invalid_value", "evidence.test_type is not a frozen test type")
        if not isinstance(self.status, EvidenceStatus):
            _raise("evidence.status", "invalid_value", "evidence.status is not a frozen evidence status")
        if not isinstance(self.duration_ms, int) or isinstance(self.duration_ms, bool) or self.duration_ms < 0:
            _raise("evidence.duration_ms", "invalid_value", "duration_ms must be a non-negative integer")
        if self.exit_code is not None and (isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int)):
            _raise("evidence.exit_code", "invalid_type", "exit_code must be an integer or null")
        if self.status is EvidenceStatus.PASSED and self.exit_code != 0:
            _raise("evidence.exit_code", "passed_requires_zero_exit", "passed evidence must carry exit_code == 0")
        if self.status is EvidenceStatus.FAILED and self.exit_code is None:
            _raise("evidence.exit_code", "failed_requires_exit", "failed evidence must carry an exit_code")
        if not self.contract_ref:
            _raise("evidence.contract_ref", "empty", "contract_ref must not be empty")

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any], *, field: str = "evidence") -> "Evidence":
        data = _require_mapping(mapping, field)
        _check_only_fields(data, EVIDENCE_FIELDS, field)
        dimension = data["dimension"]
        if dimension not in DIMENSION_ORDER:
            _raise(f"{field}.dimension", "invalid_value", "evidence.dimension is not a frozen dimension")
        status = data["status"]
        if status not in EVIDENCE_STATUS_ORDER:
            _raise(f"{field}.status", "invalid_value", "evidence.status is not a frozen evidence status")
        test_type = data["test_type"]
        if test_type not in TEST_TYPE_ORDER:
            _raise(f"{field}.test_type", "invalid_value", "evidence.test_type is not a frozen test type")
        command = _require_list(data["command"], f"{field}.command")
        normalized_command: list[str] = []
        for index, entry in enumerate(command):
            normalized_command.append(normalize_text(entry, field=f"{field}.command[{index}]"))
        raw_artifacts = _require_list(data["artifacts"], f"{field}.artifacts")
        artifacts: list[ArtifactRef] = []
        seen_paths: set[str] = set()
        for index, raw in enumerate(raw_artifacts):
            artifact = ArtifactRef.from_mapping(_require_mapping(raw, f"{field}.artifacts[{index}]"))
            if artifact.path in seen_paths:
                _raise(f"{field}.artifacts[{index}].path", "duplicate_artifact_path", "duplicate artifact path")
            seen_paths.add(artifact.path)
            artifacts.append(artifact)
        bound = None
        if "bound" in data and data["bound"] is not None:
            bound = Binding.from_mapping(data["bound"], field=f"{field}.bound")
        reused_from = None
        if "reused_from" in data and data["reused_from"] is not None:
            reused_from = ReuseRef.from_mapping(data["reused_from"])
        note = _require_str(data["note"], f"{field}.note")
        if _CONTROL_RE.search(note):
            _raise(f"{field}.note", "control_char", "note must not contain control characters")
        return cls(
            evidence_id=data["evidence_id"],
            dimension=Dimension(dimension),
            contract_ref=normalize_text(data["contract_ref"], field=f"{field}.contract_ref"),
            test_type=TestType(test_type),
            command=tuple(normalized_command),
            exit_code=data["exit_code"],
            status=EvidenceStatus(status),
            artifacts=tuple(artifacts),
            bound=bound,
            reused_from=reused_from,
            note=note.strip(),
            duration_ms=data["duration_ms"],
        )

    def to_mapping(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "evidence_id": self.evidence_id,
            "dimension": self.dimension.value,
            "contract_ref": self.contract_ref,
            "test_type": self.test_type.value,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "status": self.status.value,
            "artifacts": [artifact.to_mapping() for artifact in self.artifacts],
            "note": self.note,
            "duration_ms": self.duration_ms,
        }
        if self.bound is not None:
            result["bound"] = self.bound.to_mapping()
        if self.reused_from is not None:
            result["reused_from"] = self.reused_from.to_mapping()
        return result


@dataclass(frozen=True, slots=True)
class Summary:
    passed: int
    failed: int
    unknown: int
    missing: int
    stale: int
    total: int
    blocked: bool
    blocking_reasons: tuple[str, ...]

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "Summary":
        data = _require_mapping(mapping, "summary")
        _check_only_fields(data, SUMMARY_FIELDS, "summary")
        counts = {name: _require_int(data[name], f"summary.{name}") for name in ("passed", "failed", "unknown", "missing", "stale", "total")}
        if any(count < 0 for count in counts.values()):
            _raise("summary", "invalid_value", "summary counts must be non-negative")
        blocked = _require_bool(data["blocked"], "summary.blocked")
        reasons = _require_list(data["blocking_reasons"], "summary.blocking_reasons")
        normalized_reasons: list[str] = []
        for index, reason in enumerate(reasons):
            normalized_reasons.append(normalize_text(reason, field=f"summary.blocking_reasons[{index}]"))
        return cls(
            passed=counts["passed"],
            failed=counts["failed"],
            unknown=counts["unknown"],
            missing=counts["missing"],
            stale=counts["stale"],
            total=counts["total"],
            blocked=blocked,
            blocking_reasons=tuple(normalized_reasons),
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "failed": self.failed,
            "unknown": self.unknown,
            "missing": self.missing,
            "stale": self.stale,
            "total": self.total,
            "blocked": self.blocked,
            "blocking_reasons": list(self.blocking_reasons),
        }
