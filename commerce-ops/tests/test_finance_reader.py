from types import SimpleNamespace

import pytest

from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader, MercadoFinanceReaderError


def test_month_window_and_decimal_are_strict():
    assert MercadoFinanceReader._month_window("2026-02")[0] == "2026-02-01T00:00:00+00:00"
    assert MercadoFinanceReader._money("12.30") == "12.30"
    assert MercadoFinanceReader._money(12.3) == "12.3"
    with pytest.raises(MercadoFinanceReaderError, match="invalid_month"):
        MercadoFinanceReader._month_window("2026-13")


def test_charge_bonus_sign_and_unknown_category_preserve_label():
    charge = MercadoFinanceReader._charge({"id": "9", "charge_info": {
        "detail_id": "9", "detail_type": "BONUS", "detail_sub_type": "FUTURE_FEE",
        "detail_amount": "4.50"}, "sales_info": [{"order_id": "7"}]}, "CREDIT_NOTE")
    assert charge["amount"] == "-4.50"
    assert charge["category"] == "other"
    assert charge["sub_type"] == "FUTURE_FEE"
    assert charge["order_ids"] == ["7"]


def test_order_projection_does_not_return_buyer_pii_or_float_money():
    order = MercadoFinanceReader._order({"id": 1, "currency_id": "CLP", "buyer": {"nickname": "private"},
        "order_items": [{"item": {"id": "MLC1", "title": "Top"}, "unit_price": "10.25", "quantity": 2}]}, "acct")
    assert order["items"][0]["unit_price"] == "10.25"
    assert "buyer" not in order
    assert isinstance(order["items"][0]["unit_price"], str)


def test_partial_http_response_is_never_treated_as_complete():
    class Tokens:
        def token_for(self, ref): return {"access_token": "fake", "owner_id": "1"}
    class Transport:
        def request(self, method, url, **kwargs):
            return SimpleNamespace(status=206, body_bytes=b'{"id":1,"site_id":"MLC"}')
    reader = MercadoFinanceReader(Tokens(), Transport())
    with pytest.raises(MercadoFinanceReaderError) as exc:
        reader._get({"token": "fake"}, "/users/me")
    assert exc.value.http_status == 206
