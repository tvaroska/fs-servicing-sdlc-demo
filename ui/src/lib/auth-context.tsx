"use client";

import {
  createContext,
  useContext,
  useState,
  useEffect,
  type ReactNode,
} from "react";
import { getSession, logoutSession } from "./api";
import type { Customer, SessionInfo, StaffMember } from "./types";

interface AuthContextValue {
  session: SessionInfo | null;
  customer: Customer | null;
  staff: StaffMember | null;
  setSession: (s: SessionInfo | null) => void;
  setCustomer: (c: Customer | null) => void;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSessionState] = useState<SessionInfo | null>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    getSession()
      .then((s) => setSessionState(s))
      .catch(() => setSessionState(null))
      .finally(() => setLoaded(true));
  }, []);

  function setSession(s: SessionInfo | null) {
    setSessionState(s);
  }

  function setCustomer(c: Customer | null) {
    if (!c) {
      setSessionState(null);
      return;
    }
    setSessionState({
      sub: c.customer_id,
      role: "customer",
      kind: "customer",
      username: c.username,
      fullName: c.full_name,
      email: c.email,
      customer: c,
    });
  }

  async function logout() {
    await logoutSession();
    setSessionState(null);
  }

  if (!loaded) return null;

  const customer = session?.customer ?? null;
  const staff = session?.staff ?? null;

  return (
    <AuthContext.Provider
      value={{
        session,
        customer,
        staff,
        setSession,
        setCustomer,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
