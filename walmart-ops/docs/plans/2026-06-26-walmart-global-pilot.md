# Walmart Global Pilot Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add a minimal, isolated Global API production pilot for `shawl-acrylic-black-001` that submits and monitors a Walmart item feed without altering the legacy Chile submission path.

**Architecture:** Build a parallel Global pilot path rather than refactoring the legacy feed path. Reuse the existing raw-contract item builder, add a Global-specific header builder and feed submission wrapper, and persist all evidence to an isolated pilot state namespace so live results can be compared directly with the historical failed feed states.

**Tech Stack:** Python 3.12, Click CLI, urllib3 transport wrapper, unittest/pytest, Walmart Marketplace APIs

---

### Task 1: Add Global pilot paths and header contract

**Files:**
- Modify: `walmart-ops/tool-src/src/walmart_ops/runtime/paths.py`
- Modify: `walmart-ops/tool-src/src/walmart_ops/walmart/auth.py`
- Test: `walmart-ops/tool-src/tests/test_paths.py`
- Test: `walmart-ops/tool-src/tests/test_auth.py`

**Step 1: Write the failing path tests**

Add assertions for a new pilot state directory helper:

```python
from walmart_ops.runtime.paths import feeds_global_pilot_dir

def test_feeds_global_pilot_dir_env_scoped(self) -> None:
    path = feeds_global_pilot_dir(self.store_key, environment="production", workspace_dir=str(self.temp_dir))
    self.assertIn("state/walmart-test-001/feeds-global-pilot/production", str(path))
```

**Step 2: Run test to verify it fails**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src
python -m pytest tests/test_paths.py -q
```

Expected: FAIL with missing `feeds_global_pilot_dir`

**Step 3: Write the minimal path implementation**

Add:

```python
def feeds_global_pilot_dir(store_key: str, environment: str | None = None, workspace_dir: str | None = None) -> Path:
    base = store_state_dir(store_key, workspace_dir) / "feeds-global-pilot"
    if environment:
        return base / environment
    return base
```

**Step 4: Re-run path tests**

Run:

```bash
python -m pytest tests/test_paths.py -q
```

Expected: PASS

**Step 5: Write the failing auth/header tests**

Add tests for a Global header builder:

```python
from walmart_ops.walmart.auth import build_global_marketplace_api_headers

def test_build_global_marketplace_api_headers_includes_global_version(self) -> None:
    with patch("walmart_ops.walmart.auth.get_token") as mock_token:
        mock_token.return_value = {
            "access_token": "tok",
            "expires_at": 9999999999,
            "store_key": self.store_key,
        }
        headers = build_global_marketplace_api_headers(self.store_key, "sandbox", str(self.temp_dir))
        assert headers["WM_GLOBAL_VERSION"] == "3.1"
```

**Step 6: Run auth tests to verify failure**

Run:

```bash
python -m pytest tests/test_auth.py -q
```

Expected: FAIL with missing `build_global_marketplace_api_headers`

**Step 7: Write the minimal auth implementation**

Add a new builder that extends the current business header contract:

```python
def build_global_marketplace_api_headers(...) -> dict[str, str]:
    headers = build_marketplace_api_headers(...)
    headers["WM_GLOBAL_VERSION"] = "3.1"
    return headers
```

Do not mutate `build_marketplace_api_headers()`.

**Step 8: Re-run auth tests**

Run:

```bash
python -m pytest tests/test_auth.py -q
```

Expected: PASS

**Step 9: Commit**

If this project is in a git worktree, run:

```bash
git add tool-src/src/walmart_ops/runtime/paths.py tool-src/src/walmart_ops/walmart/auth.py tool-src/tests/test_paths.py tool-src/tests/test_auth.py
git commit -m "feat: add walmart global pilot paths and headers"
```

If git metadata is unavailable, skip commit and continue.


### Task 2: Add Global pilot submit function and isolated pilot state storage

**Files:**
- Create: `walmart-ops/tool-src/src/walmart_ops/core/feed_submit_global_pilot.py`
- Create: `walmart-ops/tool-src/src/walmart_ops/runtime/feed_state_store_global_pilot.py`
- Modify: `walmart-ops/tool-src/src/walmart_ops/walmart/feeds.py`
- Test: `walmart-ops/tool-src/tests/test_global_pilot_submit.py`

**Step 1: Write the failing pilot state store tests**

Add tests for a dedicated pilot state store:

```python
store = GlobalPilotFeedStateStore("store-1", "production", str(self.temp_dir))
store.write("shawl-acrylic-black-001", {"submission_mode": "global_pilot"})
assert store.exists("shawl-acrylic-black-001")
```

**Step 2: Run the new test file to verify failure**

Run:

```bash
python -m pytest tests/test_global_pilot_submit.py -q
```

Expected: FAIL with missing store/module

**Step 3: Write the isolated pilot state store**

Implement a store parallel to `FeedStateStore`:

```python
class GlobalPilotFeedStateStore:
    def _feed_path(self, product_key: str) -> Path:
        return feeds_global_pilot_dir(...)/f"{product_key}.json"
```

Include `exists`, `read`, `write`, and `new_submission`.

**Step 4: Add the failing pilot submit tests**

Add tests that verify:

- command-level function refuses non-production
- function refuses any product other than `shawl-acrylic-black-001`
- function refuses missing `walmart_raw_contract`
- successful submit uses `http_post_multipart`
- request file has `.json` filename and `application/json`
- success writes only pilot state, not legacy feed state

Example:

```python
@patch("walmart_ops.walmart.auth.get_token")
@patch("walmart_ops.walmart.feeds.http_post_multipart")
def test_submit_global_pilot_success(...):
    state = submit_item_feed_global_pilot(...)
    assert state["submission_mode"] == "global_pilot"
    assert "feed_json_snippet" in state
```

**Step 5: Run the pilot submit tests to verify failure**

Run:

```bash
python -m pytest tests/test_global_pilot_submit.py -q
```

Expected: FAIL with missing `submit_item_feed_global_pilot`

**Step 6: Write the minimal submit implementation**

In `feeds.py`, add a Global-specific submit wrapper:

```python
def submit_feed_global_json_file(...):
    headers = build_global_marketplace_api_headers(...)
    fields = {
        "file": (f"{feed_type}.json", json_bytes, "application/json"),
    }
    return http_post_multipart(...)
```

In `feed_submit_global_pilot.py`:

- enforce `environment == "production"`
- enforce `confirm_live_write == True`
- enforce `product_key == "shawl-acrylic-black-001"`
- load the existing listing draft
- call `build_feed_payload(...)`
- require `transport_format == "json"` and `walmart_raw_contract` semantics
- wrap item array in:

```python
{
    "MPItemFeedHeader": build_feed_header_values(),
    "MPItem": items,
}
```

- submit via `submit_feed_global_json_file(...)`
- persist state via `GlobalPilotFeedStateStore`

**Step 7: Re-run the pilot submit tests**

Run:

```bash
python -m pytest tests/test_global_pilot_submit.py -q
```

Expected: PASS

**Step 8: Commit**

If git metadata exists:

```bash
git add tool-src/src/walmart_ops/core/feed_submit_global_pilot.py tool-src/src/walmart_ops/runtime/feed_state_store_global_pilot.py tool-src/src/walmart_ops/walmart/feeds.py tool-src/tests/test_global_pilot_submit.py
git commit -m "feat: add walmart global pilot submit path"
```


### Task 3: Add Global pilot monitor path and CLI wiring

**Files:**
- Create: `walmart-ops/tool-src/src/walmart_ops/core/feed_monitor_global_pilot.py`
- Modify: `walmart-ops/tool-src/src/walmart_ops/cli/main.py`
- Test: `walmart-ops/tool-src/tests/test_global_pilot_monitor.py`
- Test: `walmart-ops/tool-src/tests/test_cli_global_pilot.py`

**Step 1: Write the failing pilot monitor tests**

Add tests that verify:

- missing pilot state raises
- monitor reads only pilot state namespace
- status response is persisted to pilot state
- best-effort error summary is persisted without touching legacy feed state

Example:

```python
state = monitor_feed_global_pilot("shawl-acrylic-black-001", "store-1", "production", ...)
assert state["latest_status_response"]["payload"]["results"]["feed"][0]["feedStatus"] == "INPROGRESS"
```

**Step 2: Run monitor tests to verify failure**

Run:

```bash
python -m pytest tests/test_global_pilot_monitor.py -q
```

Expected: FAIL with missing monitor module/function

**Step 3: Write the minimal pilot monitor implementation**

Implement monitor behavior parallel to `feed_monitor.py`:

- load `GlobalPilotFeedStateStore`
- query feed status by `feed_id`
- persist `latest_status_response`
- append `status_checks`
- call error summary as best effort on terminal states
- compute a simple `final_diagnostic_outcome`:

```python
if items_received > 0:
    outcome = "item_ingestion_started"
elif status == "ERROR":
    outcome = "terminal_error_before_item_ingestion"
else:
    outcome = "in_progress"
```

**Step 4: Add the failing CLI tests**

Add tests for:

- `publish submit-feed-global-pilot --help`
- refusal without `--environment production`
- refusal without `--confirm-live-write`
- success path calls `submit_item_feed_global_pilot`
- `publish monitor-feed-global-pilot` calls the monitor function

**Step 5: Run CLI tests to verify failure**

Run:

```bash
python -m pytest tests/test_cli_global_pilot.py -q
```

Expected: FAIL with missing CLI commands

**Step 6: Wire the CLI**

Add:

```python
@publish.command(name="submit-feed-global-pilot")
...

@publish.command(name="monitor-feed-global-pilot")
...
```

Handlers should call the new pilot submit/monitor functions and print JSON state.

**Step 7: Re-run monitor and CLI tests**

Run:

```bash
python -m pytest tests/test_global_pilot_monitor.py tests/test_cli_global_pilot.py -q
```

Expected: PASS

**Step 8: Commit**

If git metadata exists:

```bash
git add tool-src/src/walmart_ops/core/feed_monitor_global_pilot.py tool-src/src/walmart_ops/cli/main.py tool-src/tests/test_global_pilot_monitor.py tool-src/tests/test_cli_global_pilot.py
git commit -m "feat: add walmart global pilot monitor and cli"
```


### Task 4: Verify locally and run the single live production pilot

**Files:**
- Modify: `walmart-ops/design/references/09-progress-snapshot.md`
- Modify: `walmart-ops/design/references/08-operations-runbook.md`
- Output evidence: `walmart-ops/workspace/state/longsee/feeds-global-pilot/production/shawl-acrylic-black-001.json`

**Step 1: Run targeted regression**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src
python -m pytest tests/test_auth.py tests/test_paths.py tests/test_global_pilot_submit.py tests/test_global_pilot_monitor.py tests/test_cli_global_pilot.py -q
```

Expected: all PASS

**Step 2: Run broader regression**

Run:

```bash
python -m pytest tests/test_feed_submit.py tests/test_feed_monitor.py tests/test_http_transport.py -q
```

Expected: PASS with no regressions in legacy feed paths

**Step 3: Run full test suite if time permits**

Run:

```bash
python -m pytest tests/ -q
```

Expected: existing known failures only, no new regressions

**Step 4: Execute the live production pilot submit**

Run:

```bash
python -m walmart_ops.cli.main publish submit-feed-global-pilot \
  --store-key longsee \
  --product-key shawl-acrylic-black-001 \
  --environment production \
  --confirm-live-write
```

Expected:

- command does not fail local gate
- returns a real `feedId`
- writes isolated pilot state

**Step 5: Execute the live pilot monitor**

Run:

```bash
python -m walmart_ops.cli.main publish monitor-feed-global-pilot \
  --store-key longsee \
  --product-key shawl-acrylic-black-001 \
  --environment production
```

Expected:

- status is persisted into `feeds-global-pilot`
- if Walmart begins item ingestion, `itemsReceived > 0`
- if not, preserve the full raw response for diagnosis

**Step 6: Document the result**

Update progress docs with one of:

- `Global pilot reached item ingestion`
- `Global pilot still failed before item ingestion`

Include exact observed fields:

- `feedId`
- `feedStatus`
- `itemsReceived`
- `itemDataErrorCount`
- `markets`
- whether `error summary` was empty or non-empty

**Step 7: Commit**

If git metadata exists:

```bash
git add design/references/09-progress-snapshot.md design/references/08-operations-runbook.md workspace/state/longsee/feeds-global-pilot/production/shawl-acrylic-black-001.json
git commit -m "feat: run walmart global pilot for shawl"
```
