# Cinema Seat Booking (Distributed Systems final project, topic 3)

Three independent FastAPI services on different ports, each with its own in-memory state.
Mechanisms: **lease lock** and **duplicate protection**.
Mandatory demonstration: **two clients select one seat; only one receives the confirmation** (test T3).

## 1. Architecture and service diagram

```mermaid
flowchart LR
    C1[Client A] -->|HTTP JSON| B
    C2[Client B] -->|HTTP JSON| B
    B[Booking :8001<br/>seats, bookings, idempotency keys]
    B -->|POST /locks, validate, DELETE| L[Lock :8002<br/>lease locks]
    B -->|POST /payments, refund| P[Payment :8003<br/>payments]
```

```mermaid
sequenceDiagram
    participant C as Client
    participant B as Booking
    participant L as Lock
    participant P as Payment
    C->>B: POST /seats/A1/select
    B->>L: POST /locks (lease)
    L-->>B: 201 lease_token (or 409 SEAT_LOCKED)
    B-->>C: 201 lease_token
    C->>B: POST /bookings (lease_token, idempotency_key)
    B->>L: validate lease
    B->>P: POST /payments (payment_key)
    P-->>B: 201 CHARGED
    B->>L: validate lease again
    B->>B: seat becomes BOOKED
    B->>L: release lease
    B-->>C: 201 CONFIRMED
```

The same architecture as plain text:

```
 Client A --\                   /--> Lock    :8002  (lease locks)
             >--  Booking :8001
 Client B --/                   \--> Payment :8003  (charges, refunds)
```

| Service | Port | Role | Own state |
|---|---|---|---|
| Booking (`booking_service.py`) | 8001 | Entry point for clients: select a seat, confirm and pay, seat map | seats, confirmed bookings, idempotency records |
| Lock (`lock_service.py`) | 8002 | Lease locks: decides which client may hold a seat, expires leases | active leases, fencing counter |
| Payment (`payment_service.py`) | 8003 | Charges and refunds, protects against double charging | payments by payment_key |

## 2. Initial data

- Booking: 10 seats A1-A5 and B1-B5, all `AVAILABLE`, price 2500 per seat, no bookings.
- Lock: no leases. Default lease 10 seconds (`--lease-seconds`), allowed range 0.5 to 60 seconds.
- Payment: no payments. The card number `DECLINED` is always refused, every other card is accepted.

## 3. Functional requirements and system properties

Functional requirements:

- **FR1** A client can select a free seat and receives a time-limited reservation (a lease).
- **FR2** A client can confirm by paying; the seat becomes `BOOKED` and the client gets a booking.
- **FR3** If the payment fails or the client does not confirm in time, nothing is booked and the seat becomes available again.
- **FR4** A repeated confirm request is safe: it returns the same result.

Testable system properties (assumption: the Lock Service is running and its clock works normally):

- **P1 Safety:** a seat has at most one confirmed booking, even when clients act at the same moment.
- **P2 Idempotency:** the same confirm request (same idempotency key) causes at most one booking and one charge.
- **P3 Lease liveness:** a seat held by an inactive client becomes available again after the lease time.
- **P4 No charge without booking:** a payment is never kept for a seat that was not booked (it is refunded or never made).

## 4. Mechanisms

**Lease lock.** A lock with a time limit. Only one client can hold the lease for a seat, so exactly one `select` wins and the others get `409 SEAT_LOCKED`. The check and the lock happen inside one mutex. When the time is over, the lock disappears by itself, so a client that left cannot block a seat forever. A lease has a `lease_token` (proof of ownership) and a growing `fencing_token`.

**Duplicate protection.**
- Booking: the same `(client_id, idempotency_key)` returns the stored answer (`200`, `idempotent_replay: true`) and books and charges nothing. The same request while the first one is still running gets `409 REQUEST_IN_PROGRESS`. Temporary failures (`503`) are not remembered, so the same key can be retried.
- Payment: the `payment_key` is derived from the idempotency key, so a retry cannot charge twice.
- A seat that is already `BOOKED` is refused (`409 SEAT_ALREADY_BOOKED`) even with a new key.

**Where an operation is complete.** A booking is complete when the seat is marked `BOOKED` in Booking after the payment is `CHARGED` and the lease was valid; only then the client receives `201 CONFIRMED`.

## 5. Run commands

```
pip install -r requirements.txt
```

Three terminals, same folder (on macOS/Linux use `python3`):

```
python lock_service.py --port 8002 --lease-seconds 10
python payment_service.py --port 8003
python booking_service.py --port 8001 --lock-url http://127.0.0.1:8002 --payment-url http://127.0.0.1:8003
```

FastAPI also gives interactive docs at http://127.0.0.1:8001/docs (and 8002, 8003).

Run all tests automatically (stop the three services first, the script starts its own copies):

```
python run_demo.py
```

It writes `combined_log.txt` (raw log) and `test_report.md` (expected / actual table and log excerpt for every test).

Postman: import `CinemaBooking.postman_collection.json`. Run the three Reset requests first, then the folders in order. The select requests store the lease tokens in collection variables.

## 6. API table

All bodies are JSON. Errors have the form `{"error": "CODE", "message": "..."}`. A body that does not match the schema gets `422` (FastAPI validation).

### Booking (8001)

| Method and path | Request body | Success | Errors |
|---|---|---|---|
| `POST /seats/{seat_id}/select` | `client_id`, optional `lease_seconds` | `201` `lease_token`, `fencing_token`, `expires_in_seconds` (`200` if the same client asks again) | `404 SEAT_NOT_FOUND`, `409 SEAT_ALREADY_BOOKED`, `409 SEAT_LOCKED`, `503 LOCK_SERVICE_UNAVAILABLE` |
| `POST /seats/{seat_id}/release` | `client_id`, `lease_token` | `200` `released` | `409` not the holder, `503` |
| `POST /bookings` | `client_id`, `seat_id`, `lease_token`, `idempotency_key`, optional `card` | `201` `booking_id`, `status: CONFIRMED`; `200` with `idempotent_replay: true` for a repeated request | `402 PAYMENT_DECLINED`, `409 NO_VALID_LEASE`, `409 SEAT_ALREADY_BOOKED`, `409 REQUEST_IN_PROGRESS`, `409 LEASE_EXPIRED_DURING_PAYMENT`, `503 PAYMENT_UNAVAILABLE`, `503 LOCK_SERVICE_UNAVAILABLE` |
| `GET /seats` | none | `200` seats with `AVAILABLE`, `LOCKED` or `BOOKED` | none |
| `GET /bookings`, `GET /bookings/{id}` | none | `200` | `404 BOOKING_NOT_FOUND` |
| `POST /reset`, `GET /health` | none | `200` | none |

### Lock (8002)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `POST /locks` | `seat_id`, `owner`, optional `lease_seconds` | `201` lease (`200` if the owner asks again) | `409 SEAT_LOCKED` with `retry_after_seconds` |
| `POST /locks/{seat_id}/validate` | `lease_token` | `200` `valid: true` | `409` `valid: false` (expired or not the holder) |
| `DELETE /locks/{seat_id}?lease_token=` | query parameter | `200` `released` | `409` not the holder |
| `GET /locks`, `POST /reset`, `GET /health` | none | `200` | none |

### Payment (8003)

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `POST /payments` | `payment_key`, `amount`, `card` | `201` `CHARGED`; `200` with `duplicate: true` for a repeated `payment_key` | `402 DECLINED` |
| `POST /payments/{key}/refund` | none | `200` record with status `REFUNDED` | `404 PAYMENT_NOT_FOUND` |
| `GET /payments` | none | `200` `payments`, `charged_count`, `total_charged` | none |
| `POST /admin/delay` | `seconds` | `200` (makes charges slow, used by test T7) | none |
| `POST /reset`, `GET /health` | none | `200` | none |

## 7. Tests

Nine reproducible tests (`test_report.md` has the expected / actual table and the log of each test):

| ID | Category | Test |
|---|---|---|
| T1 | Normal | One client books a free seat |
| T2 | Normal | Two clients book two different seats at the same moment |
| T3 | Concurrency (mandatory demonstration) | Two clients select the same seat; only one is confirmed. Also 10 clients. |
| T4 | Duplicate | The same confirm is repeated, also 5 identical requests at the same moment |
| T5 | Timeout | A client leaves, the lease expires, another client books the seat |
| T6 | Failure | The card is declined, the seat is released |
| T7 | Delay | The payment (3 s) is slower than the lease (2 s): refund |
| T8 | Component failure | The Payment Service is stopped: `503`, Booking keeps running |
| T9 | Recovery | The Payment Service is back, retry with the same key: one booking, one charge |

## 8. Limitations

- Everything runs on one computer, on localhost.
- Data is in memory and is lost when a service restarts. There is no recovery of leases, bookings or payments.
- One central Lock Service: it is a single point of failure. If it is down, nobody can select or confirm a seat (a safe failure).
- The `fencing_token` is returned but not checked by a storage layer.
- "Lease valid" and the commit are two separate steps with a very small gap.
- Idempotency records are never deleted. There is no authentication: `client_id` is trusted.
- Payment and booking are not one transaction: a refund is used as compensation.

## 9. Sources, reused code and AI assistance

- Libraries: FastAPI, uvicorn, requests, pydantic.
- Reused ideas from our laboratory works: the idea of a test runner that starts the services and writes one combined log (Labs 4 to 6), timeouts and clean 503 errors (Lab 3), versions and failure detection (Labs 4 and 5).
- **Substantial AI assistance:** the first version of the code, the test script, this README, the test report generator and the slides were drafted with Claude (Anthropic). **Team: replace this line with an honest description of what each of you reviewed, changed and tested yourselves.**

## 10. Team

Seitkazy Nurym and Abissaliyeva Aruzhan. Responsibilities: see `team_tasks.md`.
