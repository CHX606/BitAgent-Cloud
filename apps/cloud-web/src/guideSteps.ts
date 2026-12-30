import type { View } from './route';

/** 教程分成几段：每段只在用得上的时候出现一次，看过的记在账号上。 */
export type TourId =
  | 'first-project'
  | 'start'
  | 'new-project'
  | 'new-task'
  | 'task'
  | 'review'
  | 'requirements'
  | 'progress'
  | 'team'
  | 'access';

export interface GuideProgress {
  done: string[];
  /** 用户点过“跳过”：不再自动弹出，仍然可以从右上角的问号打开 */
  off: boolean;
}

export interface GuideStep {
  id: string;
  /** 指向哪里：对应元素上的 data-guide；不填就是居中的卡片 */
  target?: string;
  title: string;
  body: string;
  /** 走到这一步前先把页面切过去 */
  enter?: () => void;
  /** 高亮的地方点下去和“下一步”是同一件事 */
  clickable?: boolean;
  /** 目标不一定在：没有就马上跳过，不用等页面加载 */
  optional?: boolean;
  nextLabel?: string;
  /** 点“下一步”时替用户做的事 */
  act?: () => void;
  art?: 'flow';
}

export interface GuideContext {
  name: string;
  isAdmin: boolean;
  isOwner: boolean;
  canWrite: boolean;
  canReview: boolean;
  hasTasks: boolean;
  manyMembers: boolean;
  /** 示例项目：第一个任务已经替用户写好了 */
  example: boolean;
  /** 已经在第一段里打过招呼，就不再欢迎一次 */
  greeted: boolean;
  go: (view: View) => void;
  showThread: () => void;
  showChanges: () => void;
  showList: () => void;
  compose: () => void;
  newProject: () => void;
}

const WELCOME_BODY = '你说要做什么，AI（页面里叫 Agent）去改代码、跑测试，你看过没问题再合并。跟着箭头走一遍，大约一分钟。';

function keep(steps: Array<GuideStep | false>): GuideStep[] {
  return steps.filter((s): s is GuideStep => Boolean(s));
}

export function tourSteps(id: TourId, c: GuideContext): GuideStep[] {
  const welcome: GuideStep = {
    id: 'welcome',
    title: `${c.name}，欢迎来到 BitAgent`,
    body: WELCOME_BODY,
    nextLabel: '带我走一遍',
    art: 'flow',
  };
  switch (id) {
    case 'first-project':
      return [
        welcome,
        {
          id: 'create',
          target: 'first-project',
          title: '先建一个项目',
          body: '一个项目对应一个代码仓库。已经有代码的话，下一页可以直接导入。',
          clickable: true,
          nextLabel: '去新建',
          act: c.newProject,
        },
      ];
    case 'new-project':
      return [
        {
          id: 'source',
          target: 'np-source',
          title: '有代码就填，没有就空着',
          body: '填了会复制一份进来，不会动你原来的仓库。手上没有合适的代码，点上面的“用示例项目”就能直接体验。',
        },
        {
          id: 'name',
          target: 'np-name',
          title: '给项目起个名字',
          body: '填了仓库地址，名称和编号会自动带出来。编号建好后不能改，名称以后随时能改。',
        },
        {
          id: 'submit',
          target: 'np-submit',
          title: '点这里就建好了',
          body: '你会成为项目所有者。仓库大的话，复制要等一会儿。',
          nextLabel: '知道了',
        },
      ];
    case 'start':
      return keep([
        !c.greeted && welcome,
        {
          id: 'requirements',
          target: 'nav-requirements',
          title: '大一点的事，写成需求',
          body: c.canReview
            ? '要分几步、分给几个人做的事写在这里。AI 帮你拆成任务派出去，都做完后再由你验收。'
            : '团队要做的大事都写在这里，点进去能看到拆成了哪些任务、谁在做、验收了没有。',
          enter: () => c.go('tasks'),
        },
        {
          id: 'scope',
          target: 'task-scope',
          title: '你的活都在这里',
          body: '派给你的、你发起的、等你审批的，要你动手的排在最前面。别人在做什么，到“进度”里看。',
          enter: () => {
            c.go('tasks');
            c.showList();
          },
        },
        c.canWrite && {
          id: 'new',
          target: 'task-new',
          title: '小改动，点加号',
          body: c.canReview
            ? '像跟同事说话一样写清楚要改什么。可以自己做，也可以在这里派给别人。'
            : '像跟同事说话一样写清楚要改什么，AI 马上开始干活。',
          enter: () => {
            c.go('tasks');
            c.showList();
          },
        },
        c.hasTasks && {
          id: 'composer',
          target: 'composer',
          title: '随时可以插话',
          body: '上面是 AI 每一步在做什么。方向不对，就在这里打字告诉它。',
          enter: () => {
            c.go('tasks');
            c.showThread();
          },
        },
        c.hasTasks && {
          id: 'changes',
          target: 'changes',
          title: '改了什么，在这边看',
          body: '代码改动和测试结果都在这里。有人看过并批准，改动才会合并进主干。',
          enter: () => {
            c.go('tasks');
            c.showChanges();
          },
        },
        {
          id: 'progress',
          target: 'nav-progress',
          title: '全组做到哪了',
          body: '每个需求的进度、每个人手上的活、哪里卡住了，都在“进度”里。',
          enter: () => {
            // 窄屏上刚才切到了“改动”，看完放回原样
            c.showThread();
            c.showList();
          },
        },
        c.isOwner && {
          id: 'access',
          target: 'nav-access',
          title: '把同事拉进来',
          body: '生成一个邀请链接发给他就行。角色和审批规则也在这里管。',
        },
        {
          id: 'bell',
          target: 'bell',
          title: '不用一直盯着',
          body: 'AI 做完了、失败了，或者轮到你处理，这里都会提醒你。',
        },
        {
          id: 'help',
          target: 'help',
          title: '忘了就点问号',
          body: c.canWrite && !c.hasTasks ? '教程随时可以重看。现在来建你的第一个任务吧。' : '教程随时可以重看，也可以只看当前这一页怎么用。',
          nextLabel: c.canWrite && !c.hasTasks ? '建第一个任务' : '开始使用',
          act: c.canWrite && !c.hasTasks ? c.compose : undefined,
        },
      ]);
    case 'new-task':
      return keep([
        {
          id: 'goal',
          target: 'nt-goal',
          title: c.example ? '已经替你写好一个' : '用大白话写就行',
          body: c.example
            ? '这个毛病是示例项目里真有的，平时就像这样用大白话写。直接点“开始”，就能看 AI 把它修好。'
            : '写清楚现在是什么样、你想要什么样。不知道是哪个文件也没关系，AI 会自己找。',
        },
        {
          id: 'examples',
          target: 'nt-examples',
          optional: true,
          title: '没想好？点一个试试',
          body: '点一下会帮你填好，改几个字就能用。',
          clickable: true,
        },
        c.canReview &&
          c.manyMembers && {
            id: 'assign',
            target: 'nt-assign',
            title: '也可以派给别人',
            body: '对方会收到提醒，由他来启动 AI，做完再交回来给你验收。',
          },
        {
          id: 'submit',
          target: 'nt-submit',
          title: '写好后点这里',
          body: 'AI 会在单独的副本里改代码、跑测试，不会碰到主干。做完会提醒你。',
          nextLabel: '知道了',
        },
      ]);
    case 'task':
      return [
        {
          id: 'composer',
          target: 'composer',
          title: '随时可以插话',
          body: '上面是 AI 每一步在做什么。方向不对，就在这里打字告诉它。',
          enter: c.showThread,
        },
        {
          id: 'changes',
          target: 'changes',
          title: '改了什么，在这边看',
          body: '代码改动和测试结果都在这里。有人看过并批准，改动才会合并进主干。',
          enter: c.showChanges,
          nextLabel: '知道了',
        },
      ];
    case 'review':
      return [
        {
          id: 'diff',
          target: 'changes',
          title: '轮到你把关了',
          body: '先看改动对不对。点代码旁边的行号，可以针对那一行留意见。',
          enter: c.showChanges,
        },
        {
          id: 'decide',
          target: 'review-actions',
          title: '看完做个决定',
          body: '没问题点“批准”；想让 AI 再改，点“要求修改”写下意见；整个不要了，才点“关闭任务”。',
          enter: c.showChanges,
          nextLabel: '知道了',
        },
      ];
    case 'requirements':
      return [
        {
          id: 'page',
          target: 'page-action',
          title: c.canReview ? '写下要做的事' : '有想法就提一条',
          body: c.canReview
            ? '写好后点“AI 拆任务”，检查一遍再派给人。每个任务做到哪了，都会显示在这条需求里。'
            : '写清楚要什么、为什么要。负责人看到后会拆成任务派出去。',
          enter: () => c.go('requirements'),
          nextLabel: '知道了',
        },
      ];
    case 'progress':
      return [
        {
          id: 'page',
          target: 'prog-people',
          title: '谁手上有什么活',
          body: '点任务能直接打开。卡住很久的，可以点“催一下”提醒现在该处理的人。',
          enter: () => c.go('progress'),
          nextLabel: '知道了',
        },
      ];
    case 'team':
      return [
        {
          id: 'page',
          target: 'team-head',
          title: '写给 AI 看的团队规矩',
          body: '比如“金额一律用整数分”。启用之后，AI 每次写代码前都会先读一遍，不用你反复交代。',
          enter: () => c.go('team'),
          nextLabel: '知道了',
        },
      ];
    case 'access':
      return [
        {
          id: 'page',
          target: c.isOwner ? 'page-action' : 'members',
          title: c.isOwner ? '从这里邀请同事' : '谁能做什么，看这里',
          body: `${c.isOwner ? '生成一个链接发给对方，他自己注册就能加入。' : ''}开发者能建任务，维护者还能审批和合并，只读成员只能看。${c.isOwner ? '选错了随时能改。' : '想换角色，找项目所有者。'}`,
          enter: () => c.go('access'),
          nextLabel: '知道了',
        },
      ];
  }
}

/** 每一页对应的小教程：第一次打开这一页时出现，右上角的问号里也能单独打开。 */
export function pageTour(view: View, s: { composing: boolean; hasTask: boolean; toReview: boolean }): TourId | null {
  if (view === 'new-project') return 'new-project';
  if (view === 'requirements' || view === 'progress' || view === 'team' || view === 'access') return view;
  if (view !== 'tasks') return null;
  if (s.composing) return 'new-task';
  if (s.toReview) return 'review';
  return s.hasTask ? 'task' : null;
}
