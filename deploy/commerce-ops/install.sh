#!/usr/bin/env bash
# Commerce Ops Platform 一键部署引导（install.sh）——唯一 shell bootstrap（S7-01 骨架）。
#
# 角色与边界（对齐 plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md §4.1/§4.4）：
#   * 本脚本是部署链路上唯一的 shell 入口；模板渲染、目录/权限矩阵、幂等与回滚的
#     权威实现都在 Python 侧（commerce_ops.cli.deploy_assets 渲染/preflight 内核 +
#     `commerce-ops deploy` 生命周期命令），本脚本**不重复实现**任何渲染或状态逻辑。
#   * 引导顺序（runbook）：本脚本完成前置校验并把安装语义交棒给已安装的
#     `commerce-ops deploy install`；首次部署顺序固定为
#     install → user add（≥1 启用用户）→ apply，任何阶段都不生成绕过认证的站点配置。
#   * S7-01ag：提供 --release-dir 时，本脚本在任何复制/系统动作/交棒之前做只读
#     的 release 可迁移布局预检（位置无关 wrapper、venv python、share/deploy、
#     最小 .git/HEAD、commerce-ops/uv.lock 均存在且安全）；旧式绝对 shebang /
#     缺基线的伪 release 受控拒绝（exit 3）。权威安装语义仍唯一在 Python 侧。
#   * 本脚本绝不：读取/写入 secrets 根、改写既有 env/users.caddy、改动系统内其它
#     既有服务面、在缺少 CLI 时半程置备并谎称成功。
#   * 退出码与统一 CLI 对齐：0=成功；1=前置/运行态失败；2=用法错误；3=配置错误。
#     （release 布局非法 → 3，与 Python 侧 configuration_error 一致。）
#
# 用法：
#   install.sh --release-dir <DIR> [--env-file <FILE>] [--dry-run] [--help]
#   --release-dir：待安装 release 目录（含 venv 与 share/deploy 资产；首次安装必需）。
#   --env-file   ：管理员提供的完整 env 覆盖文件（非敏感键集；缺省用模板默认+占位符）。
#   --dry-run    ：只打印计划动作，不执行任何写操作、不要求 root。
set -Eeuo pipefail

readonly PROG="$(basename "$0")"

# 部署默认（与 deploy_assets 常量一致；只作为诊断与提示使用，不在此实现安装）。
readonly RELEASE_BIN_DEFAULT="/opt/commerce-ops/venv/bin/commerce-ops"
readonly CADDY_BIN_DEFAULT="/usr/bin/caddy"

RELEASE_DIR=""
ENV_FILE=""
DRY_RUN=0

usage() {
  cat <<EOF
用法：$PROG --release-dir <DIR> [--env-file <FILE>] [--dry-run] [--help]

Commerce Ops Platform 一键部署引导（唯一 shell bootstrap，S7-01）。

选项：
  --release-dir <DIR>  待安装 release 目录（含 venv 与 share/deploy 部署资产；
                       S7-01ag：要求位置无关 wrapper、venv python、share/deploy、
                       最小 .git/HEAD 与 commerce-ops/uv.lock，伪 release 拒绝）
  --env-file <FILE>    管理员提供的完整 env 覆盖文件（非敏感键集）
  --dry-run            只打印将执行的动作，不落盘、不创建用户、不调用 systemctl
  -h, --help           显示本帮助

退出码：0 成功 / 1 前置或运行态失败 / 2 用法错误 / 3 配置错误
（release 布局非法亦为 3）。
EOF
}

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

# --release-dir 的 release 可迁移布局预检（只读；S7-01ag）-----------------------
# 在任何复制/系统动作/交棒之前要求：位置无关 wrapper、venv python、share/deploy、
# 最小 .git/HEAD、commerce-ops/uv.lock 均存在且安全；旧式绝对解释器 shebang /
# 缺基线的伪 release 受控拒绝（exit 3）。本函数只读文件系统，零写副作用；
# 合法启动器白名单与 Python 侧 deploy 校验一致（其它绝对解释器即旧式形态）。
check_release_layout() {
  local rel="$1"
  if [[ -L "$rel" ]]; then
    printf '配置错误：--release-dir 不得是符号链接（安全边界，拒绝别名目标）\n' >&2
    return 3
  fi
  if [[ ! -d "$rel" ]]; then
    printf '配置错误：--release-dir 指向的目录不存在\n' >&2
    return 3
  fi
  if [[ -L "$rel/venv" || ! -d "$rel/venv" || -L "$rel/venv/bin" || ! -d "$rel/venv/bin" ]]; then
    printf '配置错误：release 缺少真实 venv/bin 目录（拒绝符号链接 / 伪 release）\n' >&2
    return 3
  fi
  local cli="$rel/venv/bin/commerce-ops"
  if [[ -L "$cli" || ! -f "$cli" || ! -x "$cli" ]]; then
    printf '配置错误：release 缺少可执行的 venv/bin/commerce-ops wrapper\n' >&2
    return 3
  fi
  # 首行 shebang：位置无关 wrapper 要求；其它绝对解释器即旧式绝对 shebang。
  local first="" launcher="" iprog=""
  IFS= read -r first < "$cli" || true
  case "$first" in
    '#!'*) launcher="${first#\#!}" ;;
    *)
      printf '配置错误：release wrapper 缺少 shebang 首行\n' >&2
      return 3
      ;;
  esac
  if [[ "$launcher" == /* ]]; then
    iprog="${launcher%%[[:space:]]*}"
    case "$iprog" in
      /usr/bin/env|/bin/sh|/usr/bin/sh|/bin/bash|/usr/bin/bash|/usr/bin/dash|/bin/dash) ;;
      *)
        printf '配置错误：release wrapper 为旧式绝对解释器 shebang（拒绝不可迁移 release）\n' >&2
        return 3
        ;;
    esac
  fi
  # venv python：允许指向真实解释器的符号链接（uv venv 形态）；拒绝缺失/目录/断链。
  local py="$rel/venv/bin/python"
  if [[ -d "$py" || ! -e "$py" || ! -x "$py" ]]; then
    printf '配置错误：release 缺少可执行的 venv/bin/python\n' >&2
    return 3
  fi
  if [[ -L "$rel/share/deploy" || ! -d "$rel/share/deploy" ]]; then
    printf '配置错误：release 缺少 share/deploy 部署资产目录\n' >&2
    return 3
  fi
  if [[ -L "$rel/.git" || ! -d "$rel/.git" ]]; then
    printf '配置错误：release 缺少 .git 基线目录\n' >&2
    return 3
  fi
  if [[ -L "$rel/.git/HEAD" || ! -f "$rel/.git/HEAD" || ! -s "$rel/.git/HEAD" ]]; then
    printf '配置错误：release 缺少最小只读基线 .git/HEAD\n' >&2
    return 3
  fi
  if [[ -L "$rel/commerce-ops/uv.lock" || ! -f "$rel/commerce-ops/uv.lock" || ! -s "$rel/commerce-ops/uv.lock" ]]; then
    printf '配置错误：release 缺少依赖锁基线 commerce-ops/uv.lock\n' >&2
    return 3
  fi
  return 0
}

# -- 参数解析（用法错误退出 2）------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --release-dir)
      [[ $# -ge 2 ]] || { printf '用法错误：--release-dir 需要参数\n' >&2; exit 2; }
      RELEASE_DIR="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -ge 2 ]] || { printf '用法错误：--env-file 需要参数\n' >&2; exit 2; }
      ENV_FILE="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      printf '用法错误：未知参数 %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

if [[ -n "$ENV_FILE" ]]; then
  if [[ -L "$ENV_FILE" ]]; then
    printf '配置错误：--env-file 不得是符号链接（安全边界，拒绝别名目标）\n' >&2
    exit 3
  fi
  if [[ ! -f "$ENV_FILE" ]]; then
    printf '配置错误：--env-file 指向的文件不存在或不是普通文件\n' >&2
    exit 3
  fi
fi
if [[ -n "$RELEASE_DIR" ]]; then
  # S7-01ag：完整 release 可迁移布局预检（只读；含符号链接/目录存在性检查）。
  check_release_layout "$RELEASE_DIR"
fi

# -- root 门禁（特权命令非 root 拒绝，退出 1；--dry-run 不要求 root）------------
if [[ $DRY_RUN -eq 0 && "$(id -u)" -ne 0 ]]; then
  die "本命令需以 root 执行（部署类特权命令非 root 拒绝并退出 1）；如需预览请加 --dry-run"
fi

# -- 只读前置诊断（信息性；硬校验由 `commerce-ops deploy install` 的 preflight 执行）
diagnose_prereqs() {
  printf -- '-- 前置检查（只读诊断）--\n'
  if command -v python3.12 >/dev/null 2>&1; then
    printf '  python3.12：可用\n'
  else
    printf '  python3.12：未找到（release 安装需要）\n'
  fi
  if command -v uv >/dev/null 2>&1; then
    printf '  uv：可用\n'
  else
    printf '  uv：未找到（release 安装需要）\n'
  fi
  local caddy_bin="${CADDY_BIN:-$CADDY_BIN_DEFAULT}"
  if [[ -x "$caddy_bin" ]]; then
    printf '  caddy（%s）：可用\n' "$caddy_bin"
  else
    printf '  caddy（%s）：未找到或不可执行\n' "$caddy_bin"
  fi
}

# -- 定位可交棒的统一 CLI（发现后交棒，语义唯一在 Python 侧）--------------------
# 候选顺序：显式 COMMERCE_OPS_CLI → 显式 --release-dir 自带 venv（全新机器主路径）
# → 已安装默认 /opt/commerce-ops/venv → PATH。
find_cli() {
  local release_cli=""
  if [[ -n "$RELEASE_DIR" ]]; then
    release_cli="$RELEASE_DIR/venv/bin/commerce-ops"
  fi
  if [[ -n "${COMMERCE_OPS_CLI:-}" && -x "${COMMERCE_OPS_CLI}" ]]; then
    printf '%s\n' "$COMMERCE_OPS_CLI"
    return 0
  fi
  if [[ -n "$release_cli" && -x "$release_cli" ]]; then
    printf '%s\n' "$release_cli"
    return 0
  fi
  if [[ -x "$RELEASE_BIN_DEFAULT" ]]; then
    printf '%s\n' "$RELEASE_BIN_DEFAULT"
    return 0
  fi
  if command -v commerce-ops >/dev/null 2>&1; then
    command -v commerce-ops
    return 0
  fi
  return 1
}

print_runbook() {
  printf -- '-- 首次部署顺序（runbook，防鸡生蛋）--\n'
  printf '  1) 本脚本（install.sh）前置校验后交棒 `commerce-ops deploy install`：\n'
  printf '     创建 commerce-ops 专用用户/目录与权限、原子安装 release 到 /opt/commerce-ops、\n'
  printf '     落盘 env（仅当不存在）、初始化数据根与 schema（只读模式）、渲染候选配置；\n'
  printf '  2) `commerce-ops user add <username> --role <role>`：创建首个启用用户，\n'
  printf '     生成 users.caddy 并对候选组合 validate（Caddy 未 active 不 reload，记 pending_apply）；\n'
  printf '  3) `commerce-ops deploy apply`：preflight 通过后 enable+start 三单元并冒烟。\n'
  printf '  任何阶段都不生成绕过认证的临时站点配置。\n'
}

# -- 主流程 -------------------------------------------------------------------
# find_cli 失败原因提示（按场景给出可执行的下一步）。
no_cli_hint() {
  printf '未找到可交棒的 commerce-ops CLI。'
  if [[ -n "$RELEASE_DIR" ]]; then
    printf '已在 --release-dir 内查找 %s，未找到可执行文件；\n' "$RELEASE_DIR/venv/bin/commerce-ops"
    printf '请确认 release 目录包含 venv（venv/bin/commerce-ops 存在且可执行）。\n'
  else
    printf '未提供 --release-dir 且系统未安装 CLI（默认 %s）。\n' "$RELEASE_BIN_DEFAULT"
    printf '全新机器请显式提供 --release-dir <含 venv/bin/commerce-ops 的 release 目录>。\n'
  fi
}

CLI=""
if ! CLI="$(find_cli)"; then
  if [[ $DRY_RUN -eq 1 ]]; then
    # --dry-run：只打印计划，不落盘、不创建用户、不调用 systemctl。
    printf -- '-- 计划动作（dry-run，不执行任何写操作）--\n'
    printf '  '
    no_cli_hint
    diagnose_prereqs
    print_runbook
    printf -- '-- 结束（dry-run，无任何改动）--\n'
    exit 0
  fi
  printf '前置失败：' >&2
  no_cli_hint >&2
  printf '本脚本不做半程置备以免与部署语义分叉。\n' >&2
  exit 1
fi

if [[ $DRY_RUN -eq 1 ]]; then
  printf -- '-- 计划动作（dry-run，不执行任何写操作）--\n'
  printf '  将交棒给：%s deploy install' "$CLI"
  [[ -n "$RELEASE_DIR" ]] && printf ' --release-dir %s' "$RELEASE_DIR"
  [[ -n "$ENV_FILE" ]] && printf ' --env-file %s' "$ENV_FILE"
  printf '\n'
  diagnose_prereqs
  print_runbook
  printf -- '-- 结束（dry-run，无任何改动）--\n'
  exit 0
fi

# 交棒：所有安装语义（用户/目录/权限、原子 release 安装、env 落盘、schema 初始化、
# 候选渲染与 preflight）统一由 `commerce-ops deploy install` 实现并审计。
printf '交棒给：%s deploy install' "$CLI" >&2
args=(deploy install)
[[ -n "$RELEASE_DIR" ]] && args+=(--release-dir "$RELEASE_DIR")
[[ -n "$ENV_FILE" ]] && args+=(--env-file "$ENV_FILE")
printf '\n' >&2
exec "$CLI" "${args[@]}"
