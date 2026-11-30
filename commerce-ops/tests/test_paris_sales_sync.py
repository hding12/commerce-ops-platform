from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.application.sales.paris_sync import ParisSalesSync


class _Repo:
    def __init__(self):
        self.state = None
        self.rows = {}
        self.commits = []

    def get_sync_state(self, _key):
        return dict(self.state) if self.state else None

    def save_sync_state(self, _key, state, **_kwargs):
        self.state = dict(state)

    def upsert_suborders(self, _key, rows, _when, **kwargs):
        state = kwargs["sync_state"]
        for row in rows:
            self.rows[(row["order_id"], row["suborder_number"])] = dict(row)
        self.state = dict(state)
        self.commits.append((len(rows), self.state["next_offset"], self.state["status"]))


class _Gate:
    def require_write_allowed(self, _context, capability):
        assert capability == "sales.sync"


class _Reader:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def fetch_suborders(self, _account, *, offset, limit, updated_since=None, updated_until=None):
        self.calls.append((offset, limit, updated_since, updated_until))
        result = self.pages.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _row(order="order-demo", sub="sub-demo", updated="2026-01-01T00:00:00Z"):
    return {"order_id":order,"origin_order_number":order,"suborder_number":sub,
            "remote_suborder_id":"remote-demo","status_raw":4,"created_at":"2025-12-01T00:00:00Z",
            "updated_at":updated,"fulfillment_items":[]}


def _page(rows, total):
    return {"items":rows,"raw_count":len(rows),"paging":{"total":total},"complete":True}


def _page_with_raw(rows, raw_count, total):
    return {"items":rows,"raw_count":raw_count,"paging":{"total":total},"complete":True}


def _service(reader, repo, *, allowed=True):
    account = SimpleNamespace(channel_account_key="paris-demo",
        channel=SimpleNamespace(value="paris"),status=SimpleNamespace(value="enabled"))
    return ParisSalesSync(SimpleNamespace(get_account=lambda _key:account),reader,
        authorize=lambda _ctx,_key:allowed,repository=repo,write_gate=_Gate(),
        clock=lambda:datetime(2026,1,2,tzinfo=timezone.utc))


def test_sync_resumes_capped_full_history_then_marks_complete_once():
    repo = _Repo()
    reader = _Reader([_page([_row("o1","s1")],2),_page([_row("o2","s2")],2)])
    service = _service(reader,repo)
    context = SimpleNamespace(actor="admin")

    first = service.sync_account(context,"paris-demo",max_pages=1)
    assert first["status"] == "running" and first["next_offset"] == 1
    assert repo.state.get("last_success_at") is None
    second = service.sync_account(context,"paris-demo",max_pages=1)
    assert second["status"] == "complete" and second["next_offset"] == 0
    assert set(repo.rows) == {("o1","s1"),("o2","s2")}
    assert reader.calls == [(0,50,None,"2026-01-02T00:00:00Z"),(1,50,None,"2026-01-02T00:00:00Z")]
    assert repo.state["initial_sync"] is False


def test_failed_second_page_keeps_last_committed_cursor_for_safe_resume():
    repo = _Repo()
    reader = _Reader([_page([_row("o1","s1")],2),RuntimeError("synthetic transport failure")])
    service = _service(reader,repo)
    context = SimpleNamespace(actor="admin")
    assert service.sync_account(context,"paris-demo",max_pages=1)["next_offset"] == 1

    with pytest.raises(RuntimeError):
        service.sync_account(context,"paris-demo",max_pages=1)
    assert repo.state["status"] == "failed"
    assert repo.state["next_offset"] == 1
    assert len(repo.rows) == 1
    assert repo.commits == [(1,1,"running")]


def test_completed_incremental_pass_uses_overlap_watermark_and_upserts_idempotently():
    repo = _Repo()
    repo.state = {"status":"complete","watermark":"2026-01-01T00:00:00Z","last_success_at":"yesterday",
                  "next_offset":0}
    row = _row(updated="2026-01-01T00:02:00Z")
    reader = _Reader([_page([row],1),_page([row],1)])
    service = _service(reader,repo)
    context = SimpleNamespace(actor="admin")

    service.sync_account(context,"paris-demo")
    service.sync_account(context,"paris-demo")
    assert reader.calls[0][2] == "2025-12-31T23:55:00Z"
    assert reader.calls[0][3] == "2026-01-02T00:00:00Z"
    assert len(repo.rows) == 1


def test_sync_requires_account_authorization_before_read():
    reader = _Reader([])
    service = _service(reader,_Repo(),allowed=False)
    with pytest.raises(PermissionDeniedError):
        service.sync_account(SimpleNamespace(actor="editor"),"paris-demo")
    assert reader.calls == []


def test_sync_advances_by_upstream_count_when_page_rows_are_deduplicated():
    repo = _Repo()
    duplicate = _row("o1","s1")
    reader = _Reader([_page_with_raw([duplicate],2,3),_page([_row("o2","s2")],3)])
    service = _service(reader,repo)

    first = service.sync_account(SimpleNamespace(actor="admin"),"paris-demo",max_pages=1)
    assert first["next_offset"] == 2
    second = service.sync_account(SimpleNamespace(actor="admin"),"paris-demo",max_pages=1)
    assert second["status"] == "complete"
    assert reader.calls[1][0] == 2
    assert len(repo.rows) == 2


def test_sync_enriches_sibling_suborders_from_one_parent_read_and_keeps_verified_category():
    repo = _Repo()
    class _LegacyReader(_Reader):
        def __init__(self,pages):
            super().__init__(pages)
            self.legacy_calls=[]
        def fetch_legacy_order_enrichment(self,_account,*,suborder_number):
            self.legacy_calls.append(suborder_number)
            return {"origin_order_number":"shared-order","suborders":{
                "s1":{"status_raw":8,"status_source":"legacy_v1","status_category":"needs_action",
                      "status_label":"ready_to_ship","status_description":"ready","dispatch_date":"2026-01-03"},
                "s2":{"status_raw":8,"status_source":"legacy_v1","status_category":"needs_action",
                      "status_label":"ready_to_ship","status_description":"ready","dispatch_date":"2026-01-03"},
            }}
    first,second = _row("shared-order","s1"),_row("shared-order","s2")
    first["status_raw"] = second["status_raw"] = 8
    reader = _LegacyReader([_page([first,second],2)])
    result = _service(reader,repo).sync_account(SimpleNamespace(actor="admin"),"paris-demo")
    assert result["status"] == "complete"
    assert reader.legacy_calls == ["s1"]
    assert repo.rows[("shared-order","s1")]["status_category"] == "needs_action"
    assert repo.rows[("shared-order","s2")]["dispatch_date"] == "2026-01-03"


def test_sync_enriches_more_than_ten_origins_before_advancing_page():
    repo=_Repo()
    class _ManyLegacyReader(_Reader):
        def __init__(self,pages):
            super().__init__(pages)
            self.legacy_calls=[]
        def fetch_legacy_order_enrichment(self,_account,*,suborder_number):
            self.legacy_calls.append(suborder_number)
            return {"origin_order_number":f"order-{suborder_number}","suborders":{
                suborder_number:{"status_raw":8,"status_source":"legacy_v1",
                    "status_category":"needs_action","status_name":"ready_to_ship",
                    "status_label":"ready_to_ship","status_description":"ready",
                    "dispatch_date":"2026-01-03"}}}
    rows=[]
    for index in range(12):
        row=_row(f"order-s{index}",f"s{index}")
        row["status_raw"]=8
        rows.append(row)
    reader=_ManyLegacyReader([_page(rows,12)])

    result=_service(reader,repo).sync_account(SimpleNamespace(actor="admin"),"paris-demo")

    assert result["status"]=="complete"
    assert len(reader.legacy_calls)==12
    assert all(row.get("status_source")=="legacy_v1" for row in repo.rows.values())


def test_temporary_legacy_failure_keeps_page_cursor_until_enrichment_retries():
    repo=_Repo()
    row=_row("retry-order","retry-sub")
    row["status_raw"]=8
    page=_page([row],1)
    class _RetryReader(_Reader):
        def __init__(self):
            super().__init__([page,page])
            self.legacy_attempts=0
        def fetch_legacy_order_enrichment(self,_account,*,suborder_number):
            self.legacy_attempts+=1
            if self.legacy_attempts==1:
                raise RuntimeError("synthetic temporary failure")
            return {"origin_order_number":"retry-order","suborders":{
                "retry-sub":{"status_raw":8,"status_source":"legacy_v1","status_category":"needs_action",
                    "status_name":"ready_to_ship","status_label":"ready_to_ship",
                    "status_description":"ready","dispatch_date":"2026-01-03"}}}
    reader=_RetryReader()
    service=_service(reader,repo)
    context=SimpleNamespace(actor="admin")

    with pytest.raises(Exception):
        service.sync_account(context,"paris-demo")
    assert repo.state["status"]=="failed"
    assert repo.state["next_offset"]==0
    assert repo.state.get("last_success_at") is None
    assert not repo.rows

    assert service.sync_account(context,"paris-demo")["status"]=="complete"
    assert repo.rows[("retry-order","retry-sub")]["status_category"]=="needs_action"


def test_changed_count_restarts_window_at_zero_and_can_complete():
    repo=_Repo()
    reader=_Reader([
        _page([_row("o1","s1")],2),
        _page([_row("o2","s2")],3),
        _page([_row("o1","s1"),_row("o2","s2")],3),
        _page([_row("o3","s3")],3),
    ])
    service=_service(reader,repo)
    context=SimpleNamespace(actor="admin")
    assert service.sync_account(context,"paris-demo",max_pages=1)["next_offset"]==1
    with pytest.raises(Exception):
        service.sync_account(context,"paris-demo",max_pages=1)
    assert repo.state["status"]=="failed"
    assert repo.state["next_offset"]==0
    assert repo.state["window_total"] is None
    assert repo.state["window_end"] is None
    result=service.sync_account(context,"paris-demo",max_pages=2)
    assert result["status"]=="complete"
    assert [call[0] for call in reader.calls]==[0,1,0,2]


def test_sync_rejects_missing_count_without_claiming_completion():
    repo = _Repo()
    reader = _Reader([{"items":[],"paging":{"offset":0}}])
    service = _service(reader,repo)
    with pytest.raises(Exception):
        service.sync_account(SimpleNamespace(actor="admin"),"paris-demo")
    assert repo.state["status"] == "failed"
    assert repo.state.get("last_success_at") is None


def test_full_refresh_rereads_old_rows_without_resetting_incremental_default():
    repo=_Repo();repo.state={'status':'complete','last_success_at':'2026-01-01T00:00:00Z','watermark':'2026-01-01T12:00:00Z'}
    reader=_Reader([_page([_row()],1)])
    service=_service(reader,repo)
    result=service.sync_account(SimpleNamespace(actor='admin'),'paris-demo',full_refresh=True)
    assert result['status']=='complete'
    assert reader.calls[0][2] is None


def test_full_refresh_does_not_discard_unfinished_window():
    repo=_Repo();repo.state={'status':'running','last_success_at':'2026-01-01T00:00:00Z','window_end':'2026-01-02T00:00:00Z','next_offset':50,'updated_since':'2026-01-01T00:00:00Z','window_total':51}
    reader=_Reader([_page([_row()],51)])
    service=_service(reader,repo)
    service.sync_account(SimpleNamespace(actor='admin'),'paris-demo',full_refresh=True)
    assert reader.calls[0][0]==50 and reader.calls[0][2]=='2026-01-01T00:00:00Z'
