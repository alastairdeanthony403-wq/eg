import { useState } from "react";
import { useAuth } from "@/lib/auth";
import Billing from "@/components/Billing";
import { UserCircle, Mail, Phone, KeyRound, CheckCircle2 } from "lucide-react";

function ChangePassword() {
  const { changePassword } = useAuth();
  const [form, setForm] = useState({ current: "", next: "", confirm: "" });
  const [msg, setMsg] = useState(null);   // {type, text}
  const [busy, setBusy] = useState(false);
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));

  const submit = async (e) => {
    e.preventDefault();
    setMsg(null);
    if (form.next.length < 8) return setMsg({ type: "err", text: "New password must be at least 8 characters." });
    if (form.next !== form.confirm) return setMsg({ type: "err", text: "New passwords don't match." });
    setBusy(true);
    try {
      await changePassword(form.current, form.next);
      setForm({ current: "", next: "", confirm: "" });
      setMsg({ type: "ok", text: "Password updated." });
    } catch (e) {
      setMsg({ type: "err", text: e.message || "Could not update password." });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel p-6" data-testid="change-password-panel">
      <div className="flex items-center gap-2 mb-1">
        <KeyRound size={16} className="text-[var(--accent)]" />
        <span className="section-title">Security</span>
      </div>
      <h2 className="text-xl font-bold mb-5">Change password</h2>
      <form onSubmit={submit} className="space-y-3 max-w-sm">
        <input className="input" type="password" placeholder="Current password" autoComplete="current-password"
          value={form.current} onChange={set("current")} required data-testid="cp-current" />
        <input className="input" type="password" placeholder="New password (min 8)" autoComplete="new-password"
          value={form.next} onChange={set("next")} required data-testid="cp-next" />
        <input className="input" type="password" placeholder="Confirm new password" autoComplete="new-password"
          value={form.confirm} onChange={set("confirm")} required data-testid="cp-confirm" />
        {msg && (
          <div className="text-sm" style={{ color: msg.type === "ok" ? "var(--accent)" : "var(--sell)" }} data-testid="cp-msg">
            {msg.text}
          </div>
        )}
        <button className="btn btn-primary" disabled={busy} data-testid="cp-submit">
          {busy ? "Updating…" : "Update password"}
        </button>
      </form>
    </div>
  );
}

export default function Account() {
  const { user } = useAuth();

  return (
    <div className="space-y-6 fade-up max-w-3xl" data-testid="account-page">
      <div>
        <div className="section-title">Account</div>
        <h1 className="text-3xl font-bold mt-1">Your account</h1>
        <p className="text-[var(--text-dim)] text-sm mt-1">Profile, security, and billing.</p>
      </div>

      {/* Profile */}
      <div className="panel p-6" data-testid="profile-panel">
        <div className="flex items-center gap-4">
          <div className="w-14 h-14 rounded-2xl bg-[var(--bg-3)] flex items-center justify-center">
            <UserCircle size={28} className="text-[var(--accent)]" />
          </div>
          <div>
            <div className="text-lg font-bold" data-testid="profile-username">{user?.username || user?.name || "—"}</div>
            <div className="flex flex-col gap-1 mt-1">
              {user?.email && (
                <div className="flex items-center gap-2 text-sm text-[var(--text-dim)]">
                  <Mail size={13} /> {user.email}
                  <CheckCircle2 size={13} className="text-[var(--text-mute)]" title="On file" />
                </div>
              )}
              {user?.phone && (
                <div className="flex items-center gap-2 text-sm text-[var(--text-dim)]">
                  <Phone size={13} /> {user.phone}
                  <CheckCircle2 size={13} className="text-[var(--text-mute)]" title="On file" />
                </div>
              )}
            </div>
          </div>
        </div>
        {!user?.email && (
          <div className="mt-4 flex items-start gap-2 text-xs text-[var(--warn)]" data-testid="no-email-hint">
            <Mail size={13} className="mt-0.5 shrink-0" />
            <span>Add an email to your account so you can recover it if you forget your password — password reset requires an email on file.</span>
          </div>
        )}
      </div>

      <ChangePassword />
      <Billing />
    </div>
  );
}
