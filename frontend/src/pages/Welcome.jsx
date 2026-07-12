import { Link } from "react-router-dom";
import {
  TrendingUp,
  FlaskConical,
  LayoutDashboard,
  Layers,
  BookOpen,
  ArrowRight,
  ShieldCheck,
} from "lucide-react";

const FEATURES = [
  {
    icon: <LayoutDashboard size={18} />,
    title: "Live signals",
    body: "Smart-money-concept reads across BTC, ETH, BNB and SOL with an explainable confidence score on every call.",
  },
  {
    icon: <FlaskConical size={18} />,
    title: "Real backtester",
    body: "Replay strategies over historical candles with warm-up bars, walk-forward splits and honest out-of-sample stats.",
  },
  {
    icon: <Layers size={18} />,
    title: "Paper trading",
    body: "Practise the workflow with simulated fills — spread, slippage and commission modelled, no real money at risk.",
  },
  {
    icon: <BookOpen size={18} />,
    title: "Trade journal",
    body: "Every entry and exit logged so you can review your judgement and sharpen your process over time.",
  },
];

const STATS = [
  { v: "9", l: "SMC checks per signal" },
  { v: "4", l: "Live symbols tracked" },
  { v: "1m–4h", l: "Multi-timeframe" },
];

export default function Welcome() {
  return (
    <div className="min-h-screen relative grid-bg" data-testid="welcome-page">
      <div className="aurora" />

      <div className="relative z-10 max-w-6xl mx-auto px-6">
        {/* top bar */}
        <header className="flex items-center justify-between py-6">
          <div className="flex items-center gap-3">
            <div
              className="w-10 h-10 rounded-xl bg-[var(--accent)] flex items-center justify-center"
              style={{ boxShadow: "var(--glow-mint)" }}
            >
              <TrendingUp size={20} color="#00130b" strokeWidth={2.5} />
            </div>
            <div>
              <div className="font-bold text-base leading-none">AI Trading Engine</div>
              <div className="mono text-[10px] text-[var(--text-mute)] mt-1">
                SMC · BACKTEST · JOURNAL
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Link to="/login" className="btn btn-ghost" data-testid="welcome-login-link">
              Log in
            </Link>
            <Link
              to="/register"
              className="btn btn-primary"
              data-testid="welcome-register-link"
            >
              Create account
            </Link>
          </div>
        </header>

        {/* hero */}
        <section className="grid lg:grid-cols-2 gap-12 items-center pt-10 pb-16 fade-up">
          <div>
            <span className="pill pill-buy mb-6">
              <span className="pulse-dot" /> Skill-building terminal
            </span>
            <h1
              className="text-5xl md:text-6xl font-extrabold leading-[1.03] mb-6"
              style={{ fontFamily: "Sora" }}
            >
              Learn to read<br />
              price like a{" "}
              <span
                style={{
                  background: "linear-gradient(90deg, var(--accent-2), var(--accent))",
                  WebkitBackgroundClip: "text",
                  color: "transparent",
                }}
              >
                quant desk.
              </span>
            </h1>
            <p className="text-[var(--text-dim)] text-lg leading-relaxed max-w-lg mb-8">
              A practice environment for traders. Study smart-money signals, backtest
              your ideas on real candles, and paper-trade the workflow — so you build
              judgement and process, not just watch a chart. This is a craft you
              practise; results are never guaranteed.
            </p>
            <div className="flex flex-wrap items-center gap-3 mb-6">
              <Link
                to="/register"
                className="btn btn-primary"
                data-testid="welcome-cta-register"
              >
                Get started <ArrowRight size={16} />
              </Link>
              <Link to="/login" className="btn btn-ghost" data-testid="welcome-cta-login">
                I already have an account
              </Link>
            </div>
            <div className="flex items-center gap-2 text-xs text-[var(--text-mute)]">
              <ShieldCheck size={14} className="text-[var(--accent)]" />
              Paper trading only — no real funds, no profit promises.
            </div>
          </div>

          {/* stat panel */}
          <div className="panel p-8 fade-up">
            <div className="section-title mb-5">Inside the terminal</div>
            <div className="grid grid-cols-3 gap-4 mb-8">
              {STATS.map((s, i) => (
                <div key={i} className="panel-flat p-4 text-center">
                  <div className="mono text-2xl font-bold text-[var(--accent)]">{s.v}</div>
                  <div className="text-[11px] text-[var(--text-mute)] mt-1 leading-tight">
                    {s.l}
                  </div>
                </div>
              ))}
            </div>
            <div className="space-y-4">
              {FEATURES.map((f, i) => (
                <div key={i} className="flex items-start gap-3">
                  <div className="w-9 h-9 shrink-0 rounded-lg panel-flat flex items-center justify-center text-[var(--accent-2)]">
                    {f.icon}
                  </div>
                  <div>
                    <div className="font-semibold text-sm">{f.title}</div>
                    <div className="text-xs text-[var(--text-dim)] leading-relaxed mt-0.5">
                      {f.body}
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* footer */}
        <footer className="border-t border-[var(--line)] py-8 flex flex-col sm:flex-row items-center justify-between gap-4">
          <div className="text-xs text-[var(--text-mute)]">
            AI Trading Engine · educational practice tool. Not financial advice.
          </div>
          <div className="flex items-center gap-4 text-sm">
            <Link to="/login" className="text-[var(--text-dim)] hover:text-[var(--accent)]">
              Log in
            </Link>
            <Link to="/register" className="text-[var(--accent)] font-semibold">
              Create account
            </Link>
          </div>
        </footer>
      </div>
    </div>
  );
}
