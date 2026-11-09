"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useAuth } from "@/lib/auth-context";
import { LoginForm } from "@/components/login-form";

export default function LoginPage() {
  const { session } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (session) {
      router.push(session.kind === "staff" ? "/staff/queue" : "/");
    }
  }, [session, router]);

  if (session) return null;

  return (
    <main className="flex-1 flex items-center justify-center p-4">
      <LoginForm />
    </main>
  );
}
