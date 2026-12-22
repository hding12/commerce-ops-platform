import base64
import hashlib
import pytest
from fastmcp.exceptions import ToolError
from commerce_ops.mcp import transfer


def test_chunked_roundtrip_and_private_expiry(monkeypatch):
    pool = transfer.Transfers()
    data = bytes(range(256)) * 5000
    digest = hashlib.sha256(data).hexdigest()
    for start in range(0, len(data), 18432):
        body = base64.b64encode(data[start:start+18432]).decode()
        args = ("owner", digest, start, body, len(data))
        progress = pool.put(*args)
        assert pool.put(*args) == progress
    assert progress["complete"]
    with pytest.raises(ToolError):
        pool.get("other", digest)
    raw = pool.get("owner", digest)
    offset = 0
    result = bytearray()
    while offset is not None:
        part = transfer.download(raw, offset, "image/png", digest)
        result.extend(base64.b64decode(part["data"]))
        offset = part["next_offset"]
    assert result == data
    monkeypatch.setattr(transfer, "monotonic", lambda: float("inf"))
    with pytest.raises(ToolError):
        pool.get("owner", digest)


def test_corrupt_and_out_of_order_rejected():
    pool = transfer.Transfers()
    for offset, data in [(1, "YQ=="), (0, "!!!!"), (0, "YWI=")]:
        with pytest.raises(ToolError):
            pool.put("owner", "0"*64, offset, data, 2)
    with pytest.raises(ToolError):
        pool.get("owner", "0"*64)


def test_sdk_helper_roundtrip(tmp_path):
    import asyncio
    import runpy
    from pathlib import Path
    from types import SimpleNamespace

    sdk = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/mcp/image_transfer.py"))
    pool = transfer.Transfers()

    class Client:
        async def call_tool(self, name, args):
            if name == "image_stage":
                result = pool.put("owner", **args)
            else:
                assert name == "image_original"
                result = transfer.download(pool.get("owner", args["digest"]), args["offset"], "image/png")
            return SimpleNamespace(isError=False, structuredContent=result)

    async def run():
        source = tmp_path / "sample.png"
        target = tmp_path / "result.png"
        source.write_bytes(bytes(range(256)) * 2100)
        image = await sdk["stage"](Client(), source)
        await sdk["download"](Client(), target, product_key="sample", digest=image["sha256"])
        assert source.read_bytes() == target.read_bytes()

    asyncio.run(run())
