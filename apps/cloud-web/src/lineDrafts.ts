import type { LineKey } from './ui';

const PREFIX = 'ba-draft:';
const KEEP_MS = 14 * 86_400_000;

export interface LineDraft {
  approvalId: string;
  path: string;
  line: LineKey;
  text: string;
  at: number;
}

function readAll(viewKey: string): LineDraft[] {
  try {
    const list = JSON.parse(localStorage.getItem(`${PREFIX}${viewKey}:lines`) ?? '[]') as LineDraft[];
    return list.filter((d) => d.text && Date.now() - d.at < KEEP_MS);
  } catch {
    return [];
  }
}

function writeAll(viewKey: string, list: LineDraft[]) {
  try {
    if (list.length) localStorage.setItem(`${PREFIX}${viewKey}:lines`, JSON.stringify(list));
    else localStorage.removeItem(`${PREFIX}${viewKey}:lines`);
  } catch {
    // 无痕模式或存满了：只是记不住草稿
  }
}

/**
 * 写了一半的行意见，按“谁 + 哪个任务”记在本机。
 * 不放进 React 状态：每敲一个字都重画整份补丁会卡。
 */
export const lineDrafts = {
  all: readAll,
  text: (viewKey: string, approvalId: string, path: string, line: LineKey) =>
    readAll(viewKey).find((d) => d.approvalId === approvalId && d.path === path && d.line === line)?.text ?? '',
  save(viewKey: string, approvalId: string, path: string, line: LineKey, text: string) {
    const rest = readAll(viewKey).filter((d) => !(d.approvalId === approvalId && d.path === path && d.line === line));
    writeAll(viewKey, text.trim() ? [...rest, { approvalId, path, line, text, at: Date.now() }] : rest);
  },
  drop(viewKey: string, gone: LineDraft[]) {
    const keys = new Set(gone.map((d) => `${d.approvalId}|${d.path}|${d.line}`));
    writeAll(viewKey, readAll(viewKey).filter((d) => !keys.has(`${d.approvalId}|${d.path}|${d.line}`)));
  },
};
