"""ClickHouse's own engine (chdb) behind the HTTP interface, so the real driver can be tested without a server.

Only for development: `pip install chdb clickhouse-connect` (Linux, macOS). CI runs the same tests against a real
ClickHouse server. Not supported here: readonly, KILL QUERY, several queries at once.
"""

from __future__ import annotations

import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlparse

IGNORED = {"query", "buffer_size", "database", "query_id", "readonly", "log_comment", "compress", "enable_http_compression",
           "client_protocol_version", "session_id", "wait_end_of_query", "role", "decompress",
           "cancel_http_readonly_queries_on_client_close", "send_progress_in_http_headers",
           "http_headers_progress_interval_ms"}


def start():
    """Returns (dsn, stop)."""
    from chdb import session

    db, lock = session.Session(), threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self._answer(b"")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._answer(gzip.decompress(body) if self.headers.get("Content-Encoding") == "gzip" else body)

        def _answer(self, body):
            params = dict(parse_qsl(urlparse(self.path).query))
            sql = (params.get("query", "") + "\n" + body.decode()).strip()
            status, headers = 200, {}
            with lock:
                try:
                    db.query("USE " + (params.get("database") or "default"))
                    names = [k for k in params if k not in IGNORED and not k.startswith("param_")]
                    for key in names:
                        db.query(f"SET {key} = '{params[key]}'")
                    try:
                        result = db.query(sql, "TabSeparated")
                        data = result.bytes()
                        headers["X-ClickHouse-Summary"] = json.dumps({"read_rows": str(result.storage_rows_read()),
                                                                      "read_bytes": str(result.storage_bytes_read()),
                                                                      "result_rows": str(result.rows_read())})
                    finally:
                        for key in names:
                            db.query(f"SET {key} = DEFAULT")
                except Exception as exc:
                    status, data = 500, str(exc).encode()
                    headers["X-ClickHouse-Exception-Code"] = "1"
            self.send_response(status)
            for key, value in {**headers, "Content-Length": str(len(data)), "X-ClickHouse-Timezone": "UTC"}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def stop():
        server.shutdown()
        db.close()

    return f"clickhouse://default@127.0.0.1:{server.server_port}/default", stop
