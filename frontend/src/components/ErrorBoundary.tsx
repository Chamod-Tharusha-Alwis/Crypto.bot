import React from "react";

interface ErrorBoundaryProps {
  children: React.ReactNode;
  fallbackTitle?: string;
  resetKey?: string;
}

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, errorMessage: "" };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      errorMessage: error?.message || "Unexpected rendering error",
    };
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false, errorMessage: "" });
    }
  }

  render(): React.ReactNode {
    if (this.state.hasError) {
      return (
        <div className="panel" style={{ padding: 18, borderColor: "rgba(244, 63, 94, 0.5)" }}>
          <h3 className="panel-title" style={{ color: "#fda4af", marginBottom: 6 }}>
            {this.props.fallbackTitle || "Panel render error caught"}
          </h3>
          <p className="muted wrap-anywhere" style={{ marginBottom: 12 }}>
            {this.state.errorMessage}
          </p>
          <div style={{ display: "flex", gap: 8 }}>
            <button
              type="button"
              className="btn-primary btn-sm"
              onClick={() => this.setState({ hasError: false, errorMessage: "" })}
            >
              Retry View
            </button>
            <button
              type="button"
              className="btn-ghost btn-sm"
              onClick={() => window.location.reload()}
            >
              Reload Page
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
