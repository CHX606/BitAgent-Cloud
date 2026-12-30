import { Component, type ErrorInfo, type ReactNode } from 'react';

/** 页面某处出错时给出说明和出路，而不是一片空白。换到别的页面（resetKey 变了）自动恢复。 */
export class ErrorBoundary extends Component<{ children: ReactNode; resetKey?: string }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('页面出错', error, info.componentStack);
  }

  componentDidUpdate(prev: { resetKey?: string }) {
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null });
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="fatal" role="alert">
        <div className="empty">
          <strong>这个页面出错了</strong>
          <div className="empty-body">
            已经提交的内容不受影响。刷新后还是这样的话，把下面这行发给管理员：
            <p className="mono error-line">{error.message || String(error)}</p>
            <div className="fatal-actions">
              <button type="button" className="btn primary" onClick={() => window.location.reload()}>
                刷新页面
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }
}
