# 提示词开发集 v1

用途：允许反复用于提示词、模型和请求参数的开发迭代；它不是未见泛化测试集，也不是模型参数训练集。

- 原始 manifest SHA-256：`f97b16b8d19eca7a9be48db1c5a662741aa20a1ebe75e50f26d23af26abbad32`
- 6 个商品，114 张唯一图片：38 张 Hero、76 张 Detail。
- 共享灰色 Variant 的一张 Detail 及其两条绑定已按先前决策排除。
- 数据文件应保持原样；重建或改标时生成新的版本和 manifest SHA-256，不覆盖此冻结版本。

完整 `manifest.json`、`exclusions.json` 与 `images/` 保存在项目工作区本机，Git 忽略。规范路径为本目录；临时目录中的原始副本仅用于迁移回滚。
