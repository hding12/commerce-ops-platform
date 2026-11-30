"""Per-run Paris sales authentication; credentials never leave the adapter."""
from __future__ import annotations

import re
from time import monotonic

from commerce_ops.adapters.channel.credential_injection import build_paris_session
from commerce_ops.adapters.channel.paris_account_router import resolve_paris_account
from commerce_ops.application.contracts.errors import ConfigurationError


class ParisSalesCredentials:
    def __init__(self, resolver, *, session_builder=build_paris_session, clock=monotonic):
        self._resolver, self._builder, self._clock = resolver, session_builder, clock
        self._entries = {}

    def __repr__(self):
        return '<ParisSalesCredentials>'

    def _identity(self, account):
        resolved = resolve_paris_account(account)
        if resolved.public_base_url.rstrip('/') != 'https://api-developers.ecomm.cencosud.com':
            raise ConfigurationError('Unsupported Paris sales endpoint', details={'reason': 'paris_sales_endpoint_invalid'})
        key = (account.channel_account_key, account.credential_ref, resolved.public_base_url, resolved.bff_base_url)
        entry = self._entries.get(key)
        if entry is not None and self._clock() - entry[0] < 240:
            return entry[1], entry[2]
        try:
            session = self._builder(resolver=self._resolver, credential_ref=account.credential_ref,
                                    public_base_url=resolved.public_base_url, bff_base_url=resolved.bff_base_url)
            reply = session.public.authenticate()
            data = reply.data if reply.ok and isinstance(reply.data, dict) else {}
            token = data.get('accessToken')
            payload = data.get('jwtPayload')
            seller = payload.get('seller_id') if isinstance(payload, dict) else None
            if (not isinstance(token, str) or not token or any(ord(c) < 33 for c in token)
                    or not isinstance(seller, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,200}', seller)):
                raise ValueError('invalid authentication')
            configured = account.config_profile.get('seller_id')
            if configured is not None and str(configured) != seller:
                raise ValueError('seller mismatch')
        except Exception:
            raise ConfigurationError('Paris sales authentication failed', details={'reason': 'paris_sales_authentication_failed'}) from None
        self._entries[key] = (self._clock(), token, seller)
        return token, seller

    def token_for(self, account):
        return self._identity(account)[0]

    def seller_for(self, account):
        return self._identity(account)[1]
