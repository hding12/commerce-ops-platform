"""请求生命周期内的只读 NDJSON 导出；断线取消、全局限流，不创建后台持久任务。"""
import asyncio
import json
import queue
import threading

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from commerce_ops.application.contracts import ExecutionContext
from ..deps import web_execution_context

_SLOTS = threading.BoundedSemaphore(2)


def add_snapshot_route(router, service):
    @router.get("/export-snapshot")
    async def export_snapshot(request: Request, account_key: str = Query(...),
                              date_from: str = Query(...), date_to: str = Query(...),
                              context: ExecutionContext = Depends(web_execution_context)):
        validate = getattr(service, "validate_export", None)
        collect = getattr(service, "export_snapshot", None)
        if not callable(validate) or not callable(collect):
            raise HTTPException(503, "完整广告导出暂不可用。")
        await asyncio.to_thread(validate, context, account_key, date_from=date_from, date_to=date_to)
        if not _SLOTS.acquire(blocking=False):
            raise HTTPException(429, "已有完整导出正在运行，请稍后重试。")
        messages = queue.Queue(maxsize=16)
        cancel = threading.Event()

        def emit(message):
            while not cancel.is_set():
                try:
                    messages.put(message, timeout=0.2)
                    return
                except queue.Full:
                    continue
            raise InterruptedError("export cancelled")

        def run():
            try:
                result = collect(context, account_key, date_from=date_from, date_to=date_to,
                                 on_progress=emit, cancelled=cancel.is_set)
                if not cancel.is_set():
                    # 发送最终结果前再次授权，防止最后请求至下载之间的撤权。
                    validate(context, account_key, date_from=date_from, date_to=date_to)
                    emit({"type": "complete", "snapshot": result})
            except Exception:
                if not cancel.is_set():
                    emit({"type": "error", "message": "完整导出未完成，请检查账号权限或稍后重试；未生成成功文件。"})
            finally:
                _SLOTS.release()

        async def stream():
            worker = None
            try:
                worker = asyncio.create_task(asyncio.to_thread(run))
                yield json.dumps({"type": "progress", "requests": 0, "message": "正在采集完整逐日数据，可取消。"}, ensure_ascii=False) + "\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        message = messages.get_nowait()
                    except queue.Empty:
                        if worker.done():
                            break
                        await asyncio.sleep(0.1)
                        continue
                    if message.get("type") == "complete":
                        try:
                            await asyncio.to_thread(validate, context, account_key, date_from=date_from, date_to=date_to)
                        except Exception:
                            message = {"type": "error", "message": "导出权限已变化，结果未下载。"}
                    yield json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n"
                    if message.get("type") in ("complete", "error"):
                        break
            finally:
                cancel.set()
                # 网络请求有短超时；线程在下一请求边界停止。槽位仅由真正结束的线程释放。
                if worker is None:
                    _SLOTS.release()

        return StreamingResponse(stream(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
