# CLI 命令与输入输出样例

## 目的
把 `product-core` 首批 CLI 命令的职责、参数和输入输出样例先固定下来，后续实现时不再反复讨论命令边界。

当前只覆盖最小闭环：
- 接收最小输入
- 调本地 LLM 补全
- 生成审核稿
- 审核通过后入库

## 命令总览
- `product-core draft intake`
- `product-core draft infer`
- `product-core draft review`
- `product-core draft approve`
- `product-core product show`
- `product-core export channel-input`

## 运行原则
- 所有命令都只写 `product-core/workspace/`
- 命令默认不调用远端平台 API
- `draft infer` 调用本地 LLM
- `draft approve` 前不写正式商品主数据

## 1. `product-core draft intake`

### 作用
- 创建一个新草稿
- 记录用户最小输入
- 建立图片引用

### 推荐参数
- `--product-type`
- `--sale-format`
- `--units-per-pack`
- `--lang`
- `--name`
- `--description`
- `--fact`
- `--image`

### 最小调用示例
```bash
product-core draft intake \
  --product-type shawl \
  --sale-format unit \
  --units-per-pack 1 \
  --lang zh-CN \
  --name "女士羊绒披肩" \
  --description "仿羊绒女士披肩，黑色，均码，适合秋冬。" \
  --fact main_material=acrylic \
  --fact color=black \
  --image "/absolute/path/o.png"
```

### 预期输出
```text
草稿已创建
draft_id: draft-20260505-shawl-001
path: workspace/state/drafts/draft-20260505-shawl-001/intake.json
```

## 2. `product-core draft infer`

### 作用
- 读取草稿输入
- 调用本地 LLM
- 输出结构化候选字段、变体建议和西语文案候选

### 推荐参数
- `--draft-id`
- `--model`
- `--temperature`

### 调用示例
```bash
product-core draft infer \
  --draft-id draft-20260505-shawl-001 \
  --model qwen3-32b \
  --temperature 0.2
```

### 预期输出
```text
推断完成
draft_id: draft-20260505-shawl-001
output: workspace/state/drafts/draft-20260505-shawl-001/inference.json
missing_fields: width,length
```

## 3. `product-core draft review`

### 作用
- 聚合用户输入和 LLM 推断
- 生成待审核稿
- 输出缺失项、字段来源和置信度

### 推荐参数
- `--draft-id`
- `--format`

### 调用示例
```bash
product-core draft review \
  --draft-id draft-20260505-shawl-001 \
  --format table
```

### 终端输出示例
```text
Draft: draft-20260505-shawl-001
Product Type: shawl

字段                     值                                      来源    状态
title.es-CL              Chal Mujer Acrílico Negra              llm     pending
product_shape            rectangular                            llm     pending
pattern                  geometric                              llm     pending
with_fringes             true                                   llm     pending
main_material            acrylic                                user    accepted
color                    black                                  user    accepted

阻塞缺失项:
- 无

非阻塞缺失项:
- width
- length
```

### 文件输出
- `workspace/state/drafts/<draft_id>/review.json`

## 4. `product-core draft approve`

### 作用
- 审核并确认字段
- 把草稿提升为正式商品主数据

### 推荐参数
- `--draft-id`
- `--product-key`
- `--accept`
- `--set`
- `--approved-by`

### 调用示例
```bash
product-core draft approve \
  --draft-id draft-20260505-shawl-001 \
  --product-key shawl-acrylic-black-001 \
  --accept product_shape \
  --accept pattern \
  --accept with_fringes \
  --set title.es-CL="Chal Mujer Acrílico Negra Geométrica" \
  --approved-by huangweiding
```

### 预期输出
```text
审核通过并已入库
product_key: shawl-acrylic-black-001
product_path: workspace/state/products/shawl-acrylic-black-001/product.json
approval_path: workspace/state/drafts/draft-20260505-shawl-001/approval.json
```

## 5. `product-core product show`

### 作用
- 查看正式商品主数据
- 用于人工复核或渠道导出前检查

### 推荐参数
- `--product-key`
- `--format`

### 调用示例
```bash
product-core product show \
  --product-key shawl-acrylic-black-001 \
  --format json
```

## 6. `product-core export channel-input`

### 作用
- 导出给渠道工具消费的中间输入包
- 当前不直接生成 Mercado Libre 最终 payload

### 推荐参数
- `--product-key`
- `--channel`
- `--locale`

### 调用示例
```bash
product-core export channel-input \
  --product-key shawl-acrylic-black-001 \
  --channel mercado-libre \
  --locale es-CL
```

### 导出示例
```json
{
  "product_key": "shawl-acrylic-black-001",
  "product_type": "shawl",
  "sale_format": "unit",
  "units_per_pack": 1,
  "localized_texts": {
    "title": "Chal Mujer Acrílico Negra Geométrica",
    "short_description": "Chal femenina de acrílico, color negro, con diseño geométrico."
  },
  "attributes": {
    "main_material": "acrylic",
    "color": "black",
    "pattern": "geometric",
    "product_shape": "rectangular",
    "with_fringes": true
  },
  "variants": [],
  "media_assets": [
    {
      "asset_key": "img-o",
      "roles": ["hero"]
    }
  ]
}
```

## 两种输入模式

### 模式一：命令参数输入
适合：
- 快速录入
- 字段较少
- 运维人员在终端直接操作

### 模式二：文件输入
建议后续支持：
- `--input draft-intake.yaml`

适合：
- 字段较多
- 需要多人协作准备素材
- 需要反复修改再导入

## 建议的错误处理

### `draft intake`
常见错误：
- `product_type` 未知
- 图片路径不存在
- 缺少全局必填槽位

### `draft infer`
常见错误：
- 草稿不存在
- 本地 LLM 不可用
- 图片无法读取

### `draft review`
常见错误：
- 尚未生成 `inference.json`

### `draft approve`
常见错误：
- 仍有阻塞缺失项
- `product_key` 冲突
- 试图批准不存在的字段

## 当前建议的首批 `product_type`
只建议先实现两个：
- `leggings`
- `shawl`

原因：
- 已有真实 Mercado Libre 实测经验
- 已经能明确哪些字段来自商品事实，哪些属于渠道投影

## 当前建议的审核策略

### 必须人工确认的字段
- 西语标题
- 商品类型候选
- 图案
- 变体结构
- 任意低置信度图片推断结果

### 可默认接受的字段
- 用户显式输入的硬事实
- 系统派生值
- 高置信度且非核心商业决策字段

## 当前结论
首批 CLI 不应设计成“直接建完整商品”。更稳的方式是：
- `intake` 建草稿
- `infer` 生成候选
- `review` 明确来源与缺失
- `approve` 再入库

这样才能同时兼顾：
- 用户输入负担低
- LLM 可参与
- 数据可追溯
- 后续渠道消费稳定
