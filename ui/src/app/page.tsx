"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useAuth } from "@/lib/auth-context";
import { ChatPanel } from "@/components/chat-panel";

export default function Home() {
  const { session, customer } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!session) {
      router.push("/login");
    } else if (session.kind === "staff") {
      router.push("/staff/queue");
    }
  }, [session, router]);

  if (!customer) return null;

  return (
    <main className="flex-1 flex flex-col max-w-6xl mx-auto w-full">
      <ChatPanel />
    </main>
  );
}
