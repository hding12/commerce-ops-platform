from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from mercado_ops.core.insights_aggregator import compute_aggregated
from mercado_ops.core.insights_metrics import compute_daily_metrics
from mercado_ops.core.insights_report import (
    format_daily,
    format_monthly,
    format_weekly,
)
from mercado_ops.core.orders_metrics import fetch_pending_shipments
from mercado_ops.core.orders_report import format_shipment_list
from mercado_ops.core.claims_metrics import fetch_claims
from mercado_ops.core.claims_report import format_claims_report
from mercado_ops.core.claim_timeline import build_claim_timeline
from mercado_ops.core.order_cancel_diagnosis import (
    build_order_cancellation_diagnosis,
)
from mercado_ops.core.ads_snapshot import (
    AdsSnapshotRequest,
    SCHEMA_VERSION,
    COLLECTOR_VERSION,
    STATUS_FAILED,
    STATUS_PARTIAL_SUCCESS,
    STATUS_SUCCESS,
    _ARRAY_KEYS,
    _safe_message,
    build_ads_snapshot,
)
from mercado_ops.core.publish_prepare import (
    PublishPrepareError,
    PublishPrepareRequest,
    prepare_publish_draft,
)
from mercado_ops.core.category_info import (
    CategoryInfoError,
    CategoryInfoRequest,
    run_category_info,
)
from mercado_ops.core.size_chart import (
    SizeChartError,
    SizeChartRequest,
    run_create_size_chart,
)
from mercado_ops.core.publish_create import (
    PublishCreateError,
    PublishCreateRequest,
    close_listing,
    run_publish_create,
    run_repair_pictures,
    update_description,
)
from mercado_ops.meli.api_client import MeliApiError
from mercado_ops.meli.auth_session import build_authorization_url, prepare_auth_session
from mercado_ops.meli.insights_fetcher import fetch_snapshot
from mercado_ops.runtime.snapshots import (
    prune_snapshots,
    read_snapshot,
    write_snapshot,
)


def _resolve_workspace_dir(workspace_dir: str | None) -> Path:
    if workspace_dir:
        return Path(workspace_dir).expanduser().resolve()
    return Path(__file__).resolve().parents[4] / "workspace"


def cmd_auth_prepare(args: argparse.Namespace) -> int:
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    session = prepare_auth_session(
        workspace_dir=workspace_dir,
        store_key=args.store_key,
        auth_base_url=args.auth_base_url,
        scope=args.scope,
    )
    print(json.dumps(session, ensure_ascii=False, indent=2))
    return 0


def cmd_auth_print_url(args: argparse.Namespace) -> int:
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    url = build_authorization_url(workspace_dir=workspace_dir, store_key=args.store_key)
    print(url)
    return 0


def _ads_utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _ads_snapshot_unexpected_failure(args: argparse.Namespace, exc: Exception) -> dict:
    """Return a schema-v2 FAILED document for an unexpected collector raise.

    The schema-v2 collector returns a ``FAILED`` document for every operational
    error, so this only guards against a genuine unexpected raise (a bug).  It
    never emits the v1 ``products``/``product_ads`` shape and sanitises the
    exception message so no credential can reach stdout.
    """
    arrays = {key: [] for key in _ARRAY_KEYS}
    return {
        "schema_version": SCHEMA_VERSION,
        "collector_version": COLLECTOR_VERSION,
        "status": STATUS_FAILED,
        "snapshot_metadata": {
            "generated_at": _ads_utc_now_iso(),
            "store_key": args.store_key,
            "site_id": None,
            "site_timezone": None,
            "period": {
                "date_from": args.date_from,
                "date_to": args.date_to,
                "defaulted": False,
            },
            "windows": [],
        },
        **arrays,
        "api_request_audits": [],
        "raw_responses": [],
        "collector_errors": [
            {
                "error_type": "cli_unexpected_build_failure",
                "scope": "snapshot",
                "operation": "build",
                "request_id": None,
                "http_status": None,
                "retryable": False,
                "message": _safe_message(exc),
            }
        ],
    }


def cmd_ads_snapshot(args: argparse.Namespace) -> int:
    if (args.date_from is None) != (args.date_to is None):
        args._ads_snapshot_parser.error("--date-from 和 --date-to 必须同时提供")
    if args.date_from is not None and args.date_from > args.date_to:
        args._ads_snapshot_parser.error("--date-from 不能晚于 --date-to")
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    try:
        result = build_ads_snapshot(AdsSnapshotRequest(
            store_key=args.store_key,
            workspace_dir=workspace_dir,
            date_from=args.date_from,
            date_to=args.date_to,
        ))
    except Exception as exc:
        result = _ads_snapshot_unexpected_failure(args, exc)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {
        STATUS_SUCCESS: 0,
        STATUS_PARTIAL_SUCCESS: 2,
        STATUS_FAILED: 1,
    }.get(result.get("status"), 1)


def cmd_publish_prepare(args: argparse.Namespace) -> int:
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    payload, output_path = prepare_publish_draft(
        PublishPrepareRequest(
            store_key=args.store_key,
            input_path=args.input,
            workspace_dir=str(workspace_dir),
            site_id=args.site_id,
        )
    )
    print("Mercado Libre 工作稿已生成")
    print(f"store_key: {payload['store_key']}")
    print(f"product_key: {payload['product_key']}")
    print(f"path: {output_path}")
    return 0


def cmd_publish_category_info(args: argparse.Namespace) -> int:
    try:
        result = run_category_info(CategoryInfoRequest(
            store_key=args.store_key,
            category_id=args.category_id,
            search=args.search,
            save=args.save,
            workspace_dir=str(_resolve_workspace_dir(args.workspace_dir)) if args.workspace_dir else None,
        ))
    except CategoryInfoError as e:
        print(f"品类查询失败: {e}")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_publish_create_size_chart(args: argparse.Namespace) -> int:
    try:
        result = run_create_size_chart(SizeChartRequest(
            store_key=args.store_key,
            category_id=args.category_id,
            size_label=args.size_label,
            filtrable_sizes=args.filtrable_sizes.split(","),
            chest_from=args.chest_from,
            chest_to=args.chest_to,
            waist_from=args.waist_from,
            waist_to=args.waist_to,
            hip_from=args.hip_from,
            hip_to=args.hip_to,
            product_key=args.product_key,
            workspace_dir=str(_resolve_workspace_dir(args.workspace_dir)) if args.workspace_dir else None,
        ))
    except SizeChartError as e:
        print(f"尺码表创建失败: {e}")
        return 1
    print("尺码表已创建")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_publish_create(args: argparse.Namespace) -> int:
    if not args.confirm and not args.dry_run:
        print("请先使用 --confirm 确认，或使用 --dry-run 预览")
        return 1

    # Parse --color-map args into dict {variant_key: MeliColorName}
    color_map: dict[str, str] = {}
    for entry in args.color_map:
        if "=" in entry:
            key, val = entry.split("=", 1)
            color_map[key.strip()] = val.strip()
        else:
            print(f"警告: --color-map '{entry}' 格式错误，应为 variant_key=ColorName")
            return 1

    try:
        result = run_publish_create(PublishCreateRequest(
            store_key=args.store_key,
            product_key=args.product_key,
            listing_type=args.listing_type,
            price=args.price,
            target_net=args.target_net,
            shipping=args.shipping,
            stock=args.stock,
            warranty=args.warranty,
            with_pause=args.with_pause,
            description=args.description,
            amend=args.amend,
            dry_run=args.dry_run,
            item_id=args.item_id,
            category_id=args.category_id,
            allow_missing_hero=args.allow_missing_hero,
            color_map=color_map if color_map else None,
            workspace_dir=str(_resolve_workspace_dir(args.workspace_dir)) if args.workspace_dir else None,
        ))
    except (PublishCreateError, MeliApiError) as e:
        print(f"发布失败: {e}")
        return 1

    if result.get("dry_run"):
        print("[DRY RUN] 预览模式，未执行实际API调用")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("发布成功")
        print(f"item_id: {result['item_id']}")
        print(f"permalink: {result.get('permalink', 'N/A')}")
        if result.get("verification", {}).get("warnings"):
            for w in result["verification"]["warnings"]:
                print(f"[WARNING] {w}")
    return 0


def cmd_insights(args: argparse.Namespace) -> int:
    """Generate daily/weekly/monthly insight report."""
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key
    period = args.period  # "day", "week", or "month"

    if period == "day":
        # Fetch today's data first, then read yesterday for daily report
        today = datetime.now().strftime("%Y-%m-%d")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

        today_snap = read_snapshot(workspace_dir, store_key, today)
        if today_snap is None:
            try:
                snapshot = fetch_snapshot(workspace_dir, store_key)
            except MeliApiError as e:
                print(f"API 获取失败: {e}")
                return 1
            except FileNotFoundError as e:
                print(f"Token 或密钥文件缺失: {e}")
                return 1

            write_snapshot(workspace_dir, store_key, snapshot)
            pruned = prune_snapshots(workspace_dir, store_key)
            if pruned:
                print(f"已清理 {pruned} 份过期快照")

        snap = read_snapshot(workspace_dir, store_key, yesterday)
        if snap is None:
            print(f"昨日快照({yesterday})不存在，首日运行仅保存快照，明日起可输出报告")
            today_snap = read_snapshot(workspace_dir, store_key, today)
            if today_snap:
                print(f"今日快照已保存：{today_snap.get('date', '')}")
            return 0

        metrics = compute_daily_metrics(workspace_dir, store_key, yesterday, snap)
        print(format_daily(store_key, yesterday, metrics))

    elif period == "week":
        # Week/month reports use latest available snapshot as reference,
        # no dependency on system date
        aggregated = compute_aggregated(workspace_dir, store_key, days=7)
        print(format_weekly(store_key, aggregated))

    elif period == "month":
        aggregated = compute_aggregated(workspace_dir, store_key, days=30)
        print(format_monthly(store_key, aggregated))

    return 0


def cmd_orders_shipments(args: argparse.Namespace) -> int:
    """List pending shipments for logistics."""
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key

    try:
        shipments = fetch_pending_shipments(workspace_dir, store_key)
    except MeliApiError as e:
        print(f"获取待发货失败: {e}")
        return 1
    except FileNotFoundError as e:
        print(f"Token 或密钥文件缺失: {e}")
        return 1

    print(format_shipment_list(store_key, shipments))
    return 0


def cmd_orders_claims(args: argparse.Namespace) -> int:
    """List seller-visible complaints / disputes with latest reason message."""
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key
    if args.stage == "all":
        stages = ("claim", "dispute")
    else:
        stages = (args.stage,)

    try:
        claims = fetch_claims(workspace_dir, store_key, stages=stages)
    except MeliApiError as e:
        print(f"获取投诉失败: {e}")
        return 1
    except FileNotFoundError as e:
        print(f"Token 或密钥文件缺失: {e}")
        return 1

    print(format_claims_report(store_key, claims))
    return 0


def cmd_orders_claim_timeline(args: argparse.Namespace) -> int:
    """Build a structured timeline for one seller-visible claim / dispute."""
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key

    try:
        report, json_path, md_path = build_claim_timeline(
            workspace_dir,
            store_key,
            claim_id=args.claim_id,
        )
    except MeliApiError as e:
        print(f"生成投诉时间线失败: {e}")
        return 1
    except FileNotFoundError as e:
        print(f"Token 或密钥文件缺失: {e}")
        return 1

    summary = report["summary"]
    print(f"投诉时间线已生成: claim_id={summary['claim_id']}")
    print(f"order_id: {summary.get('order_id')}")
    print(f"stage/status: {summary.get('stage')} / {summary.get('status')}")
    print(f"reason_id: {summary.get('reason_id')}")
    print(f"item: {summary.get('item_title')}")
    if summary.get("variation_summary"):
        print(f"variation: {summary.get('variation_summary')}")
    print(f"json: {json_path}")
    print(f"markdown: {md_path}")
    return 0


def cmd_orders_cancel_diagnosis(args: argparse.Namespace) -> int:
    """Diagnose one cancelled order from order/claim evidence."""
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    store_key = args.store_key

    try:
        report, json_path, md_path = build_order_cancellation_diagnosis(
            workspace_dir,
            store_key,
            order_id=args.order_id,
        )
    except MeliApiError as e:
        print(f"生成订单取消排查失败: {e}")
        return 1
    except FileNotFoundError as e:
        print(f"Token 或密钥文件缺失: {e}")
        return 1

    summary = report["summary"]
    print(f"订单取消排查已生成: order_id={summary['order_id']}")
    print(f"order_status: {summary.get('order_status')}")
    if summary.get("cancel_detail_group"):
        print(
            "cancel_detail: "
            f"{summary.get('cancel_detail_group')} / "
            f"{summary.get('cancel_detail_code')} / "
            f"requested_by={summary.get('cancel_requested_by')}"
        )
    if summary.get("claim_id"):
        print(
            "claim: "
            f"{summary.get('claim_id')}  "
            f"{summary.get('claim_stage')} / {summary.get('claim_status')} / {summary.get('claim_type')}"
        )
    if summary.get("resolution_reason"):
        print(
            "resolution: "
            f"{summary.get('resolution_reason')} / closed_by={summary.get('resolution_closed_by')}"
        )
    print(f"root_cause: {summary.get('root_cause_summary')}")
    print(f"return_status: {summary.get('return_status_summary')}")
    print(f"json: {json_path}")
    print(f"markdown: {md_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mercado-ops")
    subparsers = parser.add_subparsers(dest="command")

    auth = subparsers.add_parser("auth", help="Mercado Libre authorization helpers.")
    auth_subparsers = auth.add_subparsers(dest="auth_command")

    auth_prepare = auth_subparsers.add_parser(
        "prepare", help="Generate a fresh OAuth session with new state and PKCE."
    )
    auth_prepare.add_argument("--store-key", required=True, help="Store key, e.g. longsee-mlc.")
    auth_prepare.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    auth_prepare.add_argument(
        "--auth-base-url",
        default="https://auth.mercadolibre.cl/authorization",
        help="Mercado Libre authorization base URL.",
    )
    auth_prepare.add_argument(
        "--scope",
        default="offline_access",
        help="Authorization scope.",
    )
    auth_prepare.set_defaults(func=cmd_auth_prepare)

    auth_print_url = auth_subparsers.add_parser(
        "print-url", help="Print the authorization URL for the current OAuth session."
    )
    auth_print_url.add_argument("--store-key", required=True, help="Store key, e.g. longsee-mlc.")
    auth_print_url.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    auth_print_url.set_defaults(func=cmd_auth_print_url)

    ads = subparsers.add_parser("ads", help="Read-only Mercado Ads operations.")
    ads_subparsers = ads.add_subparsers(dest="ads_command")
    ads_snapshot = ads_subparsers.add_parser("snapshot", help="Print a read-only Ads snapshot as JSON.")
    ads_snapshot.add_argument("--store-key", required=True)
    def ads_date(value: str) -> str:
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("日期必须使用 YYYY-MM-DD") from exc
        if parsed.isoformat() != value:
            raise argparse.ArgumentTypeError("日期必须使用 YYYY-MM-DD")
        return value

    ads_snapshot.add_argument("--date-from", type=ads_date)
    ads_snapshot.add_argument("--date-to", type=ads_date)
    ads_snapshot.add_argument("--workspace-dir")
    ads_snapshot.set_defaults(func=cmd_ads_snapshot, _ads_snapshot_parser=ads_snapshot)

    publish = subparsers.add_parser("publish", help="Mercado Libre publish draft helpers.")
    publish_subparsers = publish.add_subparsers(dest="publish_command")

    publish_prepare = publish_subparsers.add_parser(
        "prepare",
        help="Create a Mercado Libre working draft from a product-core channel input file.",
    )
    publish_prepare.add_argument("--store-key", required=True, help="Store key, e.g. longsee-mlc.")
    publish_prepare.add_argument("--input", required=True, help="Path to product-core channel-input JSON.")
    publish_prepare.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    publish_prepare.add_argument(
        "--site-id",
        default="MLC",
        help="Mercado Libre site id. Defaults to MLC.",
    )
    publish_prepare.set_defaults(func=cmd_publish_prepare)

    publish_category_info = publish_subparsers.add_parser(
        "category-info",
        help="Query Mercado Libre category details and attributes.",
    )
    publish_category_info.add_argument("--store-key", required=True)
    publish_category_info.add_argument("--category-id", help="Category ID, e.g. MLC412051")
    publish_category_info.add_argument("--search", help="Search category by name")
    publish_category_info.add_argument("--save", help="Save result to file")
    publish_category_info.add_argument("--workspace-dir")
    publish_category_info.set_defaults(func=cmd_publish_category_info)

    publish_size_chart = publish_subparsers.add_parser(
        "create-size-chart",
        help="Create a size chart for the given category.",
    )
    publish_size_chart.add_argument("--store-key", required=True)
    publish_size_chart.add_argument("--category-id", required=True)
    publish_size_chart.add_argument("--size-label", default="M")
    publish_size_chart.add_argument("--filtrable-sizes", default="M,L,XL,2XL")
    publish_size_chart.add_argument("--chest-from", type=float)
    publish_size_chart.add_argument("--chest-to", type=float)
    publish_size_chart.add_argument("--waist-from", type=float)
    publish_size_chart.add_argument("--waist-to", type=float)
    publish_size_chart.add_argument("--hip-from", type=float)
    publish_size_chart.add_argument("--hip-to", type=float)
    publish_size_chart.add_argument("--product-key", help="Auto-save to publish draft")
    publish_size_chart.add_argument("--workspace-dir")
    publish_size_chart.set_defaults(func=cmd_publish_create_size_chart)

    publish_create = publish_subparsers.add_parser(
        "create",
        help="Create or update a Mercado Libre listing.",
    )
    publish_create.add_argument("--store-key", required=True)
    publish_create.add_argument("--product-key", required=True)
    publish_create.add_argument("--listing-type", default="gold_pro", choices=["gold_pro", "gold_special"])
    publish_create.add_argument("--price", type=float)
    publish_create.add_argument("--target-net", type=float)
    publish_create.add_argument("--shipping", default="paid", choices=["paid", "free"])
    publish_create.add_argument("--stock", type=int, default=5)
    publish_create.add_argument("--warranty", default="Garantía de fábrica por 6 meses")
    publish_create.add_argument("--with-pause", action="store_true")
    publish_create.add_argument("--description")
    publish_create.add_argument("--amend", action="store_true")
    publish_create.add_argument("--dry-run", action="store_true")
    publish_create.add_argument("--confirm", action="store_true")
    publish_create.add_argument("--item-id")
    publish_create.add_argument("--workspace-dir")
    publish_create.add_argument("--category-id")
    publish_create.add_argument(
        "--color-map",
        action="append",
        default=[],
        help="Map variant_key to Meli COLOR name. Format: variant_name=MeliColorName. Repeatable.",
    )
    publish_create.add_argument("--allow-missing-hero", action="store_true",
        help="Skip variant hero coverage check (default: block on missing hero).")
    publish_create.set_defaults(func=cmd_publish_create)

    # ── publish repair-pictures ──
    repair_pictures = publish_subparsers.add_parser(
        "repair-pictures",
        help="Upload missing pictures for a draft and write back picture_uploads.",
    )
    repair_pictures.add_argument("--store-key", required=True)
    repair_pictures.add_argument("--product-key", required=True)
    repair_pictures.add_argument("--workspace-dir")
    repair_pictures.set_defaults(func=cmd_publish_repair_pictures)

    publish_close = publish_subparsers.add_parser(
        "close",
        help="Close a Mercado Libre listing.",
    )
    publish_close.add_argument("--store-key", required=True)
    publish_close.add_argument("--item-id", required=True)
    publish_close.add_argument("--workspace-dir")
    publish_close.set_defaults(func=cmd_publish_close)

    publish_description = publish_subparsers.add_parser(
        "description",
        help="Update listing description.",
    )
    publish_description.add_argument("--store-key", required=True)
    publish_description.add_argument("--item-id", required=True)
    publish_description.add_argument("--product-key",
        help="If set, also sync description back to product-core store.")
    publish_description.add_argument("--text", required=True)
    publish_description.add_argument("--workspace-dir")
    publish_description.set_defaults(func=cmd_publish_description)

    # ── insights ──
    insights = subparsers.add_parser(
        "insights", help="Store daily/weekly/monthly insight report."
    )
    insights.add_argument(
        "--store-key", required=True, help="Store key, e.g. jingjing-mlc."
    )
    insights.add_argument(
        "--period",
        choices=["day", "week", "month"],
        default="day",
        help="Report period. Default: day.",
    )
    insights.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    insights.set_defaults(func=cmd_insights)

    # ── orders ──
    orders = subparsers.add_parser("orders", help="Order operations.")
    orders_subparsers = orders.add_subparsers(dest="orders_command")

    orders_shipments = orders_subparsers.add_parser(
        "shipments", help="List pending shipments for logistics."
    )
    orders_shipments.add_argument(
        "--store-key", required=True, help="Store key, e.g. jingjing-mlc."
    )
    orders_shipments.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    orders_shipments.set_defaults(func=cmd_orders_shipments)

    orders_claims = orders_subparsers.add_parser(
        "claims", help="List seller-visible claims / disputes."
    )
    orders_claims.add_argument(
        "--store-key", required=True, help="Store key, e.g. jingjing-mlc."
    )
    orders_claims.add_argument(
        "--stage",
        choices=["all", "claim", "dispute"],
        default="all",
        help="Which complaint stage to query. Default: all.",
    )
    orders_claims.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    orders_claims.set_defaults(func=cmd_orders_claims)

    orders_claim_timeline = orders_subparsers.add_parser(
        "claim-timeline",
        help="Build a structured timeline for one seller-visible claim / dispute.",
    )
    orders_claim_timeline.add_argument(
        "--store-key", required=True, help="Store key, e.g. jingjing-mlc."
    )
    orders_claim_timeline.add_argument(
        "--claim-id", required=True, type=int, help="Claim id, e.g. 5529246762."
    )
    orders_claim_timeline.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    orders_claim_timeline.set_defaults(func=cmd_orders_claim_timeline)

    orders_cancel_diagnosis = orders_subparsers.add_parser(
        "cancel-diagnosis",
        help="Diagnose one cancelled order from cancel_detail / claims / returns evidence.",
    )
    orders_cancel_diagnosis.add_argument(
        "--store-key", required=True, help="Store key, e.g. jingjing-mlc."
    )
    orders_cancel_diagnosis.add_argument(
        "--order-id", required=True, type=int, help="Order id, e.g. 2000016972549282."
    )
    orders_cancel_diagnosis.add_argument(
        "--workspace-dir",
        help="Workspace directory. Defaults to ../workspace relative to tool-src.",
    )
    orders_cancel_diagnosis.set_defaults(func=cmd_orders_cancel_diagnosis)

    return parser


def cmd_publish_repair_pictures(args: argparse.Namespace) -> int:
    """Upload missing pictures for a draft and write back picture_uploads."""
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    try:
        result = run_repair_pictures(
            store_key=args.store_key,
            product_key=args.product_key,
            workspace_dir=str(workspace_dir),
        )
    except Exception as e:
        print(f"修复图片失败: {e}")
        return 1

    print("图片修复完成")
    print(f"  总数: {result['total']}")
    print(f"  已存在: {result['already_uploaded']}")
    print(f"  新上传: {result['newly_uploaded']}")
    if result["failed"]:
        print(f"  失败: {', '.join(result['failed'])}")
    if result.get("updated_draft"):
        print(f"  Draft 已更新: {result['newly_uploaded']} 张图片写入 picture_uploads")
        print(f"  运行 publish create --amend --item-id ... 以推送新图片到 Meli")
    return 0


def cmd_publish_close(args: argparse.Namespace) -> int:
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    try:
        result = close_listing(
            store_key=args.store_key,
            item_id=args.item_id,
            workspace_dir=str(workspace_dir),
        )
        print("已关闭")
        print(f"item_id: {result.get('item_id')}")
        print(f"status: {result.get('status')}")
        return 0
    except RuntimeError as e:
        print(f"取消失败: {e}")
        return 1


def cmd_publish_description(args: argparse.Namespace) -> int:
    workspace_dir = _resolve_workspace_dir(args.workspace_dir)
    try:
        result = update_description(
            store_key=args.store_key,
            item_id=args.item_id,
            text=args.text,
            product_key=args.product_key,
            workspace_dir=str(workspace_dir),
        )
        print("描述已更新")
        if result.get("store_synced"):
            print(f"  product-core store 已同步 (product_key={args.product_key})")
        return 0
    except RuntimeError as e:
        print(f"更新失败: {e}")
        return 1


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        return 1
    return args.func(args)
