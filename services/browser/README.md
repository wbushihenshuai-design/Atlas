# Browser 属主核心（P05，平台无关）

契约 [browser 属主](<../../contracts/README.md>)：browser sessions/pages，导航/标签/截图/正文/动作；
**不做桌面全局输入注入**（那是 desktop 属主）。tools → browser。本目录是 additive 新属主，无冻结 schema。

## 已实现的安全核心（本地可验证，无需真浏览器）

- **独立 profile 隔离**（`profile.py`）：每会话一个应用自有 `user-data-dir`（base/session_id），
  拒绝越界/非法 session id；`assert_not_personal` 拒绝个人浏览器根目录（不复制/不读取个人数据）。
- **启动策略**：`--remote-debugging-port=0`（临时端口）＋`--remote-debugging-address=127.0.0.1`
  ＋非默认 `--user-data-dir`（Chrome 136+ 对默认 profile 忽略调试端口）。**绝不固定端口回退**。
- **DevToolsActivePort 读取**：从 profile 目录读真实端口＋browser ws path；缺失/非法→结构化错误（可重试），无固定回退。
- **权威 target 绑定**（`target.py`）：一会话一权威 target；动作指名不同 target → `TARGET_MISMATCH` 拒绝（防跨 target/跨会话接管）。
- **最小 CDP 客户端**（`cdp.py`）：可注入 transport（websocket 抽象），命令/响应/错误/事件分离；仅 loopback。
- **绑定动作**（`service.py`）：navigate（仅 http/https）/evaluate/screenshot 均校验 target 绑定。

## 测试

```bash
python -m pytest tests/modules/browser -q -p no:cacheprovider
```

profile 隔离/启动参数/端口读取负例、target 绑定、CDP 命令/事件/错误、服务动作绑定与拒跨 target。全部 fake，无真浏览器/网络。

## 仍待做（后续，需真浏览器/逐 OS）

- **per-OS 启动器**：探测已装 Chromium/Edge 可执行路径，subprocess 启动＋读 DevToolsActivePort＋websocket 连接＋进程树回收（只收自己的）。
- **同 target 工作台镜像**：独立可见窗口＋screencast/输入映射；IME/焦点/弹窗/上传下载等价须真浏览器逐项验收（未过不得宣称等价）。
- 标签页管理、对话框、上传/下载、人工接管、登录态持久（独立 profile 内）。
- 真实浏览器验收（主人许可后）；不碰个人 profile，不绕 CAPTCHA。
