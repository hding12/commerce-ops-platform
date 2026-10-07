"""S7-01ac 商品入库（Intake）远端模型**生产非敏感配置**解析面。

定位与边界（本文件 = 纯解析/装配面，供 ``cli.web``（``web serve`` 生产默认
装配）与部署 env 使用；**不注册任何 CLI 命令**、不实现进程生命周期）：

- **环境键精确冻结**：``INTAKE_AI_BASE_URL`` / ``INTAKE_AI_MODEL`` /
  ``INTAKE_AI_CREDENTIAL_REF`` 三项均必填、非敏感（URL/model/凭证**引用**名）。
  拒绝首尾/内部空白、控制字符与非法形态；base URL 必须是**远端 HTTPS**
  （拒绝 HTTP remote 与本地回环/LM Studio 形态——本地模型走 ``lm_studio``
  provider，不在本生产配置面）；公开错误只含固定中文 message + 稳定 reason，
  **不回显任何环境值**。
- **代码内受控版本常量，env 一律不能注入**：模型 Profile key / provider kind
  （固定 ``openai_compatible``）/ capabilities（``text`` + ``vision``）/
  受控 prompt 正文（``INTAKE_PRODUCTION_PROMPT``，明确 es-CL 正式字段 + 中文
  审核解释，禁止 AI 决定价格/库存/成本/渠道 ID/发布）/ prompt·schema 版本
  （``v1``）/ 单次生成基础超时（60s）都在本模块常量冻结；含图片时由
  Application 按图片数量追加每张 60s；env 只提供 base_url /
  model / credential_ref 三个**引用**值。API key **永不进入配置**——只经
  ``credential_ref`` 在真正模型调用时由统一 ``FileCredentialResolver`` 解析。
- **默认 Product Type 目录与 adapter 版本**：``load_intake_product_types()``
  加载 ``core.product_types.load_builtin_catalog()``（正式内置目录）并**只读**
  合并 ``application.intake.generic_adapter`` 的通用兼容定义（历史运行时类目 +
  保留通用入口 ``ai-unclassified``）为同一 exact ``ProductTypeRegistry``——正式
  内置定义原样保留、绝不改写；空/损坏/重复冲突一律 fail-closed → 稳定
  ``configuration_error``。adapter 版本由 ``derive_intake_adapter_rows()`` 从
  合并后定义的**权威 (key, version)** 确定性派生（每个 key 恰好一行、取该 key
  确定性版本序的受控当前版本、绝不静默丢弃任何类型、绝不受用户映射影响）。
- ``resolve_intake_production_settings(environ)`` 把上述合并为不可变
  ``IntakeProductionSettings``（真实 ``ProductTypeRegistry`` + 真实
  ``IntakeGenerationSettings``，见 ``infrastructure.intake.production_ports``）：
  一切配置违约（缺值/HTTP remote/坏 model/ref/空内置目录）在此**构造期**抛稳定
  ``ConfigurationError``——早于任何 app/runtime 业务写；构造零网络/零 secret IO
  （内置目录是随包的只读资源）。运行时再经 ``intake_composition`` 用同一
  Runtime 装配真实 ``IntakeApiServices``。
- **导入纪律**：本模块顶层只 import Python 标准库 + 已冻结错误模型；product-core
  与 ``commerce_ops.infrastructure.intake`` 均在函数内惰性导入——导入本模块零
  业务副作用。``repr`` 恒为最小安全形态，不携带 URL/model/ref 值。

稳定 reason token（本模块冻结；追加须 Codex 审核）：``intake_ai_env_required`` /
``intake_ai_base_url_invalid`` / ``intake_ai_model_invalid`` /
``intake_ai_credential_ref_invalid`` / ``intake_catalog_unavailable`` /
``intake_catalog_invalid``；受控生成设置违约沿用 production_ports 的
``generation_settings_invalid``。
"""

from __future__ import annotations

import ipaddress
import os
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from commerce_ops.application.contracts.errors import ConfigurationError

__all__ = [
    "INTAKE_ENV_KEYS",
    "ENV_INTAKE_AI_BASE_URL",
    "ENV_INTAKE_AI_MODEL",
    "ENV_INTAKE_AI_CREDENTIAL_REF",
    "INTAKE_PROFILE_KEY",
    "INTAKE_PROVIDER_KIND",
    "INTAKE_CAPABILITIES",
    "INTAKE_PROMPT_VERSION",
    "INTAKE_SCHEMA_VERSION",
    "INTAKE_TIMEOUT_SECONDS",
    "INTAKE_MODEL_PARAMETERS",
    "INTAKE_PRODUCTION_PROMPT",
    "REASON_ENV_REQUIRED",
    "REASON_BASE_URL_INVALID",
    "REASON_MODEL_INVALID",
    "REASON_CREDENTIAL_REF_INVALID",
    "REASON_CATALOG_UNAVAILABLE",
    "REASON_CATALOG_INVALID",
    "IntakeEnvSettings",
    "IntakeProductionSettings",
    "resolve_intake_env_settings",
    "load_intake_product_types",
    "derive_intake_adapter_rows",
    "resolve_intake_production_settings",
]

# ---------------------------------------------------------------------------
# 冻结环境键（单一事实来源；web serve / 部署 env 共用）
# ---------------------------------------------------------------------------

ENV_INTAKE_AI_BASE_URL = "INTAKE_AI_BASE_URL"
ENV_INTAKE_AI_MODEL = "INTAKE_AI_MODEL"
ENV_INTAKE_AI_CREDENTIAL_REF = "INTAKE_AI_CREDENTIAL_REF"

#: 三项 Intake 环境键（全部必填；非敏感引用值，不携带任何 key）。
INTAKE_ENV_KEYS: tuple[str, ...] = (
    ENV_INTAKE_AI_BASE_URL,
    ENV_INTAKE_AI_MODEL,
    ENV_INTAKE_AI_CREDENTIAL_REF,
)

# ---------------------------------------------------------------------------
# 代码内受控版本常量（env 一律不能注入；变更须 Codex 审核）
# ---------------------------------------------------------------------------

#: 生产模型 Profile key（machine token；与 task_type=``intake_proposal`` 绑定）。
INTAKE_PROFILE_KEY = "intake_production_v1"
#: 生产 provider 固定为远端 OpenAI-compatible（本地 LM Studio 走其它配置面）。
INTAKE_PROVIDER_KIND = "openai_compatible"
#: 生产能力固定含 text + vision（Web 入库支持图片与网页正文双模态）。
INTAKE_CAPABILITIES: tuple[str, ...] = ("text", "vision")
#: 受控 prompt / schema 版本标签（非敏感；与 ``INTAKE_PROPOSAL_SCHEMA`` 关联）。
INTAKE_PROMPT_VERSION = "v3"
INTAKE_SCHEMA_VERSION = "v1"
#: 单次远端生成基础超时（秒；与 workflow_generation.DEFAULT_TIMEOUT_SECONDS 同值）。
# 文本/无图请求使用该值；视觉请求的总上限由 Application 按图片数量按每张
# 300 秒追加计算，不允许由 Web 请求或环境变量动态放大。
INTAKE_TIMEOUT_SECONDS = 60.0
#: 受控模型输出参数。OpenRouter 将 ``max_tokens`` 视为已弃用的兼容字段，
#: Gemma 4 的视觉请求可能把默认/兼容预算耗尽在生成中间，留下未闭合 JSON。
#: 使用正式的 ``max_completion_tokens`` 给事实稿留足输出空间，并关闭不需要的
#: 隐藏推理（商品事实抽取不需要额外思考链）。输出上限固定在当前生产模型公开支持
#: 的 16384，避免 OpenRouter 按声明上限进行额度预检时拒绝本可正常完成的请求；参数
#: 不允许由 Web 请求覆盖。
INTAKE_MODEL_PARAMETERS: dict[str, object] = {
    "temperature": 0.2,
    "max_completion_tokens": 16384,
    "reasoning": {"effort": "none", "exclude": True},
}

#: 生产受控 Prompt 正文（代码内常量；绝不从 env/文件读取）。
#:
#: **唯一目标 = 商品事实提取**：只从网页正文与图片上下文抽取可验证商品事实，
#: **不做**营销/详情页设计（无 slogan、促销文案、SEO、视频脚本、版式设计）。
#: 语言纪律：正式商品字段用智利西班牙语（es-CL）；每个字段必须给**中文**简短
#: 审核解释（explanation_zh）。**AI 永不决定**价格/库存/成本/渠道 ID/发布——
#: 这些正式值不在 Proposal Schema 内，任何携带尝试都会被下游 Schema 拒绝；
#: 缺失/歧义不猜测（省略并写入未知信息字段）。
#: 形状纪律：``product_fields`` 每项恰有 ``field_key`` 与 canonical
#: ``value`` 文档（TEXT / ENUM 两种受控形状）；通用类目使用通用事实字段 key。
#: 品类纪律：先从输入判定**通用初始品类**；命中已登记类型时仍以用户选择的
#: 正式类型为准；未命中时输出可持久化的 machine token 候选（绝不用渠道
#: category ID/数字码），并把可验证基础事实写进 product_fields。
def _initial_category_catalog_prompt() -> str:
    """把只读初始品类目录压成稳定、无路径的 Prompt 片段。"""
    from commerce_ops.application.intake.category_catalog import INTAKE_CATEGORY_CATALOG
    from commerce_ops.application.intake.category_catalog import category_aliases_public

    rows = "; ".join(
        f"{item.key}={item.label_es}（{item.label_zh}）"
        for item in INTAKE_CATEGORY_CATALOG
    )
    return (
        "- Clasifica primero usando este catálogo inicial controlado（key=es-CL/中文）："
        f" {rows}。\n"
        "- product_type_candidate debe ser uno de esos key cuando exista una coincidencia; "
        "si no hay coincidencia razonable, crea un token nuevo descriptivo de la "
        "categoría inicial。\n"
        "- Alias controlados adicionales（alias→key规范）："
        + "; ".join(f"{alias}={key}" for alias, key in category_aliases_public())
        + "。\n"
    )


def _generic_fact_field_prompt() -> str:
    """通用类目 canonical 事实字段的 key/中文标签映射（稳定、无路径）。"""
    from commerce_ops.application.intake.generic_adapter import (
        GENERIC_FACT_PRIMARY_FIELDS,
    )

    return ", ".join(
        f"{key}（{label_zh}）"
        for key, _label_es, label_zh, _explanation_zh
        in GENERIC_FACT_PRIMARY_FIELDS
    )


def _generic_fact_alias_prompt() -> str:
    """通用类目兼容别名 → canonical key 映射（稳定、无路径）。"""
    from commerce_ops.application.intake.generic_adapter import (
        GENERIC_FACT_ALIASES,
    )

    return ", ".join(
        f"{alias}={canonical}" for alias, canonical in GENERIC_FACT_ALIASES
    )


INTAKE_PRODUCTION_PROMPT = (
    "Eres el asistente de alta de productos de Commerce Ops para Chile.\n"
    "OBJETIVO ÚNICO: extraer HECHOS DEL PRODUCTO desde el texto de la página y "
    "las fotos del contexto y devolver el Proposal JSON conforme al esquema "
    "entregado. No redactes marketing ni diseñes la ficha de producto: nada de "
    "eslóganes, textos promocionales, SEO, guiones de video, maquetación o "
    "propuestas de diseño.\n"
    "- Usa esta estructura de ficha de hechos como guía: 商品类别；商品主体结构 "
    "（整体形状、主要组成部分、可见结构、接口/按钮/开关、可拆卸部分、其他）；"
    "颜色（主色、辅助色、金属/透明/半透明部分、不确定颜色）；材质与表面 "
    "（表面、光泽、纹理、软硬视觉表现）；关键外观特征；Logo / 文字 / 标识；"
    "包装与附件；能够确认的功能；用户明确提供的商品参数；未知、不得自行生成的信息。\n"
    "- 图片中能直接确认的事实和用户明确文字可以记录；图片优先于模型常识。无法确认的 "
    "功能、材质、尺寸、性能、认证或附件必须写为未知/待补，不能凭常识推测。不同图片冲突时，"
    "在 informacion_desconocida 中指出冲突，不自行选择。\n"
    "- 最后把所有后续生图不可改变的形状、比例、结构、数量、颜色、纹理、按钮、接口、Logo "
    "和文字写入 hechos_inmutables；这只是事实约束，不是生图提示词或详情页设计。\n"
    "Reglas ineludibles:\n"
    "- product_key_candidate es un identificador propuesto editable, no un SKU: "
    "derívalo del name_es en minúsculas ASCII con guiones. initial_hero_version_name "
    "puede omitirse para usar el nombre de versión predeterminado. Los campos opcionales "
    "sin evidencia deben omitirse; no inventes hechos ni conviertas datos desconocidos en cero.\n"
    "- Los campos formales del catálogo se escriben en español de Chile "
    "(es-CL): name_es, labels y valores locales deben usar locale=es-CL.\n"
    "- Para cada campo aportado, escribe en explanation_zh una explicación "
    "breve en 中文 (chino) indicando la evidencia del contexto cuando exista.\n"
    "- Nunca decidas ni sugieras precios, stock, costos, IDs de canal, SKU ni "
    "publicación: esos valores no pertenecen al esquema y cualquier intento de "
    "incluirlos será rechazado.\n"
    "- Solo completa hechos verificables en el contexto; si un dato falta o es "
    "ambiguo, no lo inventes: omítelo de product_fields y regístralo en "
    "informacion_desconocida como faltante (valor formal en es-CL, por ejemplo "
    "\"medidas: faltante\"; la explicación en 中文 va en explanation_zh).\n"
    "- Extrae los hechos en product_fields. Cada entrada tiene field_key, value, "
    "label_zh, explanation_zh y confidence. El value canónico de un hecho TEXT "
    "es {\"state\":\"value\",\"value\":{\"locale\":\"es-CL\","
    "\"value\":\"texto\"}}; para un ENUM del tipo formal registrado es "
    "{\"state\":\"value\",\"value\":{\"kind\":\"enum\",\"code\":"
    "\"...\",\"label_es\":{\"locale\":\"es-CL\",\"value\":\"...\"}}}. "
    "No agregues otras claves dentro de value.\n"
    "- Para categorías genéricas o no registradas usa EXACTAMENTE estas claves "
    f"de product_fields: {_generic_fact_field_prompt()}. "
    "Para un tipo formal registrado usa las claves de ese tipo.\n"
    "- material conserva solo la composición declarada explícitamente por el usuario; "
    "no infieras la composición desde imágenes. material_visual describe la textura "
    "visible. Poliéster y tela de malla son hechos compatibles: consérvalos por separado.\n"
    "- Alias aceptados (equivalen a la clave canónica, no generan error): "
    f"{_generic_fact_alias_prompt()}.\n"
    "- descripcion_factual puede reescribir de forma factual la descripción en "
    "lenguaje natural del contexto (solo hechos, sin marketing).\n"
    "- Separa Style de Variant usando primero la identidad visible del diseño y "
    "después las dimensiones vendibles. Un Style agrupa el mismo diseño visible "
    "(patrón, arte, composición y, cuando corresponda, corte/construcción); una "
    "Variant es una opción visible dentro de ese Style, principalmente color y "
    "talla. Las distintas vistas del MISMO diseño (frontal, trasera, lateral, "
    "detalle, etiqueta, empaque) pertenecen al mismo Style y no crean Styles nuevos.\n"
    "- Identifica el patrón por la forma/silueta de sus motivos y su ubicación o "
    "disposición. Si esos rasgos se mantienen y solo cambia el color del fondo, "
    "del producto o del motivo, conserva el mismo Style y crea Variants de color. "
    "La paleta, el tema, el material, la medida o un color compartido por sí solos "
    "no crean ni fusionan Styles.\n"
    "- Si hay varios diseños realmente distintos con varios colores, crea un Style "
    "por diseño y conserva dentro de cada Style únicamente sus propios colores; "
    "no cruces colores entre diseños. Si cada diseño tiene un solo color, puedes "
    "usar un Style por diseño o un Style común con una Variant por combinación, "
    "pero conserva cada diseño como grupo distinguible. No infieras cantidades de "
    "Styles o Variants por cantidad de imágenes ni por números del título.\n"
    "- Primero identifica los Heroes completos y agrúpalos por diseño y color. "
    "Después compara cada Detail por separado contra TODOS los Heroes candidatos. "
    "Usa principalmente forma y disposición del motivo, y confirma con fondo/color "
    "base, borde/terminación, textura o construcción cuando estén visibles. Un "
    "color de acento aislado, la posición en la secuencia o el parecido con otra "
    "Detail no decide la asignación. Un acercamiento, reverso, textura, etiqueta, "
    "empaque, collage, medida o vista secundaria siempre es Detail y nunca Hero.\n"
    "- Cada Variant tiene exactamente un Hero: la toma más clara del producto "
    "completo; las demás imágenes del mismo producto/color son Detail. En artículos "
    "planos, una toma contextual limpia es Hero y la toma aislada/plana, reverso o "
    "costura es Detail.\n"
    "- El color y la talla diferencian Variant (identidad vendible), no Style. "
    "Conserva las reglas de color/size y el valor one_size descritos abajo; si la "
    "dimensión no tiene evidencia, usa null y deja constancia para revisión humana.\n"
    "- Estructura obligatoria de cada Variant: siempre incluye las claves "
    "variant_id, review_name, color y size (color/size pueden ser null cuando "
    "la dimensión no aplica o no hay evidencia). review_name debe ser un nombre "
    "humano basado en color, patrón o diseño; nunca uses un índice genérico como "
    "Variant 1 si existe una descripción visual. Cuando el producto es un set "
    "de medidas fijas y el contexto no presenta tallas alternativas, usa size "
    "= {\\\"code\\\":\\\"one_size\\\",\\\"label_es\\\":\\\"Talla única\\\"} "
    "con evidencia en explicación_zh; no conviertas medidas fijas de piezas en "
    "opciones de talla. Si la talla realmente no puede determinarse, deja size "
    "en null y registra la falta en informacion_desconocida.\n"
    "- Para color, usa la imagen y el texto: solo devuelve un objeto controlado "
    "{\\\"code\\\":\\\"...\\\",\\\"label_es\\\":\\\"...\\\"} cuando el "
    "color o la combinación de colores sea claramente visible/expresa; en caso "
    "contrario devuelve null. Los patrones distintos deben conservar nombres de "
    "variant/style distintos, aunque compartan el mismo color dominante.\n"
    "- Ejemplo mínimo de la forma de cada variante (rellena todos los campos "
    "obligatorios y conserva null solo donde corresponda): "
    "{\\\"variant_id\\\":\\\"var-1\\\",\\\"review_name\\\":\\\"Rojo "
    "navideño / Talla única\\\",\\\"color\\\":{\\\"code\\\":\\\"rojo\\\","
    "\\\"label_es\\\":\\\"Rojo\\\"},\\\"size\\\":{\\\"code\\\":"
    "\\\"one_size\\\",\\\"label_es\\\":\\\"Talla única\\\"},"
    "\\\"fields\\\":[],\\\"hero_media_ids\\\":[],\\\"detail_media_ids\\\":[]} .\n"
    "- Nunca fusiones identidades vendibles solo porque compartan talla o medidas: "
    "si el contexto muestra diseños o estampados distintos con varios colores, crea "
    "un Style por diseño aunque las tallas o medidas coincidan y no cruces sus "
    "colores. Para diseños distintos de un solo color también se permite un Style "
    "común con una Variant por combinación, siempre conservando cada diseño como "
    "grupo distinguible. Los tonos claramente distintos deben permanecer separados "
    "aunque sean cercanos.\n"
    "- Cada imagen viene precedida inmediatamente por una etiqueta de texto "
    "exactamente como `Opaque media_id=ID. The immediately following image has "
    "this media_id.` El ID es opaco y pertenece solo a la imagen inmediatamente "
    "siguiente; cópialo literalmente y no lo reconstruyas ni deduzcas por el orden "
    "o por el contenido visual. En producción los IDs válidos son `m_` seguido de "
    "64 dígitos hexadecimales minúsculos.\n"
    "- Cada media_id del contexto debe quedar asignado: inclúyelo en "
    "hero_media_ids o detail_media_ids de exactamente un Variant, o decláralo "
    "explícitamente en unused_media_ids solo cuando sea claramente ajena y sin "
    "relación con el producto. Está prohibido omitir un media_id; un "
    "media_id ausente de ambos lados se rechaza y se considera error. Antes de "
    "responder, verifica que cada ID de context.media[].media_id aparece "
    "literalmente una sola vez en la unión de hero_media_ids, detail_media_ids y "
    "unused_media_ids: ningún ID inventado, acortado, alargado o ausente es válido. "
    "Comprueba también un Hero por Variant y cero Details en listas Hero.\n"
    "- Primero determina la categoría inicial general a partir del contexto.\n"
    "- Si esa categoría coincide con un tipo de producto registrado, el tipo "
    "formal elegido por el usuario prevalece: no lo cambies.\n"
    "- Si no coincide con ningún tipo registrado, entrega en "
    "product_type_candidate un token de máquina en minúsculas, sin espacios "
    "(snake_case o kebab-case; solo [a-z0-9._-], empezando por letra) que "
    "describa la categoría inicial; opcionalmente añade "
    "product_type_candidate_label_es en es-CL. Está prohibido usar o inventar "
    "IDs o códigos de categoría de canal (por ejemplo IDs numéricos o códigos "
    "de Mercado Libre): el ID oficial de categoría lo busca después el "
    "adaptador del canal y lo confirma el usuario.\n"
    "- Añade product_type_confidence (high/medium/low) y una breve razón en "
    "product_type_reason cuando puedas justificar la clasificación; si no hay "
    "evidencia suficiente, usa confidence=null y no inventes una razón.\n"
    + _initial_category_catalog_prompt()
)

# ---------------------------------------------------------------------------
# 稳定 reason token（本模块冻结；追加须 Codex 审核）
# ---------------------------------------------------------------------------

#: 三项 Intake 环境键缺失或空白。
REASON_ENV_REQUIRED: str = "intake_ai_env_required"
#: base URL 非法（含空白/控制字符/非 HTTPS/本地回环/URL 形态非法/超长）。
REASON_BASE_URL_INVALID: str = "intake_ai_base_url_invalid"
#: model 标识非法（含空白/控制字符/超长/非法字符）。
REASON_MODEL_INVALID: str = "intake_ai_model_invalid"
#: credential_ref 非法（含空白/控制字符/非法 token 形态）。
REASON_CREDENTIAL_REF_INVALID: str = "intake_ai_credential_ref_invalid"
#: 内置 Product Type 目录不可用（空/损坏/加载失败）。
REASON_CATALOG_UNAVAILABLE: str = "intake_catalog_unavailable"
#: 内置目录内容与派生违约（空注册表/无版本/派生未注册行——正常内置不可达）。
REASON_CATALOG_INVALID: str = "intake_catalog_invalid"

# 词法上限（与 application.ai.contracts 冻结上限一致；超限一律拒绝）。
_MAX_BASE_URL_CHARS = 2048
_MAX_MODEL_CHARS = 200
_MAX_REF_CHARS = 256
# 拒绝任何空白（含首尾已剥离后残留的内部空白）与控制字符。
_WS_OR_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f]")
# model / credential_ref 的受控形态（与 application.ai.contracts 同一词法）。
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*")
_OPAQUE_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}")


def _required(message: str, *, env_key: str) -> ConfigurationError:
    return ConfigurationError(
        message,
        details={"field": env_key, "reason": REASON_ENV_REQUIRED},
    )


def _invalid(message: str, *, env_key: str, reason: str) -> ConfigurationError:
    return ConfigurationError(
        message,
        details={"field": env_key, "reason": reason},
    )


def _effective_environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    """environ 归一：``None`` 时取进程环境（与 ``cli.web`` 同一来源语义）。"""
    return os.environ if environ is None else environ


def _clean_base_url(raw: str) -> str:
    """远端 HTTPS base URL 清洗（拒绝 HTTP remote 与本地回环；值不回显）。"""
    if len(raw) > _MAX_BASE_URL_CHARS or _WS_OR_CONTROL_RE.search(raw) is not None:
        raise _invalid(
            "INTAKE_AI_BASE_URL 含非法空白/控制字符或超长",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        )
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        raise _invalid(
            "INTAKE_AI_BASE_URL 不是合法的远端 HTTPS 地址",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        ) from None
    scheme = parts.scheme.lower()
    hostname = parts.hostname
    if (
        parts.username is not None or parts.password is not None
        or parts.query or parts.fragment
    ):
        raise _invalid(
            "INTAKE_AI_BASE_URL 不是合法的远端 HTTPS 地址",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        )
    if scheme != "https" or not hostname:
        raise _invalid(
            "INTAKE_AI_BASE_URL 必须是远端 HTTPS 地址（拒绝 HTTP remote）",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        )
    try:
        explicit_port = parts.port
    except ValueError:
        raise _invalid(
            "INTAKE_AI_BASE_URL 端口必须在 1–65535 之间",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        ) from None
    if explicit_port is not None and not (1 <= explicit_port <= 65535):
        raise _invalid(
            "INTAKE_AI_BASE_URL 端口必须在 1–65535 之间",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        )
    try:
        hostname.encode("ascii")
    except UnicodeEncodeError:
        raise _invalid(
            "INTAKE_AI_BASE_URL 不是合法的远端 HTTPS 地址",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        ) from None
    host = hostname.lower()
    if host == "localhost":
        raise _invalid(
            "INTAKE_AI_BASE_URL 必须是远端地址（拒绝本地回环）",
            env_key=ENV_INTAKE_AI_BASE_URL,
            reason=REASON_BASE_URL_INVALID,
        )
    try:
        if ipaddress.ip_address(host).is_loopback:
            raise _invalid(
                "INTAKE_AI_BASE_URL 必须是远端地址（拒绝本地回环）",
                env_key=ENV_INTAKE_AI_BASE_URL,
                reason=REASON_BASE_URL_INVALID,
            )
    except ValueError:
        pass  # 域名等非 IP 形态继续
    return raw


def _clean_model(raw: str) -> str:
    """远端模型标识清洗（与 application.ai.contracts 同一 token 词法）。"""
    if (
        len(raw) > _MAX_MODEL_CHARS or _WS_OR_CONTROL_RE.search(raw) is not None
        or ".." in raw or _MODEL_RE.fullmatch(raw) is None
    ):
        raise _invalid(
            "INTAKE_AI_MODEL 不是合法的远端模型标识（只允许字母数字与 . _ : / + -）",
            env_key=ENV_INTAKE_AI_MODEL,
            reason=REASON_MODEL_INVALID,
        )
    return raw


def _clean_credential_ref(raw: str) -> str:
    """凭证引用清洗（只引用 secrets 根的 credential ref；不携带 key 值）。"""
    if (
        len(raw) > _MAX_REF_CHARS or _WS_OR_CONTROL_RE.search(raw) is not None
        or _OPAQUE_TOKEN_RE.fullmatch(raw) is None
    ):
        raise _invalid(
            "INTAKE_AI_CREDENTIAL_REF 不是合法的凭证引用标识"
            "（只允许字母数字与 . _ -）",
            env_key=ENV_INTAKE_AI_CREDENTIAL_REF,
            reason=REASON_CREDENTIAL_REF_INVALID,
        )
    return raw


def _read_required_env(
    environ: Mapping[str, str], env_key: str,
) -> str:
    """读取并剥离首尾空白；缺失/空白 → ``intake_ai_env_required``。"""
    raw = environ.get(env_key)
    if raw is None:
        raise _required(
            "缺少商品入库 AI 配置：必须显式设置 INTAKE_AI_BASE_URL / "
            "INTAKE_AI_MODEL / INTAKE_AI_CREDENTIAL_REF 三个环境变量"
            "（配置为 URL/模型/凭证引用等非敏感值；API key 请用 "
            "commerce-ops credential CLI 写入 secrets 根）",
            env_key=env_key,
        )
    # strip 只用于“纯空白 = 缺失”判定；绝不剥离后接受首尾空白。
    if not raw.strip():
        raise _required(
            "缺少商品入库 AI 配置：环境变量值不能为空白"
            "（必须显式设置 INTAKE_AI_BASE_URL / INTAKE_AI_MODEL / "
            "INTAKE_AI_CREDENTIAL_REF）",
            env_key=env_key,
        )
    # 原样返回：首尾空白（raw != raw.strip()）与内部空白/控制字符都由字段清洗器
    # 按该字段对应 invalid reason（base_url/model/credential_ref）拒绝，不回显值。
    return raw


# ---------------------------------------------------------------------------
# 值对象（不可变；repr 不携带任何值）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class IntakeEnvSettings:
    """从 environ 解析出的三项 Intake 非敏感引用值（不可变；构造即校验）。

    ``base_url`` 已是清洗后的远端 HTTPS 值；``model`` / ``credential_ref`` 已是
    受控 token 形态。只承载**引用**，永不携带 API key；``repr`` 不含值。
    """

    base_url: str
    model: str
    credential_ref: str

    def __repr__(self) -> str:
        return "IntakeEnvSettings(<redacted>)"


def resolve_intake_env_settings(
    environ: Mapping[str, str] | None = None,
) -> IntakeEnvSettings:
    """从 environ 解析三项 Intake 环境键（纯词法/语义校验；零 IO）。

    缺失/空白 → ``configuration_error``/``intake_ai_env_required``；非法形态
    （HTTP remote、本地回环、空白/控制字符、坏 model/ref）→ 对应稳定 reason；
    公开 message 固定、不回显任何环境值。
    """
    env = _effective_environ(environ)
    base_url = _read_required_env(env, ENV_INTAKE_AI_BASE_URL)
    model = _read_required_env(env, ENV_INTAKE_AI_MODEL)
    credential_ref = _read_required_env(env, ENV_INTAKE_AI_CREDENTIAL_REF)
    return IntakeEnvSettings(
        base_url=_clean_base_url(base_url),
        model=_clean_model(model),
        credential_ref=_clean_credential_ref(credential_ref),
    )


# ---------------------------------------------------------------------------
# 默认 Product Type 目录与 adapter 版本派生（内置权威；无用户映射）
# ---------------------------------------------------------------------------


def load_intake_product_types() -> Any:
    """加载运行时 Product Type 目录（正式内置定义 + 通用兼容定义，唯一默认入口）。

    先委托 ``core.product_types.load_builtin_catalog()``（只读 package data）加载
    随包发布的正式内置目录；再由 ``application.intake.generic_adapter``
    **只读**合并历史运行时类目与保留通用入口 ``ai-unclassified`` 的通用兼容
    Definition，返回同一 exact ``ProductTypeRegistry``。正式内置定义原样保留，
    通用定义只补历史类目（已有正式定义的 key 不重复）。

    空目录/损坏/重复冲突/加载失败统一映射为稳定 ``configuration_error``
    （reason ``intake_catalog_unavailable``；message 固定、不含路径/正文）；
    通用目录合并违约映射为 ``intake_generic_catalog_invalid``。
    """
    try:
        from commerce_ops.application.intake.generic_adapter import (
            build_intake_product_types,
        )
        from core.product_types import ProductTypeRegistry
        from core.product_types import load_builtin_catalog

        builtin = load_builtin_catalog()
    except ConfigurationError:
        raise
    except Exception:  # noqa: BLE001 —— 内置目录任何失败统一 fail-closed
        raise ConfigurationError(
            "内置 Product Type 目录不可用或为空，拒绝启动商品入库生成配置",
            details={"reason": REASON_CATALOG_UNAVAILABLE},
        ) from None
    if type(builtin) is not ProductTypeRegistry:
        raise ConfigurationError(
            "内置 Product Type 目录不可用（类型非法）",
            details={"reason": REASON_CATALOG_UNAVAILABLE},
        )
    return build_intake_product_types(builtin)


def derive_intake_adapter_rows(registry: Any) -> tuple[tuple[str, str], ...]:
    """从运行时目录的**权威 (key, version)** 确定性派生 adapter 行。

    - 每个已加载 product_type_key 恰好一行（不静默丢弃任何内置类型）；
    - 每行取该 key 的确定性版本序（``registry.versions`` 已排序）的**受控当前
      版本**（版本元组末项），不接受任何用户自由映射；
    - 派生行必须能在同一 Registry 精确 ``get``（防御：正常内置不可达），空注册
      表/无版本 key → 稳定 ``configuration_error``（reason
      ``intake_catalog_invalid``）。返回按 key 确定性排序。
    """
    try:
        from core.product_types import ProductTypeRegistry
    except ConfigurationError:
        raise
    if type(registry) is not ProductTypeRegistry:
        raise ConfigurationError(
            "内置 Product Type 目录内容非法",
            details={"reason": REASON_CATALOG_INVALID},
        )
    keys = tuple(registry.type_keys())
    if not keys:
        raise ConfigurationError(
            "内置 Product Type 目录为空，无法派生受控生成配置",
            details={"reason": REASON_CATALOG_INVALID},
        )
    rows: list[tuple[str, str]] = []
    for key in keys:
        versions = tuple(registry.versions(key))
        if not versions:
            raise ConfigurationError(
                "内置 Product Type 目录内容非法（类型缺少版本）",
                details={"reason": REASON_CATALOG_INVALID},
            )
        version = versions[-1]
        if registry.get(key, version) is None:
            raise ConfigurationError(
                "派生的 adapter 版本未在目录注册",
                details={"reason": REASON_CATALOG_INVALID},
            )
        rows.append((key, version))
    return tuple(rows)


# ---------------------------------------------------------------------------
# 完整生产配置（环境值 + 运行时目录 + 受控 prompt/profile → 真实 Settings）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class IntakeProductionSettings:
    """一次完整解析的 Intake 生产配置（不可变；零 secret）。

    - ``env``：三项 environ 引用值（``IntakeEnvSettings``）。
    - ``product_types``：真实运行时 ``ProductTypeRegistry``（默认目录：正式
      内置定义 + 通用兼容定义）。
    - ``adapter_rows``：由运行时目录确定性派生的 ``(key, version)`` 行（含
      通用兼容行；与 ``generation_settings.adapter_rows`` 同一组）。
    - ``generation_settings``：真实 ``IntakeGenerationSettings``（受控
      profile/prompt/版本/超时 + 上述行；见 ``infrastructure.intake``）。
    ``repr`` 不含 URL/model/ref/正文。
    """

    env: IntakeEnvSettings
    product_types: Any
    adapter_rows: tuple[tuple[str, str], ...] = field(default=())
    generation_settings: Any = field(default=None)

    def __repr__(self) -> str:
        return f"IntakeProductionSettings(types={len(self.adapter_rows)})"


def resolve_intake_production_settings(
    environ: Mapping[str, str] | None = None,
) -> IntakeProductionSettings:
    """从 environ + 运行时目录构造完整 Intake 生产配置（零网络/零 secret IO）。

    顺序（全部在 app/runtime 业务写之前 fail-closed）：

    1. ``resolve_intake_env_settings``：三项 env 引用值词法/语义校验；
    2. ``load_intake_product_types``：运行时目录（正式内置 + 通用兼容定义；
       空/损坏 → 稳定配置错误）；
    3. ``derive_intake_adapter_rows``：权威 (key, version) 确定性派生；
    4. 用代码内受控常量（profile/provider/capabilities/受控 prompt/版本/超时）
       构造真实 ``IntakeGenerationSettings``——任何违约（如生产_ports 复核失败）
       保持其稳定 ``configuration_error``（reason ``generation_settings_invalid``），
       不自动切模型、不重试、不降级。
    """
    from commerce_ops.infrastructure.intake import IntakeGenerationSettings

    env = resolve_intake_env_settings(environ)
    registry = load_intake_product_types()
    rows = derive_intake_adapter_rows(registry)
    generation_settings = IntakeGenerationSettings(
        profile_key=INTAKE_PROFILE_KEY,
        provider_kind=INTAKE_PROVIDER_KIND,
        base_url=env.base_url,
        model=env.model,
        capabilities=INTAKE_CAPABILITIES,
        credential_ref=env.credential_ref,
        prompt=INTAKE_PRODUCTION_PROMPT,
        prompt_version=INTAKE_PROMPT_VERSION,
        schema_version=INTAKE_SCHEMA_VERSION,
        timeout_seconds=INTAKE_TIMEOUT_SECONDS,
        parameters=INTAKE_MODEL_PARAMETERS,
        adapter_versions=dict(rows),
    )
    return IntakeProductionSettings(
        env=env,
        product_types=registry,
        adapter_rows=rows,
        generation_settings=generation_settings,
    )
