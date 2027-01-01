import { useEffect, useState } from "react";
import {
  type AdminUserItem,
  type AuditLogItem,
  type DemoKeysStatus,
  type UserProfileMe,
  approveAdminUser,
  changeMyPassword,
  deleteUserDemoKeys,
  enable2fa,
  fetchAdminUsers,
  fetchAuditLogs,
  fetchDemoKeysStatus,
  fetchMyProfile,
  saveUserDemoKeys,
  setup2fa,
  triggerAdminGlobalKillSwitch,
} from "../api";
import { TradingSettingsPage } from "../components/TradingSettingsPage";
import { useAppData } from "../context/AppDataContext";
import { type ThemePreference, useTheme } from "../context/ThemeContext";
import { fmtUtc } from "../utils/format";

export function SettingsPage() {
  const { account, overview, refreshAll, handleLogout } = useAppData();
  const { preference, resolved, setPreference } = useTheme();
  const [section, setSection] = useState<"risk" | "exchange" | "profile" | "audit">("risk");
  const [profile, setProfile] = useState<UserProfileMe | null>(null);
  const [keyStatus, setKeyStatus] = useState<DemoKeysStatus | null>(null);
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [totpSetup, setTotpSetup] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [totpCode, setTotpCode] = useState("");
  const [currPwd, setCurrPwd] = useState("");
  const [newPwd, setNewPwd] = useState("");
  const [confirmPwd, setConfirmPwd] = useState("");
  const [auditLogs, setAuditLogs] = useState<AuditLogItem[]>([]);
  const [adminUsers, setAdminUsers] = useState<AdminUserItem[]>([]);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function loadAccountData() {
    try {
      const [me, ks, al] = await Promise.all([
        fetchMyProfile(),
        fetchDemoKeysStatus(),
        fetchAuditLogs(),
      ]);
      setProfile(me);
      setKeyStatus(ks);
      setAuditLogs(al.logs ?? []);
      if (me.role === "admin") {
        const u = await fetchAdminUsers();
        setAdminUsers(u.users ?? []);
      }
    } catch {
      // ignore initial load failures
    }
  }

  useEffect(() => {
    void loadAccountData();
  }, []);

  async function handleSaveDemoKeys() {
    if (!apiKey.trim() || !apiSecret.trim()) return;
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const res = await saveUserDemoKeys(apiKey.trim(), apiSecret.trim());
      setKeyStatus(res);
      setApiKey("");
      setApiSecret("");
      setMsg(`Encrypted Binance Demo keys saved (ending in ••••${res.key_last4}). Keys are never returned to the browser.`);
      await loadAccountData();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to save demo keys");
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteDemoKeys() {
    if (!window.confirm("Remove your stored encrypted Binance Demo API keys?")) return;
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      await deleteUserDemoKeys();
      setKeyStatus({ connected: false, exchange_name: "binance_demo", key_last4: null });
      setMsg("Stored demo API keys deleted.");
      await loadAccountData();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Failed to remove demo keys");
    } finally {
      setBusy(false);
    }
  }

  async function handleStart2fa() {
    setBusy(true);
    setErr(null);
    try {
      const res = await setup2fa();
      setTotpSetup({ secret: res.secret, otpauth_uri: res.otpauth_uri });
    } catch (e) {
      setErr(e instanceof Error ? e.message : "2FA setup failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleEnable2fa() {
    if (!totpCode.trim()) return;
    setBusy(true);
    setErr(null);
    try {
      await enable2fa(totpCode.trim());
      setTotpSetup(null);
      setTotpCode("");
      setMsg("2FA TOTP enabled for your account.");
      await loadAccountData();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Invalid 2FA code");
    } finally {
      setBusy(false);
    }
  }

  async function handleChangePassword() {
    if (!currPwd || !newPwd) return;
    if (newPwd.length < 10) {
      setErr("New password must be at least 10 characters.");
      return;
    }
    if (newPwd !== confirmPwd) {
      setErr("New password and confirmation do not match.");
      return;
    }
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      await changeMyPassword(currPwd, newPwd);
      setCurrPwd("");
      setNewPwd("");
      setConfirmPwd("");
      setMsg("Password updated. All previous sessions have been revoked.");
      await loadAccountData();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Password change failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleGlobalKillSwitch() {
    if (
      !window.confirm(
        "Trigger ADMIN GLOBAL KILL SWITCH? This immediately halts ALL bots and ALL user accounts."
      )
    ) {
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      const res = await triggerAdminGlobalKillSwitch("admin_settings_global_kill_switch");
      setMsg(`Global Kill Switch activated: ${res.bots_halted} bots and ${res.users_halted} users halted.`);
      await refreshAll(false);
      await loadAccountData();
    } catch (e) {
      setErr(e instanceof Error ? e.message : "Global Kill Switch failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      {err && <div className="banner banner-error">{err}</div>}
      {msg && <div className="banner banner-ok">{msg}</div>}

      <div className="segmented" role="tablist" aria-label="Settings Sections">
        <button
          type="button"
          role="tab"
          aria-selected={section === "risk"}
          className={section === "risk" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("risk")}
        >
          Risk &amp; Limits
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === "exchange"}
          className={section === "exchange" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("exchange")}
        >
          Exchange Demo Keys
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === "profile"}
          className={section === "profile" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("profile")}
        >
          Profile, 2FA &amp; Theme
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={section === "audit"}
          className={section === "audit" ? "seg-btn active" : "seg-btn"}
          onClick={() => setSection("audit")}
        >
          Audit &amp; Admin
        </button>
      </div>

      {section === "risk" && (
        <TradingSettingsPage
          defaultEquity={account?.margin_balance_usdt || account?.wallet_balance_usdt || 100}
          onSaved={() => void refreshAll(false)}
        />
      )}

      {section === "exchange" && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Exchange Connection (Binance Demo Only)</h2>
            <span className="pill ok">DEMO HOSTS LOCKED</span>
          </div>
          <div className="info-grid">
            <div className="info-box">
              <h4>Allowlisted Demo Hosts</h4>
              <div><code>demo-fapi.binance.com</code> (USDT-M Futures)</div>
              <div><code>demo-api.binance.com</code> (Spot Demo)</div>
              <div className="muted" style={{ marginTop: 6 }}>
                Real-money keys and keys with withdrawal permissions are strictly rejected.
              </div>
            </div>
            <div className="info-box">
              <h4>Per-User Encrypted Demo Keys</h4>
              <div>
                Stored Keys:{" "}
                <span className={`pill ${keyStatus?.connected ? "ok" : "idle"}`}>
                  {keyStatus?.connected ? `CONNECTED (••••${keyStatus.key_last4})` : "USING SERVER .ENV"}
                </span>
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
                <input
                  type="password"
                  placeholder="Binance Demo API Key"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                />
                <input
                  type="password"
                  placeholder="Binance Demo API Secret"
                  value={apiSecret}
                  onChange={(e) => setApiSecret(e.target.value)}
                />
                <div className="bot-controls-row">
                  <button
                    type="button"
                    className="btn-primary btn-sm"
                    disabled={busy || !apiKey || !apiSecret}
                    onClick={() => void handleSaveDemoKeys()}
                  >
                    Encrypt &amp; Save Demo Keys
                  </button>
                  {keyStatus?.connected && (
                    <button
                      type="button"
                      className="btn-danger btn-sm"
                      disabled={busy}
                      onClick={() => void handleDeleteDemoKeys()}
                    >
                      Remove Keys
                    </button>
                  )}
                </div>
              </div>
            </div>
          </div>
        </section>
      )}

      {section === "profile" && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Profile, 2FA, Theme &amp; Risk Disclaimer</h2>
          </div>
          <div className="info-grid">
            <div className="info-box">
              <h4>Appearance Theme</h4>
              <div className="segmented" style={{ marginTop: 6 }}>
                {(["system", "dark", "light"] as ThemePreference[]).map((pref) => (
                  <button
                    key={pref}
                    type="button"
                    className={preference === pref ? "seg-btn active" : "seg-btn"}
                    onClick={() => setPreference(pref)}
                  >
                    {pref.charAt(0).toUpperCase() + pref.slice(1)}
                  </button>
                ))}
              </div>
              <div className="muted" style={{ marginTop: 6 }}>
                Active theme: <strong>{resolved}</strong> (synced with charts and remembered locally).
              </div>
            </div>

            <div className="info-box">
              <h4>Two-Factor Authentication (TOTP)</h4>
              <div>
                Status:{" "}
                <span className={`pill ${profile?.totp_enabled ? "ok" : "warn"}`}>
                  {profile?.totp_enabled ? "ENABLED" : "NOT ENABLED"}
                </span>
              </div>
              {!profile?.totp_enabled && !totpSetup && (
                <button
                  type="button"
                  className="btn-ghost btn-sm"
                  style={{ marginTop: 8 }}
                  disabled={busy}
                  onClick={() => void handleStart2fa()}
                >
                  Set Up 2FA Authenticator
                </button>
              )}
              {totpSetup && (
                <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
                  <div className="muted">
                    Secret: <code>{totpSetup.secret}</code>
                  </div>
                  <div className="bot-controls-row">
                    <input
                      placeholder="6-digit TOTP code"
                      value={totpCode}
                      onChange={(e) => setTotpCode(e.target.value)}
                      style={{ width: 150 }}
                    />
                    <button
                      type="button"
                      className="btn-primary btn-sm"
                      disabled={busy}
                      onClick={() => void handleEnable2fa()}
                    >
                      Verify &amp; Enable
                    </button>
                  </div>
                </div>
              )}
            </div>

            <div className="info-box">
              <h4>Change Password</h4>
              <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 6 }}>
                <input
                  type="password"
                  placeholder="Current password"
                  value={currPwd}
                  onChange={(e) => setCurrPwd(e.target.value)}
                  autoComplete="current-password"
                />
                <input
                  type="password"
                  placeholder="New password (min 10 chars)"
                  value={newPwd}
                  onChange={(e) => setNewPwd(e.target.value)}
                  autoComplete="new-password"
                />
                <input
                  type="password"
                  placeholder="Confirm new password"
                  value={confirmPwd}
                  onChange={(e) => setConfirmPwd(e.target.value)}
                  autoComplete="new-password"
                />
                <button
                  type="button"
                  className="btn-primary btn-sm"
                  disabled={busy || !currPwd || !newPwd}
                  onClick={() => void handleChangePassword()}
                >
                  Update Password &amp; Revoke Old Sessions
                </button>
              </div>
            </div>

            <div className="info-box">
              <h4>Operator Session</h4>
              <div>
                User: <strong>{profile?.username || "—"}</strong> ({profile?.role || "—"}) · Mode:{" "}
                <strong>{overview?.mode || "paper_demo"}</strong>
              </div>
              <div style={{ marginTop: 10 }}>
                <button type="button" className="btn-danger btn-sm" onClick={() => void handleLogout()}>
                  Sign Out &amp; Revoke Token
                </button>
              </div>
            </div>
          </div>

          <div className="inline-warn" style={{ marginTop: 12 }}>
            <strong>Terms &amp; Risk Disclaimer:</strong> AegisQuant operates exclusively on Binance Demo / Paper accounts. Algorithmic trading carries substantial risk of loss; backtest and paper performance do not guarantee future results. Real-money execution is disabled by default.
          </div>
        </section>
      )}

      {section === "audit" && (
        <>
          {profile?.role === "admin" && (
            <section className="panel">
              <div className="panel-header">
                <div>
                  <h2 className="panel-title">Admin User Approval &amp; Global Kill Switch</h2>
                  <span className="muted">Approve new demo registrants or halt all accounts globally</span>
                </div>
                <button
                  type="button"
                  className="btn-danger btn-sm"
                  disabled={busy}
                  onClick={() => void handleGlobalKillSwitch()}
                >
                  Admin Global Kill Switch
                </button>
              </div>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>User</th>
                      <th>Role</th>
                      <th>Verified</th>
                      <th>Approved</th>
                      <th>2FA</th>
                      <th>Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {adminUsers.map((u) => (
                      <tr key={u.id}>
                        <td>
                          <strong>{u.username}</strong>
                          <span className="lev-sub">{u.email || "—"}</span>
                        </td>
                        <td>{u.role}</td>
                        <td>{u.email_verified ? "Yes" : "Pending"}</td>
                        <td>
                          <span className={`pill ${u.is_approved ? "ok" : "warn"}`}>
                            {u.is_approved ? "Approved" : "Pending"}
                          </span>
                        </td>
                        <td>{u.totp_enabled ? "On" : "Off"}</td>
                        <td>
                          {u.role !== "admin" ? (
                            <button
                              type="button"
                              className="btn-ghost btn-sm"
                              disabled={busy}
                              onClick={() =>
                                void approveAdminUser(u.id, !u.is_approved).then(() =>
                                  loadAccountData()
                                )
                              }
                            >
                              {u.is_approved ? "Revoke" : "Approve"}
                            </button>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          <section className="panel">
            <div className="panel-header">
              <h2 className="panel-title">Security Audit Log ({auditLogs.length})</h2>
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Time (UTC)</th>
                    <th>User</th>
                    <th>Action</th>
                    <th>Resource</th>
                    <th>Detail</th>
                  </tr>
                </thead>
                <tbody>
                  {auditLogs.length === 0 ? (
                    <tr>
                      <td colSpan={5} className="muted">No audit events recorded yet.</td>
                    </tr>
                  ) : (
                    auditLogs.slice(0, 50).map((a) => (
                      <tr key={a.id}>
                        <td>{fmtUtc(a.created_at)}</td>
                        <td>{a.username || "—"}</td>
                        <td><code>{a.action}</code></td>
                        <td>{a.resource}</td>
                        <td>{a.detail || "—"}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </>
  );
}
