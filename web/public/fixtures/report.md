# Atlas 发布简报

版本：WS7 · 第一期  
范围：完整 React UI 与契约 mock  
状态：待主 agent 接真实 URL 验收

## 本次检查

- React + Vite + TypeScript 生产构建：由实跑命令记录结果。
- durable RunEvent：正文、工具、审批、压缩与终态分事件呈现。
- 断线恢复：第三条事件后 mock 主动断流，按 Last-Event-ID 续传。
- 写入安全：审批绑定单次动作；编辑器保存使用强 ETag。

## 产物

1. 本文档：text/markdown，不可变 revision 1。
2. 网页预览：在独立 sandbox iframe 中打开，无脚本、无同源凭据。
3. 图片预览：image/png，经短时预览授权读取。

## 尚未验收

本简报由浏览器内 mock 生成，不代表真实模型、工具或后端已运行。语音与桌面控制保持 feature-off。看板、员工卡和技能开关是本地 fixture，不会伪装成服务端持久状态。

## 接线提醒

公网只应暴露 gateway。internal API 不得因前端需要直接暴露到公网；preview grant 与 approval.required 的精确 JSON 字段需与后端最终 Schema 对齐。
