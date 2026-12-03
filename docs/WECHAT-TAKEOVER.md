# 个人微信接管架构（WeChat Takeover）

Atlas 只通过 **操作系统官方辅助功能 API** 接管用户**已安装的官方微信桌面客户端**：
零内存注入、零 DLL 补丁、零数据库破解、零协议逆向。所有写操作先过
「封号风险确认 + 细粒度权限 + 逐次 HUD 审批」三道门禁。

两种部署形态共用同一个原生驱动 `services/hud/wechat_native.py`：

| 形态 | Atlas 运行位置 | 微信所在 | 通道 |
| --- | --- | --- | --- |
| 本机直接接管 | 用户的 Win11 / macOS / Linux 桌面 | 同一台电脑 | OS 辅助功能 API 直接操作 |
| 桌面伴侣（免 SSH） | 无桌面云服务器 / VPS | 用户的 Win11 / Mac 电脑 | 伴侣主动出站 WSS 反向连接 |
| 远程桥接（高级） | 任意 | 另一台 Linux 桌面（wxread 辅助脚本） | HTTPS 桥接节点 |

## 1. Windows 11/10 — UI Automation

```powershell
pip install uiautomation
```

- 支持微信 3.x（窗口类 `WeChatMainWndForPC` / 登录窗 `WeChatLoginWndForPC`）
  与微信 4.x（`Qt51514QWindowIcon`，标题 `微信` / `WeChat`）。
- 消息文本经 Win32 剪贴板（`SetClipboardData(CF_UNICODETEXT)`，UTF-16 安全）粘贴，
  绝不拼接进任何 shell / 按键字符串。
- 未安装 `uiautomation` 时如实返回 `DEPENDENCY_MISSING` 与安装命令，不假装成功。

## 2. macOS — 辅助功能（Accessibility）

零额外 pip 依赖：stdlib `subprocess` 调 `/usr/bin/osascript`（System Events）+ `pbcopy`（UTF-8 stdin）。

首次使用必须授权：**系统设置 → 隐私与安全性 → 辅助功能**，勾选运行 Atlas/伴侣的
终端或 Python。被拒绝（错误 `-1719` / `-25211` / "not allowed assistive access"）
时如实返回 `ACCESSIBILITY_DENIED` 与授权指引。

## 3. Linux 桌面 — AT-SPI2

- 需要 `DISPLAY` / `WAYLAND_DISPLAY`；无桌面服务器如实返回 `HEADLESS_SERVER`。
- 读取走 `gi.repository.Atspi`（`gir1.2-atspi-2.0` / `python3-gi`）。
- 写操作沿用经过验证的 `wxread` + `wechat-send-to` 单驱动 flock 辅助脚本；
  辅助脚本缺失时返回诚实的结构化错误，绝不伪造发送成功。

## 4. 云端伴侣配对（免 SSH）

Atlas 在云上（例如自签 HTTPS 预览端口），微信在你的 Win11/Mac 上：

1. HUD 第 5 步「连接个人微信」→ **生成配对码**（`ATLS-XXXX-XXXX`，10 分钟有效、
   一次性、最多 5 个并存、防爆破限流）。
2. **下载伴侣脚本**（单文件 `atlas_wechat_companion.py`，无需克隆仓库），在你的电脑运行：

   ```bash
   pip install websockets            # Windows 再加: pip install uiautomation
   python atlas_wechat_companion.py --server https://YOUR-ATLAS-HOST:PORT --code ATLS-XXXX-XXXX
   # 自签名证书（局域网预览）追加 --insecure
   ```

3. 配对成功后令牌保存在 `~/.atlas/wechat_companion.json`（0600）；之后直接
   `python atlas_wechat_companion.py --server https://YOUR-ATLAS-HOST:PORT` 自动重连
   （指数退避；服务端吊销后收到 close 4401/4403 干净退出）。
4. 伴侣每 15s 上报本机微信状态心跳；HUD 可远程 **拉起对方微信扫码**、**断开并吊销**。

服务端只持久化 `sha256(token)` 与非敏感设备元数据（0600），明文令牌绝不落服务器磁盘；
WSS 鉴权只认 `Authorization: Bearer` 头（令牌不进访问日志），校验用常数时间比较。
`--status` 可离线打印本机微信检测状态。

## 5. 掉线 / 重新扫码

- 本机：HUD 第 5 步 **启动官方微信扫码**；云端：**拉起对方微信扫码**，
  然后在电脑屏幕上用手机微信扫码。
- 驱动在任何读写前先做诚实登录检查：`NOT_INSTALLED` / `NOT_RUNNING` /
  `HEADLESS_SERVER` / `ACCESSIBILITY_DENIED` / `NEEDS_QR_LOGIN` 立即结构化返回。

## 6. 防封号安全铁律

- **G3 标题强校验**：`send_message` / `voice_call` / `video_call` 先核对当前聊天窗
  标题与目标联系人一致（精确/去空白匹配），不一致立即中止（`TITLE_MISMATCH`），
  绝不按下发送/拨打。
- **G5 回读自证**：发送后回读最新可见气泡，只有确认一致才报 `PROOF_OK`；
  否则 `WEAK_OR_UNCONFIRMED`，**严禁自动重发**（防止重复消息）。
- **通话只报已发起**：`CALL_INITIATED_G3_VERIFIED` 仅表示已拨出响铃，绝不谎称已接听。
- **系统号禁发**：`weixin / newsapp / fmessage / medianote / floatbottle / notifymessage`
  与公众号（`gh_` 前缀）一律硬阻断。
- **单驱动锁**：同一时刻只允许一条命令操作微信窗口，忙时如实返回 `UI_LOCK_BUSY`。
- **权限门禁**：未勾选封号风险确认不能开启任何写权限；发送/加好友/通话逐次 HUD 审批；
  撤销权限或切换连接方式立即使旧授权失效。
- **低频自用**：避免批量加好友、群发、高频呼叫；建议先用小号验证。