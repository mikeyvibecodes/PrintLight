#!/usr/bin/env python3
"""Serve the static site with the right MIME types and security headers.

The site has no backend: PDFs are converted in the visitor's browser.
This server only hands out files, and the Content-Security-Policy below
forbids the page from sending data to any other origin.

    python3 serve.py            # http://localhost:8000
    PORT=9000 HOST=0.0.0.0 python3 serve.py
"""
import functools
import http.server
import os
import pathlib

SITE = pathlib.Path(__file__).resolve().parent / "site"

HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
        "worker-src 'self' blob:; connect-src 'self'; img-src 'self' blob: data:; "
        "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "text/javascript", ".js": "text/javascript", ".wasm": "application/wasm",
        ".whl": "application/zip", ".zip": "application/zip", ".py": "text/plain; charset=utf-8",
        ".json": "application/json", ".svg": "image/svg+xml",
        ".webmanifest": "application/manifest+json",
    }

    def end_headers(self):
        for key, value in HEADERS.items():
            self.send_header(key, value)
        if "/vendor/" in self.path:
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, fmt, *args):   # keep logs short: method, path, status
        if os.environ.get("QUIET") != "1":
            super().log_message(fmt, *args)


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    handler = functools.partial(Handler, directory=str(SITE))
    with http.server.ThreadingHTTPServer((host, port), handler) as server:
        print(f"Serving {SITE} on http://{host}:{port}")
        server.serve_forever()


if __name__ == "__main__":
    main()
