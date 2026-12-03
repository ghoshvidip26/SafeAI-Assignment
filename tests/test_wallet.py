import json
import os
import random
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from wallet import IdempotencyConflict, InsufficientFunds, ValidationError, Wallet  # noqa: E402
from server import make_server  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.db")
        self.w = Wallet(self.path)

    def tearDown(self):
        self.dir.cleanup()


class CoreTests(Base):
    def test_transfer_succeeds(self):
        self.w.create_account("a"); self.w.create_account("b")
        self.w.deposit("a", 10_000)
        self.w.transfer("a", "b", 2_500)
        self.assertEqual(self.w.get_balance("a")["balance_paise"], 7_500)
        self.assertEqual(self.w.get_balance("b")["balance_paise"], 2_500)

    def test_transfer_refused_when_it_would_go_below_zero(self):
        self.w.create_account("a"); self.w.create_account("b")
        self.w.deposit("a", 1_000)
        with self.assertRaises(InsufficientFunds):
            self.w.transfer("a", "b", 1_001)
        # nothing moved
        self.assertEqual(self.w.get_balance("a")["balance_paise"], 1_000)
        self.assertEqual(self.w.get_balance("b")["balance_paise"], 0)

    def test_exact_balance_is_allowed(self):
        self.w.create_account("a"); self.w.create_account("b")
        self.w.deposit("a", 500)
        self.w.transfer("a", "b", 500)
        self.assertEqual(self.w.get_balance("a")["balance_paise"], 0)

    def test_bad_amounts_rejected(self):
        self.w.create_account("a"); self.w.create_account("b")
        for bad in (0, -5, 1.5, "10", True, None):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                self.w.deposit("a", bad)
        with self.assertRaises(ValidationError):
            self.w.transfer("a", "a", 1)


class IdempotencyTests(Base):
    def test_repeated_transfer_applies_once(self):
        self.w.create_account("a"); self.w.create_account("b")
        self.w.deposit("a", 1_000)
        r1 = self.w.transfer("a", "b", 400, idempotency_key="k1")
        r2 = self.w.transfer("a", "b", 400, idempotency_key="k1")
        self.assertEqual(r1, r2)
        self.assertEqual(self.w.get_balance("a")["balance_paise"], 600)

    def test_repeated_deposit_applies_once(self):
        self.w.create_account("a")
        self.w.deposit("a", 700, idempotency_key="d1")
        self.w.deposit("a", 700, idempotency_key="d1")
        self.assertEqual(self.w.get_balance("a")["balance_paise"], 700)

    def test_key_reuse_with_different_body_is_rejected(self):
        self.w.create_account("a"); self.w.create_account("b")
        self.w.deposit("a", 1_000)
        self.w.transfer("a", "b", 100, idempotency_key="k")
        with self.assertRaises(IdempotencyConflict):
            self.w.transfer("a", "b", 200, idempotency_key="k")


class ConcurrencyTests(Base):
    def test_concurrent_transfers_conserve_money(self):
        ids = [f"acc{i}" for i in range(5)]
        for i in ids:
            self.w.create_account(i)
            self.w.deposit(i, 1_000)
        total = self.w.total_balance()
        self.assertEqual(total, 5_000)

        def worker(seed):
            rng = random.Random(seed)
            for _ in range(40):
                a, b = rng.sample(ids, 2)
                try:
                    self.w.transfer(a, b, rng.randint(1, 600))
                except InsufficientFunds:
                    pass  # refused transfers are expected under contention

        threads = [threading.Thread(target=worker, args=(s,)) for s in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        self.assertEqual(self.w.total_balance(), total, "money appeared or disappeared")
        for i in ids:
            self.assertGreaterEqual(self.w.get_balance(i)["balance_paise"], 0)

    def test_concurrent_same_key_executes_once(self):
        self.w.create_account("a"); self.w.create_account("b")
        self.w.deposit("a", 10_000)
        threads = [threading.Thread(target=lambda: self.w.transfer("a", "b", 100, idempotency_key="same"))
                   for _ in range(20)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(self.w.get_balance("b")["balance_paise"], 100)


class PersistenceTests(Base):
    def test_data_survives_restart(self):
        self.w.create_account("a")
        self.w.deposit("a", 123)
        reopened = Wallet(self.path)
        self.assertEqual(reopened.get_balance("a")["balance_paise"], 123)


class HttpTests(Base):
    def setUp(self):
        super().setUp()
        self.srv = make_server(self.w, port=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, headers=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_end_to_end(self):
        self.assertEqual(self.call("POST", "/accounts", {"id": "a"})[0], 201)
        self.call("POST", "/accounts", {"id": "b"})
        self.assertEqual(self.call("POST", "/accounts/a/deposits", {"amount_paise": 5000})[0], 200)
        s, _ = self.call("POST", "/transfers", {"from": "a", "to": "b", "amount_paise": 2000},
                         {"Idempotency-Key": "x"})
        self.assertEqual(s, 200)
        s, body = self.call("POST", "/transfers", {"from": "a", "to": "b", "amount_paise": 9999})
        self.assertEqual((s, body["error"]["code"]), (422, "insufficient_funds"))
        self.assertEqual(self.call("GET", "/accounts/a")[1]["balance_paise"], 3000)
        self.assertEqual(self.call("GET", "/accounts/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
