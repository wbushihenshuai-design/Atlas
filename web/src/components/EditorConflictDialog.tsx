import { useEffect, useRef } from 'react';
import { AlertTriangle, GitMerge, X } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';

export function EditorConflictDialog() {
  const { file, resolveFileConflict } = useWorkbench();
  const continueRef = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (file?.conflict) continueRef.current?.focus(); }, [file?.conflict]);
  if (!file?.conflict) return null;
  return <div className="modal-backdrop"><section className="modal conflict-modal" role="dialog" aria-modal="true" aria-labelledby="conflict-title">
    <div className="modal-heading"><div><span className="modal-kicker">409 REVISION_CONFLICT</span><h2 id="conflict-title">文件已被另一会话修改</h2></div><AlertTriangle size={22} /></div>
    <p>你的修改尚未丢失。服务端从 revision {file.revision} 前进到 {file.conflict.latestRevision}；请重读并合并，系统不会用“最后写入”覆盖。</p>
    <div className="conflict-diff"><section><h3>你的未保存版本</h3><pre>{file.content}</pre></section><section><h3>服务端最新版本</h3><pre>{file.conflict.latestContent}</pre></section></div>
    <div className="modal-actions"><button ref={continueRef} className="button secondary" onClick={() => resolveFileConflict('mine')}><X size={15} />继续编辑并手动合并</button><button className="button primary" onClick={() => resolveFileConflict('latest')}><GitMerge size={15} />载入最新版本</button></div>
  </section></div>;
}
