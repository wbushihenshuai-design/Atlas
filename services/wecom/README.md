# WeCom 渠道属主安全核心（P16，平台无关）

契约 [channel-audio-desktop.md §企业微信](<../../contracts/channel-audio-desktop.md>)。additive 新属主。
**外部用户先映射 `chn_` principal 再绑 workspace；不信任回调正文自报的 workspace/scope。**

## 已实现的安全核心（本地可验证）

- **签名＋时间戳校验**（`security.py`）：`msg_signature = SHA1(sort(token,timestamp,nonce,encrypt))`，
  常数时间比对（`hmac.compare_digest`）；时间戳新鲜度窗口（默认 ±300s）；**读正文前校验**。secret 仅 SecretRef。
- **去重**（`inbound.py`）：`(channel,external_message_id)` 首次 claim True、重复 False（重复回调不建第二个 run）；
  有界内存防膨胀。**生产须持久化唯一去重（SQLite 属主表）跨重启**。
- **principal 映射**：外部用户→确定性 `chn_<sha256[:32]>`，kind=channel，workspace/scopes 来自服务端配置（最小权限）。
- **回调正文 AES 解密**（`crypto.py`，WXBizMsgCrypt）：`AESKey=Base64Decode(EncodingAESKey+"=")`（32B），
  IV=key[:16]，AES-256-CBC；明文=16B 随机＋4B 网络序 msg 长度＋msg＋corpId 后缀，PKCS7 按官方 32B 块去填充；
  corpId 常数时间比对。篡改密文/错误 corpId/坏填充/坏 base64/坏密钥均抛结构化 `WecomError`
  （`CIPHERTEXT_INVALID`/`PADDING_INVALID`/`PAYLOAD_INVALID`/`CORP_ID_MISMATCH`/`AES_KEY_INVALID`）。
  `verify_echostr` 先签名＋时间戳后解密（GET 验证）；`encrypt` 供回复/echostr 往返。
  **CBC 本身不校验 msg 字节篡改，完整性由前置 msg_signature SHA1 保证（契约：读正文前验签）。**
- **出站回执状态机**（`receipts.py`）：`accepted→sent→delivered→read`（允许供应商子集），`failed` 可在任一非终态出现且必须带结构化 error；
  `read`/`failed` 为终态。`(receipt_id,message_id,status)` 幂等（重复回放返回原记录）；迟到低态/同态不降级（read 永不回 sent）。
  事件信封为固定字段白名单（receipt/correlation/state），correlation 只透传 request_id/run_id、error 只透传 code/message/retryable，
  **访问 token 无法进入事件**。生产须持久化回执（属主表）跨重启。

## 测试

```bash
python -m pytest tests/modules/wecom -q -p no:cacheprovider
```

签名排序 SHA1/有效/篡改/过期/非整数时间戳、去重首claim/重复/异消息异渠道/有界、映射确定性/服务端绑定；
AES 往返（含中文/空串/填充边界）、篡改密文/坏 base64/坏填充/坏密钥/错误 corpId 拒绝、echostr 验签后解密；
回执全链路/幂等回放/不降级/子集/failed 终态/白名单无 token。

## 仍待做（后续，需真实企业凭据验收）

- 完整回调路由（GET 验证 echostr / POST 消息）接入 gateway（由主 agent 集成）。
- ChannelMessage 规范化＋附件经 artifacts API（不进事件 base64）＋correlation 创建 run（经 gateway）。
- 出站：`channel.outbound.requested` 事件驱动，内部 message_id 幂等；出站附件 ArtifactRef 校验＋短时授权下载链接。
- 真实企业测试账号验收（主人许可后）；单企业白名单。
