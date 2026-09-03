from pathlib import Path

import typer
import uvicorn

from oauth_callback.app.factory import create_http_app
from oauth_callback.config.shop_store import ShopConfig, save_shop_config
from oauth_callback.state.authorizations import load_authorization_result
from oauth_callback.state.validation import validate_expected_state

app = typer.Typer(no_args_is_help=True, help="OAuth callback relay CLI.")


def _default_runtime_dir() -> Path:
    return Path(__file__).resolve().parents[4] / "runtime"


@app.command("serve")
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host."),
    port: int = typer.Option(18080, help="Bind port."),
    runtime_dir: Path = typer.Option(_default_runtime_dir(), help="Runtime directory."),
) -> None:
    """Start the HTTP callback service."""
    http_app = create_http_app(runtime_dir=runtime_dir)
    uvicorn.run(http_app, host=host, port=port)


@app.command("init-shop")
def init_shop(
    shop_key: str = typer.Option(..., help="Shop key."),
    shop_name: str = typer.Option(..., help="Shop name."),
    site_id: str = typer.Option(..., help="Mercado Libre site id."),
    redirect_path: str = typer.Option(..., help="Fixed callback path."),
    expected_state: str = typer.Option(..., help="Expected OAuth state."),
    enabled: bool = typer.Option(True, help="Enable or disable this shop."),
    runtime_dir: Path = typer.Option(_default_runtime_dir(), help="Runtime directory."),
) -> None:
    """Create or update a shop config file."""
    config = ShopConfig(
        shop_key=shop_key,
        shop_name=shop_name,
        site_id=site_id,
        enabled=enabled,
        redirect_path=redirect_path,
        expected_state=expected_state,
    )
    path = save_shop_config(runtime_dir=runtime_dir, config=config)
    typer.echo(f"saved {path}")


@app.command("show-last")
def show_last(
    shop_key: str = typer.Option(..., help="Shop key."),
    runtime_dir: Path = typer.Option(_default_runtime_dir(), help="Runtime directory."),
) -> None:
    """Print the latest authorization result for a shop."""
    result = load_authorization_result(runtime_dir=runtime_dir, shop_key=shop_key)
    typer.echo(result.model_dump_json(indent=2, exclude_none=False))


@app.command("validate-state")
def validate_state(
    shop_key: str = typer.Option(..., help="Shop key."),
    state: str = typer.Option(..., help="OAuth state to validate."),
    runtime_dir: Path = typer.Option(_default_runtime_dir(), help="Runtime directory."),
) -> None:
    """Validate a shop's expected OAuth state."""
    outcome = validate_expected_state(runtime_dir=runtime_dir, shop_key=shop_key, state=state)
    typer.echo(outcome)


@app.command("list-shops")
def list_shops(
    runtime_dir: Path = typer.Option(_default_runtime_dir(), help="Runtime directory."),
) -> None:
    """List configured shops."""
    shops_dir = runtime_dir / "config" / "shops"
    if not shops_dir.exists():
        return
    for path in sorted(shops_dir.glob("*.json")):
        typer.echo(path.stem)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
