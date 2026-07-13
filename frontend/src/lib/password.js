// Shared password-strength read used by sign-up and reset screens.
// Honest user feedback only — the server enforces the real policy.
const COMMON = new Set([
  "password", "password1", "password123", "12345678", "123456789",
  "qwerty123", "iloveyou1", "trustno1", "passw0rd", "welcome123",
]);

export function scorePassword(pw) {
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
