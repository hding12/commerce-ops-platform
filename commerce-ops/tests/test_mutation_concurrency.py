"""S1-04E 真实双进程 Mutation 并发矩阵测试（application.mutation.executor + 真实基础设施）。

覆盖目标（V2 6.2 全局写锁 / S1-04C 正常提交执行器 / S1-04D 恢复语义边界）：

- 至少两个**真实 Python 子进程**共享同一个绝对 lock file、SQLite database 与
  Files data root；每个子进程**独立构造** SQLite/Files Repository、Mutation UoW、
  ``GlobalWriteLock`` 与 ``MutationExecutor``（不用线程或内存锁冒充跨进程验证）。
- 进程 A/B 各自通过 stdin/stdout 管道做确定性 ready/go 屏障触发竞争；父进程以
  有界 queue/join 超时收集退出码与结构化结果，超时即终止子进程并失败（无裸
  sleep 猜时序、无条件 skip、无 ``except Exception/pass`` 把子进程异常吞成成功）。
- Case 1：完全相同 idempotency key/Mutation 请求 —— 恰好一个真实提交，另一个
  符合冻结合同的幂等重放；最终只有一条 journal/intent/revision metadata/完成
  audit 与一份完整权威 Revision，且无 staging 残留。
- Case 2：相同 idempotency key、不同 mutation/payload —— 只能一个成功，另一个
  得到稳定 ``idempotency_conflict``（``duplicate_idempotency_key``）；失败方在
  journal/intent/staging/authority/metadata/audit 全部零残留。
- Case 3：同一商品基线（已存在 rev-0001）上的两个不同变更竞争 —— 全局锁内重校验
  后只能一个合法提交，另一个得到稳定 ``conflict``（``revision_chain_mismatch``）；
  最终 revision_number/parent 链线性、权威文件完整，失败方零残留。
- 每个 case 校验两个子进程退出码与结构化结果，并从**父进程重新打开真实
  SQLite/Files** 检查 journal、intent、metadata、audit、authority/staging 的数量
  与内容一致性（不依赖锁等待时间断言）。

纪律：测试只用 ``tmp_path`` 与确定性输入（显式递增 UTC 时钟、固定内容字节）；
不读取正式 data root / state / secrets / 日志或媒体，不访问网络或渠道 API；
子进程全部有界回收（超时 kill），结束后父进程可重新获取同一把全局写锁。

本文件**不修改**任何生产源码：全部断言针对 S1-04B/C 已冻结实现的真实行为；若
冻结实现存在真实缺陷，保留最小失败测试并在交付报告中明确上报，不擅自修源码。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from commerce_ops.application.contracts import (
    ExecutionContext,
    MutationStatus,
    RevisionSnapshot,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.mutation import MutationExecutor, MutationRequest
from commerce_ops.application.system import (
    MaintenanceWriteGate,
    SystemRuntimeMode,
    WriteEnablePreconditions,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMutationJournalRepository,
    SQLiteMutationUnitOfWork,
    SQLiteRevisionMetadataRepository,
)
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
)

_SRC_DIR = str(pathlib.Path(__file__).resolve().parents[1] / "src")
_TESTS_DIR = str(pathlib.Path(__file__).resolve().parent)

_OPERATION = "product.apply"
_MEDIA_MANIFEST = {"schema_version": 1, "media": []}

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)

# 有界超时（秒）：任一阶段超时即终止子进程并以断言失败收场，绝不无限等待。
# 子进程侧全局写锁带有限 timeout：真实死锁时等待方以稳定 WriteLockError 失败
# （而非无限挂起），父进程的总 deadline 仍是最终兜底。
_CHILD_LOCK_TIMEOUT_SECONDS = 120.0
_TOTAL_DEADLINE_SECONDS = 240.0


# ---------------------------------------------------------------------------
# 确定性时钟与业务前置检查（executor 注入 Port）
# ---------------------------------------------------------------------------


class _SteppingClock:
    """显式递增 UTC 时钟：每次 now() 返回 base + n*step，严格单调，保证
    completed_at 不早于 created_at；子进程各自独立的确定性时间线。"""

    def __init__(self, *, base: dt.datetime, step_seconds: float = 1.0) -> None:
        self._base = base
        self._step = step_seconds
        self._count = 0

    def now(self) -> dt.datetime:
        value = self._base + dt.timedelta(seconds=self._count * self._step)
        self._count += 1
        return value


class _AllowAllPreconditions:
    """并发矩阵的注入式业务前置检查：本任务不验证业务规则，一律放行。"""

    def check(self, request: MutationRequest, latest: object) -> None:
        return None


# ---------------------------------------------------------------------------
# 路径 / 基础设施装配
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _CasePaths:
    """一次并发 case 的共享运行态路径（全部位于单个 tmp_path 内）。"""

    data_root: str
    secrets_root: str
    db_path: str
    lock_path: str


def _case_paths(tmp_path: pathlib.Path) -> _CasePaths:
    data_root = str(tmp_path / "data")
    secrets_root = str(tmp_path / "secrets")
    db_path = str(tmp_path / "data" / "db" / "commerce-ops.sqlite3")
    lock_path = str(tmp_path / "global-write.lock")
    return _CasePaths(
        data_root=data_root,
        secrets_root=secrets_root,
        db_path=db_path,
        lock_path=lock_path,
    )


def _build_runtime(
    *,
    data_root: str,
    secrets_root: str,
    db_path: str,
    lock_path: str,
    clock: _SteppingClock,
) -> SimpleNamespace:
    """装配一套**完整真实**执行栈（父进程与每个子进程各自独立调用本函数）。

    每个调用方都自己构造 RuntimeConfig / DataPaths / SQLiteDatabase / 各
    Repository / UoW / 门禁 / 全局写锁 / MutationExecutor；SQLiteDatabase.migrate()
    幂等，供重复装配安全。
    """
    config = RuntimeConfig(data_root=data_root, secrets_root=secrets_root)
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(db_path)
    database.migrate()
    journal_repository = SQLiteMutationJournalRepository(database)
    revision_repository = SQLiteRevisionMetadataRepository(database)
    unit_of_work = SQLiteMutationUnitOfWork(database)
    file_repository = RevisionFileRepository(paths)
    gate = MaintenanceWriteGate(
        system_state_repository=SQLiteSystemStateRepository(database),
        state_audit_repository=SQLiteSystemStateAuditRepository(database),
        audit_repository=SQLiteAuditEventRepository(database),
    )
    lock = GlobalWriteLock(
        pathlib.Path(lock_path), timeout=_CHILD_LOCK_TIMEOUT_SECONDS
    )
    executor = MutationExecutor(
        write_lock=lock,
        maintenance_gate=gate,
        journal_repository=journal_repository,
        intent_repository=unit_of_work,
        revision_metadata_repository=revision_repository,
        snapshot_repository=file_repository,
        unit_of_work=unit_of_work,
        precondition_checker=_AllowAllPreconditions(),  # type: ignore[arg-type]
        clock=clock,
    )
    return SimpleNamespace(
        config=config,
        paths=paths,
        database=database,
        journal_repository=journal_repository,
        revision_repository=revision_repository,
        unit_of_work=unit_of_work,
        file_repository=file_repository,
        gate=gate,
        lock=lock,
        executor=executor,
    )


def _enable_writes(rig: SimpleNamespace, *, event_id: str) -> None:
    """经正规门禁（CLI Admin + 全前置条件）持久开放写入；子进程共享该持久状态。"""
    context = ExecutionContext(
        actor="admin",
        source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
        request_id="req-admin",
    )
    state = rig.gate.enable_writes(
        context,
        reason="S1-04E concurrency matrix requires real writes",
        event_id=event_id,
        occurred_at=_T0,
        preconditions=WriteEnablePreconditions(
            migration_complete=True,
            migration_report_sha256="a" * 64,
            schema_current=True,
            data_root_verified=True,
            write_lock_verified=True,
        ),
    )
    assert state.mode is SystemRuntimeMode.WRITE_ENABLED


# ---------------------------------------------------------------------------
# Mutation 请求 spec：单一确定性来源（父进程与子进程共用）
# ---------------------------------------------------------------------------


def _make_spec(
    *,
    role: str,
    paths: _CasePaths,
    clock_offset_seconds: int,
    mutation_id: str,
    product_key: str,
    revision_id: str,
    revision_number: int,
    parent_revision_id: str | None,
    idempotency_key: str | None,
    request_id: str,
    product_json: dict[str, object],
    change_reason: str = "Actualizar producto",
) -> dict[str, object]:
    return {
        "role": role,
        "data_root": paths.data_root,
        "secrets_root": paths.secrets_root,
        "db_path": paths.db_path,
        "lock_path": paths.lock_path,
        "clock_offset_seconds": clock_offset_seconds,
        "request": {
            "mutation_id": mutation_id,
            "operation": _OPERATION,
            "actor": "alice",
            "source": "web",
            "capabilities": ["read", "product.write"],
            "request_id": request_id,
            "idempotency_key": idempotency_key,
            "triggered_by": None,
            "product_key": product_key,
            "revision_id": revision_id,
            "revision_number": revision_number,
            "parent_revision_id": parent_revision_id,
            "change_reason": change_reason,
            "restored_from_revision_id": None,
            "product_json": product_json,
            "media_manifest": _MEDIA_MANIFEST,
        },
    }


def _request_from_spec(spec: dict[str, Any]) -> MutationRequest:
    """把 spec 还原为确定性 MutationRequest（内容字节由固定排序 JSON 编码）。"""
    r = spec["request"]
    product_json = json.dumps(r["product_json"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    media_manifest = json.dumps(r["media_manifest"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    context = ExecutionContext(
        actor=r["actor"],
        source=Source.parse(r["source"]),
        capabilities=r["capabilities"],
        request_id=r["request_id"],
        idempotency_key=r["idempotency_key"],
        triggered_by=r["triggered_by"],
    )
    snapshot = RevisionSnapshot(
        product_key=r["product_key"],
        revision_id=r["revision_id"],
        product_json=product_json,
        media_manifest_json=media_manifest,
    )
    return MutationRequest(
        mutation_id=r["mutation_id"],
        operation=r["operation"],
        context=context,
        snapshot=snapshot,
        revision_number=r["revision_number"],
        parent_revision_id=r["parent_revision_id"],
        change_reason=r["change_reason"],
        restored_from_revision_id=r["restored_from_revision_id"],
    )


def _spec_request_scalars(spec: dict[str, Any]) -> SimpleNamespace:
    """父进程校验侧使用的请求标量视图（内容字节与子进程同规则编码）。"""
    r = spec["request"]
    return SimpleNamespace(
        mutation_id=r["mutation_id"],
        product_key=r["product_key"],
        revision_id=r["revision_id"],
        revision_number=r["revision_number"],
        parent_revision_id=r["parent_revision_id"],
        product_json=json.dumps(r["product_json"], sort_keys=True, separators=(",", ":")).encode("utf-8"),
        media_manifest=json.dumps(
            r["media_manifest"], sort_keys=True, separators=(",", ":")
        ).encode("utf-8"),
    )


def _expected_payload_ref(product_key: str, revision_id: str) -> str:
    """与 infrastructure.files RevisionFileRepository 同一稳定派生规则。"""
    digest = hashlib.sha256(f"{product_key}\x00{revision_id}".encode("utf-8")).hexdigest()
    return f"stage-{digest}"


# ---------------------------------------------------------------------------
# 子进程执行体（每个子进程独立装配并执行一次 Mutation；管道协议见模块 docstring）
# ---------------------------------------------------------------------------

_CHILD_SOURCE = """\
import json
import sys


def _main() -> None:
    spec = json.loads(sys.argv[1])
    import test_mutation_concurrency as t
    t.child_main(spec)


if __name__ == "__main__":
    try:
        _main()
    except SystemExit:
        raise
    except BaseException as exc:  # 诊断：任何未预期失败都以 fatal JSON + 非零退出码上报
        print(json.dumps({"outcome": "fatal", "error": type(exc).__name__ + ": " + str(exc)}), flush=True)
        sys.exit(1)
"""


def child_main(spec: dict[str, Any]) -> None:
    """真实子进程执行体（进程号即隔离证明）。

    协议：先打印 ``READY``（flush），阻塞等待父进程 ``go`` 行后，独立装配真实
    基础设施并执行一次 Mutation；结果以单行 JSON 写回 stdout。CommerceOpsError
    是合法业务结果（error 结构化上报、退出码 0）；其余异常 fatal + 退出码 1。
    """
    print("READY", flush=True)
    signal = sys.stdin.buffer.readline()
    if signal != b"go\n":
        raise RuntimeError(f"unexpected start signal: {signal!r}")
    request = _request_from_spec(spec)
    clock = _SteppingClock(
        base=_T0 + dt.timedelta(seconds=int(spec["clock_offset_seconds"]))
    )
    rig = _build_runtime(
        data_root=spec["data_root"],
        secrets_root=spec["secrets_root"],
        db_path=spec["db_path"],
        lock_path=spec["lock_path"],
        clock=clock,
    )
    try:
        result = rig.executor.execute(request)
    except Exception as exc:  # noqa: BLE001 -- CommerceOpsError 属稳定业务结果
        from commerce_ops.application.contracts.errors import CommerceOpsError

        if isinstance(exc, CommerceOpsError):
            payload: dict[str, object] = {
                "outcome": "error",
                "code": exc.public_code,
                "reason": exc.details.get("reason"),
                "details": dict(exc.details),
                "mutation_id": request.mutation_id,
            }
        else:
            payload = {
                "outcome": "fatal",
                "error": type(exc).__name__ + ": " + str(exc),
                "mutation_id": request.mutation_id,
            }
            print(json.dumps(payload), flush=True)
            sys.exit(1)
        print(json.dumps(payload), flush=True)
        return
    completed_at = (
        result.completed_at.isoformat() if result.completed_at is not None else None
    )
    payload = {
        "outcome": "committed" if not result.replayed else "replayed",
        "replayed": result.replayed,
        "status": result.status.value,
        "mutation_id": result.mutation_id,
        "revision_id": result.revision_id,
        "completed_at": completed_at,
        "lock_wait_seconds": result.lock_wait_seconds,
    }
    print(json.dumps(payload), flush=True)


# ---------------------------------------------------------------------------
# 父进程子进程编排（ready/go 屏障 + 有界回收）
# ---------------------------------------------------------------------------


def _pump(stream: Any, sink: queue.Queue[Any]) -> None:
    """把子进程 stdout 逐行送入队列；EOF 时放入 None 哨兵（有界等待的依据）。"""
    try:
        for line in iter(stream.readline, ""):
            sink.put(line.rstrip("\n"))
    finally:
        sink.put(None)


def _next_line(sink: queue.Queue[Any], deadline: float, what: str) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AssertionError(f"timed out waiting for {what}")
    try:
        value = sink.get(timeout=remaining)
    except queue.Empty:
        raise AssertionError(f"timed out waiting for {what}") from None
    if value is None:
        raise AssertionError(f"child closed its stdout before reporting {what}")
    return value


def _run_two_children(
    specs: tuple[dict[str, Any], dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, int], dict[str, str]]:
    """启动两个真实子进程并执行 ready → go → 结果/退出码 的有界协议。

    返回 (payload_by_role, rc_by_role, stderr_by_role)。任何阶段超时或子进程
    提前关闭 stdout 都会终止全部子进程并以 AssertionError 失败（不留孤儿进程）。
    """
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join(part for part in (_SRC_DIR, _TESTS_DIR, existing) if part)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    procs: list[subprocess.Popen[str]] = []
    sinks: list[queue.Queue[Any]] = []
    threads: list[threading.Thread] = []
    try:
        for spec in specs:
            proc = subprocess.Popen(
                [sys.executable, "-c", _CHILD_SOURCE, json.dumps(spec)],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append(proc)
            sink: queue.Queue[Any] = queue.Queue()
            thread = threading.Thread(
                target=_pump, args=(proc.stdout, sink), daemon=True
            )
            thread.start()
            sinks.append(sink)
            threads.append(thread)

        deadline = time.monotonic() + _TOTAL_DEADLINE_SECONDS
        payloads: dict[str, dict[str, Any]] = {}
        rcs: dict[str, int] = {}
        stderrs: dict[str, str] = {}

        # 1) 两个子进程都就绪后才放行（确定性 start barrier，无时序 sleep）
        for spec, sink in zip(specs, sinks):
            role = str(spec["role"])
            first = _next_line(sink, deadline, f"READY from role {role}")
            if first != "READY":
                raise AssertionError(f"role {role} printed {first!r} instead of READY")

        # 2) 放行；随后每个子进程恰好再输出一行结构化 JSON 结果
        for proc in procs:
            proc.stdin.write("go\n")  # type: ignore[union-attr]
            try:
                proc.stdin.close()  # type: ignore[union-attr]
            except BrokenPipeError:
                pass  # 子进程提前退出时关闭 stdin 属预期清理
        for spec, sink in zip(specs, sinks):
            role = str(spec["role"])
            raw = _next_line(sink, deadline, f"result from role {role}")
            try:
                payloads[role] = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise AssertionError(
                    f"role {role} returned non-JSON result {raw!r}"
                ) from exc

        # 3) 有界等待退出并回收（超时 kill，不留僵尸/孤儿）
        for proc, spec in zip(procs, specs):
            role = str(spec["role"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"timed out waiting for exit of role {role}")
            try:
                rc = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise AssertionError(f"role {role} did not exit within the deadline") from None
            rcs[role] = int(rc)
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            stderrs[role] = stderr
        for thread in threads:
            thread.join(timeout=5.0)
        return payloads, rcs, stderrs
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)


# ---------------------------------------------------------------------------
# 父进程只读复核（重新打开真实 SQLite / Files）
# ---------------------------------------------------------------------------


def _sql_rows(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def _sql_scalar(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> Any:
    rows = _sql_rows(db_path, sql, params)
    return rows[0][0] if rows else None


def _journal_statuses(db_path: str, mutation_id: str) -> list[str]:
    return [
        str(row["status"])
        for row in _sql_rows(
            db_path,
            "SELECT status FROM mutation_journal WHERE mutation_id = ? ORDER BY rowid",
            (mutation_id,),
        )
    ]


def _count_rows(db_path: str, table: str, column: str, value: str) -> int:
    return int(
        _sql_scalar(
            db_path,
            f"SELECT count(*) FROM {table} WHERE {column} = ?",
            (value,),
        )
    )


def _reopen_paths(paths: _CasePaths) -> SimpleNamespace:
    """父进程侧重开真实布局（独立 DataPaths / 文件侧 Repository）。"""
    config = RuntimeConfig(data_root=paths.data_root, secrets_root=paths.secrets_root)
    data_paths = DataPaths(config)
    return SimpleNamespace(
        paths=data_paths,
        file_repository=RevisionFileRepository(data_paths),
    )


def _assert_healthy_database(paths: _CasePaths) -> None:
    """SQLite 完整性：无损坏、无失效外键（并发后无半写/悬挂状态）。"""
    rows = _sql_rows(paths.db_path, "PRAGMA integrity_check")
    assert [str(row[0]) for row in rows] == ["ok"], rows
    fk_rows = _sql_rows(paths.db_path, "PRAGMA foreign_key_check")
    assert fk_rows == [], fk_rows


def _assert_authority_snapshot(
    paths: _CasePaths,
    *,
    product_key: str,
    revision_id: str,
    expected_product_json: bytes,
    expected_media_manifest: bytes,
) -> None:
    """权威 Revision 必须完整：两份文档内容与子进程提交内容逐字节一致。"""
    reopened = _reopen_paths(paths)
    snapshot = reopened.file_repository.get(product_key, revision_id)
    assert snapshot is not None, f"authoritative revision {product_key}/{revision_id} missing"
    assert snapshot.product_json == expected_product_json
    assert snapshot.media_manifest_json == expected_media_manifest
    revision_dir = (
        pathlib.Path(reopened.paths.revisions_root) / product_key / revision_id
    )
    assert sorted(entry.name for entry in revision_dir.iterdir()) == [
        "media-manifest.json",
        "product.json",
    ]


def _assert_no_staging_leftovers(paths: _CasePaths) -> None:
    """提交/冲突后暂存区必须为空（winner 已 discard；失败方从不 stage）。"""
    reopened = _reopen_paths(paths)
    staging_root = pathlib.Path(reopened.paths.staging_revisions_root)
    assert list(staging_root.iterdir()) == []


def _assert_no_artifacts_for_mutation(
    paths: _CasePaths,
    *,
    mutation_id: str,
    product_key: str,
    revision_id: str,
) -> None:
    """失败/重放方不得留下任何半产物（journal/intent/metadata/audit/authority）。"""
    assert _count_rows(paths.db_path, "mutation_journal", "mutation_id", mutation_id) == 0
    assert _count_rows(paths.db_path, "mutation_intents", "mutation_id", mutation_id) == 0
    assert _count_rows(paths.db_path, "product_revisions", "revision_id", revision_id) == 0
    assert (
        _count_rows(
            paths.db_path,
            "audit_events",
            "object_id",
            mutation_id,
        )
        == 0
    )
    reopened = _reopen_paths(paths)
    revision_dir = (
        pathlib.Path(reopened.paths.revisions_root) / product_key / revision_id
    )
    assert not revision_dir.exists()


def _assert_single_durable_mutation(
    paths: _CasePaths,
    *,
    winner_spec: dict[str, Any],
) -> None:
    """Case 1/2 共用终态复核：恰好一条 journal/intent/metadata/完成 audit +
    一份完整权威 Revision；journal payload_ref 与计划派生一致且为 completed。"""
    winner = _spec_request_scalars(winner_spec)
    assert _journal_statuses(paths.db_path, winner.mutation_id) == ["completed"]
    journal = _sql_rows(
        paths.db_path,
        "SELECT mutation_id, idempotency_key, payload_ref, completed_at"
        " FROM mutation_journal WHERE mutation_id = ?",
        (winner.mutation_id,),
    )
    assert len(journal) == 1
    assert journal[0]["payload_ref"] == _expected_payload_ref(
        winner.product_key, winner.revision_id
    )
    assert journal[0]["completed_at"] is not None
    assert (
        _count_rows(paths.db_path, "mutation_intents", "mutation_id", winner.mutation_id)
        == 1
    )
    metadata_rows = _sql_rows(
        paths.db_path,
        "SELECT revision_id, revision_number, parent_revision_id, mutation_id"
        " FROM product_revisions WHERE product_key = ?",
        (winner.product_key,),
    )
    assert len(metadata_rows) == 1
    assert metadata_rows[0]["revision_id"] == winner.revision_id
    assert int(metadata_rows[0]["revision_number"]) == winner.revision_number
    assert metadata_rows[0]["parent_revision_id"] == winner.parent_revision_id
    assert metadata_rows[0]["mutation_id"] == winner.mutation_id
    assert (
        _count_rows(
            paths.db_path,
            "audit_events",
            "object_id",
            winner.mutation_id,
        )
        == 1
    )
    completion_audits = _sql_rows(
        paths.db_path,
        "SELECT action, object_type, object_id, result FROM audit_events"
        " WHERE object_id = ? AND action = ? AND object_type = 'mutation'",
        (winner.mutation_id, _OPERATION),
    )
    assert len(completion_audits) == 1
    assert completion_audits[0]["result"] == "success"
    _assert_authority_snapshot(
        paths,
        product_key=winner.product_key,
        revision_id=winner.revision_id,
        expected_product_json=winner.product_json,
        expected_media_manifest=winner.media_manifest,
    )
    _assert_no_staging_leftovers(paths)
    _assert_healthy_database(paths)


def _assert_replayed_equals_terminal(
    committed: dict[str, Any], replayed: dict[str, Any]
) -> None:
    """幂等重放结果必须与真实提交的终态逐字段一致（读回同一持久记录）。"""
    assert replayed["outcome"] == "replayed"
    assert replayed["replayed"] is True
    assert replayed["status"] == "completed"
    assert replayed["mutation_id"] == committed["mutation_id"]
    assert replayed["revision_id"] == committed["revision_id"]
    assert replayed["completed_at"] == committed["completed_at"]
    assert committed["completed_at"] is not None


def _assert_finite_nonnegative_wait(payload: dict[str, Any]) -> None:
    wait = payload["lock_wait_seconds"]
    assert isinstance(wait, (int, float)) and not isinstance(wait, bool)
    assert float(wait) >= 0.0 and float(wait) == float(wait)  # 有限且非负


# ---------------------------------------------------------------------------
# Case 1：完全相同请求 —— 恰好一次真实提交 + 一次幂等重放
# ---------------------------------------------------------------------------


def test_identical_request_two_processes_single_commit_then_replay(tmp_path) -> None:
    """两个真实进程同时提交**完全相同**的 idempotency key/Mutation 请求。

    全局写锁串行化后：恰好一个进程真实提交（replayed=False），另一个只允许得到
    符合冻结合同的幂等重放（replayed=True，终态与提交一致）；父进程重开真实
    SQLite/Files 复核只有一条 journal/intent/revision metadata/完成 audit 与一份
    完整权威 Revision，staging 无残留、数据库完整性通过。
    """
    paths = _case_paths(tmp_path)
    product_key = "cal-c1"
    revision_id = "rev-c1-0001"
    product_json: dict[str, object] = {
        "product_key": product_key,
        "title": "Calcetines algodon",
        "price": 5990,
        "sku": "SKU-C1",
    }
    spec_a = _make_spec(
        role="a",
        paths=paths,
        clock_offset_seconds=1000,
        mutation_id="mut-c1-race",
        product_key=product_key,
        revision_id=revision_id,
        revision_number=1,
        parent_revision_id=None,
        idempotency_key="ik-c1-same",
        request_id="req-c1-same",
        product_json=product_json,
    )
    spec_b = _make_spec(
        role="b",
        paths=paths,
        clock_offset_seconds=2000,
        mutation_id="mut-c1-race",
        product_key=product_key,
        revision_id=revision_id,
        revision_number=1,
        parent_revision_id=None,
        idempotency_key="ik-c1-same",
        request_id="req-c1-same",
        product_json=product_json,
    )

    rig = _build_runtime(
        data_root=paths.data_root,
        secrets_root=paths.secrets_root,
        db_path=paths.db_path,
        lock_path=paths.lock_path,
        clock=_SteppingClock(base=_T0),
    )
    _enable_writes(rig, event_id="evt-enable-c1")

    payloads, rcs, _ = _run_two_children((spec_a, spec_b))
    assert rcs == {"a": 0, "b": 0}

    outcomes = [payloads[role]["outcome"] for role in ("a", "b")]
    assert sorted(outcomes) == ["committed", "replayed"]
    committed = next(payloads[role] for role in ("a", "b") if payloads[role]["outcome"] == "committed")
    replayed = next(payloads[role] for role in ("a", "b") if payloads[role]["outcome"] == "replayed")
    assert committed["replayed"] is False
    assert committed["status"] == "completed"
    assert committed["mutation_id"] == "mut-c1-race"
    assert committed["revision_id"] == revision_id
    _assert_finite_nonnegative_wait(committed)
    _assert_finite_nonnegative_wait(replayed)
    _assert_replayed_equals_terminal(committed, replayed)

    # 父进程重开真实存储复核：只有一个提交方留下持久证据
    winner_spec = spec_a if payloads["a"] is committed else spec_b
    _assert_single_durable_mutation(paths, winner_spec=winner_spec)
    assert _count_rows(paths.db_path, "mutation_journal", "mutation_id", "mut-c1-race") == 1

    # 无死锁残留：结束后父进程可立即重新获取同一把全局写锁
    with GlobalWriteLock(pathlib.Path(paths.lock_path), timeout=5.0):
        pass


# ---------------------------------------------------------------------------
# Case 2：相同 idempotency key、不同 mutation/payload —— 稳定 idempotency_conflict
# ---------------------------------------------------------------------------


def test_same_idempotency_key_two_processes_one_commit_one_conflict(tmp_path) -> None:
    """两个真实进程以**相同 idempotency key、不同 mutation/payload** 竞争。

    只能一个成功提交；另一个必须在锁内幂等判定处得到稳定
    ``idempotency_conflict``（reason ``duplicate_idempotency_key``）；失败方不得
    留下 journal、intent、staging、authority、metadata 或 audit 任何半产物。
    """
    paths = _case_paths(tmp_path)
    product_key = "cal-c2"
    idempotency_key = "ik-c2-shared"
    spec_a = _make_spec(
        role="a",
        paths=paths,
        clock_offset_seconds=3000,
        mutation_id="mut-c2-a",
        product_key=product_key,
        revision_id="rev-c2-a1",
        revision_number=1,
        parent_revision_id=None,
        idempotency_key=idempotency_key,
        request_id="req-c2-a",
        product_json={
            "product_key": product_key,
            "title": "Zapatillas running",
            "price": 29990,
            "sku": "SKU-C2-A",
        },
    )
    spec_b = _make_spec(
        role="b",
        paths=paths,
        clock_offset_seconds=4000,
        mutation_id="mut-c2-b",
        product_key=product_key,
        revision_id="rev-c2-b1",
        revision_number=1,
        parent_revision_id=None,
        idempotency_key=idempotency_key,
        request_id="req-c2-b",
        product_json={
            "product_key": product_key,
            "title": "Zapatillas trail",
            "price": 34990,
            "sku": "SKU-C2-B",
        },
    )

    rig = _build_runtime(
        data_root=paths.data_root,
        secrets_root=paths.secrets_root,
        db_path=paths.db_path,
        lock_path=paths.lock_path,
        clock=_SteppingClock(base=_T0),
    )
    _enable_writes(rig, event_id="evt-enable-c2")

    payloads, rcs, _ = _run_two_children((spec_a, spec_b))
    assert rcs == {"a": 0, "b": 0}

    committed_role = next(
        role for role in ("a", "b") if payloads[role]["outcome"] == "committed"
    )
    conflicted_role = "b" if committed_role == "a" else "a"
    committed = payloads[committed_role]
    conflicted = payloads[conflicted_role]
    assert committed["replayed"] is False
    assert committed["status"] == "completed"
    _assert_finite_nonnegative_wait(committed)
    # 失败方：稳定 idempotency_conflict（机器码 + 冻结 reason）
    assert conflicted["outcome"] == "error"
    assert conflicted["code"] == "idempotency_conflict"
    assert conflicted["reason"] == "duplicate_idempotency_key"
    assert conflicted["mutation_id"] == ("mut-c2-a" if conflicted_role == "a" else "mut-c2-b")

    # 父进程重开真实存储：只有 winner 的证据；loser 全表零残留、权威/暂存无半写
    winner_spec = spec_a if committed_role == "a" else spec_b
    loser_spec = spec_b if committed_role == "a" else spec_a
    _assert_single_durable_mutation(paths, winner_spec=winner_spec)
    loser = _spec_request_scalars(loser_spec)
    _assert_no_artifacts_for_mutation(
        paths,
        mutation_id=loser.mutation_id,
        product_key=loser.product_key,
        revision_id=loser.revision_id,
    )
    # 幂等键在 journal 侧恰好一条（winner 占用；loser 未落任何行）
    assert (
        _count_rows(paths.db_path, "mutation_journal", "idempotency_key", idempotency_key)
        == 1
    )

    with GlobalWriteLock(pathlib.Path(paths.lock_path), timeout=5.0):
        pass


# ---------------------------------------------------------------------------
# Case 3：同一商品基线上的两个不同变更 —— 全局锁内重校验后线性胜出
# ---------------------------------------------------------------------------


def test_same_baseline_two_changes_one_commit_linear_chain_wins(tmp_path) -> None:
    """两个真实进程在**同一商品基线（rev-0001）**上提交两个不同第二版变更。

    全局写锁内的线性 Revision 乐观并发只能放行一个：另一个得到稳定 ``conflict``
    （reason ``revision_chain_mismatch``）；最终 revision_number/parent 链线性
    （1 → 2，parent 为基线），权威文件完整，失败方零残留。父进程先经正规门禁
    开放写入并以同一执行栈提交基线 rev-0001。
    """
    paths = _case_paths(tmp_path)
    product_key = "cal-c3"
    seed_spec = _make_spec(
        role="seed",
        paths=paths,
        clock_offset_seconds=100,
        mutation_id="mut-c3-seed",
        product_key=product_key,
        revision_id="rev-c3-0001",
        revision_number=1,
        parent_revision_id=None,
        idempotency_key=None,
        request_id="req-c3-seed",
        product_json={
            "product_key": product_key,
            "title": "Polera basica",
            "price": 9990,
            "sku": "SKU-C3-BASE",
        },
    )
    spec_a = _make_spec(
        role="a",
        paths=paths,
        clock_offset_seconds=5000,
        mutation_id="mut-c3-a",
        product_key=product_key,
        revision_id="rev-c3-a2",
        revision_number=2,
        parent_revision_id="rev-c3-0001",
        idempotency_key="ik-c3-a",
        request_id="req-c3-a",
        product_json={
            "product_key": product_key,
            "title": "Polera estampada A",
            "price": 12990,
            "sku": "SKU-C3-A",
        },
    )
    spec_b = _make_spec(
        role="b",
        paths=paths,
        clock_offset_seconds=6000,
        mutation_id="mut-c3-b",
        product_key=product_key,
        revision_id="rev-c3-b2",
        revision_number=2,
        parent_revision_id="rev-c3-0001",
        idempotency_key="ik-c3-b",
        request_id="req-c3-b",
        product_json={
            "product_key": product_key,
            "title": "Polera oversize B",
            "price": 14990,
            "sku": "SKU-C3-B",
        },
    )

    rig = _build_runtime(
        data_root=paths.data_root,
        secrets_root=paths.secrets_root,
        db_path=paths.db_path,
        lock_path=paths.lock_path,
        clock=_SteppingClock(base=_T0),
    )
    _enable_writes(rig, event_id="evt-enable-c3")
    # 父进程以同一执行栈先提交基线 rev-0001（线性 Revision 的既有头部）
    seed_request = _request_from_spec(seed_spec)
    seed_result = rig.executor.execute(seed_request)
    assert seed_result.replayed is False
    assert seed_result.status is MutationStatus.COMPLETED

    payloads, rcs, _ = _run_two_children((spec_a, spec_b))
    assert rcs == {"a": 0, "b": 0}

    committed_role = next(
        role for role in ("a", "b") if payloads[role]["outcome"] == "committed"
    )
    conflicted_role = "b" if committed_role == "a" else "a"
    committed = payloads[committed_role]
    conflicted = payloads[conflicted_role]
    assert committed["replayed"] is False
    assert committed["status"] == "completed"
    _assert_finite_nonnegative_wait(committed)
    # 失败方：全局锁内重校验后的线性 Revision 冲突（稳定机器码 + 冻结 reason）
    assert conflicted["outcome"] == "error"
    assert conflicted["code"] == "conflict"
    assert conflicted["reason"] == "revision_chain_mismatch"

    winner_spec = spec_a if committed_role == "a" else spec_b
    loser_spec = spec_b if committed_role == "a" else spec_a
    winner = _spec_request_scalars(winner_spec)
    loser = _spec_request_scalars(loser_spec)

    # 终态：线性链 1 → 2（parent 均为基线 rev-c3-0001，唯一胜者占 number 2）
    metadata_rows = _sql_rows(
        paths.db_path,
        "SELECT revision_id, revision_number, parent_revision_id, mutation_id"
        " FROM product_revisions WHERE product_key = ? ORDER BY revision_number ASC",
        (product_key,),
    )
    assert [(int(r["revision_number"]), r["revision_id"], r["parent_revision_id"]) for r in metadata_rows] == [
        (1, "rev-c3-0001", None),
        (2, winner.revision_id, "rev-c3-0001"),
    ]
    assert [r["mutation_id"] for r in metadata_rows] == ["mut-c3-seed", winner.mutation_id]

    # winner：journal/intent/metadata/audit 各一条且 completed；权威内容逐字节一致
    assert _journal_statuses(paths.db_path, winner.mutation_id) == ["completed"]
    assert _count_rows(paths.db_path, "mutation_intents", "mutation_id", winner.mutation_id) == 1
    assert _count_rows(paths.db_path, "audit_events", "object_id", winner.mutation_id) == 1
    assert _journal_statuses(paths.db_path, "mut-c3-seed") == ["completed"]
    seed = _spec_request_scalars(seed_spec)
    _assert_authority_snapshot(
        paths,
        product_key=product_key,
        revision_id="rev-c3-0001",
        expected_product_json=seed.product_json,
        expected_media_manifest=seed.media_manifest,
    )
    _assert_authority_snapshot(
        paths,
        product_key=product_key,
        revision_id=winner.revision_id,
        expected_product_json=winner.product_json,
        expected_media_manifest=winner.media_manifest,
    )

    # loser：全表零残留、权威目录不存在、staging 无残留、数据库健康
    _assert_no_artifacts_for_mutation(
        paths,
        mutation_id=loser.mutation_id,
        product_key=loser.product_key,
        revision_id=loser.revision_id,
    )
    _assert_no_staging_leftovers(paths)
    _assert_healthy_database(paths)

    with GlobalWriteLock(pathlib.Path(paths.lock_path), timeout=5.0):
        pass
