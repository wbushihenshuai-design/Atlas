# LibreOffice 缺失项与验收说明（WS2b）

## 本次环境结论

- 本轮实现和测试在 **Win11 本机工作区**执行，不是 VM202。
- 本机 PATH 中 `soffice=MISSING`、`libreoffice=MISSING`。未进行全局安装、未运行 apt、未修改现有 `.venv`。
- 因此本机真实 LibreOffice 渲染/重算集成测试应显示 skip；不能把 fake-runner 通过或独立 ReportLab PDF 通过描述为“已验证 LibreOffice”。
- VM202 是否安装 LibreOffice 本轮尚未实测，需主 agent/操作员在 VM202 执行下面的只读探针。

## VM202 只读探针

```bash
command -v soffice || command -v libreoffice || true
soffice --headless --version 2>/dev/null || true
dpkg-query -W -f='${Package}\t${Status}\t${Version}\n' \
  libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress 2>/dev/null || true
```

需要四项能力：headless 进程、Writer DOCX 导出、Impress PPTX 导出、Calc XLSX 打开/保存并重算公式。只安装核心但不装 Writer/Impress/Calc 会留下对应能力缺口。

## 缺失时的操作员命令

以下是**说明，不是本轮已执行动作**。WS2b 不自行全局安装；由主人/主 agent 明确批准后在 VM202 执行：

```bash
sudo apt-get update
sudo apt-get install libreoffice-core libreoffice-writer libreoffice-calc libreoffice-impress
soffice --headless --version
```

不需要 LibreOffice 的 DOCX/PPTX/XLSX 生成、独立 PDF 生成、回读、安全校验、预览描述和授权测试不依赖上述安装。

## 安装后的真实集成验收

使用 WS2b 独立临时 venv（不要改仓库现有 `.venv`）：

```bash
python3 -m venv /tmp/atlas-documents-venv
/tmp/atlas-documents-venv/bin/pip install -r services/documents/requirements-dev.txt
cd /path/to/atlas
/tmp/atlas-documents-venv/bin/python -m pytest tests/modules/documents -q
```

其中 `test_real_libreoffice_render_and_recalculate` 在探测到 `soffice` 时执行真实 DOCX→PDF 和 XLSX 重算，并检查 PDF 页数/文本、公式保留以及缓存值 `Revenue!B5=390`、`Revenue!D2=-10`。未安装时该测试明确 skip，其余测试继续运行。

## 适配器安全边界

`services.documents.LibreOfficeAdapter` 使用参数数组（无 shell）、独立临时 UserInstallation profile、120 秒超时和自动清理临时目录；输入先经过 OOXML 宏/外链/路径/压缩检查，输出经大小、格式与回读校验。最终产物仍只通过注入的 `ArtifactStorage.put_bytes` 提交，公共 API 不接收宿主任意输入/输出路径。
