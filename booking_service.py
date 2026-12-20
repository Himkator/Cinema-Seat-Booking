import argparse
import logging
import threading
import time
from typing import Optional

import requests
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="Booking Service")
log = logging.getLogger("BOOKING")

LOCK_URL = "http://127.0.0.1:8002"
PAYMENT_URL = "http://127.0.0.1:8003"
LOCK_TIMEOUT = 2.0
PAYMENT_TIMEOUT = 5.0
SEAT_PRICE = 2500


def fresh_seats():
    return {f"{row}{n}": {"status": "AVAILABLE", "booked_by": None, "booking_id": None}
            for row in "AB" for n in range(1, 6)}


seats = fresh_seats()
bookings = {}
idempotency = {}
booking_counter = 0
state_lock = threading.Lock()


class SelectRequest(BaseModel):
    client_id: str
    lease_seconds: Optional[float] = None


class ReleaseRequest(BaseModel):
    client_id: str
    lease_token: str


class BookingRequest(BaseModel):
    client_id: str
    seat_id: str
    lease_token: str
    idempotency_key: str
    card: str = "4242"


class ServiceUnavailable(Exception):
    pass


def err(status, code, message, **extra):
    return JSONResponse(status_code=status, content={"error": code, "message": message, **extra})


def call(service, method, url, timeout, **kwargs):
    try:
        r = requests.request(method, url, timeout=timeout, **kwargs)
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r.status_code, body
    except requests.exceptions.RequestException as e:
        raise ServiceUnavailable(f"{service} ({e.__class__.__name__})")


def release_lease(seat_id, token):
    try:
        call("lock", "DELETE", f"{LOCK_URL}/locks/{seat_id}", LOCK_TIMEOUT, params={"lease_token": token})
    except ServiceUnavailable:
        log.warning("could not release the lease on seat %s (the lease will expire by itself)", seat_id)


def refund(payment_key):
    try:
        st, body = call("payment", "POST", f"{PAYMENT_URL}/payments/{payment_key}/refund", PAYMENT_TIMEOUT)
        return body.get("status", "UNKNOWN") if st == 200 else "REFUND_FAILED"
    except ServiceUnavailable:
        return "REFUND_PENDING"


@app.post("/seats/{seat_id}/select")
def select_seat(seat_id: str, req: SelectRequest):
    seat = seats.get(seat_id)
    if seat is None:
        return err(404, "SEAT_NOT_FOUND", f"Seat {seat_id} does not exist")
    if seat["status"] == "BOOKED":
        log.info("%s SELECT seat %s -> REJECTED: already booked", req.client_id, seat_id)
        return err(409, "SEAT_ALREADY_BOOKED", f"Seat {seat_id} is already booked")
    try:
        status, body = call("lock", "POST", f"{LOCK_URL}/locks", LOCK_TIMEOUT,
                            json={"seat_id": seat_id, "owner": req.client_id, "lease_seconds": req.lease_seconds})
    except ServiceUnavailable as e:
        log.error("%s SELECT seat %s -> lock service unavailable: %s", req.client_id, seat_id, e)
        return err(503, "LOCK_SERVICE_UNAVAILABLE", "The lock service is not available. Try again later.")
    if status in (200, 201):
        log.info("%s SELECT seat %s -> lease granted (%ss, fencing %s)",
                 req.client_id, seat_id, body["lease_seconds"], body["fencing_token"])
        return JSONResponse(status_code=status, content={
            "seat_id": seat_id, "client_id": req.client_id, "lease_token": body["lease_token"],
            "fencing_token": body["fencing_token"], "expires_in_seconds": body["expires_in_seconds"]})
    if status == 409:
        log.info("%s SELECT seat %s -> REJECTED 409 SEAT_LOCKED (another client holds the lease)",
                 req.client_id, seat_id)
        return err(409, "SEAT_LOCKED", f"Seat {seat_id} is being booked by another client",
                   retry_after_seconds=body.get("retry_after_seconds"))
    return err(503, "LOCK_SERVICE_ERROR", "The lock service returned an unexpected answer")


@app.post("/seats/{seat_id}/release")
def release_seat(seat_id: str, req: ReleaseRequest):
    try:
        status, body = call("lock", "DELETE", f"{LOCK_URL}/locks/{seat_id}", LOCK_TIMEOUT,
                            params={"lease_token": req.lease_token})
    except ServiceUnavailable:
        return err(503, "LOCK_SERVICE_UNAVAILABLE", "The lock service is not available.")
    log.info("%s RELEASE seat %s -> %s", req.client_id, seat_id, "released" if body.get("released") else "nothing released")
    return JSONResponse(status_code=200 if status == 200 else status, content=body)


@app.post("/bookings")
def create_booking(req: BookingRequest):
    key = (req.client_id, req.idempotency_key)

    with state_lock:
        entry = idempotency.get(key)
        first_time = entry is None
        if first_time:
            idempotency[key] = {"state": "in_progress"}
    if not first_time:
        if entry["state"] == "in_progress":
            log.info("%s CONFIRM key=%s DUPLICATE while the first request is still running -> 409 REQUEST_IN_PROGRESS",
                     req.client_id, req.idempotency_key)
            return err(409, "REQUEST_IN_PROGRESS",
                       "The same request is still being processed. Wait and ask again with the same idempotency_key.")
        log.info("%s CONFIRM key=%s DUPLICATE -> replaying the stored answer (no second booking, no second charge)",
                 req.client_id, req.idempotency_key)
        replay = {**entry["body"], "idempotent_replay": True}
        return JSONResponse(status_code=200 if entry["status"] == 201 else entry["status"], content=replay)

    try:
        status, body = process_booking(req)
    except Exception:
        log.exception("%s CONFIRM key=%s crashed", req.client_id, req.idempotency_key)
        with state_lock:
            idempotency.pop(key, None)
        return err(500, "INTERNAL_ERROR", "Internal server error")

    with state_lock:
        if status in (201, 402):
            idempotency[key] = {"state": "done", "status": status, "body": body}
        else: 
            idempotency.pop(key, None)
    return JSONResponse(status_code=status, content=body)


def process_booking(req):
    global booking_counter
    cid, seat_id, token = req.client_id, req.seat_id, req.lease_token

    seat = seats.get(seat_id)
    if seat is None:
        return 404, {"error": "SEAT_NOT_FOUND", "message": f"Seat {seat_id} does not exist"}

    if seat["status"] == "BOOKED":
        log.info("%s CONFIRM seat %s -> REJECTED: seat is already booked", cid, seat_id)
        return 409, {"error": "SEAT_ALREADY_BOOKED", "message": f"Seat {seat_id} is already booked"}

    try:
        st, _ = call("lock", "POST", f"{LOCK_URL}/locks/{seat_id}/validate", LOCK_TIMEOUT, json={"lease_token": token})
    except ServiceUnavailable as e:
        log.error("%s CONFIRM seat %s -> lock service unavailable: %s", cid, seat_id, e)
        return 503, {"error": "LOCK_SERVICE_UNAVAILABLE", "message": "The lock service is not available. Try again later."}
    if st != 200:
        log.info("%s CONFIRM seat %s -> REJECTED: no valid lease (expired, or the seat belongs to another client)", cid, seat_id)
        return 409, {"error": "NO_VALID_LEASE",
                     "message": "You do not hold a valid reservation for this seat (it expired or belongs to another client). Select the seat again."}

    payment_key = f"pay-{cid}-{req.idempotency_key}"
    try:
        st, pbody = call("payment", "POST", f"{PAYMENT_URL}/payments", PAYMENT_TIMEOUT,
                         json={"payment_key": payment_key, "amount": SEAT_PRICE, "card": req.card})
    except ServiceUnavailable as e:
        release_lease(seat_id, token)
        log.error("%s CONFIRM seat %s -> payment service unavailable (%s); lease released", cid, seat_id, e)
        return 503, {"error": "PAYMENT_UNAVAILABLE",
                     "message": "The payment service did not answer, so the outcome of the payment is unknown. "
                                "The seat was released. Retry with the SAME idempotency_key: you will not be charged twice."}
    if st == 402:
        release_lease(seat_id, token)
        log.info("%s CONFIRM seat %s -> payment DECLINED; lease released, seat is free again", cid, seat_id)
        return 402, {"error": "PAYMENT_DECLINED", "message": "The payment was declined. The seat was released."}
    if st not in (200, 201):
        release_lease(seat_id, token)
        return 503, {"error": "PAYMENT_ERROR", "message": "The payment service returned an unexpected answer."}

    try:
        st, _ = call("lock", "POST", f"{LOCK_URL}/locks/{seat_id}/validate", LOCK_TIMEOUT, json={"lease_token": token})
    except ServiceUnavailable:
        st = None
    if st != 200:
        outcome = refund(payment_key)
        log.warning("%s CONFIRM seat %s -> the lease expired DURING the payment; payment %s, booking cancelled",
                    cid, seat_id, outcome)
        return 409, {"error": "LEASE_EXPIRED_DURING_PAYMENT", "refund": outcome,
                     "message": "Your reservation expired while the payment was processed. The money was returned. Select the seat again."}

    with state_lock:
        if seat["status"] == "BOOKED":
            conflict = True
        else:
            conflict = False
            booking_counter += 1
            booking_id = f"bk-{booking_counter}"
            seat.update(status="BOOKED", booked_by=cid, booking_id=booking_id)
            record = {"booking_id": booking_id, "status": "CONFIRMED", "seat_id": seat_id, "client_id": cid,
                      "amount": SEAT_PRICE, "payment_key": payment_key}
            bookings[booking_id] = record
    if conflict:
        outcome = refund(payment_key)
        log.warning("%s CONFIRM seat %s -> the seat was booked meanwhile; payment %s", cid, seat_id, outcome)
        return 409, {"error": "SEAT_ALREADY_BOOKED", "refund": outcome, "message": f"Seat {seat_id} is already booked"}

    release_lease(seat_id, token)
    log.info("%s CONFIRM seat %s -> payment CHARGED -> booking %s CONFIRMED", cid, seat_id, record["booking_id"])
    return 201, record


@app.get("/seats")
def list_seats():
    locked, note = set(), None
    try:
        st, body = call("lock", "GET", f"{LOCK_URL}/locks", LOCK_TIMEOUT)
        locked = {l["seat_id"] for l in body.get("active_locks", [])}
    except ServiceUnavailable:
        note = "lock service unreachable: LOCKED status is not shown"
    result = []
    for seat_id, s in sorted(seats.items()):
        status = "BOOKED" if s["status"] == "BOOKED" else ("LOCKED" if seat_id in locked else "AVAILABLE")
        result.append({"seat_id": seat_id, "status": status, "booked_by": s["booked_by"], "price": SEAT_PRICE})
    return {"seats": result, "note": note}


@app.get("/bookings/{booking_id}")
def get_booking(booking_id: str):
    record = bookings.get(booking_id)
    if record is None:
        return err(404, "BOOKING_NOT_FOUND", f"Booking {booking_id} not found")
    return record


@app.get("/bookings")
def list_bookings():
    return {"bookings": list(bookings.values())}


@app.post("/reset")
def reset():
    global seats, booking_counter
    with state_lock:
        seats = fresh_seats()
        bookings.clear()
        idempotency.clear()
        booking_counter = 0
    log.info("RESET: all seats AVAILABLE, no bookings")
    return {"status": "reset"}


@app.get("/health")
def health():
    return {"status": "ok", "role": "booking"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Booking Service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--lock-url", default=LOCK_URL)
    parser.add_argument("--payment-url", default=PAYMENT_URL)
    args = parser.parse_args()
    LOCK_URL = args.lock_url.rstrip("/")
    PAYMENT_URL = args.payment_url.rstrip("/")

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s.%(msecs)03d [%(name)s] %(message)s", datefmt="%H:%M:%S")
    log.info("Booking Service on port %s (lock %s, payment %s, seat price %s)",
             args.port, LOCK_URL, PAYMENT_URL, SEAT_PRICE)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
