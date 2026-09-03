# product-ingest 原始目录元信息与 manifest 方案

## 1. 目标

把真实世界中的原始商品目录：

- 图片目录层级不稳定
- 文件名不固定
- 备注文件分散
- 目录名可能没有业务语义

收敛成一个稳定的、下游唯一消费的合同：

- `workspace/runs/<run_id>/metadata-scan.json`
- `workspace/runs/<run_id>/output/metadata.manifest.json`

## 2. 原始输入侧的正式语义

原始输入侧不再使用 `style/color` 语义，而固定为：

- `product`
- `group`
- `leaf`

### `product`

CLI 传入的输入根目录。

### `group`

输入根目录下一层目录。

### `leaf`

每个 `group` 下直接含图片的最内层目录。

## 3. 作用域识别规则

### 标准规则

1. 输入根目录 = `product`
2. 输入根目录下一层子目录 = `group`
3. `group` 下，直接包含图片文件的目录 = `leaf`

说明：

- `group` 和 `leaf` 的目录名可以是任意原始名字。
- 不要求 raw 输入目录已经被人工改成 `style-N`、纯数字或其他有业务语义的名字。
- 深层 leaf 以作用域识别结果为准，不按祖父目录名推 style。

支持的图片扩展名：

- `.png`
- `.jpg`
- `.jpeg`
- `.webp`

### 退化规则

#### group 直挂图片

如果某个 `group` 目录自身直接包含图片，并且没有更深层的图片目录：

- 该 `group` 同时被视为一个 `leaf`

#### 根目录直挂图片

如果输入根目录直接包含图片，且没有有效 `group`：

- 系统生成一个合成 `group-1`
- 同时在其下生成一个合成 `leaf-1`

#### 无效目录

以下对象不参与作用域识别：

- 隐藏目录
- `.DS_Store`
- 非候选文档文件
- 不含图片也不含候选文本文件的空目录

## 4. 元信息候选格式

正式支持的元信息候选格式：

- `.md`
- `.txt`
- `.docx`

文件名不固定。

规则是：

- 在每个 `product/group/leaf` 作用域内，扫描所有非隐藏文件
- 只要扩展名属于上述集合，就视为元信息候选

## 5. 候选文件归一规则

### `.md`

可同时承载：

- 结构字段
- 正文文本

结构字段放在 YAML front matter 中。

允许的结构字段只包括：

- `localized_texts`
- `facts`
- `channel_hints`
- `labels`

### `.txt`

只承载正文文本，不承载结构字段。

### `.docx`

只提取纯文本正文，不承载结构字段。

## 6. 同一作用域内多文件处理

同一作用域内可以存在多个候选文件。

处理规则：

- 所有候选文件都记录到 `metadata-scan.json`
- 结构字段只从 `.md` 文件读取
- 多个 `.md` 的结构字段按文件名字典序依次合并，后者覆盖前者
- 正文文本按文件名字典序拼接

系统必须显式记录：

- 哪些文件参与了结构字段合并
- 哪些文件只参与正文拼接
- 哪些文件读取失败

## 7. 作用域间合并规则

合并优先级固定：

```text
leaf > group > product
```

### 结构字段

对于：

- `localized_texts`
- `facts`
- `channel_hints`
- `labels`

采用逐 key 覆盖。

### 正文文本

正文不覆盖，按顺序拼接：

```text
product body
+ group body
+ leaf body
```

### labels 约定

原始输入侧 labels 只允许：

- `group_display`
- `leaf_display`

不允许在 raw 输入侧直接使用：

- `style_display`
- `color_display`

输出侧如果需要 `style/color` 显示标签，由 manifest builder 在映射阶段生成。

## 8. metadata-scan.json

路径：

```text
workspace/runs/<run_id>/metadata-scan.json
```

职责：

- 记录原始目录作用域树
- 记录每个作用域内发现的候选文件
- 记录读取结果、解析警告、错误
- 保留原始正文和结构字段来源

它是 raw ingest 阶段的证据文件，不是下游正式消费合同。

## 9. metadata.manifest.json

路径：

```text
workspace/runs/<run_id>/output/metadata.manifest.json
```

这是下游唯一正式消费合同。

必须包含：

- `source_input_root`
- `run_id`
- 原始 `product/group/leaf` 作用域树摘要
- raw `group/leaf -> output/style/color` 的映射
- 每个 output 节点的 resolved 数据：
  - `localized_texts`
  - `facts`
  - `channel_hints`
  - `labels`
  - `merged_body`
  - `merge_trace`
  - `warnings`

## 10. output 映射规则

`Media Pipeline` 继续输出稳定的：

- `output/style-N/<color>/hero.png`
- `output/style-N/<color>/detail-*.png`

manifest builder 的职责是：

- 读取 raw `group/leaf`
- 读取 output `style/color`
- 依据现有分类与整理逻辑，把 raw `leaf` 绑定到最终 `style/color`

正式规则：

- raw 输入侧可以没有 `style/color` 概念
- raw 输入侧也不要求 `style-N` / 纯数字目录名
- output 侧必须稳定提供 `style/color`
- `style-N` 由 `scan_scopes()` 返回的 image-bearing group 顺序生成
- downstream 只消费 output 侧的 manifest 节点，不再回溯原始目录

## 11. 案例映射

### 案例 A：马桶三件套

路径：

- [马桶三件套图片](</Users/huangweiding/Library/Mobile Documents/com~apple~CloudDocs/电商运营/业务面/货源/预上架商品/家居类/马桶三件套/马桶三件套图片>)

映射：

- `product`：`马桶三件套图片/`
- `group`：`马桶三件套图片/未命名文件夹/`
- `leaf`：
  - `未命名文件夹 2/`
  - `未命名文件夹 3/`
  - `未命名文件夹 4/`
  - `未命名文件夹 5/`
  - `未命名文件夹/`

`备注.docx` 位于 `product` 层。

### 案例 B：浴帘

路径：

- [浴帘图片](</Users/huangweiding/Library/Mobile Documents/com~apple~CloudDocs/电商运营/业务面/货源/预上架商品/家居类/浴帘/浴帘图片>)

映射：

- `product`：`浴帘图片/`
- `group`：
  - `未命名文件夹/`
  - `未命名文件夹 2/`
  - `未命名文件夹 3/`
- `leaf`：各 `group` 下直接含图片的最内层目录

多个 `group` 下都可各自带 `备注.docx`，因此各自形成独立 group 级元信息来源。

## 12. 下游消费规则

### 对 `product-core`

`product_core_adapter.py` 优先从 `metadata.manifest.json` 取数。

默认策略：

- 商品级 resolved 数据进入 `IntakeRequest` 的全局字段
- 局部 style/color 节点保留在 manifest 中，作为后续导出和渠道工具消费输入

### 对渠道工具

渠道项目不应再直接解析原始目录，也不应重新做文档候选判断。

它们只能消费：

- `metadata.manifest.json`
- `product-core` 后续正式导出

## 13. 风险与控制

### 风险 1：文件名不固定

应对：

- 不做固定文件名绑定
- 做候选文件集合归一

### 风险 2：docx 结构化不可控

应对：

- `.docx` 只提取正文
- 不承担结构字段来源

### 风险 3：原始目录名无语义

应对：

- raw 侧只用 `product/group/leaf`
- output 侧再映射成 `style/color`
- Stage 0 即使保留旧目录改名逻辑，也只作为兼容层，不能成为后续 stage 的正式前提

### 风险 4：后续阶段重复读原始目录

应对：

- manifest 设为唯一正式合同
- 文档明确禁止重复直接读 raw 目录

## 14. 结论

这套方案的关键不是“支持更多文件格式”，而是正式承认：

- 原始输入是脏的
- 作用域语义需要先归一
- manifest 才是下游应该信任的唯一正式状态

这样它才能从服饰类泛化到家居类，再泛化到更多目录名混乱的场景。
