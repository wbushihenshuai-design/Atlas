# Web 属主（Wave 1 · P04，平台无关）

无状态 HTTP 抓取 / 搜索 / 正文抽取 / SSRF 防护属主（[contracts/README.md](<../../contracts/README.md>) 的 `web`）。
替换 v1 工具里 `fetch_url`/`web_search` 的 `NOT_IMPLEMENTED`：经 [deploy/compose/tools_artifacts_app.py](<../../deploy/compose/tools_artifacts_app.py>)
以属主回调注入 `LegacyAdapter`。**不做有状态浏览器标签页**（那是浏览器自动化的事）。

## 安全边界（guard.py）

- 仅 http/https；拒绝内嵌凭据（userinfo）、空 host、控制字符、非法端口。
- **IP denylist**：loopback / private / link-local(含 169.254.169.254 元数据) / CGNAT(100.64/10) /
  multicast / reserved / 文档/基准段一律拒；IPv6 仅放行全局单播 `2000::/3`，IPv4-mapped 还原成 IPv4 再判。
- **DNS 校验 + IP 钉住**：解析出的**每一个**应答 IP 都须公网，否则拒；实际连接钉住已校验 IP
  （URL 用 IP、`Host` 头保留原域名、HTTPS 用 `sni_hostname`），关闭"校验后再 rebinding"窗口。
- **重定向逐跳复检**：`follow_redirects=False`，手动最多 5 跳，每跳重新解析+校验；跳到私网即拒。
- **大小/时间上限**：原始响应默认 ≤2 MiB、正文按 `max_chars` 截断、超时 25s。错误文案不回显凭据/原始 query。

## 搜索（service.py）

- 供应商可插拔，默认 `DuckDuckGoHtmlProvider`（无密钥）；**不固定绑定 r.jina.ai**。
- 供应商 403/429/5xx 或解析不到结果 → 结构化 `SEARCH_UNAVAILABLE`（retryable + 替代建议），不伪装成功。
- 真实供应商的可达性/反爬是**运行时验收项**，本目录单测用 MockTransport + 注入 DNS，不打真实网络。

## 错误映射

属主抛 `WebError(code, message, retryable)`；组合层翻译成 `ToolError`：
`VALIDATION_FAILED`→400、`FORBIDDEN`(SSRF)→403、`UPSTREAM_UNAVAILABLE`/`SEARCH_UNAVAILABLE`→503。
fetch/search 均为 read/idempotent/effect=none/retry_safe=true（见 tools 契约矩阵 #12/#13）。

## 测试

```bash
python -m pytest tests/modules/web -q -p no:cacheprovider
```

覆盖：IP 公网/非公网判定、URL 语法负例、DNS 混合应答/私网/失败、IP 钉住与 Host 头、
重定向复检/跳私网、大小/字符截断、HTTP 错误 retryable、搜索解析/供应商错误/空结果/空 query。

## 已知限制 / 后续

- DNS 钉住对"同一次连接内"的 rebinding 关闭；多应答保守全拒。极端 CDN 场景若误伤，按 profile 白名单另行评审。
- 默认 DDG HTML 解析对上游改版脆弱 → 返回 honest 错误；生产可换用户自配搜索 API（additive）。
- 缓存（contracts 提到 fetch/search cache）未实现，属后续 additive；当前每次真抓取。
