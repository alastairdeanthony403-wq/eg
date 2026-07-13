import { Link } from "react-router-dom";
import { useState } from "react";
import { useAuth } from "@/lib/auth";
import { TrendingUp, MailCheck } from "lucide-react";

export default function ForgotPassword() {
  const { forgotPassword } = useAuth();
  const [identifier, setIdentifier] = useState("");
  const [sent, setSent] = useState(false);
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    try {
      const r = await forgotPassword(identifier.trim());
      setMsg(r?.message || "If an account with an email exists, we've sent a reset link.");
      setSent(true);
    } catch (e) {
      // Even on error, keep the response generic — never reveal account state.
      setMsg("If an account with an email exists, we've sent a reset link.");
      setSent(true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen relative grid-bg flex items-center justify-center p-6" data-testid="forgot-page">
      <div className="aurora" />
      <div className="relative z-10 w-full max-w-md">
        <div className="flex items-center gap-3 mb-6 justify-center">
          <div className="w-10 h-10 rounded-xl bg-[var(--accent)] flex items-center justify-center" style={{ boxShadow: "var(--glow-mint)" }}>
            <TrendingUp size={20} color="#00130b" strokeWidth={2.5} />
          </div>
          <div className="font-bold text-lg">AI Trading Engine</div>
        </div>

        <div className="panel p-8 fade-up">
          {sent ? (
            <div className="text-center" data-testid="forgot-sent">
              <div className="w-12 h-12 rounded-full bg-[rgba(0,255,163,0.1)] flex items-center justify-center mx-auto mb-4">
                <MailCheck size={22} className="text-[var(--accent)]" />
              </div>
              <h2 className="text-xl font-bold mb-2">Check your inbox</h2>
              <p className="text-[var(--text-dim)] text-sm leading-relaxed mb-6">{msg}</p>
              <Link to="/login" className="btn btn-primary w-full" data-testid="forgot-back-login">
                Back to sign in
              </Link>
            </div>
          ) : (
            <>
              <span className="section-title">Reset password</span>
              <h2 className="text-2xl font-bold mb-2 mt-1">Forgot your password?</h2>
              <p className="text-[var(--text-dim)] text-sm mb-6">
                Enter your username, email, or phone and we'll send a reset link to the
                email on your account.
              </p>
              <form onSubmit={submit} className="space-y-4">
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Username, email or phone</label>
                  <input className="input" data-testid="forgot-identifier" required
                    value={identifier} onChange={(e) => setIdentifier(e.target.value)}
                    placeholder="quant_alex" />
                </div>
                <button className="btn btn-primary w-full" disabled={busy} data-testid="forgot-submit">
                  {busy ? "..." : "Send reset link"}
                </button>
              </form>
              <div className="mt-6 pt-6 border-t border-[var(--line)] text-sm text-center">
                <Link to="/login" className="text-[var(--text-dim)] hover:text-[var(--accent)]" data-testid="forgot-back">
                  ← Back to sign in
                </Link>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
