#!/usr/bin/env python3
"""Git 边界安全扫描器（S0-01）。

只使用 Python 3.10+ 标准库：
- preview ROOT：输出通过扫描的候选文件相对路径；stderr 给出 violation 摘要，
  有 violation 时退出码非零。
- check ROOT：扫描 ROOT 下的候选文件，发现 violation 退出码非零；
  支持 --json。

设计原则：
- 与根 .gitignore 的排除语义保持一致（维护明确的 deny segment/name/prefix/suffix 集合），
  不实现完整 gitignore 解析器。
- 被排除路径/文件绝不打开、绝不列入候选。
- 任何 symlink 默认拒绝；权限错误、无法判定、路径逃逸都视为 violation（fail closed）。
- root 先 lstat：root symlink、不存在、非目录、realpath 异常分别 fail closed，不遍历。
- 候选文件按二进制读取：含 NUL 报 binary-content，否则 strict UTF-8 解码，
  失败报 decode-error；violation 绝不回显文件内容。
- 输出只包含 path/rule/line，不包含疑似 secret 原值。
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import stat
import sys
import tokenize


MAX_FILE_BYTES = 5 * 1024 * 1024

# 与根 .gitignore 对齐的 deny 集合。段名同时覆盖目录与文件名。
DENY_SEGMENT_NAMES = frozenset(
    {
        # 敏感与运行态
        "workspace",
        "state",
        "secrets",
        "secret",
        "exports",
        "experiments",
        "experiment",
        "agent-runs",
        # 认证/工具目录
        ".aws",
        ".ssh",
        ".gnupg",
        ".kube",
        # 日志
        "logs",
        # 版本控制元数据与工具运行态
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        ".tox",
        ".nox",
        ".idea",
        ".vscode",
        ".superpowers",
        ".codex",
        ".agents",
        # 备份与归档目录
        "archive",
        "backup",
        "backups",
        # 构建产物
        "dist",
        "build",
        "eggs",
        ".eggs",
        "htmlcov",
    }
)

DENY_FILE_NAMES = frozenset(
    {
        # 系统文件
        ".ds_store",
        "thumbs.db",
        "desktop.ini",
        # 认证缓存与凭据载体
        ".netrc",
        "_netrc",
        ".pgpass",
        ".git-credentials",
        ".npmrc",
        ".pypirc",
        ".htpasswd",
        ".dockercfg",
        ".dockerconfigjson",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)

# 例如 .env、.env.local、.env.example、.env.template 默认一律忽略。
DENY_NAME_PREFIXES = frozenset({".env"})

# 显式 repo-relative deny 路径（相对扫描根，根锚定，等价 .gitignore 前导 '/'）。
# 命中该路径自身或其后代任一层整棵跳过，绝不打开内部文件。
# 用于已确认的本地临时 Mercado 类目快照，保持与根 .gitignore 逐字一致。
DENY_REPO_PREFIXES = frozenset(
    {
        "girls-briefs-pattern-variants",
        "mercado-ops/tool-src/MLC417852",
        "mercado-ops/tool-src/src/calzon-mujer-713",
    }
)

# Mirrors nested .gitignore files that keep only named source-safe files.
RUNTIME_LOCKDIR_ALLOWLIST = {
    "mercado-oauth-callback/runtime": frozenset({".gitignore", "README.md"}),
}

# 目录/文件名以 .egg-info 结尾（任意层级、任意大小写）直接排除，
# 与根 .gitignore 的 *.egg-info/ 语义对齐；不打开内部 PKG-INFO/SOURCES 等。
DENY_DIR_SUFFIX = ".egg-info"

DENY_FILE_SUFFIXES = frozenset(
    {
        # 日志
        "log",
        # 数据库
        "db",
        "db3",
        "sqlite",
        "sqlite3",
        "sqlitedb",
        "mdb",
        "accdb",
        "ldb",
        "sdb",
        # 密钥/证书
        "pem",
        "key",
        "p12",
        "pfx",
        "jks",
        "keystore",
        "ppk",
        # 备份与临时文件
        "bak",
        "backup",
        "old",
        "orig",
        "rej",
        "swp",
        "tmp",
        "temp",
        # 缓存/编译产物
        "pyc",
        "pyo",
        "pyd",
        "whl",
        "egg",
        # 图片媒体
        "png",
        "jpg",
        "jpeg",
        "jfif",
        "gif",
        "bmp",
        "tif",
        "tiff",
        "webp",
        "ico",
        "icns",
        "avif",
        "heic",
        "heif",
        "psd",
        "ai",
        "eps",
        "raw",
        "cr2",
        "cr3",
        "nef",
        "arw",
        "dng",
        "svg",
        "svgz",
        # 音频
        "mp3",
        "wav",
        "flac",
        "aac",
        "m4a",
        "ogg",
        "oga",
        "opus",
        "wma",
        # 视频
        "mp4",
        "mov",
        "mkv",
        "avi",
        "webm",
        "m4v",
        "flv",
        "wmv",
        "mpg",
        "mpeg",
        "3gp",
        "3g2",
    }
)

# 候选但无法安全做文本内容扫描的扩展名：fail closed，不打开、不列入候选。
DANGEROUS_SUFFIXES = frozenset(
    {
        "pdf",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "ppt",
        "pptx",
        "odt",
        "ods",
        "odp",
        "zip",
        "tar",
        "gz",
        "bz2",
        "xz",
        "7z",
        "rar",
        "zst",
        "exe",
        "dll",
        "so",
        "dylib",
        "o",
        "a",
        "lib",
        "class",
        "jar",
        "war",
        "woff",
        "woff2",
        "ttf",
        "otf",
        "eot",
        "bin",
        "wasm",
        "iso",
        "dmg",
        "img",
        "deb",
        "rpm",
    }
)

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)

_URL_CREDENTIAL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@]+:[^\s/@]+@")
_AWS_ACCESS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")

# 字面量赋值的占位值：整值（含安全定界）命中时不算凭据。
_PLACEHOLDER_VALUES = frozenset(
    {
        "test",
        "fake",
        "dummy",
        "example",
        "placeholder",
        "replace-me",
        "changeme",
        "not-a-real",
    }
)

_CREDENTIAL_ASSIGN_RE = re.compile(
    r"""(?ix)
    (?P<key>\b(?:
        api[_-]?key
        |api[_-]?token
        |access[_-]?key
        |access[_-]?token
        |auth[_-]?token
        |auth[_-]?password
        |client[_-]?secret
        |refresh[_-]?token
        |secret[_-]?key
        |private[_-]?key
        |password
        |passwd
        |pwd
        |token
        |secret
        |bearer
    )\b)
    \s*[:=]\s*
    (?:
        "(?P<dquote>[^"]{6,})"
        |'(?P<squote>[^']{6,})'
        |(?P<scalar>[^\s,;"'=(){}\[\]]{8,})
    )
    """
)

# 任意裸变量名的直接单/双引号字符串赋值：用于与变量名无关的高熵检测，
# 不要求变量名含 token/secret/password 等词。
_GENERIC_QUOTED_ASSIGN_RE = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9_])    # 名字前面不是标识符字符，避免匹配更大标识符的一段
    [A-Za-z_][A-Za-z0-9_]*
    \s*=\s*
    (?:
        "(?P<dquote>[^"]{6,})"
        |'(?P<squote>[^']{6,})'
    )
    """
)

_MIN_HIGH_ENTROPY_LENGTH = 24
_MIN_HIGH_ENTROPY_SCORE = 3.5


def _record(violations, path, rule, line=None):
    item = {"path": path, "rule": rule}
    if line is not None:
        item["line"] = line
    violations.append(item)


def _lockdir_relation(rel_path):
    """Return how a path relates to an allowlisted, otherwise ignored directory."""
    for lock_dir, allowed_files in RUNTIME_LOCKDIR_ALLOWLIST.items():
        if rel_path == lock_dir:
            return "root"
        if rel_path.startswith(lock_dir + "/"):
            child = rel_path[len(lock_dir) + 1 :]
            if "/" in child:
                return "denied"
            return "allowed" if child in allowed_files else "denied"
    return None


def _is_denied(rel_path, is_dir=False):
    """与 .gitignore 语义对齐：命中的路径整棵跳过，绝不打开。"""
    if _lockdir_relation(rel_path) == "denied":
        return True
    # 显式 repo-relative deny：仅精确命中的显式路径自身与其后代被排除，
    # 相似但不同的路径（后缀多字、邻近 id 等）不会被误伤；
    # 也不泛化为"无扩展名拒绝"，Makefile / PKG-INFO / scripts/agents/pi-task
    # 仍是合法候选。
    for prefix in DENY_REPO_PREFIXES:
        if rel_path == prefix or rel_path.startswith(prefix + "/"):
            return True
    parts = rel_path.split("/")
    for part in parts[:-1]:
        lowered = part.lower()
        if lowered.endswith(DENY_DIR_SUFFIX):
            # *.egg-info 目录（任意层级），先于其他判定整棵跳过。
            return True
        if lowered in DENY_SEGMENT_NAMES:
            return True
        if lowered.startswith(tuple(DENY_NAME_PREFIXES)):
            return True
    base = parts[-1].lower()
    if base.endswith(DENY_DIR_SUFFIX):
        return True
    if base in DENY_SEGMENT_NAMES:
        return True
    if base.startswith(tuple(DENY_NAME_PREFIXES)):
        return True
    if not is_dir:
        tokens = base.split(".")
        if any(token in DENY_FILE_SUFFIXES for token in tokens[1:]):
            return True
    if base in DENY_FILE_NAMES:
        return True
    if base.endswith("~"):
        return True
    if base.startswith("._"):
        return True
    return False


def _has_dangerous_extension(rel_path):
    base = rel_path.rsplit("/", 1)[-1]
    if "." not in base:
        return False
    extension = base.rsplit(".", 1)[1].lower()
    return extension in DANGEROUS_SUFFIXES


def _is_within_root(root_real, target_real):
    try:
        target_abs = os.path.abspath(target_real)
        return os.path.commonpath([root_real, target_abs]) == root_real
    except ValueError:
        return False


def _realpath(path):
    return os.path.realpath(path)


def _scan_directory(dir_path, root_real, rel_dir, files, violations):
    try:
        with os.scandir(dir_path) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except PermissionError:
        _record(violations, rel_dir or ".", "permission-denied")
        return
    except OSError:
        _record(violations, rel_dir or ".", "scan-error")
        return

    for entry in entries:
        name = entry.name
        rel = name if not rel_dir else rel_dir + "/" + name
        try:
            # symlink 判定必须先于 deny 名/危险后缀判定：
            # 名为 workspace、archive、photo.png 的 symlink 也必须报告，绝不跟随。
            if entry.is_symlink():
                _record(violations, rel, "symlink")
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if _is_denied(rel, is_dir=is_dir):
                continue
            if is_dir:
                _scan_directory(
                    os.path.join(dir_path, name),
                    root_real,
                    rel,
                    files,
                    violations,
                )
                continue
            if not entry.is_file(follow_symlinks=False):
                _record(violations, rel, "unsupported-entry")
                continue
            if entry.stat(follow_symlinks=False).st_size > MAX_FILE_BYTES:
                _record(violations, rel, "file-size-exceeded")
                continue
            if _has_dangerous_extension(rel):
                _record(violations, rel, "dangerous-extension")
                continue
            full_path = os.path.join(dir_path, name)
            if not _is_within_root(root_real, _realpath(full_path)):
                _record(violations, rel, "path-escape")
                continue
            with open(full_path, "rb") as fh:
                raw = fh.read()
        except PermissionError:
            _record(violations, rel, "permission-denied")
            continue
        except OSError:
            _record(violations, rel, "read-error")
            continue

        if b"\x00" in raw:
            _record(violations, rel, "binary-content")
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            _record(violations, rel, "decode-error")
            continue
        line_violations = _scan_content(content)
        if line_violations:
            for rule, line in line_violations:
                _record(violations, rel, rule, line)
        else:
            files.append(rel)


def _scan(root_path):
    root_abs = os.path.abspath(os.path.expanduser(root_path))
    files = []
    violations = []
    try:
        root_stat = os.lstat(root_abs)
    except FileNotFoundError:
        _record(violations, ".", "root-not-found")
    except PermissionError:
        _record(violations, ".", "permission-denied")
    except OSError:
        _record(violations, ".", "scan-error")
    else:
        if stat.S_ISLNK(root_stat.st_mode):
            _record(violations, ".", "root-symlink")
        elif not stat.S_ISDIR(root_stat.st_mode):
            _record(violations, ".", "root-not-directory")
        else:
            try:
                root_real = _realpath(root_abs)
            except OSError:
                _record(violations, ".", "root-realpath-error")
            else:
                _scan_directory(root_abs, root_real, "", files, violations)
    files.sort()
    violations.sort(
        key=lambda item: (item["path"], item.get("line") or 0, item["rule"])
    )
    return {"files": files, "violations": violations}


def _entropy(value):
    if not value:
        return 0.0
    counts = {}
    for char in value:
        counts[char] = counts.get(char, 0) + 1
    total = len(value)
    return -sum(
        (count / total) * math.log2(count / total) for count in counts.values()
    )


# 标识符段：字母/下划线开头，后接字母/数字/下划线。
_IDENT_SEGMENT = r"[A-Za-z_][A-Za-z0-9_]*"
# 点号限定的标识符链（module.attr / obj.field / SEC.token / response.access_token），
# 表示符号引用而非直接凭据字面量。
_DOTTED_QUALIFIED_RE = re.compile(
    r"\A" + _IDENT_SEGMENT + r"(?:\." + _IDENT_SEGMENT + r")+\Z"
)
_TRIPLE_QUOTES = ('"""', "'''")


def _is_triple_quoted(value):
    # tokenize 的 STRING 字面量可能带 r/b/u/f 前缀。
    raw = value
    while raw and raw[0] in "rRbBuUfF":
        raw = raw[1:]
    return raw.startswith(_TRIPLE_QUOTES)


def _in_documentation(ranges, line_index, column):
    for start_line, start_col, end_line, end_col in ranges:
        if line_index < start_line or line_index > end_line:
            continue
        if start_line == end_line:
            if start_col <= column <= end_col:
                return True
        elif line_index == start_line:
            if column >= start_col:
                return True
        elif line_index == end_line:
            if column <= end_col:
                return True
        else:
            return True
    return False


def _is_documentary_line(line):
    stripped = line.lstrip()
    return stripped.startswith(
        ("#", "//", "/*", "*", "<!--", "%", ";", '"""', "'''")
    )


def _plain_assignment_context(prev, group_stack):
    if prev is None or prev.type != tokenize.OP:
        return True
    op = prev.string
    if op == ".":
        # obj.password = "..." 仍是属性赋值位置，保留既有 password 扫描行为。
        return True
    if op in ("(", "["):
        # 函数调用关键字参数 / 下标访问上下文不是赋值语句。
        return False
    if op == ",":
        # 仅字面量容器（dict/set）内的键继续视为赋值键。
        return bool(group_stack) and group_stack[-1] == "{"
    if op in ("*", "**") and group_stack and group_stack[-1] == "(":
        return False
    return True


def _update_group_stack(op, group_stack):
    if op in "([{":
        group_stack.append(op)
        return
    if op in ")]}":
        closing = {")": "(", "]": "[", "}": "{"}.get(op)
        if closing is not None and group_stack and group_stack[-1] == closing:
            group_stack.pop()


def _assignment_lexer(content):
    """返回 (注释/三引号文档范围, 裸键赋值上下文映射)。"""
    ranges = []
    contexts = {}
    group_stack = []
    prev = None
    try:
        for token in tokenize.generate_tokens(io.StringIO(content).readline):
            if token.type == tokenize.COMMENT or (
                token.type == tokenize.STRING
                and _is_triple_quoted(token.string)
            ):
                ranges.append(
                    (
                        token.start[0] - 1,
                        token.start[1],
                        token.end[0] - 1,
                        token.end[1],
                    )
                )
            if token.type == tokenize.NAME:
                contexts[(token.start[0] - 1, token.start[1])] = (
                    _plain_assignment_context(prev, group_stack)
                )
            elif token.type == tokenize.OP:
                _update_group_stack(token.string, group_stack)
            if token.type in (
                tokenize.NAME,
                tokenize.NUMBER,
                tokenize.STRING,
                tokenize.OP,
            ):
                prev = token
    except Exception:
        # 无法按 Python 词法切分的内容退化为不屏蔽任何上下文。
        return [], {}
    return ranges, contexts


def _is_placeholder(value):
    return value.lower() in _PLACEHOLDER_VALUES


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_WHITESPACE_RE = re.compile(r"\s")


def _is_hex_only(value):
    return all(char in _HEX_CHARS for char in value)


def _obvious_high_entropy_token(literal):
    """通用（任意变量名）高熵判定只接受呈明显密钥 token 形态的字面量。

    仅当同时满足才视为 token：无空白、长度足够、熵足够，并且字符类别组合合理
    （同时含小写字母、大写字母与数字，且不是纯十六进制）。
    这样自然语言（含空白）、纯小写包名、URL、十六进制 lockfile 哈希
    与仅字母高多样性字符串都不会被误报。
    """
    if len(literal) < _MIN_HIGH_ENTROPY_LENGTH:
        return False
    if _WHITESPACE_RE.search(literal):
        return False
    if _entropy(literal) < _MIN_HIGH_ENTROPY_SCORE:
        return False
    if _is_hex_only(literal):
        return False
    has_lower = any(char.islower() for char in literal)
    has_upper = any(char.isupper() for char in literal)
    has_digit = any(char.isdigit() for char in literal)
    return has_lower and has_upper and has_digit


def _is_plausible_bare_token(literal):
    """未加引号标量是否为"明显裸 token"而非符号引用。

    以下形态一律视为引用/说明文字而非直接凭据字面量，返回 False：
      - 空或含空白（正则已排除，防御保留）
      - 点号限定名（module.attr / obj.field / SEC.access_token）
      - 环境变量引用（$VAR）
      - 尖括号占位符（<...>）
      - 反引号内联代码（`...`）
      - 括号/下标表达式（正则已排除相应字符，防御保留）

    排除上述符号引用后，未加引号值只有同时满足明显高熵 token 形态
    （_obvious_high_entropy_token：长度、熵、非纯十六进制且含大小写字母与数字）
    才视为直接凭据；否则（如仅小写字母+数字+连字符的服务名/缓存名）仍视为引用。
    """
    if not literal:
        return False
    if _WHITESPACE_RE.search(literal):
        return False
    if _DOTTED_QUALIFIED_RE.fullmatch(literal):
        return False
    if literal.startswith("$"):
        return False
    if "<" in literal or ">" in literal:
        return False
    if "`" in literal:
        return False
    if any(char in literal for char in "()[]{}"):
        return False
    # 排除符号引用后，未加引号值只有满足明显高熵 token 形态才算直接凭据。
    return _obvious_high_entropy_token(literal)


def _scan_content(content):
    doc_ranges, key_contexts = _assignment_lexer(content)
    hits = []
    for line_number, line in enumerate(content.splitlines(), start=1):
        found = []
        if _PRIVATE_KEY_RE.search(line):
            found.append("private-key-header")
        if (
            _URL_CREDENTIAL_RE.search(line)
            or _AWS_ACCESS_KEY_RE.search(line)
            or _JWT_RE.search(line)
        ):
            found.append("credential-pattern")
        match = _CREDENTIAL_ASSIGN_RE.search(line)
        if match and not _is_documentary_line(line):
            line_index = line_number - 1
            if not _in_documentation(
                doc_ranges, line_index, match.start()
            ) and key_contexts.get((line_index, match.start()), True):
                scalar = match.group("scalar")
                if scalar is None:
                    literal = match.group("dquote") or match.group("squote")
                    quoted = True
                    direct = True
                else:
                    literal = scalar
                    quoted = False
                    # 未加引号标量只有在满足明显高熵 token 形态时才视为直接凭据；
                    # 点号限定名、环境变量、尖括号占位符、反引号内联代码、括号表达式
                    # 以及低信息量名字（服务/缓存/占位值）都是符号引用，不应误报。
                    direct = _is_plausible_bare_token(literal)
                    if match.end() < len(line) and line[match.end()] in "([.":
                        # 值是函数调用/下标/属性访问表达式，不是直接标量。
                        direct = False
                if direct and not _is_placeholder(literal):
                    found.append("credential-pattern")
                    if (
                        quoted
                        and len(literal) >= _MIN_HIGH_ENTROPY_LENGTH
                        and _entropy(literal) >= _MIN_HIGH_ENTROPY_SCORE
                    ):
                        found.append("high-entropy-assignment")
        # 通用高熵：任意变量名的直接单/双引号字符串赋值也做高熵检测，
        # 与 credential 正则解耦（不依赖变量名含 token/secret/password 等词）。
        generic = _GENERIC_QUOTED_ASSIGN_RE.search(line)
        if generic and not _is_documentary_line(line):
            line_index = line_number - 1
            g_start = generic.start()
            if not _in_documentation(
                doc_ranges, line_index, g_start
            ) and key_contexts.get((line_index, g_start), True):
                literal = generic.group("dquote") or generic.group("squote")
                if (
                    literal is not None
                    and not _is_placeholder(literal)
                    and _obvious_high_entropy_token(literal)
                ):
                    found.append("high-entropy-assignment")
        for rule in dict.fromkeys(found):
            hits.append((rule, line_number))
    return hits


def _format_violation(violation):
    if "line" in violation:
        return "{0}\t{1}\t{2}".format(
            violation["path"],
            violation["rule"],
            violation["line"],
        )
    return "{0}\t{1}".format(violation["path"], violation["rule"])


def _run_preview(scan_root, result):
    for path in result["files"]:
        print(path)
    for violation in result["violations"]:
        print(_format_violation(violation), file=sys.stderr)
    if result["violations"]:
        print(
            "git_boundary: preview blocked: {0} violation(s), "
            "{1} clean candidate(s).".format(
                len(result["violations"]), len(result["files"])
            ),
            file=sys.stderr,
        )
    return 1 if result["violations"] else 0


def _run_check(scan_root, result, use_json):
    if use_json:
        payload = {
            "root": scan_root,
            "files": result["files"],
            "violations": result["violations"],
            "file_count": len(result["files"]),
            "violation_count": len(result["violations"]),
            "ok": not result["violations"],
        }
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        for violation in result["violations"]:
            print(_format_violation(violation))
        if result["violations"]:
            print(
                "git_boundary: {0} violation(s) found.".format(
                    len(result["violations"])
                ),
                file=sys.stderr,
            )
    return 1 if result["violations"] else 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="git_boundary.py",
        description="Git 边界安全扫描器（.gitignore 语义 + fail-closed 内容检查）。",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    preview = subparsers.add_parser(
        "preview",
        help="输出通过扫描的候选文件相对路径；有 violation 时非零退出。",
    )
    preview.add_argument("root", help="扫描根目录")

    check = subparsers.add_parser(
        "check",
        help="扫描候选文件并报告 violation；有 violation 时非零退出。",
    )
    check.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    check.add_argument("root", help="扫描根目录")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    scan_root = os.path.abspath(os.path.expanduser(args.root))
    result = _scan(scan_root)
    if args.command == "preview":
        return _run_preview(scan_root, result)
    return _run_check(scan_root, result, args.json)


if __name__ == "__main__":
    sys.exit(main())
