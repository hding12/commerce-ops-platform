# LLM 模型切换与供应商抽象设计

## 目的
`product-core` 后续会依赖本地 LLM 完成：
- 商品事实补全
- 图片事实推断
- 多语言文案候选生成

如果一开始把模型、接口地址、prompt 和业务流程写死，后续会立刻遇到 4 类问题：
- 模型切换成本高
- 不同模型输出不一致
- 某个模型失稳时难以快速定位问题
- 测试和评估无法对齐

因此在写 CLI 之前，必须先把 LLM 抽象层设计出来。

## 目标
- 支持在不改业务主流程的前提下切换模型。
- 支持同一任务由不同模型执行。
- 支持针对不同 `product_type` 指定默认模型。
- 支持在配置层切换任务默认模型。

## 不做的事
- 当前阶段不接入云端商用模型。
- 当前阶段不做复杂路由平台。
- 当前阶段不做自动学习或自动微调。

## 抽象原则
- CLI 和 `core` 不直接依赖 LM Studio 的 HTTP 细节。
- 任务只关心“要完成什么推断”，不关心“由哪个模型完成”。
- prompt 模板与模型配置分离。
- 评估结果按“任务 + 模型 + 商品类型”维度保存。

## 建议分层

```text
CLI
  -> core/inference workflow
    -> llm task layer
      -> llm provider adapter
        -> actual model endpoint
```

## 概念拆分

### 1. `LLMProvider`
表示一个推理提供方。

当前最小支持：
- `lmstudio`

未来可扩展：
- `openai-compatible-local`
- `ollama`
- `openai-cloud`

### 2. `ModelProfile`
表示一个具体模型的配置。

关键内容：
- 模型名
- 模型能力标签
- 适用任务
- 超参数
- 调用上限设置

### 3. `TaskProfile`
表示一个业务推断任务。

例如：
- `infer-facts-from-text`
- `infer-facts-from-image`
- `infer-copy-from-normalized-facts`

### 4. `PromptProfile`
表示某类任务的 prompt 版本。

说明：
- prompt 不能直接散落在代码里
- 必须版本化
- 必须能绑定模型和商品类型

## 建议的配置目录

```text
tool-src/src/runtime/llm/
  providers/
    lmstudio.json
  models/
    qwen3-vl-4b-instruct.json
    google-gemma-4-e2b.json
  tasks/
    infer-facts-from-text.json
    infer-facts-from-image.json
    infer-copy-from-normalized-facts.json
  prompts/
    leggings/
      infer-facts-from-text.v1.txt
      infer-facts-from-image.v1.txt
      infer-copy-from-normalized-facts.v1.txt
    shawl/
      infer-facts-from-text.v1.txt
      infer-facts-from-image.v1.txt
      infer-copy-from-normalized-facts.v1.txt
```

## `ModelProfile` 建议结构

```json
{
  "model_id": "qwen3-vl-4b-instruct",
  "provider": "lmstudio",
  "capabilities": [
    "text",
    "vision",
    "json_output"
  ],
  "recommended_tasks": [
    "infer-facts-from-text",
    "infer-facts-from-image",
    "infer-copy-from-normalized-facts"
  ],
  "default_temperature": 0.1,
  "default_max_tokens": 800,
  "timeout_seconds": 120,
  "status": "active"
}
```

## `TaskProfile` 建议结构

```json
{
  "task_id": "infer-facts-from-image",
  "required_capabilities": [
    "vision",
    "json_output"
  ],
  "output_contract": "field_suggestions_partial",
  "preferred_models": [
    "qwen3-vl-4b-instruct"
  ]
}
```

## 模型选择策略

### 默认策略
- 任务先选 `TaskProfile.preferred_models`
- 再检查模型是否具备所需能力
- 命中后直接使用该模型

### 按 `product_type` 覆盖
例如：
- `leggings` 更依赖图片结构判断
- `shawl` 也依赖图片判断，但文案生成可以放到文本模型

因此允许：
- 全局默认模型
- 按任务覆盖
- 按 `product_type + task` 再覆盖

## 运行时选择示例

### `shawl + infer-facts-from-image`
优先：
- `qwen3-vl-4b-instruct`

### `shawl + infer-copy-from-normalized-facts`
优先：
- `google/gemma-4-e2b`
或
- `qwen3-vl-4b-instruct`

视实测结果再定。

## 为什么仍然要支持模型切换
- 小模型图片判断和文案生成的强项不同。
- 某个模型可能输出退化、JSON 失真或不适合某类商品任务。
- 后续升级本地模型时需要 A/B 对比，而不是整体替换。

## 失败处理策略

### 1. 接口不可达
行为：
- 本次任务直接失败
- 返回明确错误
- 不自动切模型

### 2. 超时
行为：
- 本次任务直接失败
- 返回超时错误

### 3. 非 JSON 输出
行为：
- 记为 `schema_failed`
- 本次任务失败

### 4. 输出缺关键字段
行为：
- 不视为成功
- 记录 `contract_failed`
- 本次任务失败

## 健康检查建议
在正式 CLI 实现前，应增加一个独立命令：
- `product-core llm health`

至少检查：
- provider 可达
- 模型列表可读
- 默认模型存在
- 指定任务的默认模型具备能力

## 当前推荐实现顺序
1. 先实现 `LLMProvider` 的 `lmstudio` 适配
2. 先实现 `ModelProfile` / `TaskProfile` 读取
3. 先实现任务级模型选择
4. 再实现统一错误返回与健康检查

## 当前结论
在 `product-core` 里，模型是可替换基础设施，不应成为业务逻辑的一部分。

后续实现时，CLI 只能说：
- 运行某个推断任务

不能直接说：
- 调某个写死模型

否则后续的稳定性、评估和替换成本都会失控。
