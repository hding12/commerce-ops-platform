"""独立广告只读同步进程；不占用渠道发布 Worker。"""
import signal
import threading
import time
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError


def run_sync(*, once=False, service=None, authorization=None, stop=None, wait_seconds=5):
    if authorization is None:
        from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
        authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    if service is None:
        from .bootstrap import open_runtime, resolve_config
        from .ads_composition import build_ads_read_service
        service = build_ads_read_service(open_runtime(resolve_config())).analytics
    context = ExecutionContext("system:ads.analytics", Source.WORKER,
                               frozenset({Capability.ADMIN, Capability.READ}),
                               triggered_by=authorization.principal_username())
    stopped = stop if stop is not None else threading.Event()
    previous = {}
    if stop is None and threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, lambda *_: stopped.set())
    # One visit reader plus the existing ad worker. No unbounded fan-out.
    def visits():
        while not stopped.is_set():
            try:
                busy = service.collect_product(context)
            except Exception as exc:
                code = exc.code.value if isinstance(exc, CommerceOpsError) else "internal_error"
                print("visit_sync_error=" + str(code), flush=True)
                busy = False
            stopped.wait(2 if busy else 15)

    reader = None
    if not once and hasattr(service,"collect_product"):
        reader = threading.Thread(target=visits,name="ml-visits")
        reader.start()
    next_schedule = 0.0
    try:
        while not stopped.is_set():
            try:
                if time.monotonic() >= next_schedule:
                    service.schedule_due(context)
                    next_schedule = time.monotonic() + 300
                service.run_once(context)
            except CommerceOpsError as exc:
                # Only stable error codes; provider payloads/credentials never enter logs.
                print("ads_sync_error=" + str(exc.code.value), flush=True)
                if once:
                    return 1
            if once:
                return 0
            stopped.wait(wait_seconds)
    finally:
        if reader is not None:
            stopped.set()
            reader.join()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0
