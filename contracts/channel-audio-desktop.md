# 渠道、音频与桌面

Schemas：[ChannelMessage/Receipt](schemas/channel-message.schema.json)、[AudioChunk/Stop](schemas/audio-stream.schema.json)、[DesktopAction/Result](schemas/desktop-action.schema.json)。

## 企业微信消息、附件与回执

`wecom` 独占回调验证、外部 ID 映射与消息去重。外部用户先映射为 `chn_…` principal，再绑定 workspace；不能信任回调正文自报的 workspace 或 scope。

### 入站

1. 在读取正文前验证企业微信签名/加密、时间戳和 nonce；原始 secret 只用 SecretRef。
2. 以 `(channel,external_message_id)` 唯一去重。重复回调返回原接收结果，不创建第二个 run。
3. 文本/附件规范化为 ChannelMessage；附件先通过 artifacts API 写入，得到 ArtifactRef，不进入事件 base64。
4. 创建 run 时带 `correlation.request_id/run_id`，channel adapter 通过 gateway 调用，不直接写 run schema。
5. 无法识别的附件返回明确能力错误；不要把文件名当已读取内容。

### 出站与回执

- 异步出站由 `channel.outbound.requested` 事件驱动；wecom 以内部 `message_id` 做 Idempotency-Key，外部重试不得重复发送。
- 状态依次为 `accepted → sent → delivered → read`，允许供应商只提供子集；`failed` 可在任一非终态出现并带结构化 error。
- 回执以 `(receipt_id,message_id,status)` 幂等记录，不能因较迟到账把 `read` 覆盖为 `sent`。
- 回执事件携带外部 message ID 与内部 correlation，但不带访问 token；长期存储外部原始 payload 的保留期必须独立配置。
- 出站附件校验 ArtifactRef 的 workspace/revision、大小和渠道 MIME 限制；外部下载链接必须短时授权，不能公开永久预览 URL。

## 音频分片、stop 与代际

实时传输建议使用二进制 WebSocket 帧，控制面 JSON 仍遵循 AudioChunk/AudioStop；`data_base64` 仅用于 JSON 传输和 fake。每片 20–250ms，PCM 使用有符号小端 16bit；Opus 必须带 sample_rate/channels，不允许接收方猜。

| 字段 | 语义 |
|---|---|
| `session_id` | 一次全双工语音连接/会话；与 conversation session_id 不同 |
| `generation` | 从 1 递增的代际；每次 barge-in、重新说话或新 TTS 输出先递增 |
| `seq` | 在 `(session_id,generation)` 内从 1 连续递增；不可跨代比较 |
| `final` | 当前 generation 最后一片；final 后该代不再接受 chunk |
| `run_id` | 与音频关联的 run，可为 null；stop 的 run_cancel 必须非空 |
| `after_seq` | stop 生效前最后允许播放/处理的序号，消费者可更早停止 |

### 打断顺序

1. 收到用户 barge-in，voice 立即在本地停止播放并发布当前 generation 的 AudioStop；不等待 run/model 确认。
2. 递增 generation，再开始新音频；旧代迟到的 chunk、STT partial、TTS 回调一律丢弃并记录指标。
3. `reason=run_cancel` 时同时通过 gateway 请求 run cancel；`user_barge_in` 是否取消 run 由客户端策略显式决定，不能隐式必然取消。
4. STT partial 只作 transient 事件，不能成为持久用户消息；final transcript 经确认后才创建 run 输入。
5. stop 是幂等控制，重复 stop_id 返回首次结果；同 generation 更大 after_seq 不恢复已停止播放。

音频背压使用有界抖动缓冲（建议目标 200ms、硬上限由部署公布），不得无界积压。超时丢弃的是旧代/transient 音频；final transcript 和 RunEvent 仍按 durable 规则处理。

## 计算机动作与 ApprovalRef

桌面目标为原生 Linux：X11 下 AT-SPI2 读取控件、XTEST 注入输入、X11 单窗截屏。`backend=xdg_portal` 只声明 portal 实际支持的截屏/输入能力；Wayland 无全局窗口枚举/全局输入时返回 `FEATURE_DISABLED` 或 `FORBIDDEN`，不能假装成功。

- 动作以元素 `element_id` 优先，坐标为最后手段；执行前重新读取目标窗口/元素并比对 action hash。
- `click/type/key/launch` 等有副作用动作至少 `approval=policy`；涉及提交、发送、删除、付款或凭据输入时必须 `always`，并由用户本人审批。助手只准备动作，不能自行批准。
- ApprovalRef 绑定 DesktopAction 的规范化字段，包括 `desktop_session_id/target/kind/arguments/workspace_id`。窗口焦点、元素、参数或 workspace 改变即失效。
- screenshot 返回 ArtifactRef，不内嵌图片；可能含隐私，默认 `artifacts:read` 与 workspace ACL 仍需通过。
- type/key/click 超时后结果可能已发生，无法确认时 `status=indeterminate`、`effect=unknown`；不能盲目再次点击。
- 桌面服务只接受 tools 的调用，工具取消到达后尽力停止后续动作；已注入的输入无法“回滚”，在结果中明确列出已完成步骤。
