"""本地 stdio 转接至受控回环代理。每个请求沿用持续授权客户端的轮换锁。"""
import argparse
import json
import sys
import urllib.request

from .ops_client import _NoRedirect, _session_token, _validate_base_url


def forward(base, token_file, body):
    token = _session_token(base, token_file)
    request = urllib.request.Request(base + "/machine/v1/mcp", data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer " + token,
    })
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    with opener.open(request, timeout=35) as response:
        if response.status == 202:
            return None
        raw = response.read(2_097_153)
        if len(raw) > 2_097_152 or response.headers.get_content_type() != "application/json":
            raise ValueError()
        return json.loads(raw)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--token-file", required=True)
    args = parser.parse_args()
    base = _validate_base_url(args.base_url)
    for line in sys.stdin.buffer:
        ident = None
        try:
            if len(line) > 32768:
                raise ValueError()
            message = json.loads(line)
            ident = message.get("id")
            result = forward(base, args.token_file, line)
            if result is None or ident is None:
                continue
            if result.get("id") != ident:
                raise ValueError()
        except Exception:
            if ident is None:
                continue
            result = {"jsonrpc": "2.0", "id": ident, "error": {
                "code": -32000, "message": "查询未完成，请核对代理和应用授权。"}}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
