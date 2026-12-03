"""Thin JSON-over-HTTP layer on top of wallet.Wallet. Standard library only.

    POST /accounts                      {"id": "optional"}            -> 201
    GET  /accounts, GET /ledger       (used by the UI at GET /)
    GET  /accounts/{id}                                               -> 200 balance
    POST /accounts/{id}/deposits        {"amount_paise": 10000}       -> 200
    POST /transfers                     {"from","to","amount_paise"}  -> 200
Deposits and transfers accept an `Idempotency-Key` header.
"""
import json
import os
import re
import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from wallet import Wallet, WalletError, ValidationError

INDEX = Path(__file__).parent / "index.html"


def make_handler(wallet):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")  # lets Live Server (:5500) call the API
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):  # CORS preflight
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Idempotency-Key")
            self.end_headers()

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n == 0:
                return {}
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                raise ValidationError("body must be valid JSON")
            if not isinstance(body, dict):
                raise ValidationError("body must be a JSON object")
            return body

        def _route(self, method):
            path = self.path.split("?")[0].rstrip("/")
            key = self.headers.get("Idempotency-Key")
            if method == "POST" and path == "/accounts":
                return 201, wallet.create_account(self._body().get("id"))
            if method == "POST" and path == "/transfers":
                b = self._body()
                return 200, wallet.transfer(b.get("from"), b.get("to"), b.get("amount_paise"), key)
            if method == "GET" and path == "/accounts":
                return 200, {"accounts": wallet.list_accounts()}
            if method == "GET" and path == "/ledger":
                return 200, {"entries": wallet.recent_ledger()}
            m = re.fullmatch(r"/accounts/([^/]+)", path)
            if method == "GET" and m:
                return 200, wallet.get_balance(m[1])
            m = re.fullmatch(r"/accounts/([^/]+)/deposits", path)
            if method == "POST" and m:
                return 200, wallet.deposit(m[1], self._body().get("amount_paise"), key)
            return 404, {"error": {"code": "not_found", "message": "no such route"}}

        def _handle(self, method):
            try:
                status, body = self._route(method)
            except WalletError as e:
                status, body = e.status, {"error": {"code": e.code, "message": e.message}}
            except Exception:  # never leak internals
                status, body = 500, {"error": {"code": "internal", "message": "internal error"}}
            self._send(status, body)

        def do_GET(self):
            if self.path.split("?")[0] in ("/", "/index.html"):
                data = INDEX.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def log_message(self, *a):
            pass

    return Handler


def make_server(wallet, host="127.0.0.1", port=8000):
    return ThreadingHTTPServer((host, port), make_handler(wallet))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    srv = make_server(Wallet(os.environ.get("WALLET_DB", "wallet.db")), port=port)
    print(f"wallet listening on http://127.0.0.1:{port}", file=sys.stderr)
    srv.serve_forever()
