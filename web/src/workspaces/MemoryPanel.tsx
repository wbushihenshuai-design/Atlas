import { useEffect, useState } from 'react';
import { Brain, Database, HeartPulse, RefreshCw, Search, ShieldCheck, Trash2 } from 'lucide-react';
import { useWorkbench } from '../state/WorkbenchContext';
import type { MemorySearchRequest } from '../api/types';

const kindNames = { fact: '事实', preference: '偏好', task: '任务', episode: '经历' };
const statusNames = { proposed: '待确认', promoted: '已采纳', rejected: '已拒绝' };
// 属主 emotion-genome 词表（services/memory/personality.py HORMONE_NAMES / RELATION_NAMES）。
// 只是中文标签；属主若返回词表外的维度，面板原样显示 key，不改写、不外推。
const emotionNames: Record<string, string> = {
  oxytocin: '催产素', dopamine: '多巴胺', serotonin: '血清素', cortisol: '皮质醇', adrenaline: '肾上腺素',
  connection: '连接感', possessiveness: '占有欲', jealousy: '嫉妒', security: '安全感',
  dependence: '依赖感', loneliness: '孤独感', death_anxiety: '死亡恐惧',
};
const KIND_LABEL = (kind: string) => kindNames[kind as keyof typeof kindNames] ?? `未声明类型（${kind || '空'}）`;

export function MemoryPanel() {
  const {
    mode: apiMode, searchMemory, memoryResult, legacyMemoryHits, memoryLoading, memoryError,
    forgetMemoryHit, embeddingProfiles, candidates, candidatesError, refreshCandidates,
    correctCandidate, adoptCandidate, rejectCandidate, forgetCandidate,
    emotion, emotionLoading, emotionError, refreshEmotion,
  } = useWorkbench();
  const [query, setQuery] = useState('发布');
  const [mode, setMode] = useState<MemorySearchRequest['mode']>('hybrid');
  const [pendingForget, setPendingForget] = useState<string | null>(null);
  const [editing, setEditing] = useState<{ id: string; text: string; revision: number } | null>(null);
  useEffect(() => { void searchMemory('发布', 'hybrid'); }, []);
  useEffect(() => { void refreshEmotion(); }, []);
  const profile = embeddingProfiles[0];
  const candidateCounts = { proposed: 0, promoted: 0, rejected: 0 };
  for (const candidate of candidates) {
    // 属主 status 词表之外的取值不可能计数：宁可少算，也不把它归到某一类。
    if (candidate.status in candidateCounts) candidateCounts[candidate.status] += 1;
  }
  const emotionDims = emotion ? Object.entries(emotion.values) : [];
  const storedDims = emotion?.stored_values ? Object.entries(emotion.stored_values) : [];
  return <div className="workspace-page memory-page">
    <form className="memory-search" onSubmit={(event) => { event.preventDefault(); void searchMemory(query, mode); }}>
      <label className="search-input"><Search size={18} /><span className="sr-only">检索记忆</span><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="检索事实、偏好、任务或经历" /></label>
      {apiMode !== 'legacy' && <label className="mode-select"><span className="sr-only">检索模式</span><select value={mode} onChange={(event) => setMode(event.target.value as typeof mode)}><option value="keyword">关键词</option><option value="semantic">语义</option><option value="hybrid">混合</option></select></label>}
      <button className="button primary" disabled={memoryLoading}>{memoryLoading ? '检索中…' : '检索'}</button>
    </form>
    <div className="memory-policy"><ShieldCheck size={17} /><p>仅检索当前 workspace 与 principal 可见记录；失败时不会回退为“最近 N 条”。</p><span>limit ≤ 50</span></div>
    {memoryError && <div className="inline-error" role="alert">{memoryError}</div>}
    {apiMode === 'legacy' ? (
      <section className="memory-results" aria-live="polite">
        <div className="panel-section-title"><h2>召回结果（legacy 文本投影）</h2><span>GET /api/memory/search</span></div>
        <p className="panel-note">legacy 只返回文本，无 memory_id/revision/score；遗忘、候选与情绪状态都需要 /api/v1 模式。</p>
        {legacyMemoryHits?.map((text, index) => <article className="memory-hit" key={index}><div className="memory-hit-icon"><Brain size={17} /></div><div><p>{text}</p></div></article>)}
        {legacyMemoryHits && !legacyMemoryHits.length && <div className="empty-state"><Database size={24} /><h3>没有匹配记忆</h3><p>换一个关键词；不会用无关的最近记忆填充结果。</p></div>}
      </section>
    ) : (
      <>
        <section className="memory-results" aria-live="polite" aria-busy={memoryLoading}>
          <div className="panel-section-title"><h2>召回结果</h2>{memoryResult && <span>{memoryResult.mode} · {memoryResult.embedding_profile_id ?? 'FTS'}</span>}</div>
          {memoryLoading && !memoryResult && <div className="loading-block">正在检索记忆…</div>}
          {memoryResult?.hits.map((hit) => <article className="memory-hit" key={hit.memory_id || hit.text}>
            <div className="memory-hit-icon"><Brain size={17} /></div>
            <div>
              <div className="memory-hit-meta">
                <span>{KIND_LABEL(hit.kind)}</span>
                <code>{hit.memory_id || 'memory_id 未声明'}</code>
                <span>{Number.isFinite(hit.revision) ? `revision ${hit.revision}` : 'revision 未声明'}</span>
              </div>
              <p>{hit.text || '（属主未返回 text）'}</p>
              <small>{Number.isFinite(hit.score) ? `score ${hit.score.toFixed(2)} · 仅在相同 mode/profile 内比较` : 'score 未声明 · 无法跨 mode/profile 比较'}</small>
            </div>
            <button
              className={pendingForget === hit.memory_id ? 'button danger small' : 'button ghost small'}
              title="遗忘：删除记录、FTS 与所有向量版本"
              disabled={!hit.memory_id}
              onClick={() => {
                if (pendingForget === hit.memory_id) { setPendingForget(null); void forgetMemoryHit(hit.memory_id, hit.revision); }
                else setPendingForget(hit.memory_id);
              }}
            ><Trash2 size={14} />{pendingForget === hit.memory_id ? '确认遗忘' : '遗忘'}</button>
          </article>)}
          {memoryResult && !memoryResult.hits.length && <div className="empty-state"><Database size={24} /><h3>没有匹配记忆</h3><p>换一个关键词，或切换检索模式；不会用无关的最近记忆填充结果。</p></div>}
        </section>
        <section className="memory-results" aria-live="polite">
          <div className="panel-section-title">
            <h2>自动记忆候选</h2>
            <span>{candidates.length} 条 · 待确认 {candidateCounts.proposed} · 已采纳 {candidateCounts.promoted} · 已拒绝 {candidateCounts.rejected}</span>
            <button className="button ghost small" onClick={() => void refreshCandidates()}><RefreshCw size={13} />刷新</button>
          </div>
          <p className="panel-note">自动记忆先入候选（G0）；采纳前不进入召回。更正与采纳都带 If-Match revision。</p>
          {candidatesError && <div className="inline-error" role="alert">候选 API 未接线：{candidatesError}</div>}
          {candidates.map((candidate) => <article className="memory-hit candidate-row" key={candidate.candidate_id}>
            <div className="memory-hit-icon"><Brain size={17} /></div>
            <div>
              <div className="memory-hit-meta">
                <span>{KIND_LABEL(candidate.kind)}</span>
                <span className={`candidate-status ${candidate.status}`}>{statusNames[candidate.status] ?? '未知状态'}</span>
                <code>{candidate.candidate_id}</code>
                <span>{Number.isFinite(candidate.revision) ? `revision ${candidate.revision}` : 'revision 未声明'}</span>
              </div>
              {editing?.id === candidate.candidate_id ? (
                <form className="candidate-edit" onSubmit={(event) => {
                  event.preventDefault();
                  const draft = editing;
                  setEditing(null);
                  void correctCandidate(draft.id, draft.text, draft.revision);
                }}>
                  <textarea value={editing.text} onChange={(event) => setEditing({ ...editing, text: event.target.value })} aria-label="更正候选文本" />
                  <button className="button primary small" type="submit" disabled={!editing.text.trim()}>保存更正</button>
                  <button className="button ghost small" type="button" onClick={() => setEditing(null)}>取消</button>
                </form>
              ) : <p>{candidate.text || '（属主未返回候选文本）'}</p>}
              {candidate.source_run_id && <small>来源 run：{candidate.source_run_id}</small>}
            </div>
            <div className="candidate-actions">
              {candidate.status === 'proposed' && <>
                <button className="button primary small" onClick={() => void adoptCandidate(candidate.candidate_id, candidate.revision)}>采纳</button>
                <button className="button secondary small" onClick={() => setEditing({ id: candidate.candidate_id, text: candidate.text, revision: candidate.revision })}>更正</button>
                <button className="button ghost small" onClick={() => void rejectCandidate(candidate.candidate_id, candidate.revision)}>拒绝</button>
              </>}
              <button className="button ghost small" title="删除候选" onClick={() => void forgetCandidate(candidate.candidate_id)}><Trash2 size={14} /></button>
            </div>
          </article>)}
          {!candidates.length && !candidatesError && <div className="empty-state subtle"><Database size={20} /><h3>暂无候选</h3><p>run 中产生的自动记忆会先出现在这里。</p></div>}
        </section>
        <section className="memory-results" aria-live="polite" aria-busy={emotionLoading}>
          <div className="panel-section-title">
            <h2>情绪状态（memory 属主）</h2>
            <span>{emotion ? `${emotionDims.length} 个维度 · GET /internal/v1/emotion-state` : 'GET /internal/v1/emotion-state'}</span>
            <button className="button ghost small" disabled={emotionLoading} onClick={() => void refreshEmotion()}><RefreshCw size={13} />{emotionLoading ? '读取中…' : '刷新'}</button>
          </div>
          {emotionError && <div className="inline-error" role="alert">情绪状态不可用：{emotionError}</div>}
          {emotionError && <p className="panel-note">gateway 当前路由清单未包含 memory 的 emotion-state 扩展面（services/gateway/README.md 第 6 条）；面板如实报错，不回退成本地编造的激素数值。</p>}
          {emotionLoading && !emotion && <div className="loading-block">正在读取情绪状态…</div>}
          {!emotionLoading && !emotionError && !emotion && <div className="empty-state subtle"><HeartPulse size={20} /><h3>尚未读取情绪状态</h3><p>点「刷新」重试；没有数据时不显示任何激素/关系数值。</p></div>}
          {emotion && !emotionDims.length && <div className="empty-state subtle"><HeartPulse size={20} /><h3>属主未返回任何激素/关系维度</h3><p>只有属主返回的 0–1 数值维度才会显示；缺失维度不补基线、不推算，也不写入记忆。</p></div>}
          {!!emotionDims.length && <>
            <div className="skill-tags emotion-dims">{emotionDims.map(([key, value]) => <span key={key}>{emotionNames[key] ?? key} {value.toFixed(2)}</span>)}</div>
            <p className="panel-note">
              {emotion?.changed_at ? `最近一次显式变化 ${emotion.changed_at}` : '尚无显式调整（读值全部为基线）'}
              {emotion?.seconds_since_change !== null && emotion?.seconds_since_change !== undefined ? ` · ${Math.round(emotion.seconds_since_change)}s 前` : ''}
              {emotion?.baseline !== null && emotion?.baseline !== undefined ? ` · 基线 ${emotion.baseline.toFixed(2)}` : ' · 基线未声明'}
              {emotion?.decay_half_life_seconds !== null && emotion?.decay_half_life_seconds !== undefined ? ` · 半衰期 ${(emotion.decay_half_life_seconds / 3600).toFixed(1)}h 惰性衰减` : ' · 衰减半衰期未声明'}
            </p>
            {!!storedDims.length && <p className="panel-note">显式存储值（未衰减）：{storedDims.map(([key, value]) => `${emotionNames[key] ?? key} ${value.toFixed(2)}`).join(' / ')}；上方读值已按半衰期衰减，衰减不落盘。</p>}
          </>}
        </section>
      </>
    )}
    <aside className="embedding-note"><Database size={18} /><div><strong>不可变 embedding profile</strong><p>{profile
      ? <><code>{profile.profile_id}</code> · {profile.model} · {profile.dimensions} dimensions · {profile.distance}。不同 profile 不共索引、不直接比较分数。</>
      : 'profile 列表读取中（GET /internal/v1/embedding-profiles）。不同 profile 不共索引、不直接比较分数。'}</p></div></aside>
  </div>;
}