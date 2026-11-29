# 测试分层

- `baseline/`：M0/M1 冻结行为，由基线子任务与主 agent 维护。
- `contract/`：跨服务契约与 provider 解析，例如真上游 SSE、tool_call 聚合。
- `modules/`：各工作流自测，默认 fake/临时资源。
- `e2e/`：真实 dumate、MCP、Chromium、X11、音频与企微验收；主 agent 执行。
- `fixtures/`：可审查的合成输入、golden frames 与预期输出。

约束：

1. 测试不读取真实 `config.json`，不写生产 `data/`。
2. 单元测试失败不得靠改 golden 消红；行为变更须先走契约变更。
3. 只有 E2E 能证明真实能力；进程启动、HTTP 200 或静态代码存在不算通过。
4. 资源与权限负例和正例同样必需。
