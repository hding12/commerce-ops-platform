from oauth_callback.auth.models import AuthorizationResult


def render_result_page(result: AuthorizationResult) -> str:
    title = "授权成功" if result.status == "success" else "授权结果已接收"
    detail = "可以返回工具继续下一步。" if result.status == "success" else "请回到工具查看详情。"
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>{title}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; max-width: 720px; margin: 48px auto; padding: 0 16px; }}
    .box {{ border: 1px solid #ddd; border-radius: 12px; padding: 24px; }}
    .muted {{ color: #666; }}
    code {{ background: #f5f5f5; padding: 2px 6px; border-radius: 6px; }}
  </style>
</head>
<body>
  <div class="box">
    <h1>{title}</h1>
    <p>{detail}</p>
    <p><strong>店铺：</strong><code>{result.shop_key}</code></p>
    <p><strong>状态：</strong><code>{result.status}</code></p>
    <p class="muted"><strong>时间：</strong>{result.received_at}</p>
  </div>
</body>
</html>"""
