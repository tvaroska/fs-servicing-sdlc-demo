import { cookies } from "next/headers";
import { NextResponse } from "next/server";
import {
  getChannelBackendUrl,
  HEADER_IDENTITY,
  IDENTITY_COOKIE,
  signIdentityToken,
  verifySessionCookieToken,
} from "@/lib/server-auth";

async function proxyStaffRequest(
  request: Request,
  context: { params: Promise<{ path: string[] }> }
) {
  const cookieStore = await cookies();
  const rawCookie = cookieStore.get(IDENTITY_COOKIE)?.value;
  const verified = await verifySessionCookieToken(rawCookie);
  if (!verified) {
    return NextResponse.json({ error: "Not authenticated" }, { status: 401 });
  }
  if (verified.principal.kind !== "staff") {
    return NextResponse.json(
      { error: "Staff role required" },
      { status: 403 }
    );
  }

  const { path } = await context.params;
  const reqUrl = new URL(request.url);
  // Route through channel's internal proxies so UI stays strictly in the front zone
  let targetUrl: string;
  if (path[0] === "records") {
    const recSubpath = path.slice(1).join("/");
    targetUrl = `${getChannelBackendUrl()}/proxy/records/${recSubpath}${reqUrl.search}`;
  } else {
    const subpath = path.join("/");
    targetUrl = `${getChannelBackendUrl()}/proxy/control-plane/${subpath}${reqUrl.search}`;
  }

  const freshToken = await signIdentityToken(
    verified.principal.sub,
    verified.principal.role,
    120,
    verified.sid
  );

  const headers: Record<string, string> = {
    [HEADER_IDENTITY]: freshToken,
  };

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
  return proxyStaffRequest(request, context);
}

export async function POST(
  request: Request,
  context: { params: Promise<{ path: string[] }> }
) {
  return proxyStaffRequest(request, context);
}
