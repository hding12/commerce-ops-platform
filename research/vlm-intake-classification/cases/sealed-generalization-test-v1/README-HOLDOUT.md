# 最终泛化测试集（封存）

状态：SEALED。用途仅限提示词、模型、Schema、压缩/请求参数和评分门槛全部冻结后的最终泛化评估。**禁止用于提示词迭代、候选比较、调试、选模或任何中途反馈。**

本次仅从服务器只读导出四个指定 Product key 的最新 Revision、活动 Style/Variant 关系、最新 READY Hero 绑定及全部有序 Detail 引用；原始图片按 SHA-256 内容寻址复制，未做缩放、重编码或压缩。每款仅导出生成这份金标所需的最小字段；未导出 SKU、订单、买家资料、凭证或日志。没有打开图片、发送模型请求或查看模型输出。

## 封存清单

- Product keys：cojin-polyester-40x40-001, alfombra-terciopelo-polyester-001, boxer-nino-001, toalla-y-toallon-cotton-set-002
- 图片绑定：308（Hero 64，Detail 244），唯一原始图片 308 张
- 图片原始字节：355,776,194 B
- 与提示词开发集图片 SHA-256 重合：0
- 已知“两个灰色 Variant 共享一张 Detail”的例外：未出现
- Prompt development manifest SHA-256：`f97b16b8d19eca7a9be48db1c5a662741aa20a1ebe75e50f26d23af26abbad32`
- 本封存测试集 manifest SHA-256：`5e5548fe4340b4e7d51b0ea172b86eb30733b9ed8c17f1beab4cbc3a3c40760e`
- 状态：尚未运行任何模型（`inference_runs_so_far=0`）

## 解封条件

在任何最终调用前，先冻结并记录模型 ID、Prompt/Schema SHA-256、温度与推理参数、图片压缩上限和评分门槛。评估至少报告 Style/Variant 绑定 exact match、Hero/Detail 分项结果，并将“金标 Detail 被预测为 Hero”设为零容忍门槛；只允许在最终配置冻结后读取该集合的一次最终评估结果，不得据此再改 Prompt 并把重跑称为封存测试。

当前提示词开发 runner 绑定了另一个冻结 manifest 与六商品固定断言，不应也不能直接载入本目录。为最终评估如需适配 runner，必须等提示词与测试配置先冻结；适配工作只可读取本 README/manifest 格式，不查看预测结果。

## 文件

- `manifest.json`：封存的样本与金标关系、来源 Revision/图片角色和计数。
- `metadata/`：每个目标 Product 的最小结构摘要（不含 SKU）。
- `blobs/`：从服务器原样复制的唯一图片 Blob。

本封存副本的规范位置是项目内 `research/vlm-intake-classification/cases/sealed-generalization-test-v1/`。Git 仅保留本说明，图片、manifest 和金标元数据由父目录 `.gitignore` 排除。迁移前的 `/private/tmp/vlm-generalization-holdout-20260924` 副本暂留作回滚；若项目工作区副本丢失，应从该副本恢复并重新核验 manifest SHA-256，不能从提示词开发集反向拼装。
