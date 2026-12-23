#!/usr/bin/env python3
"""Serve the TimeShare website with CORS headers.

The site is served from GitHub Pages at luckysourdough.com, where the
status page fetches status.json cross-origin from this host's Funnel
URL. Python's stock http.server sends no CORS headers, so those fetches
would be blocked. This wrapper adds `Access-Control-Allow-Origin: *` to
every response and serves the site checkout on port 8198.

Run by the com.anlanglu.local-ai-site launchd job (see launchd/ in this
repo). Intentionally serves only the public site directory and requires
no secrets.
"""

import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

SITE_DIR = "/Users/anlanglu/repos/timeshare-website"
PORT = 8198


class CORSRequestHandler(SimpleHTTPRequestHandler):
    """Static file handler that allows any origin to read the files."""

    def end_headers(self):
        # Static snapshots; short-lived so browsers re-check often.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self):  # noqa: N802 (simple preflight support)
        self.send_response(204)
        self.end_headers()


def main():
    handler = functools.partial(CORSRequestHandler, directory=SITE_DIR)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    print(f"Serving {SITE_DIR} on 127.0.0.1:{PORT} with CORS enabled")
    server.serve_forever()


if __name__ == "__main__":
    main()
