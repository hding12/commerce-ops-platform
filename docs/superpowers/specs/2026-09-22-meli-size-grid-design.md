# meli_size_chart 多尺码与一码通用改造设计

## 背景

`scripts/temporary/meli_size_chart.py` 当前只生成一张尺码表中的单个 `M` 行，且创建后只校验并输出一个行 ID。服装商品需要在同一张 size grid 中表达多个尺码，并允许把 `S-M` 作为一个独立卖家尺码行，使用该行自己的衣服测量范围。

## 官方约束

- Mercado Libre 的 TOPS/BOTTOMS 尺码表允许 `FILTRABLE_SIZE` 使用 `multivalued`，因此一行可以关联多个官方筛选尺码值。
- `FILTRABLE_SIZE` 是 list 字段，值必须来自 `technical_specs?section=grids` 返回的官方值，并携带官方 ID。
- `SIZE` 作为主尺码显示值；`S-M` 是一个卖家尺码标签，不拆成多条主尺码行。
- `CLOTHING_MEASURE` 使用 `GARMENT_CHEST_WIDTH_FROM/TO`，每个主尺码行只携带一组衣服胸宽范围。

参考：

- https://developers.mercadolibre.cl/en_us/size-guide
- https://developers.mercadolibre.cl/en_us/manage-project-apps/size-guide-validations

## 目标

1. 一次创建同一张 grid 的多个 `SIZE` 行，每行可有独立衣服胸宽下限/上限。
2. 支持 `S-M` 这种单独的 `SIZE` 标签；默认或显式映射到官方 `FILTRABLE_SIZE` 的 `S`、`M` 多值，测量值仍属于 `S-M` 这一行。
3. 保持旧的单行参数行为，现有 `M` 预览命令无需修改即可继续工作。
4. 创建后查询并输出每个 `SIZE` 对应的 `SIZE_GRID_ROW_ID`。
5. 在 dry-run 阶段完成字段、数值、重复尺码和官方筛选值校验，不伪造官方 value ID，不在测试中执行生产写入。

## 输入设计

新增 `--rows-file PATH`。文件格式：

```json
{
  "rows": [
    {"size": "S", "filtrable_sizes": ["S"], "chest_from_cm": 42, "chest_to_cm": 44},
    {"size": "M", "filtrable_sizes": ["M"], "chest_from_cm": 44, "chest_to_cm": 46},
    {"size": "S-M", "filtrable_sizes": ["S", "M"], "chest_from_cm": 44, "chest_to_cm": 48}
  ]
}
```

- `rows` 必须是非空数组。
- `size` 必填且不能重复；它原样写入 `SIZE`。
- `chest_from_cm` 必填；`chest_to_cm` 可选且不能小于下限。
- `filtrable_sizes` 可选。单值尺码默认使用同名官方值；复合标签若没有显式映射，则按 `-` 拆分并要求拆出的每个值均存在于官方列表中。
- `--rows-file` 与旧的胸宽参数互斥。
- 未提供 `--rows-file` 时保持现有单行 `M` 行行为。

## 请求与校验

将现有 `chart_body` 改为接收规范化后的 row 列表，官方 schema 只请求一次。对每个 row：

1. 将 `filtrable_sizes` 按大小写不敏感方式匹配官方 `FILTRABLE_SIZE` 值。
2. 使用匹配到的官方 `id` 和 `name` 生成一个 `FILTRABLE_SIZE` attribute；复合尺码可以有多个 values。
3. 生成 `SIZE`、`FILTRABLE_SIZE`、`GARMENT_CHEST_WIDTH_FROM` 以及可选的 `GARMENT_CHEST_WIDTH_TO`。

如果官方 schema 缺少必填字段、复合尺码映射不到官方值、输入数值非法或出现重复 `SIZE`，在 POST 前失败。

## 创建后输出

创建成功后 GET 完整 chart，按每个输入 `size` 精确匹配 `SIZE` 行：

```text
SIZE_GRID_ID=1234567
SIZE_GRID_ROW_ID size=S row=1234567:1
SIZE_GRID_ROW_ID size=M row=1234567:2
SIZE_GRID_ROW_ID size=S-M row=1234567:3
```

匹配缺失、重复或行 ID 格式不正确均视为不确定结果，提示先人工查询，不自动重建。

## 验证范围

- 纯函数/离线验证：单行兼容、多行、`S-M` 多值映射、缺失官方值、重复尺码、非法测量范围。
- `py_compile`。
- dry-run 只检查请求体，不传 `--apply`，不执行生产 API 写操作。

## 不在本次范围

- 不修改 V2 正式商品入库或发布管线。
- 不自动把 `SIZE_GRID_ROW_ID` 写入商品 variation；脚本只输出行 ID，后续绑定仍由发布流程负责。
- 不支持同一 `S-M` 行为 S、M 分别提供不同测量值；本次确认的语义是一行一组测量值。
