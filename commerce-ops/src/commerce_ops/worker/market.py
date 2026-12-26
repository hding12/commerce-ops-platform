"""One low-priority, GET-only market sampler. Never occupy a publishing slot."""

from concurrent.futures import ThreadPoolExecutor
import logging
import time


class WeeklyMarket:
    def __init__(self, observe, *, interval=32):
        self.interval = interval
        self.observe = observe
        self.executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="market-weekly"
        )
        self.active = None
        self.next_at = 0

    def poll(self):
        now = time.monotonic()
        if now < self.next_at or (self.active and not self.active.done()):
            return
        if self.active:
            try:
                outcome = self.active.result()
            except Exception:
                logging.getLogger(__name__).warning(
                    "MLC observations paused after a local failure"
                )
                outcome = "error"
            self.active = None
            if outcome in ("idle", "error", "limited", "auth"):
                self.next_at = now + (1800 if outcome == "limited" else 300)
                return
        self.next_at = now + self.interval
        self.active = self.executor.submit(self.observe)

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
