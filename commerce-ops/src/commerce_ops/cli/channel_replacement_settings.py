"""临时运维批准清单：默认关闭，不接受通配符，不读取凭证。"""
from __future__ import annotations
import json
import re
from collections.abc import Mapping
from commerce_ops.application.contracts.errors import ConfigurationError

ENV_NAME = "CHANNEL_FORBIDDEN_DELETE_TARGETS"


def resolve_replacement_targets(environ: Mapping[str, str] | None = None) -> tuple[tuple[str, str], ...]:
    if environ is None:
        from os import environ
    raw = environ.get(ENV_NAME)
    if raw is None or raw == "":
        return ()
    try:
        if not isinstance(raw, str) or len(raw) > 4096:
            raise ValueError
        rows = json.loads(raw)
        if not isinstance(rows, list) or not 1 <= len(rows) <= 10:
            raise ValueError
        pairs = []
        for row in rows:
            if not isinstance(row, list) or len(row) != 2:
                raise ValueError
            account, item = row
            if (not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", account)
                    or not isinstance(item, str) or not re.fullmatch(r"MLC[0-9]{1,20}", item)):
                raise ValueError
            pairs.append((account, item))
        if len(set(pairs)) != len(pairs):
            raise ValueError
        return tuple(pairs)
    except (ValueError, TypeError):
        raise ConfigurationError("停用链接替换批准清单无效。",
                                 details={"field": ENV_NAME, "reason": "invalid_replacement_targets"}) from None
