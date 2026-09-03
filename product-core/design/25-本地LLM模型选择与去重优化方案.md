# 本地 LLM 模型选择与去重优化方案

## 1. 目标

本方案解决 `product-core` 在本地 LM Studio 运行时的两个问题：

1. **模型选择不稳定**
   - 当前 `draft infer` 依赖操作者手动传 `--model/--text-model/--image-model/--copy-model`
   - 没有预检“哪些模型已加载、哪些模型支持视觉、哪些模型适合当前机器”
   - 导致在同一台机器上反复试错、超时、误选未加载模型

2. **LLM 调用链存在重复生成**
   - 当前 `infer` 会串行调用多个 LLM 阶段
   - 其中有些阶段是互补的，有些阶段则存在明确重叠
   - 如果不先做去重，单纯换模型只能缓解，不会根治

本方案的正式定位是：

- 第一落点在 `product-core`
- 第一运行环境是 **本地 LM Studio**
- 第一优化对象是 **推断与文案链路的模型选择、预检、超时控制和无效生成去除**
- 不改 facts schema，不改详情页/标题的主状态定义，不引入云端供应商耦合

---

## 2. 设计原则（钱学森工程控制论）

### 2.1 主状态保真

- 商品主状态仍是：
  - 标准化 facts
  - `title_full / title / title_debug`
  - `detail_content / detail_debug`
- 模型选择策略属于**运行时控制层**，不是商品主数据本身
- 不能把某个本地模型 ID 写死到业务字段契约里

### 2.2 控制信息显式化

- 每次推断必须显式记录：
  - 请求模型
  - 实际选中模型
  - 已加载模型列表
  - 每个阶段耗时
  - 哪些阶段被跳过
  - 哪些字段由模板/规则接管，哪些仍由 LLM 生成

### 2.3 扰动隔离

- 某个本地模型未加载、某个阶段超时，不应让整个系统进入“隐式降级”
- 必须把失败点明确暴露为：
  - preflight 失败
  - 任务阶段失败
  - 详情页非阻塞失败
- 不能靠操作者自己猜“是不是模型没起来”

### 2.4 渐进控制

- 模型选择优先级必须固定：
  1. CLI 显式 override
  2. 本地运行 profile
  3. 已加载模型自动选择
  4. fail-fast
- 不能把运行时试错留给人工反复重跑

### 2.5 去重优先于堆模型

- 优化顺序必须是：
  1. 先识别重复 LLM 工作
  2. 再减少无效调用
  3. 最后才讨论更大模型/更多模型

---

## 3. 当前问题复盘

### 3.1 当前 `infer` 的 LLM 链路

当前 `core/infer.py` 的主链路包含以下 LLM 阶段：

1. 文本事实推断 `infer-facts-from-text`
2. 图片事实推断 `infer-facts-from-image`
3. 标题/短描生成 `infer-copy-from-normalized-facts`
4. `title_full` polish
5. trimmed title polish
6. 详情页文案生成 `infer-detail-page-from-normalized-facts`

这些阶段当前是**串行执行**。

### 3.2 当前真正的慢点

全链路慢不只是“详情页 prompt 长”，而是以下因素叠加：

1. **模型预检缺失**
   - 不知道哪些模型已加载
   - 不知道哪个模型支持视觉
   - 不知道哪个模型适合这台机器

2. **固定超时过短**
   - `LMStudioClient(timeout_seconds=120)` 对本地大模型不稳定
   - 模型尚未热启动或首次加载时更容易超时

3. **串行链路过长**
   - 推断、copy、title polish、detail copy 全都串行

4. **存在无效生成**
   - copy LLM 当前会生成 `es-CL title`
   - 但对 template-backed product type，后续会被 title engine 覆盖
   - 这是明确的重复工作

---

## 4. 当前 LLM 重叠分析

### 4.1 不重叠：应保留

| 阶段 | 输入 | 输出 | 判断 |
|------|------|------|------|
| 文本事实推断 | 名称、用户描述、hard facts | text suggestions | 与图片推断互补，保留 |
| 图片事实推断 | 商品图片 | image suggestions | 与文本推断互补，保留 |

这两段是在补不同来源的事实，不属于重复。

### 4.2 有部分重叠：暂时保留

| 阶段 | 重叠点 | 处理 |
|------|--------|------|
| `short_description.es-CL` | 与 `detail_content.es-CL.pdp_summary` 都在生成“短摘要” | 一期先保留，二期不在本轮消除 |

原因：

- `short_description` 是兼容短字段
- `pdp_summary` 是详情页资产包的一部分
- 两者消费层不同，短期内不强制收并

### 4.3 明确无效重叠：本轮必须去掉

| 阶段 | 重叠点 | 判断 |
|------|--------|------|
| copy LLM 生成 `es-CL title` | 随后被 title engine 覆盖 | 必须移除 |

对于启用 `title_template` 的 product type：

- `es-CL title` 的正式来源应是 title engine
- copy LLM 不应再生成最终版 `es-CL title`
- 否则就是纯浪费的本地 LLM 时间

### 4.4 潜在优化重叠：后续再看

| 阶段 | 重叠点 | 本轮处理 |
|------|--------|----------|
| `title_full` polish vs trimmed title polish | 两次西语润色 | 暂不合并，先保留正确性 |

原因：

- 当前 trimmed title 仍是独立兼容态
- 先保证语义正确，再做进一步合并

---

## 5. 关键设计决策

### 5.1 决策 A：不把 `qwen3-vl-4b-instruct` 写死成业务代码默认值

结论：

- **可以把 `qwen3-vl-4b-instruct` 设为本地运行默认预设**
- **不能把它写死成 `product-core` 通用业务默认值**

原因：

1. 本地模型可用性是运行环境事实，不是业务常量
2. `product-core` 不能假设所有机器都加载了同一模型
3. 真正需要的是**模型选择策略**，不是单一硬编码

因此正式口径为：

- `qwen3-vl-4b-instruct` 是 **local-default profile** 的首选模型
- 不是 `InferRequest.model` 的硬编码默认值

### 5.2 决策 B：引入本地模型选择策略层

新增正式概念：`LocalModelPolicy`

职责：

- 发现 LM Studio 当前已加载模型
- 判断哪些模型支持视觉
- 根据任务类型选择默认模型
- 记录选择过程
- 若无法满足约束，fail-fast

建议新增运行时模块：

- `src/runtime/local_model_policy.py`

建议能力：

- `list_loaded_models(base_url) -> list[LoadedModel]`
- `resolve_task_models(request, loaded_models, policy_profile) -> task_models`
- `build_selection_trace(...) -> dict`

### 5.3 决策 C：模型选择顺序必须固定

正式选择顺序：

1. `--text-model / --image-model / --copy-model` 显式 override
2. `--model-profile` 指定的本地 profile
3. 已加载模型列表中的首选候选
4. 若无可用模型，直接报错退出

不能出现：

- silently fallback 到未声明模型
- 未加载时继续请求，直到 timeout 才暴露错误

### 5.4 决策 D：preflight 是正式控制步骤

在真正进入 `run_infer()` 前，必须新增模型预检：

- 调用 LM Studio `/v1/models`
- 获取当前已加载模型
- 生成任务模型映射
- 验证：
  - text 模型可用
  - image 模型具备视觉能力
  - copy/detail 模型可用

如果 preflight 失败：

- 直接终止 `draft infer`
- 输出清晰原因
- 不进入后续串行阶段

### 5.5 决策 E：超时应按任务分层配置

不能继续单一 `120s` 固定超时。

建议按任务层配置：

- `text_timeout_seconds`
- `image_timeout_seconds`
- `copy_timeout_seconds`
- `detail_timeout_seconds`
- `polish_timeout_seconds`

建议规则：

- image/detail timeout 可长于 text/copy
- timeout 属于运行时 policy，不属于业务逻辑

### 5.6 决策 F：去除 template-backed `es-CL title` 的 LLM 生成

对于存在 `title_template` 的 product type：

- copy prompt 不再要求生成最终 `es-CL title`
- `es-CL title` 由 title engine 全权负责
- copy LLM 只保留：
  - `zh-CN title`
  - `short_description`

为保持兼容，可在 `infer.py` 中统一回填到旧结构：

- `title.zh-CN` 来自 copy LLM
- `title.es-CL` 来自 title engine

这样既不破坏主数据契约，也能去掉一段无效生成。

### 5.7 决策 G：`short_description` 与 `pdp_summary` 本轮不合并

本轮明确不做：

- 不把 `short_description` 完全改成从 `pdp_summary` 投影
- 不删除 `short_description`

原因：

1. `short_description` 是兼容短字段，仍被现有链路消费
2. `pdp_summary` 是详情页资产的一部分
3. 两者虽然有重叠，但不属于当前最主要的性能浪费点

因此，本轮只做：

- 显式记录它们都存在
- 不把它们误判为“必须立刻合并”

---

## 6. 新的正式运行模型

### 6.1 新增 CLI 概念

建议为 `draft infer` 新增以下参数：

- `--model-profile`
  - 如 `local-default`
  - 用于选择本地模型策略预设

- `--skip-model-preflight`
  - 调试用
  - 默认不建议使用

### 6.2 本地 profile 概念

建议新增本地 profile 配置文件，例如：

- `src/runtime/model_profiles/local-default.json`

其中定义：

- `preferred_text_models`
- `preferred_image_models`
- `preferred_copy_models`
- `preferred_detail_models`
- `vision_model_candidates`
- `task_timeouts`

对于当前机器，`local-default` 的首选顺序应明确写成：

1. `qwen3-vl-4b-instruct`
2. 其他本地已验证可运行的候选

但该文件仍是**运行策略**，不是业务字段契约。

### 6.3 inference 输出扩展

建议把 `model_info` 扩展为：

```json
{
  "provider": "lmstudio",
  "requested_model": "qwen3-vl-4b-instruct",
  "task_models": {
    "text": "...",
    "image": "...",
    "copy": "...",
    "detail": "..."
  },
  "selection_trace": {
    "source": "explicit-override | model-profile | auto-detect",
    "profile": "local-default",
    "loaded_models_snapshot": ["..."],
    "vision_capable_models": ["..."],
    "skipped_tasks": ["..."]
  },
  "task_latencies_ms": {
    "infer-facts-from-text": 1832,
    "infer-facts-from-image": 4205,
    "infer-copy-from-normalized-facts": 3311,
    "infer-detail-page-from-normalized-facts": 98211
  }
}
```

### 6.4 去重证据

建议新增：

- `dedup_trace`

示例：

```json
{
  "title_copy_es_cl_skipped": true,
  "reason": "template_backed_title_owned_by_title_engine",
  "short_description_and_pdp_summary_coexist": true,
  "reason_short_description": "compat_field_retained"
}
```

---

## 7. 失败模式与防护

### 7.1 模型未加载

处理：

- preflight 阶段直接失败
- 错误信息必须指出：
  - 期望模型
  - 当前已加载模型
  - 哪个任务无法满足

### 7.2 模型不支持视觉

处理：

- image task 不能继续用该模型
- 必须在 preflight 阶段替换或失败

### 7.3 detail 过慢

处理：

- 允许 detail 继续保持非阻塞失败
- 但必须记录：
  - detail model
  - detail timeout
  - detail latency

### 7.4 copy/title/detail 责任漂移

处理：

- 文档和代码都必须固定：
  - title engine 负责 template-backed `es-CL title`
  - copy LLM 不再重复生成它

---

## 8. 非目标

本轮不做：

- 不把 `qwen3-vl-4b-instruct` 写死为全局业务默认值
- 不把 `short_description` 与 `pdp_summary` 合并为同一字段
- 不改详情页双层模型
- 不在 `product-core` 中实现渠道 description trimming
- 不引入云端供应商切换逻辑

---

## 9. 对当前问题的正式结论

### 9.1 是否应默认使用 `qwen3-vl-4b-instruct`

正式结论：

- **运行默认预设：应使用**
- **业务代码硬默认：不应使用**

### 9.2 非描述阶段也使用了 LLM，信息是否重叠

正式结论：

- facts 推断阶段：**不重叠**
- `short_description` 与 `pdp_summary`：**有表达级重叠，但当前允许**
- copy 阶段 `es-CL title` 与 title engine：**存在明确无效重叠，必须消除**

### 9.3 当前全链路真正应该先优化什么

优先级：

1. 模型 preflight
2. 本地 model profile
3. 分任务 timeout
4. 去除 template-backed `es-CL title` 的 LLM 生成
5. 补 selection trace / task latencies / dedup trace

