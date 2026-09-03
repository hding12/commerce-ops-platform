# submit-feed Production Pilot Gate 实施方案

> **Goal:** submit-feed 命令对 `--environment production` 需要 `--confirm-live-write` 显式确认才能执行，防止误写入生产环境。
>
> **架构:** 共享 utility `environment_gate.py`，所有生产写入命令共用，避免 4 处独立实现。
>
> **涉及文件:** `cli/main.py`, `feed_submit.py`, `environment_gate.py`(新), `test_environment_gate.py`(新), `test_feed_submit.py`

---

## 0. 设计决策

### A: 共享 utility（选定）vs B: 每 command 独立校验

**选定 A** — 创建 `walmart_ops.core.environment_gate` 模块，4 条写入命令共用：
- `publish submit-feed` ← 本次
- `inventory update` ← Phase 2
- `price update` ← Phase 2
- `orders acknowledge` ← Phase 2

### 行为矩阵

| --environment | --confirm-live-write | 结果 |
|---|---|---|
| 未传 / sandbox | 未传 | 通过，输出 sandbox 警告 |
| 未传 / sandbox | 传了 | 通过，输出 sandbox 警告 |
| production | 未传 | **拒绝**，提示需要 --confirm-live-write |
| production | 传了 | 通过 |
| 其他值 | 任何 | **拒绝**，提示 only sandbox/production |

### 关键约束

- `confirm_live_write=True` 在 sandbox 下不拒绝（不 blocking sandbox smoke test）
- `environment` 值严格限制为 `["sandbox", "production"]` — 不留下模糊值
- gate 在 core 层 (feed_submit.py) 调用，而非 CLI 层 — 即使绕过 CLI 直接调 core 也被保护

---

## 任务分解

### Task 1: 创建 environment_gate 模块 + 测试

**Objective:** 创建共享的生产 gate utility 及其完整测试

**Files:**
- Create: `tool-src/src/walmart_ops/core/environment_gate.py`
- Create: `tool-src/tests/test_environment_gate.py`

**Step 1: 写测试文件**

```python
# tool-src/tests/test_environment_gate.py
from __future__ import annotations

import unittest

from walmart_ops.core.environment_gate import (
    EnvironmentGateError,
    require_confirm_live_write,
    sandbox_warning,
)


class RequireConfirmLiveWriteTest(unittest.TestCase):

    def test_sandbox_no_confirm_passes(self) -> None:
        # sandbox 不需要 confirm
        require_confirm_live_write("sandbox", confirm_live_write=False)

    def test_sandbox_with_confirm_passes(self) -> None:
        require_confirm_live_write("sandbox", confirm_live_write=True)

    def test_none_environment_passes(self) -> None:
        # None 等同于 sandbox
        require_confirm_live_write(None, confirm_live_write=False)

    def test_production_with_confirm_passes(self) -> None:
        require_confirm_live_write("production", confirm_live_write=True)

    def test_production_without_confirm_raises(self) -> None:
        with self.assertRaises(EnvironmentGateError) as ctx:
            require_confirm_live_write("production", confirm_live_write=False)
        self.assertIn("--confirm-live-write", str(ctx.exception))
        self.assertIn("production", str(ctx.exception))

    def test_invalid_environment_raises(self) -> None:
        with self.assertRaises(EnvironmentGateError) as ctx:
            require_confirm_live_write("prod", confirm_live_write=True)
        self.assertIn("prod", str(ctx.exception))
        self.assertIn("sandbox", str(ctx.exception))

    def test_empty_environment_raises(self) -> None:
        with self.assertRaises(EnvironmentGateError):
            require_confirm_live_write("", confirm_live_write=True)


class SandboxWarningTest(unittest.TestCase):

    def test_sandbox_returns_warning(self) -> None:
        msg = sandbox_warning("sandbox")
        self.assertIsNotNone(msg)
        self.assertIn("business persistence", msg)  # type: ignore[arg-type]

    def test_none_returns_warning(self) -> None:
        msg = sandbox_warning(None)
        self.assertIsNotNone(msg)

    def test_production_returns_none(self) -> None:
        msg = sandbox_warning("production")
        self.assertIsNone(msg)
```

**Step 2: 运行测试 — 预期 FAIL（模块不存在）**

```bash
cd tool-src
python -m pytest tests/test_environment_gate.py -v
```

**Step 3: 写实现**

```python
# tool-src/src/walmart_ops/core/environment_gate.py
from __future__ import annotations

VALID_ENVIRONMENTS = frozenset({"sandbox", "production"})


class EnvironmentGateError(Exception):
    """Raised when environment validation or production gate fails."""


def require_confirm_live_write(
    environment: str | None,
    confirm_live_write: bool = False,
) -> None:
    """Production gate guard.

    - ``environment`` must be ``"sandbox"`` or ``"production"`` (or ``None``
      which defaults to sandbox behavior).
    - If ``environment == "production"``, ``confirm_live_write`` must be ``True``.

    Raises:
        EnvironmentGateError: if validation fails.
    """
    env = environment or "sandbox"

    if env not in VALID_ENVIRONMENTS:
        raise EnvironmentGateError(
            f"Invalid environment '{environment}'. "
            f"Must be 'sandbox' or 'production'."
        )

    if env == "production" and not confirm_live_write:
        raise EnvironmentGateError(
            "Production write requires --confirm-live-write.\n"
            "  Add --confirm-live-write to confirm you understand this is a live production write."
        )


def sandbox_warning(environment: str | None) -> str | None:
    """Return sandbox no-persistence warning, or ``None`` for production.

    Callers should print this warning (if non-None) before executing a write.
    """
    if environment in (None, "sandbox"):
        return "⚠ business persistence not guaranteed — sandbox only"
    return None
```

**Step 4: 运行测试 — 预期 PASS**

```bash
cd tool-src
python -m pytest tests/test_environment_gate.py -v
```

**Step 5: Commit**

```bash
cd tool-src
git add src/walmart_ops/core/environment_gate.py tests/test_environment_gate.py
git commit -m "feat: add environment_gate shared utility for production write protection"
```

---

### Task 2: feed_submit 加 production gate

**Objective:** `submit_item_feed()` 入口处调用 `require_confirm_live_write()`，拒绝生产环境无确认写入

**Files:**
- Modify: `tool-src/src/walmart_ops/core/feed_submit.py`
- Modify: `tool-src/tests/test_feed_submit.py`

**Step 1: 写测试 — 生产环境无 confirm 拒绝**

在 `test_feed_submit.py` 的 `FeedSubmitTest` 类中追加：

```python
def test_production_without_confirm_raises(self) -> None:
    with self.assertRaises(FeedSubmitError) as ctx:
        submit_item_feed(
            "shawl-test", self.store_key, "production",
            str(self.temp_dir), confirm_live_write=False,
        )
    self.assertIn("--confirm-live-write", str(ctx.exception))
```

也追加 happy path 测试：

```python
def test_production_with_confirm_passes(self) -> None:
    """Production + --confirm-live-write should pass the gate."""
    ...

def test_production_without_confirm_before_api(self) -> None:
    """Gate must reject BEFORE any API call."""
    ...
```

可以沿用 mock_post/mock_token 来验证 production + confirm 能走到 API：

```python
@patch("walmart_ops.walmart.auth.get_token")
@patch("walmart_ops.walmart.feeds.req_lib.post")
def test_production_with_confirm_success(self, mock_post, mock_token) -> None:
    mock_token.return_value = {
        "access_token": "d", "token_type": "Bearer",
        "expires_at": 9999999999, "store_key": self.store_key,
    }
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"feedId": "feed-67890"}
    mock_post.return_value.content = b'{"feedId":"feed-67890"}'

    state = submit_item_feed(
        "shawl-test", self.store_key, "production",
        str(self.temp_dir), confirm_live_write=True,
    )
    self.assertEqual(state["feed_id"], "feed-67890")
```

**Step 2: 运行测试 — 预期 FAIL（函数签名不匹配）**

```bash
cd tool-src
python -m pytest tests/test_feed_submit.py -v
```

**Step 3: 修改 feed_submit.py**

在 `submit_item_feed()` 函数签名加 `confirm_live_write` 参数，入口处加 gate：

```python
from walmart_ops.core.environment_gate import (
    require_confirm_live_write,
    sandbox_warning,
)
```

函数修改：

```python
def submit_item_feed(
    product_key: str,
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    confirm_live_write: bool = False,
) -> dict[str, Any]:
    """Submit an item to Walmart via feed for *product_key*.

    Requires a listing draft (``publish prepare``) to exist.
    Persists feed state to workspace.
    """
    # Production gate — must come before any API call
    require_confirm_live_write(environment, confirm_live_write)
    warn = sandbox_warning(environment)
    if warn:
        print(warn)

    # 1-2. Build feed payload from draft
    try:
        payload = build_feed_payload(product_key, store_key, environment, workspace_dir)
    except FeedBuilderError as exc:
        raise FeedSubmitError(str(exc)) from exc
    # ... rest unchanged
```

注意：`print(warn)` 是为了在 sandbox 下输出警告。因为 `submit_item_feed` 是 core 函数，不是 CLI handler，用 `print` 而非 `click.echo`。CLI handler 可以额外用自己的逻辑。这个 warning 只会在被独立调用时也会输出。

**Step 4: 运行测试 — 预期 PASS**

```bash
cd tool-src
python -m pytest tests/test_feed_submit.py -v
```

**Step 5: 运行所有测试确认回归**

```bash
cd tool-src
python -m pytest tests/ -v
```

**Step 6: Commit**

```bash
cd tool-src
git add src/walmart_ops/core/feed_submit.py tests/test_feed_submit.py
git commit -m "feat: add production gate to submit-item-feed"
```

---

### Task 3: CLI 加 --confirm-live-write 参数

**Objective:** `publish submit-feed` 命令加 `--confirm-live-write` flag，传参到 `submit_item_feed()`

**Files:**
- Modify: `tool-src/src/walmart_ops/cli/main.py`

**Step 1: 修改函数签名**

`publish_submit_feed` 加参数：

```python
@publish.command(name="submit-feed")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key of the listing draft to submit.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Confirm this is a live production write.")
@click.pass_context
def publish_submit_feed(
    ctx: click.Context,
    store_key: str,
    product_key: str,
    environment: str | None,
    confirm_live_write: bool,
) -> None:
    """Submit an item feed to Walmart Chile for a product key.

    Requires a listing draft (``publish prepare``) to exist.
    Persists feed state to workspace.
    """
    try:
        state = submit_item_feed(
            product_key, store_key, environment,
            ctx.obj["workspace_dir"],
            confirm_live_write=confirm_live_write,
        )
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(state, ensure_ascii=False, indent=2))
```

改动要点：
- `@click.option("--confirm-live-write", is_flag=True, ...)` 新增
- `confirm_live_write: bool` 参数
- `submit_item_feed(..., confirm_live_write=confirm_live_write)` 传递

**Step 2: 验证**

```bash
cd tool-src
python -m walmart_ops.cli.main publish submit-feed --help
```

预期输出包含 `--confirm-live-write` 选项。

**Step 3: 集成验证（sandbox — 应通过且有 warning）**

```bash
cd tool-src
python -m walmart_ops.cli.main \
  publish submit-feed \
  --store-key walmart-chile-001 \
  --product-key some-draft \
  --environment sandbox
```

预期：通过（或 sandbox 下无 draft 的正常错误），不应出现 gate 拒绝。

**Step 4: 集成验证（production 无 confirm — 应拒绝）**

```bash
cd tool-src
python -m walmart_ops.cli.main \
  publish submit-feed \
  --store-key walmart-chile-001 \
  --product-key some-draft \
  --environment production
```

预期：`ERROR: Production write requires --confirm-live-write.` + exit code 2

**Step 5: Commit**

```bash
cd tool-src
git add src/walmart_ops/cli/main.py
git commit -m "feat: add --confirm-live-write to submit-feed CLI"
```

---

## Task 4（Developer 确认范围）: 其余写命令加同款 gate

**如果 scope 包含 Phase 2，按以下模式重复：**

| core 文件 | CLI 命令 | 测试文件 |
|---|---|---|
| `inventory_sync.py` | `inventory update` | `test_inventory_sync.py` |
| `price_sync.py` | `price update` | `test_price_sync.py` |
| `order_ack.py` | `orders acknowledge` | `test_order_ack.py` |

每处改动模式相同：
1. 函数签名加 `confirm_live_write: bool = False`
2. 入口处调用 `require_confirm_live_write(environment, confirm_live_write)`
3. `sandbox_warning(environment)` → 有值就 print
4. CLI 加 `--confirm-live-write` flag
5. 测试：production 无 confirm 拒绝 + production 有 confirm 通过

**确认后再执行。**

---

## 验收标准

1. `pytest tests/test_environment_gate.py -v` — 全部 PASS
2. `pytest tests/test_feed_submit.py -v` — 全部 PASS（含新增 2 个测试）
3. `pytest tests/ -v` — 回归全部 PASS，无其他测试受影响
4. `walmart-ops publish submit-feed --environment production ...`（无 confirm）→ 拒绝 + 清晰错误消息
5. `walmart-ops publish submit-feed --environment production --confirm-live-write ...` → 通过
6. `walmart-ops publish submit-feed --environment sandbox ...`（无 confirm）→ 通过 + sandbox 警告
7. 未改动的其他命令行为不变

## 回滚步骤

若需回滚整个 feature：

```bash
cd tool-src
git revert HEAD~3..HEAD  # 回退 3 个 commit（environment_gate / feed_submit / CLI）
```

或逐个 revert：

```bash
git revert <CLI_commit_hash>
git revert <feed_submit_commit_hash>
git revert <gate_commit_hash>
```
