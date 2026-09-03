from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from oauth_callback.http.handlers.callback import handle_callback
from oauth_callback.http.views.pages import render_result_page


def register_routes(app: FastAPI) -> None:
    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        return "ok"

    @app.get("/callbacks/meli/{shop_key}", response_class=HTMLResponse)
    def oauth_callback(shop_key: str, request: Request) -> HTMLResponse:
        query_params = {key: value for key, value in request.query_params.items()}
        result = handle_callback(
            runtime_dir=request.app.state.runtime_dir,
            shop_key=shop_key,
            request_path=request.url.path,
            query_params=query_params,
        )
        return HTMLResponse(render_result_page(result))
