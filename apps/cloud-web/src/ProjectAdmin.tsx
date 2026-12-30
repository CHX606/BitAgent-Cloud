import { useCallback, useEffect, useRef, useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { cloudApi } from './api';
import { formatTokens, timeAgo } from './format';
import { Picker } from './Picker';
import type { ProjectInfo, WebhookList } from './types';
import { Empty } from './ui';

type Notify = (text: string, tone?: 'danger') => void;

/** 项目设置（所有者）：名称、每日 Token 预算、每轮最多步数。 */
export function ProjectSettingsSection({
  project,
  canEdit,
  notify,
  onSaved,
}: {
  project: ProjectInfo;
  canEdit: boolean;
  notify: Notify;
  onSaved: () => void;
}) {
  const [name, setName] = useState(project.name);
  const [budget, setBudget] = useState(String(project.daily_token_budget));
  const [steps, setSteps] = useState(String(project.max_steps_per_task));
  const [taskBudget, setTaskBudget] = useState(String(project.task_token_budget ?? 300000));
  const [allowTestEdits, setAllowTestEdits] = useState(Boolean(project.allow_test_edits));
  const [testCmd, setTestCmd] = useState(project.test_command ?? '');
  const [detected, setDetected] = useState('');
  const [setup, setSetup] = useState(project.setup_command ?? '');
  const [hidden, setHidden] = useState(project.private_paths ?? '');
  const [setupDetected, setSetupDetected] = useState('');
  const [online, setOnline] = useState(project.sandbox_network == null || Boolean(project.sandbox_network));
  const [freeze, setFreeze] = useState(project.merge_freeze ?? '');
  const [busy, setBusy] = useState(false);
  const dirtyRef = useRef(false);

  useEffect(() => {
    cloudApi
      .getTestCommand(project.project_id)
      .then((r) => {
        setDetected(r.detected);
        setSetupDetected(r.setup_detected ?? '');
      })
      .catch(() => setDetected(''));
  }, [project.project_id, project.test_command]);

  useEffect(() => {
    if (dirtyRef.current) return; // 我正改着，别人保存了也不冲掉我没保存的
    setName(project.name);
    setBudget(String(project.daily_token_budget));
    setSteps(String(project.max_steps_per_task));
    setTaskBudget(String(project.task_token_budget ?? 300000));
    setAllowTestEdits(Boolean(project.allow_test_edits));
    setTestCmd(project.test_command ?? '');
    setSetup(project.setup_command ?? '');
    setHidden(project.private_paths ?? '');
    setOnline(project.sandbox_network == null || Boolean(project.sandbox_network));
    setFreeze(project.merge_freeze ?? '');
  }, [project.merge_freeze, project.name, project.daily_token_budget, project.max_steps_per_task, project.task_token_budget, project.allow_test_edits, project.test_command, project.setup_command, project.sandbox_network, project.private_paths]);

  const dirty =
    name.trim() !== project.name ||
    Number(budget) !== project.daily_token_budget ||
    Number(steps) !== project.max_steps_per_task ||
    Number(taskBudget) !== (project.task_token_budget ?? 300000) ||
    allowTestEdits !== Boolean(project.allow_test_edits) ||
    testCmd.trim() !== (project.test_command ?? '') ||
    setup.trim() !== (project.setup_command ?? '') ||
    hidden.trim() !== (project.private_paths ?? '') ||
    online !== (project.sandbox_network == null || Boolean(project.sandbox_network)) ||
    freeze.trim() !== (project.merge_freeze ?? '');
  dirtyRef.current = dirty;

  return (
    <section className="section">
      <h2>项目设置</h2>
      <form
        className="memory-form"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          try {
            await cloudApi.updateProjectSettings(project.project_id, {
              name: name.trim(),
              daily_token_budget: Number(budget),
              max_steps_per_task: Number(steps),
              task_token_budget: Number(taskBudget),
              allow_test_edits: allowTestEdits,
              test_command: testCmd.trim(),
              setup_command: setup.trim(),
              private_paths: hidden.trim(),
              sandbox_network: online,
              merge_freeze: freeze.trim(),
            });
            dirtyRef.current = false;
            notify('项目设置已保存');
            onSaved();
          } catch (err) {
            notify(`保存失败：${(err as Error).message}`, 'danger');
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="field-row">
          <div className="field grow">
            <label htmlFor="ps-name">名称</label>
            <input id="ps-name" required minLength={2} maxLength={120} disabled={!canEdit} value={name} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="ps-budget">每日 Token 预算</label>
            <input
              id="ps-budget"
              type="number"
              min={500}
              step="any"
              disabled={!canEdit}
              value={budget}
              onChange={(e) => setBudget(e.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="ps-steps">每轮最多步数</label>
            <input id="ps-steps" type="number" min={2} max={100} disabled={!canEdit} value={steps} onChange={(e) => setSteps(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="ps-task-budget">每个任务最多用多少 Token</label>
            <input
              id="ps-task-budget"
              type="number"
              min={10000}
              max={5000000}
              step="any"
              disabled={!canEdit}
              value={taskBudget}
              onChange={(e) => setTaskBudget(e.target.value)}
            />
          </div>
        </div>
        <div className="field">
          <label htmlFor="ps-private">不许发给 AI 的文件</label>
          <textarea
            id="ps-private"
            className="mono"
            rows={Math.min(8, Math.max(2, hidden.split('\n').length))}
            maxLength={4000}
            disabled={!canEdit}
            placeholder={'一行一个，例如：\nsrc/pricing/\ndata/customers/'}
            value={hidden}
            onChange={(e) => setHidden(e.target.value)}
          />
          <p className="muted form-hint">
            Agent 读不到、搜不到、改不了这些文件，终端里也没有；文件名仍然看得到。跑测试会用到它们，测试输出里来自这些文件的代码行会被隐藏。
          </p>
        </div>
        <div className="field">
          <label htmlFor="ps-setup">安装依赖的命令</label>
          <textarea
            id="ps-setup"
            className="mono"
            rows={Math.min(6, Math.max(2, setup.split('\n').length))}
            maxLength={2000}
            disabled={!canEdit}
            placeholder={setupDetected ? `不填就用自动判断的：\n${setupDetected}` : '没有认出需要装的依赖；要装的话写在这里，例如 npm ci'}
            value={setup}
            onChange={(e) => setSetup(e.target.value)}
          />
          <p className="muted form-hint">第一次用到时自动安装，装好的环境会存下来，依赖没变就不用再装。</p>
        </div>
        <div className="field">
          <label htmlFor="ps-test">测试命令</label>
          <input
            id="ps-test"
            className="mono"
            maxLength={300}
            disabled={!canEdit}
            placeholder={detected ? `不填就用自动判断的：${detected}` : '不填就按仓库里的文件自动判断'}
            value={testCmd}
            onChange={(e) => setTestCmd(e.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="ps-freeze">封版（填了原因就生效，清空解除）</label>
          <input
            id="ps-freeze"
            maxLength={200}
            disabled={!canEdit}
            placeholder="例如：周五晚上发版，周一解除"
            value={freeze}
            onChange={(e) => setFreeze(e.target.value)}
          />
          <p className="muted form-hint">封版期间照常派活、写代码、审批，只是不能合并；紧急修复由项目所有者合并。</p>
        </div>
        <label className="check-row">
          <input type="checkbox" disabled={!canEdit} checked={online} onChange={(e) => setOnline(e.target.checked)} />
          Agent 可以联网
        </label>
        <p className="muted form-hint">
          打开后 Agent 能装依赖、查文档、跑任意命令，代码照样要审批才能合并；加了依赖会在审批时标出来。容器里没有任何密钥，但代码对它可见，保密要求高的项目可以关掉。
        </p>
        <label className="check-row">
          <input
            type="checkbox"
            disabled={!canEdit}
            checked={allowTestEdits}
            onChange={(e) => setAllowTestEdits(e.target.checked)}
          />
          允许 Agent 修改已有测试
        </label>
        <p className="muted form-hint">
          需求改变了行为、或旧测试写死了过时的值时，Agent 才能改旧测试，并要在说明里逐条讲清原因；审批时这些改动会单独列出，必须有维护者批准。不打开时 Agent 只能新增测试。
        </p>
        <p className="muted form-hint">
          Agent 改代码时、提交前和合并前的自动验收都用上面这两条命令，在独立的容器里跑。
        </p>
        <p className="muted form-hint">
          今天已用 {formatTokens(project.tokens_used_today)} / {formatTokens(project.daily_token_budget)}，超出后当天不能再跑 Agent。
          {!canEdit && ' 只有项目所有者可以修改。'}
        </p>
        {canEdit && (
          <div className="form-actions">
            <button type="submit" className="btn primary" disabled={busy || !dirty}>
              保存
            </button>
          </div>
        )}
      </form>
    </section>
  );
}

/** 群提醒：把待审批、驳回、验收、合并、中断推到企业微信群 / 飞书群 / 自定义 Webhook。 */
export function WebhooksSection({ projectId, canManage, notify }: { projectId: string; canManage: boolean; notify: Notify }) {
  const [data, setData] = useState<WebhookList | null>(null);
  const [adding, setAdding] = useState(false);
  const [kind, setKind] = useState('wecom');
  const [name, setName] = useState('');
  const [url, setUrl] = useState('');
  const [secret, setSecret] = useState('');
  const [events, setEvents] = useState<string[]>([]);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const d = await cloudApi.getWebhooks(projectId);
      setData(d);
      setEvents((cur) => (cur.length ? cur : d.default_events));
    } catch (e) {
      notify(`读取群提醒失败：${(e as Error).message}`, 'danger');
    }
  }, [projectId, notify]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = async (key: string, fn: () => Promise<WebhookList>, ok?: string) => {
    setBusy(key);
    try {
      setData(await fn());
      if (ok) notify(ok);
      return true;
    } catch (e) {
      notify((e as Error).message, 'danger');
      void load();
      return false;
    } finally {
      setBusy(null);
    }
  };

  if (!data) return null;
  const label = (ev: string) => data.events.find((x) => x.event === ev)?.label ?? ev;

  return (
    <section className="section">
      <header className="section-head">
        <h2>群提醒</h2>
        <button
          type="button"
          className="btn ghost"
          disabled={!canManage}
          title={canManage ? undefined : '只有项目所有者可以配置'}
          onClick={() => setAdding((v) => !v)}
        >
          <Plus size={14} />
          添加群机器人
        </button>
      </header>

      {adding && (
        <form
          className="memory-form"
          onSubmit={async (e) => {
            e.preventDefault();
            const ok = await run(
              'add',
              () => cloudApi.addWebhook(projectId, { kind, name: name.trim(), url: url.trim(), secret: secret.trim(), events }),
              '已添加，可以点“发测试消息”试一下'
            );
            if (ok) {
              setAdding(false);
              setName('');
              setUrl('');
              setSecret('');
            }
          }}
        >
          <div className="field-row">
            <div className="field">
              <label htmlFor="wh-kind">类型</label>
              <Picker
                id="wh-kind"
                label="类型"
                value={kind}
                options={data.kinds.map((k) => ({ value: k.kind, label: k.label }))}
                onChange={setKind}
              />
            </div>
            <div className="field grow">
              <label htmlFor="wh-name">名称</label>
              <input id="wh-name" required maxLength={40} placeholder="研发群" value={name} onChange={(e) => setName(e.target.value)} />
            </div>
          </div>
          <div className="field">
            <label htmlFor="wh-url">机器人地址</label>
            <input
              id="wh-url"
              required
              className="mono"
              autoComplete="off"
              placeholder={
                kind === 'wecom'
                  ? 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…'
                  : kind === 'feishu'
                    ? 'https://open.feishu.cn/open-apis/bot/v2/hook/…'
                    : 'https://…'
              }
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
          </div>
          {kind !== 'wecom' && (
            <div className="field">
              <label htmlFor="wh-secret">{kind === 'feishu' ? '签名密钥（机器人开了签名校验才填）' : '签名密钥（可选）'}</label>
              <input id="wh-secret" type="password" autoComplete="off" value={secret} onChange={(e) => setSecret(e.target.value)} />
            </div>
          )}
          <fieldset className="field">
            <legend>推送哪些事件</legend>
            <div className="pick-list">
              {data.events.map((ev) => (
                <span key={ev.event} className="check pick">
                  <input
                    id={`whe-${ev.event}`}
                    type="checkbox"
                    checked={events.includes(ev.event)}
                    onChange={(e) =>
                      setEvents((cur) => (e.target.checked ? [...cur, ev.event] : cur.filter((x) => x !== ev.event)))
                    }
                  />
                  <label htmlFor={`whe-${ev.event}`}>{ev.label}</label>
                </span>
              ))}
            </div>
          </fieldset>
          <div className="form-actions">
            <button type="button" className="btn ghost" onClick={() => setAdding(false)}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={busy === 'add' || events.length === 0}>
              添加
            </button>
          </div>
        </form>
      )}

      {data.items.length === 0 ? (
        <Empty title="还没有配置群机器人">配好后，待审批、驳回、验收结果、合并和执行中断会推到群里。</Empty>
      ) : (
        <ul className="rules hooks">
          {data.items.map((h) => (
            <li key={h.webhook_id} className="rule" data-off={!h.enabled || undefined}>
              <span className="rule-path">
                {h.name}
                <span className="tag">{h.kind_label}</span>
                {!h.enabled && <span className="tag">已停用</span>}
              </span>
              <span className="rule-who">
                <span className="mono muted">{h.url_masked}</span>
                <span className="muted"> · {h.events.map(label).join('、')}</span>
                {h.last_ok === false && <span className="hook-err"> · 上次失败：{h.last_error}</span>}
                {h.last_ok === true && h.last_sent_at && <span className="muted"> · {timeAgo(h.last_sent_at)}发送成功</span>}
              </span>
              {canManage && (
                <span className="hook-actions">
                  <button
                    type="button"
                    className="btn ghost"
                    disabled={Boolean(busy)}
                    onClick={() => void run('test', () => cloudApi.testWebhook(projectId, h.webhook_id), '测试消息已发出')}
                  >
                    发测试消息
                  </button>
                  <button
                    type="button"
                    className="btn ghost"
                    disabled={Boolean(busy)}
                    onClick={() => void run('toggle', () => cloudApi.patchWebhook(projectId, h.webhook_id, { enabled: !h.enabled }))}
                  >
                    {h.enabled ? '停用' : '启用'}
                  </button>
                  <button
                    type="button"
                    className="icon-btn"
                    aria-label={`删除 ${h.name}`}
                    disabled={Boolean(busy)}
                    onClick={() => void run('del', () => cloudApi.deleteWebhook(projectId, h.webhook_id), '已删除')}
                  >
                    <Trash2 size={14} />
                  </button>
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
