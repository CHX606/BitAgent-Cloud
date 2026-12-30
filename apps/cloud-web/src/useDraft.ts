import { useCallback, useEffect, useState } from 'react';

const PREFIX = 'ba-draft:';
const KEEP_MS = 14 * 86_400_000;

/** 有没有没写完的草稿 */
export function hasDraft(key: string): boolean {
  return Boolean(read(key));
}

function read(key: string): string {
  try {
    const d = JSON.parse(localStorage.getItem(PREFIX + key) ?? 'null') as { text?: string; at?: number } | null;
    return d?.text && Date.now() - (d.at ?? 0) < KEEP_MS ? d.text : '';
  } catch {
    return '';
  }
}

/** 直接写一份草稿：打开对应的输入框时就填好了 */
export function writeDraft(key: string, text: string) {
  write(key, text);
}

function write(key: string, text: string) {
  try {
    if (text) localStorage.setItem(PREFIX + key, JSON.stringify({ text, at: Date.now() }));
    else localStorage.removeItem(PREFIX + key);
  } catch {
    // 无痕模式或存满了：只是记不住草稿
  }
}

/**
 * 没发出去的文字按 key 记在本机：刷新、登录过期、切到别的任务再回来都还在。
 * 换了 key（比如换了任务）就换成那一份，不会把写给 A 的话发给 B。
 */
export function useDraft(key: string): [string, (text: string) => void] {
  const [state, setState] = useState(() => ({ key, text: read(key) }));
  // key 变了的那一次渲染就要用新的，不能先闪一下旧内容
  const text = state.key === key ? state.text : read(key);
  useEffect(() => {
    setState((s) => (s.key === key ? s : { key, text: read(key) }));
  }, [key]);
  const set = useCallback(
    (next: string) => {
      write(key, next);
      setState({ key, text: next });
    },
    [key]
  );
  return [text, set];
}
