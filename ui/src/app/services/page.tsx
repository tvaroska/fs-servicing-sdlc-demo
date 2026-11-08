"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useAuth } from "@/lib/auth-context";
import { ServicePicker } from "@/components/service-picker";

export default function ServicesPage() {
  const { customer } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!customer) router.push("/login");
  }, [customer, router]);

  if (!customer) return null;

  return (
    <main className="flex-1 max-w-3xl mx-auto w-full p-6">
      <ServicePicker />
    </main>
  );
}
