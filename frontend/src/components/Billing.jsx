import { useEffect, useState } from "react";
import { loadStripe } from "@stripe/stripe-js";
import { Elements, CardElement, useStripe, useElements } from "@stripe/react-stripe-js";
import { apiFetch } from "@/lib/api";
import { CreditCard, Trash2, Plus, ShieldCheck, Star } from "lucide-react";

// CRA inlines REACT_APP_* env vars at build time. Set
// REACT_APP_STRIPE_PUBLISHABLE_KEY on Vercel and redeploy.
const PUB_KEY = process.env.REACT_APP_STRIPE_PUBLISHABLE_KEY || "";
const stripePromise = PUB_KEY ? loadStripe(PUB_KEY) : null;

const CARD_STYLE = {
  style: {
    base: {
      color: "#e6edf3",
      fontFamily: "JetBrains Mono, monospace",
      fontSize: "15px",
      "::placeholder": { color: "#5a6470" },
    },
    invalid: { color: "#ff4d6d" },
  },
};

function AddCardForm({ onAdded, onCancel }) {
  const stripe = useStripe();
  const elements = useElements();
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const submit = async (e) => {
    e.preventDefault();
    setErr("");
    if (!stripe || !elements) return;
    setBusy(true);
    try {
      const { client_secret } = await apiFetch("/api/billing/setup-intent", {
        method: "POST", body: "{}",
      });
      const result = await stripe.confirmCardSetup(client_secret, {
        payment_method: { card: elements.getElement(CardElement) },
      });
      if (result.error) throw new Error(result.error.message || "Card could not be saved.");
      await apiFetch("/api/billing/payment-methods/confirm", {
        method: "POST",
        body: JSON.stringify({ pm_id: result.setupIntent.payment_method }),
      });
      onAdded();
    } catch (e) {
      setErr(e.message || "Failed to save card.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="panel-flat p-4 space-y-3" data-testid="add-card-form">
      <div className="input" style={{ paddingTop: 13, paddingBottom: 13 }}>
        <CardElement options={CARD_STYLE} />
      </div>
      {err && <div className="text-sm text-[var(--sell)]" data-testid="add-card-error">{err}</div>}
      <div className="flex gap-2">
        <button className="btn btn-primary" disabled={busy || !stripe} data-testid="add-card-save">
          {busy ? "Saving..." : "Save card"}
        </button>
        <button type="button" className="btn btn-ghost" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}

export default function Billing() {
  const [methods, setMethods] = useState([]);
  const [loading, setLoading] = useState(true);
  const [adding, setAdding] = useState(false);
  const [err, setErr] = useState("");

  const load = () => {
    setLoading(true);
    apiFetch("/api/billing/payment-methods")
      .then((d) => setMethods(d.payment_methods || []))
      .catch((e) => setErr(e.message))
      .finally(() => setLoading(false));
  };
  useEffect(load, []);

  const remove = async (id) => {
    setErr("");
    try {
      await apiFetch(`/api/billing/payment-methods/${id}`, { method: "DELETE" });
      load();
    } catch (e) { setErr(e.message); }
  };

  const makeDefault = async (id) => {
    setErr("");
    try {
      await apiFetch(`/api/billing/payment-methods/${id}/default`, { method: "POST", body: "{}" });
      load();
    } catch (e) { setErr(e.message); }
  };

  return (
    <div className="panel p-6" data-testid="billing-panel">
      <div className="flex items-center gap-2 mb-1">
        <CreditCard size={16} className="text-[var(--accent)]" />
        <span className="section-title">Billing</span>
      </div>
      <h2 className="text-xl font-bold mb-1">Payment methods</h2>
      <div className="flex items-center gap-2 text-xs text-[var(--text-mute)] mb-5">
        <ShieldCheck size={13} className="text-[var(--accent)]" />
        Payments secured by Stripe — card details never touch our servers.
      </div>

      {err && <div className="text-sm text-[var(--sell)] mb-3" data-testid="billing-error">{err}</div>}

      {loading ? (
        <div className="text-[var(--text-mute)] text-sm">Loading…</div>
      ) : methods.length === 0 ? (
        <div className="text-[var(--text-dim)] text-sm mb-4">No payment methods saved yet.</div>
      ) : (
        <div className="space-y-2 mb-4">
          {methods.map((m) => (
            <div key={m.id} className="panel-flat p-3 flex items-center justify-between" data-testid="pm-row">
              <div className="flex items-center gap-3">
                <div className="w-9 h-9 rounded-lg bg-[var(--bg-3)] flex items-center justify-center">
                  <CreditCard size={16} className="text-[var(--accent-2)]" />
                </div>
                <div>
                  <div className="text-sm font-semibold capitalize">
                    {m.brand || "card"} •••• {m.last4}
                    {m.is_default && (
                      <span className="pill pill-buy ml-2"><Star size={10} /> Default</span>
                    )}
                  </div>
                  <div className="text-xs text-[var(--text-mute)] mono">
                    Expires {String(m.exp_month).padStart(2, "0")}/{m.exp_year}
                  </div>
                </div>
              </div>
              <div className="flex items-center gap-2">
                {!m.is_default && (
                  <button className="btn btn-ghost text-xs" onClick={() => makeDefault(m.id)} data-testid="pm-default">
                    Set default
                  </button>
                )}
                <button className="btn btn-ghost text-xs" onClick={() => remove(m.id)} data-testid="pm-remove" aria-label="Remove card">
                  <Trash2 size={14} />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {!stripePromise ? (
        <div className="text-xs text-[var(--text-mute)] panel-flat p-3">
          Adding a card isn't enabled on this deployment yet — set
          <span className="mono"> REACT_APP_STRIPE_PUBLISHABLE_KEY</span> and redeploy.
        </div>
      ) : adding ? (
        <Elements stripe={stripePromise}>
          <AddCardForm onAdded={() => { setAdding(false); load(); }} onCancel={() => setAdding(false)} />
        </Elements>
      ) : (
        <button className="btn btn-ghost" onClick={() => setAdding(true)} data-testid="add-pm-btn">
          <Plus size={15} /> Add payment method
        </button>
      )}
    </div>
  );
}
