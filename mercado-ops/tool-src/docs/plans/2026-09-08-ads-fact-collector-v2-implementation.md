# Mercado Libre Product Ads Fact Collector V2 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Replace the current `mercado-ops ads snapshot` aggregate snapshot with a traceable schema v2 objective-fact collector.

**Architecture:** Keep the current CLI boundary, split HTTP acquisition from pure fact mapping, then assemble one immutable JSON fact bundle per invocation. Use only current Product Ads v2 Ad Group flow, preserve raw API values, and make every fact traceable to a request audit and raw response hash.

**Tech Stack:** Python 3.10+, stdlib `argparse`/`urllib`/`dataclasses`/`hashlib`/`zoneinfo`, pytest/unittest, sanitized JSON fixtures.

---

### Task 1: API v2 acquisition and request audit

**Files:**
- Modify: `mercado-ops/tool-src/src/mercado_ops/meli/ads_api.py`
- Modify: `mercado-ops/tool-src/tests/test_ads_api.py`
- Add or modify: `mercado-ops/tool-src/tests/fixtures/ads/*.json`

1. Add failing tests for Campaign DAILY, single-day Campaign Ad Group metrics, single-day Ad Group Ads, complete pagination, structured empty results, and 90-day closed-window splitting.
2. Add failing tests that every request audit contains request ID/timestamps/API version/sanitized query/pagination/result count/empty flag/raw hash and never contains authorization material.
3. Implement the minimal API methods and immutable audit/raw-response records. Preserve discovery v1 and all Product Ads v2 paths.
4. Run `cd mercado-ops/tool-src && PYTHONPATH=src python3 -m pytest -q tests/test_ads_api.py` and require exit 0.
5. Commit only the allowlisted adapter/tests/fixtures.

### Task 2: Pure schema v2 fact mapping

**Files:**
- Create: `mercado-ops/tool-src/src/mercado_ops/core/ads_facts.py`
- Create: `mercado-ops/tool-src/tests/test_ads_facts.py`

1. Add failing tests for each state and daily metric observation type, exact request linkage, raw value preservation, `_api_raw` share fields, and site/UTC timestamps.
2. Add negative tests for missing IDs/date, duplicate identities and empty results; verify no synthetic zero rows or analytical fields are emitted.
3. Implement pure mapping functions with no filesystem/network/time reads and stable collector integrity errors.
4. Run `cd mercado-ops/tool-src && PYTHONPATH=src python3 -m pytest -q tests/test_ads_facts.py` and require exit 0.
5. Commit only the new mapper and its tests.

### Task 3: Replace snapshot orchestration with schema v2

**Dependencies:** Tasks 1 and 2 merged.

**Files:**
- Rewrite: `mercado-ops/tool-src/src/mercado_ops/core/ads_snapshot.py`
- Rewrite: `mercado-ops/tool-src/tests/test_ads_snapshot.py`
- Add or modify: `mercado-ops/tool-src/tests/fixtures/ads/*.json`

1. Add failing end-to-end fake-client tests for the eight acceptance cases in the approved design.
2. Implement advertiser discovery, site timezone handling, default three completed days, 90-day windows, current-state requests and per-day metric requests.
3. Ensure historical Ad Group facts take campaign ID from the Campaign metrics request context, never current membership.
4. Return only schema v2 sections and uppercase status values; remove all aggregate/nested v1 output.
5. Run snapshot and API/fact suites; require exit 0 and no network.

### Task 4: CLI cutover and operator documentation

**Dependencies:** Task 3 merged.

**Files:**
- Modify: `mercado-ops/tool-src/src/mercado_ops/cli/main.py`
- Modify: `mercado-ops/tool-src/tests/test_ads_cli.py`
- Modify: `mercado-ops/tool-src/README.md`

1. Update failing CLI tests for `SUCCESS=0`, `FAILED=1`, `PARTIAL_SUCCESS=2`, single JSON stdout, redacted failures and unchanged date arguments.
2. Wire the schema v2 orchestrator without adding compatibility flags or legacy output.
3. Update README with the fact-only contract, default three-day backfill, 90-day windowing and explicit statement that analytics are out of scope.
4. Run `cd mercado-ops/tool-src && PYTHONPATH=src python3 -m pytest -q tests/test_ads_api.py tests/test_ads_facts.py tests/test_ads_snapshot.py tests/test_ads_cli.py`.

### Task 5: Strict integration acceptance

1. Inspect the complete diff and verify no paths outside `mercado-ops/tool-src` changed.
2. Run the focused Ads suite offline and the existing API response test.
3. Run the Mercado Ops offline suite excluding documented real-token integration tests.
4. Validate CLI help and one fixture-backed JSON invocation; assert schema 2, no `metrics_summary`, no analytical fields, complete trace links and zero credential strings.
5. Record any official API response-shape uncertainty as an explicit live-read follow-up; do not execute production writes.

