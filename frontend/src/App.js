import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import { AuthProvider, useAuth } from "@/lib/auth";
import Welcome from "@/pages/Welcome";
import Login from "@/pages/Login";
import ForgotPassword from "@/pages/ForgotPassword";
import ResetPassword from "@/pages/ResetPassword";
import AppShell from "@/pages/AppShell";
import Dashboard from "@/pages/Dashboard";
import Backtester from "@/pages/Backtester";
import Settings from "@/pages/Settings";
import Journal from "@/pages/Journal";
import PaperTrading from "@/pages/PaperTrading";
import Account from "@/pages/Account";

function Protected({ children }) {
  const { user } = useAuth();
  if (!user) return <Navigate to="/welcome" replace />;
  return children;
}

function PublicOnly({ children }) {
  const { user } = useAuth();
  if (user) return <Navigate to="/dashboard" replace />;
  return children;
}

export default function App() {
  return (
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          <Route path="/welcome"  element={<PublicOnly><Welcome /></PublicOnly>} />
          <Route path="/login"    element={<PublicOnly><Login mode="login" /></PublicOnly>} />
          <Route path="/register" element={<PublicOnly><Login mode="register" /></PublicOnly>} />
          <Route path="/forgot-password" element={<PublicOnly><ForgotPassword /></PublicOnly>} />
          <Route path="/reset-password"  element={<ResetPassword />} />
          <Route element={<Protected><AppShell /></Protected>}>
            <Route path="/"           element={<Navigate to="/dashboard" replace />} />
            <Route path="/dashboard"  element={<Dashboard />} />
            <Route path="/backtester" element={<Backtester />} />
            <Route path="/journal"    element={<Journal />} />
            <Route path="/settings"   element={<Settings />} />
            <Route path="/paper"      element={<PaperTrading />} />
            <Route path="/account"    element={<Account />} />
          </Route>
          <Route path="*" element={<Navigate to="/dashboard" replace />} />
        </Routes>
      </BrowserRouter>
    </AuthProvider>
  );
}
