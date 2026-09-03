from __future__ import annotations


class EnvironmentGateError(Exception):
    """Raised when an environment validation check fails."""


def require_confirm_live_write(
    environment: str | None,
    confirm_live_write: bool = False,
) -> None:
    """Validate *environment* and enforce the production confirmation gate.

    Rules
    -----
    * *environment* must be ``None``, ``"sandbox"``, or ``"production"``.
      Any other value raises :exc:`EnvironmentGateError`.
    * If *environment* is ``"production"`` and *confirm_live_write* is
      ``False``, raises :exc:`EnvironmentGateError` asking the caller to
      pass ``--confirm-live-write``.

    Raises
    ------
    EnvironmentGateError
        If validation fails.
    """
    valid = {None, "sandbox", "production"}
    if environment not in valid:
        raise EnvironmentGateError(
            f"Invalid environment {environment!r}. "
            f"Must be one of: None, 'sandbox', 'production'."
        )

    if environment == "production" and not confirm_live_write:
        raise EnvironmentGateError(
            "Production write requires --confirm-live-write. "
            "Pass --confirm-live-write to acknowledge you intend to write to production."
        )


def sandbox_warning(environment: str | None) -> str | None:
    """Return a sandbox warning string when not targeting production.

    Returns ``"⚠ business persistence not guaranteed — sandbox only"`` for
    ``None`` or ``"sandbox"``, and ``None`` for ``"production"``.
    """
    if environment == "production":
        return None
    return "⚠ business persistence not guaranteed — sandbox only"
