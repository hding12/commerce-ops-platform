"""``commerce_ops.infrastructure.media``：媒体基础设施包（S4-02D1）。

范围（实现 ``application.media.gallery_service`` 冻结的 ``GalleryImageProbe``
Port，供 ``GalleryUploadService`` 注入使用）：

- ``PillowGalleryImageProbe``：只从上传 bytes 确定性解码格式与尺寸（白名单
  JPEG/PNG/WEBP，稳定映射 ``jpeg``/``png``/``webp``），限制资源消耗并把损坏、
  动画、多帧或不支持格式翻译为稳定安全错误；不保存文件、不修改输入、不回显
  底层库消息或内容。
- ``DEFAULT_MAX_PIXELS``：默认固定像素预算（宽×高上限），构造器可显式传入
  正整数覆盖以便测试。

本包**不实现** SQLite / 文件 Blob / Web / 组合根；只读内存 bytes，不读取或写入
正式数据根 / secrets / 路径 / 媒体文件。
"""

from __future__ import annotations

from commerce_ops.infrastructure.media.image_probe import (
    DEFAULT_MAX_PIXELS,
    PillowGalleryImageProbe,
)

__all__ = [
    "DEFAULT_MAX_PIXELS",
    "PillowGalleryImageProbe",
]
