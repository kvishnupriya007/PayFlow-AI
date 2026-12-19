"""The public files a long-lived site needs: landing page, sitemap, robots, llms.txt and the rest."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response

from .config import BASE_DIR, settings

STATIC = BASE_DIR / "static"
REPO = "https://github.com/kvishnupriya007/PayFlow-AI"
PAGES = ("/", "/privacy", "/signup", "/login", "/forgot")


def add_site_files(app: FastAPI) -> None:
    def base(request: Request) -> str:
        return settings.client_link_base() or str(request.base_url).rstrip("/")

    def page(name: str, request: Request) -> HTMLResponse:
        return HTMLResponse((STATIC / name).read_text(encoding="utf-8").replace("{{BASE}}", base(request)))

    @app.get("/")
    def landing(request: Request):
        return page("landing.html", request)

    @app.get("/privacy")
    def privacy(request: Request):
        return page("privacy.html", request)

    @app.get("/robots.txt")
    def robots(request: Request):
        return PlainTextResponse(
            "User-agent: *\nAllow: /\nDisallow: /app\nDisallow: /api/\nDisallow: /pay/\nDisallow: /mcp\nDisallow: /auth/\n\n" f"Sitemap: {base(request)}/sitemap.xml\n"
        )

    @app.get("/sitemap.xml")
    def sitemap(request: Request):
        urls = "".join(f"<url><loc>{base(request)}{p}</loc></url>" for p in PAGES)
        return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>', media_type="application/xml")

    @app.get("/llms.txt")
    def llms(request: Request):
        return PlainTextResponse((STATIC / "llms.txt").read_text(encoding="utf-8").replace("{{BASE}}", base(request)))

    @app.get("/site.webmanifest")
    def manifest():
        return JSONResponse({
            "name": "PayFlow AI", "short_name": "PayFlow", "description": "Invoice reminders that learn each client",
            "start_url": "/app", "scope": "/", "display": "standalone", "background_color": "#f7fcfa", "theme_color": "#43ba82",
            "icons": [{"src": f"/static/img/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any maskable"} for n in (192, 512)],
        }, media_type="application/manifest+json")

    @app.get("/favicon.ico")
    def favicon():
        return FileResponse(STATIC / "img" / "icon-192.png", media_type="image/png")

    @app.get("/.well-known/security.txt")
    def security(request: Request):
        return PlainTextResponse(
            f"Contact: {REPO}/security/advisories/new\nExpires: {(date.today() + timedelta(days=180)).isoformat()}T00:00:00Z\n"
            f"Policy: {REPO}/blob/main/SECURITY.md\nPreferred-Languages: en\nCanonical: {base(request)}/.well-known/security.txt\n"
        )
