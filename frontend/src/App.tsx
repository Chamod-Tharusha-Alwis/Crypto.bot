import { FormEvent, Suspense, lazy, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { formatFriendlyError, login } from "./api";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { Layout } from "./components/Layout";
import { AppDataProvider, useAppData } from "./context/AppDataContext";
import { ThemeProvider, useTheme } from "./context/ThemeContext";

const OverviewPage = lazy(() => import("./pages/OverviewPage").then((m) => ({ default: m.OverviewPage })));
const TradePage = lazy(() => import("./pages/TradePage").then((m) => ({ default: m.TradePage })));
const ScannerPage = lazy(() => import("./pages/ScannerPage").then((m) => ({ default: m.ScannerPage })));
const BotsPage = lazy(() => import("./pages/BotsPage").then((m) => ({ default: m.BotsPage })));
const HistoryPage = lazy(() => import("./pages/HistoryPage").then((m) => ({ default: m.HistoryPage })));
const ModelsPage = lazy(() => import("./pages/ModelsPage").then((m) => ({ default: m.ModelsPage })));
const SignalsPage = lazy(() => import("./pages/SignalsPage").then((m) => ({ default: m.SignalsPage })));
const SystemHealthPage = lazy(() =>
  import("./pages/SystemHealthPage").then((m) => ({ default: m.SystemHealthPage }))
);
const SettingsPage = lazy(() => import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage })));

function LoginScreen() {
  const { onSignedIn } = useAppData();
  const { preference, resolved, cycleTheme } = useTheme();
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [totpCode, setTotpCode] = useState("");
  const [showTotp, setShowTotp] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setErr(null);
    try {
      await login(username, password, totpCode || undefined);
      setPassword("");
      setTotpCode("");
      await onSignedIn();
    } catch (e2) {
      const msg = formatFriendlyError(e2);
      if (msg.toLowerCase().includes("2fa") || msg.toLowerCase().includes("totp")) {
        setShowTotp(true);
      }
      setErr(msg);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-shell">
      <div className="login-topbar">
        <span className="demo-badge-pill">DEMO ONLY · BINANCE FUTURES DEMO · REAL OFF</span>
        <button type="button" className="btn-ghost btn-sm" onClick={cycleTheme}>
          {resolved === "dark" ? "☾" : "☀"} {preference}
        </button>
      </div>
      <div className="login-center">
        <form className="login-card" onSubmit={handleSubmit}>
          <div className="sidebar-brand" style={{ padding: 0 }}>
            <div className="brand-mark" aria-hidden="true">
              AQ
            </div>
            <div>
              <h1 className="brand-title">AegisQuant</h1>
              <div className="brand-sub">Demo Algorithmic Trading Platform</div>
            </div>
          </div>
          {err && (
            <div className="error-bar" role="alert">
              {err}
            </div>
          )}
          <label>
            Operator Username
            <input
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              required
            />
          </label>
          <label>
            Password
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
              required
            />
          </label>
          {showTotp ? (
            <label>
              2FA Authenticator Code (6 digits)
              <input
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                placeholder="123456"
                maxLength={12}
                value={totpCode}
                onChange={(e) => setTotpCode(e.target.value)}
                autoFocus
                required
              />
            </label>
          ) : (
            <button
              type="button"
              className="btn-ghost btn-sm"
              style={{ alignSelf: "flex-start" }}
              onClick={() => setShowTotp(true)}
            >
              Have a 2FA Authenticator Code?
            </button>
          )}
          <button type="submit" className="btn-primary" disabled={busy}>
            {busy ? "Signing In..." : "Sign In to Demo Terminal"}
          </button>
        </form>
      </div>
    </div>
  );
}

function AppRoutes() {
  const { authed, loading } = useAppData();
  if (!authed) {
    if (loading) {
      return (
        <div className="login-shell">
          <div className="login-center">
            <div className="state-box" role="status">
              Checking session...
            </div>
          </div>
        </div>
      );
    }
    return <LoginScreen />;
  }

  return (
    <Layout>
      <ErrorBoundary fallbackTitle="Page Error">
        <Suspense
          fallback={
            <div className="state-box" role="status" aria-live="polite">
              Loading page...
            </div>
          }
        >
          <Routes>
            <Route path="/" element={<OverviewPage />} />
            <Route path="/trade" element={<TradePage />} />
            <Route path="/scanner" element={<ScannerPage />} />
            <Route path="/bots" element={<BotsPage />} />
            <Route path="/history" element={<HistoryPage />} />
            <Route path="/models" element={<ModelsPage />} />
            <Route path="/signals" element={<SignalsPage />} />
            <Route path="/system-health" element={<SystemHealthPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </ErrorBoundary>
    </Layout>
  );
}

export function App() {
  return (
    <ThemeProvider>
      <BrowserRouter>
        <AppDataProvider>
          <AppRoutes />
        </AppDataProvider>
      </BrowserRouter>
    </ThemeProvider>
  );
}

export default App;
