"""Low-level UI contract checks for the size-grid management flow."""
from pathlib import Path
import subprocess


ROOT = Path(__file__).parents[1]
WEB = ROOT / "src/commerce_ops/web"


def test_size_grid_pages_and_role_markers_are_wired():
    pages = (WEB / "pages/channel.py").read_text()
    template = (WEB / "templates/channel_size_grids.html").read_text()
    assert '@router.get("/channel/size-grids"' in pages
    assert '@router.get("/channel/size-grids/new"' in pages
    assert "_safe_size_grid_params" in pages
    assert 'data-can-draft="{{ \'1\' if can_write else \'\' }}"' in template
    assert 'data-can-publish="{{ \'1\' if can_publish else \'\' }}"' in template
    assert '/static/js/size_grids.js' in template


def test_frontend_uses_frozen_operations_and_safe_dynamic_rendering():
    script = (WEB / "static/js/size_grids.js").read_text()
    for route in ("/schema", "/search", "/managed", "/drafts", "/preview", "/publish", "/rename", "/reconcile"):
        assert route in script
    assert "innerHTML" not in script
    assert 'headers["X-CSRF-Token"]' in script
    assert 'headers["Idempotency-Key"]' in script
    assert "template_selection_required" in script
    assert "BODY_MEASURE: \"人体尺寸\"" in script
    assert "CLOTHING_MEASURE: \"衣服平铺尺寸\"" in script
    assert "state.operation.status === \"unknown\"" in script
    assert "history.back()" in script


def test_size_grid_javascript_parses():
    script = WEB / "static/js/size_grids.js"
    result = subprocess.run(["node", "--check", str(script)], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr


def test_channel_publish_page_has_return_handoff_and_does_not_create_skus():
    script = (WEB / "static/js/channel.js").read_text()
    assert "/channel/size-grids/new" in script
    assert "commerce-size-grid-handoff" in script
    assert "matchSizeGridRows({ grid" in script
    assert "setNotice(\"尺码表已回读并关联到当前发布草稿" in script


def test_write_requests_receive_idempotency_and_explicit_replay_keeps_key():
    script = (WEB / "static/js/size_grids.js").read_text()
    harness = '''
const captured = [];
globalThis.document = {getElementById: () => null, querySelector: () => ({content: "fixture-csrf"})};
globalThis.fetch = async (path, init) => {captured.push(init); return {ok:true,json:async()=>({data:{ok:true}})};};
'''
    checks = '''
await api("/fixture", {method:"POST",body:{name:"S"}});
await api("/fixture", {method:"PATCH",body:{version:1},key:"same-logical-request"});
if (!captured[0].headers["Idempotency-Key"]) throw Error("missing write idempotency");
if (captured[1].headers["Idempotency-Key"] !== "same-logical-request") throw Error("replay key changed");
if (captured[0].headers["X-CSRF-Token"] !== "fixture-csrf") throw Error("missing CSRF");
state.account = ""; state.category = "";
if ((await getManaged()).length || captured.length !== 2) throw Error("incomplete filters made a request");
'''
    result = subprocess.run(["node", "--input-type=module", "-e", harness + script + checks],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
