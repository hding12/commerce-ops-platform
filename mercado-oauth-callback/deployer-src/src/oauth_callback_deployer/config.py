from __future__ import annotations

from pathlib import Path


class ConfigError(ValueError):
    pass


def load_env(path: str) -> dict[str, str]:
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"配置文件不存在: {path}")

    values: dict[str, str] = {}
    for line_no, raw_line in enumerate(config_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            raise ConfigError(f"第 {line_no} 行不允许使用 export")
        if "=" not in line:
            raise ConfigError(f"第 {line_no} 行缺少 '='")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise ConfigError(f"第 {line_no} 行键名为空")
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        if "$(" in value or "`" in value:
            raise ConfigError(f"第 {line_no} 行包含不支持的命令替换")
        values[key] = value
    return values
