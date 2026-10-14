# 包装文案仅建议：修正与部署

用户2026-10-14明确要求标题/描述不自动填充，可自行删改，仅显示建议。源码3b10419、800ddce（主线b007e88、f9379de）取消前后端自动追加与固定组合描述清单强制匹配，结构快照、组件映射、库存、权限、渠道payload一致性继续保留。实际文本长度与明确数量矛盾仍校验。历史内容不批量改写。

验证：相关backend190项、frontend65项通过；Node/diff检查通过。CUA真实浏览器合成实际helper/input事件：切为3件包装，标题保持45字符未增加，建议在下方；手动改成14字符标题、15字符描述后不恢复包装文字。未执行生产草稿保存或渠道发布。

仅增量部署5个代码文件，未部署尚在主线的历史资料复用回调hunk；patch fuzz=0通过，备份 `/var/lib/commerce-ops-evidence/packaging-copy-advisory-20261014`。Web/Worker重启active、Caddy active、write_enabled。线上8000发布页读到advisory-v1；已安装纯函数验证标题/描述原样保持。未读取凭证正文、未改正式业务数据。
