"""Serve only the two CT6 interactive guides on this computer."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
EXPLORER = "CT6-Pipeline-Explorer.html"
PROCESS_MAP = "CT6-Process-Map.html"


def make_server(port=0):
    # Snapshot the two public guides. No request path is ever used on disk.
    pages = {"/" + name: (DOCS / name).read_bytes() for name in (EXPLORER, PROCESS_MAP)}
    pages["/"] = pages["/" + EXPLORER]

    class GuideHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            page = pages.get(self.path.partition("?")[0])
            if page is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(page)

        do_HEAD = do_GET

    return ThreadingHTTPServer(("127.0.0.1", port), GuideHandler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="local port (default: any free port)")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("choose a port between 0 and 65535")
    try:
        server = make_server(args.port)
    except OSError as error:
        parser.error(str(error))
    with server:
        base = f"http://127.0.0.1:{server.server_port}"
        print(f"Pipeline explorer  {base}/{EXPLORER}")
        print(f"Process map        {base}/{PROCESS_MAP}")
        print("Press Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
