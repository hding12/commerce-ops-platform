from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sales.paris_credentials import ParisSalesCredentials


def account(key="test-a", status=ChannelAccountStatus.ENABLED, **profile):
    return ChannelAccount(channel=Channel.PARIS, channel_account_key=key, display_name="Synthetic shop",
        credential_ref=key, status=status, created_at=datetime.now(timezone.utc),
        config_profile={"public_base_url":"https://api-developers.ecomm.cencosud.com", **profile})


def test_cache_is_bounded_and_account_scoped():
    calls=[]; now=[0]
    def build(**kw):
        calls.append(kw["credential_ref"])
        return SimpleNamespace(public=SimpleNamespace(authenticate=lambda: SimpleNamespace(ok=True,
            data={"accessToken":"synthetic-test-token", "jwtPayload":{"seller_id":kw["credential_ref"]}})))
    credentials=ParisSalesCredentials(object(),session_builder=build,clock=lambda:now[0])
    assert credentials.seller_for(account()) == "test-a"
    assert credentials.token_for(account()) == "synthetic-test-token"
    assert calls == ["test-a"]
    credentials.token_for(account("test-b")); now[0]=241; credentials.token_for(account())
    assert calls == ["test-a","test-b","test-a"]
    assert "token" not in repr(credentials)


@pytest.mark.parametrize("data", [{}, {"accessToken":"bad\nvalue","jwtPayload":{"seller_id":"a"}},
    {"accessToken":"synthetic","jwtPayload":{}}, {"accessToken":"synthetic","jwtPayload":{"seller_id":"wrong"}}])
def test_bad_auth_is_redacted(data):
    def build(**kw):
        return SimpleNamespace(public=SimpleNamespace(authenticate=lambda:SimpleNamespace(ok=True,data=data)))
    credentials=ParisSalesCredentials(object(),session_builder=build)
    with pytest.raises(ConfigurationError) as failure: credentials.token_for(account(seller_id="expected"))
    assert failure.value.details == {"reason":"paris_sales_authentication_failed"}
    assert "synthetic" not in str(failure.value)


def test_disabled_and_foreign_endpoint_never_authenticate():
    calls=[]
    credentials=ParisSalesCredentials(object(),session_builder=lambda **kw:calls.append(kw))
    for a in (account(status=ChannelAccountStatus.DISABLED),account(public_base_url="https://example.test")):
        with pytest.raises(Exception): credentials.token_for(a)
    assert not calls
