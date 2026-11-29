# Fake payload 索引

全部为静态、无凭据、无生产连接的最小 JSON 实例，供各服务独立开发和 consumer-driven contract test 使用。时间、ID、hash 均为测试值；fake 通过 Schema 不代表真实音频可解码或文件 hash 与内容匹配。

| Fake | 根 Schema / `$defs` |
|---|---|
| [request-context.json](request-context.json) | `common.schema.json` |
| [event.json](event.json) | `run-event.schema.json`，同时验证 EventEnvelope |
| [model-gateway.json](model-gateway.json) | `model-gateway.schema.json` |
| [run-spec.json](run-spec.json) | `run-spec.schema.json` |
| [run-result.json](run-result.json) | `run-result.schema.json` |
| [tool-spec.json](tool-spec.json) | `tool-spec.schema.json` |
| [tool-call.json](tool-call.json) | `tool-call.schema.json` |
| [tool-result.json](tool-result.json) | `tool-result.schema.json` |
| [artifact-ref.json](artifact-ref.json) | `artifact-ref.schema.json` |
| [workspace-file.json](workspace-file.json) | `workspace-file.schema.json` |
| [memory-record.json](memory-record.json) | `memory-record.schema.json` |
| [memory-search.json](memory-search.json) | `memory-search.schema.json` |
| [channel-message.json](channel-message.json) | `channel-message.schema.json` |
| [channel-receipt.json](channel-receipt.json) | `channel-message.schema.json#/$defs/ChannelReceipt` |
| [audio-chunk.json](audio-chunk.json) | `audio-stream.schema.json` 的 `AudioChunk` 分支 |
| [audio-stop.json](audio-stop.json) | `audio-stream.schema.json` 的 `AudioStop` 分支 |
| [desktop-action.json](desktop-action.json) | `desktop-action.schema.json` |
| [module-hooks.json](module-hooks.json) | `module-hooks.schema.json` |
| [migration-spec.json](migration-spec.json) | `migration-spec.schema.json` |

建议各 agent 同时做三类测试：①这些正例必须通过；②删除任一 required 字段必须失败；③跨 workspace 的引用、错误 etag、未知字段和更高 schema_version 必须被业务层或 Schema 拒绝。事件、音频和审批还需额外测试顺序与代际，这些语义无法仅靠 JSON Schema 表达。
