# V2 Stage 3 首批接口合同

## 1. 目的

本合同只冻结 S3-01 与 S3-02 的解耦边界，避免两个并行任务互相导入或重复实现。V2 权威设计与总实施计划仍分别是 `2026-09-02-commerce-ops-platform-v2-design.md` 和 `2026-09-02-commerce-ops-platform-v2-implementation.md`。

## 2. S3-01：确定性 Intake 文件准备

`product-ingest` 只处理 Application 显式提交的文件内容与客户端相对路径，不遍历用户目录，不读取自然语言文档，不调用模型，也不接触正式商品库。

公开包接口至少表达：

- 单个上传输入：客户端相对路径、声明 MIME、文件 bytes。
- 批次限制：文件数、单文件 bytes、总 bytes。
- 单文件结果：稳定临时媒体 ID、原始相对路径、原始 SHA-256、归一后 SHA-256、检测 MIME、应用 EXIF 后宽高、隔离区内相对路径、状态、稳定问题码。
- 批次结果：按输入顺序的 accepted/rejected、完全重复映射、近似重复 warning、供 AI 使用的受控媒体清单、canonical JSON manifest。

确定性门禁：

- 客户端路径必须是规范相对路径；拒绝绝对路径、`..`、空段、反斜杠、NUL、symlink 逃逸和重名歧义。
- 只接受可完整解码且扩展名、声明 MIME、检测格式一致的 JPEG/PNG/WebP。
- 应用 EXIF 方向后必须 `width <= height` 且 `min(width, height) >= 800`。
- 不裁剪、不拉伸、不放大、不降分辨率；AI 副本保持像素尺寸，应用方向并移除 EXIF/设备/定位元数据。
- SHA-256 完全重复只保留一份；感知相近只 warning，不自动删除。
- 所有写入只能落在调用方显式提供的空临时隔离根；失败文件不得留下部分文件。

Legacy 根模块与脚本继续可导入/运行，但 V2 新包不得 shell 调用它们，也不得把目录扫描接口暴露为主入口。

## 3. S3-02：AI Service 与 Provider

`commerce_ops.application.ai` 只接收 Application 构造的自然语言、JSON-safe 上下文、输出 Schema 和受控媒体 bytes；不得接收任意文件路径。它不依赖 `product-ingest`，S3-03 负责把 S3-01 结果转换为 AI 输入。

公开合同至少表达：

- Profile 快照：profile key、task type、provider kind、base URL、model、参数、prompt/schema 版本、text/vision 能力、`credential_ref`。
- AI 请求：run ID、profile 快照、prompt、JSON-safe 上下文、受控媒体、输出 Schema。
- AI 结果：成功/失败状态、模型原始文本、结构化 Proposal 或空值、稳定错误/警告、开始/结束时间、冻结配置摘要。
- Provider Port 与 Credential Resolver Port；Application 不导入具体 HTTP 客户端、文件或 secrets 实现。

调用与安全语义：

- LM Studio 与 OpenAI-compatible Remote 均通过同一 Provider Port；一次运行只调用一次，不自动重试、不切模型、不降级。
- Remote API key 只能在调用时通过 `credential_ref` 解析；Profile、请求、结果、异常和公开日志都不得包含 secret。
- 媒体只以显式 bytes 发送；Provider 不得打开路径、遍历文件系统或取得渠道凭证。
- 响应只接受单个 JSON object；非法 JSON、非 object 或 Schema 不合法时保留原始文本并明确失败，不覆盖既有审核稿。
- AI 输出中的价格、成本、库存、发布决定字段由确定性过滤器移除并记录 warning，不进入 Proposal。
- HTTP 传输允许注入，测试不得访问网络；timeout 由调用方显式配置并原样生效。

## 4. 后续集成屏障

S3-01 与 S3-02 合并并各自定向测试通过后，才冻结 S3-03 Intake Session / Proposal Repository / Review / Apply DTO。S3-03 只能在 Application 层组合两个包，禁止让二者反向互相依赖。
