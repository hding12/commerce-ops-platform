from __future__ import annotations

import subprocess
from pathlib import Path


def build_ssh_base_args(values: dict[str, str]) -> list[str]:
    return [
        "ssh",
        "-i",
        values["SSH_KEY_PATH"],
        "-p",
        values.get("SSH_PORT", "22"),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        f'{values["SSH_USER"]}@{values["VPS_HOST"]}',
    ]


def run_ssh(values: dict[str, str], remote_command: str) -> subprocess.CompletedProcess[str]:
    cmd = build_ssh_base_args(values) + [remote_command]
    return subprocess.run(cmd, text=True, capture_output=True)


def run_scp(values: dict[str, str], local_path: Path, remote_path: str) -> subprocess.CompletedProcess[str]:
    cmd = [
        "scp",
        "-i",
        values["SSH_KEY_PATH"],
        "-P",
        values.get("SSH_PORT", "22"),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        str(local_path),
        f'{values["SSH_USER"]}@{values["VPS_HOST"]}:{remote_path}',
    ]
    return subprocess.run(cmd, text=True, capture_output=True)
