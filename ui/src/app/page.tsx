"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useAuth } from "@/lib/auth-context";
import { ChatPanel } from "@/components/chat-panel";

export default function Home() {
  const { customer } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!customer) router.push("/login");
  }, [customer, router]);

  if (!customer) return null;

  return (
    <main className="flex-1 flex flex-col max-w-3xl mx-auto w-full">
      <ChatPanel />
    </main>
  );
}
