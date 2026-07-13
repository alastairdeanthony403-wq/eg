import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { useMemo, useState } from "react";
import { useAuth } from "@/lib/auth";
import { scorePassword } from "@/lib/password";
import { TrendingUp, CheckCircle2 } from "lucide-react";

export default function ResetPassword() {
  const { resetPassword } = useAuth();
  const nav = useNavigate();
  const [params] = useSearchParams();
  const token = params.get("token") || "";

  const [form, setForm] = useState({ next: "", confirm: "" });
  const [err, setErr] = useState("");
  const [done, setDone] = useState(false);
  const [busy, setBusy] = useState(false);
  const strength = useMemo(() => scorePassword(form.next), [form.next]);
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));

  const submit = async (e) => {
    e.preventDefault();
    setErr("");
    if (form.next.length < 8) return setErr("Password must be at least 8 characters.");
    if (form.next !== form.confirm) return setErr("Passwords don't match.");
    setBusy(true);
    try {
      await resetPassword(token, form.next);
      setDone(true);
      setTimeout(() => nav("/login"), 1800);
    } catch (e) {
      setErr(e.message || "This reset link is invalid or has expired. Request a new one.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen relative grid-bg flex items-center justify-center p-6" data-testid="reset-page">
      <div className="aurora" />
      <div className="relative z-10 w-full max-w-md">
        <div className="flex items-center gap-3 mb-6 justify-center">
          <div className="w-10 h-10 rounded-xl bg-[var(--accent)] flex items-center justify-center" style={{ boxShadow: "var(--glow-mint)" }}>
            <TrendingUp size={20} color="#00130b" strokeWidth={2.5} />
          </div>
          <div className="font-bold text-lg">AI Trading Engine</div>
        </div>

        <div className="panel p-8 fade-up">
          {done ? (
            <div className="text-center" data-testid="reset-done">
              <div className="w-12 h-12 rounded-full bg-[rgba(0,255,163,0.1)] flex items-center justify-center mx-auto mb-4">
                <CheckCircle2 size={22} className="text-[var(--accent)]" />
              </div>
              <h2 className="text-xl font-bold mb-2">Password updated</h2>
              <p className="text-[var(--text-dim)] text-sm mb-6">
                You've been signed out of all sessions. Redirecting you to sign in…
              </p>
              <Link to="/login" className="btn btn-primary w-full">Sign in</Link>
            </div>
          ) : !token ? (
            <div className="text-center" data-testid="reset-notoken">
              <h2 className="text-xl font-bold mb-2">Invalid reset link</h2>
              <p className="text-[var(--text-dim)] text-sm mb-6">
                This link is missing its token. Request a new one.
              </p>
              <Link to="/forgot-password" className="btn btn-primary w-full">Request a new link</Link>
            </div>
          ) : (
            <>
              <span className="section-title">Reset password</span>
              <h2 className="text-2xl font-bold mb-6 mt-1">Choose a new password</h2>
              <form onSubmit={submit} className="space-y-4">
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">New password</label>
                  <input className="input" type="password" data-testid="reset-next" required
                    autoComplete="new-password"
                    value={form.next} onChange={set("next")} placeholder="min 8 characters" />
                  {form.next && (
                    <div className="mt-2" data-testid="reset-strength">
                      <div className="meter"><span style={{ width: `${strength.pct}%`, background: strength.color }} /></div>
                      <div className="text-[11px] mt-1" style={{ color: strength.color }}>{strength.label}</div>
                    </div>
                  )}
                </div>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Confirm new password</label>
                  <input className="input" type="password" data-testid="reset-confirm" required
                    autoComplete="new-password"
                    value={form.confirm} onChange={set("confirm")} placeholder="••••••••" />
                </div>
                {err && (
                  <div className="text-sm text-[var(--sell)]" data-testid="reset-error">
                    {err}
                    <div className="mt-1">
                      <Link to="/forgot-password" className="text-[var(--accent)] hover:underline" data-testid="reset-request-new">
                        Request a new link
                      </Link>
                    </div>
                  </div>
                )}
                <button className="btn btn-primary w-full" disabled={busy} data-testid="reset-submit">
                  {busy ? "..." : "Update password"}
                </button>
              </form>
              <div className="mt-6 pt-6 border-t border-[var(--line)] text-sm text-center">
                <Link to="/login" className="text-[var(--text-dim)] hover:text-[var(--accent)]">← Back to sign in</Link>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
