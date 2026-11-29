import { describe, expect, it } from 'vitest';
import { normalizeEmotionState, normalizeEmployeeCards } from './normalize';
import { createMockClient } from './mock/server';

describe('员工卡片面（services/employees /api/v1/employees/cards）', () => {
  it('属主裸数组：字段归一化，epoch 秒换算成 ISO，词表外 status 落 unknown', async () => {
    const { client } = createMockClient();
    const cards = await client.listEmployeeCards();
    expect(cards).toHaveLength(6);
    const scout = cards.find((card) => card.employee_id === 'scout');
    expect(scout).toMatchObject({
      name: '小探', role: 'scout', model_ref: 'dumate/deepseek-v4.1-flash', status: 'active', custom: false,
    });
    expect(scout?.updated_at).toBe(new Date(1_784_000_000 * 1000).toISOString());
    const ghost = cards.find((card) => card.employee_id === 'ghost');
    // 'archived' 不在属主 status 词表内 → unknown（不猜成 active）；越界 epoch → null。
    expect(ghost?.status).toBe('unknown');
    expect(ghost?.updated_at).toBeNull();
  });

  it('最小条目：name 回填 employee_id，其余空值 ⇒ 面板可诚实说「未声明」', async () => {
    const { client } = createMockClient();
    const mona = (await client.listEmployeeCards()).find((card) => card.employee_id === 'mona');
    expect(mona).toEqual({
      employee_id: 'mona', name: 'mona', role: '', model_ref: '', status: 'unknown',
      skills: [], kind: 'unknown', current_run_id: null, experience_summary: '',
      custom: null, updated_at: null,
    });
  });

  it('信封/奇异形状：{cards:[…]} 与裸数组等价；非法 payload 回空；缺 employee_id 丢弃', async () => {
    const row = { employee_id: 'e1', name: '甲', role: 'worker', model_ref: 'm', status: 'active' };
    expect(normalizeEmployeeCards({ cards: [row] })).toHaveLength(1);
    expect(normalizeEmployeeCards([row])).toEqual(normalizeEmployeeCards({ cards: [row] }));
    expect(normalizeEmployeeCards('not json')).toEqual([]);
    expect(normalizeEmployeeCards({ cards: 'nope' })).toEqual([]);
    expect(normalizeEmployeeCards([row, { name: '无名无 id' }, null, 3])).toHaveLength(1);
    // 非布尔 custom 归 null（属主未声明），不按固定/自定义猜。
    expect(normalizeEmployeeCards([{ employee_id: 'e2', custom: 'yes' }])[0].custom).toBeNull();
  });
});

describe('情绪状态投影（memory /internal/v1/emotion-state）', () => {
  it('属主投影：12 维度读值 + 显式存储值 + 基线/半衰期', async () => {
    const { client } = createMockClient();
    const emotion = await client.emotionState();
    expect(Object.keys(emotion.values)).toHaveLength(12);
    expect(emotion.values.oxytocin).toBe(0.63);
    expect(emotion.values.death_anxiety).toBe(0.08);
    expect(emotion.stored_values?.oxytocin).toBe(0.8);
    expect(emotion.changed_at).toBe('2026-11-21T08:00:00.000Z');
    expect(emotion.baseline).toBe(0.5);
    expect(emotion.decay_half_life_seconds).toBe(43200);
    expect(emotion.seconds_since_change).toBe(7200);
  });

  it('越界/非数值维度丢弃（不夹取、不补基线）；缺失字段为 null', () => {
    const normalized = normalizeEmotionState({
      workspace_id: 'ws_1',
      values: { oxytocin: 0.4, dopamine: 1.4, cortisol: -0.2, serotonin: '0.5', adrenaline: 0.0 },
      changed_at: null,
    });
    expect(normalized.values).toEqual({ oxytocin: 0.4, adrenaline: 0 });
    expect(normalized.stored_values).toBeNull();
    expect(normalized.changed_at).toBeNull();
    expect(normalized.baseline).toBeNull();
    expect(normalized.decay_half_life_seconds).toBeNull();
    expect(normalized.seconds_since_change).toBeNull();
  });

  it('非对象 payload（属主未接线却回字符串）：全字段空，面板据此显示「未返回维度」', () => {
    expect(normalizeEmotionState('<html>404</html>')).toEqual({
      workspace_id: '', owner_principal_id: '', values: {}, stored_values: null,
      changed_at: null, seconds_since_change: null, baseline: null, decay_half_life_seconds: null,
    });
    expect(normalizeEmotionState(null).values).toEqual({});
    // stored_values 给了但不可解析 ⇒ 空对象（不是 null：属主确实声明了存储值）。
    expect(normalizeEmotionState({ stored_values: { oxytocin: 2 } }).stored_values).toEqual({});
  });
});