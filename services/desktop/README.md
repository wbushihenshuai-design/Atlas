# Desktop 属主安全核心（P06，平台无关）

契约 [desktop 属主](<../../contracts/README.md>)＋[channel-audio-desktop.md §计算机动作](<../../contracts/channel-audio-desktop.md>)
＋[desktop-action.schema.json](<../../contracts/schemas/desktop-action.schema.json>)。additive 新属主。
**只接受 tools 调用；不绕过审批；不承诺 Wayland 全局控制。**

## 已实现的安全核心（本地可验证，无需真桌面）

- **规范化动作哈希**（`action.py`）：`canonical_action_sha256` 绑定 `desktop_session_id/target/kind/arguments/workspace_id`；
  任一字段变化即失效（ApprovalRef 据此绑定，焦点/元素/参数/workspace 改变即失效）。
- **审批分级**：screenshot/wait→never；click/double_click/type/key/scroll/launch→≥policy；
  **submit/send/delete/payment/credential 意图→always（用户本人审批）**。助手只准备动作，**不能自审**。
- **能力门禁**（`capability.py`）：atspi_xtest 全能力；xdg_portal 仅声明 portal 实际支持子集（无全局枚举）；
  不支持→`FEATURE_DISABLED`，**绝不假装成功**。真实 backend probe 可覆盖默认能力集。
- **校验**（`service.py`）：能力→动作哈希一致→审批需求→ApprovalRef 绑定哈希；副作用无审批→`APPROVAL_REQUIRED`。
- **执行＋超时语义**：可注入 per-OS adapter；超时且结果未知→`status=indeterminate`/`effect=unknown`，
  **禁盲目再次点击**；已注入输入无法回滚。

## 测试

```bash
python -m pytest tests/modules/desktop -q -p no:cacheprovider
```

哈希稳定/敏感、审批分级、能力门禁、校验负例、执行成功/超时 indeterminate/未审批先拒。全 fake，无真桌面。

## 仍待做（后续，需真桌面/逐 OS）

- per-OS adapter：X11 AT-SPI2 读控件＋XTEST 注入＋单窗截屏；xdg_portal RemoteDesktop/ScreenCast（PipeWire）；
  Windows UIA/SendInput（同等/更低完整性，不碰 UAC/安全桌面）；macOS AX＋ScreenCaptureKit（独立授权）。
- 执行前重读目标窗口/元素并比对 action hash；截图返回 ArtifactRef（不内嵌图片）；取消尽力停止后续动作。
- 真桌面验收（主人许可后）；Wayland 无全局输入如实返回 FEATURE_DISABLED。
