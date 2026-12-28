"""ML 调用归因。只传递脱敏后的操作元数据，不参与业务决策。"""

import logging
import re
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from functools import wraps
from hashlib import sha256
from inspect import signature
from threading import Lock
from time import time
from uuid import uuid4

from .system.grant_admin import require_admin

_active = ContextVar("ml_usage", default=None)
_web = ContextVar("ml_user", default=None)
_log = logging.getLogger(__name__)
_lock = Lock()
_lost = {}


def pseudonym(value):
    return sha256(str(value).encode()).hexdigest()[:12]


def account_name(value):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[\w.-]{1,80}", value)
        else "未归属"
    )


@contextmanager
def web_actor(actor, machine):
    token = _web.set((actor, machine))
    try:
        yield
    finally:
        _web.reset(token)


def identity(ctx):
    web, machine = _web.get() or ("", False)
    actor = getattr(ctx, "actor", "") or web
    if machine or str(actor).startswith("machine:"):
        return "机器授权", "应用 " + pseudonym(web or actor)
    if getattr(ctx, "source", None) == "worker" or str(actor).startswith("system:"):
        return "后台任务", "系统任务"
    if actor:
        return (
            "网页" if web or getattr(ctx, "source", None) == "web" else "CLI"
        ), "用户 " + pseudonym(actor)
    return "未归属", "未归属"


@dataclass
class Task:
    module: str
    action: str
    shop: str
    source: str
    actor: str
    id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=time)
    parent: str = ""
    state: str = ""
    cached: int = 0
    batch: int = 0
    incomplete: bool = False
    sink: object = None
    events: list = field(default_factory=list)
    lock: object = field(default_factory=Lock)
    memo: dict = field(default_factory=dict, repr=False)

    def append(self, sink, event):
        with self.lock:
            self.sink = sink
            self.events.append(event)
            if len(self.events) >= 128:
                self.flush(final=False)

    def flush(self, final=True):
        if self.sink is None:
            return
        key = getattr(self.sink, "file", None)
        with _lock:
            missed = _lost.pop(key, 0)
        try:
            self.sink.record(self, self.events, final, missed)
        except Exception:  # noqa: BLE001 - telemetry must not replace a channel result
            self.incomplete = True
            with _lock:
                _lost[key] = _lost.get(key, 0) + missed + max(len(self.events), 1)
            _log.warning("API 用量记录未写入，业务流程继续")
        finally:
            self.batch += 1
            self.events = []


def request_context():
    task = _active.get()
    return (
        (task.shop, task.source, task.action)
        if task
        else ("未归属", identity(None)[0], "")
    )


def sales_memo():
    task = _active.get()
    if task and task.action in ("销售增量同步", "刷新订单", "售后同步"):
        return task.memo
    return None


def bind_usage(shop, parent=None, initiator=None):
    task = _active.get()
    if task is not None:
        task.shop = account_name(shop)
        if parent:
            task.parent = pseudonym(parent)
        if initiator:
            task.actor = "用户 " + pseudonym(initiator)


def mark_failure(*, unknown=False, fallback=False):
    task = _active.get()
    if task:
        if fallback:
            task.cached += 1
        task.state = "待对账" if unknown else "执行异常"


def cached_week(archive, category, week):
    # Cooldowns, in-flight requests and idempotency replays need not have a cached result.
    if getattr(archive, "usage", None) is None:
        return
    try:
        if archive.no_public(category, week):
            cache_hit(archive, no_public=True)
        elif archive.current(category, week):
            cache_hit(archive)
    except Exception:  # noqa: BLE001 - an optional classification must not break the caller
        _log.warning("无法核验周榜缓存命中")


def cache_hit(archive, no_public=False):
    task = _active.get()
    if task is not None:
        task.sink = getattr(archive, "usage", None)
        task.cached += 1
        task.state = "暂无公开榜单" if no_public else "已复用"


def metered(module, action):
    def decorate(fn):
        sig = signature(fn)

        @wraps(fn)
        def call(*args, **kwargs):
            args_by_name = sig.bind_partial(*args, **kwargs).arguments
            ctx = args_by_name.get("context") or args_by_name.get("ctx")
            shop = account_name(
                args_by_name.get("account_key")
                or args_by_name.get("channel_account_key")
                or getattr(args_by_name.get("account"), "channel_account_key", None)
            )
            outer = _active.get()
            if outer and (
                outer.shop == shop or shop == "未归属" or outer.shop == "未归属"
            ):
                if outer.shop == "未归属":
                    outer.shop = shop
                return fn(*args, **kwargs)
            task = Task(module, action, shop, *identity(ctx))
            job = args_by_name.get("job")
            parent = (
                args_by_name.get("task_id")
                or getattr(job, "submission_id", None)
                or getattr(ctx, "request_id", None)
            )
            if job and getattr(job, "created_by", None):
                name = job.created_by
                task.actor = (
                    "应用 " if str(name).startswith("machine:") else "用户 "
                ) + pseudonym(name)
            if job and getattr(job, "job_type", "") in (
                "channel.publish",
                "channel.update",
                "channel.description",
            ):
                task.action = {
                    "channel.publish": "发布商品",
                    "channel.update": "更新刊登",
                    "channel.description": "提交描述",
                }[job.job_type]
            if parent:
                task.parent = pseudonym(parent)
            token = _active.set(task)
            try:
                result = fn(*args, **kwargs)
                if not isinstance(result, dict) and str(
                    getattr(result, "status", "")
                ).lower() in ("unknown", "failed"):
                    task.state = (
                        "待对账"
                        if str(result.status).lower() == "unknown"
                        else "执行异常"
                    )
                if isinstance(result, dict):
                    status = str(result.get("status", "")).lower()
                    if status == "no_public":
                        task.state = "暂无公开榜单"
                    elif (
                        status
                        in (
                            "failed",
                            "error",
                            "auth",
                            "missing",
                            "limited",
                            "partial",
                            "partial_failure",
                        )
                        or result.get("ok") is False
                    ):
                        task.state = "执行异常"
                    elif status == "unknown":
                        task.state = "待对账"
                return result
            except BaseException as exc:
                task.state = (
                    "暂无公开榜单"
                    if task.state == "暂无公开榜单"
                    or getattr(exc, "code", None) == "no_public_trends"
                    else "执行异常"
                )
                raise
            finally:
                _active.reset(token)
                task.flush()

        return call

    return decorate


def observe(sink, module, event):
    task = _active.get()
    if task is not None:
        task.append(sink, event)
    else:
        task = Task(module, "渠道请求", "未归属", *identity(None), started=event[0])
        task.append(sink, event)
        task.flush()


def usage_context():
    # Never propagate unrelated transaction handles to a worker thread.
    context = Context()
    context.run(_active.set, _active.get())
    context.run(_web.set, _web.get())
    return context


def usage_map(pool, fn, values):
    futures = [pool.submit(usage_context().run, fn, value) for value in values]
    return (future.result() for future in futures)


class ApiUsageService:
    def __init__(self, store):
        self.store = store

    def report(self, ctx, **filters):
        require_admin(ctx)
        if filters.pop("analysis", False):
            return self.store.analysis(
                filters.get("span", "今天"),
                filters.get("shop", ""),
                filters.get("source", ""),
            )
        return self.store.report(**filters)
