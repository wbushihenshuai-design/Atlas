# lionbao.com · $1 体验 Key 发放对接（atlasTrialStatus / atlasTrialClaim）

本文档面向站长与上游中转服务运维，说明 Atlas「公众号关注 → 小程序『狮子的宝』点击 → 领取 $1 体验 Key 自动配置」链路的服务端契约、幂等防刷与部署方法。参考实现：[`scripts/trial_issuer_example.py`](../scripts/trial_issuer_example.py)（纯 stdlib + SQLite 幂等账本，含 `--self-test`）。

## 链路总览

```
用户微信扫码关注「狮宝网络」
   └─ Atlas 通过公开 B2 接口验证扫码，HMAC 签名写入本机 data/wechat_activation.json（0600）
用户在微信小程序「狮子的宝」完成一次点击
   └─ 小程序后端（wx.login → code2session 拿到 openid）服务端回调发放器 /trial/miniprogram-click
用户在 Atlas 设置向导点击「领取 $1 体验 Key 并自动配置」
   └─ Atlas 服务端（绝不信任浏览器）携带本机验签通过的 openid + sence_id：
        POST atlasTrialStatus → 展示当前步骤
        POST atlasTrialClaim  → 发放器校验点击 + 幂等 → 上游中转开 $1 限额 Key
   └─ Atlas 服务端对 base_url 安全校验 + 模型对话/工具探测 → 原子写入 data/setup.json（0600）
   └─ 浏览器只收到脱敏 api_key_masked / base_url / model / quota_usd / saved
```

安全边界：

- **浏览器零信任**：领取接口不接受浏览器传来的任何 `openid`、`api_key`、`base_url`、`quota`；身份只来自 Atlas 服务端 HMAC 验签通过的本地激活记录。
- **托管只读**：部署环境显式提供 `LLM_API_KEY` 时，Atlas 在调用上游领取**之前**拒绝覆盖（409），避免浪费一次性领取资格。
- **明文 Key 不落日志**：Atlas 响应与日志只出现脱敏 Key；发放器账本也只存脱敏指纹。
- **base_url 安全校验**：必须 `http://` 或 `https://`、不含凭据/查询参数；云元数据（`169.254.169.254`、`metadata.google.internal`、`fd00:ec2::254` 等）与链路本地地址一律拒绝保存。回环与局域网地址允许（本机 Ollama / 自建中转是一等公民）。

## JSON 契约

两个接口均为 `POST`，`Content-Type: application/json`。Atlas 侧地址由环境变量配置：

| 环境变量 | 默认值 |
|---|---|
| `ATLAS_TRIAL_STATUS_URL` | `https://lionbao.com/wp-json/b2/v1/atlasTrialStatus` |
| `ATLAS_TRIAL_CLAIM_URL` | `https://lionbao.com/wp-json/b2/v1/atlasTrialClaim` |

### 1. `POST /wp-json/b2/v1/atlasTrialStatus`

请求：

```json
{"openid": "oX9z...", "sence_id": "1234567890123456789", "product": "atlas"}
```

响应 `200`：

```json
{"ok": true, "miniprogram_clicked": true, "claimed": false, "quota_usd": 1.0}
```

- `miniprogram_clicked=false` → Atlas 展示「已关注，请去小程序点击」步骤；
- `miniprogram_clicked=true` → Atlas 展示「领取」按钮，`claimed` 用于提示是否已领过；
- 接口未上线时返回 `404` / `501`（或不可达）→ Atlas 诚实降级为「体验额度接口暂未就绪，可先手动填入自己的大模型 API Key」，**不伪造成功**。

### 2. `POST /wp-json/b2/v1/atlasTrialClaim`

请求：同上（`openid` + `sence_id` + `product: "atlas"`）。

成功 `200`：

```json
{"ok": true, "base_url": "https://relay.example.com/v1", "api_key": "<trial-key>", "model": "relay-model", "quota_usd": 1.0}
```

业务拒绝（Atlas 会透传清晰中文提示）：

| HTTP | code | 场景 | Atlas 提示 |
|---|---|---|---|
| `403` | `MINIPROGRAM_CLICK_REQUIRED` | 未完成小程序点击 | 请先打开微信小程序「狮子的宝」完成一次点击，再回来领取 |
| `409` | `ALREADY_CLAIMED` | 该 openid 已领过 | 该微信已领取过体验 Key（每个微信号限领 1 次），不能重复领取 |
| `502` | `UPSTREAM_ERROR` | 中转开 Key 失败 | 领取失败：中转服务开 Key 失败… |

错误体统一：`{"ok": false, "code": "...", "message": "..."}`。

### 3. 小程序点击回调 `POST /trial/miniprogram-click`

由「狮子的宝」小程序**后端**调用（先 `wx.login` 拿 code，再 `code2session` 换 openid，确保 openid 真实），请求头 `X-Trial-Admin-Key: <管理员密钥>`：

```json
{"openid": "oX9z..."}
```

响应 `200`：`{"ok": true, "miniprogram_clicked": true}`；密钥缺失/错误 → `403`。
运维也可在发放器主机本地执行 `python3 scripts/trial_issuer_example.py --mark-clicked <openid>` 补记。

### 4. 上游中转开 Key（发放器 → 中转服务）

发放器调用 `POST {TRIAL_UPSTREAM_BASE_URL}/admin/trial-keys`，请求头 `Authorization: Bearer {TRIAL_UPSTREAM_ADMIN_KEY}`：

```json
{"openid": "oX9z...", "product": "atlas", "quota_usd": 1.0}
```

中转服务响应：`{"base_url": "...", "api_key": "...", "model": "..."}`。中转侧应把该 Key 的额度硬限制为 `quota_usd`（$1），并建议设置有效期；发放器不保存明文 Key。

## 幂等防刷

- **1 openid 限领 1 次**：SQLite 账本 `claims.openid PRIMARY KEY` + `INSERT OR IGNORE`，并发重复领取也只有一笔成功，其余 `409 ALREADY_CLAIMED`；重复领取不会重复调用上游开 Key。
- **$1 限额**：`TRIAL_QUOTA_USD`（默认 `1.0`）为每笔发放的硬上限，透传给上游开 Key 与 Atlas 展示。
- **点击前置**：未记录小程序点击的 openid 一律 `403 MINIPROGRAM_CLICK_REQUIRED`。
- **sence_id 留痕**：账本记录领取时的 `sence_id`，便于与扫码激活记录对账。
- Atlas 侧另有本机 HMAC 激活验签兜底：手写假 `wechat_activation.json` 无法发起领取。

## 部署命令（站长接入）

```bash
# 1. 环境变量（示例值全部替换为你自己的；切勿写入仓库）
export TRIAL_UPSTREAM_BASE_URL="https://你的中转服务域名"
export TRIAL_UPSTREAM_ADMIN_KEY="你的中转管理员密钥"
export TRIAL_QUOTA_USD=1.0
export TRIAL_ISSUER_DB=/var/lib/atlas-trial/ledger.sqlite3
export TRIAL_ISSUER_HOST=127.0.0.1 TRIAL_ISSUER_PORT=8123

# 2. 自测（零网络、零依赖）
python3 scripts/trial_issuer_example.py --self-test

# 3. 启动（建议 systemd 托管；仅监听回环，由 Nginx 反代公网 HTTPS）
python3 scripts/trial_issuer_example.py

# 4. Nginx 站点（lionbao.com）内反代三个路径到发放器：
#   location = /wp-json/b2/v1/atlasTrialStatus { proxy_pass http://127.0.0.1:8123; }
#   location = /wp-json/b2/v1/atlasTrialClaim  { proxy_pass http://127.0.0.1:8123; }
#   location = /trial/miniprogram-click        { proxy_pass http://127.0.0.1:8123; }
```

Atlas 客户端默认即指向 `https://lionbao.com/wp-json/b2/v1/atlasTrialStatus|atlasTrialClaim`；自托管发放器时在 Atlas 部署环境改 `ATLAS_TRIAL_STATUS_URL` / `ATLAS_TRIAL_CLAIM_URL` 即可（见 `.env.example`）。

## 验收口径

- 单元测试：`tests/modules/hud/test_trial_claim.py`（未扫码 / 未点击 / 上游未上线降级 / 篡改激活拒绝 / 浏览器伪造忽略 / 托管只读 / 正常领取→测连→0600 原子保存→重启生效 / 发放器幂等）。
- 视觉验收记录见 [FIRST-RUN-VISUAL-QA.md](FIRST-RUN-VISUAL-QA.md)。
