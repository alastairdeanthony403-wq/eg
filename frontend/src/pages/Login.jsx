import { Link, useNavigate } from "react-router-dom";
import { useMemo, useState } from "react";
import { useAuth } from "@/lib/auth";
import { TrendingUp, Sparkles } from "lucide-react";

// Tiny, honest password strength read — length + variety, plus a nudge away
// from the most common passwords. Not a security control (the server enforces
// the real rules); just user feedback.
const COMMON = new Set([
  "password", "password1", "password123", "12345678", "123456789",
  "qwerty123", "iloveyou1", "trustno1", "passw0rd", "welcome123",
]);
function scorePassword(pw) {
  if (!pw) return { pct: 0, label: "", color: "var(--text-mute)" };
  if (COMMON.has(pw.toLowerCase()))
    return { pct: 20, label: "Too common", color: "var(--sell)" };
  let s = 0;
  if (pw.length >= 8) s++;
  if (pw.length >= 12) s++;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw)) s++;
  if (/\d/.test(pw)) s++;
  if (/[^A-Za-z0-9]/.test(pw)) s++;
  const tiers = [
    { pct: 20, label: "Very weak", color: "var(--sell)" },
    { pct: 40, label: "Weak", color: "var(--warn)" },
    { pct: 60, label: "Okay", color: "var(--warn)" },
    { pct: 80, label: "Good", color: "var(--accent-2)" },
    { pct: 100, label: "Strong", color: "var(--accent)" },
  ];
  return tiers[Math.min(s, 5) - 1] || tiers[0];
}

export default function Login({ mode = "login" }) {
  const isReg = mode === "register";
  const { login, register, loading } = useAuth();
  const nav = useNavigate();
  const [form, setForm] = useState({
    identifier: "",
    username: "",
    email: "",
    phone: "",
    password: "",
  });
  const [err, setErr] = useState("");
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));

  const strength = useMemo(() => scorePassword(form.password), [form.password]);

  const submit = async (e) => {
    e.preventDefault();
    setErr("");
    try {
      if (isReg) {
        if (form.username.trim().length < 3)
          throw new Error("Username must be at least 3 characters.");
        if (form.password.length < 8)
          throw new Error("Password must be at least 8 characters.");
        if (!form.email.trim() && !form.phone.trim())
          throw new Error("Add an email address or a phone number.");
        await register({
          username: form.username.trim(),
          password: form.password,
          email: form.email.trim() || undefined,
          phone: form.phone.trim() || undefined,
        });
      } else {
        await login(form.identifier.trim(), form.password);
      }
      nav("/dashboard");
    } catch (e) {
      setErr(e.message || "Failed");
    }
  };

  return (
    <div className="min-h-screen relative grid-bg flex items-center justify-center p-6" data-testid="auth-page">
      <div className="aurora" />
      <div className="relative z-10 grid md:grid-cols-2 gap-10 max-w-5xl w-full items-center">
        {/* left brand */}
        <div className="hidden md:block">
          <div className="flex items-center gap-3 mb-8">
            <div className="w-11 h-11 rounded-xl bg-[var(--accent)] flex items-center justify-center" style={{ boxShadow: "var(--glow-mint)" }}>
              <TrendingUp size={22} color="#00130b" strokeWidth={2.5} />
            </div>
            <div>
              <div className="font-bold text-lg leading-none">AI Trading Engine</div>
              <div className="text-xs mono text-[var(--text-mute)] mt-1">SMC · BACKTEST · JOURNAL</div>
            </div>
          </div>
          <h1 className="text-5xl font-extrabold leading-[1.05] mb-5" style={{ fontFamily: 'Sora' }}>
            Trade like a<br/>
            <span style={{ background: "linear-gradient(90deg, var(--accent-2), var(--accent))", WebkitBackgroundClip: "text", color: "transparent" }}>
              quant desk.
            </span>
          </h1>
          <p className="text-[var(--text-dim)] text-base leading-relaxed max-w-md mb-8">
            Smart-money signals across BTC, ETH, BNB, SOL — with explainable confidence,
            a real backtester, and a journal that sharpens your process on every trade.
          </p>
          <div className="grid grid-cols-3 gap-4 max-w-md">
            {[
              { v: "9", l: "SMC checks per signal" },
              { v: "4", l: "Live symbols tracked" },
              { v: "1m–4h", l: "Multi-timeframe" },
            ].map((s, i) => (
              <div key={i} className="panel p-4">
                <div className="mono text-2xl font-bold text-[var(--accent)]">{s.v}</div>
                <div className="text-xs text-[var(--text-mute)] mt-1">{s.l}</div>
              </div>
            ))}
          </div>
        </div>

        {/* right form */}
        <div className="panel p-8 fade-up" data-testid="auth-form-panel">
          <div className="flex items-center gap-2 mb-1">
            <Sparkles size={16} className="text-[var(--accent)]" />
            <span className="section-title">{isReg ? "Create account" : "Welcome back"}</span>
          </div>
          <h2 className="text-2xl font-bold mb-6">{isReg ? "Start trading smarter" : "Sign in to your terminal"}</h2>
          <form onSubmit={submit} className="space-y-4">
            {isReg ? (
              <>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Username</label>
                  <input className="input" data-testid="auth-username-input" required
                    autoComplete="username"
                    value={form.username} onChange={set("username")}
                    placeholder="quant_alex" />
                </div>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Email <span className="text-[var(--text-mute)]">(email or phone required)</span></label>
                  <input className="input" type="email" data-testid="auth-email-input"
                    autoComplete="email"
                    value={form.email} onChange={set("email")}
                    placeholder="you@firm.com" />
                </div>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Phone <span className="text-[var(--text-mute)]">(UK numbers e.g. 07…)</span></label>
                  <input className="input" type="tel" data-testid="auth-phone-input"
                    autoComplete="tel"
                    value={form.phone} onChange={set("phone")}
                    placeholder="07911 123456" />
                </div>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Password</label>
                  <input className="input" type="password" data-testid="auth-password-input" required
                    autoComplete="new-password"
                    value={form.password} onChange={set("password")}
                    placeholder="min 8 characters" />
                  {form.password && (
                    <div className="mt-2" data-testid="auth-strength">
                      <div className="meter"><span style={{ width: `${strength.pct}%`, background: strength.color }} /></div>
                      <div className="text-[11px] mt-1" style={{ color: strength.color }}>{strength.label}</div>
                    </div>
                  )}
                </div>
              </>
            ) : (
              <>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Username, email or phone</label>
                  <input className="input" data-testid="auth-identifier-input" required
                    autoComplete="username"
                    value={form.identifier} onChange={set("identifier")}
                    placeholder="quant_alex" />
                </div>
                <div>
                  <label className="text-xs text-[var(--text-mute)] mb-1 block">Password</label>
                  <input className="input" type="password" data-testid="auth-password-input" required
                    autoComplete="current-password"
                    value={form.password} onChange={set("password")}
                    placeholder="••••••••" />
                </div>
              </>
            )}
            {err && <div className="text-sm text-[var(--sell)]" data-testid="auth-error">{err}</div>}
            <button className="btn btn-primary w-full" disabled={loading} data-testid="auth-submit-btn">
              {loading ? "..." : isReg ? "Create account" : "Sign in"}
            </button>
          </form>
          <div className="mt-6 pt-6 border-t border-[var(--line)] text-sm text-[var(--text-dim)] text-center">
            {isReg ? (
              <>Already have one? <Link to="/login" className="text-[var(--accent)] font-semibold" data-testid="auth-toggle-link">Sign in</Link></>
            ) : (
              <>New here? <Link to="/register" className="text-[var(--accent)] font-semibold" data-testid="auth-toggle-link">Create an account</Link></>
            )}
          </div>
          <div className="mt-4 text-center">
            <Link to="/welcome" className="text-xs text-[var(--text-mute)] hover:text-[var(--text-dim)]" data-testid="auth-back-link">← Back to home</Link>
          </div>
        </div>
      </div>
    </div>
  );
}
