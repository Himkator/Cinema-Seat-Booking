import argparse
import logging
import threading
import time
import uuid
from typing import Optional

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="Lock Service")
log = logging.getLogger("LOCK")

DEFAULT_LEASE = 10.0
MIN_LEASE, MAX_LEASE = 0.5, 60.0

locks = {}
fencing_counter = 0
state_lock = threading.Lock()


class AcquireRequest(BaseModel):
    seat_id: str
    owner: str
    lease_seconds: Optional[float] = None


class ValidateRequest(BaseModel):
    lease_token: str


def describe(lease, now):
    return {
        "seat_id": lease["seat_id"],
        "owner": lease["owner"],
        "lease_token": lease["lease_token"],
        "fencing_token": lease["fencing_token"],
        "lease_seconds": lease["ttl"],
        "expires_in_seconds": round(max(0.0, lease["expires_at"] - now), 2),
    }


def drop_if_expired(seat_id, now):
    lease = locks.get(seat_id)
    if lease and lease["expires_at"] <= now:
        log.info("lease on seat %s EXPIRED (owner %s, fencing %s): the seat is free again",
                 seat_id, lease["owner"], lease["fencing_token"])
        del locks[seat_id]
        return True
    return False


def reaper():
    while True:
        time.sleep(0.25)
        now = time.monotonic()
        with state_lock:
            for seat_id in list(locks):
                drop_if_expired(seat_id, now)


@app.post("/locks")
def acquire(req: AcquireRequest):
    global fencing_counter
    ttl = min(max(req.lease_seconds if req.lease_seconds else DEFAULT_LEASE, MIN_LEASE), MAX_LEASE)
    now = time.monotonic()
    with state_lock:
        drop_if_expired(req.seat_id, now)
        current = locks.get(req.seat_id)
        if current:
            if current["owner"] == req.owner:
                log.info("ACQUIRE seat %s by %s -> already holds the lease (fencing %s)",
                         req.seat_id, req.owner, current["fencing_token"])
                return JSONResponse(status_code=200, content=describe(current, now))
            left = current["expires_at"] - now
            log.info("ACQUIRE seat %s by %s -> DENIED: locked by another client (%.1fs left)",
                     req.seat_id, req.owner, left)
            return JSONResponse(status_code=409, content={
                "error": "SEAT_LOCKED",
                "message": "The seat is locked by another client",
                "retry_after_seconds": round(left, 1)})
        fencing_counter += 1
        lease = {"seat_id": req.seat_id, "owner": req.owner, "lease_token": uuid.uuid4().hex[:12],
                 "fencing_token": fencing_counter, "ttl": ttl, "expires_at": now + ttl}
        locks[req.seat_id] = lease
        body = describe(lease, now)
    log.info("ACQUIRE seat %s by %s -> GRANTED (lease %s, fencing %s, %ss)",
             req.seat_id, req.owner, lease["lease_token"], lease["fencing_token"], ttl)
    return JSONResponse(status_code=201, content=body)


@app.post("/locks/{seat_id}/validate")
def validate(seat_id: str, req: ValidateRequest):
    now = time.monotonic()
    with state_lock:
        drop_if_expired(seat_id, now)
        lease = locks.get(seat_id)
        if lease and lease["lease_token"] == req.lease_token:
            body = {"valid": True, **describe(lease, now)}
            log.info("VALIDATE seat %s lease %s -> valid (%.1fs left)", seat_id, req.lease_token,
                     lease["expires_at"] - now)
            return JSONResponse(status_code=200, content=body)
    log.info("VALIDATE seat %s lease %s -> NOT valid (expired, released or held by someone else)",
             seat_id, req.lease_token)
    return JSONResponse(status_code=409, content={"valid": False, "reason": "LEASE_EXPIRED_OR_NOT_HOLDER"})


@app.delete("/locks/{seat_id}")
def release(seat_id: str, lease_token: str):
    now = time.monotonic()
    with state_lock:
        drop_if_expired(seat_id, now)
        lease = locks.get(seat_id)
        if lease is None:
            return JSONResponse(status_code=200, content={"released": False, "note": "no active lease"})
        if lease["lease_token"] != lease_token:
            log.info("RELEASE seat %s with a wrong token -> refused", seat_id)
            return JSONResponse(status_code=409, content={"released": False, "note": "not the holder"})
        del locks[seat_id]
    log.info("RELEASE seat %s lease %s -> released", seat_id, lease_token)
    return JSONResponse(status_code=200, content={"released": True})


@app.get("/locks")
def list_locks():
    now = time.monotonic()
    with state_lock:
        for seat_id in list(locks):
            drop_if_expired(seat_id, now)
        return {"active_locks": [describe(l, now) for l in locks.values()]}


@app.post("/reset")
def reset():
    with state_lock:
        locks.clear()
    log.info("RESET: all locks removed")
    return {"status": "reset"}


@app.get("/health")
def health():
    return {"status": "ok", "role": "lock"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Lock Service (lease locks)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--lease-seconds", type=float, default=DEFAULT_LEASE,
                        help="default lease length in seconds (default 10)")
    args = parser.parse_args()
    DEFAULT_LEASE = args.lease_seconds

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s.%(msecs)03d [%(name)s] %(message)s", datefmt="%H:%M:%S")
    threading.Thread(target=reaper, daemon=True).start()
    log.info("Lock Service on port %s (default lease %ss)", args.port, DEFAULT_LEASE)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
