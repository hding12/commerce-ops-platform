# Phase 2 — Environment Gate: inventory, price, order-ack

> **For Hermes:** Execute each task sequentially. Every file path is relative to
> `/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/`.

**Goal:** Extend the production confirmation gate (`--confirm-live-write`) from
submit-feed (Phase 1) to three remaining write commands: `inventory update`,
`price update`, `orders acknowledge`.

**Architecture:** The shared `environment_gate.py` utility from Phase 1 is
already proven. Each write command gets the same gate pattern at the top of the
core function, plus a `--confirm-live-write` flag on the CLI. Tests follow the
same pattern as `test_feed_submit.py` — 2 new tests per module.

**Scope discipline — NOT in scope:**
- `inventory verify` and `price verify` are read-only probes; they do NOT get
  the gate (no production write risk).
- `orders pull` reads data only; no gate needed.

**Pre-verified contracts:**
- `environment_gate.require_confirm_live_write(env, confirm)` — Phase 1 code,
  no further changes needed.
- `environment_gate.sandbox_warning(env)` — returns `str | None`, same as Phase 1.
- All 3 core functions already accept `environment: str | None = None`.
- All 3 CLI commands already accept `--environment` via `@click.option`.

---

### Task 1: inventory_sync — gate + CLI

**Objective:** Add production gate to `sync_inventory()` and `inventory update` CLI.

**Files:**
- Modify: `src/walmart_ops/core/inventory_sync.py`
- Modify: `src/walmart_ops/cli/main.py` (lines 335-357)
- Modify: `tests/test_inventory_sync.py`

**Step 1: Modify `inventory_sync.py` — import gate**

Add after existing imports (line 6):

```python
from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
```

**Step 2: Modify `inventory_sync.py` — add param + gate**

Change function signature (line 19-25):

```python
def sync_inventory(
    sku: str,
    quantity: int,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
```

At the top of the function body (after `evidence` dict init, before step 1):

```python
    # 0. Production gate
    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)
```

**Step 3: Modify `main.py` — add CLI option**

In `inventory_update` (lines 335-341), add `@click.option`:

```python
@inventory.command(name="update")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--sku", required=True, help="SKU to update.")
@click.option("--quantity", type=int, required=True, help="New inventory quantity.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def inventory_update(ctx: click.Context, store_key: str, sku: str, quantity: int, environment: str | None, confirm_live_write: bool) -> None:
```

Change the function call (line 348):

```python
evidence = sync_inventory(sku, quantity, store_key, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
```

**Step 4: Modify test setUp — add production secrets**

In `tests/test_inventory_sync.py`, after the sandbox secrets block (after line 28),
add production secrets:

```python
        (secrets_dir / "walmart-app.production.json").write_text(
            json.dumps({
                "client_id": "cid", "client_secret": "csecret",
                "market": "cl", "environment": "production",
            }),
        )
```

**Step 5: Add import**

```python
from walmart_ops.core.environment_gate import EnvironmentGateError
```

**Step 6: Add 2 new tests** (after existing tests, before `if __name__`):

```python
    # ── Production gate tests ──────────────────────────────────────────

    def test_inventory_production_without_confirm_raises(self) -> None:
        """Production without confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            sync_inventory(self.sku, 10, self.store_key, "production", str(self.temp_dir))
        self.assertIn("--confirm-live-write", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_inventory_production_with_confirm_success(self, mock_token) -> None:
        """Production with confirm passes gate and reaches API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.inventory.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.inventory.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku, "quantity": {"amount": 10}}
            mock_put.return_value = {"sku": self.sku, "status": "OK"}

            evidence = sync_inventory(self.sku, 10, self.store_key, "production", str(self.temp_dir), confirm_live_write=True)

        self.assertEqual(evidence["status"], "updated")
        mock_put.assert_called_once()  # verify API was actually reached
```

**Step 7: Verify**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m pytest tests/test_inventory_sync.py -v
```

Expected: 6 passed (4 original + 2 new)

---

### Task 2: price_sync — gate + CLI

**Objective:** Add production gate to `sync_price()` and `price update` CLI.

**Files:**
- Modify: `src/walmart_ops/core/price_sync.py`
- Modify: `src/walmart_ops/cli/main.py` (lines 367-390)
- Modify: `tests/test_price_sync.py`

**Step 1: Modify `price_sync.py` — import gate**

After existing imports:

```python
from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
```

**Step 2: Modify `price_sync.py` — add param + gate**

Change signature (line 49-56):

```python
def sync_price(
    sku: str,
    amount: float,
    store_key: str,
    currency: str = "CLP",
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
```

At function top (after evidence dict init, before step 1):

```python
    # 0. Production gate
    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)
```

**Step 3: Modify `main.py` — add CLI option**

In `price_update` (lines 367-374):

```python
@price.command(name="update")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--sku", required=True, help="SKU to update.")
@click.option("--amount", type=float, required=True, help="New price amount.")
@click.option("--currency", default="CLP", help="Currency code (default: CLP).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def price_update(ctx: click.Context, store_key: str, sku: str, amount: float, currency: str, environment: str | None, confirm_live_write: bool) -> None:
```

Change the function call (line 381):

```python
evidence = sync_price(sku, amount, store_key, currency, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
```

**Step 4: Modify test setUp — add production secrets**

Same pattern as Task 1.

**Step 5: Add import**

```python
from walmart_ops.core.environment_gate import EnvironmentGateError
```

**Step 6: Add 2 new tests** (same pattern as Task 1, adapted for `sync_price`):

```python
    # ── Production gate tests ──────────────────────────────────────────

    def test_price_production_without_confirm_raises(self) -> None:
        """Production without confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            sync_price(self.sku, 7500.0, self.store_key, "CLP", "production", str(self.temp_dir))
        self.assertIn("--confirm-live-write", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_price_production_with_confirm_success(self, mock_token) -> None:
        """Production with confirm passes gate and reaches API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.items.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.price.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku, "price": {"amount": 7500.0}}
            mock_put.return_value = {
                "errorCount": 0, "errors": [],
                "responsePayload": [{"sku": self.sku, "status": "SUCCESS"}],
            }

            evidence = sync_price(self.sku, 7500.0, self.store_key, "CLP", "production", str(self.temp_dir), confirm_live_write=True)

        self.assertEqual(evidence["status"], "updated")
        mock_put.assert_called_once()
```

**Step 7: Verify**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m pytest tests/test_price_sync.py -v
```

Expected: 6 passed (4 original + 2 new)

---

### Task 3: order_ack — gate + CLI

**Objective:** Add production gate to `acknowledge()` and `orders acknowledge` CLI.

**Files:**
- Modify: `src/walmart_ops/core/order_ack.py`
- Modify: `src/walmart_ops/cli/main.py` (lines 580-600)
- Modify: `tests/test_order_ack.py`

**Step 1: Modify `order_ack.py` — import gate**

After existing imports:

```python
from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
```

**Step 2: Modify `order_ack.py` — add param + gate**

Change signature (line 15-20):

```python
def acknowledge(
    purchase_order_id: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
```

At function top (after evidence dict init, before step 1):

```python
    # 0. Production gate
    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)
```

**Step 3: Modify `main.py` — add CLI option**

In `orders_acknowledge` (lines 580-585):

```python
@orders.command(name="acknowledge")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--purchase-order-id", required=True, help="Purchase order ID to acknowledge.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def orders_acknowledge(ctx: click.Context, store_key: str, purchase_order_id: str, environment: str | None, confirm_live_write: bool) -> None:
```

Change the function call (line 591):

```python
evidence = order_ack(purchase_order_id, store_key, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
```

**Step 4: Modify test setUp — add production secrets**

Same pattern as Task 1.

**Step 5: Add import**

```python
from walmart_ops.core.environment_gate import EnvironmentGateError
```

**Step 6: Add 2 new tests** (same pattern, adapted for `acknowledge`):

```python
    # ── Production gate tests ──────────────────────────────────────────

    def test_ack_production_without_confirm_raises(self) -> None:
        """Production without confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            acknowledge(self.po_id, self.store_key, "production", str(self.temp_dir))
        self.assertIn("--confirm-live-write", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_ack_production_with_confirm_success(self, mock_token) -> None:
        """Production with confirm passes gate and reaches API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.post") as mock_post:
            mock_post.return_value = {"purchaseOrderId": self.po_id, "status": "Acknowledged"}

            evidence = acknowledge(self.po_id, self.store_key, "production", str(self.temp_dir), confirm_live_write=True)

        self.assertEqual(evidence["status"], "acknowledged")
        mock_post.assert_called_once()
```

**Step 7: Verify**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m pytest tests/test_order_ack.py -v
```

Expected: 6 passed (4 original + 2 new)

---

### Task 4: Full regression

**Objective:** Ensure all existing tests still pass.

**Step 1: Full test run**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m pytest tests/ -v 2>&1
```

Expected: All tests pass. The 2 pre-existing failures in `test_spec_get_cli.py`
are unrelated and should remain at the same count.

**Step 2: CLI help verification**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m walmart_ops.cli.main inventory update --help
```

Expected: Output includes `--confirm-live-write`

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m walmart_ops.cli.main price update --help
```

Expected: Output includes `--confirm-live-write`

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && python -m walmart_ops.cli.main orders acknowledge --help
```

Expected: Output includes `--confirm-live-write`

**Step 3: Production rejection verification (all three commands)**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && \
  python -m walmart_ops.cli.main inventory update --store-key test --sku x --quantity 1 --environment production 2>&1; echo "EXIT=$?" && \
  python -m walmart_ops.cli.main price update --store-key test --sku x --amount 1000 --environment production 2>&1; echo "EXIT=$?" && \
  python -m walmart_ops.cli.main orders acknowledge --store-key test --purchase-order-id x --environment production 2>&1; echo "EXIT=$?"
```

Expected: Each prints `ERROR: Production write requires --confirm-live-write.` and exits with code 2.

**Step 4: Production pass verification (all three commands)**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src && \
  python -m walmart_ops.cli.main inventory update --store-key test --sku x --quantity 1 --environment production --confirm-live-write 2>&1; echo "EXIT=$?" && \
  python -m walmart_ops.cli.main price update --store-key test --sku x --amount 1000 --environment production --confirm-live-write 2>&1; echo "EXIT=$?" && \
  python -m walmart_ops.cli.main orders acknowledge --store-key test --purchase-order-id x --environment production --confirm-live-write 2>&1; echo "EXIT=$?"
```

Expected: None fail with the gate error. They may fail later with missing secrets / API errors (non-existent test store), but gate does NOT block.

---

## Summary of all changes

| File | Operation | Change |
|------|-----------|--------|
| `src/walmart_ops/core/inventory_sync.py` | Modify | +import, +param, +gate at function top |
| `src/walmart_ops/core/price_sync.py` | Modify | +import, +param, +gate at function top |
| `src/walmart_ops/core/order_ack.py` | Modify | +import, +param, +gate at function top |
| `src/walmart_ops/cli/main.py` | Modify | 3 commands: +option, +param, +kwarg in call |
| `tests/test_inventory_sync.py` | Modify | +production secrets, +import, +2 tests |
| `tests/test_price_sync.py` | Modify | +production secrets, +import, +2 tests |
| `tests/test_order_ack.py` | Modify | +production secrets, +import, +2 tests |
