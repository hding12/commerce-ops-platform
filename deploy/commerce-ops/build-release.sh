#!/usr/bin/env bash
# Commerce Ops Platform 可迁移 release 构建（S7-01ag；唯一 release builder）。
#
# 角色与边界（对齐 S7-01 deployment runbook / S7-05A RuntimeBindingProbe 复算基线）：
#   * 从**干净 Git 基线**构建可整体复制/移动到任意绝对路径（如 /opt/commerce-ops）
#     后仍可运行的 non-editable release：以 ``commerce-ops/uv.lock`` frozen 安装，
#     ``--no-dev`` 排除 dev 组、``--no-editable`` 把项目与所有本地路径依赖实体
#     （product-core / product-ingest / mercado-ops / paris-ops）构建为 wheel 装入
#     release/venv，运行期不依赖源码树。
#   * uv 生成的 venv 控制台脚本带**构建机绝对 shebang**（staging 路径）；本脚本把它
#     改写为**位置无关的 POSIX shell wrapper**：运行时从自身位置解析
#     ``venv/bin/python`` 并只导入一次 canonical ``commerce_ops.cli.main`` 模块后
#     调用 ``main``（不用 ``python -m commerce_ops.cli.main``——``-m`` 会先触发包级
#     预导入又把它当作 ``__main__`` 复载，导致 Registrar isinstance 失败），因而不
#     依赖构建机绝对路径、不产生模块复载，换名/移动后仍可运行（构建完成原子换名后
#     实际执行 ``--version`` 与 ``--help`` 冒烟）。
#   * release 根携带启动授权（S7-05A）复验所需的最小只读基线：``.git/HEAD``
#     （detached 当前 commit）与 ``commerce-ops/uv.lock``（源码锁副本），保证
#     RuntimeBindingProbe 以 release 根为 repo_root 时可在复制后复算
#     source_commit / deps_lock_sha。
#   * 部署资产（install.sh / README.md / env / units / caddy）复制到
#     release/share/deploy；构建在同一父目录隐藏 staging 完成，成功后原子 rename，
#     任何失败清理 staging 与半成品输出。
#   * 本脚本**绝不读取** workspace / secrets / state / .env 等敏感或运行态内容：
#     release 内容只来自干净基线下的源码树（经 uv 构建）、部署资产目录与 uv.lock。
#   * 网络：frozen 安装与本地路径依赖 wheel 构建需要构建机可访问包索引
#     （生产数据/写门禁不受影响）。
#
# 用法：
#   build-release.sh [--ui react|legacy] <绝对输出目录>
#
# 退出码（与部署 CLI 约定一致）：0 成功；1 前置/构建/冒烟失败；2 用法错误；
# 3 目标目录配置错误。
set -Eeuo pipefail

PROG="$(basename "$0")"
# 本脚本所在 = deploy/commerce-ops；仓库根 = 其上两级
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -P "${SCRIPT_DIR}/../.." && pwd)"

readonly COMMERCE_OPS_DIR="commerce-ops"
readonly LOCK_REL="commerce-ops/uv.lock"
readonly WRAPPER_REL="venv/bin/commerce-ops"
readonly VENV_PYTHON_VERSION="3.12"  # pyproject requires-python >=3.12,<3.13

OUT_DIR=""
UI_TYPE="legacy"
STAGING=""
SMOKE_TMP=""
BUILD_SOURCE=""
FRONTEND_STAGE=""
UV_PROJECT_ROOT=""

usage() {
  cat <<EOF
用法：$PROG [--ui react|legacy] <绝对输出目录>

从当前仓库的干净 Git 基线构建可迁移 release（S7-01ag）：

  1) uv frozen / no-dev / no-editable 安装 commerce-ops/uv.lock，
     本地路径依赖实体装入 release/venv；
  2) venv/bin/commerce-ops 改写为位置无关 POSIX shell wrapper（移动后可运行）；
  3) 复制部署资产到 release/share/deploy；
  4) release 根写入最小只读基线：.git/HEAD（detached commit）与
     commerce-ops/uv.lock（RuntimeBindingProbe 复算 source_commit/deps_lock_sha）；
  5) 若基线跟踪 React package-lock.json：在隔离临时源码副本执行 npm ci / build，
     将 manifest 与 assets 加入 commerce-ops wheel（Node/npm 仅构建时需要）；
  6) 同父目录 staging 构建 → 原子 rename → 实际执行 --version 与 --help 冒烟。

前置：仓库根含 .git 与 commerce-ops/uv.lock；Git 工作树干净（无 tracked 修改 /
未跟踪文件）；构建机可用 git / uv / python 3.12（uv 经 frozen 安装可从索引取 wheel）。
若 tracked commerce-ops/frontend/package-lock.json 存在，还需构建时 Node.js / npm。

拒绝：相对输出目录、符号链接目标、已存在非空目标、dirty 基线、缺 uv/锁文件。
绝不读取 workspace / secrets / state / .env。

退出码：0 成功 / 1 前置、构建或冒烟失败 / 2 用法错误 / 3 目标目录配置错误。
EOF
}

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

cleanup() {
  if [[ -n "$STAGING" && -e "$STAGING" ]]; then
    rm -rf "$STAGING" 2>/dev/null || true
  fi
  if [[ -n "$SMOKE_TMP" && -e "$SMOKE_TMP" ]]; then
    rm -rf "$SMOKE_TMP" 2>/dev/null || true
  fi
  if [[ -n "$BUILD_SOURCE" && -e "$BUILD_SOURCE" ]]; then
    rm -rf "$BUILD_SOURCE" 2>/dev/null || true
  fi
  if [[ -n "$FRONTEND_STAGE" && -e "$FRONTEND_STAGE" ]]; then
    rm -rf "$FRONTEND_STAGE" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# 参数解析（用法错误退出 2）
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --ui)
      [[ $# -ge 2 ]] || { printf '用法错误：--ui 需要 react 或 legacy\n' >&2; exit 2; }
      case "$2" in react|legacy) UI_TYPE="$2" ;; *) printf '用法错误：未知 UI 类型 %s\n' "$2" >&2; exit 2 ;; esac
      shift 2 ;;
    /*)
      [[ -z "$OUT_DIR" ]] || { printf '用法错误：只能指定一个输出目录\n' >&2; exit 2; }
      OUT_DIR="$1"
      shift ;;
    *) printf '用法错误：未知参数或输出目录不是绝对路径：%s\n' "$1" >&2; exit 2 ;;
  esac
done
if [[ -z "$OUT_DIR" ]]; then
  printf '用法错误：缺少输出目录参数（必须是绝对路径）\n' >&2
  exit 2
fi

# ---------------------------------------------------------------------------
# 前置校验（失败退出 1）
# ---------------------------------------------------------------------------
if ! command -v git >/dev/null 2>&1; then
  die "前置失败：git 不可用（需要解析干净基线提交）"
fi
if ! command -v uv >/dev/null 2>&1; then
  die "前置失败：uv 不可用（需要 frozen 安装 release venv；请先安装 uv）"
fi
if [[ ! -e "$REPO_ROOT/.git" ]]; then
  die "前置失败：仓库缺少 .git（无法解析基线提交）"
fi
if [[ -L "$REPO_ROOT/$LOCK_REL" || ! -f "$REPO_ROOT/$LOCK_REL" || ! -s "$REPO_ROOT/$LOCK_REL" ]]; then
  die "前置失败：$LOCK_REL 缺失、为空或为符号链接"
fi
if [[ ! -f "$REPO_ROOT/$COMMERCE_OPS_DIR/pyproject.toml" ]]; then
  die "前置失败：$COMMERCE_OPS_DIR/pyproject.toml 缺失"
fi
if ! git -C "$REPO_ROOT" rev-parse --verify HEAD >/dev/null 2>&1; then
  die "前置失败：无法解析仓库 HEAD"
fi
PORCELAIN="$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null || true)"
if [[ -n "$PORCELAIN" ]]; then
  die "前置失败：Git 基线不干净（存在未提交/未跟踪变更；release 只从干净基线构建）"
fi

# React 前端仅在锁文件属于干净 Git 基线时启用。Node/npm 只作为构建时工具，
# 任何安装依赖和编译都发生在归档副本，不写入当前源码工作树。
FRONTEND_ENABLED=0
if [[ "$UI_TYPE" = "react" ]] && git -C "$REPO_ROOT" ls-files --error-unmatch "$COMMERCE_OPS_DIR/frontend/package-lock.json" >/dev/null 2>&1; then
  FRONTEND_ENABLED=1
  if [[ ! -f "$REPO_ROOT/$COMMERCE_OPS_DIR/frontend/package.json" || \
        ! -f "$REPO_ROOT/$COMMERCE_OPS_DIR/frontend/scripts/stage-build.mjs" ]]; then
    die "前置失败：React 前端缺少 package.json 或 scripts/stage-build.mjs"
  fi
  if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
    die "前置失败：React release 构建需要 Node.js 与 npm（仅构建时使用）"
  fi
fi
if [[ "$UI_TYPE" = "react" && "$FRONTEND_ENABLED" != "1" ]]; then
  die "前置失败：React release 需要 tracked frontend/package-lock.json"
fi

# ---------------------------------------------------------------------------
# 目标目录校验（配置错误退出 3）
# ---------------------------------------------------------------------------
if [[ -L "$OUT_DIR" ]]; then
  printf '配置错误：输出目录不得是符号链接（拒绝别名目标）\n' >&2
  exit 3
fi
if [[ -e "$OUT_DIR" ]]; then
  if [[ ! -d "$OUT_DIR" ]]; then
    printf '配置错误：输出路径已存在但不是目录\n' >&2
    exit 3
  fi
  if [[ -n "$(find "$OUT_DIR" -mindepth 1 -print -quit 2>/dev/null)" ]]; then
    printf '配置错误：输出目录已存在且非空（拒绝覆盖既有内容）\n' >&2
    exit 3
  fi
  rmdir "$OUT_DIR" || {
    printf '配置错误：无法清理已存在的空输出目录\n' >&2
    exit 3
  }
fi
OUT_PARENT="$(dirname "$OUT_DIR")"
mkdir -p "$OUT_PARENT" || die "构建失败：无法创建输出目录父级 $OUT_PARENT"
STAGING="${OUT_PARENT}/.$(basename "$OUT_DIR").staging.$$"
if [[ -e "$STAGING" ]]; then
  rm -rf "$STAGING"
fi

# ---------------------------------------------------------------------------
# 构建（全部写入 staging；任何失败由 EXIT trap 清理）
# ---------------------------------------------------------------------------
HEAD_SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
if [[ ${#HEAD_SHA} -ne 40 && ${#HEAD_SHA} -ne 64 ]]; then
  die "构建失败：HEAD 不是合法提交哈希"
fi
case "$HEAD_SHA" in
  *[!0-9a-fA-F]*)
    die "构建失败：HEAD 不是合法提交哈希"
    ;;
esac

mkdir -p "$STAGING"

# Both UI modes build only from the same tracked Git snapshot so ignored frontend
# leftovers cannot leak into a legacy wheel. React's npm work also stays isolated.
BUILD_SOURCE="$(mktemp -d "${TMPDIR:-/tmp}/commerce-ops-build-source.XXXXXX")" || \
  die "构建失败：无法创建隔离源码副本"
if ! git -C "$REPO_ROOT" archive --format=tar HEAD | tar -xf - -C "$BUILD_SOURCE"; then
  die "构建失败：无法从 Git 基线创建隔离源码副本"
fi
UV_PROJECT_ROOT="$BUILD_SOURCE"
if [[ "$UI_TYPE" = "react" ]]; then
  FRONTEND_DIR="$BUILD_SOURCE/$COMMERCE_OPS_DIR/frontend"
  FRONTEND_STAGE="$(mktemp -d "${TMPDIR:-/tmp}/commerce-ops-react-assets.XXXXXX")" || \
    die "构建失败：无法创建 React 资产临时目录"
  if ! (cd "$FRONTEND_DIR" && npm_config_cache="$BUILD_SOURCE/.npm-cache" npm ci); then
    die "构建失败：npm ci 未成功（临时源码与资产目录已清理）"
  fi
  if ! (cd "$FRONTEND_DIR" && npm_config_cache="$BUILD_SOURCE/.npm-cache" npm run build); then
    die "构建失败：React 前端编译未成功（临时源码与资产目录已清理）"
  fi
  if ! (cd "$FRONTEND_DIR" && node scripts/stage-build.mjs "$FRONTEND_STAGE"); then
    die "构建失败：React 资产暂存未成功（临时源码与资产目录已清理）"
  fi
  if [[ ! -s "$FRONTEND_STAGE/manifest.json" || ! -d "$FRONTEND_STAGE/assets" ]] || \
     [[ -z "$(find "$FRONTEND_STAGE/assets" -type f -print -quit 2>/dev/null)" ]]; then
    die "构建失败：React 资产暂存缺少 manifest.json 或 assets 文件"
  fi
  FRONTEND_PACKAGE_DIR="$UV_PROJECT_ROOT/$COMMERCE_OPS_DIR/src/commerce_ops/web/static/frontend"
  mkdir -p "$FRONTEND_PACKAGE_DIR"
  cp -a "$FRONTEND_STAGE/manifest.json" "$FRONTEND_STAGE/assets" "$FRONTEND_PACKAGE_DIR/"
fi

# The immutable Python package marker is covered by the release wheel and cannot be
# changed by runtime environment variables. Write only in the isolated build source.
if [[ "$UI_TYPE" = "react" ]]; then
  printf '"""Build-time UI release identity."""\n\nUI_RELEASE_TYPE = "react"\nif UI_RELEASE_TYPE not in {"react", "legacy"}:\n    raise RuntimeError("invalid UI release type")\n' \
    > "$UV_PROJECT_ROOT/$COMMERCE_OPS_DIR/src/commerce_ops/web/ui_release.py"
fi
UI_MARKER_SHA="$(shasum -a 256 "$UV_PROJECT_ROOT/$COMMERCE_OPS_DIR/src/commerce_ops/web/ui_release.py" | cut -d ' ' -f 1)"
FRONTEND_MANIFEST_SHA="none"
if [[ "$UI_TYPE" = "react" ]]; then
  FRONTEND_MANIFEST_SHA="$(shasum -a 256 "$UV_PROJECT_ROOT/$COMMERCE_OPS_DIR/src/commerce_ops/web/static/frontend/manifest.json" | cut -d ' ' -f 1)"
fi
cat > "$STAGING/ui-release.json" <<EOF
{"ui_type":"$UI_TYPE","source_commit":"$HEAD_SHA","marker_sha256":"$UI_MARKER_SHA","frontend_manifest_sha256":"$FRONTEND_MANIFEST_SHA"}
EOF

# 1) venv（--python 3.12 == pyproject requires-python >=3.12,<3.13）
if ! uv venv --python "$VENV_PYTHON_VERSION" "$STAGING/venv"; then
  die "构建失败：uv venv 未成功（staging 已清理）"
fi

# 2) frozen / no-dev / no-editable 安装（本地路径依赖实体装入 release/venv）
if ! VIRTUAL_ENV="$STAGING/venv" uv sync \
  --project "$UV_PROJECT_ROOT/$COMMERCE_OPS_DIR" \
  --active \
  --frozen \
  --no-dev \
  --no-editable; then
  die "构建失败：uv sync frozen 安装未成功（staging 已清理）"
fi

# 编译和 wheel 安装已经完成，移除 React 的临时源码、npm 缓存与中转资产。
if [[ -n "$BUILD_SOURCE" && -e "$BUILD_SOURCE" ]]; then
  rm -rf "$BUILD_SOURCE"
  BUILD_SOURCE=""
fi
if [[ -n "$FRONTEND_STAGE" && -e "$FRONTEND_STAGE" ]]; then
  rm -rf "$FRONTEND_STAGE"
  FRONTEND_STAGE=""
fi

# 3) 改写 venv 控制台脚本为位置无关 wrapper（uv 生成的脚本带 staging 绝对
#    shebang，换名后会失效；wrapper 运行时从自身位置解析 venv python）。
#    与 uv/setuptools 生成的 console script 语义一致：**只导入一次** canonical
#    ``commerce_ops.cli.main`` 并调用 ``main``，绝不用 ``python -m``（``-m`` 会先
#    包级预导入又把模块当作 ``__main__`` 复载，触发 Registrar isinstance 失败）。
cat > "$STAGING/$WRAPPER_REL" <<'WRAPPER_EOF'
#!/usr/bin/env bash
# Commerce Ops 可迁移 venv 入口（S7-01ag）。
# 运行时从自身位置解析 venv/bin/python，用 python -c 只导入一次 canonical
# commerce_ops.cli.main 模块并调用 main()（与 uv/setuptools 生成的 console script
# 语义一致；模块级复载会破坏 Registrar isinstance）。argv/退出码原样透传，release
# 目录可整体移动/复制到任意绝对路径（如 /opt/commerce-ops）。
set -u
_SELF="$0"
case "$_SELF" in
  */*) ;;
  *) _SELF="$(command -v -- "$_SELF" 2>/dev/null || printf '%s' "$_SELF")" ;;
esac
_SELF_DIR="$(cd -P -- "$(dirname -- "$_SELF")" 2>/dev/null && pwd)" || {
  printf '%s\n' "commerce-ops: 无法解析 wrapper 自身位置" >&2
  exit 1
}
_VENV_PY="$_SELF_DIR/python"
if [ ! -x "$_VENV_PY" ]; then
  printf '%s\n' "commerce-ops: venv python 不存在或不可执行" >&2
  exit 1
fi
exec "$_VENV_PY" -c 'import sys
from commerce_ops.cli.main import main
sys.argv[0] = "commerce-ops"
raise SystemExit(main())' "$@"
WRAPPER_EOF
chmod 0755 "$STAGING/$WRAPPER_REL"

# stdio 入口同样需要在 staging 改名及部署复制后可用。
sed -e 's/from commerce_ops.cli.main import main/from commerce_ops.cli.mcp_stdio import main/' \
    -e 's/sys.argv\[0\] = "commerce-ops"/sys.argv[0] = "commerce-ops-mcp"/' \
    "$STAGING/$WRAPPER_REL" > "$STAGING/$WRAPPER_REL-mcp"
chmod 0755 "$STAGING/$WRAPPER_REL-mcp"
"$STAGING/$WRAPPER_REL-mcp" --help | grep -q -- '--token-file' || die "MCP stdio 入口校验失败"

# 4) 部署资产副本（release/share/deploy；与 REQUIRED_ASSETS 布局一致）
mkdir -p "$STAGING/share/deploy"
cp -a "$SCRIPT_DIR/install.sh" "$SCRIPT_DIR/README.md" "$SCRIPT_DIR/verify-ui-release.py" "$STAGING/share/deploy/"
cp -a "$SCRIPT_DIR/env" "$SCRIPT_DIR/units" "$SCRIPT_DIR/caddy" "$STAGING/share/deploy/"

# 5) 最小只读基线：.git/HEAD（detached 当前 commit）与 commerce-ops/uv.lock
mkdir -p "$STAGING/.git" "$STAGING/commerce-ops"
printf '%s\n' "$HEAD_SHA" > "$STAGING/.git/HEAD"
chmod 0444 "$STAGING/.git/HEAD"
chmod 0755 "$STAGING/.git"
cp -a "$REPO_ROOT/$LOCK_REL" "$STAGING/commerce-ops/uv.lock"

if ! python3 "$SCRIPT_DIR/verify-ui-release.py" "$STAGING" --expected-ui "$UI_TYPE"; then
  die "构建失败：UI release 清单校验未通过"
fi
chmod 0444 "$STAGING/commerce-ops/uv.lock"

# ---------------------------------------------------------------------------
# 原子换名（同父目录 rename；成功后 EXIT trap 不再清理 staging）
# ---------------------------------------------------------------------------
if ! mv "$STAGING" "$OUT_DIR"; then
  die "构建失败：staging 原子换名失败"
fi
STAGING=""

# ---------------------------------------------------------------------------
# 冒烟：原子换名后实际执行 --version 与 --help，证明 release 移动后仍可运行。
# 两者必须 exit 0、stdout 非空、stderr 无 RuntimeWarning/Traceback；任一失败
# 删除输出并非零退出。
# ---------------------------------------------------------------------------
SMOKE_TMP="$(mktemp -d "${OUT_PARENT}/.commerce-ops-smoke.$$.XXXXXX")" || {
  rm -rf "$OUT_DIR" 2>/dev/null || true
  die "构建失败：无法创建冒烟临时目录（输出目录已清理）"
}
SMOKE_TEXT=""
for _cmd in --version --help; do
  _out_file="$SMOKE_TMP/stdout"
  _err_file="$SMOKE_TMP/stderr"
  if ! "$OUT_DIR/$WRAPPER_REL" "$_cmd" > "$_out_file" 2> "$_err_file"; then
    rm -rf "$OUT_DIR" 2>/dev/null || true
    die "构建失败：$_cmd 冒烟退出非零（release 不可运行；输出目录已清理）"
  fi
  if [[ ! -s "$_out_file" ]]; then
    rm -rf "$OUT_DIR" 2>/dev/null || true
    die "构建失败：$_cmd 冒烟 stdout 为空（输出目录已清理）"
  fi
  if grep -Eq 'Traceback|RuntimeWarning' "$_err_file"; then
    rm -rf "$OUT_DIR" 2>/dev/null || true
    die "构建失败：$_cmd 冒烟 stderr 出现 RuntimeWarning/Traceback（输出目录已清理）"
  fi
  SMOKE_TEXT="${SMOKE_TEXT}$(tr '\n' ' ' < "$_out_file") $_cmd"$'\n'
done

printf 'release 构建完成：%s\n' "$OUT_DIR"
printf '冒烟（--version / --help）：\n%s' "$SMOKE_TEXT"
exit 0
