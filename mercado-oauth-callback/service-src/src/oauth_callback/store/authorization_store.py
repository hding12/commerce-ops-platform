import json
from pathlib import Path

from oauth_callback.auth.models import AuthorizationResult


def save_authorization_result(runtime_dir: Path, result: AuthorizationResult) -> Path:
    path = runtime_dir / "state" / "authorizations" / f"{result.shop_key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(result.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(path)
    return path
