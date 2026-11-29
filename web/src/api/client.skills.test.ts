import { describe, expect, it } from 'vitest';
import { PRINCIPAL, WorkbenchClient } from './client';
import { createMockClient } from './mock/server';
import type { SkillDetail, SkillSummary } from './types';
import type { ApiTransport } from './transport';

const SKILL = 'demo.plugin/reader';

const summary: SkillSummary = {
  name: SKILL,
  version: '0.1.0',
  enabled: false,
  description: '只读文件摘要。',
  permissions: ['artifacts:read'],
  installed_at: '2026-11-19T10:00:00Z',
  updated_at: '2026-11-19T10:00:00Z',
};

const detail: SkillDetail = { ...summary, status: 'installed', commit: 'f'.repeat(40) };

function capturingTransport(payload: unknown = {}) {
  const calls: { path: string; init?: RequestInit }[] = [];
  const transport: ApiTransport = {
    async request<T>(path: string, init?: RequestInit): Promise<T> {
      calls.push({ path, init });
      return payload as T;
    },
    async requestText(): Promise<string> {
      return '';
    },
    async stream(): Promise<Response> {
      return new Response('');
    },
  };
  return { transport, calls };
}

describe('skills 管理面 client 方法（G0#13）', () => {
  it('listSkills GET /api/v1/skills，解包 skills 信封并回填计数', async () => {
    const { transport, calls } = capturingTransport({ skills: [summary] });
    const client = new WorkbenchClient(transport);
    const inventory = await client.listSkills();
    expect(calls[0].path).toBe('/api/v1/skills');
    expect(calls[0].init).toBeUndefined();
    expect(inventory.skills.map((skill) => skill.name)).toEqual([SKILL]);
    expect(inventory.installed).toBe(1);
    expect(inventory.enabled).toBe(0);
  });

  it('getSkill 保留 R7 限定名 <plugin>/<skill>，只逐段编码', async () => {
    const { transport, calls } = capturingTransport(detail);
    const client = new WorkbenchClient(transport);
    const result = await client.getSkill(SKILL);
    expect(calls[0].path).toBe('/api/v1/skills/demo.plugin/reader');
    expect(result.commit).toBe('f'.repeat(40));
  });

  it('toggleSkill POST 恰为 {"enabled":bool}，带 JSON 头', async () => {
    const { transport, calls } = capturingTransport(detail);
    const client = new WorkbenchClient(transport);
    await client.toggleSkill(SKILL, false);
    expect(calls[0].path).toBe('/api/v1/skills/demo.plugin/reader/toggle');
    const init = calls[0].init!;
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json');
    expect(JSON.parse(String(init.body))).toEqual({ enabled: false });
  });

  it('confirmSkill POST 恰为 {"approver":"usr_…"}', async () => {
    const { transport, calls } = capturingTransport({ ...detail, enabled: true });
    const client = new WorkbenchClient(transport);
    const result = await client.confirmSkill(SKILL, PRINCIPAL.principal_id);
    expect(calls[0].path).toBe('/api/v1/skills/demo.plugin/reader/confirm');
    expect(calls[0].init!.method).toBe('POST');
    expect(JSON.parse(String(calls[0].init!.body))).toEqual({ approver: PRINCIPAL.principal_id });
    expect(result.enabled).toBe(true);
    expect(result.name).toBe(SKILL);
  });
});

describe('skills mock 传输路由', () => {
  it('list/detail/toggle/confirm 与 usr_ approver 校验一致', async () => {
    const { client } = createMockClient(4, 10);
    const inventory = await client.listSkills();
    expect(inventory.installed).toBe(3);
    expect(inventory.skills.map((skill) => skill.name)).toContain(SKILL);

    const before = await client.getSkill(SKILL);
    expect(before.enabled).toBe(false);
    expect(before.commit).toBe('9'.repeat(40));

    const toggled = await client.toggleSkill(SKILL, true);
    expect(toggled.enabled).toBe(true);
    const disabled = await client.toggleSkill(SKILL, false);
    expect(disabled.enabled).toBe(false);

    await expect(client.confirmSkill(SKILL, 'svc_019b0000-0000-7000-8000-000000000099'))
      .rejects.toMatchObject({ status: 400, contract: { code: 'VALIDATION_FAILED' } });
    const confirmed = await client.confirmSkill(SKILL, PRINCIPAL.principal_id);
    expect(confirmed.enabled).toBe(true);
    expect(confirmed.status).toBe('installed');
  });

  it('未知技能 404', async () => {
    const { client } = createMockClient(4, 10);
    await expect(client.getSkill('fixture.missing')).rejects.toMatchObject({ status: 404 });
    await expect(client.toggleSkill('fixture.missing', true)).rejects.toMatchObject({ status: 404 });
    await expect(client.confirmSkill('fixture.missing', PRINCIPAL.principal_id)).rejects.toMatchObject({ status: 404 });
  });
});