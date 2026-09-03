"""Store key validation and configuration.

All commands require --store (mingzhao|longsee). No default store.
"""

VALID_STORES = ["mingzhao", "longsee"]


def validate_store(store: str) -> str:
    """Validate store key and return normalized form.

    Raises:
        ValueError: if store is not a valid store key.
    """
    store = store.strip().lower()
    if store not in VALID_STORES:
        raise ValueError(
            f"Invalid store '{store}'. Must be one of: {', '.join(VALID_STORES)}"
        )
    return store
