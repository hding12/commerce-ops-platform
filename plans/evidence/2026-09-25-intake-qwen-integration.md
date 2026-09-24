# 入库研究模型集成

2026-09-25。运行源码保持69e3e9e295bac3d3922c9da027918448fd798a20；仅更新受管非敏感配置INTAKE_AI_MODEL：google/gemma-4-31b-it → qwen/qwen3.8-27b，重启Web/Worker。无需改源码、锁文件或重新构建。此前a851041已集成研究提示词规则及150000 B压缩，本轮补齐模型配置。

## 研究依据与限制

只读研究根：/private/tmp/mercado-ops-worktrees/2026-09-23-vlm-e0-research-runner/research/vlm-intake-classification。

- 压缩/模型对照：Qwen 27B、Gemini Flash、Qwen Max均在6商品114图通过；Qwen 27B当次总费用最低。Gemma在60图对照未过Variant exact。单次研究结果不代表长期速度或普遍准确率。
- v41开发集6/6通过，60图另一次重复也通过；新独立盲测严格商品级1/2，不能声称完美泛化。不读取封存原图或用盲测继续调参。
- 线上参数保持temperature=0.2，max_completion_tokens=16384，reasoning={effort:none,exclude:true}，每图二进制严格小于150000 B。
- 生产Prompt仍为已整合的v2，非原封不动v41；保留人工审核、现有产品字段与安全约束。没有伪称在线完整商品质量等同研究测试。
- 现有组合根共用模型：渠道属性/类目辅助与名称建议也会跟随新模型；各自Prompt、任务身份、Schema和权限不变。
- 当前OpenRouter默认路由冒烟返回DekaLLM，与部分研究固定Parasail不同；本轮不引入provider路由参数，不保证复制历史时延/费用。

## 验证及回滚

官方模型目录 https://openrouter.ai/api/v1/models 已核对目标模型支持image输入。通过现有生产Provider与CredentialResolver运行1次合成红色PNG请求，无真实商品资料外发；HTTP200、请求/响应模型均qwen/qwen3.8-27b、返回color=rojo，1.17秒，179 tokens，usage费用0.000047312 USD。这是兼容性冒烟，不是完整Proposal质量评估。

切换前ai_running入库会话计数0。配置只改一键、原配置root私有备份、同目录原子替换；失败恢复原配置。首次健康检查抢在HTTP监听就绪之前，已触发回滚；补充有界就绪等待后重新切换通过。最终脚本退出0，Web/Worker进程模型均为Qwen；write_enabled，mingyue/dzk均启用publisher、HTTP200、can_write=true；三个服务active。

代码/迁移/数据根/依赖未变，写入授权绑定复验仍有效；未绕过或重写门禁。未新增业务行为测试，复用已有Provider/部署链路，实际接口冒烟与运行检查补充本次证据。

远端证据目录：/var/lib/commerce-ops-evidence/intake-qwen-20260925；synthetic-smoke.json、postflight.json与受限配置备份。运维脚本/tmp/switch-intake-qwen.py和/tmp/intake-qwen-smoke.py。不修改商品、库存或渠道发布，不输出凭证；凭证仅由既有Resolver在测试请求时解析。研究文件只读，未修改用户research目录。

研究原文件SHA-256：

- compression-model-comparison-2026-09-24.zh.md: `28ca62e9d976f0adb9ba8535b1fcb7f2cdc38f90c8c9cc113e0d4f0f5926f907`
- results-v41.zh.md: `115a9cb6f663bbf3495df700e9ae019911e826b1369bc949e9978107ef63e542`
- results-v41-generalization-2026-09-24.zh.md: `c3c27f43015acca5fca3bf87d5db7d0aa96addf1e34a3c75e336c3d529d2cf1a`
