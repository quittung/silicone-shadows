"""Authentication, session, and HTML page routes."""

import html

import segno
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from ..hosted import DEVICE_LINK_SECONDS, SESSION_SECONDS, Session
from ..workspace import Workspace

SESSION_COOKIE = "silicone_shadows_session"


def device_label(user_agent: str) -> str:
    """Summarize a User-Agent as "Browser on OS" for the device list."""
    systems = (
        ("Android", "Android"),
        ("iPhone", "iPhone"),
        ("iPad", "iPad"),
        ("Windows", "Windows"),
        ("Macintosh", "macOS"),
        ("CrOS", "ChromeOS"),
        ("Linux", "Linux"),
    )
    browsers = (
        ("Firefox/", "Firefox"),
        ("FxiOS/", "Firefox"),
        ("Edg/", "Edge"),
        ("OPR/", "Opera"),
        ("Chrome/", "Chrome"),
        ("CriOS/", "Chrome"),
        ("Safari/", "Safari"),
    )
    system = next((name for marker, name in systems if marker in user_agent), None)
    browser = next((name for marker, name in browsers if marker in user_agent), None)
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or "Unknown device"


def card_page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        "<link rel=stylesheet href=/static/public.css?v=20260813-1>"
        f"<body class=invite-page><main class=invite-card>{body}</main>",
        status_code,
    )


def register(app: FastAPI, workspace: Workspace, secure_cookies: bool) -> None:
    store = workspace.hosted_store

    def static_page(name: str) -> FileResponse:
        return FileResponse(
            workspace.static_dir / name,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        request.state.user = None
        if not store:
            return await call_next(request)
        path = request.scope["path"]
        if path in {
            "/api/public/rembg",
            "/api/public/archive",
            "/api/public/submit",
            "/api/editor/process",
        } or (path.startswith("/api/editor/items/") and path.endswith("/commit")):
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    limit = (
                        130 * 1024 * 1024
                        if path.endswith("/commit")
                        else 34 * 1024 * 1024
                        if path == "/api/public/submit"
                        else 17 * 1024 * 1024
                    )
                    too_large = int(content_length) > limit
                except ValueError:
                    too_large = True
                if too_large:
                    return JSONResponse({"detail": "image is too large"}, 413)
        session = store.session_for_token(request.cookies.get(SESSION_COOKIE))
        request.state.session = session
        request.state.user = session.user if session else None
        public_compare = request.method == "GET" and (
            path
            in {
                "/compare",
                "/api/comparison/products",
                "/static/nav.css",
                "/static/nav.js",
                "/static/account.js",
                "/static/select.css",
                "/static/compare-share.js",
            }
            or (
                path.startswith("/api/comparison/outlines/")
                and path.endswith(".svg")
            )
        )
        public = (
            path == "/"
            or path == "/api/session"
            or public_compare
            or path
            in {
                "/static/public.css",
                "/static/public.js",
                "/static/metadata.css",
                "/static/metadata.js",
            }
            or path.startswith("/invite/")
            or path.startswith("/api/public/")
        )
        if not request.state.user and not public:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "authentication required"}, 401)
            return RedirectResponse("/", status_code=303)
        response = await call_next(request)
        cookie_changed = any(
            header.startswith(f"{SESSION_COOKIE}=")
            for header in response.headers.getlist("set-cookie")
        )
        if session and session.renewed and not cookie_changed:
            set_session_cookie(response, request.cookies[SESSION_COOKIE])
        return response

    def set_session_cookie(response: Response, token: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=secure_cookies,
            samesite="strict",
        )

    def end_session(request: Request, session_id: int) -> bool:
        """End one of the current user's sessions; return whether it existed.

        Claims and prefetches belong to the account, so they are only released
        once its last device has signed out.
        """
        user = request.state.user
        remaining = store.end_session(user.id, session_id)
        if remaining is None:
            return False
        if remaining == 0:
            workspace.select_prefetch(user.id, [])
            store.release_claims(user, discard=workspace.discard_work)
        return True

    def require_store() -> None:
        if not store:
            raise HTTPException(status_code=404)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        if store:
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = (
                "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
            )
            response.headers["Permissions-Policy"] = (
                "camera=(), microphone=(), geolocation=()"
            )
            if secure_cookies:
                response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.get("/")
    def index() -> FileResponse:
        return static_page("public.html" if store else "index.html")

    @app.get("/editor")
    def editor_page() -> FileResponse:
        return static_page("index.html")

    @app.get("/stats")
    def stats_page() -> FileResponse:
        return static_page("stats.html")

    @app.get("/compare")
    def compare_page() -> FileResponse:
        return static_page("compare.html")

    @app.get("/moderate")
    def moderate_page(request: Request) -> FileResponse:
        user = request.state.user
        if not user or not user.reviewer:
            raise HTTPException(status_code=403, detail="reviewer access required")
        return static_page("moderate.html")

    @app.get("/invite/{token}")
    def invite_page(token: str) -> HTMLResponse:
        require_store()
        invite = store.invite(token)
        if not invite:
            return invalid_link()
        action = f"/invite/{html.escape(token, quote=True)}"
        if invite.existing_user:
            return card_page(
                "Sign in on this device",
                "<h1>Silicone Shadows</h1>"
                f"<p>Sign in on this device as <strong>{html.escape(invite.name)}</strong>?</p>"
                "<p class=invite-terms>Only continue if you created this link yourself. "
                "It works once and expires a few minutes after it was created.</p>"
                f"<form method=post action='{action}'>"
                "<button class=primary>Sign in</button></form>",
            )
        return card_page(
            "Accept invitation",
            "<h1>Silicone Shadows</h1><p>Accept this one-use contributor invitation?</p>"
            "<p class=invite-terms>By accepting, you agree that any work you submit "
            "will be dedicated under <a href='https://creativecommons.org/publicdomain/zero/1.0/' "
            "rel=noreferrer>CC0 1.0 Universal</a>, to the extent you hold copyright, "
            "related rights, or database rights in it. Only submit material you have "
            "the right to contribute.</p>"
            f"<form method=post action='{action}'>"
            "<button class=primary>Accept invitation</button></form>",
        )

    def invalid_link() -> HTMLResponse:
        return card_page(
            "Invalid link",
            "<h1>This link is invalid, expired, or already used.</h1>"
            "<p>Ask for a new one, or create a new device link from a device "
            "that is already signed in.</p>",
            400,
        )

    @app.post("/invite/{token}")
    def redeem_invite(token: str, request: Request):
        require_store()
        redeemed = store.redeem_invite(
            token, device_label(request.headers.get("user-agent", ""))
        )
        if not redeemed:
            return invalid_link()
        previous: Session | None = request.state.session
        if previous:
            store.end_session(previous.user.id, previous.id)
        session_token, _ = redeemed
        response = RedirectResponse("/", status_code=303)
        set_session_cookie(response, session_token)
        return response

    @app.get("/api/session")
    def session_info(request: Request) -> dict:
        user = request.state.user
        return {
            "hosted": bool(store),
            "user": ({"name": user.name, "reviewer": user.reviewer} if user else None),
        }

    @app.post("/api/device-links")
    def create_device_link(request: Request) -> dict:
        require_store()
        token = store.create_device_link(request.state.user.id)
        url = f"{str(request.base_url).rstrip('/')}/invite/{token}"
        return {
            "url": url,
            "expires_in": DEVICE_LINK_SECONDS,
            "qr": segno.make(url, error="m").svg_data_uri(
                scale=5, border=2, dark="#111418", light="#ffffff"
            ),
        }

    @app.get("/api/sessions")
    def list_sessions(request: Request) -> dict:
        require_store()
        current = request.state.session.id
        return {
            "sessions": [
                {
                    "id": row["id"],
                    "label": row["label"] or "Unknown device",
                    "created_at": row["created_at"] or None,
                    "last_seen_at": row["last_seen_at"] or None,
                    "current": row["id"] == current,
                }
                for row in store.user_sessions(request.state.user.id)
            ]
        }

    @app.delete("/api/sessions/{session_id}")
    def revoke_session(session_id: int, request: Request) -> Response:
        require_store()
        if not end_session(request, session_id):
            raise HTTPException(status_code=404, detail="session not found")
        response = Response(status_code=204)
        if session_id == request.state.session.id:
            response.delete_cookie(SESSION_COOKIE)
        return response

    @app.post("/api/logout")
    def logout(request: Request) -> Response:
        if store and request.state.session:
            end_session(request, request.state.session.id)
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE)
        return response
