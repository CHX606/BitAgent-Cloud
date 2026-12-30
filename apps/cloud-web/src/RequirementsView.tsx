import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowLeft, Loader2, Plus, Send, Sparkles, Trash2 } from 'lucide-react';
import { PRIORITIES, can, isFinished, personName, timeAgo, today } from './format';
import { AcceptBox, acceptedText } from './AcceptBox';
import { CopyLink } from './CopyLink';
import { Picker } from './Picker';
import { shareUrl } from './route';
import { useDraft } from './useDraft';
import { requirementsApi, type PlanItem, type Requirement, type RequirementInput } from './requirementsApi';
import './requirements.css';
import type { AgentTask, MemberItem } from './types';
import { Empty, StatusPill } from './ui';

const POLL_MS = 3000;
const MAX_ITEMS = 20;

const STATE: Record<Requirement['status'], { label: string; tone: string }> = {
  DRAFT: { label: '待评审', tone: 'attention' },
  PLANNED: { label: '待派发', tone: 'attention' },
  DISPATCHED: { label: '进行中', tone: 'active' },
  REJECTED: { label: '不做', tone: 'neutral' },
};

const errText = (e: unknown) => (e instanceof Error ? e.message : String(e));

function ReqPill({ req }: { req: Requirement }) {
  const s = req.planning
    ? { label: '处理中', tone: 'active' }
    : req.stage === 'TO_ACCEPT'
      ? { label: '待验收', tone: 'attention' }
      : req.stage === 'ACCEPTED'
        ? { label: '已完成', tone: 'ok' }
        : STATE[req.status];
  return (
    <span className={`pill tone-${s.tone}`}>
      <span className={`dot${req.planning ? ' pulse' : ''}`} aria-hidden="true" />
      {s.label}
    </span>
  );
}

const progressText = (req: Requirement) =>
  req.status !== 'DISPATCHED' ? '' : req.progress.total ? `${req.progress.merged}/${req.progress.total} 已合并` : '任务都撤回了';

/** 等人处理的排最前，做着的其次，做完的和不做的在最后 */
function rank(req: Requirement): number {
  if (req.status === 'REJECTED') return 3;
  if (req.status !== 'DISPATCHED') return 0;
  if (req.stage === 'TO_ACCEPT') return 0;
  if (req.stage) return req.stage === 'ACCEPTED' ? 2 : 1;
  return req.progress.merged >= req.progress.total ? 2 : 1;
}

/** 新建和修改需求共用 */
function RequirementForm({
  initial,
  draftKey,
  submitLabel,
  onSubmit,
  onCancel,
}: {
  initial?: RequirementInput;
  /** 新建时记草稿用；修改已有需求不记 */
  draftKey?: string;
  submitLabel: string;
  onSubmit: (v: RequirementInput) => Promise<boolean>;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useDraft(draftKey ?? 'none');
  const [v, setValue] = useState<RequirementInput>(() => {
    const empty = { title: '', body: '', priority: 2, due_on: '' };
    try {
      return initial ?? { ...empty, ...(draftKey && draft ? JSON.parse(draft) : {}) };
    } catch {
      return empty;
    }
  });
  const setV = (next: RequirementInput) => {
    setValue(next);
    if (draftKey) setDraft(next.title || next.body ? JSON.stringify(next) : '');
  };
  const [busy, setBusy] = useState(false);
  return (
    <form
      className="memory-form"
      onSubmit={async (e) => {
        e.preventDefault();
        setBusy(true);
        if (await onSubmit({ ...v, title: v.title.trim(), body: v.body.trim() })) {
          if (draftKey) setDraft('');
        } else setBusy(false);
      }}
    >
      <div className="field">
        <label htmlFor="rq-title">标题</label>
        <input
          id="rq-title"
          required
          minLength={2}
          maxLength={160}
          value={v.title}
          placeholder="下单时可以用优惠券"
          onChange={(e) => setV({ ...v, title: e.target.value })}
        />
      </div>
      <div className="field">
        <label htmlFor="rq-body">内容</label>
        <p className="muted rq-hint" id="rq-body-hint">
          写清三件事：背景（为什么要做）、要什么、怎样算完成。写得越具体，拆出来的任务越准。
        </p>
        <textarea
          id="rq-body"
          aria-describedby="rq-body-hint"
          required
          minLength={4}
          maxLength={10000}
          rows={9}
          value={v.body}
          placeholder={'背景：客服每天要手工改价，容易出错\n要什么：下单页能选一张可用的券，金额自动减\n怎样算完成：过期的券选不了；减完不会低于 0 元'}
          onChange={(e) => setV({ ...v, body: e.target.value })}
        />
      </div>
      <div className="rq-fields">
        <span className="rq-inline">
          <span className="muted">优先级</span>
          <Picker
            value={String(v.priority)}
            label="优先级"
            options={PRIORITIES}
            onChange={(p) => setV({ ...v, priority: Number(p) })}
          />
        </span>
        <label className="rq-inline">
          <span className="muted">截止日</span>
          <input type="date" value={v.due_on} onChange={(e) => setV({ ...v, due_on: e.target.value })} />
        </label>
      </div>
      <div className="form-actions">
        <button type="button" className="btn ghost" onClick={onCancel}>
          取消
        </button>
        <button type="submit" className="btn primary" disabled={busy}>
          {submitLabel}
        </button>
      </div>
    </form>
  );
}

function PlanReadOnly({ items, members }: { items: PlanItem[]; members: MemberItem[] }) {
  const no = new Map(items.map((i, n) => [i.key, n + 1]));
  return (
    <ol className="rq-items">
      {items.map((i, n) => (
        <li key={i.key} className="rq-item">
          <strong className="rq-item-title">
            {n + 1}. {i.title}
          </strong>
          <p className="prose">{i.goal}</p>
          <div className="rq-meta">
            <span>{i.assignee_id ? personName(i.assignee_id, members) : '还没定负责人'}</span>
            <span>{PRIORITIES[i.priority]?.label}</span>
            {i.due_on && <span>截止 {i.due_on}</span>}
            {i.depends_on.length > 0 && <span>等第 {i.depends_on.map((d) => no.get(d)).join('、')} 个做完</span>}
            {i.plan_first && <span>先出方案</span>}
          </div>
        </li>
      ))}
    </ol>
  );
}

function ItemEditor({
  item,
  index,
  all,
  people,
  disabled,
  onChange,
  onRemove,
}: {
  item: PlanItem;
  index: number;
  all: PlanItem[];
  people: Array<{ value: string; label: string }>;
  disabled: boolean;
  onChange: (patch: Partial<PlanItem>) => void;
  onRemove: () => void;
}) {
  const [showDeps, setShowDeps] = useState(false);
  const n = index + 1;
  const id = `rq-item-${item.key}`;
  const known = people.some((p) => p.value === item.assignee_id);
  const deps = all.flatMap((o, i) => (item.depends_on.includes(o.key) ? [i + 1] : []));
  return (
    <li className="rq-item">
      <fieldset disabled={disabled} aria-label={`第 ${n} 个任务`}>
        <div className="rq-item-head">
          <span className="num muted" aria-hidden="true">
            {n}
          </span>
          <input
            id={`${id}-title`}
            aria-label={`第 ${n} 个任务的标题`}
            value={item.title}
            maxLength={160}
            placeholder="做什么"
            onChange={(e) => onChange({ title: e.target.value })}
          />
          <button type="button" className="icon-btn" aria-label={`删除第 ${n} 个任务`} title="删除" onClick={onRemove}>
            <Trash2 size={15} />
          </button>
        </div>
        <div className="field">
          <label htmlFor={`${id}-goal`}>说明和验收标准</label>
          <textarea
            id={`${id}-goal`}
            rows={4}
            maxLength={4000}
            value={item.goal}
            onChange={(e) => onChange({ goal: e.target.value })}
          />
        </div>
        <div className="rq-fields">
          <span className="rq-inline">
            <span className="muted">负责人</span>
            <Picker
              value={known ? item.assignee_id : ''}
              label={`第 ${n} 个任务的负责人`}
              disabled={disabled}
              options={[{ value: '', label: '还没定' }, ...people]}
              onChange={(v) => onChange({ assignee_id: v })}
            />
          </span>
          <span className="rq-inline">
            <span className="muted">优先级</span>
            <Picker
              value={String(item.priority)}
              label={`第 ${n} 个任务的优先级`}
              disabled={disabled}
              options={PRIORITIES}
              onChange={(v) => onChange({ priority: Number(v) })}
            />
          </span>
          <label className="rq-inline" title="不填就跟需求的截止日一样">
            <span className="muted">截止日</span>
            <input type="date" value={item.due_on} onChange={(e) => onChange({ due_on: e.target.value })} />
          </label>
          <label className="check rq-inline" title="Agent 先写一页方案，审批人同意后才动手写代码">
            <input type="checkbox" checked={item.plan_first} onChange={(e) => onChange({ plan_first: e.target.checked })} />
            先出方案
          </label>
          {all.length > 1 && (
            <button type="button" className="link" aria-expanded={showDeps} onClick={() => setShowDeps((s) => !s)}>
              {deps.length ? `等第 ${deps.join('、')} 个做完` : '设置前置任务'}
            </button>
          )}
        </div>
        {showDeps && (
          <ul className="dep-list" aria-label={`第 ${n} 个任务的前置`}>
            {all.map(
              (o, i) =>
                o.key !== item.key && (
                  <li key={o.key}>
                    <label className="check rq-dep">
                      <input
                        type="checkbox"
                        checked={item.depends_on.includes(o.key)}
                        onChange={(e) =>
                          onChange({
                            depends_on: e.target.checked ? [...item.depends_on, o.key] : item.depends_on.filter((d) => d !== o.key),
                          })
                        }
                      />
                      <span>
                        {i + 1}. {o.title || '（还没写标题）'}
                      </span>
                    </label>
                  </li>
                )
            )}
          </ul>
        )}
        {item.reason && <p className="muted rq-hint">AI 的理由：{item.reason}</p>}
      </fieldset>
    </li>
  );
}

/** 维护者调整拆解结果：改动先留在页面上，保存或派发时才提交 */
function PlanEditor({
  req,
  members,
  tasks,
  notify,
  onUpdate,
  onReload,
  onChanged,
}: {
  req: Requirement;
  members: MemberItem[];
  tasks: AgentTask[];
  notify: (text: string, tone?: 'ok' | 'danger') => void;
  onUpdate: (r: Requirement) => void;
  onReload: () => Promise<void>;
  onChanged: () => Promise<void> | void;
}) {
  // 调整到一半去看别的页面，回来还在；保存、派发或放弃后清掉
  const [kept, setKept] = useDraft(`plan:${req.requirement_id}`);
  const [draft, setDraft] = useState<{ items: PlanItem[]; base: number; dirty: boolean }>(() => {
    try {
      if (kept) return { ...(JSON.parse(kept) as { items: PlanItem[]; base: number }), dirty: true };
    } catch {
      // 存坏了就用服务器上的
    }
    return { items: req.items, base: req.version, dirty: false };
  });
  useEffect(() => {
    setKept(draft.dirty ? JSON.stringify({ items: draft.items, base: draft.base }) : '');
  }, [draft, setKept]);
  const [busy, setBusy] = useState('');
  const [confirm, setConfirm] = useState<'' | 'ai' | 'dispatch'>('');
  const { items } = draft;

  // 服务器上有新版本：没改过就直接换成新的；正改着就先留着，由人决定要不要放弃
  useEffect(() => {
    setDraft((d) => (d.dirty ? d : { items: req.items, base: req.version, dirty: false }));
  }, [req.version, req.items]);
  const outdated = draft.dirty && draft.base !== req.version;

  const people = useMemo(() => {
    const load = new Map<string, number>();
    for (const t of tasks) {
      const who = t.assignee_id || t.creator_id;
      if (!isFinished(t)) load.set(who, (load.get(who) ?? 0) + 1);
    }
    return members
      .filter((m) => !m.disabled && can(m.role, 'developer'))
      .map((m) => {
        const n = load.get(m.user_id);
        return { value: m.user_id, label: personName(m.user_id, members) + (n ? `（手上 ${n} 个）` : '') };
      });
  }, [members, tasks]);

  const change = (next: PlanItem[]) => {
    setConfirm('');
    setDraft((d) => ({ ...d, items: next, dirty: true }));
  };
  const add = () => {
    let n = items.length + 1;
    while (items.some((i) => i.key === `T${n}`)) n += 1;
    change([
      ...items,
      { key: `T${n}`, title: '', goal: '', assignee_id: '', priority: req.priority, due_on: '', depends_on: [], plan_first: false, reason: '' },
    ]);
  };

  const act = async (name: string, fn: () => Promise<Requirement>, done: string) => {
    setBusy(name);
    setConfirm('');
    try {
      onUpdate(await fn());
      notify(done);
      return true;
    } catch (e) {
      notify(errText(e), 'danger');
      await onReload();
      return false;
    } finally {
      setBusy('');
    }
  };
  const save = async () => {
    const saved = await requirementsApi.savePlan(req.requirement_id, draft.base, items);
    setDraft({ items: saved.items, base: saved.version, dirty: false });
    return saved;
  };
  const dispatch = async () => {
    const ok = await act(
      'dispatch',
      async () => {
        // 有改动、或需求改过后还没重新确认：先保存再派，派出去的就是页面上看到的
        const version = draft.dirty || req.status === 'DRAFT' ? (await save()).version : draft.base;
        return requirementsApi.dispatch(req.requirement_id, version);
      },
      '任务已派发'
    );
    if (ok) await onChanged();
  };

  const isPerson = (id: string) => people.some((p) => p.value === id);
  const incomplete = items.findIndex((i) => i.title.trim().length < 2 || i.goal.trim().length < 4);
  const unassigned = items.findIndex((i) => !isPerson(i.assignee_id));
  const problem = !items.length
    ? ''
    : incomplete >= 0
      ? `第 ${incomplete + 1} 个任务还没写完标题和说明`
      : unassigned >= 0
        ? `第 ${unassigned + 1} 个任务还没定负责人`
        : '';
  const heads = new Set(items.map((i) => i.assignee_id)).size;

  return (
    <>
      <div className="rq-actions">
        <button
          type="button"
          className={`btn${items.length ? '' : ' primary'}`}
          disabled={Boolean(busy)}
          onClick={() =>
            items.length ? setConfirm('ai') : void act('ai', () => requirementsApi.askAi(req.requirement_id), 'AI 开始拆任务，拆好会提醒你')
          }
        >
          {busy === 'ai' ? <Loader2 size={14} className="spin" /> : <Sparkles size={14} />}
          {items.length ? '让 AI 重新拆' : 'AI 拆任务'}
        </button>
        <button type="button" className="btn" disabled={Boolean(busy) || items.length >= MAX_ITEMS} onClick={add}>
          <Plus size={14} />
          {items.length ? '加一个任务' : '自己加任务'}
        </button>
      </div>
      {confirm === 'ai' && (
        <div className="rq-confirm" role="group" aria-label="确认重新拆">
          <span>拆好后会换掉下面这 {items.length} 个任务，你改过的内容也会丢掉。讨论里的意见 AI 看得到。</span>
          <button type="button" className="btn" onClick={() => setConfirm('')}>
            不拆了
          </button>
          <button
            type="button"
            className="btn primary"
            onClick={() => void act('ai', () => requirementsApi.askAi(req.requirement_id), 'AI 开始拆任务，拆好会提醒你')}
          >
            重新拆
          </button>
        </div>
      )}
      {outdated && (
        <div className="rq-confirm" role="alert">
          <span className="warn-text">你改的时候，这个需求又被别人改过，现在保存不了。</span>
          <button
            type="button"
            className="btn"
            onClick={() => setDraft({ items: req.items, base: req.version, dirty: false })}
          >
            放弃我的修改，看最新的
          </button>
        </div>
      )}
      {req.status === 'DRAFT' && req.items.length > 0 && (
        <p className="warn-text">需求内容改过，下面是按之前的内容拆的，请对照一遍再派发。</p>
      )}
      {items.length === 0 ? (
        <Empty title="还没有拆成任务">讨论清楚后，让 AI 先拆一版再调整，也可以自己一个个加。</Empty>
      ) : (
        <>
          <ol className="rq-items">
            {items.map((item, i) => (
              <ItemEditor
                key={item.key}
                item={item}
                index={i}
                all={items}
                people={people}
                disabled={Boolean(busy)}
                onChange={(patch) => change(items.map((x) => (x.key === item.key ? { ...x, ...patch } : x)))}
                onRemove={() =>
                  change(
                    items
                      .filter((x) => x.key !== item.key)
                      .map((x) => ({ ...x, depends_on: x.depends_on.filter((d) => d !== item.key) }))
                  )
                }
              />
            ))}
          </ol>
          {confirm === 'dispatch' ? (
            <div className="rq-confirm" role="group" aria-label="确认派发">
              <span>
                派出 {items.length} 个任务给 {heads} 个人，他们会收到提醒。派出后这里不能再改，单个任务可以在任务页改派或撤回。
              </span>
              <button type="button" className="btn" onClick={() => setConfirm('')}>
                再看看
              </button>
              <button type="button" className="btn primary" onClick={() => void dispatch()}>
                派出去
              </button>
            </div>
          ) : (
            <div className="rq-actions rq-end">
              {problem && <span className="warn-text">{problem}</span>}
              <button
                type="button"
                className="btn"
                disabled={!draft.dirty || outdated || incomplete >= 0 || Boolean(busy)}
                onClick={() => void act('save', save, '已保存')}
              >
                保存
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={Boolean(problem) || outdated || Boolean(busy)}
                onClick={() => setConfirm('dispatch')}
              >
                {busy === 'dispatch' ? <Loader2 size={14} className="spin" /> : <Send size={14} />}
                确认并派发
              </button>
            </div>
          )}
        </>
      )}
    </>
  );
}

function Detail({
  req,
  members,
  viewerId,
  canReview,
  tasks,
  notify,
  onBack,
  onUpdate,
  onReload,
  onChanged,
  onOpenTask,
}: {
  req: Requirement;
  members: MemberItem[];
  viewerId: string;
  canReview: boolean;
  tasks: AgentTask[];
  notify: (text: string, tone?: 'ok' | 'danger') => void;
  onBack: () => void;
  onUpdate: (r: Requirement) => void;
  onReload: () => Promise<void>;
  onChanged: () => Promise<void> | void;
  onOpenTask: (taskId: string) => void;
}) {
  const [mode, setMode] = useState<'' | 'edit' | 'reject'>('');
  // 打开编辑时的版本：别人中途改过就存不进去，看过最新内容再决定，不会悄悄盖掉
  const [editBase, setEditBase] = useState(0);
  const [reason, setReason] = useState('');
  const [comment, setComment] = useDraft(`${viewerId}:req-comment:${req.requirement_id}`);
  const [busy, setBusy] = useState(false);

  const isAuthor = req.author_id === viewerId;
  const open = req.status === 'DRAFT' || req.status === 'PLANNED';
  const canEdit = !req.planning && (open ? isAuthor || canReview : req.status === 'REJECTED' && isAuthor);
  const canReject = !req.planning && open && canReview;

  const act = async (fn: () => Promise<Requirement>, done: string, keepOpen = false) => {
    setBusy(true);
    try {
      onUpdate(await fn());
      if (done) notify(done);
      if (!keepOpen) setMode('');
      return true;
    } catch (e) {
      notify(errText(e), 'danger');
      await onReload();
      return false;
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page rq-detail">
      <header className="rq-head">
        <button type="button" className="btn ghost rq-back" onClick={onBack}>
          <ArrowLeft size={14} />
          全部需求
        </button>
        {mode !== 'edit' && (
          <>
            <h1>{req.title}</h1>
            <div className="rq-meta">
              <ReqPill req={req} />
              {progressText(req) && <span>{progressText(req)}</span>}
              {acceptedText(req, members) && <span>{acceptedText(req, members)}</span>}
              <span>{PRIORITIES[req.priority]?.label}</span>
              {req.due_on && <span>截止 {req.due_on}</span>}
              <span>
                {personName(req.author_id, members)} 提出 · {timeAgo(req.created_at)}
              </span>
              <CopyLink url={shareUrl({ p: req.project_id, view: 'requirements', req: req.requirement_id })} />
            </div>
            {req.reject_reason && <p className="rq-note">不做的原因：{req.reject_reason}</p>}
            <p className="prose rq-body">{req.body}</p>
            {(canEdit || canReject) && mode === '' && (
              <div className="rq-actions">
                {canEdit && (
                  <button type="button" className="btn" onClick={() => {
                      setEditBase(req.version);
                      setMode('edit');
                    }}>
                    {req.status === 'REJECTED' ? '修改后重新提交' : '修改需求'}
                  </button>
                )}
                {canReject && (
                  <button type="button" className="btn ghost" onClick={() => setMode('reject')}>
                    不做这个需求
                  </button>
                )}
              </div>
            )}
            {mode === 'reject' && canReject && (
              <form
                className="memory-form"
                onSubmit={(e) => {
                  e.preventDefault();
                  void act(() => requirementsApi.reject(req.requirement_id, req.version, reason.trim()), '已标为不做');
                }}
              >
                <div className="field">
                  <label htmlFor="rq-reason">为什么不做（提出的人会看到）</label>
                  <textarea
                    id="rq-reason"
                    rows={2}
                    maxLength={500}
                    autoFocus
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                  />
                </div>
                <div className="form-actions">
                  <button type="button" className="btn ghost" onClick={() => setMode('')}>
                    取消
                  </button>
                  <button type="submit" className="btn danger" disabled={busy || reason.trim().length < 2}>
                    确认不做
                  </button>
                </div>
              </form>
            )}
          </>
        )}
        {mode === 'edit' && editBase !== req.version && (
          <div className="rq-note">
            <p className="warn-text">你编辑的时候，这条需求有了新变化。最新内容是：</p>
            <p className="prose rq-body">
              {req.title}
              {'\n'}
              {req.body}
            </p>
            <button type="button" className="btn" onClick={() => setEditBase(req.version)}>
              看过了，用我下面写的继续
            </button>
          </div>
        )}
        {mode === 'edit' && (
          <RequirementForm
            initial={{ title: req.title, body: req.body, priority: req.priority, due_on: req.due_on }}
            submitLabel={req.status === 'REJECTED' ? '重新提交' : '保存'}
            onCancel={() => setMode('')}
            onSubmit={(v) => act(() => requirementsApi.edit(req.requirement_id, editBase, v), '需求已更新')}
          />
        )}
      </header>

      {req.stage === 'TO_ACCEPT' && (
        <AcceptBox
          key={req.version}
          req={req}
          members={members}
          viewerId={viewerId}
          canReview={canReview}
          notify={notify}
          act={async (fn, done) => {
            const ok = await act(fn, done);
            if (ok) await onChanged();
            return ok;
          }}
          onOpenTask={onOpenTask}
        />
      )}

      <section className="section">
        <h2>
          讨论 <span className="count">{req.comments.length}</span>
        </h2>
        {req.comments.length > 0 && (
          <ul className="rq-comments">
            {req.comments.map((c) => (
              <li key={c.comment_id}>
                <div className="rq-meta">
                  <strong>{personName(c.author_id, members)}</strong>
                  <span>{timeAgo(c.created_at)}</span>
                </div>
                <p className="prose">{c.body}</p>
              </li>
            ))}
          </ul>
        )}
        <form
          className="field"
          onSubmit={async (e) => {
            e.preventDefault();
            if (await act(() => requirementsApi.comment(req.requirement_id, comment.trim()), '', true)) setComment('');
          }}
        >
          <label htmlFor="rq-comment">说说你的看法，或者问清楚细节</label>
          <textarea id="rq-comment" rows={2} maxLength={4000} value={comment} onChange={(e) => setComment(e.target.value)} />
          <div className="form-actions">
            <button type="submit" className="btn" disabled={busy || !comment.trim()}>
              发表
            </button>
          </div>
        </form>
      </section>

      {req.tasks.length > 0 && (
        <section className="section">
          <h2>
            任务 <span className="count">{progressText(req) || req.tasks.length}</span>
          </h2>
          <ul className="rq-list">
            {req.tasks.map((t) => (
              <li key={t.task_id}>
                <button type="button" className="rq-row" onClick={() => onOpenTask(t.task_id)}>
                  <span className="rq-row-title">{t.title}</span>
                  <span className="rq-meta">
                    <StatusPill status={t.merged ? 'MERGED' : t.reverted ? 'REVERTED' : t.status} />
                    <span>{personName(t.assignee_id, members)}</span>
                    {t.due_on && <span>截止 {t.due_on}</span>}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}

      {open && (
        <section className="section">
          <h2>
            拆成任务 {req.items.length > 0 && !req.planning && <span className="count">{req.items.length}</span>}
          </h2>
          {req.error && (
            <p className="danger-text rq-note" role="alert">
              {req.error}
            </p>
          )}
          {req.planning ? (
            <p className="rq-working" role="status">
              <Loader2 size={15} className="spin" />
              正在处理，好了这里会自动更新，可以先去做别的。
            </p>
          ) : canReview ? (
            <PlanEditor
              req={req}
              members={members}
              tasks={tasks}
              notify={notify}
              onUpdate={onUpdate}
              onReload={onReload}
              onChanged={onChanged}
            />
          ) : req.items.length ? (
            <PlanReadOnly items={req.items} members={members} />
          ) : (
            <Empty title="还没有拆成任务">评审通过后，由维护者拆任务并派发。</Empty>
          )}
        </section>
      )}
    </div>
  );
}

export function RequirementsView({
  projectId,
  members,
  viewerId,
  canReview,
  tasks,
  notify,
  onChanged,
  onOpenTask,
  openId,
  onOpen,
  startCreating = false,
}: {
  projectId: string;
  members: MemberItem[];
  viewerId: string;
  canReview: boolean;
  tasks: AgentTask[];
  notify: (text: string, tone?: 'ok' | 'danger') => void;
  onChanged: () => Promise<void> | void;
  onOpenTask: (taskId: string) => void;
  /** 打开着哪个需求，由外层放进地址栏；不传时自己记 */
  openId?: string | null;
  onOpen?: (id: string | null) => void;
  /** 从别处点“提需求”进来：直接打开表单 */
  startCreating?: boolean;
}) {
  const [list, setList] = useState<Requirement[] | null>(null);
  const [loadError, setLoadError] = useState('');
  const [own, setOwn] = useState<string | null>(null);
  const selected = onOpen ? openId ?? null : own;
  const setSelected = onOpen ?? setOwn;
  const [creating, setCreating] = useState(startCreating);

  // 只认最后一次：先发出、后回来的旧列表不能盖掉刚改好的内容
  const seq = useRef(0);
  const load = useCallback(async () => {
    const mine = ++seq.current;
    try {
      const got = await requirementsApi.list(projectId);
      if (mine !== seq.current) return;
      setList(got);
      setLoadError('');
    } catch (e) {
      if (mine === seq.current) setLoadError(errText(e));
    }
  }, [projectId]);
  const update = useCallback((r: Requirement) => {
    seq.current += 1;
    setList((cur) => {
      const rest = cur ?? [];
      return rest.some((x) => x.requirement_id === r.requirement_id)
        ? rest.map((x) => (x.requirement_id === r.requirement_id ? r : x))
        : [r, ...rest];
    });
  }, []);

  useEffect(() => {
    setList(null);
    setOwn(null);
    setCreating(startCreating);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  // 相关任务的状态一变就重新取进度；打开某个需求时也取一次，看到最新的讨论
  const signature = tasks
    .filter((t) => t.requirement_id)
    .map((t) => `${t.task_id}:${t.status}:${Boolean(t.merge_result?.merged)}:${Boolean(t.merge_result?.reverted)}`)
    .join();
  useEffect(() => {
    void load();
  }, [load, signature, selected]);

  // 别人的新评论、新需求：开着页面时隔一会儿取一次
  useEffect(() => {
    const timer = window.setInterval(() => !document.hidden && void load(), 15_000);
    return () => window.clearInterval(timer);
  }, [load]);

  const working = Boolean(list?.some((r) => r.planning));
  useEffect(() => {
    if (!working) return;
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => window.clearInterval(timer);
  }, [working, load]);

  const rows = useMemo(() => [...(list ?? [])].sort((a, b) => rank(a) - rank(b)), [list]);
  const current = list?.find((r) => r.requirement_id === selected);

  if (current) {
    return (
      <Detail
        key={current.requirement_id}
        req={current}
        members={members}
        viewerId={viewerId}
        canReview={canReview}
        tasks={tasks}
        notify={notify}
        onBack={() => setSelected(null)}
        onUpdate={update}
        onReload={load}
        onChanged={onChanged}
        onOpenTask={onOpenTask}
      />
    );
  }

  return (
    <div className="page">
      <header className="page-head">
        <h1>需求</h1>
        <button type="button" className="btn" data-guide="page-action" aria-expanded={creating} onClick={() => setCreating((v) => !v)}>
          <Plus size={14} />
          提需求
        </button>
      </header>

      {creating && (
        <RequirementForm
          submitLabel="提交评审"
          draftKey={`${viewerId}:new-req:${projectId}`}
          onCancel={() => setCreating(false)}
          onSubmit={async (v) => {
            try {
              const r = await requirementsApi.create(projectId, v);
              update(r);
              setCreating(false);
              setSelected(r.requirement_id);
              notify('需求已提交，维护者会收到提醒');
              await onChanged();
              return true;
            } catch (e) {
              notify(errText(e), 'danger');
              return false;
            }
          }}
        />
      )}

      {selected && list && !current && <p className="danger-text">打不开链接里的需求：它不存在，或者在你没加入的项目里。</p>}
      {loadError && (
        <p className="danger-text" role="alert">
          需求没读出来：{loadError}{' '}
          <button type="button" className="link" onClick={() => void load()}>
            再试一次
          </button>
        </p>
      )}
      {!list && !loadError && <p className="muted">正在读取…</p>}
      {list?.length === 0 && !creating && (
        <Empty title="还没有需求">项目里每个人都可以提。讨论清楚后，维护者把它拆成任务派给大家。</Empty>
      )}
      {rows.length > 0 && (
        <ul className="rq-list">
          {rows.map((r) => (
            <li key={r.requirement_id}>
              <button
                type="button"
                className={`rq-row${r.status === 'REJECTED' ? ' dim' : ''}`}
                onClick={() => setSelected(r.requirement_id)}
              >
                <span className="rq-row-title">
                  {r.priority < 2 && <span className={`prio p${r.priority}`}>P{r.priority}</span>}
                  {r.title}
                </span>
                <span className="rq-meta">
                  <ReqPill req={r} />
                  {progressText(r) && <span className="num">{progressText(r)}</span>}
                  {r.due_on && (
                    <span className={rank(r) < 2 && r.due_on < today() ? 'danger-text' : undefined}>截止 {r.due_on}</span>
                  )}
                  <span>{personName(r.author_id, members)} 提出</span>
                  {r.comments.length > 0 && <span>{r.comments.length} 条讨论</span>}
                  <span>{timeAgo(r.created_at)}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
