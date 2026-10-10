from types import SimpleNamespace

from fixtures.channel.browser_fixture import FixturePlanChecksDeps


class _PriceStore:
    def __init__(self, records):
        self.records = tuple(records)

    def list_price_records(self, channel_account_key, internal_sku):
        assert channel_account_key == "ml-account-01"
        assert internal_sku == "CAL-0001-STD"
        return self.records


def test_fixture_current_price_scopes_single_piece_and_each_pack_separately():
    single_piece = SimpleNamespace(amount=12000, packaging_id=None)
    pack3 = SimpleNamespace(amount=25990, packaging_id="pkg-rojas-3")
    pack5 = SimpleNamespace(amount=37990, packaging_id="pkg-rojas-5")
    deps = FixturePlanChecksDeps(
        _PriceStore((single_piece, pack3, pack5)),
        availability=object(),
        hero_coverage={},
    )

    assert deps.current_price("ml-account-01", "CAL-0001-STD") is single_piece
    assert deps.current_price("ml-account-01", "CAL-0001-STD", "pkg-rojas-3") is pack3
    assert deps.current_price("ml-account-01", "CAL-0001-STD", "pkg-rojas-5") is pack5
    assert deps.current_price("ml-account-01", "CAL-0001-STD", "pkg-missing") is None
