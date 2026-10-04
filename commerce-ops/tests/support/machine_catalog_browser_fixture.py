"""仅临时合成数据的双入口浏览器验收服务；不能用于正式数据根。"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile

from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.application.system.machine_identity import MachineIdentityService
from commerce_ops.application.system.write_gate import WriteEnablePreconditions
from commerce_ops.cli.machine_identity import write_token_file
from commerce_ops.infrastructure.sqlite.machine_identity import SQLiteMachineIdentityStore
from support.product_catalog_browser_fixture import build_fixture_runtime


def build(port: int):
    root = Path(tempfile.mkdtemp(prefix="machine-catalog-browser-", dir="/private/tmp")).resolve()
    runtime, app = build_fixture_runtime(port=port, data_root=str(root), demo_identity=False)
    admin = ExecutionContext(actor="fixture-admin", source=Source.CLI, capabilities=frozenset({Capability.ADMIN}))
    # 合成 fixture 的显式开放；与其它测试一样注入合成 preconditions。
    runtime.maintenance_gate.enable_writes(
        admin, reason="synthetic browser fixture only", event_id="fixture-enable",
        occurred_at=datetime.now(timezone.utc),
        preconditions=WriteEnablePreconditions(True, "0" * 64, True, True, True),
    )
    identities = MachineIdentityService(SQLiteMachineIdentityStore(runtime.database))
    issued = identities.issue(context=admin, name="fixture-operator", role=Role.ADMIN,
                              scopes={"catalog.read", "catalog.classify", "catalog.manage"},
                              expires_in_seconds=3600, reason="synthetic browser fixture only")
    write_token_file(str(root / "catalog.token"), issued.token)
    metadata = {"root": str(root), "token_file": str(root / "catalog.token"),
                "credential_id": issued.credential.credential_id, "port": port}
    (root / "fixture.json").write_text(json.dumps(metadata), encoding="utf-8")

    async def wrapper(scope, receive, send):
        # 只为本机 UI 演示注入临时 editor；机器分支必须经过真实凭证认证。
        if scope.get("type") == "http" and not scope.get("path", "").startswith("/machine"):
            client = scope.get("client")
            if client and client[0] in {"127.0.0.1", "::1"}:
                scope = dict(scope)
                headers = list(scope.get("headers", []))
                if not any(k.lower() == b"x-authenticated-user" for k, _ in headers):
                    headers.append((b"x-authenticated-user", b"bob"))
                scope["headers"] = headers
        await app(scope, receive, send)

    return metadata, wrapper


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18880)
    args = parser.parse_args()
    metadata, app = build(args.port)
    print(json.dumps(metadata), flush=True)  # 路径仅指向本次随机合成 fixture，不含 token。
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
