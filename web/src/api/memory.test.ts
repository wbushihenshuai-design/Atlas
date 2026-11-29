import { describe, expect, it } from 'vitest';
import { createMockClient } from './mock/server';
import { ApiError } from './transport';
import type { MemorySearchRequest } from './types';

const search = (query: string): MemorySearchRequest => ({
  workspace_id: 'ws_019b0000-0000-7000-8000-000000000002',
  query, mode: 'hybrid', limit: 8, embedding_profile_id: 'emb_fake_v1',
  filters: { kinds: ['fact', 'preference', 'task', 'episode'], session_id: null, include_expired: false },
});

const HIT_TEXT = '发布简报必须列出构建、测试和未验收项，不把 mock 结果称为真实验收。';
const HIT_ID = 'mem_019b0000-0000-7000-8000-000000000031';
const CANDIDATE_ID = 'cand_019b0000-0000-7000-8000-000000000041';

describe('记忆属主路由（mock 契约面）', () => {
  it('召回返回 seeded hits；遗忘后不再召回（DELETE + If-Match）', async () => {
    const { client } = createMockClient();
    const before = await client.searchMemories(search('发布'));
    expect(before.hits.map((hit) => hit.memory_id)).toContain(HIT_ID);
    await client.forgetMemory(HIT_ID, 3);
    const after = await client.searchMemories(search('发布'));
    expect(after.hits.map((hit) => hit.memory_id)).not.toContain(HIT_ID);
    const error = await client.getMemory(HIT_ID).catch((reason: unknown) => reason);
    expect((error as ApiError).contract.code).toBe('NOT_FOUND');
  });

  it('遗忘时 If-Match revision 不匹配 → 409 REVISION_CONFLICT，记录保留', async () => {
    const { client } = createMockClient();
    const error = await client.forgetMemory(HIT_ID, 1).catch((reason: unknown) => reason);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(409);
    expect((error as ApiError).contract.code).toBe('REVISION_CONFLICT');
    const record = await client.getMemory(HIT_ID);
    expect(record.text).toBe(HIT_TEXT);
  });

  it('候选：列表 → 更正（If-Match，revision+1）→ 采纳为正式记忆并可召回', async () => {
    const { client } = createMockClient();
    const list = await client.listMemoryCandidates();
    expect(list.candidates).toHaveLength(2);
    expect(list.candidates.every((candidate) => candidate.status === 'proposed')).toBe(true);

    const corrected = await client.correctCandidate(CANDIDATE_ID, '发布前必须先跑 vitest 与 tsc（更正版）。', 1);
    expect(corrected.revision).toBe(2);
    expect(corrected.text).toContain('更正版');

    const record = await client.approveCandidate(CANDIDATE_ID, 2, 'workspace');
    expect(record.memory_id).toMatch(/^mem_/);
    expect(record.visibility).toBe('workspace');
    expect(record.text).toContain('更正版');

    const promoted = (await client.listMemoryCandidates()).candidates.find((candidate) => candidate.candidate_id === CANDIDATE_ID);
    expect(promoted?.status).toBe('promoted');
    const hits = await client.searchMemories(search('更正版'));
    expect(hits.hits.map((hit) => hit.memory_id)).toContain(record.memory_id);
  });

  it('候选：错误 revision → 409；拒绝后不能重复采纳', async () => {
    const { client } = createMockClient();
    const conflict = await client.correctCandidate(CANDIDATE_ID, 'x', 99).catch((reason: unknown) => reason);
    expect((conflict as ApiError).contract.code).toBe('REVISION_CONFLICT');
    await client.rejectCandidate(CANDIDATE_ID, 1);
    const rejected = (await client.listMemoryCandidates()).candidates.find((candidate) => candidate.candidate_id === CANDIDATE_ID);
    expect(rejected?.status).toBe('rejected');
    const again = await client.approveCandidate(CANDIDATE_ID, 1).catch((reason: unknown) => reason);
    expect((again as ApiError).contract.code).toBe('CONFLICT');
  });

  it('候选遗忘（DELETE）后从列表消失', async () => {
    const { client } = createMockClient();
    await client.forgetCandidate(CANDIDATE_ID);
    const list = await client.listMemoryCandidates();
    expect(list.candidates.map((candidate) => candidate.candidate_id)).not.toContain(CANDIDATE_ID);
  });

  it('embedding profile 列表公布不可变定义', async () => {
    const { client } = createMockClient();
    const { profiles } = await client.listEmbeddingProfiles();
    expect(profiles[0]).toMatchObject({ profile_id: 'emb_fake_v1', dimensions: 1024, distance: 'cosine' });
  });
});