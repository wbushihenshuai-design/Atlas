import { useState } from 'react';
import { Eye, FileText, ShieldCheck, Sparkles } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { DocumentKind } from '../api/types';

const kindOptions: Array<{ value: DocumentKind; label: string }> = [
  { value: 'docx', label: 'DOCX · 文档' },
  { value: 'pptx', label: 'PPTX · 演示' },
  { value: 'xlsx', label: 'XLSX · 表格' },
  { value: 'pdf', label: 'PDF · 便携文档' },
];

export function DocumentsPanel() {
  const { mode, generateDocument, documentResult, documentLoading, documentError, openArtifact } = useWorkbench();
  const [kind, setKind] = useState<DocumentKind>('docx');
  const [title, setTitle] = useState('发布简报');
  const [summary, setSummary] = useState('汇总构建、测试与预览产物的检查结果，并列出需要人工确认的高风险操作。');
  const [path, setPath] = useState('');
  if (mode === 'legacy') {
    return <div className="workspace-page"><div className="empty-state"><FileText size={24} /><h3>legacy 模式不提供文档生成 API</h3><p>POST /internal/v1/documents/generate 由 documents 属主提供，只在 /api/v1 模式可用；切换到 http 或 mock 模式后可用。</p></div></div>;
  }
  const canGenerate = !documentLoading && !!title.trim() && (kind === 'xlsx' || !!summary.trim());
  const preview = documentResult?.preview;
  return <div className="workspace-page documents-page">
    <div className="workspace-toolbar"><div><span className="local-only-badge">documents 属主 · P15</span><p>POST /internal/v1/documents/generate · 写入携带 X-Workspace-ID / X-Run-ID / X-Request-ID。</p></div></div>
    <form className="documents-form" onSubmit={(event) => {
      event.preventDefault();
      void generateDocument({ kind, brief: { title: title.trim(), summary: summary.trim() }, data: {}, ...(path.trim() ? { path: path.trim() } : {}) });
    }}>
      <label className="field-label">文档类型<select value={kind} onChange={(event) => setKind(event.target.value as DocumentKind)}>{kindOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select></label>
      <label className="field-label">标题<input value={title} onChange={(event) => setTitle(event.target.value)} placeholder="brief.title" /></label>
      <label className="field-label">输出路径（可选）<input value={path} onChange={(event) => setPath(event.target.value)} placeholder={`documents/brief.${kind}`} /></label>
      <label className="field-label documents-summary">摘要<textarea value={summary} onChange={(event) => setSummary(event.target.value)} disabled={kind === 'xlsx'} placeholder={kind === 'xlsx' ? 'xlsx 只使用 data，brief 不参与生成' : 'brief.summary'} /></label>
      <button className="button primary" type="submit" disabled={!canGenerate}><Sparkles size={15} />{documentLoading ? '生成中…' : '生成文档'}</button>
    </form>
    <p className="panel-note">data 留空时使用服务端默认示例表格/图表；xlsx 生成默认 Data + Summary 工作表。产物不可变，同路径再次生成会前进 revision。</p>
    {documentError && <div className="inline-error" role="alert">{documentError}</div>}
    {documentLoading && <div className="loading-block">正在生成文档并校验产物字节…</div>}
    {documentResult && <section className="document-result" aria-live="polite">
      <div className="panel-section-title"><h2>生成结果</h2><span>revision {documentResult.artifact.revision}</span></div>
      <article className="memory-hit">
        <div className="memory-hit-icon"><FileText size={17} /></div>
        <div>
          <div className="memory-hit-meta"><span>{documentResult.preview.kind.toUpperCase()}</span><code>{documentResult.path}</code><span>{documentResult.artifact.media_type}</span></div>
          <p>sha256 <code className="document-sha">{documentResult.artifact.sha256}</code></p>
          <small>{documentResult.artifact.size_bytes} bytes · {documentResult.artifact.artifact_id} · 创建 run {documentResult.artifact.created_by_run_id}</small>
        </div>
        <button className="button ghost small" onClick={() => void openArtifact(documentResult.artifact)}><Eye size={14} />预览</button>
      </article>
      {preview && <dl className="document-preview-facts">
        <div><dt>kind</dt><dd>{preview.kind}</dd></div>
        {preview.page_count !== null && <div><dt>page_count</dt><dd>{preview.page_count}</dd></div>}
        {preview.slide_count !== null && <div><dt>slide_count</dt><dd>{preview.slide_count}</dd></div>}
        {!!preview.sheets.length && <div><dt>sheets</dt><dd>{preview.sheets.map((sheet) => sheet.name).join(' / ')}</dd></div>}
        <div><dt>视觉预览</dt><dd>{preview.requires_libreoffice_for_visual_preview ? '需要 LibreOffice 渲染' : 'PDF 可直接渲染'}</dd></div>
        <div><dt>授权</dt><dd>{preview.authorization}</dd></div>
      </dl>}
    </section>}
    {!documentResult && !documentLoading && <div className="empty-state subtle"><FileText size={20} /><h3>尚未生成文档</h3><p>选择类型并填写标题与摘要；生成后显示不可变 artifact 与预览描述符。</p></div>}
    <aside className="embedding-note"><ShieldCheck size={18} /><div><strong>预览边界</strong><p>preview 只是安全元数据描述符；可视化预览需要签名、短时、单次授权，Office 格式还需 LibreOffice 渲染。这里不伪造预览画面。</p></div></aside>
  </div>;
}
