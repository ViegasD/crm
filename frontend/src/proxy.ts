import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

const PROTECTED = ["/inbox", "/contacts", "/leads", "/agenda", "/campaigns", "/flows", "/settings", "/reports", "/reputacao", "/mentions", "/supervisor"];
const PUBLIC = ["/login", "/register"];

export async function proxy(request: NextRequest) {
  const { pathname } = request.nextUrl;
  if (pathname.startsWith("/avaliar/")) {
    const response = NextResponse.next();
    response.headers.set("Content-Security-Policy", "frame-ancestors 'none'");
    response.headers.set("Referrer-Policy", "no-referrer");
    response.headers.set("Cache-Control", "no-store");
    return response;
  }
  if (pathname.startsWith("/webchat/")) {
    if (pathname.endsWith("/join")) {
      const response = NextResponse.next();
      response.headers.set("Content-Security-Policy", "frame-ancestors 'none'");
      response.headers.set("Referrer-Policy", "no-referrer");
      response.headers.set("Cache-Control", "no-store");
      return response;
    }
    const id = pathname.split("/")[2];
    let allowed: string[] = [];
    if (/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(id)) {
      try {
        const base = process.env.API_INTERNAL_URL ?? process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";
        const result = await fetch(`${base}/api/v1/public/webchat/sites/${id}`, { cache: "no-store", signal: AbortSignal.timeout(2500) });
        if (result.ok) {
          const { allowed_origins } = await result.json();
          allowed = allowed_origins.filter((origin: unknown) =>
            typeof origin === "string" && /^https?:\/\/(?:[a-z0-9.-]+|\[::1\])(?::[0-9]+)?$/i.test(origin));
        }
      } catch { /* Keep framing disabled while configuration is unavailable. */ }
    }
    const response = NextResponse.next();
    response.headers.set("Content-Security-Policy", `frame-ancestors 'self' ${allowed.join(" ")}`);
    response.headers.set("Referrer-Policy", "no-referrer");
    response.headers.set("Cache-Control", "no-store");
    return response;
  }

  const isProtected = PROTECTED.some((p) => pathname.startsWith(p));
  const isPublic = PUBLIC.some((p) => pathname.startsWith(p));

  // Zustand persists to localStorage — not accessible in middleware.
  // Use a cookie set at login time for SSR route protection.
  const token = request.cookies.get("access_token")?.value;

  if (isProtected && !token) {
    const url = request.nextUrl.clone();
    url.pathname = "/login";
    return NextResponse.redirect(url);
  }

  if (isPublic && token) {
    const url = request.nextUrl.clone();
    url.pathname = "/inbox";
    return NextResponse.redirect(url);
  }

  return NextResponse.next();
}

export const config = {
  matcher: [
    "/inbox/:path*",
    "/contacts/:path*",
    "/leads/:path*",
    "/agenda/:path*",
    "/campaigns/:path*",
    "/flows/:path*",
    "/settings/:path*",
    "/reports/:path*",
    "/reputacao/:path*",
    "/mentions/:path*",
    "/supervisor/:path*",
    "/webchat/:path*",
    "/avaliar/:path*",
    "/login",
    "/register",
  ],
};
