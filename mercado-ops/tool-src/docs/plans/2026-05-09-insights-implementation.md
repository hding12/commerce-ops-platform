# 每日洞察与物流清单 实现计划

> **For Hermes:** Use subagent-driven-development to implement task-by-task.

**目标：** 为 `mercado-ops` CLI 增加两个命令：`insights`（日/周/月报告）和 `orders shipments`（待发货清单）

**架构：** 四层对齐现有项目 — `meli/` 调 API，`core/` 计算指标和格式化，`runtime/` 管理文件，`cli/` 触发流程

**核心数据流：**
```
insights: fetcher → 写快照 → 读历史快照 → 计算指标 → 格式化输出
orders shipments: fetcher(实时) → 计算剩余时间 → 格式化输出
```

---

### Task 1: 创建 API 客户端

**Objective:** 封装 Meli API 调用的通用能力：读 token、GET 请求、401 自动刷新

**Files:**
- Create: `src/mercado_ops/meli/api_client.py`

**具体实现：**

```python
"""Meli API HTTP client with automatic token refresh."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from urllib.error import HTTPError


class MeliApiError(Exception):
    """Raised when a Meli API call fails after retries."""


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _refresh_token(workspace_dir: Path, store_key: str) -> str:
    """Refresh the Meli access token using the refresh token."""
    secrets_dir = workspace_dir / "secrets" / store_key
    state_dir = workspace_dir / "state" / store_key

    app = _read_json(secrets_dir / "meli-app.json")
    token = _read_json(state_dir / "meli-token.json")

    body = json.dumps({
        "grant_type": "refresh_token",
        "client_id": app["app_id"],
        "client_secret": app["client_secret"],
        "refresh_token": token["refresh_token"],
    }).encode("utf-8")

    req = Request(
        "https://api.mercadolibre.com/oauth/token",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    resp = json.loads(urlopen(req).read().decode("utf-8"))

    # Write new token back
    _write_json(state_dir / "meli-token.json", resp)
    return resp["access_token"]


def meli_get(path: str, workspace_dir: Path, store_key: str) -> dict[str, Any] | list[Any]:
    """Make a GET request to the Meli API. Auto-refreshes token on 401."""
    state_dir = workspace_dir / "state" / store_key
    token = _read_json(state_dir / "meli-token.json")
    access_token = token["access_token"]

    url = f"https://api.mercadolibre.com{path}"
    req = Request(url, headers={"Authorization": f"Bearer {access_token}"})

    try:
        resp = urlopen(req)
        return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        if e.code == 401:
            access_token = _refresh_token(workspace_dir, store_key)
            req = Request(url, headers={"Authorization": f"Bearer {access_token}"})
            resp = urlopen(req)
            return json.loads(resp.read().decode("utf-8"))
        raise MeliApiError(f"Meli API error {e.code}: {e.reason}") from e
```

**验证：** 这个模块没有配套 Meli token 跑不了真实测试。单元测试写 mock 意义不大，跳过。后续集成测试时机在 cron 设置阶段。

---

### Task 2: 创建数据获取层 (insights_fetcher)

**Objective:** 调 4 个 Meli API，返回当日快照所需的原始数据

**Files:**
- Create: `src/mercado_ops/meli/insights_fetcher.py`

**API 调用分解：**

| 数据 | API 路径 | 频率说明 |
|------|---------|---------|
| 商品列表 | `GET /users/{user_id}/items/search?limit=50` | 先拿所有商品 ID |
| 商品详情 | `GET /items?ids=MLC1,MLC2,...` | 批量获取商品状态/库存 |
| 商品访问量 | `GET /users/{user_id}/items_visits?date_from={yesterday}&date_to={yesterday}` | 昨天整天的访问 |
| 单商品访问量 | `GET /visits/items?ids=MLC1` (一次一个) OR `GET /items/{id}/visits/time_window` | 验证过只能单 item 查 |
| 订单 | `GET /orders/search?seller={user_id}&order.date_created.from={yesterday}T00:00:00&order.date_created.to={yesterday}T23:59:59` | 昨天订单 |
| 问题 | `GET /questions/search?seller_id={user_id}&status=UNANSWERED` | 未回复问题 |
| 用户/信誉 | `GET /users/me` 已有字段 | 包含 reputation |

**获取 user_id 方法：**
从 `workspace/state/<store>/meli-token.json` 读取，或者从 `meli-users-me.json` 读取。

**数据结构返回：**

```python
def fetch_snapshot(workspace_dir: Path, store_key: str, yesterday: str) -> dict:
    """Fetch all data needed for a daily snapshot.
    
    Args:
        workspace_dir: workspace root path
        store_key: e.g. 'jingjing-mlc'
        yesterday: date string 'YYYY-MM-DD'
    
    Returns:
        dict matching the snapshot JSON structure defined in design doc
    """
```

先调 `/users/me` 拿到 `user_id`（也顺便拿了 reputation），再用 user_id 调其他 API。

---

### Task 3: 创建快照管理层 (runtime/snapshots)

**Objective:** 读写/列出/清理快照 JSON 文件

**Files:**
- Create: `src/mercado_ops/runtime/snapshots.py`

```python
"""Manage daily snapshot files on disk."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def snapshot_path(workspace_dir: Path, store_key: str, date_str: str) -> Path:
    return workspace_dir / "state" / store_key / "insights" / f"{date_str}.json"


def snapshots_dir(workspace_dir: Path, store_key: str) -> Path:
    return workspace_dir / "state" / store_key / "insights"


def write_snapshot(workspace_dir: Path, store_key: str, snapshot: dict[str, Any]) -> None:
    """Write snapshot to disk. Overwrites if same date exists (idempotent)."""
    date_str = snapshot["date"]
    path = snapshot_path(workspace_dir, store_key, date_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_snapshot(workspace_dir: Path, store_key: str, date_str: str) -> dict[str, Any] | None:
    """Read a snapshot for a specific date. Returns None if not found."""
    path = snapshot_path(workspace_dir, store_key, date_str)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_snapshots(workspace_dir: Path, store_key: str) -> list[str]:
    """List all available snapshot dates, sorted newest first."""
    d = snapshots_dir(workspace_dir, store_key)
    if not d.exists():
        return []
    dates = []
    for f in sorted(d.iterdir(), reverse=True):
        if f.suffix == ".json":
            dates.append(f.stem)
    return dates


def prune_snapshots(workspace_dir: Path, store_key: str, keep_days: int = 35) -> int:
    """Delete snapshots older than keep_days. Returns count deleted."""
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    d = snapshots_dir(workspace_dir, store_key)
    if not d.exists():
        return 0
    deleted = 0
    for f in d.iterdir():
        if f.suffix == ".json" and f.stem < cutoff:
            f.unlink()
            deleted += 1
    return deleted
```

---

### Task 4: 创建指标计算层 (insights_metrics)

**Objective:** 读昨日 + 近 7 日快照，计算趋势和异常

**Files:**
- Create: `src/mercado_ops/core/insights_metrics.py`

**核心逻辑：**

```python
def compute_daily_metrics(snapshots_dir: Path, yesterday: str) -> dict:
    """Compute daily metrics from yesterday's snapshot + 7-day history.
    
    Returns:
        {
            "visits": {"today": 32, "daily_avg_7d": 28, "trend": "up"},
            "orders": {"today": 1, "amount": 4990, "daily_avg_7d": 1.0, "trend": "flat"},
            "questions": {"unanswered": 0},
            "items": {"total_active": 3, "total_paused": 0, "under_review": 0, "out_of_stock": 0},
            "anomalies": [],
            "reputation": {"level": "...", "has_issues": False}
        }
    """
```

**趋势箭头规则：**
- `today > avg_7d * 1.1` → "up" (↗)
- `today < avg_7d * 0.9` → "down" (↘)
- 其他 → "flat" (→)

**异常检测：**
- items 中有 status != "active" 的记录
- reputation 有非零的率值

---

### Task 5: 创建聚合计算层 (insights_aggregator)

**Objective:** 读多日快照，输出周报/月报汇总数据

**Files:**
- Create: `src/mercado_ops/core/insights_aggregator.py`

```python
def compute_aggregated(snapshots_dir: Path, days: int) -> dict:
    """Aggregate N days of snapshots.
    
    Args:
        days: 7 for weekly, 30 for monthly
    
    Returns:
        {
            "visits": {"daily_avg": 28, "total": 196, "max_day": "05-05", "max_value": 40, "min_day": "...", "min_value": 18, "trend": "up"},
            "orders": {"daily_avg": 1.1, "total_count": 8, "total_amount": 42310, "max_day": "...", "max_count": 3, "avg_order_value": ...},
            "questions": {"new_total": 5, "unanswered_end": 0},
            "anomalies": [{"date": "...", "type": "paused", "item_id": "...", "resolved": true}],
        }
    """
```

---

### Task 6: 创建报告格式化层 (insights_report)

**Objective:** 接收 metrics/aggregated 数据，输出纯文本报告

**Files:**
- Create: `src/mercado_ops/core/insights_report.py`

```python
def format_daily(store_key: str, yesterday: str, metrics: dict) -> str:
    """Format daily insight report."""

def format_weekly(store_key: str, aggregated: dict) -> str:
    """Format weekly aggregated report."""

def format_monthly(store_key: str, aggregated: dict) -> str:
    """Format monthly aggregated report."""
```

输出格式参照设计文档：

```
jingjing-mlc  2026-05-08（昨日）

流量  32 次访问  ↗ 近 7 日均 28
销量  1 单 CLP 4,990  → 近 7 日均 1 单
待处理  未回复问题 0
异常  无
```

周报：

```
jingjing-mlc  周报  2026-05-02 ~ 2026-05-08

流量  日均 28  周总量 196  趋势 ↗
      最高 05-05(40)  最低 05-02(18)
销量  日均 1.1 单  周总量 8 单  CLP 42,310
      最高 05-06(3 单)  客单价 CLP 5,289
待处理  周新增问题 5  未回复 0
异常  05-04 MLC1954096565 被暂停  05-05 已恢复
```

---

### Task 7: 创建待发货清单层 (orders_metrics + orders_report)

**Objective:** 实时获取 pending shipments，计算剩余时间，格式化输出

**Files:**
- Create: `src/mercado_ops/core/orders_metrics.py`
- Create: `src/mercado_ops/core/orders_report.py`

**orders_metrics.py:**

```python
def fetch_pending_shipments(workspace_dir: Path, store_key: str) -> list[dict]:
    """Get pending shipments: orders with status=paid → get shipments → filter pending.
    
    Returns:
        [{"shipment_id": "...", "order_id": "...", "buyer_nickname": "...", 
          "items_summary": "...", "deadline_iso": "...", "hours_remaining": 29, "at_risk": false}]
    """
```

API 流程：
1. `GET /orders/search?seller={user_id}&order.status=paid` → 已付款订单
2. 从每个订单拿 `shipping.id` → `GET /shipments/{id}` → 拿到发货截止时间
3. 计算当前时间到截止时间的剩余小时
4. 剩余 < 24h → 标记 at_risk = true

**orders_report.py:**

```python
def format_shipment_list(store_key: str, shipments: list[dict]) -> str:
    """Format shipment list for logistics."""
```

输出：
```
待发货清单  jingjing-mlc  2026-05-09 09:00 CLT

物流方式: Mercado Envíos

46954002562  2000016194548588  JUANITO123  Juego Toalla Baño ×1
  截止 05-10 14:00  剩余 29h

46954002564  2000016194548589  PEDRO789  Chal Acrílico ×1
  截止 05-09 20:00  剩余 11h  ⚠ 超时风险

共 2 单待发货  其中 1 单有超时风险
```

---

### Task 8: 更新 CLI 入口

**Objective:** 在 `cli/main.py` 中添加 insights 和 orders 子命令

**Files:**
- Modify: `src/mercado_ops/cli/main.py`

需要添加：
1. `cmd_insights(args)` — 编排 day/week/month 流程
2. `cmd_orders_shipments(args)` — 编排待发货流程
3. 在 `build_parser()` 中添加 `insights` 和 `orders shipments` 子解析器

**insights 命令流程：**

```python
def cmd_insights(args):
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key
    period = args.period or "day"
    
    if period == "day":
        # Check if today's snapshot already exists
        today = datetime.now().strftime("%Y-%m-%d")
        existing = read_snapshot(workspace_dir, store_key, today)
        
        if not existing:
            # First run today: fetch API data
            snapshot = fetch_snapshot(workspace_dir, store_key, yesterday_date)
            write_snapshot(workspace_dir, store_key, snapshot)
            prune_snapshots(workspace_dir, store_key)
        
        # Read yesterday's snapshot
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        snapshot = read_snapshot(workspace_dir, store_key, yesterday)
        
        if not snapshot:
            print(f"昨日快照({yesterday})不存在，可能还没跑过首次采集")
            return 0
        
        metrics = compute_daily_metrics(workspace_dir, store_key, snapshot)
        print(format_daily(store_key, yesterday, metrics))
    
    elif period in ("week", "month"):
        days = 7 if period == "week" else 30
        aggregated = compute_aggregated(workspace_dir, store_key, days)
        if period == "week":
            print(format_weekly(store_key, aggregated))
        else:
            print(format_monthly(store_key, aggregated))
```

**orders shipments 命令流程：**

```python
def cmd_orders_shipments(args):
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key
    
    try:
        shipments = fetch_pending_shipments(workspace_dir, store_key)
    except MeliApiError as e:
        print(f"获取待发货失败: {e}")
        return 1
    
    if not shipments:
        print("当前无待发货订单")
        return 0
    
    print(format_shipment_list(store_key, shipments))
    return 0
```

---

### Task 9: 设计文档完整性检查

**Objective:** 确认设计文档中所有"自动清理"和异常处理逻辑在实现中一致

**Files:**
- Modify: `mercado-ops/design/04-洞察报告/每日洞察与待发货清单设计.md`（如有需要）

检查点：
- [ ] 日报运行时自动 prune 35 天前快照
- [ ] 同一天重复跑幂等设计已实现
- [ ] Token 刷新已处理
- [ ] 无昨日快照时的兜底输出

---

## 验证清单

- [ ] `python3 -m mercado_ops insights --store-key jingjing-mlc` 首次运行输出"首日快照已保存"
- [ ] 第二次运行输出日报（需要真的有 Meli API 数据）
- [ ] `python3 -m mercado_ops insights --store-key jingjing-mlc --period week` 输出周报
- [ ] `python3 -m mercado_ops orders shipments --store-key jingjing-mlc` 输出待发货清单
- [ ] `python3 -m mercado_ops --help` 显示新命令
