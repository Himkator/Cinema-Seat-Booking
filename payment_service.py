import argparse
import logging
import threading
import time

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Payment Service")
log = logging.getLogger("PAYMENT")

payments = {}
state_lock = threading.Lock()
DELAY = 0.0 


class ChargeRequest(BaseModel):
    payment_key: str
    amount: float = Field(gt=0)
    card: str


class DelayRequest(BaseModel):
    seconds: float = Field(ge=0)


@app.post("/payments")
def charge(req: ChargeRequest):
    if DELAY:
        time.sleep(DELAY)
    with state_lock:
        existing = payments.get(req.payment_key)
        if existing:
            log.info("%s DUPLICATE charge request -> no second charge, returning the first result (%s)",
                     req.payment_key, existing["status"])
            return JSONResponse(status_code=200, content={**existing, "duplicate": True})
        if req.card == "DECLINED":
            record = {"payment_key": req.payment_key, "amount": req.amount, "status": "DECLINED"}
            payments[req.payment_key] = record
            log.info("%s DECLINED (amount %s)", req.payment_key, req.amount)
            return JSONResponse(status_code=402, content={**record, "duplicate": False})
        record = {"payment_key": req.payment_key, "amount": req.amount, "status": "CHARGED"}
        payments[req.payment_key] = record
    log.info("%s CHARGED %s", req.payment_key, req.amount)
    return JSONResponse(status_code=201, content={**record, "duplicate": False})


@app.post("/payments/{payment_key}/refund")
def refund(payment_key: str):
    with state_lock:
        record = payments.get(payment_key)
        if record is None:
            return JSONResponse(status_code=404, content={"error": "PAYMENT_NOT_FOUND"})
        if record["status"] == "CHARGED":
            record["status"] = "REFUNDED"
            log.info("%s REFUNDED %s", payment_key, record["amount"])
        else:
            log.info("%s refund request ignored (status is %s)", payment_key, record["status"])
        return {**record}


@app.get("/payments")
def list_payments():
    with state_lock:
        items = list(payments.values())
    charged = [p for p in items if p["status"] == "CHARGED"]
    return {"payments": items, "charged_count": len(charged),
            "total_charged": sum(p["amount"] for p in charged)}


@app.post("/admin/delay")
def set_delay(req: DelayRequest):
    global DELAY
    DELAY = req.seconds
    log.info("charge delay set to %ss", DELAY)
    return {"delay_seconds": DELAY}


@app.post("/reset")
def reset():
    with state_lock:
        payments.clear()
    log.info("RESET: all payments removed")
    return {"status": "reset"}


@app.get("/health")
def health():
    return {"status": "ok", "role": "payment"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Payment Service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8003)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s.%(msecs)03d [%(name)s] %(message)s", datefmt="%H:%M:%S")
    log.info("Payment Service on port %s", args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
