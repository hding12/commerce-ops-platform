import base64
import io
import json
import zipfile

import pytest
from commerce_ops.application.sales.workbench import SalesWorkbenchService
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import PermissionDeniedError

from commerce_ops.infrastructure.sales.paris_reader import ParisSalesReader, ParisSalesReaderError, ParisSalesTransport


def _zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("label.pdf", b"%PDF-1.4\ncontent")
    return buf.getvalue()


class _Transport:
    def __init__(self, body, status=200): self.body, self.status, self.calls = body, status, []
    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return type("Reply", (), {"body_bytes":self.body,"status":self.status})()


def _reader(transport):
    return ParisSalesReader(type("Tokens", (), {"token_for":lambda _self, _account:"synthetic-token"})(),
                            lambda _account:"seller", transport)


def test_paris_labels_posts_only_selected_suborders_and_returns_validated_zip():
    data = _zip()
    reply = json.dumps({"data":base64.b64encode(data).decode(),"labelIds":["L1"]}).encode()
    transport = _Transport(reply)
    assert _reader(transport).download_labels(object(), ["S-1"]) == data
    method, url, kwargs = transport.calls[0]
    assert method == "POST" and url.endswith("/v2/label/download")
    assert json.loads(kwargs["body_bytes"]) == {"subOrderNumbers":["S-1"]}


@pytest.mark.parametrize("body", [b"false", b"{}", b"not-json"])
def test_paris_labels_reject_false_and_malformed_payload(body):
    with pytest.raises(ParisSalesReaderError): _reader(_Transport(body)).download_labels(object(), ["S-1"])


def test_paris_labels_reject_invalid_suborder_and_get_only_transport_guards_post_path():
    with pytest.raises(ParisSalesReaderError): _reader(_Transport(b"{}")).download_labels(object(), ["../bad"])
    transport = ParisSalesTransport()
    with pytest.raises(ParisSalesReaderError):
        transport.request("POST", "https://api-developers.ecomm.cencosud.com/v2/label/print", headers={}, body_bytes=b"{}")


def test_paris_labels_rejects_traversal_and_corrupt_zip_and_allows_multiple_label_ids():
    unsafe = io.BytesIO()
    with zipfile.ZipFile(unsafe, "w") as archive:
        archive.writestr("../outside.pdf", b"%PDF-1.4")
    response = json.dumps({"data":base64.b64encode(unsafe.getvalue()).decode(),"labelIds":["L1","L2"]}).encode()
    with pytest.raises(ParisSalesReaderError): _reader(_Transport(response)).download_labels(object(), ["S-1"])
    corrupt = _zip()[:-6]
    response = json.dumps({"data":base64.b64encode(corrupt).decode(),"labelIds":["L1"]}).encode()
    with pytest.raises(ParisSalesReaderError): _reader(_Transport(response)).download_labels(object(), ["S-1"])
    good = json.dumps({"data":base64.b64encode(_zip()).decode(),"labelIds":["L1","L2"]}).encode()
    assert _reader(_Transport(good)).download_labels(object(), ["S-1"]).startswith(b"PK")


def test_workbench_paris_labels_enforces_authorization_gate_and_audits_failures():
    class Account:
        channel_account_key = "paris-a"
        channel = Channel.PARIS
        status = ChannelAccountStatus.ENABLED
    class Accounts:
        def get_account(self, key):
            return Account() if key == "paris-a" else None
    class Gate:
        def __init__(self, blocked=False): self.blocked=blocked; self.calls=[]
        def require_write_allowed(self, context, operation):
            self.calls.append(operation)
            if self.blocked: raise PermissionDeniedError("maintenance")
    class Store:
        def __init__(self): self.events=[]
        def record_label_event(self, context, key, ids, success, now, event, write_gate): self.events.append(success)
    class Sales:
        def __init__(self, gate): self._write_gate=gate; self._store=Store(); self.checks=0
        def _require_identity(self, context, action, key):
            self.checks += 1
            if context.actor == "viewer": raise PermissionDeniedError("forbidden")
        def _label_event(self, *args): return {}
    class Repo:
        def has_paris_suborders(self, key, ids): return key == "paris-a" and ids == ["SUB-1"]
    class Reader:
        def __init__(self, fail=False): self.calls=[]; self.fail=fail
        def download_labels(self, account, ids):
            self.calls.append(ids)
            if self.fail: raise type("ReaderError", (Exception,), {"code":"label_download_unknown"})()
            return b"PK\x03\x04zip"
    context=ExecutionContext("editor", Source.WEB, capabilities_for_role(Role.EDITOR))
    gate=Gate(); sales=Sales(gate); reader=Reader()
    service=SalesWorkbenchService(accounts=Accounts(), sales_service=sales, repository=Repo(), paris_label_reader=reader)
    assert service.paris_labels(context,"paris-a",["SUB-1"]) == b"PK\x03\x04zip"
    assert reader.calls == [["SUB-1"]] and sales._store.events == [True]
    assert gate.calls == ["sales.labels.download"] and sales.checks >= 2

    blocked_gate=Gate(True); blocked_sales=Sales(blocked_gate); blocked_reader=Reader()
    blocked=SalesWorkbenchService(accounts=Accounts(),sales_service=blocked_sales,repository=Repo(),paris_label_reader=blocked_reader)
    with pytest.raises(PermissionDeniedError): blocked.paris_labels(context,"paris-a",["SUB-1"])
    assert blocked_reader.calls == []
    assert blocked_sales._store.events == []  # The maintenance gate blocks before any remote request.

    failing_sales=Sales(Gate()); failing_reader=Reader(True)
    failing=SalesWorkbenchService(accounts=Accounts(),sales_service=failing_sales,repository=Repo(),paris_label_reader=failing_reader)
    with pytest.raises(Exception, match="Paris 面单下载未完成"):
        failing.paris_labels(context,"paris-a",["SUB-1"])
    assert failing_sales._store.events == [False]


def test_paris_labels_api_returns_zip_and_rejects_machine_identity():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from commerce_ops.web.api.sales import sales_execution_context
    from commerce_ops.web.api.sales_workbench import create_sales_workbench_router
    class Service:
        def __init__(self): self.calls=[]
        def paris_labels(self, context, account_key, suborders):
            self.calls.append((account_key, suborders))
            return b"PK\x03\x04synthetic"
    service=Service(); app=FastAPI(); app.include_router(create_sales_workbench_router(service))
    context=ExecutionContext("editor", Source.WEB, capabilities_for_role(Role.EDITOR))
    app.dependency_overrides[sales_execution_context] = lambda: context
    @app.middleware("http")
    async def mark_machine(request, call_next):
        if request.headers.get("x-synthetic-machine"):
            request.state.machine_scopes = []
        return await call_next(request)
    client=TestClient(app)
    response=client.post("/api/v1/sales/workbench/labels/paris",json={"account_key":"pa","suborder_numbers":["SUB-1"]})
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert service.calls == [("pa",["SUB-1"])]
    denied=client.post("/api/v1/sales/workbench/labels/paris",headers={"x-synthetic-machine":"1"},json={"account_key":"pa","suborder_numbers":["SUB-1"]})
    assert denied.status_code == 403 and len(service.calls) == 1
