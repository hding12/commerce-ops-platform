# 已关闭 ML 刊登：释放占用与重新发布

适用范围：Commerce Ops 原生发布、单 SKU、单件包装、明确关闭且无销量的 ML 刊登，包括 User Product。只核销本地渠道占用，不增加或减少实物 `on_hand`，不删除远端商品。未知结果、来源不明、其它仍可售的同 UP 刊登、复杂包装暂不支持。

## 权限与地址

公网基础地址为你的 Commerce Ops HTTPS 站点。使用 **Admin** 凭证且显式包含 `inventory.closed_release`；旧 Token 不会自动增加权限。查询商品链接和库存还分别需要 `channel.read`、`inventory.read`。

以下全部为占位示例，替换 `BASE`、`ACCOUNT`、`LISTING_KEY`。`LISTING_KEY` 是平台链接键，不是 `MLC...` 外部编号。凭证不要贴到对话或日志。

```bash
BASE='https://你的站点'
ACCOUNT='店铺账号键'
PRODUCT='商品key'
TOKEN_FILE="$HOME/.local/share/commerce-ops/machine-access/closed-release.token"
TOK=$(cat "$TOKEN_FILE")

# 应当看到 inventory.closed_release_preview / inventory.closed_release_confirm
curl --fail-with-body -sS "$BASE/machine/v1/capabilities" \
  -H "Authorization: Bearer $TOK"

# 以 external_listing_id 找到目标 listing_key
curl --fail-with-body -sS "$BASE/machine/v1/channel/products/$PRODUCT/listings" \
  -H "Authorization: Bearer $TOK"
```

## 预览，再确认

```bash
LISTING_KEY='平台返回的listing_key'
export LISTING_KEY
python3 - <<'PY' > release-preview-request.json
import json, os
print(json.dumps({'listing_key':os.environ['LISTING_KEY']}))
PY
curl --fail-with-body -sS \
  "$BASE/machine/v1/channel/accounts/$ACCOUNT/closed-listing-releases/preview" \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: closed-release-preview-001' \
  --data-binary @release-preview-request.json > release-preview.json
cat release-preview.json
```

检查外部编号、SKU 和拟释放数量。服务会读取 ML 当前状态及 UP 全部销售条件，不根据调用方传入的数量释放。

```bash
python3 - <<'PY' > release-confirm-request.json
import json
p=json.load(open('release-preview.json'))['data']
print(json.dumps({'listing_key':p['listing_key'],
 'expected_fingerprint':p['expected_fingerprint'],
 'reason':'已核对远端关闭，释放原刊登占用用于重新发布'}))
PY
curl --fail-with-body -sS \
  "$BASE/machine/v1/channel/accounts/$ACCOUNT/closed-listing-releases/confirm" \
  -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: closed-release-confirm-001' \
  --data-binary @release-confirm-request.json

# 回读：on_hand不变、confirmed_allocated下降、remaining_publishable增加
curl --fail-with-body -sS "$BASE/machine/v1/products/$PRODUCT/inventory-workspace" \
  -H "Authorization: Bearer $TOK"
unset TOK
```

每个目标使用独立确认幂等键。连接中断时保留**原请求文件和原幂等键**重试，不能改键重复释放。指纹过期先重新预览，不手工修改指纹。核销成功后，使用已有发布流程创建新计划、校验、确认；旧计划和旧 MLC 编号保留，不尝试重新激活 `closed` 刊登。

## 在线 UP 标题优先原地更新

不要为了改标题先关闭在线刊登。已有接口使用 `channel.content.read` / `channel.content.draft` / `channel.content.execute` 三个独立 scope：

1. `POST /machine/v1/channel/content/accounts/{account_key}/read`，body `{"item_ids":["MLC1234567890"]}`。
2. 确认返回 `title_editable: true`，取得 `fingerprint` 和 `affected_item_ids`。同 Family 改名会影响关联刊登，不逐颜色发冲突标题。
3. `POST .../preview`，body `{"targets":[{"item_id":"MLC1234567890","title":"新的西语名称","expected_fingerprint":"读取返回的fingerprint"}],"reason":"纠正文案"}`。
4. 检查预览全部影响范围，再 `POST .../plans/{plan_id}/confirm`，body `{"expected_version":1}`，版本以实际预览为准。
5. `GET .../plans/{plan_id}` 回读；未知状态使用 `POST .../plans/{plan_id}/reconcile`、body `{}`，不创建新计划盲重发。

以上 POST 同样携带 `Idempotency-Key`。UP 的任一关联销售条件已有销量或销量状态不明时，系统阻止改名；描述仍可单独编辑。官方资料说明改名可能重组 Family，若回读不能证明完成，仍保留待核对，不冒充成功。
