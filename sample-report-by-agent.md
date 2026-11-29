# Linux 6.12 内核发布日期

**结论：Linux 6.12 于 2024 年 11 月 17 日（星期日）发布**，由 Linus Torvalds 宣布。
（kernel.org 上 6.12 源码包的归档时间戳为 2024-11-18 04:49 UTC，即公告之后的打包上传时间，是同一版本。）

## 主要特性（摘自 KernelNewbies）

- 主线合并 PREEMPT_RT 实时支持（历时约 20 年）
- EEVDF 调度器支持完善，并可通过 BPF（sched_ext）编写调度算法
- panic 屏幕打印带调试信息的二维码
- Device Memory TCP（TCP 载荷零拷贝到 DMABUF 区域）
- IPE（Integrity Policy Enforcement），限制只执行来自完整性保护存储的二进制
- ARM 内存保护键（Permission Overlay Extension）
- XFS 支持大于内存页的块大小

## 来源

1. KernelNewbies — Linux 6.12（"Linux 6.12 was released on Sunday, 17 Nov 2024"）
   https://kernelnewbies.org/Linux_6.12
2. kernel.org 官方源码归档目录（linux-6.12.tar.xz 时间戳 2024-11-18）
   https://www.kernel.org/pub/linux/kernel/v6.x/

## 备注

- 本次检索时 `web_search` 工具返回 HTTP 403（DuckDuckGo 端点不可用），因此两条来源均通过 `fetch_url` / `curl` 直接抓取验证。
- v6.12 是 LTS 分支（预计维护至 2026 年底）。