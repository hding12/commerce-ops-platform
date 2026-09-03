"""全局跨进程写锁基础设施（S1-04B；V2 6.2 全局写锁）。

实现 ``GlobalWriteLock``：基于 ``fcntl.flock(LOCK_EX)`` 的短时提交互斥，构造
接收**绝对** ``pathlib.Path`` 锁文件路径（相对路径拒绝）；锁文件 ``0o600`` 并拒绝
符号链接/目录/不安全替换；上下文进入返回锁对象自身（``wait_seconds`` 为有限非负
等待秒数）；同实例重入 fail-closed；任何失败路径都不遗留本进程锁。公开错误统一为
``WriteLockError``（稳定 reason 区分，不泄漏路径或底层异常 repr）；构造期参数错误
（相对路径 / 非法 timeout）抛稳定 ``InvalidArgumentError``。

本包不读取环境变量、不导入 ``DataPaths``，也不包含 AI/上传/渠道 API/业务工作。
"""

from __future__ import annotations

from .global_write_lock import GlobalWriteLock, WriteLockError

__all__ = ["GlobalWriteLock", "WriteLockError"]
