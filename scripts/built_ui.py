"""Serves the compiled interface (ui/dist) to this computer alone, for the browser checks."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading

DIST = Path(__file__).resolve().parents[1] / "ui/dist"


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


def serve():
    """(server, url) of the interface; stop it with server.shutdown() and server.server_close()."""
    if not (DIST / "index.html").is_file():
        raise SystemExit("Interface não compilada. Execute npm ci e npm run build na pasta ui.")
    # Plain HTTP on purpose: bound to 127.0.0.1 only, serving the built files of this repository.
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=str(DIST)))  # NOSONAR
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"
