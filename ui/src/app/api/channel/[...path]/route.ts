import { cookies } from "next/headers";
import { NextResponse } from "next/server";
import {
  AGENT_IDENTITY_AUDIENCE,
  getChannelBackendUrl,
  HEADER_AGENT_IDENTITY,
  HEADER_IDENTITY,
  IDENTITY_COOKIE,
  signIdentityToken,
  verifySessionCookieToken,
} from "@/lib/server-auth";

async function proxyChannelRequest(
  request: Request,
  context: { params: Promise<{ path: string[] }> }
) {
  const cookieStore = await cookies();
  const rawCookie = cookieStore.get(IDENTITY_COOKIE)?.value;
  const verified = await verifySessionCookieToken(rawCookie);
  if (!verified) {
    return NextResponse.json({ error: "Not authenticated" }, { status: 401 });
  }

  const { path } = await context.params;
  const subpath = path.join("/");
  const reqUrl = new URL(request.url);
  const targetUrl = `${getChannelBackendUrl()}/${subpath}${reqUrl.search}`;

  // Mint a fresh short-lived JWS identity token per upstream request plus an
  // audience-bound agent token so downstream agents never hold a consent-valid token.
  const freshToken = await signIdentityToken(
    verified.principal.sub,
    verified.principal.role,
    120,
    verified.sid
  );

  const headers: Record<string, string> = {
    [HEADER_IDENTITY]: freshToken,
  };
  if (verified.principal.role === "customer") {
    headers[HEADER_AGENT_IDENTITY] = await signIdentityToken(
      verified.principal.sub,
      verified.principal.role,
      120,
      verified.sid,
      AGENT_IDENTITY_AUDIENCE
    );
  }

  let bodyText: string | undefined;
  if (request.method !== "GET" && request.method !== "HEAD") {
    bodyText = await request.text();
    headers["Content-Type"] =
      request.headers.get("Content-Type") || "application/json";
  }

  const upstream = await fetch(targetUrl, {
    method: request.method,
    headers,
    body: bodyText,
    cache: "no-store",
  });

  const text = await upstream.text();
  return new NextResponse(text, {
    status: upstream.status,
    headers: {
      "Content-Type":
        upstream.headers.get("Content-Type") || "application/json",
    },
  });
}

export async function GET(
  request: Request,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyChannelRequest(request, context);
}

export async function POST(
  request: Request,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyChannelRequest(request, context);
}
