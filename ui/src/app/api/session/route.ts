import { cookies } from "next/headers";
import { NextResponse } from "next/server";
import {
  authenticateCredentials,
  IDENTITY_COOKIE,
  signIdentityToken,
  verifySessionCookieToken,
} from "@/lib/server-auth";

export async function GET() {
  const cookieStore = await cookies();
  const token = cookieStore.get(IDENTITY_COOKIE)?.value;
  const verified = await verifySessionCookieToken(token);
  if (!verified) {
    return NextResponse.json({ authenticated: false, session: null });
  }
  return NextResponse.json({
    authenticated: true,
    session: verified.principal,
  });
}

export async function POST(request: Request) {
  let body: { username?: string; password?: string };
  try {
    body = await request.json();
  } catch {
    return NextResponse.json(
      { error: "Invalid request payload" },
      { status: 400 }
    );
  }

  const username = body.username?.trim() ?? "";
  const password = body.password ?? "";
  if (!username || !password) {
    return NextResponse.json(
      { error: "Username and password required" },
      { status: 400 }
    );
  }

  const principal = await authenticateCredentials(username, password);
  if (!principal) {
    return NextResponse.json(
      { error: "Invalid username or password" },
      { status: 401 }
    );
  }

  const token = await signIdentityToken(principal.sub, principal.role, 900);
  const response = NextResponse.json({
    authenticated: true,
    session: principal,
    ...(principal.customer ? principal.customer : {}),
  });

  response.cookies.set(IDENTITY_COOKIE, token, {
    httpOnly: true,
    sameSite: "lax",
    path: "/",
    maxAge: 900,
  });

  return response;
}

export async function DELETE() {
  const response = NextResponse.json({ authenticated: false, session: null });
  response.cookies.set(IDENTITY_COOKIE, "", {
    httpOnly: true,
    sameSite: "lax",
    path: "/",
    maxAge: 0,
  });
  return response;
}
