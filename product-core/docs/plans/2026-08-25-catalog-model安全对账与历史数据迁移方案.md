# Catalog Model 安全对账与历史数据迁移方案

## 1. 背景

正式商品库中有 6 个商品的 `catalog_structure` 已保存审核后的西班牙语颜色标签，
但 canonical `catalog_model` 仍保留原始目录键名。模型重新编译后，变体数量、图片、
排序均一致，只有 `variant_label` 与 `variant_dimensions` 不一致，因此 model Doctor
返回 `roundtrip_mismatch`。

同时，`cortina-bano-regular-peva` 在 macOS 上出现 4 个假孤儿：注册路径使用
`Azul-4-4`，目录枚举返回 `azul-4-4`，两者实际指向同一 inode。按字符串比较路径会
错误地把在用图片交给 GC。

## 2. 方案取舍

未采用以下方案：

- 用旧 `catalog_model` 重新生成并覆盖现有结构：会丢失已经审核的标准颜色标签。
- 整块从 `catalog_structure` 投影新的模型：虽然可 roundtrip，但可能丢失模型层级、
  扩展字段和未来多尺寸表达。
- 直接批量修改正式 JSON：缺少差异白名单、审计、回滚和可重复执行保障。

最终采用严格的 label-only reconcile：以当前已接受结构为迁移输入，只允许同步
`size_label`、`axes`，以及单尺寸颜色节点的 `color_label`。style、variant key、排序、
图片绑定、listing 图片或层级只要有一项不一致，命令即阻断，不写正式数据。

## 3. 组件与数据流

核心实现为 `core.catalog_model_reconcile`，CLI 入口为：

```bash
product-core --products-root <state/products> \
  product model reconcile --product-key <key>
```

默认只执行 dry-run。正式写入必须同时提供：

```bash
--apply --backup-root <dir> --reconciled-by <actor>
```

处理顺序如下：

1. 校验当前结构和模型。
2. 编译模型并计算规范化语义差异。
3. 拒绝白名单外的任何差异。
4. 生成候选模型并要求精确 roundtrip。
5. 运行候选 Doctor。
6. 保存迁移前 JSON，原子写入候选 JSON。
7. 再次运行正式 Doctor；失败时恢复迁移前原始字节。
8. 保存 `product-before.json`、`product-attempted.json`、`product-after.json`
   和 `migration-record.json`。

命令支持重复传入 `--product-key` 组成显式批次，也支持 `--all`。成功迁移后再次运行
会返回 `already_consistent`，不创建多余备份。

## 4. 媒体路径安全修正

孤儿识别改为优先使用 `(st_dev, st_ino)` 文件身份，而不是绝对路径字符串。这样既能
识别 macOS 大小写别名，也能避免硬链接被误判为孤儿；不存在的注册文件才回退到规范化
路径。`catalog_diagnostics` 与 media GC 复用同一识别逻辑，避免读侧和清理侧结论不一致。

## 5. 测试与验收

新增测试覆盖：安全标签同步、非标签差异阻断、备份审计、重复执行、写后失败回滚、
同 inode 路径不算孤儿，以及显式 `--products-root` 的 CLI dry-run/apply。

2026-08-25 正式迁移结果：

- 6 个历史 mismatch 全部迁移成功，无回滚。
- 每个商品的顶层差异仅为 `catalog_model`。
- 6 份备份记录 SHA、正式文件和 after 快照一致。
- 全库 structure Doctor：23/23 通过，0 issues，0 orphan。
- 全库 model Doctor：23/23 通过。
- 全库 reconcile 再运行：23/23 `already_consistent`。
- 工具测试：552 passed，1 skipped。

`panuelo-cueca-blanco-001` 继续保留同花型图片供两个尺寸共用的提示。该提示不影响
`ok=true`，不应通过复制相同图片来消除。
