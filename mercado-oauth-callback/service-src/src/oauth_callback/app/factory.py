from pathlib import Path

from fastapi import FastAPI

from oauth_callback.http.routes import register_routes


def create_http_app(runtime_dir: Path) -> FastAPI:
    app = FastAPI(title="Mercado OAuth Callback")
    app.state.runtime_dir = runtime_dir
    register_routes(app)
    return app
