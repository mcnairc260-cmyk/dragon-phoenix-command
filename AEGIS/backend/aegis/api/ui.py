"""Serve the built command center.

The pages are static files. For each page AEGIS lists the exact inline scripts in the security
policy of the page (by their hash), so a script that somebody injects does not run.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.staticfiles import StaticFiles

_INLINE = re.compile(r"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)


def page_policy(html: str) -> str:
    hashes = sorted(
        {
            "'sha256-"
            + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()
            + "'"
            for text in _INLINE.findall(html)
            if text
        }
    )
    return "; ".join(
        (
            "default-src 'none'",
            " ".join(["script-src 'self'", *hashes]),
            # Style attributes only position elements. They cannot run code or load anything.
            "style-src 'self'; style-src-attr 'unsafe-inline'",
            "img-src 'self' data:",
            "font-src 'self'",
            "connect-src 'self'",
            "manifest-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        )
    )


def add_ui(app: FastAPI, folder: Path) -> None:
    root = folder.resolve()
    pages: dict[str, tuple[str, str]] = {}
    for file in root.rglob("*.html"):
        html = file.read_text(encoding="utf-8")
        name = file.relative_to(root).with_suffix("").as_posix()
        name = "" if name == "index" else name.removesuffix("/index")
        pages[name] = (html, page_policy(html))
    if "" not in pages:
        raise RuntimeError(f"{folder} does not hold the built command center")

    app.mount("/_next", StaticFiles(directory=root / "_next"), name="assets")

    def page(name: str, status: int = 200) -> Response:
        html, policy = pages[name]
        return HTMLResponse(html, status, headers={"Content-Security-Policy": policy})

    @app.get("/{path:path}", include_in_schema=False)
    def show(path: str, request: Request) -> Response:
        name = path.strip("/")
        if name.startswith(("api/", "agent/", "mcp")):
            return JSONResponse(
                {"error": {"code": "NOT_FOUND", "message": "This address does not exist."}}, 404
            )
        if name in pages and name != "404":
            return page(name)
        file = (root / name).resolve()
        if name and file.is_relative_to(root) and file.is_file() and file.suffix != ".html":
            return FileResponse(file)
        return page("404", 404) if "404" in pages else page("", 404)
