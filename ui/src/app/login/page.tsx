"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useAuth } from "@/lib/auth-context";
import { LoginForm } from "@/components/login-form";

export default function LoginPage() {
  const { customer } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (customer) router.push("/");
  }, [customer, router]);

  if (customer) return null;

  return (
    <main className="flex-1 flex items-center justify-center p-4">
      <LoginForm />
    </main>
  );
}
