"""Synthetic delayed-read fixture regression for the publishing first step."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from fixtures.channel import browser_fixture as channel_fixture
from support.sales_packaging_channel_fixture import build_fixture


def test_delayed_read_fixture_wraps_account_check_and_publish_context() -> None:
    delay = 0.04
    composition, app = build_fixture(actor="peter", fixed_bundle=True, read_delay_seconds=delay)
    try:
        with TestClient(app, raise_server_exceptions=False, client=("127.0.0.1", 1234)) as client:
            headers = {"x-authenticated-user": "peter"}
            paths = (
                f"/api/v1/channel/accounts/{channel_fixture.ACCOUNT_ML}/check",
                f"/api/v1/channel/products/{channel_fixture.PRODUCT_ROJAS}/publish-context/{channel_fixture.ACCOUNT_ML}",
            )
            for path in paths:
                started = time.monotonic()
                response = client.get(path, headers=headers)
                elapsed = time.monotonic() - started
                assert response.status_code == 200, response.text
                assert elapsed >= delay * 0.8, f"{path} returned in {elapsed:.3f}s without fixture delay"
    finally:
        composition.close()
