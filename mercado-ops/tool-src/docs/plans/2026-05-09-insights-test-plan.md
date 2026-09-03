# 每日洞察与物流清单 — 测试计划

> 与实现计划 1:1 对应。每个模块配套两种测试：
> - **单元测试**：用 fixture 数据测试纯逻辑，不依赖 Meli API
> - **集成测试**：需要真实 Meli token 和 API（只能手动选跑）

## 测试目录结构

```
mercado_ops/tool-src/tests/
├── test_publish_prepare.py      ← 已有
├── __init__.py                  ← 已有
├── fixtures/
│   ├── snapshot-2026-05-08.json    ← fixture: 昨日快照
│   ├── snapshot-2026-05-07.json    ← fixture: 7 天前快照
│   ├── snapshot-2026-05-02.json    ← fixture: 6 天前快照
│   └── meli-responses/
│       ├── users-me.json           ← fixture: /users/me 响应
│       ├── items-response.json     ← fixture: /items?ids=... 响应
│       └── orders-response.json    ← fixture: /orders/search 响应
├── test_snapshots.py            ← Task 3: 快照读写管理
├── test_insights_metrics.py     ← Task 4: 日报指标计算
├── test_insights_aggregator.py  ← Task 5: 聚合计算
├── test_insights_report.py      ← Task 6: 报告格式化
├── test_orders_report.py        ← Task 7: 待发货报告
└── test_cli_insights.py         ← Task 8: CLI 集成
```

---

## Task 1: api_client.py — 建议跳过单元测试

**原因：** 所有逻辑依赖实时 HTTP 调用和 token 文件。
- JSON 读写是 Python stdlib 函数，无需测
- Token 刷新逻辑只能通过真实的 401 响应触发，mock 成本高且无意义
- 异常处理在 fetcher 集成测试中自然覆盖

**替代方案：** 后续人工执行一次验证：
```bash
cd tool-src && PYTHONPATH=src python3 -c "
from mercado_ops.meli.api_client import meli_get
result = meli_get('/users/me', 'workspace/state', 'jingjing-mlc')
print(type(result))
"
```
预期输出：`<class 'dict'>`

---

## Task 2: insights_fetcher.py — 建议跳过单元测试

**原因：** 4 个 API 调用全部依赖实时数据。

**替代方案：**
1. 在实现后人工跑一次 `mercado-ops insights --store-key jingjing-mlc`
2. 验证 `workspace/state/<store>/insights/<today>.json` 文件生成，内容结构符合设计规范
3. 检查各字段非空

---

## Task 3: snapshots.py — 完整单元测试

**文件：** `tests/test_snapshots.py`

**测试用例：**

```python
class TestSnapshots(unittest.TestCase):
    
    def test_write_and_read_snapshot(self):
        """写入快照后能正确读回"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            snapshot = {
                "date": "2026-05-08",
                "fetched_at": "2026-05-09T08:00:00+08:00",
                "visits": {"total": 32},
                "orders": {"today": 1, "today_amount_clp": 4990},
                "questions": {"unanswered": 0},
                "items": {},
                "reputation": {"level": "NEWBIE", "claims_rate": 0, "delayed_handling_rate": 0, "cancellations_rate": 0}
            }
            write_snapshot(ws, "test-store", snapshot)
            read_back = read_snapshot(ws, "test-store", "2026-05-08")
            self.assertEqual(read_back["date"], "2026-05-08")
            self.assertEqual(read_back["orders"]["today"], 1)

    def test_read_nonexistent_returns_none(self):
        """读取不存在的日期返回 None"""
        with tempfile.TemporaryDirectory() as tmp:
            result = read_snapshot(Path(tmp), "test-store", "2099-01-01")
            self.assertIsNone(result)

    def test_overwrite_is_idempotent(self):
        """同一天重复写入幂等"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            s1 = {"date": "2026-05-08", "orders": {"today": 1, "today_amount_clp": 4990}}
            s2 = {"date": "2026-05-08", "orders": {"today": 2, "today_amount_clp": 9980}}
            write_snapshot(ws, "test-store", s1)
            write_snapshot(ws, "test-store", s2)
            read_back = read_snapshot(ws, "test-store", "2026-05-08")
            self.assertEqual(read_back["orders"]["today"], 2)

    def test_list_snapshots_sorted(self):
        """列出快照按日期降序"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for d in ["2026-05-07", "2026-05-08", "2026-05-06"]:
                write_snapshot(ws, "test-store", {"date": d})
            dates = list_snapshots(ws, "test-store")
            self.assertEqual(dates, ["2026-05-08", "2026-05-07", "2026-05-06"])

    def test_list_empty_dir(self):
        """无快照时返回空列表"""
        with tempfile.TemporaryDirectory() as tmp:
            dates = list_snapshots(Path(tmp), "test-store")
            self.assertEqual(dates, [])

    def test_prune_older_than_35_days(self):
        """prune 只删除超过 35 天的快照"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # 写一堆快照，日期分布在 -40 到 -1 天
            for offset in [1, 10, 20, 30, 36, 40, 50]:
                d = (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")
                write_snapshot(ws, "test-store", {"date": d})
            deleted = prune_snapshots(ws, "test-store", keep_days=35)
            self.assertEqual(deleted, 3)  # 36, 40, 50 三天前的
            remaining = list_snapshots(ws, "test-store")
            self.assertEqual(len(remaining), 4)  # 1, 10, 20, 30 天内的

    def test_prune_empty_dir(self):
        """空目录 prune 返回 0"""
        with tempfile.TemporaryDirectory() as tmp:
            n = prune_snapshots(Path(tmp), "test-store")
            self.assertEqual(n, 0)

    def test_snapshot_path_format(self):
        """路径格式正确"""
        ws = Path("/tmp/ws")
        p = snapshot_path(ws, "jingjing-mlc", "2026-05-08")
        self.assertEqual(p, ws / "state" / "jingjing-mlc" / "insights" / "2026-05-08.json")
```

---

## Task 4: insights_metrics.py — 完整单元测试

**文件：** `tests/test_insights_metrics.py`

**需要 fixture 数据：**

在 `tests/fixtures/` 目录下准备：

`snapshot-2026-05-08.json`（昨日快照）：
```json
{
  "date": "2026-05-08",
  "fetched_at": "2026-05-09T08:00:00+08:00",
  "orders": { "today": 1, "today_amount_clp": 4990 },
  "questions": { "unanswered": 0 },
  "reputation": { "level": "NEWBIE", "claims_rate": 0, "delayed_handling_rate": 0, "cancellations_rate": 0 },
  "items": {
    "MLC001": { "title": "Producto A", "status": "active", "available_qty": 10, "price_clp": 4990, "visits": 18 },
    "MLC002": { "title": "Producto B", "status": "active", "available_qty": 5, "price_clp": 5990, "visits": 14 }
  }
}
```

`snapshot-2026-05-07.json` ~ `snapshot-2026-05-02.json`（近 7 日快照，使用 FixtureHelper 生成，或手动准备 7 份不同数据）

**测试用例：**

```python
class TestMetrics(unittest.TestCase):
    
    def test_compute_visits_trend_up(self):
        """昨日访问量 > 近 7 日均值 * 1.1 → trend=up"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-08")
        self.assertEqual(metrics["visits"]["trend"], "up")

    def test_compute_visits_trend_down(self):
        """昨日访问量 < 近 7 日均值 * 0.9 → trend=down"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-02")
        self.assertEqual(metrics["visits"]["trend"], "down")

    def test_total_visits_is_sum_of_all_items(self):
        """总访问量 = 所有商品 visits 之和"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-08")
        self.assertEqual(metrics["visits"]["today"], 18 + 14)

    def test_detect_item_paused_anomaly(self):
        """item status = paused 触发异常"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-02")
        self.assertIn("MLC003", [a["item_id"] for a in metrics["anomalies"]])

    def test_detect_reputation_issue(self):
        """reputation 非零率值触发异常"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-07")
        self.assertTrue(metrics["reputation"]["has_issues"])

    def test_no_anomalies_on_healthy_day(self):
        """无异常时 anomalies 为空"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-08")
        self.assertEqual(len(metrics["anomalies"]), 0)

    def test_orders_flat_trend(self):
        """昨日销量 ≈ 近 7 日均值 → trend=flat"""
        metrics = compute_daily_metrics(fixture_dir, "2026-05-08")
        self.assertEqual(metrics["orders"]["trend"], "flat")
```

---

## Task 5: insights_aggregator.py — 完整单元测试

**文件：** `tests/test_insights_aggregator.py`

**测试用例：**

```python
class TestAggregator(unittest.TestCase):
    
    def test_weekly_aggregate_daily_avg(self):
        """周报：日均值 = 总和 / 天数"""
        result = compute_aggregated(fixture_dir, "test-store", days=7)
        expected_avg = (30 + 25 + 35 + 20 + 28 + 32 + 18) / 7
        self.assertAlmostEqual(result["visits"]["daily_avg"], expected_avg)

    def test_weekly_aggregate_total(self):
        """周报：总量 = 各项之和"""
        result = compute_aggregated(fixture_dir, "test-store", days=7)
        self.assertEqual(result["visits"]["total"], 30 + 25 + 35 + 20 + 28 + 32 + 18)

    def test_weekly_find_max_day(self):
        """周报：找出访问量最高的一天"""
        result = compute_aggregated(fixture_dir, "test-store", days=7)
        self.assertEqual(result["visits"]["max_day"], "2026-05-06")

    def test_weekly_find_min_day(self):
        """周报：找出访问量最低的一天"""
        result = compute_aggregated(fixture_dir, "test-store", days=7)
        self.assertEqual(result["visits"]["min_day"], "2026-05-02")

    def test_weekly_trend_up(self):
        """周报趋势：最后 3 日 vs 前 4 日"""
        result = compute_aggregated(fixture_dir, "test-store", days=7)
        self.assertEqual(result["visits"]["trend"], "up")

    def test_weekly_no_data_fallback(self):
        """快照不足时用已有的，不报错"""
        result = compute_aggregated(empty_fixture_dir, "test-store", days=7)
        self.assertEqual(result["visits"]["total"], 0)

    def test_monthly_aggregate(self):
        """月报：30 天聚合"""
        result = compute_aggregated(fixture_dir, "test-store", days=30)
        self.assertIsNotNone(result)
```

---

## Task 6: insights_report.py — 完整单元测试

**文件：** `tests/test_insights_report.py`

**测试用例：**

```python
class TestReport(unittest.TestCase):
    
    def test_daily_report_contains_store_key(self):
        """日报包含店铺名"""
        report = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("jingjing-mlc", report)

    def test_daily_report_contains_date(self):
        """日报包含日期"""
        report = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("2026-05-08", report)

    def test_daily_report_contains_visits(self):
        """日报包含访问量行"""
        report = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("流量", report)

    def test_daily_report_contains_sales(self):
        """日报包含销量行"""
        report = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("销量", report)

    def test_daily_report_contains_questions(self):
        """日报包含待处理行"""
        report = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("待处理", report)

    def test_daily_report_contains_anomalies_or_none(self):
        """日报包含异常行"""
        report = format_daily("jingjing-mlc", "2026-05-08", sample_metrics)
        self.assertIn("异常", report)

    def test_daily_report_trend_arrow_up(self):
        """trend=up 输出 ↗"""
        metrics = deepcopy(sample_metrics)
        metrics["visits"]["trend"] = "up"
        report = format_daily("jingjing-mlc", "2026-05-08", metrics)
        self.assertIn("↗", report)

    def test_daily_report_trend_flat(self):
        """trend=flat 输出 →"""
        metrics = deepcopy(sample_metrics)
        metrics["visits"]["trend"] = "flat"
        report = format_daily("jingjing-mlc", "2026-05-08", metrics)
        self.assertIn("→", report)

    def test_daily_report_trend_down(self):
        """trend=down 输出 ↘"""
        metrics = deepcopy(sample_metrics)
        metrics["visits"]["trend"] = "down"
        report = format_daily("jingjing-mlc", "2026-05-08", metrics)
        self.assertIn("↘", report)

    def test_daily_report_with_anomaly(self):
        """有异常时显示具体信息"""
        metrics = deepcopy(sample_metrics)
        metrics["anomalies"] = [{"item_id": "MLC001", "type": "paused", "title": "Producto A"}]
        report = format_daily("jingjing-mlc", "2026-05-08", metrics)
        self.assertIn("MLC001", report)

    def test_weekly_report_title(self):
        """周报标题含'周报'"""
        report = format_weekly("jingjing-mlc", sample_aggregated)
        self.assertIn("周报", report)

    def test_monthly_report_title(self):
        """月报标题含'月报'"""
        report = format_monthly("jingjing-mlc", sample_aggregated)
        self.assertIn("月报", report)
```

---

## Task 7: orders_report.py / orders_metrics.py

**orders_metrics.py** — 跳过单元测试（依赖 API）

**orders_report.py** — 完整单元测试

**文件：** `tests/test_orders_report.py`

**测试用例：**

```python
class TestOrdersReport(unittest.TestCase):
    
    def test_report_contains_store_key(self):
        """清单包含店铺名"""
        report = format_shipment_list("jingjing-mlc", sample_shipments)
        self.assertIn("jingjing-mlc", report)

    def test_report_contains_shipment_id(self):
        """清单包含运单号"""
        report = format_shipment_list("jingjing-mlc", sample_shipments)
        self.assertIn("46954002562", report)

    def test_report_contains_buyer(self):
        """清单包含买家名"""
        report = format_shipment_list("jingjing-mlc", sample_shipments)
        self.assertIn("JUANITO123", report)

    def test_report_contains_deadline(self):
        """清单包含截止时间"""
        report = format_shipment_list("jingjing-mlc", sample_shipments)
        self.assertIn("截止", report)

    def test_report_risk_flag_when_at_risk(self):
        """at_risk=true 显示 ⚠"""
        report = format_shipment_list("jingjing-mlc", sample_shipments)
        self.assertIn("⚠", report)

    def test_report_no_risk_flag_when_safe(self):
        """at_risk=false 不显示 ⚠"""
        report = format_shipment_list("jingjing-mlc", safe_shipments)
        self.assertNotIn("⚠", report)

    def test_report_shows_total_count(self):
        """清单底部显示总单数和风险数"""
        report = format_shipment_list("jingjing-mlc", sample_shipments)
        self.assertIn("共", report)

    def test_empty_shipments(self):
        """无待发货时输出提示"""
        report = format_shipment_list("jingjing-mlc", [])
        self.assertIn("当前无待发货", report)
```

---

## Task 8: CLI 集成测试

**文件：** `tests/test_cli_insights.py`

```python
class TestCliInsightsCommands(unittest.TestCase):
    
    def test_parser_has_insights_command(self):
        """CLI 解析器存在 insights 子命令"""
        parser = build_parser()
        for action in parser._actions:
            if action.dest == "command":
                self.assertIn("insights", [c.dest for c in action.choices.values()])

    def test_parser_has_orders_command(self):
        """CLI 解析器存在 orders shipments 子命令"""
        parser = build_parser()
        for action in parser._actions:
            if action.dest == "command":
                self.assertIn("orders", [c.dest for c in action.choices.values()])

    def test_insights_period_default_day(self):
        """--period 默认 day"""
        # 通过 argparse 测试默认值

    def test_insights_requires_store_key(self):
        """--store-key 必填"""
```

---

## Fixture 数据准备

在 `tests/fixtures/` 下准备 7 份快照，跨度 2026-05-02 ~ 2026-05-08：

| 日期 | visits 总和 | orders 数 | 异常 |
|------|-----------|-----------|------|
| 05-02 | 18 | 0 | MLC003 paused |
| 05-03 | 25 | 2 | 无 |
| 05-04 | 35 | 1 | 无 |
| 05-05 | 20 | 0 | 无 |
| 05-06 | 28 | 3 | 无 |
| 05-07 | 32 | 1 | reputation 有 claim |
| 05-08 | 32 | 1 | 无 |
