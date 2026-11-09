"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth-context";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export function Nav() {
  const { session, logout } = useAuth();
  const pathname = usePathname();
  const router = useRouter();

  if (!session) return null;

  const links =
    session.kind === "staff"
      ? [
          { href: "/staff/queue", label: "Staff Queue" },
          { href: "/staff/catalog", label: "Agent Catalog" },
          { href: "/staff/auditor", label: "Auditor Check" },
        ]
      : [
          { href: "/", label: "Chat & Notices" },
          { href: "/services", label: "Services" },
        ];

  async function handleLogout() {
    await logout();
    router.push("/login");
  }

  return (
    <nav className="border-b bg-card">
      <div className="mx-auto flex h-14 max-w-6xl items-center justify-between px-4">
        <div className="flex items-center gap-6">
          <Link
            href={session.kind === "staff" ? "/staff/queue" : "/"}
            className="flex items-center gap-2.5"
          >
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src="/icon.svg"
              alt=""
              width={24}
              height={24}
              className="h-6 w-6 rounded-[5px]"
            />
            <span className="font-semibold text-base tracking-tight text-foreground">
              Springfield Savings
            </span>
          </Link>
          {links.map((link) => (
            <Link
              key={link.href}
              href={link.href}
              className={`text-sm transition-colors hover:text-foreground ${
                pathname === link.href
                  ? "text-primary font-medium"
                  : "text-muted-foreground"
              }`}
            >
              {link.label}
            </Link>
          ))}
        </div>
        <div className="flex items-center gap-3">
          <Badge variant="secondary" className="uppercase text-[10px]">
            {session.role}
          </Badge>
          <span className="text-sm text-muted-foreground">
            {session.fullName}
          </span>
          <Button variant="outline" size="sm" onClick={handleLogout}>
            Log out
          </Button>
        </div>
      </div>
    </nav>
  );
}
