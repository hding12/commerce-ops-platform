from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from oauth_callback.auth.models import AuthorizationResult
from oauth_callback.config.shop_store import load_shop_config
from oauth_callback.state.validation import ensure_state_matches
from oauth_callback.store.authorization_store import save_authorization_result


def handle_callback(
    runtime_dir: Path,
    shop_key: str,
    request_path: str,
    query_params: dict[str, str | None],
) -> AuthorizationResult:
    try:
        config = load_shop_config(runtime_dir=runtime_dir, shop_key=shop_key)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="shop not found") from exc

    if not config.enabled:
        result = AuthorizationResult(
            shop_key=shop_key,
            shop_name=config.shop_name,
            site_id=config.site_id,
            received_at=datetime.now(timezone.utc).isoformat(),
            status="shop_disabled",
            state_id=query_params.get("state"),
            redirect_path=request_path,
            raw_query=_to_raw_query(query_params),
        )
        save_authorization_result(runtime_dir=runtime_dir, result=result)
        raise HTTPException(status_code=400, detail="shop disabled")

    if request_path != config.redirect_path:
        result = AuthorizationResult(
            shop_key=shop_key,
            shop_name=config.shop_name,
            site_id=config.site_id,
            received_at=datetime.now(timezone.utc).isoformat(),
            status="invalid_request",
            state_id=query_params.get("state"),
            redirect_path=request_path,
            raw_query=_to_raw_query(query_params),
        )
        save_authorization_result(runtime_dir=runtime_dir, result=result)
        raise HTTPException(status_code=400, detail="redirect path mismatch")

    error = query_params.get("error")
    error_description = query_params.get("error_description")
    code = query_params.get("code")
    state = query_params.get("state")
    raw_query = _to_raw_query(query_params)

    if error:
        result = AuthorizationResult(
            shop_key=shop_key,
            shop_name=config.shop_name,
            site_id=config.site_id,
            received_at=datetime.now(timezone.utc).isoformat(),
            status="error",
            error=error,
            error_description=error_description,
            state_id=state,
            redirect_path=request_path,
            raw_query=raw_query,
        )
        save_authorization_result(runtime_dir=runtime_dir, result=result)
        return result

    if not code or not state:
        result = AuthorizationResult(
            shop_key=shop_key,
            shop_name=config.shop_name,
            site_id=config.site_id,
            received_at=datetime.now(timezone.utc).isoformat(),
            status="invalid_request",
            code=code,
            state_id=state,
            redirect_path=request_path,
            raw_query=raw_query,
        )
        save_authorization_result(runtime_dir=runtime_dir, result=result)
        raise HTTPException(status_code=400, detail="missing code or state")

    try:
        ensure_state_matches(expected_state=config.expected_state, actual_state=state)
    except ValueError as exc:
        result = AuthorizationResult(
            shop_key=shop_key,
            shop_name=config.shop_name,
            site_id=config.site_id,
            received_at=datetime.now(timezone.utc).isoformat(),
            status="state_mismatch",
            code=code,
            state_id=state,
            redirect_path=request_path,
            raw_query=raw_query,
        )
        save_authorization_result(runtime_dir=runtime_dir, result=result)
        raise HTTPException(status_code=400, detail="state mismatch") from exc

    result = AuthorizationResult(
        shop_key=shop_key,
        shop_name=config.shop_name,
        site_id=config.site_id,
        received_at=datetime.now(timezone.utc).isoformat(),
        status="success",
        code=code,
        state_id=state,
        redirect_path=request_path,
        raw_query=raw_query,
    )
    save_authorization_result(runtime_dir=runtime_dir, result=result)
    return result


def _to_raw_query(query_params: dict[str, str | None]) -> str:
    return "&".join(f"{k}={'' if v is None else v}" for k, v in query_params.items())
