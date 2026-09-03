from __future__ import annotations

from pathlib import Path

from mercado_ops.core.claims_metrics import fetch_claims
from mercado_ops.core.claims_report import format_claims_report


def test_fetch_claims_includes_dispute_and_latest_mediator_message(monkeypatch) -> None:
    def _fake_meli_get(path: str, workspace_dir: Path, store_key: str):  # noqa: ARG001
        if path == "/users/me":
            return {"id": 785287698}
        if path == "/post-purchase/v1/claims/search?stage=claim&role=seller&limit=50&offset=0":
            return {"paging": {"total": 0}, "data": []}
        if path == "/post-purchase/v1/claims/search?stage=dispute&role=seller&limit=50&offset=0":
            return {
                "paging": {"total": 1},
                "data": [
                    {
                        "id": 5529246762,
                        "resource_id": 2000016948871600,
                        "stage": "dispute",
                    }
                ],
            }
        if path == "/post-purchase/v1/claims/5529246762":
            return {
                "id": 5529246762,
                "resource_id": 2000016948871600,
                "status": "opened",
                "type": "mediations",
                "stage": "dispute",
                "resource": "order",
                "reason_id": "PDD9963",
                "date_created": "2026-06-16T23:19:30.000-04:00",
                "last_updated": "2026-06-16T23:21:06.000-04:00",
            }
        if path == "/post-purchase/v1/claims/5529246762/messages":
            return [
                {
                    "sender_role": "buyer",
                    "message": "wrong color",
                    "message_date": "2026-06-16T23:19:40.000-04:00",
                },
                {
                    "sender_role": "mediator",
                    "message": "El comprador recibió un poncho de un color diferente al que había pedido.",
                    "message_date": "2026-06-16T23:19:50.392-04:00",
                },
            ]
        if path == "/orders/2000016948871600":
            return {
                "id": 2000016948871600,
                "status": "paid",
                "buyer": {"id": 1555809161, "nickname": "BUYER1"},
                "payments": [{"status": "in_mediation"}],
                "order_items": [
                    {
                        "item": {
                            "id": "MLC1956503687",
                            "title": "Poncho Nacional Hombre Acrilico Imitacion Cashmere",
                            "seller_sku": "poncho-acrylic-ethnic-001",
                            "variation_attributes": [
                                {"name": "Color", "value_name": "Azul marino"},
                                {"name": "Talla", "value_name": "M"},
                            ],
                        }
                    }
                ],
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr("mercado_ops.core.claims_metrics.meli_get", _fake_meli_get)

    claims = fetch_claims(Path("/tmp/workspace"), "jingjing-mlc")
    assert len(claims) == 1
    claim = claims[0]
    assert claim["claim_id"] == 5529246762
    assert claim["stage"] == "dispute"
    assert claim["reason_id"] == "PDD9963"
    assert claim["buyer_nickname"] == "BUYER1"
    assert claim["variation_summary"] == "Color=Azul marino, Talla=M"
    assert "color diferente" in claim["last_message_text"]


def test_format_claims_report_empty() -> None:
    report = format_claims_report("jingjing-mlc", [])
    assert "当前没有 seller 侧可见的投诉/纠纷" in report
