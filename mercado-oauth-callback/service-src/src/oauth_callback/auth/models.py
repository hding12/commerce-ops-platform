from pydantic import BaseModel


class AuthorizationResult(BaseModel):
    shop_key: str
    shop_name: str
    site_id: str
    received_at: str
    status: str
    code: str | None = None
    error: str | None = None
    error_description: str | None = None
    state_id: str | None = None
    redirect_path: str
    raw_query: str
