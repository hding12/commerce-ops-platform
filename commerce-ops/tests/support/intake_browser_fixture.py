"""S3-04D3 Intake Web 合成 fixture（仅供测试 / 真实浏览器验收）。

本模块把一个可完成「创建 → 生成 → 结构/字段编辑 → 校验 → Apply → 刷新查看」的
Intake Web 主链路装配成可运行的 FastAPI 应用。**全部状态在内存中**：不读取
``COMMERCE_OPS_DATA_ROOT`` / ``COMMERCE_OPS_SECRETS_ROOT``，不使用正式数据根、
真实凭证、真实媒体或生产模型。媒体为确定性合成 bytes，AI 为脚本化 fake
（``ScriptedAiService``），Apply 的准备 Port 与执行器为固定合成实现（S3-04 §6）。

装配原则（与 plans/2026-09-06-v2-s3-04-web-intake.md §6 一致）：

- **Application 逻辑不被复制到 Web**：Web 层一律使用正式合入的真实代码
  （``create_app`` + Intake 页面 + ``web.api.intake`` 冻结 router）；本 fixture
  在 **Port / Repository 边界**注入受控实现（内存 Session Repository、媒体
  registry、fake AI run、固定 Product Type 选项 / 校验器 / 准备 Port / Apply
  执行器）。
- 合成 Apply 走**最小真实成功终态**（对齐 S3-03D §7.2/§7.3 状态语义）：
  ``FixtureApplyExecutor`` 用既有 review 状态机与 MemRepo CAS 把 Session 持久
  推进 REVIEW → APPLYING（按命令冻结计划身份）→ APPLIED，并在独立 CAS 清空临时
  ``input_text``；返回身份取自持久终态。fixture 组合还额外注册**只读**
  ``GET /products/{product_key}`` 中文合成成功落地页（非正式 Product Browser；
  未知 / 未 APPLIED 的 key 404）。
- 生成链路走真实 B2/B4（``StartGenerationService`` /
  ``CompleteGenerationService`` / ``IntakeAiWorkflowService`` + ``map_ai_proposal``）
  与真实 B3/B5/B6（review / submission / validation）服务 —— 状态机、CAS、
  版本推进、投影结构全部与正式语义一致；只有模型与正式身份装配是合成的。
- 默认调度器与生产一致（进程内 daemon 线程，``schedule`` 才创建线程）；测试可注入
  ``InlineAiScheduler`` 获得确定性同步完成。

启动入口（真实浏览器验收）：

.. code-block:: console

    uv run --project commerce-ops python commerce-ops/tests/support/intake_browser_fixture.py \\
        --port 8877 --actor bob

然后浏览器打开 ``http://127.0.0.1:8877/intake``。fixture 只监听回环；身份由
``demo_identity`` 包装在回环 peer 且缺少 ``X-Authenticated-User`` 时注入演示
actor（非回环 peer 不做任何注入，仍走安全门禁 fail-closed）。

测试使用：

.. code-block:: python

    from support.intake_browser_fixture import (
        build_fixture_composition,
        build_fixture_app,
        InlineAiScheduler,
    )
    composition = build_fixture_composition()
    app = build_fixture_app(composition, scheduler=InlineAiScheduler())
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
from typing import Any, Callable

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from commerce_ops.application.ai.contracts import (
    AiCapability,
    AiRunMedia,
    AiRunRequest,
    AiRunResult,
    AiRunStatus,
    ProfileSnapshot,
    ProviderKind,
)
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Role,
)
from commerce_ops.application.intake import apply as apply_mod
from commerce_ops.application.intake import review as review_mod
from commerce_ops.application.intake.compile import (
    IntakeIdentityPlan,
    MediaFact,
    StyleIdentity,
    VariantIdentity,
)
from commerce_ops.application.intake.contracts import (
    IntakeSession,
    IntakeSessionStatus,
)
from commerce_ops.application.intake.workflow_ai import IntakeAiWorkflowService
from commerce_ops.application.intake.workflow_generation import (
    CompleteGenerationService,
    IntakeAiInput,
    IntakeGenerationConfig,
    StartGenerationService,
    StartedGenerationJob,
)
from commerce_ops.application.intake.workflow_query import IntakeQueryService
from commerce_ops.application.intake.workflow_review import IntakeReviewService
from commerce_ops.application.intake.workflow_submission import (
    IntakeSubmissionService,
    PreparedSubmission,
)
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    CreateIntakeCommand,
    CreateIntakeResult,
)
from commerce_ops.application.intake.workflow_validation import (
    IntakeValidationService,
    ValidationFindings,
)
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.api.intake import (
    MediaAsset,
    MediaContent,
    ProductTypeOption,
)

# ---------------------------------------------------------------------------
# 冻结合成常量（全部为明确标注的合成值；不含真实店铺 / 凭证 / 生产模型）
# ---------------------------------------------------------------------------

#: 演示 Product Type 选项（公开项只含 key + label；adapter_version 内部受控）。
PRODUCT_TYPES: tuple[ProductTypeOption, ...] = (
    ProductTypeOption(
        product_type_key="calzas_deportivas",
        label_es="Calzas deportivas",
        adapter_version="fixture-v1",
    ),
    ProductTypeOption(
        product_type_key="lamina_decorativa",
        label_es="Lámina decorativa",
        adapter_version="fixture-v2",
    ),
)

#: 合成模型 Profile（base_url 使用保留 ``.invalid`` 域名；从不建立连接）。
FIXTURE_BASE_URL = "https://intake-fixture.invalid/v1"
FIXTURE_MODEL = "intake-fixture-model"
FIXTURE_PROFILE_KEY = "intake_classify"
FIXTURE_TASK_TYPE = "classify"
FIXTURE_PROMPT = (
    "Genera una propuesta estructurada de producto a partir del texto y las imágenes "
    "provistas. (fixture sintético)"
)

#: 演示用户（editor bob 完成主链路；viewer alice 验证只读；admin dana 可读写）。
DEMO_USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

#: 合成 CSRF secret（仅本 fixture 进程内有效）。
FIXTURE_CSRF_SECRET = "s3-04d3-intake-browser-fixture-secret-0123456789abcdef"

#: fixture 服务只允许监听回环地址（拒绝 0.0.0.0 / localhost / 主机名等；fail-closed）。
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})

#: 确定性合成媒体内容（media bytes 前缀；media_id 参与哈希）。
_JPEG_SIGNATURE = b"\xff\xd8"


def validate_loopback_host(host: object) -> str:
    """校验监听地址**只允许回环**（``127.0.0.1`` / ``::1``）。

    任何其它 host（含 ``0.0.0.0``、``localhost``、主机名）在启动前抛
    ``ValueError`` fail-closed —— fixture 承诺只监听回环，绝不绑定公网接口。
    """
    if not isinstance(host, str) or host.strip() not in LOOPBACK_HOSTS:
        raise ValueError(
            "the fixture server host must be loopback-only (127.0.0.1 or ::1)"
        )
    return host.strip()


def _synthetic_media_bytes(media_id: str) -> bytes:
    digest = hashlib.sha256(("fixture-media:" + media_id).encode("utf-8")).hexdigest()
    return _JPEG_SIGNATURE + f"fixture-jpeg-{media_id}-{digest}".encode("ascii")


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _format_from_mime(mime: str) -> str:
    lowered = (mime or "").strip().lower()
    if lowered == "image/png":
        return "png"
    if lowered == "image/webp":
        return "webp"
    return "jpeg"


# ---------------------------------------------------------------------------
# 内存 Repository / 媒体 registry（真实 Application 服务的注入边界）
# ---------------------------------------------------------------------------


class MemRepo:
    """内存 ``IntakeSessionRepository``（create / CAS save / get）。"""

    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.gets = 0
        self.saves = 0
        self.creates = 0

    def create(self, session: IntakeSession) -> None:
        if session.session_id in self._store:
            raise ConflictError(
                "duplicate session",
                details={"field": "session_id", "reason": "duplicate_session"},
            )
        self.creates += 1
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.gets += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        stored = self._store.get(session.session_id)
        if stored is None:
            raise NotFoundError("missing session", details={"reason": "session_not_found"})
        if stored.version != expected_version or session.version != expected_version + 1:
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        self.saves += 1
        self._store[session.session_id] = session

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None

    def find_applied_by_product_key(self, product_key: str) -> IntakeSession | None:
        """按正式 ``product_key`` 查找**已 APPLIED** 的持久终态 Session。

        只供 fixture 合成落地页做只读查找：未知 / 尚未 APPLIED 的 key 返回
        None（页面据此 404）；不做正式 Product Browser 语义（fixture 不含
        正式商品目录）。
        """
        for session in self._store.values():
            if (
                session.status is IntakeSessionStatus.APPLIED
                and session.product_key == product_key
            ):
                return session
        return None


class MediaRecord:
    """一条受控合成媒体：脱敏元数据（Web ``MediaAsset``）+ 确定性 bytes。"""

    __slots__ = ("asset", "content", "mime_type")

    def __init__(self, *, asset: MediaAsset, content: bytes, mime_type: str) -> None:
        self.asset = asset
        self.content = content
        self.mime_type = mime_type


class FixtureMedia:
    """合成媒体 registry（list_assets / read；内容为内存合成 bytes）。"""

    def __init__(self) -> None:
        self._store: dict[str, tuple[MediaRecord, ...]] = {}
        self.list_calls: list[str] = []
        self.read_calls: list[tuple[str, str]] = []

    def register(self, session_id: str, records: tuple[MediaRecord, ...]) -> None:
        self._store[session_id] = records

    def records(self, session_id: str) -> tuple[MediaRecord, ...]:
        return self._store.get(session_id, ())

    def list_assets(self, *, session_id: str) -> tuple[MediaAsset, ...]:
        self.list_calls.append(session_id)
        return tuple(record.asset for record in self.records(session_id))

    def read(self, *, session_id: str, media_id: str) -> MediaContent | None:
        self.read_calls.append((session_id, media_id))
        for record in self.records(session_id):
            if record.asset.media_id == media_id:
                return MediaContent(
                    content=record.content,
                    mime_type=record.mime_type,
                )
        return None


class FixtureProductTypes:
    """固定 Product Type 选项查询（合成列表，无内部实现细节）。"""

    def __init__(self, options: tuple[ProductTypeOption, ...] = PRODUCT_TYPES) -> None:
        self.options = options
        self.calls = 0

    def list_product_types(self) -> tuple[ProductTypeOption, ...]:
        self.calls += 1
        return self.options


# ---------------------------------------------------------------------------
# 受控 Application 服务（真实服务 + 内存注入面）
# ---------------------------------------------------------------------------


class FixtureCreateService:
    """创建 fake（与 B1 同形状）：真实 DTO + capability/重复门禁 + DRAFT 持久化。

    每个合格上传派生确定性 ``MediaFact``（m-0001 …）并登记到 ``media`` registry，
    使随后的 Gallery / 媒体 GET / AI 输入都可读；manifest 为内存合成值。
    """

    def __init__(self, repo: MemRepo, media: FixtureMedia) -> None:
        self.repo = repo
        self.media = media
        self.calls: list[CreateIntakeCommand] = []

    def create(self, command: CreateIntakeCommand) -> CreateIntakeResult:
        if not command.context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        if self.repo.get(command.session_id) is not None:
            raise ConflictError(
                "an intake session with this id already exists; not overwriting it",
                details={"field": "session_id", "reason": "duplicate_session"},
            )
        self.calls.append(command)

        accepted: list[AcceptedUpload] = []
        manifest_media: list[dict[str, object]] = []
        records: list[MediaRecord] = []
        for index, upload in enumerate(command.uploads, start=1):
            media_id = f"m-{index:04d}"
            content = _synthetic_media_bytes(media_id)
            fact = MediaFact(
                media_id=media_id,
                sha256=hashlib.sha256(content).hexdigest(),
                filename=upload.client_filename,
                image_format=_format_from_mime(upload.declared_mime),
                width=1200,
                height=1600,
            )
            accepted.append(
                AcceptedUpload(file_ref=upload.file_ref, fact=fact)
            )
            manifest_media.append(
                {
                    "index": index,
                    "media_id": media_id,
                    "filename": upload.client_filename,
                    "detected_mime": upload.declared_mime,
                    "width": fact.width,
                    "height": fact.height,
                    "sha256": fact.sha256,
                }
            )
            mime = upload.declared_mime if upload.declared_mime else "application/octet-stream"
            records.append(
                MediaRecord(
                    asset=MediaAsset(
                        media_id=media_id,
                        filename=upload.client_filename,
                        mime_type=mime,
                        width=fact.width,
                        height=fact.height,
                    ),
                    content=content,
                    mime_type=mime,
                )
            )
        manifest = _canon(
            {"manifest_kind": "intake", "schema_version": 1, "media": manifest_media}
        ).encode("utf-8")
        self.media.register(command.session_id, tuple(records))
        self.repo.create(
            review_mod.create_intake_session(
                session_id=command.session_id,
                created_by=command.context.actor,
                input_manifest_json=manifest,
                input_text=command.natural_language,
                at=None,
            )
        )
        return CreateIntakeResult(
            session_id=command.session_id,
            accepted=tuple(accepted),
            duplicates=(),
            rejected=(),
            warnings=(),
        )


class FixtureAiInputPort:
    """受控 AI 输入 Port：Session 自然语言 + registry 合成媒体 → ``IntakeAiInput``。"""

    def __init__(self, repo: MemRepo, media: FixtureMedia) -> None:
        self.repo = repo
        self.media = media
        self.calls: list[str] = []

    def load(self, *, session_id: str) -> IntakeAiInput:
        self.calls.append(session_id)
        session = self.repo.get(session_id)
        text = session.input_text if session is not None and session.input_text else ""
        media_items: list[AiRunMedia] = []
        for record in self.media.records(session_id):
            media_items.append(
                AiRunMedia(
                    media_id=record.asset.media_id,
                    mime_type=record.mime_type,
                    sha256=hashlib.sha256(record.content).hexdigest(),
                    content=record.content,
                )
            )
        return IntakeAiInput(context={"input_text": text}, media=tuple(media_items))


class FixtureConfigResolver:
    """受控配置 Resolver：按是否含媒体给文本 / 视觉合成 Profile。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def resolve(self, *, product_type_key: str, has_media: bool) -> IntakeGenerationConfig:
        self.calls.append((product_type_key, has_media))
        capabilities = [AiCapability.TEXT]
        if has_media:
            capabilities.append(AiCapability.VISION)
        profile = ProfileSnapshot(
            profile_key=FIXTURE_PROFILE_KEY,
            task_type=FIXTURE_TASK_TYPE,
            provider_kind=ProviderKind.OPENAI_COMPATIBLE,
            base_url=FIXTURE_BASE_URL,
            model=FIXTURE_MODEL,
            prompt_version="v1",
            schema_version="v1",
            capabilities=tuple(capabilities),
        )
        return IntakeGenerationConfig(
            profile=profile,
            prompt=FIXTURE_PROMPT,
            adapter_version="fixture-v1",
            timeout_seconds=30.0,
        )


class ScriptedAiService:
    """脚本化 fake AI：``run`` 返回结构化合成 Proposal（可配置毫秒延迟）。

    延迟只用于真实浏览器演示 AI 状态条（线程模式）；测试注入
    ``InlineAiScheduler`` 且延迟为 0 时完全确定性。绝不连接任何 Provider。
    """

    def __init__(self, *, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = delay_seconds
        self.calls: list[str] = []

    def run(self, request: AiRunRequest, *, timeout_seconds: float) -> AiRunResult:
        self.calls.append(request.run_id)
        if self.delay_seconds > 0:
            import time

            time.sleep(self.delay_seconds)
        media_ids = [item.media_id for item in request.media]
        hero_ids = media_ids[:1]
        detail_ids = media_ids[1:2]
        unused_ids = media_ids[2:]
        proposal: dict[str, object] = {
            "name_es": "Calza deportiva fixture",
            "product_key_candidate": "calza-deportiva",
            "initial_hero_version_name": "v1",
            "product_fields": [
                {
                    "field_key": "brand",
                    "value": {"code": "fixture", "label_es": "Marca fixture"},
                    "label_zh": "品牌",
                    "explanation_zh": "合成来源：fixture 输入。",
                    "confidence": "medium",
                    "evidence": [],
                    "warning_codes": [],
                }
            ],
            "styles": [
                {
                    "style_id": "st-1",
                    "name_es": "Calza",
                    "fields": [],
                    "variants": [
                        {
                            "variant_id": "va-1",
                            "review_name": "Negro / S",
                            "color": {"code": "black", "label_es": "Negro"},
                            "size": {"code": "s", "label_es": "S"},
                            "fields": [
                                {
                                    "field_key": "material",
                                    "value": {"es": "algodón"},
                                    "label_zh": "材质",
                                    "explanation_zh": "来自合成面料描述。",
                                    "confidence": "high",
                                    "evidence": [
                                        {
                                            "evidence_type": "image",
                                            "source_id": "fixture-asset",
                                            "summary_zh": "合成主图可见该信息。",
                                        }
                                    ],
                                    "warning_codes": [],
                                }
                            ],
                            "hero_media_ids": hero_ids,
                            "detail_media_ids": detail_ids,
                        }
                    ],
                }
            ],
            "unused_media_ids": unused_ids,
        }
        return AiRunResult(
            run_id=request.run_id,
            profile=request.profile,
            status=AiRunStatus.SUCCESS,
            raw_text=_canon({"fixture": True, "proposal": proposal}),
            errors=(),
            warnings=(),
            proposal=proposal,
        )


class FixtureProposalValidator:
    """确定性校验器 Port：零 error + 一个 warning（演示 Warning 确认路径）。"""

    def __init__(self) -> None:
        self.calls: list[IntakeSession] = []
        self.findings = ValidationFindings(errors=(), warnings=("low_confidence",))

    def validate(self, session: IntakeSession) -> ValidationFindings:
        self.calls.append(session)
        return self.findings


class FixturePreparation:
    """受控准备 Port（S3-04 §6 固定合成实现）：按 Session + 幂等键返回固定身份。"""

    def __init__(self, media: FixtureMedia) -> None:
        self.media = media
        self.calls: list[tuple[IntakeSession, str]] = []

    def prepare(self, *, session: IntakeSession, idempotency_key: str) -> PreparedSubmission:
        self.calls.append((session, idempotency_key))
        digest = hashlib.sha256(
            f"fixture-prep:{session.session_id}:{idempotency_key}".encode("utf-8")
        ).hexdigest()
        mutation_id = f"mutation-{digest[:32]}"
        media_facts = tuple(
            MediaFact(
                media_id=record.asset.media_id,
                sha256=hashlib.sha256(record.content).hexdigest(),
                filename=record.asset.filename,
                image_format=_format_from_mime(record.mime_type),
                width=record.asset.width,
                height=record.asset.height,
            )
            for record in self.media.records(session.session_id)
        )
        return PreparedSubmission(
            mutation_id=mutation_id,
            identity_plan=IntakeIdentityPlan(
                product_id="p-9001",
                revision_id="rev-9001",
                hero_version_id="hero-9001",
                styles=(StyleIdentity("st_1", "s-9001", "DEFAULT"),),
                variants=(
                    VariantIdentity(
                        "va_1", "v-9001", "negro-s", color_code="BLK", size_code="S"
                    ),
                ),
            ),
            media_facts=media_facts,
        )


# ---------------------------------------------------------------------------
# 合成 Apply 计划哈希（fixture 边界；与正式 apply.compute_* 无合同关系）
# ---------------------------------------------------------------------------

#: fixture 计划哈希 schema 标识（只用于合成验证；正式计划哈希在 apply.py）。
_FIXTURE_PLAN_SCHEMA = "intake.apply.plan.fixture.v1"


def fixture_apply_plan_sha256(
    *,
    session_id: str,
    mutation_id: str,
    idempotency_key: str,
    product_key: str,
    revision_id: str,
    hero_version_id: str,
) -> str:
    """合成 Apply 计划的确定性 canonical 哈希（64 位小写十六进制）。

    只覆盖冻结身份（session / mutation / 幂等 / product / revision / hero），
    供 ``FixtureApplyExecutor`` 在 ``begin_apply`` 检查点固定，并在 APPLYING
    重试 / APPLIED 重放时重建核对（重试输入与冻结输入同源 → 恒等）。fixture
    不含正式 Revision / SKU / Hero 内容，故与正式
    ``apply.compute_intake_apply_plan_sha256`` 没有合同关系。
    """
    canonical = _canon(
        {
            "schema": _FIXTURE_PLAN_SCHEMA,
            "session_id": session_id,
            "mutation_id": mutation_id,
            "idempotency_key": idempotency_key,
            "product_key": product_key,
            "revision_id": revision_id,
            "hero_version_id": hero_version_id,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class FixtureApplyExecutor:
    """固定合成 Apply 执行器（替代正式 ``IntakeApplyService`` 的最小受控面）。

    继续**无正式数据 / 文件 / API**：不含 Blob / Revision / Product / recovery /
    媒体删除语义（fixture 无正式数据根）。但使用既有 review 状态机
    （``begin_apply`` / ``mark_applied`` / ``clear_input_text``）与 MemRepo CAS
    按固定顺序模拟最小真实成功生命周期（对齐 S3-03D §7.2/§7.3 状态语义）：

    - 门禁（任何 Session IO 前）：capability ``PRODUCT_WRITE``、幂等键存在；
      REVIEW 分支还要求 proposal 存在且 warnings 已确认（``warnings_confirmed``
      镜像编译门禁）；proposal errors 由 ``begin_apply`` fail-closed。
    - REVIEW：版本核对 → 派生冻结 product_key（来自 proposal 的
      ``product_key_candidate``）→ 确定性 ``apply_plan_sha256`` →
      ``begin_apply`` + 一次 CAS（APPLYING，同时冻结 mutation/幂等与计划身份）
      → ``mark_applied`` + 一次 CAS（APPLIED）→ 独立 CAS ``clear_input_text``。
    - APPLYING（崩溃重试）：版本核对 + 恢复身份/正式身份核对 + 计划哈希重建
      核对 → 继续 ``mark_applied`` + 文本清空。
    - APPLIED（幂等重放）：只核对恢复身份与正式身份，重试文本清空并返回原正式
      身份；不重新执行生命周期。

    返回身份**取自持久终态**（已 CAS 的 APPLIED Session 冻结身份）且必须与命令
    冻结身份（mutation / identity_plan 的 revision·hero）一致。
    """

    __slots__ = ("repo", "calls")

    def __init__(self, repo: MemRepo) -> None:
        self.repo = repo
        self.calls: list[Any] = []

    # ------------------------------------------------------------- execute

    def execute(self, command: Any) -> Any:
        self.calls.append(command)
        if not isinstance(command, apply_mod.IntakeApplyCommand):
            raise InvalidArgumentError(
                "command must be an IntakeApplyCommand",
                details={"field": "command", "reason": "request_invalid"},
            )
        self._require_product_write(command.context)
        self._require_idempotency_key(command.context)
        session = self.repo.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": "session_not_found"},
            )
        if session.status is IntakeSessionStatus.REVIEW:
            return self._apply_from_review(command, session)
        if session.status is IntakeSessionStatus.APPLYING:
            return self._resume_applying(command, session)
        if session.status is IntakeSessionStatus.APPLIED:
            return self._replay_applied(command, session)
        raise InvalidStateError(
            "this session state does not allow an intake apply",
            details={"reason": "apply_not_allowed"},
        )

    # ------------------------------------------------------------ 门禁

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """capability PRODUCT_WRITE（任何 Session IO 前；镜像正式 Apply 门禁）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )

    @staticmethod
    def _require_idempotency_key(context: ExecutionContext) -> None:
        """幂等键缺失在任何 IO 前拒绝（幂等键只取自 ExecutionContext）。"""
        if context.idempotency_key is None:
            raise InvalidArgumentError(
                "an intake apply requires an explicit idempotency key",
                details={"field": "idempotency_key",
                         "reason": "idempotency_key_missing"},
            )

    @staticmethod
    def _require_version(session: IntakeSession, expected_version: int) -> None:
        """REVIEW / APPLYING 路径读取即核对 expected_version（漂移即冲突）。"""
        if session.version != expected_version:
            raise ConflictError(
                "the intake session version drifted from the expected version",
                details={"reason": "version_mismatch"},
            )

    @staticmethod
    def _require_retry_identity(
        command: apply_mod.IntakeApplyCommand, session: IntakeSession,
    ) -> None:
        """APPLYING / APPLIED 重试的 mutation/幂等身份核对（fail-closed）。"""
        if command.mutation_id != session.mutation_id \
                or command.context.idempotency_key != session.apply_idempotency_key:
            raise ConflictError(
                "the apply retry must reuse the frozen mutation and "
                "idempotency identity",
                details={"reason": "apply_identity_mismatch"},
            )

    @staticmethod
    def _require_formal_plan_identity(
        command: apply_mod.IntakeApplyCommand, session: IntakeSession,
    ) -> None:
        """重试/重放的 identity_plan 正式身份（revision/hero）必须等于持久冻结
        计划身份；不一致在任何写入/清理前拒绝。"""
        if command.identity_plan.revision_id != session.revision_id \
                or command.identity_plan.hero_version_id != session.hero_version_id:
            raise ConflictError(
                "the apply retry must reuse the frozen plan identity",
                details={"field": "identity_plan",
                         "reason": "apply_identity_mismatch"},
            )

    # ------------------------------------------------------------ REVIEW

    def _apply_from_review(
        self, command: apply_mod.IntakeApplyCommand, session: IntakeSession,
    ) -> Any:
        """首次 REVIEW 路径：版本核对 → 冻结计划 → APPLYING → APPLIED → 清文本。"""
        self._require_version(session, command.expected_version)
        proposal = session.proposal
        if proposal is None:
            raise InvalidStateError(
                "a review session must carry its proposal",
                details={"reason": "missing_proposal"},
            )
        if proposal.warnings and not command.warnings_confirmed:
            raise InvalidStateError(
                "proposal warnings must be explicitly confirmed",
                details={"field": "warnings_confirmed",
                         "reason": "warnings_not_confirmed"},
            )
        mutation_id = command.mutation_id
        idempotency_key = command.context.idempotency_key
        assert idempotency_key is not None  # 幂等门禁已前置
        revision_id = command.identity_plan.revision_id
        hero_version_id = command.identity_plan.hero_version_id
        product_key = self._resolve_product_key(proposal)
        plan_sha = fixture_apply_plan_sha256(
            session_id=session.session_id,
            mutation_id=mutation_id,
            idempotency_key=idempotency_key,
            product_key=product_key,
            revision_id=revision_id,
            hero_version_id=hero_version_id,
        )
        applying = review_mod.begin_apply(
            session,
            mutation_id=mutation_id,
            idempotency_key=idempotency_key,
            product_key=product_key,
            revision_id=revision_id,
            hero_version_id=hero_version_id,
            apply_plan_sha256=plan_sha,
        )
        self.repo.save(applying, expected_version=session.version)
        return self._complete_to_applied(applying)

    @staticmethod
    def _resolve_product_key(proposal: Any) -> str:
        """fixture allocator 替代：proposal 的 ``product_key_candidate`` 即正式
        product_key（ProposalDraft 构造已保证小写 kebab；fixture 无目录碰撞）。"""
        return proposal.product_key_candidate

    # ----------------------------------------------------------- APPLYING

    def _resume_applying(
        self, command: apply_mod.IntakeApplyCommand, session: IntakeSession,
    ) -> Any:
        """APPLYING 崩溃重试：核对版本/恢复身份/正式身份与计划哈希后继续完成。"""
        self._require_version(session, command.expected_version)
        self._require_retry_identity(command, session)
        self._require_formal_plan_identity(command, session)
        assert session.product_key is not None
        assert session.revision_id is not None
        assert session.hero_version_id is not None
        assert session.mutation_id is not None
        assert session.apply_idempotency_key is not None
        rebuilt_sha = fixture_apply_plan_sha256(
            session_id=session.session_id,
            mutation_id=session.mutation_id,
            idempotency_key=session.apply_idempotency_key,
            product_key=session.product_key,
            revision_id=session.revision_id,
            hero_version_id=session.hero_version_id,
        )
        if rebuilt_sha != session.apply_plan_sha256:
            raise ConflictError(
                "the rebuilt apply plan hash drifted from the checkpoint",
                details={"reason": "apply_plan_drift"},
            )
        return self._complete_to_applied(session)

    # --------------------------------------------------------- 共同完成

    def _complete_to_applied(self, applying: IntakeSession) -> Any:
        """APPLYING 之后：``mark_applied`` + 一次 CAS（APPLIED）→ 清理收尾。"""
        assert applying.product_key is not None
        assert applying.revision_id is not None
        applied = review_mod.mark_applied(
            applying,
            product_key=applying.product_key,
            revision_id=applying.revision_id,
        )
        self.repo.save(applied, expected_version=applying.version)
        return self._applied_cleanup_phase(applied)

    # ------------------------------------------------------------ APPLIED

    def _replay_applied(
        self, command: apply_mod.IntakeApplyCommand, session: IntakeSession,
    ) -> Any:
        """APPLIED 幂等重放：只核对身份，重试文本/收尾清理并返回原正式身份。"""
        self._require_retry_identity(command, session)
        self._require_formal_plan_identity(command, session)
        return self._applied_cleanup_phase(session)

    # --------------------------------------------------- 终态与文本清理

    def _applied_cleanup_phase(self, applied: IntakeSession) -> Any:
        """APPLIED 收尾：先在**独立 CAS** 清空临时 ``input_text``（成功），再返回
        取自**持久终态**的冻结身份结果。``input_text`` 已空（重放）时跳过。"""
        if applied.status is not IntakeSessionStatus.APPLIED:
            raise InvalidStateError(
                "the cleanup phase requires an APPLIED session",
                details={"reason": "apply_not_allowed"},
            )
        session = applied
        if session.input_text is not None:
            cleared = review_mod.clear_input_text(session)
            self.repo.save(cleared, expected_version=session.version)
            session = cleared
        return self._result_from_terminal(session)

    def _result_from_terminal(self, session: IntakeSession) -> Any:
        """由**持久终态**构造结果：重读已 CAS 的 APPLIED Session，返回其冻结身份。"""
        persisted = self.repo.get(session.session_id)
        if (
            persisted is None
            or persisted.status is not IntakeSessionStatus.APPLIED
            or persisted.product_key is None
            or persisted.revision_id is None
            or persisted.hero_version_id is None
            or persisted.mutation_id is None
        ):
            raise InvalidStateError(
                "an applied session must carry its frozen apply identity",
                details={"reason": "apply_not_allowed"},
            )
        return apply_mod.IntakeApplyResult(
            session_id=persisted.session_id,
            status=apply_mod.IntakeApplyResultStatus.APPLIED,
            product_key=persisted.product_key,
            revision_id=persisted.revision_id,
            hero_version_id=persisted.hero_version_id,
            mutation_id=persisted.mutation_id,
            cleanup_warning=False,
        )


class InlineAiScheduler:
    """同步调度器：``schedule`` 内立即恰一次完成（测试确定性用）。

    与 D1 ``RecordingScheduler(run_sync=True)`` 同形状：构造时注入完成服务，
    ``schedule`` 收到已持久 AI_RUNNING 的 Job 后同步转发。
    """

    __slots__ = ("complete", "calls")

    def __init__(self, *, complete: Any) -> None:
        self.complete = complete
        self.calls: list[tuple[StartedGenerationJob, ExecutionContext]] = []

    def schedule(self, *, job: StartedGenerationJob, context: ExecutionContext) -> None:
        self.calls.append((job, context))
        self.complete.complete(job=job, context=context)


class FixtureComposition:
    """把真实 Application 服务装配进 Intake 组合包（内存注入边界）。

    组成（与 web.api 冻结 Protocol 消费面一一对应）：

    - 真实 B3–B6：``IntakeQueryService`` / ``IntakeReviewService`` /
      ``IntakeValidationService`` / ``IntakeSubmissionService``，以及 B4 启动 +
      完成（真实 ``StartGenerationService`` / ``CompleteGenerationService`` /
      ``IntakeAiWorkflowService``，AI run 本体由 ``ScriptedAiService`` 提供）。
    - fake 边界：``FixtureCreateService``（B1 形状）、``FixtureMedia`` /
      ``FixtureProductTypes`` / ``FixtureAiInputPort`` / ``FixtureConfigResolver`` /
      ``FixtureProposalValidator`` / ``FixturePreparation`` /
      ``FixtureApplyExecutor``（后者用既有 review 状态机 + MemRepo CAS 模拟
      REVIEW → APPLYING → APPLIED 与独立文本清空的成功终态）。
    """

    def __init__(self, *, ai_delay_seconds: float = 0.0) -> None:
        self.repo = MemRepo()
        self.media = FixtureMedia()
        self.product_types = FixtureProductTypes()
        self.create = FixtureCreateService(self.repo, self.media)
        self.query = IntakeQueryService(sessions=self.repo)
        self.ai_service = ScriptedAiService(delay_seconds=ai_delay_seconds)
        self.ai_workflow = IntakeAiWorkflowService(
            sessions=self.repo,
            ai_service=self.ai_service,
        )
        self.input_port = FixtureAiInputPort(self.repo, self.media)
        self.config_resolver = FixtureConfigResolver()
        self.generation_start = StartGenerationService(
            sessions=self.repo,
            input=self.input_port,
            config=self.config_resolver,
            workflow=self.ai_workflow,
        )
        self.generation_complete = CompleteGenerationService(workflow=self.ai_workflow)
        self.review = IntakeReviewService(sessions=self.repo)
        self.validator = FixtureProposalValidator()
        self.validation = IntakeValidationService(
            sessions=self.repo, validator=self.validator
        )
        self.preparation = FixturePreparation(self.media)
        self.apply = FixtureApplyExecutor(self.repo)
        self.submission = IntakeSubmissionService(
            sessions=self.repo,
            preparation=self.preparation,
            apply=self.apply,
        )

    def bundle(self) -> Any:
        """按 web.api 冻结 ``IntakeApiServices`` 字段装配组合包。"""
        from commerce_ops.web.api import IntakeApiServices

        return IntakeApiServices(
            query=self.query,
            create=self.create,
            generation_start=self.generation_start,
            generation_complete=self.generation_complete,
            review=self.review,
            validation=self.validation,
            submission=self.submission,
            media=self.media,
            product_types=self.product_types,
        )


def build_fixture_composition(*, ai_delay_seconds: float = 0.0) -> FixtureComposition:
    """构造合成组合（内存状态；默认 AI 无延迟，测试确定性）。"""
    return FixtureComposition(ai_delay_seconds=ai_delay_seconds)


# ---------------------------------------------------------------------------
# fixture 专用成功落地页（GET /products/{product_key}；不属于正式 create_app）
# ---------------------------------------------------------------------------


def render_fixture_product_success(product_key: str, session: IntakeSession) -> str:
    """渲染合成成功落地页（中文；**只含**成功说明 + 脱敏合成身份）。

    页面内明确标注“合成验收 / fixture（演示数据）”，不伪装正式 Product
    Browser；身份字段全部 HTML 转义，不携带 session/mutation 恢复身份、媒体、
    manifest、raw text 或任何正式数据。
    """
    key = html.escape(product_key)
    revision_id = html.escape(session.revision_id or "")
    hero_version_id = html.escape(session.hero_version_id or "")
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        "<title>商品入库成功（合成验收）</title></head><body><main>"
        "<h1>商品入库成功</h1>"
        '<p class="fixture-badge"><strong>合成验收 · fixture（演示数据）</strong></p>'
        "<p>本次入库为<strong>合成验收数据</strong>：全部状态在内存中，未读取或写入任何"
        "正式数据、文件、凭证、媒体或渠道 API。本页不是正式商品浏览器"
        "（Product Browser）。</p>"
        "<h2>入库身份（脱敏合成值）</h2><ul>"
        f"<li>商品标识（product key）：<code>{key}</code></li>"
        f"<li>Revision：<code>{revision_id}</code></li>"
        f"<li>Hero 版本：<code>{hero_version_id}</code></li>"
        "</ul>"
        '<p><a href="/intake">← 返回新建商品入库</a></p>'
        "</main></body></html>"
    )


def create_fixture_product_page_router(repo: MemRepo) -> APIRouter:
    """构造 fixture 专用 ``GET /products/{product_key}`` 落地页 router。

    只在本 fixture 组合装配（``build_fixture_app``）中注册，不属于正式
    ``create_app``；只做只读渲染：未知 / 尚未 APPLIED 的 product_key → 404
    （与资源缺失同语义，不伪装正式 Product Browser）。安全门禁仍全局生效。
    """
    router = APIRouter()

    @router.get("/products/{product_key}", include_in_schema=False, name="fixture:product_success_page")
    def product_success_page(product_key: str):
        session = repo.find_applied_by_product_key(product_key)
        if session is None:
            raise NotFoundError(
                "no applied fixture product found for this product_key",
                details={"field": "product_key",
                         "reason": "product_not_found"},
            )
        return HTMLResponse(content=render_fixture_product_success(product_key, session))

    return router


def build_fixture_app(
    composition: FixtureComposition | None = None,
    scheduler: Any | None = None,
    *,
    users: dict[str, Role] | None = None,
    csrf_secret: str | bytes | None = FIXTURE_CSRF_SECRET,
    trusted_proxy_hosts: set[str] | None = None,
    allowed_hosts: set[str] | None = None,
    demo_identity: bool = False,
    demo_actor: str = "bob",
) -> Any:
    """用 ``create_app`` 显式组合装配 Intake（页面 + API 同时注册）。

    - ``composition`` 缺省时自建（全部内存状态）。
    - ``scheduler`` 缺省 None → ``create_app`` 使用默认进程内线程调度器
      （线程只在 AI start 后创建）；测试传 ``InlineAiScheduler(complete=...)``
      获得同步完成。
    - ``demo_identity`` 只应用于合成演示：回环 peer 缺省身份头时注入
      ``demo_actor``（非回环不做任何注入；正式部署不经本 fixture）。
    """
    composition = composition or FixtureComposition()
    users = dict(users) if users is not None else dict(DEMO_USERS)

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(users),
        csrf_secret=csrf_secret,
        trusted_proxy_hosts=(
            trusted_proxy_hosts if trusted_proxy_hosts is not None else {"testclient", "127.0.0.1", "::1"}
        ),
        allowed_hosts=allowed_hosts if allowed_hosts is not None else {"testserver"},
        intake_services=composition.bundle(),
        intake_ai_scheduler=scheduler,
    )
    # fixture 范围内补挂成功落地页（只读；不属于正式 create_app；页面数据源为
    # 同一内存组合的 MemRepo 已 APPLIED 终态）。
    app.include_router(create_fixture_product_page_router(composition.repo))
    if demo_identity:
        return demo_identity_app(app, actor=demo_actor)
    return app


def demo_identity_app(app: Any, *, actor: str) -> Any:
    """合成演示包装：回环 peer 且缺少 ``X-Authenticated-User`` 时注入演示 actor。

    只服务于本机真实浏览器验收（模拟 S3-04A 架构中 Caddy 覆盖身份头的角色）；
    非回环 peer 的请求原样透传给安全门禁（fail-closed），本包装**不做**任何
    授权判定。
    """

    async def wrapper(scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope.get("type") == "http" and scope.get("method") in ("GET", "POST", "PUT", "DELETE", "PATCH"):
            client = scope.get("client")
            peer_host = client[0] if client else None
            if peer_host in ("127.0.0.1", "::1"):
                headers = scope.setdefault("headers", [])
                lowered = [key.lower() for key, _ in headers]  # type: ignore[misc]
                if b"x-authenticated-user" not in lowered:
                    headers.append((b"x-authenticated-user", actor.encode("utf-8")))
        await app(scope, receive, send)

    return wrapper


def run_fixture_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8877,
    actor: str = "bob",
    ai_delay_seconds: float = 1.2,
) -> None:
    """启动合成 Intake Web 服务（仅回环；供真实浏览器验收）。

    ``host`` 只接受 ``127.0.0.1`` / ``::1``（其它值启动前 ``ValueError``
    fail-closed；CLI 的 ``--host`` 同样受限）。用法（真实浏览器验收入口）：

    .. code-block:: console

        uv run --project commerce-ops python \\
            commerce-ops/tests/support/intake_browser_fixture.py --port 8877
    """
    host = validate_loopback_host(host)
    composition = build_fixture_composition(ai_delay_seconds=ai_delay_seconds)
    app = build_fixture_app(
        composition,
        scheduler=None,  # 默认进程内线程调度器（演示 AI 状态条）
        # ``allowed_hosts`` 同时服务安全门禁的两处校验，二者共用同一集合：
        # - Host 头校验（gate）要求**精确项**（含端口）：``127.0.0.1:8877``。
        # - Origin 校验（gate 的 ``_check_origin``）要求 **裸 hostname**（不含
        #   端口）在集合内：浏览器写请求 Origin ``http://127.0.0.1:8877`` 取
        #   ``127.0.0.1``。只给带端口项会导致真实浏览器合法同源写请求被误判为
        #   ``origin_mismatch``，故必须两者同时提供。
        # 集合仅含回环监听地址（127.0.0.1 / ::1 / localhost 及其端口形式）；
        # 不加入 0.0.0.0、外部域名或通配符（fail-closed）。
        allowed_hosts={
            # 裸回环 hostname：供 Origin hostname 校验（含 IPv6 ``::1``）。
            "127.0.0.1",
            "::1",
            "localhost",
            # Host 头精确项（含端口）：浏览器经回环访问。
            f"127.0.0.1:{port}",
            f"[::1]:{port}",
            f"localhost:{port}",
            # TestClient（ASGI 进程内）默认 Host。
            "testserver",
        },
        demo_identity=True,
        demo_actor=actor,
    )
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S3-04 Intake Web 合成 fixture（内存状态；仅监听回环）"
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        choices=sorted(LOOPBACK_HOSTS),
        help="监听地址：仅允许回环 127.0.0.1 或 ::1（缺省 127.0.0.1）",
    )
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--actor", default="bob", help="演示身份（DEMO_USERS 之一）")
    parser.add_argument("--ai-delay", type=float, default=1.2, help="合成 AI 演示延迟秒数")
    return parser.parse_args(argv)


if __name__ == "__main__":
    import sys
    from pathlib import Path

    # 允许直接 ``uv run --project commerce-ops python tests/support/intake_browser_fixture.py``
    _src = Path(__file__).resolve().parents[2] / "src"
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    _args = _parse_args()
    run_fixture_server(
        host=_args.host,
        port=_args.port,
        actor=_args.actor,
        ai_delay_seconds=_args.ai_delay,
    )
