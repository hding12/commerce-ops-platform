"""``commerce_ops.web.api.media``：S4-02G1 媒体 Web 组合注入包（显式整组装配面）。

本包把四个既有媒体 Router 工厂的最小**组合注入面**收敛为一个 frozen
``MediaApiServices`` 包，供 ``web.create_app`` 在调用方显式注入时整组装配：

- detail action 写 Router：``create_detail_media_router(detail_action)``
  （``media_detail``；详情图动作）。
- gallery Router：``create_gallery_router(upload=..., query=...)``
  （``media_gallery``；素材列表 + multipart 单文件上传 + 受控媒体读取）。
- hero query Router：``create_hero_query_router(hero_query)``
  （``media_hero``；Hero 版本只读列表/详情）。
- hero actions Router：``create_hero_actions_router(hero_mutation)``
  （``media_hero_actions``；Hero 版本写动作）。

组合语义（与 S3-04D3 Intake 一致，两组彼此独立可关闭）：

- ``MediaApiServices`` 缺省（``None``）→ 四组媒体 Router **整组不注册**，既有
  首页 / Intake / 健康检查与安全行为不变；
- 合法注入 → 依次注册 detail、gallery、hero query、hero actions 四个 Router，
  所有端点统一经过既有全局安全中间件（单一门禁）。

设计边界（同 Intake 组合纪律）：

- 本模块**只做 Web 组合接线**：不构造基础设施、不读取环境 / 数据根 / 文件、不
  增加页面或业务逻辑；五字段的运行时 Protocol（``DetailMediaActionService`` /
  ``GalleryUploadService`` / ``GalleryQueryService`` / ``HeroQueryProtocol`` /
  ``HeroMutationActionService``）直接取自各 Router 模块，禁止复制 Application
  接口或业务校验。
- 非法组合（非 ``MediaApiServices``、任一字段不满足相应 Protocol、缺失或半组
  启用）由 ``create_app`` 在 FastAPI 构造与任何 include_router / mount **之前**
  的纯校验 fail-closed 为稳定 ``ConfigurationError``；不会产生部分注册 app。
"""

from __future__ import annotations

from dataclasses import dataclass

from .media_detail import (
    DetailMediaActionService,
    create_detail_media_router,
)
from .media_gallery import (
    GalleryQueryService,
    GalleryUploadService,
    create_gallery_router,
)
from .media_hero import HeroQueryProtocol, create_hero_query_router
from .media_hero_actions import (
    HeroMutationActionService,
    create_hero_actions_router,
)

__all__ = [
    "MediaApiServices",
    # 四组媒体 Router 工厂（组合装配用；字段取自各 Router 模块 runtime Protocol）
    "create_detail_media_router",
    "create_gallery_router",
    "create_hero_query_router",
    "create_hero_actions_router",
    # 字段 runtime Protocol（纯接口，不复制 Application 实现）
    "DetailMediaActionService",
    "GalleryUploadService",
    "GalleryQueryService",
    "HeroQueryProtocol",
    "HeroMutationActionService",
]


@dataclass(frozen=True, slots=True)
class MediaApiServices:
    """四组媒体 Router 的**全部注入服务**（工厂创建 router 时提供）。

    五个字段（detail action / gallery upload / gallery query / hero query /
    hero mutation）必须同时提供且分别结构 conform 相应 Router 模块的 runtime
    Protocol；缺失或任一字段不满足都会让 ``create_app`` 在 FastAPI 构造前以
    稳定 ``ConfigurationError`` fail-closed（不产生半启用 app）。
    """

    detail_action: DetailMediaActionService
    gallery_upload: GalleryUploadService
    gallery_query: GalleryQueryService
    hero_query: HeroQueryProtocol
    hero_mutation: HeroMutationActionService
