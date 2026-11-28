# ML 已关闭刊登占用核销实施计划

目标：为已确认关闭的原生单件刊登提供受控核销与机器调用，恢复可发布数量而不改变实物库存。

架构：入口只调用 Application；渠道查询只 GET，SQLite 同事务完成精确占用释放、STOPPED 生命周期、幂等及审计。复用既有存储结构，只有带核销证明的 STOPPED 允许被后续新刊登替代。普通 STOPPED、UNKNOWN 和外部删除语义保持。

技术：Python / FastAPI / SQLite。用户已批准实现和部署；不自动关闭、重建其他刊登。

1. 先补正反例测试：原计划取消但成功发布历史保留、15件精确核销；重复确认、CAS变化、来源占用不明、未知响应、其它可售UP条件、错误账号、远端404均不误释放。
2. 新增 Application closed-listing release preview/confirm、独立只读渠道 gateway、受控 SQLite 核销事务。预览返回绑定远端与本地状态的指纹，确认重新核验。UP按完整销售条件范围核对，不能只查当前item。
3. 新增 API 和机器操作，Admin 独立 inventory.closed_release scope。旧凭证不自动扩权；完善账号权限、错误映射和幂等测试。
4. 补齐后续发布判定，只允许带核销证明的旧链接被新链接替代，保留 supersedes 历史。首版不支持无法证明唯一来源的复杂占用。
5. 修复已核实的 UP 标题无销量门槛，描述能力独立保留。官方依据：用户提供的2026-11-25官方PDF，《User Products》第9页、《Precio por variación》第23–24及28页；网页403不作为无文档证明。
6. 主代理审查差异与风险测试，固定提交，按 C 发布验证数据兼容性及当前完整性；如发现旧版本无法读写新数据则重新按真实风险分类。构建阶段保持服务可写，短时切换后原 enable-writes 和健康验收。
7. 交付公网可复制接口说明、权限及幂等使用方式，核验实际两条目标的预览。未授权的额外关单、重建和库存新增不执行。

测试统一显式临时 COMMERCE_OPS_DATA_ROOT / COMMERCE_OPS_SECRETS_ROOT，定向入口 uv run --project commerce-ops pytest -q commerce-ops/tests/<相关测试>。开发和自动测试不得访问正式运行态。
