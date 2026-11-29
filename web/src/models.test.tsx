import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import App from './App';
import { createMockClient } from './api/mock/server';

/**
 * 模型目录面板（ADDITIVE-WAVE1 §5 裁决）：属主可能只透传最小 `{"id"}` 条目，
 * 也可能返回完整 ModelCatalogEntry。UI 必须逐字段诚实投影：provider=unknown、
 * 窗口/上限/efforts「未知」、能力未声明，绝不补出一份看起来完整的能力表。
 */

function renderApp() {
  const { client, transport } = createMockClient(4, 10);
  render(<App client={client} mockTransport={transport} mode="mock" />);
  return { client, transport };
}

async function openModels() {
  const utils = renderApp();
  const user = userEvent.setup();
  await screen.findByText('发布前检查与简报');
  await user.click(screen.getByRole('button', { name: '模型' }));
  await screen.findByText('模型目录');
  return { ...utils, user };
}

/** 卡片是可点击的 button，整卡文本参与 accessible name；用 display_name/id 定位。 */
function modelCard(label: RegExp) {
  return screen.getByRole('button', { name: label });
}

const format = (value: number) => value.toLocaleString();

describe('模型目录 mock 数据：完整与最小条目混排', () => {
  it('mock 信封经真实归一化：完整条目保留，最小条目诚实回退', async () => {
    const { client } = renderApp();
    const catalog = await client.listModels();
    expect(catalog.map((model) => model.name)).toEqual([
      'fake-chat', 'kimi-k3.1', 'vision-lite', 'dumate-lite', 'glm-5-air',
    ]);
    const full = catalog.find((model) => model.name === 'fake-chat');
    expect(full).toMatchObject({
      provider: 'mock', context_window: 128000, max_output_tokens: 4096,
      capabilities: ['text', 'tools', 'vision', 'reasoning'],
    });
    const minimal = catalog.find((model) => model.name === 'dumate-lite');
    expect(minimal).toMatchObject({
      provider: 'unknown', context_window: 0, max_output_tokens: 0,
      capabilities: [], reasoning_efforts: [], available: true,
    });
    // 只给了 id + provider 的部分条目：已知字段保留，其余仍为空（不推导能力/限制）。
    expect(catalog.find((model) => model.name === 'glm-5-air')).toMatchObject({
      provider: 'zhipu', context_window: 0, max_output_tokens: 0, capabilities: [],
    });
  });
});

describe('模型目录面板（mock 契约模式）', () => {
  it('完整条目：id/provider/上下文窗口/输出上限/能力/efforts 全部如实渲染', async () => {
    await openModels();
    const card = modelCard(/Atlas Mock · 流式全链路/);
    expect(card).toHaveTextContent('模型 id fake-chat');
    expect(card).toHaveTextContent('provider mock');
    expect(card).toHaveTextContent(`上下文窗口 ${format(128000)}`);
    expect(card).toHaveTextContent(`输出上限 ${format(4096)}`);
    expect(card).toHaveTextContent('reasoning efforts minimal / low / medium / high');
    expect(within(card).getByText('text')).toBeInTheDocument();
    expect(within(card).getByText('tools')).toBeInTheDocument();
    expect(within(card).getByText('vision')).toBeInTheDocument();
    expect(within(card).getByText('reasoning')).toBeInTheDocument();
    expect(card).not.toHaveTextContent('能力未知（属主未声明）');
    expect(card).not.toHaveTextContent('未知');
  });

  it('最小条目：provider unknown / 窗口与上限「未知」/ 能力不伪造', async () => {
    await openModels();
    const card = modelCard(/dumate-lite/);
    expect(card).toHaveTextContent('模型 id dumate-lite');
    expect(card).toHaveTextContent('provider unknown');
    expect(card).not.toHaveTextContent('provider mock');
    expect(card).toHaveTextContent('上下文窗口 未知');
    expect(card).toHaveTextContent('输出上限 未知');
    expect(card).toHaveTextContent('reasoning efforts 未知');
    // 能力位只剩一条「未声明」说明，不出现任何具体能力（tools/vision/reasoning/text）。
    const chips = card.querySelectorAll('.capability-list span');
    expect(chips).toHaveLength(1);
    expect(chips[0]).toHaveTextContent('能力未知（属主未声明）');
    expect(within(card).queryByText('text')).toBeNull();
    expect(within(card).queryByText('tools')).toBeNull();
    expect(within(card).queryByText('vision')).toBeNull();
    expect(within(card).queryByText('reasoning')).toBeNull();
  });

  it('部分条目：provider 已知但能力/限制缺失，仍不补默认值', async () => {
    await openModels();
    const card = modelCard(/glm-5-air/);
    expect(card).toHaveTextContent('provider zhipu');
    expect(card).toHaveTextContent('上下文窗口 未知');
    expect(card).toHaveTextContent('输出上限 未知');
    expect(card).toHaveTextContent('能力未知（属主未声明）');
    expect(within(card).queryByText('tools')).toBeNull();
  });

  it('目录摘要如实计数：5 个模型 / 4 个 provider，并声明缺失字段的显示约定', async () => {
    await openModels();
    expect(screen.getByText(/5 个模型 · 4 个 provider/)).toBeInTheDocument();
    expect(screen.getByText(/缺失时显示 unknown \/ 未知，不推测、不补默认能力/)).toBeInTheDocument();
  });

  it('选择最小条目：不崩溃，不伪造 efforts；面板说明 effort 只是请求参数', async () => {
    const { user } = await openModels();
    await user.click(modelCard(/dumate-lite/));
    // 选中态落在最小条目上；effort 缺省不强行改值。
    expect(modelCard(/dumate-lite/)).toHaveClass('selected');
    expect(screen.getByLabelText('当前 effort')).toHaveValue('medium');
    expect(screen.getByText(/目录未声明该模型的 reasoning efforts/)).toBeInTheDocument();
  });

  it('不可用条目：如实标记不可用且不可选，不伪装成可用', async () => {
    await openModels();
    const card = modelCard(/Vision Lite · 图像理解/) as HTMLButtonElement;
    expect(card).toBeDisabled();
    expect(card).toHaveTextContent('不可用');
    expect(card).toHaveTextContent('provider mock');
  });
});