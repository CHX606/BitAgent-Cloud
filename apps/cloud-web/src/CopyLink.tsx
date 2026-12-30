import { useState } from 'react';
import { Check, Link2 } from 'lucide-react';

/** 复制到剪贴板。内网常用 http 部署，那时浏览器不给剪贴板接口，退回老办法 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 没授权剪贴板，走下面的办法
  }
  const el = document.createElement('textarea');
  el.value = text;
  el.style.position = 'fixed';
  el.style.opacity = '0';
  document.body.appendChild(el);
  el.select();
  const ok = document.execCommand?.('copy') ?? false;
  el.remove();
  return ok;
}

/** 复制链接，贴到群里同事点开就是这个任务或需求 */
export function CopyLink({ url }: { url: string }) {
  const [state, setState] = useState<'idle' | 'done' | 'failed'>('idle');
  return (
    <button
      type="button"
      className="link copy-link"
      title="复制链接，同事点开直接到这里"
      onClick={async () => {
        setState((await copyText(url)) ? 'done' : 'failed');
        window.setTimeout(() => setState('idle'), 2000);
      }}
    >
      {state === 'done' ? <Check size={13} aria-hidden="true" /> : <Link2 size={13} aria-hidden="true" />}
      <span aria-live="polite">{{ idle: '复制链接', done: '已复制', failed: '复制失败，请从地址栏复制' }[state]}</span>
    </button>
  );
}
