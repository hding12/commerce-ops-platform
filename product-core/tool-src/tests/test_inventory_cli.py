"""CLI integration tests for the ``inventory`` command tree.

These tests exercise ``cli.main`` in an isolated temporary workspace.  Every
inventory dependency (products, ``inventory.sqlite3``, backups/logs/tmp) is
derived from ``PRODUCT_CORE_WORKSPACE_DIR``; the tests never touch the real
product store, state, secrets, or any production data.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cli.main import build_parser, main


def _product(
    product_key: str = "p1",
    styles: tuple[tuple[str, str, str], ...] = (("style-a", "red", "red-m"),),
) -> dict[str, object]:
    style_nodes = []
    for style_key, color_key, variant_key in styles:
        style_nodes.append(
            {
                "style_key": style_key,
                "colors": [
                    {
                        "color_key": color_key,
                        "sizes": [
                            {
                                "size_key": "m",
                                "variant_key": variant_key,
                                "axes": {"size": "m"},
                            }
                        ],
                    }
                ],
            }
        )
    return {
        "product_key": product_key,
        "catalog_model": {
            "schema_version": "2",
            "product_key": product_key,
            "styles": style_nodes,
        },
    }


def _write_product(
    workspace: Path,
    product_key: str = "p1",
    *,
    styles: tuple[tuple[str, str, str], ...] | None = None,
) -> Path:
    path = workspace / "state" / "products" / product_key / "product.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    product = _product(product_key) if styles is None else _product(product_key, styles)
    path.write_text(json.dumps(product) + "\n", encoding="utf-8")
    return path


def _rewrite_product(workspace: Path, product: dict[str, object]) -> None:
    path = workspace / "state" / "products" / product["product_key"] / "product.json"
    path.write_text(json.dumps(product) + "\n", encoding="utf-8")


def _invoke(argv: list[str]) -> int:
    try:
        return main(argv)
    except SystemExit as exc:
        return exc.code


def _quiet_invoke(argv: list[str]) -> int:
    """Run a CLI command with stdout/stderr suppressed (test setup only).

    Setup helpers must not pollute ``capsys`` for the test that follows, while
    direct output assertions still go through the real ``_invoke``/``_adjust``.
    """
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    sink = StringIO()
    with redirect_stdout(sink), redirect_stderr(sink):
        return _invoke(argv)


def _init_inventory(workspace: Path, product_key: str = "p1") -> int:
    return _quiet_invoke(
        ["inventory", "reconcile", "--product-key", product_key, "--apply"]
    )


def _quiet_adjust(
    workspace: Path,
    *,
    product_key: str = "p1",
    style_key: str,
    variant_key: str,
    delta: int,
    direction: str,
    reason: str = "purchase_receipt",
    actor: str = "tester",
    idempotency_key: str,
    expected_revision: int,
) -> int:
    return _quiet_invoke(
        [
            "inventory",
            "adjust",
            "--product-key",
            product_key,
            "--style-key",
            style_key,
            "--variant-key",
            variant_key,
            "--delta",
            str(delta),
            "--direction",
            direction,
            "--reason",
            reason,
            "--actor",
            actor,
            "--idempotency-key",
            idempotency_key,
            "--expected-revision",
            str(expected_revision),
            "--json",
        ]
    )


def _adjust(
    workspace: Path,
    *,
    product_key: str = "p1",
    style_key: str,
    variant_key: str,
    delta: int,
    direction: str,
    reason: str = "purchase_receipt",
    actor: str = "tester",
    idempotency_key: str,
    expected_revision: int,
) -> int:
    return _invoke(
        [
            "inventory",
            "adjust",
            "--product-key",
            product_key,
            "--style-key",
            style_key,
            "--variant-key",
            variant_key,
            "--delta",
            str(delta),
            "--direction",
            direction,
            "--reason",
            reason,
            "--actor",
            actor,
            "--idempotency-key",
            idempotency_key,
            "--expected-revision",
            str(expected_revision),
            "--json",
        ]
    )


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "workspace"
    monkeypatch.setenv("PRODUCT_CORE_WORKSPACE_DIR", str(ws))
    return ws


# ── parser / dispatch ────────────────────────────────────────────────────


def test_inventory_subcommands_registered() -> None:
    parser = build_parser()
    top_subparsers = next(
        action for action in parser._actions if action.dest == "command"
    )
    inventory_parser = top_subparsers.choices["inventory"]
    inventory_subparsers = next(
        action
        for action in inventory_parser._actions
        if action.dest == "inventory_command"
    )
    assert set(inventory_subparsers.choices) == {
        "reconcile",
        "show",
        "adjust",
        "movements",
        "doctor",
        "backup",
        "restore",
    }


def test_inventory_no_subcommand_prints_help_and_returns_1(capsys) -> None:
    rc = _invoke(["inventory"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "usage" in out.lower()


def test_old_commands_still_parse() -> None:
    # spot-check that a pre-existing command still dispatches without error.
    parser = build_parser()
    args = parser.parse_args(["runtime", "list-product-types"])
    assert args.command == "runtime"
    assert args.runtime_command == "list-product-types"


# ── --products-root rejection ────────────────────────────────────────────


def test_inventory_rejects_products_root_without_storage(
    workspace: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRODUCT_CORE_WORKSPACE_DIR", str(workspace / "real-ws"))
    rc = _invoke(
        ["--products-root", str(workspace / "products"), "inventory", "show",
         "--product-key", "p1"]
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "--products-root is not supported" in err
    assert not (workspace / "real-ws" / "state" / "inventory").exists()


# ── reconcile ────────────────────────────────────────────────────────────


def test_reconcile_dry_run_creates_no_storage(workspace: Path, capsys) -> None:
    _write_product(workspace)
    rc = _invoke(["inventory", "reconcile", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "inventory reconcile"
    assert payload["apply"] is False
    assert payload["blocking"] is False
    assert {a["kind"] for a in payload["actions"]} == {"create"}
    assert payload["summary"]["create"] == 1
    assert not (workspace / "state" / "inventory").exists()


def test_reconcile_apply_initializes_database(workspace: Path) -> None:
    _write_product(workspace)
    rc = _init_inventory(workspace)
    assert rc == 0
    db = workspace / "state" / "inventory" / "inventory.sqlite3"
    assert db.is_file()


def test_reconcile_apply_then_dry_run_is_noop(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _invoke(["inventory", "reconcile", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["actions"] == []


def test_reconcile_blocking_nonzero_orphan_returns_2(workspace: Path) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    # give the sole variant a positive balance so archiving is blocked
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-a",
            variant_key="red-m",
            delta=5,
            direction="increase",
            idempotency_key="idem-block",
            expected_revision=1,
        )
        == 0
    )
    # rewrite the product so red-m is no longer canonical (orphan, nonzero)
    _rewrite_product(workspace, _product(styles=()))
    rc = _invoke(["inventory", "reconcile", "--product-key", "p1"])
    assert rc == 2


# ── show ─────────────────────────────────────────────────────────────────


def test_show_uninitialized_returns_empty_without_storage(workspace: Path, capsys) -> None:
    _write_product(workspace)
    rc = _invoke(["inventory", "show", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["initialized"] is False
    assert payload["balances"] == []
    assert not (workspace / "state" / "inventory").exists()


def test_show_lists_balances_after_reconcile(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _invoke(["inventory", "show", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["initialized"] is True
    assert len(payload["balances"]) == 1
    balance = payload["balances"][0]
    assert balance["style_key"] == "style-a"
    assert balance["variant_key"] == "red-m"
    assert balance["on_hand"] == 0
    assert balance["status"] == "active"
    assert balance["revision"] == 1


def test_show_unknown_product_returns_2_and_creates_no_storage(
    workspace: Path, capsys
) -> None:
    _write_product(workspace)
    rc = _invoke(["inventory", "show", "--product-key", "missing", "--json"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert not (workspace / "state" / "inventory").exists()


def test_show_total_excludes_orphan_active_balance(
    workspace: Path, capsys
) -> None:
    _write_product(
        workspace,
        styles=(("style-a", "red", "red-m"), ("style-b", "blue", "blue-m")),
    )
    assert _init_inventory(workspace) == 0
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-a",
            variant_key="red-m",
            delta=5,
            direction="increase",
            idempotency_key="idem-a",
            expected_revision=1,
        )
        == 0
    )
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-b",
            variant_key="blue-m",
            delta=7,
            direction="increase",
            idempotency_key="idem-b",
            expected_revision=1,
        )
        == 0
    )
    # rewrite the product so style-b is no longer canonical (orphan, active,
    # with a nonzero balance). Both active balances are still listed, but the
    # on-hand total only sums current canonical variants.
    _rewrite_product(
        workspace, _product(styles=(("style-a", "red", "red-m"),))
    )
    rc = _invoke(["inventory", "show", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["active_count"] == 2
    assert payload["total_on_hand"] == 5


def test_show_default_output_is_human_chinese(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _invoke(["inventory", "show", "--product-key", "p1"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "库存余额" in out
    assert "在售合计" in out
    assert not out.lstrip().startswith("{")


# ── adjust ───────────────────────────────────────────────────────────────


def test_adjust_output_contract(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _adjust(
        workspace,
        style_key="style-a",
        variant_key="red-m",
        delta=3,
        direction="increase",
        idempotency_key="idem-1",
        expected_revision=1,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "inventory adjust"
    assert payload["replayed"] is False
    assert payload["movement_id"]
    assert payload["quantity_before"] == 0
    assert payload["quantity_after"] == 3
    assert payload["revision"] == 2
    assert payload["direction"] == "increase"
    assert payload["reason"] == "purchase_receipt"


def test_adjust_replay_same_request(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    args = dict(
        style_key="style-a",
        variant_key="red-m",
        delta=3,
        direction="increase",
        idempotency_key="idem-replay",
        expected_revision=1,
    )
    assert _adjust(workspace, **args) == 0
    first = json.loads(capsys.readouterr().out)
    assert _adjust(workspace, **args) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["replayed"] is True
    assert second["movement_id"] == first["movement_id"]
    assert second["quantity_after"] == first["quantity_after"]


def test_adjust_conflict_different_request_no_new_movement(
    workspace: Path, capsys
) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    args = dict(
        style_key="style-a",
        variant_key="red-m",
        delta=3,
        direction="increase",
        idempotency_key="idem-conflict",
        expected_revision=1,
    )
    assert _adjust(workspace, **args) == 0
    capsys.readouterr()
    # same idempotency key but a different delta => conflict
    conflict_args = dict(args)
    conflict_args["delta"] = 9
    rc = _adjust(workspace, **conflict_args)
    assert rc == 2
    err = capsys.readouterr().err
    assert "idempotency_conflict" in err
    # no new movement was persisted
    assert _invoke(["inventory", "movements", "--product-key", "p1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 1


def test_adjust_requires_all_fields() -> None:
    rc = _invoke(["inventory", "adjust", "--product-key", "p1"])
    assert rc == 2


def test_adjust_negative_or_zero_delta_rejected() -> None:
    rc = _invoke(
        ["inventory", "adjust", "--product-key", "p1", "--style-key", "style-a",
         "--variant-key", "red-m", "--delta", "0", "--direction", "increase",
         "--reason", "other", "--actor", "a", "--idempotency-key", "i",
         "--expected-revision", "1"]
    )
    assert rc == 2


def test_adjust_error_does_not_expose_db_path(workspace: Path, capsys) -> None:
    _write_product(workspace)
    # no database initialized -> inventory_not_initialized
    rc = _adjust(
        workspace,
        style_key="style-a",
        variant_key="red-m",
        delta=1,
        direction="increase",
        idempotency_key="idem-x",
        expected_revision=1,
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "inventory.sqlite3" not in err
    assert str(workspace) not in err


# ── movements ────────────────────────────────────────────────────────────


def _seed_three_movements(workspace: Path) -> None:
    _write_product(
        workspace,
        styles=(("style-a", "red", "red-m"), ("style-b", "blue", "blue-m")),
    )
    assert _init_inventory(workspace) == 0
    # red-m gets two movements (revisions 1 -> 2 -> 3)
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-a",
            variant_key="red-m",
            delta=2,
            direction="increase",
            idempotency_key="idem-r1",
            expected_revision=1,
        )
        == 0
    )
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-a",
            variant_key="red-m",
            delta=1,
            direction="decrease",
            idempotency_key="idem-r2",
            expected_revision=2,
        )
        == 0
    )
    # blue-m gets one movement
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-b",
            variant_key="blue-m",
            delta=4,
            direction="increase",
            idempotency_key="idem-b1",
            expected_revision=1,
        )
        == 0
    )


def test_movements_returns_all_and_stable_order(workspace: Path, capsys) -> None:
    _seed_three_movements(workspace)
    rc = _invoke(["inventory", "movements", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 3
    assert payload["returned"] == 3
    ids = [m["movement_id"] for m in payload["movements"]]
    # stable ordering: occurred_at DESC (ties broken by movement_id DESC)
    occurred = [m["occurred_at"] for m in payload["movements"]]
    assert occurred == sorted(occurred, reverse=True)
    assert len(set(ids)) == 3


def test_movements_style_and_variant_filter(workspace: Path, capsys) -> None:
    _seed_three_movements(workspace)
    assert _invoke(
        ["inventory", "movements", "--product-key", "p1", "--style-key", "style-a",
         "--json"]
    ) == 0
    style_a = json.loads(capsys.readouterr().out)
    assert style_a["total"] == 2
    assert all(m["style_key"] == "style-a" for m in style_a["movements"])

    assert _invoke(
        ["inventory", "movements", "--product-key", "p1", "--variant-key", "blue-m",
         "--json"]
    ) == 0
    blue = json.loads(capsys.readouterr().out)
    assert blue["total"] == 1
    assert blue["movements"][0]["variant_key"] == "blue-m"


def test_movements_pagination(workspace: Path, capsys) -> None:
    _seed_three_movements(workspace)
    assert _invoke(
        ["inventory", "movements", "--product-key", "p1", "--limit", "2", "--offset",
         "0", "--json"]
    ) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["returned"] == 2
    assert first["total"] == 3

    assert _invoke(
        ["inventory", "movements", "--product-key", "p1", "--limit", "2", "--offset",
         "2", "--json"]
    ) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["returned"] == 1
    assert second["movements"][0]["movement_id"] not in {
        m["movement_id"] for m in first["movements"]
    }


def test_movements_utc_range(workspace: Path, capsys) -> None:
    _seed_three_movements(workspace)
    # a broad UTC window captures everything (robust to the real clock)
    assert _invoke(
        ["inventory", "movements", "--product-key", "p1",
         "--from", "2000-01-01T00:00:00Z", "--to", "2099-12-31T23:59:59Z", "--json"]
    ) == 0
    broad = json.loads(capsys.readouterr().out)
    assert broad["total"] == 3
    # a future-only window captures nothing
    assert _invoke(
        ["inventory", "movements", "--product-key", "p1",
         "--from", "2100-01-01T00:00:00Z", "--json"]
    ) == 0
    future = json.loads(capsys.readouterr().out)
    assert future["total"] == 0


def test_movements_invalid_utc_returns_2(workspace: Path) -> None:
    _seed_three_movements(workspace)
    rc = _invoke(
        ["inventory", "movements", "--product-key", "p1", "--from", "not-a-date",
         "--json"]
    )
    assert rc == 2


def test_movements_invalid_limit_returns_2() -> None:
    rc = _invoke(["inventory", "movements", "--product-key", "p1", "--limit", "201"])
    assert rc == 2
    rc = _invoke(["inventory", "movements", "--product-key", "p1", "--limit", "0"])
    assert rc == 2
    rc = _invoke(["inventory", "movements", "--product-key", "p1", "--offset", "-1"])
    assert rc == 2


def test_movements_uninitialized_creates_no_storage(workspace: Path, capsys) -> None:
    _write_product(workspace)
    rc = _invoke(["inventory", "movements", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 0
    assert not (workspace / "state" / "inventory").exists()


def test_movements_unknown_product_returns_2_and_creates_no_storage(
    workspace: Path, capsys
) -> None:
    _write_product(workspace)
    rc = _invoke(
        ["inventory", "movements", "--product-key", "missing", "--json"]
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "ERROR" in err
    assert not (workspace / "state" / "inventory").exists()


# ── doctor ───────────────────────────────────────────────────────────────


def test_doctor_uninitialized_is_blocking_returns_2(workspace: Path) -> None:
    _write_product(workspace)
    rc = _invoke(["inventory", "doctor", "--product-key", "p1"])
    assert rc == 2
    assert not (workspace / "state" / "inventory").exists()


def test_doctor_healthy_returns_0(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _invoke(["inventory", "doctor", "--product-key", "p1", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["initialized"] is True
    assert payload["has_blocking_issues"] is False
    assert payload["issues"] == []


# ── backup ───────────────────────────────────────────────────────────────


def test_backup_requires_initialized_inventory(workspace: Path) -> None:
    _write_product(workspace)
    rc = _invoke(["inventory", "backup"])
    assert rc == 2
    assert not (workspace / "backups").exists()


def test_backup_rejects_product_key(workspace: Path) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _invoke(["inventory", "backup", "--product-key", "p1"])
    assert rc == 2


def test_backup_publishes_snapshot(workspace: Path, capsys) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-a",
            variant_key="red-m",
            delta=7,
            direction="increase",
            idempotency_key="idem-backup",
            expected_revision=1,
        )
        == 0
    )
    rc = _invoke(["inventory", "backup", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["backup_id"]
    assert payload["manifest"]["database_file"] == "inventory.sqlite3"
    assert (workspace / "backups" / "inventory").is_dir()
    assert "product_key" not in payload


# ── restore ──────────────────────────────────────────────────────────────


def test_restore_requires_manifest() -> None:
    rc = _invoke(["inventory", "restore"])
    assert rc == 2


def _published_manifest(workspace: Path) -> Path:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    assert (
        _quiet_adjust(
            workspace,
            style_key="style-a",
            variant_key="red-m",
            delta=7,
            direction="increase",
            idempotency_key="idem-restore",
            expected_revision=1,
        )
        == 0
    )
    assert _quiet_invoke(["inventory", "backup", "--json"]) == 0
    backup_dir = workspace / "backups" / "inventory"
    manifest = sorted(backup_dir.glob("*/manifest.json"))[-1]
    return manifest


def test_restore_dry_run_is_default_and_returns_0(
    workspace: Path, capsys
) -> None:
    manifest = _published_manifest(workspace)
    rc = _invoke(["inventory", "restore", "--manifest", str(manifest), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["apply_requested"] is False
    assert payload["applied"] is False


def test_restore_apply_replaces_database(workspace: Path, capsys) -> None:
    manifest = _published_manifest(workspace)
    rc = _invoke(
        ["inventory", "restore", "--manifest", str(manifest), "--apply", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["apply_requested"] is True
    assert payload["applied"] is True


def test_restore_missing_manifest_path_returns_2(workspace: Path) -> None:
    _write_product(workspace)
    assert _init_inventory(workspace) == 0
    rc = _invoke(
        ["inventory", "restore", "--manifest",
         str(workspace / "does-not-exist" / "manifest.json")]
    )
    assert rc == 2


# ── source hygiene ───────────────────────────────────────────────────────


def test_inventory_handler_source_has_no_raw_sql(
    project_root: Path,
) -> None:
    source = (project_root / "src" / "cli" / "main.py").read_text(encoding="utf-8")
    inventory_section = source[source.index("inventory CLI"):]
    assert "sqlite3.connect" not in inventory_section
    assert "FROM inventory_balances" not in inventory_section
    assert "INSERT INTO" not in inventory_section


@pytest.fixture
def project_root() -> Path:
    return Path(__file__).resolve().parents[1]
