import { NextResponse, type NextRequest } from "next/server"

const BACKEND_URL = process.env.BACKEND_URL || "http://localhost:8000"
const LOGIN_PATH = "/authentication?tab=Login"
const DASHBOARD_PATH = "/dashboard"

// Handles auth redirects on the server before any page renders:
// - Protected routes: redirect to login if session is missing or invalid
// - Auth routes (/authentication): redirect immediately to /dashboard if session is already valid
export async function proxy(request: NextRequest) {
    const { pathname } = request.nextUrl
    const isAuthRoute = pathname === "/" || pathname.startsWith("/authentication")    
    const sessionId = request.cookies.get("session_id")?.value

    if (!sessionId) {
        if (isAuthRoute) {
            return NextResponse.next()
        }
        return NextResponse.redirect(new URL(LOGIN_PATH, request.url))
    }

    try {
        const res = await fetch(`${BACKEND_URL}/auth/me`, {
            headers: { cookie: `session_id=${sessionId}` },
            cache: "no-store",
            signal: AbortSignal.timeout(5000),
        })

        if (isAuthRoute) {
            if (res.ok) {
                return NextResponse.redirect(new URL(DASHBOARD_PATH, request.url))
            }
            if (res.status === 401) {
                const response = NextResponse.next()
                response.cookies.delete("session_id")
                return response
            }
            return NextResponse.next()
        }

        if (res.status === 401) {
            const response = NextResponse.redirect(new URL(LOGIN_PATH, request.url))
            response.cookies.delete("session_id")
            return response
        }
    } catch {
        // Backend down: let the page load anyways
    }

    return NextResponse.next()
}

// Protected pages and auth page
export const config = {
    matcher: [
        "/",
        "/authentication",
        "/authentication/:path*",
        "/dashboard/:path*",
        "/patient/:path*",
        "/scan/:path*",
        "/history/:path*",
        "/graph/:path*",
        "/about/:path*",
    ],
}
