"""Wallet core: accounts hold an integer balance in paise; money moves between them.

All money logic lives here so it can be tested without HTTP. Every mutating
operation runs in one SQLite transaction opened with BEGIN IMMEDIATE, which takes
the database write lock up front. That serialises writers, so a balance check and
the update that follows can never interleave with another transfer.
"""
import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id      TEXT PRIMARY KEY,
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0)  -- last line of defence
);
CREATE TABLE IF NOT EXISTS ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('deposit', 'transfer')),
    from_id    TEXT REFERENCES accounts(id),
    to_id      TEXT NOT NULL REFERENCES accounts(id),
    amount     INTEGER NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS idempotency (
    key         TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,   -- hash of the request, to catch key reuse with a different body
    response    TEXT NOT NULL
);
"""


class WalletError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class ValidationError(WalletError):
    status, code = 400, "validation_error"


class NotFound(WalletError):
    status, code = 404, "not_found"


class InsufficientFunds(WalletError):
    status, code = 422, "insufficient_funds"


class IdempotencyConflict(WalletError):
    status, code = 409, "idempotency_key_reused"


def _amount(value):
    # bool is a subclass of int in Python; reject it explicitly. No floats: money is integer paise.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError("amount_paise must be a positive integer")
    return value


class Wallet:
    def __init__(self, path="wallet.db"):
        self.path = path
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")  # persists in the file; readers don't block the writer
            c.executescript(SCHEMA)

    def _conn(self):
        # One short-lived connection per operation: safe across threads, no shared state.
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    @contextmanager
    def _tx(self):
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    # -- idempotency: look up inside the same transaction as the work, so two
    # concurrent requests with one key cannot both execute.
    @staticmethod
    def _replay(c, key, fingerprint):
        if key is None:
            return None
        row = c.execute("SELECT fingerprint, response FROM idempotency WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise IdempotencyConflict("Idempotency-Key was already used with a different request")
        return json.loads(row["response"])

    @staticmethod
    def _remember(c, key, fingerprint, response):
        if key is not None:
            c.execute("INSERT INTO idempotency(key, fingerprint, response) VALUES (?,?,?)",
                      (key, fingerprint, json.dumps(response)))

    @staticmethod
    def _fp(*parts):
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    # -- operations
    def create_account(self, account_id=None):
        account_id = account_id or uuid.uuid4().hex
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValidationError("id must be a non-empty string")
        with self._tx() as c:
            if c.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone():
                raise WalletError(f"account {account_id!r} already exists")
            c.execute("INSERT INTO accounts(id) VALUES (?)", (account_id,))
        return {"id": account_id, "balance_paise": 0}

    def get_balance(self, account_id):
        with self._conn() as c:
            row = c.execute("SELECT id, balance FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise NotFound(f"account {account_id!r} not found")
        return {"id": row["id"], "balance_paise": row["balance"]}

    def deposit(self, account_id, amount_paise, idempotency_key=None):
        amount = _amount(amount_paise)
        fp = self._fp("deposit", account_id, amount)
        with self._tx() as c:
            if (prior := self._replay(c, idempotency_key, fp)) is not None:
                return prior
            cur = c.execute("UPDATE accounts SET balance = balance + ? WHERE id=?", (amount, account_id))
            if cur.rowcount == 0:
                raise NotFound(f"account {account_id!r} not found")
            c.execute("INSERT INTO ledger(kind, to_id, amount) VALUES ('deposit', ?, ?)", (account_id, amount))
            bal = c.execute("SELECT balance FROM accounts WHERE id=?", (account_id,)).fetchone()["balance"]
            result = {"id": account_id, "balance_paise": bal}
            self._remember(c, idempotency_key, fp, result)
            return result

    def transfer(self, from_id, to_id, amount_paise, idempotency_key=None):
        amount = _amount(amount_paise)
        if from_id == to_id:
            raise ValidationError("cannot transfer to the same account")
        fp = self._fp("transfer", from_id, to_id, amount)
        with self._tx() as c:
            if (prior := self._replay(c, idempotency_key, fp)) is not None:
                return prior
            bal = {}
            for aid in (from_id, to_id):
                row = c.execute("SELECT balance FROM accounts WHERE id=?", (aid,)).fetchone()
                if row is None:
                    raise NotFound(f"account {aid!r} not found")
                bal[aid] = row["balance"]
            if bal[from_id] < amount:
                raise InsufficientFunds(
                    f"balance {bal[from_id]} paise is less than transfer of {amount} paise")
            c.execute("UPDATE accounts SET balance = balance - ? WHERE id=?", (amount, from_id))
            c.execute("UPDATE accounts SET balance = balance + ? WHERE id=?", (amount, to_id))
            c.execute("INSERT INTO ledger(kind, from_id, to_id, amount) VALUES ('transfer', ?, ?, ?)",
                      (from_id, to_id, amount))
            result = {"from": {"id": from_id, "balance_paise": bal[from_id] - amount},
                      "to": {"id": to_id, "balance_paise": bal[to_id] + amount},
                      "amount_paise": amount}
            self._remember(c, idempotency_key, fp, result)
            return result

    def list_accounts(self):
        with self._conn() as c:
            rows = c.execute("SELECT id, balance FROM accounts ORDER BY id").fetchall()
        return [{"id": r["id"], "balance_paise": r["balance"]} for r in rows]

    def recent_ledger(self, limit=20):
        with self._conn() as c:
            rows = c.execute("SELECT kind, from_id, to_id, amount, created_at FROM ledger "
                             "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"kind": r["kind"], "from": r["from_id"], "to": r["to_id"],
                 "amount_paise": r["amount"], "at": r["created_at"]} for r in rows]

    def total_balance(self):
        with self._conn() as c:
            return c.execute("SELECT COALESCE(SUM(balance), 0) AS t FROM accounts").fetchone()["t"]
