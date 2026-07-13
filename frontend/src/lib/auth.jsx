import { createContext, useContext, useEffect, useState, useCallback } from "react";
import { apiFetch } from "@/lib/api";

const AuthCtx = createContext(null);

export function AuthProvider({ children }) {
  const [user, setUser] = useState(() => {
    try { return JSON.parse(localStorage.getItem("ate_user") || "null"); } catch { return null; }
  });
  const [loading, setLoading] = useState(false);

  // ── Clear session helper ────────────────────────────────────────────
  const clearSession = useCallback(() => {
    localStorage.removeItem("token");
    localStorage.removeItem("ate_user");
    setUser(null);
  }, []);

  // ── On mount: validate stored token against /api/auth/me ────────────
  useEffect(() => {
    const token = localStorage.getItem("token");
    if (!token) {
      // No token at all — clear any stale user data
      clearSession();
      return;
    }
    // Verify token is still valid; silently log out if it isn't
    apiFetch("/api/auth/me")
      .then((r) => {
        // Token valid — refresh stored user data and issue a fresh token
        localStorage.setItem("ate_user", JSON.stringify(r));
        setUser(r);
        // Silently refresh token so it doesn't expire mid-session
        apiFetch("/api/auth/refresh")
          .then((res) => {
            if (res.token) localStorage.setItem("token", res.token);
          })
          .catch(() => {}); // non-critical
      })
      .catch(() => {
        // Token invalid or expired — log out immediately
        clearSession();
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ── Listen for the global auth:expired event fired by apiFetch ──────
  useEffect(() => {
    const handleExpired = () => clearSession();
    window.addEventListener("auth:expired", handleExpired);
    return () => window.removeEventListener("auth:expired", handleExpired);
  }, [clearSession]);

  // identifier = username / email / phone
  const login = async (identifier, password) => {
    setLoading(true);
    try {
      const data = await apiFetch("/api/auth/login", {
        method: "POST", body: JSON.stringify({ identifier, password }),
      });
      localStorage.setItem("token", data.token);
      localStorage.setItem("ate_user", JSON.stringify(data.user));
      setUser(data.user);
      return data.user;
    } finally { setLoading(false); }
  };

  // payload = { username, password, email?, phone?, name? }
  const register = async (payload) => {
    setLoading(true);
    try {
      const data = await apiFetch("/api/auth/register", {
        method: "POST", body: JSON.stringify(payload),
      });
      localStorage.setItem("token", data.token);
      localStorage.setItem("ate_user", JSON.stringify(data.user));
      setUser(data.user);
      return data.user;
    } finally { setLoading(false); }
  };

  const changePassword = async (current_password, new_password) => {
    return apiFetch("/api/auth/change-password", {
      method: "POST",
      body: JSON.stringify({ current_password, new_password }),
    });
  };

  // Public (no auth) — always resolves to a generic message from the server.
  const forgotPassword = async (identifier) => {
    return apiFetch("/api/auth/password/forgot", {
      method: "POST",
      body: JSON.stringify({ identifier }),
    });
  };

  const resetPassword = async (token, new_password) => {
    return apiFetch("/api/auth/password/reset", {
      method: "POST",
      body: JSON.stringify({ token, new_password }),
    });
  };

  // Refresh cached user profile from the server (e.g. after billing changes).
  const refreshUser = async () => {
    const r = await apiFetch("/api/auth/me");
    localStorage.setItem("ate_user", JSON.stringify(r));
    setUser(r);
    return r;
  };

  const logout = () => clearSession();

  return (
    <AuthCtx.Provider value={{ user, loading, login, register, changePassword, forgotPassword, resetPassword, refreshUser, logout }}>
      {children}
    </AuthCtx.Provider>
  );
}

export const useAuth = () => useContext(AuthCtx);
