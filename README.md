# Wallet API

Small wallet service: accounts hold a balance in **paise** (integers, never floats); money moves between them. Python 3 standard library only, SQLite storage — nothing to install.

## Run

```sh
python3 server.py            # http://127.0.0.1:8000, data in ./wallet.db (survives restarts)
python3 -m unittest -v       # run the tests
```
`PORT` and `WALLET_DB` env vars override the port and db path.

## API

| | |
|---|---|
| `POST /accounts` `{"id": "optional"}` | create account (id generated if omitted) → 201 |
| `POST /accounts/{id}/deposits` `{"amount_paise": 10000}` | deposit |
| `POST /transfers` `{"from": "a", "to": "b", "amount_paise": 2500}` | transfer; refused with **422 `insufficient_funds`** if it would go below zero |
| `GET /accounts/{id}` | `{"id", "balance_paise"}` |

Deposits and transfers accept an `Idempotency-Key` header: a retry with the same key returns the original result and applies once. Reusing a key with a different body → 409.

```sh
curl -XPOST localhost:8000/accounts -d '{"id":"alice"}'
curl -XPOST localhost:8000/accounts -d '{"id":"bob"}'
curl -XPOST localhost:8000/accounts/alice/deposits -d '{"amount_paise":10000}'
curl -XPOST localhost:8000/transfers -H 'Idempotency-Key: t-1' -d '{"from":"alice","to":"bob","amount_paise":2500}'
curl localhost:8000/accounts/bob
```

## How it works

- `wallet.py` – all the money logic. Each operation is one SQLite transaction started with `BEGIN IMMEDIATE`, so the balance check and the debit/credit can't interleave with another writer. A `CHECK (balance >= 0)` constraint backs this up at the DB level.
- Idempotency keys are checked and stored **inside the same transaction** as the transfer, so two simultaneous requests with one key can't both run.
- Every deposit/transfer also writes an append-only `ledger` row.
- `server.py` – thin HTTP layer, no business logic.
- `tests/` – successful transfer, refused transfer, validation, idempotency (sequential and concurrent), 16 threads of random transfers asserting total money is conserved, restart persistence, and an HTTP end-to-end test.

## What I'd change

Only *successful* requests are stored under an idempotency key, so a retried refused transfer is re-evaluated (and might succeed if funds arrived meanwhile). I'd store refusals too, add key expiry, and move to Postgres with row locks (`SELECT … FOR UPDATE` in a consistent account order) — SQLite's single global write lock is correct but caps write throughput.

## Where I stopped

Everything in the core and all three stretches is done. No auth, no pagination, no transaction-history endpoint (the ledger table is there, just not exposed).
