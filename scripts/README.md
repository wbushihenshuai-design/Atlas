# 贾维斯（Jarvis / `atlas`）运维与真机验收脚本目录

原散落在 `D:\work\GOOGLE\` 根目录下的可复用真机验收与蓝牙排障脚本已统一收编至此（其余历史一次性探针已归档至 `D:\work\GOOGLE\_archive_ops_20261125\`）：

- `scripts/accept/`：28 面网关全扫（`face-sweep.py`）、X11 桌面控制真机验收（`desktop-accept.py` / `atlas-gtk-fixture.py`）、独立 Chromium 验收（`browser-accept.py`）、Office 四类文档生成验收（`documents-accept.py`）、语音与离线 Whisper 验收（`voice-accept.py` / `asr-accept.py`）及一键总门禁（`vm202-final-accept.sh`）。
- `scripts/bt/`：VM202 MediaTek 7961 蓝牙直通状态诊断、配对核验与连接恢复脚本（注：常驻唤醒守护进程已正式收编至 `services/voice/bt_wake_loop.py` 并由 `deploy/systemd/atlas-bt-wake.service` 托管）。
