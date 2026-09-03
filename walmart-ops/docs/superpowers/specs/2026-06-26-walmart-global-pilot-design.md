# Walmart Global Pilot Design

Date: 2026-06-26

## Scope

This spec defines a minimal, isolated Global API pilot for Walmart item submission.

The pilot is intentionally narrow:

- One command path only: `submit + monitor`
- One environment only: `production`
- One product only for the first live run: `shawl-acrylic-black-001`
- No taxonomy/spec migration in this change
- No inventory/price/orders changes in this change
- No replacement of the legacy Chile submission path in this change

## Problem Statement

Historical Walmart submissions in `walmart-ops` were accepted at the transport layer and returned real `feedId` values, but later converged to:

- `feedStatus = ERROR`
- `itemsReceived = 0`
- empty item/error summaries

The strongest current explanation is not a single malformed product payload, but a contract mismatch between the current implementation and Walmart's Global APIs migration requirements.

What the current implementation still does:

- uses Chile-specific vendored item schemas
- treats XML as a first-class submit path
- posts raw JSON bodies directly to `/v3/feeds?feedType=...`
- omits the Global API version header in business requests
- assumes Chile taxonomy/spec live endpoints should exist

What the current Walmart guidance indicates:

- Chile is moving to Global APIs
- the contract is unified across CA/MX/CL/US
- item setup is JSON-based
- `Bulk Item Setup` uses a feed file submission model
- `Taxonomy` and `Get Spec` are not the live path for non-US markets

## Goals

1. Prove or falsify the hypothesis that prior failures were caused by staying on the legacy Chile feed contract.
2. Add one production-safe Global pilot path without disturbing existing operations commands.
3. Produce a stronger diagnostic outcome than the current legacy chain:
   - success: `itemsReceived > 0`, or
   - failure with richer contract-level evidence than the current empty feed error summary.
4. Preserve all historical feed evidence and avoid overwriting prior state.

## Non-Goals

- Completing the full Walmart Global migration
- Reworking category/spec resolution
- Supporting arbitrary products in v1 of the pilot
- Migrating inventory/price/orders to Global semantics
- Deleting or auto-rewriting any legacy feed state

## Current Baseline

The best historical pilot product is `shawl-acrylic-black-001` because it already has:

- a production listing draft
- `walmart_raw_contract`
- GTIN populated
- image URLs and warranty data
- readiness gates already satisfied
- one previous production JSON pilot attempt

This product is the correct baseline for the first live Global test because it minimizes payload-side uncertainty and isolates the submission contract.

## Recommended Approach

Add a parallel command and transport path:

- new CLI command: `publish submit-feed-global-pilot`
- new monitor command: `publish monitor-feed-global-pilot`
- new isolated state storage namespace for pilot runs
- new Global-specific request/header builder and feed submit function

This is a bypass path, not a refactor-in-place.

Reasoning:

- avoids breaking existing operations flows
- keeps old and new evidence comparable
- reduces blast radius for production live write
- allows exact side-by-side diagnosis against historical `MP_ITEM_INTL` failures

## External Contract Assumptions

The pilot is based on the following assumptions from Walmart's current Global documentation:

1. Feed submission still uses Walmart feed endpoints rather than a brand-new item create endpoint.
2. Global business API requests require `WM_GLOBAL_VERSION: 3.1`.
3. Item setup should be submitted as a JSON feed file, not XML.
4. The request model is file-based, not the current `application/json` raw body path.
5. Monitoring should use the Global feed status contract for the submitted feed ID.

These assumptions are concrete enough to justify implementation of a minimal pilot. If a live request disproves one of them, that is still a useful diagnostic result.

## Proposed Architecture

### 1. New CLI Entry Points

Add explicit pilot-only commands:

- `publish submit-feed-global-pilot`
- `publish monitor-feed-global-pilot`

Command rules:

- require `--environment production`
- require `--confirm-live-write`
- require `--product-key`
- v1 hard-allow only `shawl-acrylic-black-001`

The command name must remain explicit. Do not overload `publish submit-feed`.

### 2. Global Header Contract

Add a Global-specific business header builder on top of the existing auth model.

Header set for pilot submit and monitor:

- `Authorization: Basic ...`
- `WM_SEC.ACCESS_TOKEN: ...`
- `WM_MARKET: cl`
- `WM_QOS.CORRELATION_ID: ...`
- `WM_SVC.NAME: Walmart Marketplace`
- `WM_CONSUMER.CHANNEL.TYPE: SWA` if still accepted for the CL account
- `WM_GLOBAL_VERSION: 3.1`
- `Accept: application/json`

Important:

- token acquisition remains unchanged
- legacy builder remains unchanged
- Global pilot must not silently reuse the legacy builder without the Global version header

### 3. Global Feed Body Contract

The pilot reuses the existing `walmart_raw_contract` item builder because the product-side content is already the cleanest available baseline.

However, transport changes are required:

- no XML serialization
- no multipart XML file upload
- no raw `application/json` body direct-to-endpoint path

Instead:

- build the same item object used by the raw-contract path
- wrap it in the required feed envelope
- serialize to JSON bytes
- submit as a feed file attachment according to the Global `Bulk Item Setup` contract

`feed_type` stays explicit in v1. This pilot does not guess a new logical feed type unless the official contract forces one.

### 4. Global Monitor Contract

Do not reuse the current monitor assumptions blindly.

Pilot monitor behavior:

- poll using the Global feed status endpoint for the returned `feedId`
- if the contract supports both `/v3/feeds/{feedId}` and query-param lookup, prefer the explicit feed ID path first
- persist the raw status response on every poll
- if an error-detail endpoint is still available, fetch it as best effort and persist it

### 5. Isolated State Storage

Do not overwrite:

- `workspace/state/<store>/feeds/production/<product>.json`

Instead write pilot state to a parallel namespace, for example:

- `workspace/state/<store>/feeds-global-pilot/production/<product>.json`

Stored fields must include:

- `submission_mode = "global_pilot"`
- `product_key`
- `feed_id`
- `submitted_at`
- `api_response`
- `request_contract`
- `feed_file_name`
- `feed_json_snippet`
- `status_checks`
- `latest_status_response`
- `latest_error_summary_response`
- `final_diagnostic_outcome`

This preserves historical evidence and makes comparison easy.

## Data Flow

1. CLI validates production gate.
2. CLI loads the existing listing draft.
3. Product key must be `shawl-acrylic-black-001`.
4. Draft must contain `walmart_raw_contract`; otherwise the command refuses.
5. Builder generates the raw item payload.
6. Submit layer converts that payload into a Global feed file submission.
7. Walmart returns `feedId`.
8. Pilot state is written to the isolated pilot namespace.
9. Monitor polls the returned `feedId`.
10. Each poll writes the full response back to pilot state.
11. Optional error-summary lookup runs as best effort and is also persisted.

## Success Criteria

The pilot is considered successful only if one of the following happens:

1. `itemsReceived > 0`
2. `itemsProcessing > 0`
3. Walmart returns item-level validation errors tied to the submitted content

The pilot is not considered successful if:

- only `feedId` is returned
- status is `ERROR`
- `itemsReceived = 0`
- error summary remains empty

That outcome still has value, but it proves only transport-level acceptance, not item-ingestion success.

## Failure Interpretation Matrix

### Case A: `itemsReceived > 0`

Interpretation:

- the prior legacy chain was very likely the primary blocker

Next action:

- expand the Global pilot to additional products

### Case B: `ERROR` with item-level validation details

Interpretation:

- the Global path is now correct enough to enter item parsing
- remaining work is product contract cleanup

Next action:

- fix payload fields based on returned validation details

### Case C: `ERROR` with `itemsReceived = 0` again

Interpretation:

- either the Global transport contract is still wrong
- or the account is not fully enabled for this market/pipeline

Next action:

- compare exact request contract against official docs
- if aligned, escalate to Seller Help with stronger evidence

## Testing Strategy

### Local Tests

Add unit coverage for:

- Global header builder includes `WM_GLOBAL_VERSION`
- pilot command refuses non-production
- pilot command refuses missing `--confirm-live-write`
- pilot command refuses drafts without `walmart_raw_contract`
- pilot state writes to isolated namespace
- Global submit function uses file-based JSON upload semantics
- Global monitor writes raw status responses without touching legacy state

### Live Test

Run one live production pilot only:

- product: `shawl-acrylic-black-001`

The first live run should stop after the initial submit + monitor cycle and produce a written diagnosis before expanding scope.

## Rollback Boundary

Rollback is trivial because the pilot is additive:

- remove the pilot CLI commands
- remove the Global pilot submit/monitor functions
- keep the diagnostic state files for audit

No legacy command behavior changes in this spec.

## Risks

1. The exact Global file-upload contract may differ slightly from the inferred implementation details.
2. The CL account may still have onboarding or market enablement issues even after contract alignment.
3. `WM_CONSUMER.CHANNEL.TYPE` may be accepted, ignored, or replaced in the Global flow.

These are acceptable risks for a pilot because the implementation is intentionally isolated and diagnostic-first.

## Implementation Notes

Prefer small, explicit additions over broad refactors:

- add new pilot functions instead of mutating legacy ones
- isolate state storage
- isolate headers
- isolate monitor behavior

Only after the pilot proves viable should we decide whether to fold Global behavior into the main submit path.
