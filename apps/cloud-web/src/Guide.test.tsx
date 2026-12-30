import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { Guide, HelpMenu, arrowPath, placeCard } from './Guide';
import { pageTour, tourSteps, type GuideContext, type GuideStep, type TourId } from './guideSteps';
import { repoName, suggestId } from './ProjectSwitcher';

const box = (x: number, y: number, w: number, h: number) => ({ x, y, w, h });

// jsdom 不排版：给所有元素一个固定位置，display 由测试自己控制“看不看得见”
beforeEach(() => {
  vi.spyOn(Element.prototype, 'getClientRects').mockImplementation(function (this: Element) {
    return (this.hasAttribute('hidden') ? [] : [{}]) as unknown as DOMRectList;
  });
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({ left: 100, top: 40, right: 180, bottom: 70, width: 80, height: 30, x: 100, y: 40, toJSON: () => '' });
});
afterEach(() => vi.restoreAllMocks());

const ctx = (over: Partial<GuideContext> = {}): GuideContext => ({
  name: '小陈', isAdmin: false, isOwner: false, canWrite: true, canReview: false, hasTasks: true, manyMembers: true, example: false, greeted: false,
  go: vi.fn(), showThread: vi.fn(), showChanges: vi.fn(), showList: vi.fn(), compose: vi.fn(), newProject: vi.fn(),
  ...over,
});

describe('卡片和箭头的位置', () => {
  const card = { w: 340, h: 180 };
  const view = { w: 1440, h: 900 };
  it.each([
    ['顶部导航放下面', box(250, 10, 60, 40), 'bottom'],
    ['底部输入框放旁边', box(320, 820, 580, 60), 'right'],
    ['右侧整栏放左边', box(920, 50, 510, 840), 'left'],
    ['手机底部输入框放上面', box(5, 730, 365, 75), 'top', { w: 375, h: 812 }],
    ['铺满手机时放在里面', box(4, 100, 367, 708), 'inside', { w: 375, h: 812 }],
  ])('%s', (_n, target, side, v = view) => {
    const p = placeCard(target as ReturnType<typeof box>, card, v as typeof view);
    expect(p.side).toBe(side);
    expect(p.x).toBeGreaterThanOrEqual(16);
    expect(p.y).toBeGreaterThanOrEqual(16);
    expect(p.x + card.w).toBeLessThanOrEqual((v as typeof view).w - 16);
    expect(p.y + card.h).toBeLessThanOrEqual((v as typeof view).h - 16);
  });

  it('箭头落在目标边上，不会戳进去', () => {
    const t = box(250, 10, 60, 40);
    const p = placeCard(t, card, view);
    const end = arrowPath(p.side, t, { ...p, ...card })!.split(' ').slice(-2).map(Number);
    expect(end).toEqual([280, 59]);
    expect(arrowPath('inside', t, box(0, 0, 1, 1))).toBeNull();
  });
});

describe('分步引导', () => {
  const steps: GuideStep[] = [
    { id: 'a', target: 'a', title: '第一步', body: '看这里' },
    { id: 'x', target: 'not-here', title: '不存在', body: '' },
    { id: 'b', target: 'b', title: '第二步', body: '点这里', clickable: true },
    { id: 'c', title: '最后', body: '' },
  ];
  const page = (onDone = vi.fn(), onSkip = vi.fn()) => {
    render(
      <>
        <button data-guide="a" hidden>手机上的</button>
        <button data-guide="a">电脑上的</button>
        <button data-guide="b">目标</button>
        <Guide steps={steps} onDone={onDone} onSkip={onSkip} />
      </>
    );
    return { onDone, onSkip };
  };

  it('找不到的那一步自动跳过；点高亮的按钮等于下一步', async () => {
    const { onDone } = page();
    expect(screen.getByRole('dialog', { name: '第一步' })).toBeInTheDocument();
    fireEvent.click(screen.getByText('下一步'));
    await waitFor(() => expect(screen.getByRole('dialog', { name: '第二步' })).toBeInTheDocument(), { timeout: 4000 });
    expect(screen.getByRole('img', { name: '第 2 步，共 3 步' })).toBeInTheDocument();
    fireEvent.click(screen.getByText('目标'));
    await waitFor(() => expect(screen.getByRole('dialog', { name: '最后' })).toBeInTheDocument());
    fireEvent.click(screen.getByText('知道了'));
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it('键盘能用：Esc 跳过，Tab 不会跑出卡片', () => {
    const { onSkip, onDone } = page();
    expect(screen.getByText('下一步')).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: 'Tab' });
    expect(screen.getByText('跳过')).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    expect(onSkip).toHaveBeenCalledTimes(1);
    expect(onDone).not.toHaveBeenCalled();
  });

  it('问号菜单：重看全部或只看这一页', () => {
    const start = vi.fn();
    const onPage = vi.fn();
    render(<HelpMenu onStart={start} onPage={onPage} />);
    fireEvent.click(screen.getByRole('button', { name: '新手教程' }));
    fireEvent.click(screen.getByRole('menuitem', { name: '这一页怎么用' }));
    expect(onPage).toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '新手教程' }));
    fireEvent.click(screen.getByRole('menuitem', { name: '从头看一遍教程' }));
    expect(start).toHaveBeenCalled();
  });
});

describe('教程内容按人来', () => {
  const ids = (id: TourId, c: GuideContext) => tourSteps(id, c).map((s) => s.id);
  it('只读成员不教建任务，只有所有者才教加成员', () => {
    expect(ids('start', ctx({ canWrite: false }))).not.toContain('new');
    expect(ids('start', ctx())).not.toContain('access');
    expect(ids('start', ctx({ isOwner: true }))).toContain('access');
  });
  it('还没有任务时不指对话和改动，最后直接带去建第一个任务', () => {
    const c = ctx({ hasTasks: false });
    const s = tourSteps('start', c);
    expect(s.map((x) => x.id)).not.toContain('composer');
    act(() => s.at(-1)!.act!());
    expect(c.compose).toHaveBeenCalled();
  });
  it('刚建完项目的人不再欢迎第二次', () => {
    expect(ids('start', ctx())[0]).toBe('welcome');
    expect(ids('start', ctx({ greeted: true }))).not.toContain('welcome');
  });
  it('轮到审批时讲审批，否则讲任务页', () => {
    const s = { composing: false, hasTask: true, toReview: false };
    expect(pageTour('tasks', { ...s, toReview: true })).toBe('review');
    expect(pageTour('tasks', s)).toBe('task');
    expect(pageTour('tasks', { ...s, composing: true })).toBe('new-task');
    expect(pageTour('settings', s)).toBeNull();
  });
});

describe('项目编号自动填', () => {
  it.each([
    ['https://github.com/pallets/flask.git', '', 'flask'],
    ['E:\\code\\My Shop\\', '', 'my-shop'],
    ['git@host:team/pay_core.git', '', 'pay_core'],
    ['', 'Order Center', 'order-center'],
    ['', '订单中心', 'project-x1'],
    ['', '', ''],
  ])('%s / %s → %s', (source, name, want) => {
    expect(suggestId(name || repoName(source), source, 'project-x1')).toBe(want);
    if (want) expect(want).toMatch(/^[a-z0-9_-]{2,64}$/);
  });
});
