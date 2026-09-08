"""core.product_types 正式内置目录与严格加载器（S7-01n）。

职责边界（任务合同）：

- 生产 Intake Registry 使用的正式 V2 Product Type 目录随 product-core
  版本发布：定义 JSON 存放在本包固定目录 ``definitions/``（以 package
  data 方式打包，wheel 安装后依然可用）；``load_builtin_catalog()`` 是该
  目录的唯一正式读取入口。
- 严格加载：只读取固定 definitions 目录下的顶层 ``*.json`` 文件并按文件
  名升序处理；其它文件类型（含子目录）一律忽略；逐份经既有
  ``definition_from_json`` 严格解析，最后一次性构造不可变
  ``ProductTypeRegistry``（Registry 自身完成跨定义冲突检查）。
- fail-closed：目录不可读、目录为空（无任何 ``*.json``）、定义损坏
  （非 UTF-8/非 JSON/违反 canonical schema）或跨文件重复注册冲突都直接
  失败；loader 公开错误只含固定 message 与稳定 code，不回显文件路径、
  文件名或定义正文（严格解析器与 Registry 的上抛错误本身即满足同一纪律，
  此处不附加任何目录/文件名上下文）。
- ``catalog_fingerprint`` 对注册表内全部定义的 canonical JSON 做确定性
  SHA-256 摘要；源码树加载与安装 wheel 加载同一批定义时指纹一致，用于
  校验发布物与源码内容完全等价。

本模块只依赖 Python 标准库（``importlib.resources``/``hashlib``）与本包
既有冻结模块（definition/registry/serialization）；definitions 位置固定为
包资源，不读取环境、命令行或任意文件系统路径；不导入 runtime/Application/
网络/SQLite 模块。

示例：

    from core.product_types import catalog_fingerprint, load_builtin_catalog

    registry = load_builtin_catalog()
    calza = registry.require("leggings", "1.0.0")
    assert catalog_fingerprint(registry) == catalog_fingerprint(
        load_builtin_catalog())
"""

from __future__ import annotations

import hashlib
from importlib.resources import files
from typing import Final

from core.v2.errors import (
    DomainError,
    FieldIssue,
    InvalidArgumentError,
    ValidationFailedError,
)

from .definition import ProductTypeDefinition
from .registry import ProductTypeRegistry
from .serialization import definition_from_json, definition_to_json

#: 固定包名与内置目录名（包数据随 wheel 发布，不做任何路径参数化）。
_PACKAGE_NAME: Final[str] = "core.product_types"
_DEFINITIONS_DIRECTORY_NAME: Final[str] = "definitions"
#: 只识别该后缀的顶层文件；其它条目忽略。
_JSON_SUFFIX: Final[str] = ".json"

#: loader 级稳定错误码与固定 message（不回显文件路径/文件名/正文）。
_CATALOG_UNREADABLE_CODE: Final[str] = "catalog_unreadable"
_CATALOG_UNREADABLE_MESSAGE: Final[str] = ("the builtin product type "
                                           "catalog could not be read")
_CATALOG_EMPTY_CODE: Final[str] = "catalog_empty"
_CATALOG_EMPTY_MESSAGE: Final[str] = ("the builtin product type catalog "
                                      "contains no definitions")
_INVALID_DEFINITION_CODE: Final[str] = "invalid_builtin_definition"
_INVALID_DEFINITION_MESSAGE: Final[str] = ("a builtin product type "
                                           "definition is invalid")


def _catalog_fail(code: str, message: str) -> None:
    raise ValidationFailedError(issues=[FieldIssue(field="", code=code,
                                                   message=message)])


def _iter_entries(root: object):
    """安全枚举目录条目（目录不可读/遍历失败 → 固定错误，不回显原因）。"""
    try:
        return sorted(root.iterdir(), key=lambda entry: entry.name)
    except Exception:  # 统一 fail-closed，禁止泄露底层异常正文
        _catalog_fail(_CATALOG_UNREADABLE_CODE, _CATALOG_UNREADABLE_MESSAGE)
    return []  # pragma: no cover - _catalog_fail 恒抛


def _read_json_definition(entry: object) -> ProductTypeDefinition:
    """读取并严格解析单份定义；任何内容问题都以固定错误上抛。"""
    try:
        raw = entry.read_bytes()
    except Exception:  # 统一 fail-closed，见 _iter_entries
        _catalog_fail(_CATALOG_UNREADABLE_CODE, _CATALOG_UNREADABLE_MESSAGE)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _catalog_fail(_INVALID_DEFINITION_CODE,
                      _INVALID_DEFINITION_MESSAGE)
    try:
        return definition_from_json(text)
    except DomainError:
        # 严格解析器/Registry 错误已保证不回显输入正文与文件路径；原样上抛。
        raise
    except Exception:  # 意外异常统一 fail-closed
        _catalog_fail(_INVALID_DEFINITION_CODE, _INVALID_DEFINITION_MESSAGE)
    return None  # pragma: no cover - 上述分支恒抛


def _load_catalog_from_directory(root: object) -> ProductTypeRegistry:
    """从目录视图加载内置目录（内部实现；tests 用临时目录驱动负向用例）。

    ``root`` 只需具备 iterdir/is_file/read_bytes/name 的目录协议
    （importlib.resources Traversable 或等价鸭子类型）。目录位置本身不做
    任何路径日志；解析失败只上抛固定 loader 错误或既有无正文安全错误。
    """
    definitions: list[ProductTypeDefinition] = []
    for entry in _iter_entries(root):
        try:
            name = entry.name
            is_file = entry.is_file()
        except Exception:  # 统一 fail-closed，见 _iter_entries
            _catalog_fail(_CATALOG_UNREADABLE_CODE,
                          _CATALOG_UNREADABLE_MESSAGE)
        # 未知文件类型与子目录一律忽略；只处理顶层 *.json。
        if not is_file or not name.endswith(_JSON_SUFFIX):
            continue
        definitions.append(_read_json_definition(entry))
    if not definitions:
        _catalog_fail(_CATALOG_EMPTY_CODE, _CATALOG_EMPTY_MESSAGE)
    # 跨文件冲突（精确重复注册/品类代码冲突/漂移）由不可变 Registry
    # fail-closed 检查；其错误为既有固定 message，不附加文件名或正文。
    return ProductTypeRegistry(tuple(definitions))


def load_builtin_catalog() -> ProductTypeRegistry:
    """加载随本包发布的正式内置 Product Type 目录（唯一正式入口）。

    只读取 ``importlib.resources`` 下固定 ``core/product_types/definitions/``
    目录；文件名升序、逐份 ``definition_from_json`` 严格解析后构造
    ``ProductTypeRegistry``；空目录/损坏内容/重复冲突一律失败。
    """
    root = files(_PACKAGE_NAME).joinpath(_DEFINITIONS_DIRECTORY_NAME)
    return _load_catalog_from_directory(root)


def catalog_fingerprint(registry: ProductTypeRegistry) -> str:
    """注册表内容的确定性 SHA-256 指纹（十六进制小写）。

    指纹输入为全部已注册定义的 canonical JSON（product_type_key 升序、
    同类型 adapter_version 升序），与加载来源（源码树/安装 wheel）无关；
    同一批定义必然产生同一指纹，用于发布物等价性校验。
    """
    if type(registry) is not ProductTypeRegistry:
        raise InvalidArgumentError(
            "catalog_fingerprint expects a ProductTypeRegistry",
            field="", details={"reason": "invalid_type"})
    lines: list[str] = []
    for type_key in registry.type_keys():
        for version in registry.versions(type_key):
            definition = registry.get(type_key, version)
            if definition is None:  # pragma: no cover - Registry 不变量
                raise InvalidArgumentError(
                    "registry index is inconsistent", field="",
                    details={"reason": "not_registered"})
            lines.append(definition_to_json(definition))
    digest = hashlib.sha256("\n".join(lines).encode("utf-8"))
    return digest.hexdigest()


__all__ = [
    "catalog_fingerprint",
    "load_builtin_catalog",
]
