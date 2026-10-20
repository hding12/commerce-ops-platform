import { Component, type ReactNode } from "react";

interface ErrorBoundaryProps { children: ReactNode; reload?: () => void }
interface ErrorBoundaryState { failed: boolean }

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { failed: false };

  static getDerivedStateFromError(): ErrorBoundaryState { return { failed: true }; }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <main className="shell main" id="main" tabIndex={-1}>
        <section className="card" role="alert">
          <h1>页面暂时无法显示</h1>
          <p>页面遇到意外错误。当前页面不会自动重放请求或修改业务数据。</p>
          <button type="button" onClick={this.props.reload ?? (() => window.location.reload())}>重新加载页面</button>
        </section>
      </main>
    );
  }
}
