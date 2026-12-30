import { useState } from 'react';
import { UserPlus } from 'lucide-react';
import { InvitePanel } from './InvitePanel';
import { ROLE_LABEL, personName, timeAgo } from './format';
import { Picker } from './Picker';
import { ProjectSettingsSection, WebhooksSection } from './ProjectAdmin';
import { RulesView } from './RulesView';
import type { ApprovalRule, MemberItem, ProjectAuditItem, ProjectInfo } from './types';
import { Avatar, Empty } from './ui';

type Role = MemberItem['role'];

const ROLE_OPTIONS: Array<{ value: Role; label: string }> = [
  { value: 'owner', label: ROLE_LABEL.owner },
  { value: 'maintainer', label: ROLE_LABEL.maintainer },
  { value: 'developer', label: ROLE_LABEL.developer },
  { value: 'viewer', label: ROLE_LABEL.viewer },
];

function auditText(a: ProjectAuditItem, members: MemberItem[]): string {
  const who = personName(a.actor_id, members);
  const d = a.detail as Record<string, unknown>;
  const role = (k: string) => ROLE_LABEL[String(d[k] ?? '')] ?? String(d[k] ?? '');
  switch (a.action) {
    case 'member_add':
      return `${who} 添加了 ${personName(a.target, members)}，角色${role('role')}`;
    case 'invite_create':
      return `${who} 生成了邀请链接，角色${role('role')}`;
    case 'invite_revoke':
      return `${who} 作废了一个邀请链接`;
    case 'invite_join':
      return `${who} 通过 ${personName(String(d.invited_by ?? ''), members)} 的邀请链接加入，角色${role('role')}`;
    case 'member_role':
      return `${who} 把 ${personName(a.target, members)} 从${role('from')}改为${role('to')}`;
    case 'member_remove':
      return `${who} 移出了 ${personName(a.target, members)}${d.handover_to ? `，${String(d.tasks)} 个任务交给 ${personName(String(d.handover_to), members)}` : ''}`;
    case 'rule_add': {
      const ids = (d.approver_ids as string[] | undefined) ?? [];
      const names = ids.length ? ids.map((u) => personName(u, members)).join('、') : '任意维护者';
      return `${who} 新增审批规则 ${a.target}：${names}，${String(d.required ?? 1)} 人批准`;
    }
    case 'rule_remove':
      return `${who} 删除了审批规则 ${a.target}`;
    case 'project_settings': {
      const parts = Object.entries(d).map(([k, v]) => {
        const to = (v as { to?: unknown })?.to;
        const lbl = k === 'name' ? '名称' : k === 'daily_token_budget' ? '每日预算' : k === 'max_steps_per_task' ? '每轮步数' : k === 'merge_freeze' ? '封版' : k === 'task_token_budget' ? '单任务用量上限' : k === 'test_command' ? '测试命令' : k === 'setup_command' ? '安装命令' : k === 'private_paths' ? '不许发给 AI 的文件' : k === 'sandbox_network' ? 'Agent 联网' : k === 'allow_test_edits' ? '允许改已有测试' : k;
        return `${lbl}改为 ${to === '' ? '空' : to === true ? '是' : to === false ? '否' : String(to)}`;
      });
      return `${who} 修改了项目设置：${parts.join('，')}`;
    }
    case 'webhook_add':
      return `${who} 添加了群机器人 ${a.target}`;
    case 'webhook_remove':
      return `${who} 删除了群机器人 ${a.target}`;
    case 'task_revert':
      return `${who} 撤回了任务「${a.target}」的合并：${String(d.reason ?? '')}${d.force ? '（没通过测试确认，仍然撤回）' : ''}`;
    case 'push_to_source':
      return `${who} 把改动推到了原仓库的分支 ${a.target}`;
    default:
      return `${who} ${a.action} ${a.target}`;
  }
}

function AddMemberForm({
  busy,
  ssoName,
  onAdd,
  onCancel,
}: {
  busy: boolean;
  ssoName?: string;
  onAdd: (p: { username: string; display_name: string; role: Role; initial_password?: string }) => Promise<boolean>;
  onCancel: () => void;
}) {
  const [username, setUsername] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [role, setRole] = useState<Role>('developer');
  const [password, setPassword] = useState('');

  return (
    <form
      className="memory-form"
      onSubmit={async (e) => {
        e.preventDefault();
        await onAdd({
          username: username.trim(),
          display_name: displayName.trim(),
          role,
          initial_password: password || undefined,
        });
      }}
    >
      <div className="field-row">
        <div className="field grow">
          <label htmlFor="mb-username">账号</label>
          <input
            id="mb-username"
            required
            minLength={2}
            pattern="[A-Za-z0-9_.\-]+"
            autoComplete="off"
            value={username}
            placeholder="erin_dev"
            onChange={(e) => setUsername(e.target.value)}
          />
        </div>
        <div className="field grow">
          <label htmlFor="mb-name">姓名</label>
          <input id="mb-name" value={displayName} placeholder="Erin" onChange={(e) => setDisplayName(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="mb-role">角色</label>
          <Picker id="mb-role" label="角色" value={role} options={ROLE_OPTIONS} onChange={setRole} />
        </div>
      </div>
      <div className="field">
        <label htmlFor="mb-password">初始密码</label>
        <input
          id="mb-password"
          type="password"
          minLength={8}
          autoComplete="new-password"
          value={password}
          placeholder={
            ssoName ? `至少 8 位；留空则用${ssoName}登录` : '新账号必填，至少 8 位；已有账号留空'
          }
          onChange={(e) => setPassword(e.target.value)}
        />
      </div>
      <div className="form-actions">
        <button type="button" className="btn ghost" onClick={onCancel}>
          取消
        </button>
        <button type="submit" className="btn primary" disabled={busy}>
          添加
        </button>
      </div>
    </form>
  );
}

export function AccessView({
  members,
  viewerId,
  ssoName,
  myRole,
  project,
  notify,
  onProjectChanged,
  rules,
  audit,
  busy,
  onAdd,
  onChangeRole,
  onRemove,
  onCreateRule,
  onDeleteRule,
}: {
  members: MemberItem[];
  viewerId: string;
  ssoName?: string;
  myRole?: string;
  project: ProjectInfo | null;
  notify: (text: string, tone?: 'danger') => void;
  onProjectChanged: () => void;
  rules: ApprovalRule[];
  audit: ProjectAuditItem[] | null;
  busy: string | null;
  onAdd: (p: { username: string; display_name: string; role: Role; initial_password?: string }) => Promise<boolean>;
  onChangeRole: (m: MemberItem, role: Role) => void;
  /** 手上还有没做完的任务时返回说明，要选人接手后再移出 */
  onRemove: (m: MemberItem, handoverTo?: string) => Promise<string | null>;
  onCreateRule: (pattern: string, approverIds: string[], required: number) => Promise<boolean>;
  onDeleteRule: (rule: ApprovalRule) => void;
}) {
  const isOwner = myRole === 'owner';
  const [adding, setAdding] = useState<'' | 'invite' | 'manual'>('');
  const [confirming, setConfirming] = useState<string | null>(null);
  const [handover, setHandover] = useState<{ note: string; to: string } | null>(null);
  // 能接手任务的人：开发者及以上的在用成员
  const heirs = (gone: MemberItem) =>
    members.filter((x) => x.user_id !== gone.user_id && x.role !== 'viewer' && !x.disabled).map((x) => ({ value: x.user_id, label: x.display_name || x.user_id }));
  const named = (id: string) => rules.filter((r) => r.approver_ids.includes(id)).map((r) => r.pattern);

  return (
    <div className="page">
      <header className="page-head">
        <h1>成员与权限</h1>
      </header>

      <section className="section">
        <header className="section-head">
          <h2>
            成员 <span className="count">{members.length}</span>
          </h2>
          <button
            type="button"
            className="btn"
            data-guide="page-action"
            aria-expanded={adding === 'invite'}
            disabled={!isOwner}
            title={isOwner ? undefined : '只有项目所有者可以邀请和管理成员'}
            onClick={() => setAdding((v) => (v ? '' : 'invite'))}
          >
            <UserPlus size={14} />
            邀请同事
          </button>
        </header>

        {adding === 'invite' && project && (
          <InvitePanel
            projectId={project.project_id}
            members={members}
            notify={notify}
            onClose={() => setAdding('')}
            onManual={() => setAdding('manual')}
          />
        )}
        {adding === 'manual' && (
          <AddMemberForm
            busy={busy === 'member'}
            ssoName={ssoName}
            onCancel={() => setAdding('')}
            onAdd={async (p) => {
              const ok = await onAdd(p);
              if (ok) setAdding('');
              return ok;
            }}
          />
        )}

        <ul className="members" data-guide="members">
          {members.map((m) => {
            const self = m.user_id === viewerId;
            const rulePaths = named(m.user_id);
            const name = personName(m.user_id, members);
            return (
              <li key={m.user_id} className="member">
                <Avatar name={name} size={30} />
                <div className="member-text">
                  <span className="member-name">
                    {name}
                    {self && <span className="muted"> · 我</span>}
                    {Boolean(m.disabled) && <span className="tag tag-off">已停用</span>}
                  </span>
                  <span className="mono muted member-account">{m.username}</span>
                </div>
                <div className="member-actions">
                  {isOwner && !self ? (
                    <Picker
                      label={`${name} 的角色`}
                      value={m.role}
                      options={ROLE_OPTIONS}
                      disabled={Boolean(busy)}
                      onChange={(r) => onChangeRole(m, r)}
                    />
                  ) : (
                    <span className="member-role">{ROLE_LABEL[m.role]}</span>
                  )}
                  {isOwner && !self && confirming !== m.user_id && (
                    <button
                      type="button"
                      className="btn ghost"
                      disabled={Boolean(busy) || rulePaths.length > 0}
                      title={rulePaths.length ? `是审批规则 ${rulePaths.join('、')} 的审批人，先调整规则` : undefined}
                      onClick={() => {
                        setHandover(null); // 上一个人的交接提示不能带到这一个
                        setConfirming(m.user_id);
                      }}
                    >
                      移出
                    </button>
                  )}
                  {confirming === m.user_id && (
                    <>
                      {handover && (
                        <span className="handover">
                          <span className="warn-text">{handover.note}</span>
                          <Picker
                            label="接手的人"
                            value={handover.to}
                            options={heirs(m)}
                            onChange={(to) => setHandover({ ...handover, to })}
                          />
                        </span>
                      )}
                      <button
                        type="button"
                        className="btn danger"
                        disabled={Boolean(busy)}
                        onClick={async () => {
                          const note = await onRemove(m, handover?.to);
                          if (note === null) {
                            setConfirming(null);
                            setHandover(null);
                          } else setHandover({ note, to: heirs(m)[0]?.value ?? '' });
                        }}
                      >
                        {handover ? '交接并移出' : '确认移出'}
                      </button>
                      <button
                        type="button"
                        className="btn ghost"
                        onClick={() => {
                          setConfirming(null);
                          setHandover(null);
                        }}
                      >
                        取消
                      </button>
                    </>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      </section>

      {project && (
        <ProjectSettingsSection project={project} canEdit={isOwner && !project.archived_at} notify={notify} onSaved={onProjectChanged} />
      )}

      <RulesView
        rules={rules}
        members={members}
        canManage={isOwner}
        busy={busy}
        onCreate={onCreateRule}
        onDelete={onDeleteRule}
      />

      {project && audit && (
        <WebhooksSection projectId={project.project_id} canManage={isOwner && !project.archived_at} notify={notify} />
      )}

      {audit && (
        <section className="section">
          <h2>操作记录</h2>
          {audit.length === 0 ? (
            <Empty title="还没有成员或规则变动" />
          ) : (
            <ul className="audit">
              {audit.map((a) => (
                <li key={a.audit_id}>
                  <span>{auditText(a, members)}</span>
                  <span className="muted num">{timeAgo(a.created_at)}</span>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}
