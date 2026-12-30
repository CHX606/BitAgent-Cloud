import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { DisclosureBox } from './DisclosureBox';
import type { Disclosure } from './types';

const base: Disclosure = { models: [], files: [], outputs: 0, output_chars: 0, outbound: [], private_paths: [] };
const serve = (d: Disclosure) => vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(d))));

it('写明模型、文件、可能外发的命令和不许发的目录', async () => {
  serve({
    models: [{ model: 'qwen', host: 'llm.corp', since: '' }], files: [{ path: 'src/a.py', times: 2, how: 'read_file' }], outputs: 3, output_chars: 12000,
    outbound: [{ command: 'curl -d @a https://x', at: 't' }], private_paths: ['src/pricing/'],
  });
  render(<DisclosureBox taskId="t" stamp="1" />);
  expect(await screen.findByText('qwen（llm.corp）')).toBeInTheDocument();
  expect(screen.getByText('1 个文件的内容')).toBeInTheDocument();
  expect(screen.getByText(/3 次命令和测试的输出，共 12,000 字/)).toBeInTheDocument();
  expect(screen.getByText('curl -d @a https://x')).toBeInTheDocument();
  expect(screen.getByText(/不许发给 AI：src\/pricing\//)).toBeInTheDocument();
});

it('还没开始的任务说明什么都没发', async () => {
  serve(base);
  render(<DisclosureBox taskId="t" stamp="1" />);
  expect(await screen.findByText('还没有把仓库内容发给模型。')).toBeInTheDocument();
});
