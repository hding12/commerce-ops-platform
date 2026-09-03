from __future__ import annotations

from oauth_callback_deployer.render import write_render_outputs


def run(values: dict[str, str], config_path: str) -> int:
    paths = write_render_outputs(config_path, values)
    for path in paths:
        print(f"generated: {path}")
    return 0
