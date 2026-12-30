import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown, ChevronRight, FileCode2, FilePlus2 } from 'lucide-react';
import { STATUS, initials, type StatusTone } from './format';
import type { FileDiffItem } from './types';

export function StatusPill({ status }: { status: string }) {
  const s = STATUS[status] ?? { label: status, tone: 'neutral' as StatusTone };
  return (
    <span className={`pill tone-${s.tone}`} data-status={status}>
      <span className={`dot${s.tone === 'active' ? ' pulse' : ''}`} aria-hidden="true" />
      {s.label}
    </span>
  );
}

export function Avatar({ name, size = 22 }: { name: string; size?: number }) {
  // 同一个人每次都是同一种底色
  const hue = useMemo(() => {
    let h = 0;
    for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) % 360;
    return h;
  }, [name]);
  return (
    <span
      className="avatar"
      style={{ width: size, height: size, fontSize: size * 0.46, ['--avatar-hue' as string]: hue }}
      aria-hidden="true"
    >
      {initials(name)}
    </span>
  );
}

export function useMediaQuery(query: string): boolean {
  const get = () => (typeof window !== 'undefined' && window.matchMedia ? window.matchMedia(query).matches : false);
  const [matches, setMatches] = useState(get);
  useEffect(() => {
    if (!window.matchMedia) return;
    const mq = window.matchMedia(query);
    const on = () => setMatches(mq.matches);
    on();
    mq.addEventListener('change', on);
    return () => mq.removeEventListener('change', on);
  }, [query]);
  return matches;
}

type DiffRow = { kind: 'hunk' | 'add' | 'del' | 'ctx'; oldNo?: number; newNo?: number; text: string };

/** 按 @@ -a,b +c,d @@ 头推算每行在旧文件、新文件中的行号。 */
export function parseUnifiedDiff(diff: string): DiffRow[] {
  const rows: DiffRow[] = [];
  let o = 0;
  let n = 0;
  for (const ln of (diff || '').split('\n')) {
    // 文件头只在第一个 @@ 之前；之后的“---”是删掉了以 -- 开头的行（比如 SQL 注释），跳过会让后面行号全错
    if (!rows.length && (ln.startsWith('+++') || ln.startsWith('---'))) continue;
    const h = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/.exec(ln);
    if (h) {
      o = Number(h[1]);
      n = Number(h[2]);
      rows.push({ kind: 'hunk', text: ln });
    } else if (ln.startsWith('+')) {
      rows.push({ kind: 'add', newNo: n++, text: ln.slice(1) });
    } else if (ln.startsWith('-')) {
      rows.push({ kind: 'del', oldNo: o++, text: ln.slice(1) });
    } else if (ln.startsWith('\\')) {
      continue;
    } else if (ln !== '' || rows.length) {
      rows.push({ kind: 'ctx', oldNo: o++, newNo: n++, text: ln.startsWith(' ') ? ln.slice(1) : ln });
    }
  }
  // 末尾的空上下文行是 split 产生的
  while (rows.length && rows[rows.length - 1].kind === 'ctx' && rows[rows.length - 1].text === '') rows.pop();
  return rows;
}

const MARK = { add: '+', del: '−', ctx: ' ', hunk: '' } as const;

/** 一行代码的位置：new:12 是改动后的第 12 行，old:12 是删掉的、改动前的第 12 行 */
export type LineKey = `${'new' | 'old'}:${number}`;

export interface DiffReview {
  /** 能不能给这一版写新意见 */
  canWrite: boolean;
  /** 哪些行有意见 -> 几条没解决 */
  lines: ReadonlyMap<string, number>;
  /** 画出某一行下面的意见；writing 表示正在这一行写 */
  renderThread: (path: string, line: LineKey, writing: boolean, close: () => void) => React.ReactNode;
  /** 上次写了一半的行：打开时输入框还在 */
  drafts?: LineKey[];
}

/**
 * 一个文件的改动。传了 review 时可以逐行写意见。
 * 几千行的改动也要顺：每行只是普通标签，点击和按键在外层统一处理；行的元素缓存起来，打开输入框时不重画。
 */
const GENERATED = /(^|\/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|uv\.lock|poetry\.lock|go\.sum|Cargo\.lock)$/;

export const FileDiff = memo(function FileDiff({
  file,
  defaultOpen = true,
  review,
}: {
  file: FileDiffItem;
  defaultOpen?: boolean;
  review?: DiffReview;
}) {
  // 锁文件动辄几千行，没人逐行看，默认收起
  const [open, setOpen] = useState(defaultOpen && !GENERATED.test(file.path));
  const [writing, setWriting] = useState<ReadonlySet<LineKey>>(() => new Set(review?.drafts));
  const body = useRef<HTMLDivElement>(null);
  const canWrite = Boolean(review?.canWrite);
  const rows = useMemo(() => parseUnifiedDiff(file.unified_diff), [file.unified_diff]);
  const lineEls = useMemo(() => {
    let first = true;
    return rows.map((r, i) => {
      if (r.kind === 'hunk') {
        return {
          key: null,
          el: (
            <div key={i} className="dl hunk">
              {r.text}
            </div>
          ),
        };
      }
      const no = r.newNo ?? r.oldNo;
      const key: LineKey = r.kind === 'del' ? `old:${r.oldNo!}` : `new:${r.newNo!}`;
      const el = (
        <div key={i} className={`dl ${r.kind}`}>
          {canWrite ? (
            // 一个文件只占一次 Tab，进来后用上下方向键换行
            <button
              type="button"
              className="ln ln-btn"
              data-line={key}
              tabIndex={first ? 0 : -1}
              aria-label={r.kind === 'del' ? `给删掉的第 ${no} 行写意见` : `给第 ${no} 行写意见`}
            >
              {no}
            </button>
          ) : (
            <span className="ln">{no ?? ''}</span>
          )}
          <span className="mk" aria-hidden="true">
            {MARK[r.kind]}
          </span>
          <span className="code">{r.text || ' '}</span>
        </div>
      );
      first = false;
      return { key, el };
    });
  }, [rows, canWrite]);

  const close = useCallback((key: LineKey) => {
    setWriting((prev) => {
      const next = new Set(prev);
      next.delete(key);
      return next;
    });
    // 键盘用户收起输入框后回到原来那一行
    body.current?.querySelector<HTMLElement>(`[data-line="${key}"]`)?.focus();
  }, []);

  const lineButton = (e: React.SyntheticEvent) => (e.target as HTMLElement).closest<HTMLElement>('button[data-line]');
  const onClick = (e: React.MouseEvent) => {
    const key = lineButton(e)?.dataset.line as LineKey | undefined;
    if (key) setWriting((prev) => new Set(prev).add(key));
  };
  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    const btn = lineButton(e);
    if (!btn) return;
    e.preventDefault();
    const all = [...body.current!.querySelectorAll<HTMLElement>('button[data-line]')];
    all[all.indexOf(btn) + (e.key === 'ArrowDown' ? 1 : -1)]?.focus();
  };

  // 意见插在行与行之间，行本身的位置（key）不变，收起输入框后焦点才能回到原来的行号上
  const children: React.ReactNode[] = [];
  if (open) {
    for (const { key, el } of lineEls) {
      children.push(el);
      const here = key !== null && canWrite && writing.has(key);
      if (review && key && (here || review.lines.has(key))) {
        children.push(<Fragment key={key}>{review.renderThread(file.path, key, here, () => close(key))}</Fragment>);
      }
    }
  }

  const unresolved = review ? [...review.lines.values()].reduce((a, b) => a + b, 0) : 0;
  return (
    <section className="file-diff">
      <button type="button" className="file-diff-head" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        {file.is_new ? <FilePlus2 size={14} /> : <FileCode2 size={14} />}
        <span className="mono file-path" title={file.path}>
          <bdi>{file.path}</bdi>
        </span>
        {file.is_new && <span className="tag">新文件</span>}
        {file.is_deleted && <span className="tag tag-off">删除</span>}
        {unresolved > 0 && <span className="tag">{unresolved} 条意见</span>}
        <span className="diff-stat mono">
          <span className="add-n">+{file.added_lines}</span>
          <span className="del-n">−{file.removed_lines}</span>
        </span>
      </button>
      {open && (
        <div
          ref={body}
          className="diff-body mono"
          role="region"
          aria-label={`${file.path} 的改动${canWrite ? '，点行号写意见，上下方向键换行' : ''}`}
          onClick={canWrite ? onClick : undefined}
          onKeyDown={canWrite ? onKeyDown : undefined}
        >
          {children}
        </div>
      )}
    </section>
  );
});

export function Empty({ title, children }: { title: string; children?: React.ReactNode }) {
  return (
    <div className="empty">
      <strong>{title}</strong>
      {children && <div className="empty-body">{children}</div>}
    </div>
  );
}
