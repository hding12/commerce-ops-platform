"""S7-01ag ``deploy/commerce-ops/build-release.sh`` 定向测试（test_release_builder）。

覆盖（对应任务验收标准）：

- 成功路径：同父目录 staging 构建 → 原子 rename → 换名后实际执行 ``--version``
  与 ``--help`` 冒烟；release 布局（venv/bin/commerce-ops 位置无关 wrapper、venv python、
  share/deploy 资产、最小 .git/HEAD（detached commit）、commerce-ops/uv.lock）；
  wrapper 覆盖 uv 生成的构建路径绝对 shebang 控制台脚本；
- 移动后仍可运行（位置无关性）：整目录移动后再次执行 wrapper；
- wrapper 单导入 canonical ``commerce_ops.cli.main`` 并调用 ``main``（弃用模块级
  ``python -m`` 复载入口）；fake venv python 真实区分 --version/--help、拒绝旧
  模块级 ``-m`` 入口；build-release.sh 在 Git 中可执行（可直接运行 --help）。
- RuntimeBindingProbe 以 release 根为 repo_root 复算 source_commit/deps_lock_sha
  与 scratch 仓库提交/锁一致（启动授权复验基线闭环）；
- 拒绝：相对/缺失输出参数（exit 2）、符号链接目标/已存在非空目标（exit 3）、
  Git tracked dirty 基线/缺 uv/缺 uv.lock（exit 1）；
- uv 失败清理 staging 与半成品（无残留、无输出目录）。

全部使用临时目录与 fake uv（PATH 注入）执行，绝不联网、不触碰仓库正式
deploy 资产之外的任何内容（只读复制本仓库 deploy/commerce-ops 合成 scratch
仓库；不读取 workspace/secrets/state/.env）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

# 本测试文件位于 <repo>/commerce-ops/tests/，仓库根 = parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy" / "commerce-ops"

BASIC_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _rt(tmp_path: Path) -> Path:
    """realpath 展开（macOS /tmp、/var 为符号链接）。"""
    return Path(os.path.realpath(tmp_path))


def _tool_dir(name: str) -> str:
    found = shutil.which(name)
    assert found, f"测试前置要求系统存在 {name}"
    return os.path.dirname(found)


def _run_bash(
    argv: list[str], *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
    )


def _builder_env(
    fake_bin: Path,
    home: Path,
    *,
    log: Path,
    uv_fail: bool = False,
    with_uv: bool = True,
) -> dict[str, str]:
    """构建子进程环境：PATH 含 fake uv 目录 + 系统工具目录；隔离 HOME。"""
    paths = [str(fake_bin)] if with_uv else []
    paths.append(_tool_dir("git"))
    paths.append(_tool_dir("bash"))
    paths.extend(BASIC_DIRS)
    env = {
        "PATH": ":".join(paths),
        "HOME": str(home),
        "FAKE_UV_LOG": str(log),
        "FAKE_UV_FAIL": "1" if uv_fail else "0",
    }
    return env


# ---------------------------------------------------------------------------
# scratch 仓库 / fake uv 构造
# ---------------------------------------------------------------------------


def _write_fake_uv(bin_dir: Path) -> Path:
    """fake uv：记录调用（FAKE_UV_LOG）、模拟 venv/sync，绝不联网。"""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "uv"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'log="${FAKE_UV_LOG:-}"\n'
        "{ printf 'CMD'; for a in \"$@\"; do printf ' <%s>' \"$a\"; done; "
        "printf '\\n'; printf 'VIRTUAL_ENV=%s\\n' \"${VIRTUAL_ENV:-}\"; } >> \"$log\"\n"
        "\n"
        "make_python() {\n"
        '  local dir="$1" bin_dir="$1/bin"\n'
        '  mkdir -p "$bin_dir"\n'
        '  if [[ ! -x "$bin_dir/python" ]]; then\n'
        "    cat > \"$bin_dir/python\" <<'PYEOF'\n"
        "#!/bin/sh\n"
        'here=$(cd -P "$(dirname "$0")" && pwd)\n'
        'for a in "$@"; do\n'
        '  case "$a" in\n'
        '    --version) printf "fake-python-bin=%s\\n" "$here"; exit 0 ;;\n'
        '    --help) printf "fake-python-help=<commerce-ops CLI help>\\n"; exit 0 ;;\n'
        '    -m) printf "fake-python: legacy module mode unsupported\\n" >&2; exit 2 ;;\n'
        '  esac\n'
        'done\n'
        'printf "fake-python: unrecognized invocation\\n" >&2\n'
        'exit 1\n'
        "PYEOF\n"
        '    chmod +x "$bin_dir/python"\n'
        "  fi\n"
        '  [[ -f "$bin_dir/pyvenv.cfg" ]] || '
        "printf 'home = /usr\\ninclude-system-site-packages = false\\n"
        "version = 3.12.0\\n' > \"$bin_dir/pyvenv.cfg\"\n"
        "}\n"
        "\n"
        'case "${1:-}" in\n'
        "  venv)\n"
        '    target=""\n'
        '    for a in "$@"; do case "$a" in -*) ;; *) target="$a" ;; esac; done\n'
        '    [[ -n "$target" ]] || { echo "fake-uv: venv target missing" >&2; exit 2; }\n'
        '    mkdir -p "$target"\n'
        '    make_python "$target"\n'
        "    ;;\n"
        "  sync)\n"
        '    env_dir="${VIRTUAL_ENV:-}"\n'
        '    [[ -n "$env_dir" ]] || { echo "fake-uv: sync missing VIRTUAL_ENV" >&2; exit 2; }\n'
        '    project=""; previous=""\n'
        '    for a in "$@"; do\n'
        '      if [[ "$previous" = "--project" ]]; then project="$a"; fi\n'
        '      previous="$a"\n'
        '    done\n'
        '    if [[ -n "$project" && -f "$project/src/commerce_ops/web/static/frontend/manifest.json" ]]; then\n'
        '      target="$env_dir/lib/python3.12/site-packages/commerce_ops/web/static/frontend"\n'
        '      mkdir -p "$target"\n'
        '      cp -a "$project/src/commerce_ops/web/static/frontend/manifest.json" "$target/"\n'
        '      cp -a "$project/src/commerce_ops/web/static/frontend/assets" "$target/"\n'
        '      printf "FRONTEND_PROJECT=%s\\n" "$project" >> "$FAKE_UV_LOG"\n'
        '    fi\n'
        '    if [[ -n "$project" && -f "$project/src/commerce_ops/web/ui_release.py" ]]; then\n'
        '      target="$env_dir/lib/python3.12/site-packages/commerce_ops/web"; mkdir -p "$target"; cp "$project/src/commerce_ops/web/ui_release.py" "$target/"\n'
        '    fi\n'
        '    make_python "$env_dir"\n'
        "    # 模拟 uv --no-editable 生成的构建路径绝对 shebang console script；\n"
        "    # 真实 builder 必须用位置无关 wrapper 覆盖它。\n"
        '    printf "#!%s/bin/python\\nimport sys\\nsys.exit(0)\\n" "$env_dir" > '
        '"$env_dir/bin/commerce-ops"\n'
        '    chmod +x "$env_dir/bin/commerce-ops"\n'
        '    if [[ "${FAKE_UV_FAIL:-0}" = "1" ]]; then\n'
        '      echo "fake-uv: injected sync failure" >&2\n'
        "      exit 1\n"
        "    fi\n"
        "    ;;\n"
        "  *)\n"
        '    echo "fake-uv: unknown subcommand: ${1:-}" >&2\n'
        "    exit 2\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def make_repo(
    tmp_path: Path, *, copy_deploy: bool = True
) -> tuple[Path, str, Path]:
    """合成一个干净 scratch 仓库（git init + 首次提交）。

    只读复制本仓库 deploy/commerce-ops 到 scratch（build-release.sh 由脚本自身
    位置推导仓库根，必须随 scratch 一起提交）。返回 (repo, head_sha, log)。
    """
    rt = _rt(tmp_path)
    repo = rt / "repo"
    (repo / "commerce-ops").mkdir(parents=True)
    if copy_deploy:
        shutil.copytree(DEPLOY_DIR, repo / "deploy" / "commerce-ops")
    (repo / "commerce-ops" / "pyproject.toml").write_text(
        "[project]\nname = \"commerce-ops\"\nversion = \"0.1.0\"\n"
        'requires-python = ">=3.12,<3.13"\n',
        encoding="utf-8",
    )
    (repo / "commerce-ops" / "uv.lock").write_text(
        "# scratch uv.lock (fixture)\nname = \"commerce-ops\"\nversion = \"0.1.0\"\n",
        encoding="utf-8",
    )
    marker = repo / "commerce-ops/src/commerce_ops/web/ui_release.py"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('UI_RELEASE_TYPE = "legacy"\n', encoding="utf-8")
    env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(rt / "home")}
    (rt / "home").mkdir(exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=fixture@example.invalid",
         "-c", "user.name=fixture", "commit", "-q", "-m", "baseline"],
        env=env,
        check=True,
    )
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        env=env, stdout=subprocess.PIPE, text=True, check=True,
    ).stdout.strip()
    log = rt / "uv.log"
    return repo, head, log


def _staging_globs(out_dir: Path) -> list[Path]:
    return list(out_dir.parent.glob(f".{out_dir.name}.staging.*"))


def _write_fake_npm(bin_dir: Path) -> None:
    """fake build-time Node/npm: emits synthetic Vite output without installing packages."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "node").write_text(
        "#!/usr/bin/env bash\n"
        'printf "node %s\\n" "$*" >> "$FAKE_NPM_LOG"\n'
        'if [[ "${1:-}" = "scripts/stage-build.mjs" ]]; then\n'
        '  target="${2:-}"\n'
        '  [[ -n "$target" && -d "$target" ]] || exit 7\n'
        '  mkdir -p "$target/assets"\n'
        '  cp dist/.vite/manifest.json "$target/manifest.json"\n'
        '  cp dist/assets/* "$target/assets/"\n'
        'fi\n'
        'exit 0\n',
        encoding="utf-8",
    )
    (bin_dir / "node").chmod(0o755)
    (bin_dir / "npm").write_text(
        "#!/usr/bin/env bash\n"
        'step="${1:-}"; shift || true\n'
        'printf "%s %s\\n" "$step" "$*" >> "$FAKE_NPM_LOG"\n'
        'if [[ "${FAKE_NPM_FAIL_STEP:-}" = "$step${1:+-$1}" ]]; then exit 9; fi\n'
        'case "$step:$1" in\n'
        '  ci:*) mkdir -p node_modules; touch node_modules/fake-installed ;;\n'
        '  run:build) mkdir -p dist/.vite dist/assets; '
        'printf \'{"index.html":{"file":"assets/app.js","isEntry":true}}\\n\' > dist/.vite/manifest.json; '
        'printf \'/* synthetic */\\n\' > dist/assets/app.js ;;\n'
        '  *) echo "fake npm unexpected invocation: $step $1" >&2; exit 2 ;;\n'
        'esac\n',
        encoding="utf-8",
    )
    (bin_dir / "npm").chmod(0o755)


def _add_synthetic_frontend(repo: Path) -> None:
    frontend = repo / "commerce-ops" / "frontend"
    frontend.mkdir(parents=True)
    (frontend / "package.json").write_text(
        '{"scripts":{"build":"vite build"}}\n',
        encoding="utf-8",
    )
    (frontend / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
    scripts = frontend / "scripts"
    scripts.mkdir()
    (scripts / "stage-build.mjs").write_text("// synthetic test fixture\n", encoding="utf-8")
    git_env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(repo.parent / "home")}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=git_env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=fixture@example.invalid",
         "-c", "user.name=fixture", "commit", "-q", "-m", "add synthetic frontend"],
        env=git_env,
        check=True,
    )


def _add_ignored_frontend_residue(repo: Path) -> Path:
    gitignore = repo / ".gitignore"
    gitignore.write_text("commerce-ops/src/commerce_ops/web/static/frontend/\n", encoding="utf-8")
    env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(repo.parent / "home")}
    subprocess.run(["git", "-C", str(repo), "add", ".gitignore"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=fixture@example.invalid",
         "-c", "user.name=fixture", "commit", "-q", "-m", "ignore stale frontend residue"],
        env=env,
        check=True,
    )
    residue = repo / "commerce-ops/src/commerce_ops/web/static/frontend/assets/stale.js"
    residue.parent.mkdir(parents=True)
    residue.write_text("stale", encoding="utf-8")
    return residue


def _frontend_builder_env(
    fake_bin: Path, home: Path, *, uv_log: Path, npm_log: Path, npm_fail_step: str = ""
) -> dict[str, str]:
    env = _builder_env(fake_bin, home, log=uv_log)
    env["FAKE_NPM_LOG"] = str(npm_log)
    env["FAKE_NPM_FAIL_STEP"] = npm_fail_step
    env["TMPDIR"] = str(home.parent)
    return env


@pytest.fixture()
def builder_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(repo, fake_bin, env 基准 home) 的轻量组合由各测试自行装配。"""
    return _rt(tmp_path), tmp_path / "fakebin", tmp_path / "home"


# ---------------------------------------------------------------------------
# 成功路径
# ---------------------------------------------------------------------------


def test_build_success_layout_smoke_and_atomic_rename(
    tmp_path: Path,
) -> None:
    repo, head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "releases" / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 0, result.stderr
    assert out_dir.is_dir()
    # —— 原子换名后实际执行 --version 与 --help 冒烟（结果回显到 stdout）——
    assert f"fake-python-bin={out_dir}/venv/bin" in result.stdout
    assert "fake-python-help" in result.stdout  # fake python 区分了两命令
    assert "--version" in result.stdout
    assert "--help" in result.stdout
    # 冒烟 stderr 无 RuntimeWarning/Traceback（builder 按此判失败）
    assert "RuntimeWarning" not in result.stderr
    assert "Traceback" not in result.stderr
    # 无 staging / 冒烟临时残留
    assert _staging_globs(out_dir) == []
    assert not list(out_dir.parent.glob(".commerce-ops-smoke.*"))
    # —— wrapper：位置无关 POSIX shell wrapper，覆盖 uv 生成的绝对 shebang；
    #    单导入 canonical commerce_ops.cli.main 并调用 main（弃用模块级 -m）——
    wrapper = out_dir / "venv" / "bin" / "commerce-ops"
    text = wrapper.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "from commerce_ops.cli.main import main" in text
    assert "raise SystemExit(main())" in text
    assert 'exec "$_VENV_PY" -c ' in text  # python -c 单导入，非模块级 -m
    assert "-m commerce_ops.cli.main" not in text
    assert "fake-python-bin" not in text  # 纯 wrapper 无假内容
    assert f"{out_dir.parent}/.commerce-ops.staging" not in text
    assert str(out_dir) not in text  # 不内嵌任何构建机绝对路径
    # —— venv python ——
    py = out_dir / "venv" / "bin" / "python"
    assert py.exists() and os.access(py, os.X_OK)
    # —— share/deploy 资产 ——
    store = out_dir / "share" / "deploy"
    assert (store / "install.sh").is_file()
    assert (store / "README.md").is_file()
    assert (store / "env" / "commerce-ops.env.template").is_file()
    assert (store / "units" / "commerce-ops-web.service").is_file()
    assert (store / "units" / "commerce-ops-worker.service").is_file()
    assert (store / "units" / "commerce-ops-caddy.service").is_file()
    assert (store / "caddy" / "Caddyfile.template").is_file()
    ui_manifest = json.loads((out_dir / "ui-release.json").read_text(encoding="utf-8"))
    assert ui_manifest["ui_type"] == "legacy"
    assert ui_manifest["source_commit"] == head_sha
    marker_path = out_dir / "venv/lib/python3.12/site-packages/commerce_ops/web/ui_release.py"
    assert hashlib.sha256(marker_path.read_bytes()).hexdigest() == ui_manifest["marker_sha256"]
    assert ui_manifest["frontend_manifest_sha256"] == "none"
    # —— 最小只读基线 ——
    head = out_dir / ".git" / "HEAD"
    assert head.is_file() and not head.is_symlink()
    assert head.read_text(encoding="utf-8").strip() == head_sha
    assert not (out_dir / ".git" / "objects").exists()  # 最小形态：只有 HEAD
    lock = out_dir / "commerce-ops" / "uv.lock"
    assert lock.read_bytes() == (repo / "commerce-ops" / "uv.lock").read_bytes()
    # —— fake uv 调用面：venv + frozen/no-dev/no-editable sync ——
    log_text = log.read_text(encoding="utf-8")
    assert "CMD <venv>" in log_text
    assert "<--python>" in log_text and "<3.12>" in log_text
    assert "CMD <sync>" in log_text
    for flag in ("<--active>", "<--frozen>", "<--no-dev>", "<--no-editable>"):
        assert flag in log_text
    assert f"VIRTUAL_ENV={out_dir.parent}/.commerce-ops.staging." in log_text
    assert log_text.count("VIRTUAL_ENV=") == 2


def test_build_release_runs_after_directory_move(tmp_path: Path) -> None:
    """位置无关性：整目录移动后 wrapper 从自身位置解析 venv python 仍可运行。"""
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "first" / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 0, result.stderr
    moved = rt / "second" / "commerce-ops"
    shutil.move(str(out_dir), str(moved))
    wrapper = str(moved / "venv" / "bin" / "commerce-ops")
    v = _run_bash(
        [wrapper, "--version"],
        cwd=rt,
        env=_builder_env(fake_bin, rt / "home", log=rt / "uv2.log"),
    )
    assert v.returncode == 0, v.stderr
    assert v.stdout.strip() == f"fake-python-bin={moved}/venv/bin"
    h = _run_bash(
        [wrapper, "--help"],
        cwd=rt,
        env=_builder_env(fake_bin, rt / "home", log=rt / "uv2.log"),
    )
    assert h.returncode == 0, h.stderr
    assert "fake-python-help" in h.stdout
    assert v.stderr == "" and h.stderr == ""


def test_build_script_executable_runs_help_directly(tmp_path: Path) -> None:
    """build-release.sh 在 Git 中可执行：可直接运行（不经显式 bash）跑 --help。"""
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    assert os.access(script, os.X_OK), "build-release.sh 必须可执行"
    # 直接执行（shebang /usr/bin/env bash；PATH 注入 bash），不显式前缀 bash
    run = _run_bash(
        [str(script), "--help"],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert run.returncode == 0, run.stderr
    assert "用法：" in run.stdout
    assert run.stderr == ""


def test_built_release_probe_recomputes_commit_and_lock(
    tmp_path: Path,
) -> None:
    """RuntimeBindingProbe 以 release 根为 repo_root 复算 source_commit /
    deps_lock_sha，与 scratch 仓库基线一致（S7-05A 启动授权复验闭环）。"""
    repo, head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 0, result.stderr

    from commerce_ops.config import RuntimeConfig
    from commerce_ops.infrastructure.system.binding_probe import (
        RuntimeBindingProbe,
    )

    expected_lock_sha = hashlib.sha256(
        (repo / "commerce-ops" / "uv.lock").read_bytes()
    ).hexdigest()
    cfg = RuntimeConfig(
        data_root=str(rt / "probe-data"),
        secrets_root=str(rt / "probe-secrets"),
    )
    probe = RuntimeBindingProbe(
        repo_root=str(out_dir),
        config=cfg,
        manifest_sha256="ab" * 32,
    )
    binding = probe.current_binding()
    assert binding.source_commit == head_sha
    assert binding.deps_lock_sha == expected_lock_sha
    assert binding.package_version == "0.1.0"


# ---------------------------------------------------------------------------
# 拒绝路径
# ---------------------------------------------------------------------------


def test_build_rejects_relative_or_missing_output(tmp_path: Path) -> None:
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    env = _builder_env(fake_bin, rt / "home", log=log)
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    # 缺参数
    no_arg = _run_bash(["bash", str(script)], cwd=repo, env=env)
    assert no_arg.returncode == 2
    assert "用法错误" in no_arg.stderr
    # 相对路径
    rel = _run_bash(["bash", str(script), "relative-out"], cwd=repo, env=env)
    assert rel.returncode == 2
    assert "绝对路径" in rel.stderr
    # 多余参数
    multi = _run_bash(
        ["bash", str(script), str(rt / "a"), str(rt / "b")], cwd=repo, env=env
    )
    assert multi.returncode == 2


def test_build_rejects_symlink_or_nonempty_target(tmp_path: Path) -> None:
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    env = _builder_env(fake_bin, rt / "home", log=log)
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    # 符号链接目标
    real_dir = rt / "real-out"
    real_dir.mkdir()
    symlink = rt / "symlink-out"
    symlink.symlink_to(real_dir)
    bad = _run_bash(["bash", str(script), str(symlink)], cwd=repo, env=env)
    assert bad.returncode == 3
    assert "符号链接" in bad.stderr
    # 已存在非空目标
    nonempty = rt / "nonempty-out"
    nonempty.mkdir()
    (nonempty / "existing-file").write_text("x\n", encoding="utf-8")
    bad2 = _run_bash(["bash", str(script), str(nonempty)], cwd=repo, env=env)
    assert bad2.returncode == 3
    assert "非空" in bad2.stderr
    assert (nonempty / "existing-file").is_file()  # 未触碰既有内容


def test_build_allows_existing_empty_target_dir(tmp_path: Path) -> None:
    repo, head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "pre-created"
    out_dir.mkdir()
    assert list(out_dir.iterdir()) == []
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 0, result.stderr
    assert (out_dir / ".git" / "HEAD").read_text(encoding="utf-8").strip() == head_sha


def test_build_rejects_tracked_dirty_baseline(tmp_path: Path) -> None:
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    # tracked dirty：修改已提交文件
    (repo / "commerce-ops" / "uv.lock").write_text(
        "# dirty tracked change\n", encoding="utf-8"
    )
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 1
    assert "不干净" in result.stderr
    assert not out_dir.exists()
    assert _staging_globs(out_dir) == []


def test_build_rejects_missing_uv(tmp_path: Path) -> None:
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log, with_uv=False),
    )
    assert result.returncode == 1
    assert "uv 不可用" in result.stderr
    assert not out_dir.exists()


def test_build_rejects_missing_uv_lock(tmp_path: Path) -> None:
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    # 删除 uv.lock 并提交删除 → 干净基线但缺锁
    (repo / "commerce-ops" / "uv.lock").unlink()
    env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(rt / "home")}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=fixture@example.invalid",
         "-c", "user.name=fixture", "commit", "-q", "-m", "drop lock"],
        env=env,
        check=True,
    )
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 1
    assert "uv.lock" in result.stderr
    assert not out_dir.exists()


def test_build_uv_failure_cleans_staging_and_output(tmp_path: Path) -> None:
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log, uv_fail=True),
    )
    assert result.returncode == 1
    assert "uv sync" in result.stderr
    assert not out_dir.exists()
    assert _staging_globs(out_dir) == []


def test_built_release_carries_no_sensitive_or_runtime_paths(
    tmp_path: Path,
) -> None:
    """构造性保证：workspace/secrets/state/.env 内容即使已提交也绝不进入 release
    （builder 只读源码基线经 uv 构建 + 部署资产 + uv.lock，从不引用敏感目录）。"""
    repo, _head_sha, log = make_repo(tmp_path)
    rt = _rt(tmp_path)
    # 向 scratch 仓库提交合成敏感/运行态形态文件（测试自建假 fixture）
    sentinel = repo / "workspace" / "state" / "business-data.json"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text('{"synthetic": true}\n', encoding="utf-8")
    env_file = repo / ".env"
    env_file.write_text("FAKE_TOKEN=not-a-real-secret\n", encoding="utf-8")
    secret_file = repo / "commerce-ops" / "secrets" / "token.txt"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_text("fake-secret-token\n", encoding="utf-8")
    git_env = {"GIT_CONFIG_NOSYSTEM": "1", "HOME": str(rt / "home")}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=git_env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=fixture@example.invalid",
         "-c", "user.name=fixture", "commit", "-q", "-m", "sensitive-shapes"],
        env=git_env,
        check=True,
    )
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "commerce-ops"
    script = repo / "deploy" / "commerce-ops" / "build-release.sh"
    result = _run_bash(
        ["bash", str(script), str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 0, result.stderr
    # release 内不得出现敏感目录/文件名或内容
    banned_names = {"business-data.json", "token.txt", ".env"}
    for root, _dirs, files in os.walk(out_dir):
        for name in files:
            assert name not in banned_names, f"release 携带敏感文件：{os.path.join(root, name)}"
    assert not (out_dir / "workspace").exists()
    assert not (out_dir / "secrets").exists()
    assert "fake-secret-token" not in result.stdout
    assert "not-a-real-secret" not in result.stdout


def test_react_assets_are_built_from_archive_and_added_before_wheel_sync(
    tmp_path: Path,
) -> None:
    repo, _head_sha, uv_log = make_repo(tmp_path)
    _add_synthetic_frontend(repo)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    _write_fake_npm(fake_bin)
    out_dir = rt / "releases" / "commerce-ops"
    result = _run_bash(
        ["bash", str(repo / "deploy" / "commerce-ops" / "build-release.sh"), "--ui", "react", str(out_dir)],
        cwd=repo,
        env=_frontend_builder_env(
            fake_bin, rt / "home", uv_log=uv_log, npm_log=rt / "npm.log"
        ),
    )
    assert result.returncode == 0, result.stderr
    npm_log = (rt / "npm.log").read_text(encoding="utf-8")
    assert "ci " in npm_log
    assert "run build" in npm_log
    assert "node scripts/stage-build.mjs " in npm_log
    uv_text = uv_log.read_text(encoding="utf-8")
    assert "FRONTEND_PROJECT=" in uv_text
    assert "commerce-ops-build-source." in uv_text

    packaged = out_dir / "venv/lib/python3.12/site-packages/commerce_ops/web/static/frontend"
    assert (packaged / "manifest.json").read_text(encoding="utf-8").strip()
    assert (packaged / "assets/app.js").is_file()
    assert not list(rt.glob("commerce-ops-build-source.*"))
    assert not list(rt.glob("commerce-ops-react-assets.*"))
    assert not (repo / "commerce-ops/frontend/node_modules").exists()
    assert not (repo / "commerce-ops/frontend/dist").exists()
    assert not (repo / "commerce-ops/src/commerce_ops/web/static/frontend").exists()
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    assert status.stdout == ""


def test_react_build_failure_cleans_archive_and_asset_staging(tmp_path: Path) -> None:
    repo, _head_sha, uv_log = make_repo(tmp_path)
    _add_synthetic_frontend(repo)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    _write_fake_npm(fake_bin)
    npm_log = rt / "npm.log"
    out_dir = rt / "releases" / "commerce-ops"
    result = _run_bash(
        ["bash", str(repo / "deploy" / "commerce-ops" / "build-release.sh"), "--ui", "react", str(out_dir)],
        cwd=repo,
        env=_frontend_builder_env(
            fake_bin, rt / "home", uv_log=uv_log, npm_log=npm_log, npm_fail_step="run-build"
        ),
    )
    assert result.returncode == 1
    assert "React 前端编译未成功" in result.stderr
    assert not out_dir.exists()
    assert not list(rt.glob("commerce-ops-build-source.*"))
    assert not list(rt.glob("commerce-ops-react-assets.*"))


def test_legacy_build_ignores_stale_frontend_residue_without_node(tmp_path: Path) -> None:
    repo, _head, log = make_repo(tmp_path)
    residue = _add_ignored_frontend_residue(repo)
    rt = _rt(tmp_path)
    fake_bin = rt / "fakebin"
    _write_fake_uv(fake_bin)
    out_dir = rt / "releases" / "legacy"
    result = _run_bash(
        ["bash", str(repo / "deploy/commerce-ops/build-release.sh"), "--ui", "legacy", str(out_dir)],
        cwd=repo,
        env=_builder_env(fake_bin, rt / "home", log=log),
    )
    assert result.returncode == 0, result.stderr
    assert residue.is_file()
    frontend = out_dir / "venv/lib/python3.12/site-packages/commerce_ops/web/static/frontend"
    assert not frontend.exists()
