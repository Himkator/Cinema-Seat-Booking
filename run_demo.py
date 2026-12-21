import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections import Counter

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "combined_log.txt")
REPORT_PATH = os.path.join(HERE, "test_report.md")

BOOKING = "http://127.0.0.1:8001"
LOCK = "http://127.0.0.1:8002"
PAYMENT = "http://127.0.0.1:8003"

open(LOG_PATH, "w").close()
logfile = open(LOG_PATH, "a", buffering=1, encoding="utf-8")
procs = {}
tests = []                    # finished tests (dicts)
cur = {}                      # the test that is running now
RETRY_KEY = "t8-retry-1"      # idempotency key used by T8 and again by T9
payment_really_stopped = {"ok": False}


def say(text=""):
    print(text, flush=True)
    logfile.write(text + "\n")
    logfile.flush()


def step(text):
    say()
    say(f"[{time.strftime('%H:%M:%S')}] >>> {text}")


def log_pos():
    logfile.flush()
    return os.path.getsize(LOG_PATH)


def begin(tid, category, title, expected, covers):
    cur.clear()
    cur.update(id=tid, category=category, title=title, expected=expected, covers=covers,
               checks=[], start=log_pos())
    say("\n" + "=" * 78 + f"\n{tid} [{category}] {title}\n" + "=" * 78)
    say(f"Expected: {expected}")


def check(label, ok):
    cur["checks"].append((label, bool(ok)))
    say(f"    [{'PASS' if ok else 'FAIL'}] {label}")


def end(actual):
    time.sleep(0.3)     
    say(f"Actual: {actual}")
    ok = all(c[1] for c in cur["checks"])
    say(f"RESULT {cur['id']}: {'PASS' if ok else 'FAIL'}")
    size = log_pos()
    with open(LOG_PATH, "rb") as f:
        f.seek(cur["start"])
        excerpt = f.read(size - cur["start"]).decode("utf-8", errors="replace")
    tests.append({**{k: cur[k] for k in ("id", "category", "title", "expected", "covers", "checks")},
                  "actual": actual, "ok": ok, "excerpt": excerpt})


def start(name):
    cmd = {
        "lock": ["lock_service.py", "--port", "8002", "--lease-seconds", "10"],
        "payment": ["payment_service.py", "--port", "8003"],
        "booking": ["booking_service.py", "--port", "8001", "--lock-url", LOCK, "--payment-url", PAYMENT],
    }[name]
    procs[name] = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, cmd[0]), *cmd[1:]],
                                   stdout=logfile, stderr=subprocess.STDOUT, cwd=HERE)


def kill_tree(p):
    """On Windows a python.exe started from a virtual environment is a launcher that starts the
    real interpreter as a CHILD process. terminate() would kill only the launcher and the service
    would keep running. taskkill /T kills the launcher and all its children."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
    else:
        p.terminate()


def stop(name):
    p = procs.get(name)
    if p and p.poll() is None:
        kill_tree(p)
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_port_closed(port, seconds=8):
    end_t = time.time() + seconds
    while time.time() < end_t:
        if not port_open(port):
            return True
        time.sleep(0.2)
    return False


def wait_healthy(base, seconds=15):
    end_t = time.time() + seconds
    while time.time() < end_t:
        try:
            if requests.get(f"{base}/health", timeout=1).status_code == 200:
                return True
        except requests.RequestException:
            time.sleep(0.2)
    return False

def api(method, url, **kw):
    r = requests.request(method, url, timeout=30, **kw)
    return r.status_code, r.json()


def select(client, seat, lease=None):
    body = {"client_id": client}
    if lease:
        body["lease_seconds"] = lease
    return api("POST", f"{BOOKING}/seats/{seat}/select", json=body)


def confirm(client, seat, token, key, card="4242"):
    return api("POST", f"{BOOKING}/bookings", json={"client_id": client, "seat_id": seat,
                                                    "lease_token": token, "idempotency_key": key, "card": card})


def seat_info(seat):
    return next(s for s in api("GET", f"{BOOKING}/seats")[1]["seats"] if s["seat_id"] == seat)


def payments():
    return api("GET", f"{PAYMENT}/payments")[1]


def reset_all():
    for url in (BOOKING, LOCK, PAYMENT):
        requests.post(f"{url}/reset", timeout=5)


def run_concurrently(calls):
    """Run all callables at exactly the same moment (barrier) and return their results."""
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def worker(i, fn):
        barrier.wait()
        out[i] = fn()

    threads = [threading.Thread(target=worker, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def show(who, st, body):
    keep = {k: v for k, v in body.items() if k in ("error", "status", "booking_id", "lease_token", "refund",
                                                   "idempotent_replay", "seat_id", "expires_in_seconds")}
    say(f"    {who}: HTTP {st}  {json.dumps(keep)}")


# ------------------------------------------------------------------ the tests
def t1_normal_booking():
    begin("T1", "Normal", "One client books a free seat",
          "select returns 201 with a lease; confirm returns 201 CONFIRMED; seat A1 is BOOKED; one payment is charged",
          "FR1, FR2")
    reset_all()
    step("client-A selects seat A1")
    st1, b1 = select("client-A", "A1")
    show("client-A", st1, b1)
    check("select returns 201 and a lease_token", st1 == 201 and "lease_token" in b1)
    step("client-A confirms and pays")
    st2, b2 = confirm("client-A", "A1", b1.get("lease_token", ""), "t1-key")
    show("client-A", st2, b2)
    check("confirm returns 201 CONFIRMED", st2 == 201 and b2.get("status") == "CONFIRMED")
    seat = seat_info("A1")
    check("seat A1 is BOOKED by client-A", seat["status"] == "BOOKED" and seat["booked_by"] == "client-A")
    n = payments()["charged_count"]
    check("exactly one payment was charged", n == 1)
    end(f"select {st1}; confirm {st2} {b2.get('status')} ({b2.get('booking_id')}); seat A1 {seat['status']}; payments charged: {n}")


def t2_two_seats():
    begin("T2", "Normal", "Two clients book two different seats at the same moment",
          "both clients are confirmed (201), each for its own seat; two payments are charged",
          "FR1, FR2, P1")
    reset_all()
    step("client-A selects A1 and client-B selects A2 at the same moment")
    res = run_concurrently([lambda: select("client-A", "A1"), lambda: select("client-B", "A2")])
    for who, (st, b) in zip(("client-A", "client-B"), res):
        show(who, st, b)
    check("both selects return 201 (different seats do not block each other)", all(st == 201 for st, _ in res))
    step("both clients confirm at the same moment")
    conf = run_concurrently([lambda: confirm("client-A", "A1", res[0][1].get("lease_token", ""), "t2-a"),
                             lambda: confirm("client-B", "A2", res[1][1].get("lease_token", ""), "t2-b")])
    for who, (st, b) in zip(("client-A", "client-B"), conf):
        show(who, st, b)
    check("both confirms return 201 CONFIRMED", all(st == 201 for st, _ in conf))
    a1, a2 = seat_info("A1"), seat_info("A2")
    check("A1 is booked by client-A and A2 by client-B",
          a1["booked_by"] == "client-A" and a2["booked_by"] == "client-B")
    n = payments()["charged_count"]
    check("two payments were charged", n == 2)
    end(f"selects {[st for st, _ in res]}; confirms {[st for st, _ in conf]}; A1 {a1['status']} ({a1['booked_by']}), "
        f"A2 {a2['status']} ({a2['booked_by']}); payments charged: {n}")


def t3_same_seat():
    begin("T3", "Concurrency (mandatory demonstration)", "Two clients select the same seat at the same moment",
          "exactly one client gets the lease (201) and the other gets 409 SEAT_LOCKED; only the winner is confirmed; "
          "the loser cannot confirm (409 NO_VALID_LEASE); one payment; with 10 clients exactly 1 wins and 9 are rejected",
          "P1")
    reset_all()
    step("client-A and client-B select seat A1 at exactly the same moment")
    res = run_concurrently([lambda: select("client-A", "A1"), lambda: select("client-B", "A1")])
    names = ["client-A", "client-B"]
    for n, (st, b) in zip(names, res):
        show(n, st, b)
    codes = sorted(st for st, _ in res)
    check("exactly one client got the lease (201) and the other was rejected (409 SEAT_LOCKED)", codes == [201, 409])
    win = next(i for i, (st, _) in enumerate(res) if st == 201)
    winner, loser, token = names[win], names[1 - win], res[win][1]["lease_token"]

    step(f"{loser} has no lease but tries to confirm the seat anyway")
    st, b = confirm(loser, "A1", "no-lease", "t3-loser")
    show(loser, st, b)
    check("the loser cannot confirm: 409 NO_VALID_LEASE", st == 409 and b.get("error") == "NO_VALID_LEASE")

    step(f"{winner} confirms and pays")
    st, b = confirm(winner, "A1", token, "t3-winner")
    show(winner, st, b)
    check("the winner receives the confirmation: 201 CONFIRMED", st == 201 and b.get("status") == "CONFIRMED")
    seat = seat_info("A1")
    check("seat A1 is BOOKED by the winner", seat["status"] == "BOOKED" and seat["booked_by"] == winner)
    n = payments()["charged_count"]
    check("exactly one payment was charged", n == 1)

    step("Stress test: 10 clients select seat A2 at the same moment")
    res10 = run_concurrently([(lambda c=f"client-{i}": select(c, "A2")) for i in range(10)])
    tally = Counter(st for st, _ in res10)
    say(f"    HTTP status counts: {dict(tally)}")
    check("exactly 1 client won (201) and 9 were rejected (409)", tally.get(201) == 1 and tally.get(409) == 9)
    end(f"selects {codes}; winner {winner} confirmed ({b.get('booking_id')}), loser got 409 NO_VALID_LEASE; "
        f"A1 {seat['status']}; payments charged: {n}; 10 clients: {dict(tally)}")


def t4_duplicates():
    begin("T4", "Duplicate", "The same confirm request is repeated, also at the same moment",
          "the repeated request returns the stored answer (200, same booking_id, no second charge); a new key for a booked seat "
          "gets 409 SEAT_ALREADY_BOOKED; 5 identical simultaneous requests create one booking and one charge",
          "FR4, P2")
    reset_all()
    step("client-A selects seat A3 and confirms with idempotency_key dup-1")
    st, b = select("client-A", "A3")
    token = b["lease_token"]
    st, first = confirm("client-A", "A3", token, "dup-1")
    show("first request ", st, first)
    check("first request: 201 CONFIRMED", st == 201)

    step("the same request arrives again (double click, or retry after a lost answer)")
    st, again = confirm("client-A", "A3", token, "dup-1")
    show("same request  ", st, again)
    check("replayed answer: 200, same booking_id, idempotent_replay=true",
          st == 200 and again.get("booking_id") == first.get("booking_id") and again.get("idempotent_replay") is True)

    step("a NEW idempotency_key for the already booked seat")
    st, b = confirm("client-A", "A3", token, "dup-2")
    show("new key       ", st, b)
    check("refused: 409 SEAT_ALREADY_BOOKED (a seat cannot be sold twice)", st == 409 and b.get("error") == "SEAT_ALREADY_BOOKED")
    check("only one payment so far", payments()["charged_count"] == 1)

    step("5 identical confirm requests at the same moment (payment made slow so they overlap)")
    st, b = select("client-A", "A4")
    token = b["lease_token"]
    api("POST", f"{PAYMENT}/admin/delay", json={"seconds": 0.6})
    res = run_concurrently([lambda: confirm("client-A", "A4", token, "dup-3") for _ in range(5)])
    api("POST", f"{PAYMENT}/admin/delay", json={"seconds": 0})
    tally = Counter(st for st, _ in res)
    say(f"    HTTP status counts: {dict(tally)}")
    check("exactly one request created the booking (201)", tally.get(201) == 1)
    check("the other four did not book or charge again (200 replay or 409 REQUEST_IN_PROGRESS)",
          tally.get(200, 0) + tally.get(409, 0) == 4)
    a4 = [x for x in api("GET", f"{BOOKING}/bookings")[1]["bookings"] if x["seat_id"] == "A4"]
    check("seat A4 has exactly one booking", len(a4) == 1)
    n = payments()["charged_count"]
    check("two payments in total (A3 and A4), no extra charge", n == 2)
    end(f"repeat of dup-1: 200 replay of {first.get('booking_id')}; new key: 409 SEAT_ALREADY_BOOKED; "
        f"5 simultaneous requests: {dict(tally)}; bookings for A4: {len(a4)}; payments charged: {n}")


def t5_lease_expiry():
    begin("T5", "Timeout", "A client selects a seat and disappears (lease of 2 seconds expires)",
          "after the lease expires another client can select and book the seat; the old client gets 409 NO_VALID_LEASE",
          "FR3, P3")
    reset_all()
    step("client-A selects seat B1 with a short lease (2 seconds) and then does nothing")
    st, b = select("client-A", "B1", lease=2)
    show("client-A", st, b)
    token_a = b["lease_token"]
    time.sleep(3.2)
    step("3.2 seconds later: client-B selects the same seat")
    st, b = select("client-B", "B1")
    show("client-B", st, b)
    check("client-B gets the seat (the old lease expired by itself)", st == 201)
    token_b = b.get("lease_token", "")
    step("client-A comes back and tries to confirm with its OLD lease")
    st_a, ba = confirm("client-A", "B1", token_a, "late-1")
    show("client-A", st_a, ba)
    check("client-A is refused: 409 NO_VALID_LEASE", st_a == 409 and ba.get("error") == "NO_VALID_LEASE")
    step("client-B confirms")
    st_b, bb = confirm("client-B", "B1", token_b, "t5-b")
    show("client-B", st_b, bb)
    check("client-B receives the confirmation: 201 CONFIRMED", st_b == 201)
    seat = seat_info("B1")
    check("seat B1 is booked by client-B", seat["booked_by"] == "client-B")
    end(f"3.2 s after a 2 s lease: client-B select 201; client-A confirm {st_a} {ba.get('error')}; "
        f"client-B confirm {st_b} {bb.get('status')}; B1 booked by {seat['booked_by']}")


def t6_declined():
    begin("T6", "Failure (payment declined)", "The card is declined",
          "402 PAYMENT_DECLINED; nothing is booked; the lease is released and the seat can be booked by another client",
          "FR3, P4")
    reset_all()
    step("client-A selects seat B2 and pays with a card that is declined")
    st, b = select("client-A", "B2")
    st, b = confirm("client-A", "B2", b["lease_token"], "decl-1", card="DECLINED")
    show("client-A", st, b)
    check("402 PAYMENT_DECLINED", st == 402 and b.get("error") == "PAYMENT_DECLINED")
    seat = seat_info("B2")
    check("the lease was released: seat B2 is AVAILABLE again", seat["status"] == "AVAILABLE")
    check("no money is charged", payments()["charged_count"] == 0)
    step("client-B can now book the same seat")
    st2, b2 = select("client-B", "B2")
    st3, b3 = confirm("client-B", "B2", b2["lease_token"], "t6-b")
    show("client-B", st3, b3)
    check("client-B receives the confirmation: 201 CONFIRMED", st3 == 201)
    end(f"client-A: {st} {b.get('error')}; B2 {seat['status']} after the failure; client-B then confirmed ({st3} {b3.get('status')})")


def t7_slow_payment():
    begin("T7", "Delay", "The payment (3 s) takes longer than the lease (2 s)",
          "409 LEASE_EXPIRED_DURING_PAYMENT; the payment is REFUNDED; the seat is not booked",
          "FR3, P4")
    reset_all()
    step("the Payment Service becomes slow (3 seconds per charge); the lease is only 2 seconds")
    api("POST", f"{PAYMENT}/admin/delay", json={"seconds": 3})
    st, b = select("client-A", "B4", lease=2)
    token = b["lease_token"]
    step("client-A confirms. The lease is valid when the payment starts, but not when it ends")
    t0 = time.perf_counter()
    st, b = confirm("client-A", "B4", token, "slow-1")
    took = time.perf_counter() - t0
    show("client-A", st, b)
    check("409 LEASE_EXPIRED_DURING_PAYMENT", st == 409 and b.get("error") == "LEASE_EXPIRED_DURING_PAYMENT")
    check("the payment was refunded (REFUNDED)", b.get("refund") == "REFUNDED")
    api("POST", f"{PAYMENT}/admin/delay", json={"seconds": 0})
    rec = next(p for p in payments()["payments"] if p["payment_key"] == "pay-client-A-slow-1")
    check("the payment record has status REFUNDED and nothing is charged",
          rec["status"] == "REFUNDED" and payments()["charged_count"] == 0)
    seat = seat_info("B4")
    check("seat B4 was not booked", seat["status"] != "BOOKED")
    end(f"after {took:.1f} s: {st} {b.get('error')}; refund {b.get('refund')}; payment status {rec['status']}; B4 {seat['status']}")


def t8_payment_down():
    begin("T8", "Component failure", "The Payment Service is stopped",
          "503 PAYMENT_UNAVAILABLE (a clean JSON error, Booking keeps running); the seat is released; nothing is booked",
          "FR3, P4")
    reset_all()
    step("stopping the Payment Service")
    stop("payment")
    down = wait_port_closed(8003)
    payment_really_stopped["ok"] = down
    check("the Payment Service is really stopped (port 8003 is closed)", down)
    if not down:
        say("    Something still answers on port 8003 (an old service or a child process). "
            "Close it, for example: netstat -ano | findstr :8003   then   taskkill /PID <number> /F")
        end("the Payment Service could not be stopped, so this test could not run")
        return
    step("client-A selects seat B3 and confirms")
    st, b = select("client-A", "B3")
    st, b = confirm("client-A", "B3", b.get("lease_token", ""), RETRY_KEY)
    show("client-A", st, b)
    check("503 PAYMENT_UNAVAILABLE", st == 503 and b.get("error") == "PAYMENT_UNAVAILABLE")
    seat = seat_info("B3")
    check("Booking is still running and the seat was released: B3 is AVAILABLE", seat["status"] == "AVAILABLE")
    end(f"confirm {st} {b.get('error')}; Booking keeps answering; B3 {seat['status']}")


def t9_recovery():
    begin("T9", "Recovery", "The Payment Service returns and the client retries with the SAME idempotency key",
          "the retry succeeds (201 CONFIRMED) and exactly one payment is charged",
          "FR4, P2, P4")
    if not payment_really_stopped["ok"]:
        check("T8 stopped the Payment Service, so the recovery can be tested", False)
        end("skipped: the Payment Service was not stopped in T8")
        return
    step("starting the Payment Service again")
    start("payment")
    check("the Payment Service is healthy again", wait_healthy(PAYMENT))
    st, b = select("client-A", "B3")
    step(f"client-A retries with the SAME idempotency_key {RETRY_KEY}")
    st, b = confirm("client-A", "B3", b.get("lease_token", ""), RETRY_KEY)
    show("client-A", st, b)
    check("the retry succeeds: 201 CONFIRMED", st == 201 and b.get("status") == "CONFIRMED")
    n = payments()["charged_count"]
    check("exactly one payment was charged", n == 1)
    end(f"retry with the same key: {st} {b.get('status')} ({b.get('booking_id')}); payments charged: {n}")


def cell(text):
    return str(text).replace("|", "/").replace("\n", " ")


def write_report():
    ok_tests = sum(1 for t in tests if t["ok"])
    all_checks = [c for t in tests for c in t["checks"]]
    lines = [
        "# Test report: Cinema Seat Booking",
        "",
        f"Generated by `python run_demo.py` on {time.strftime('%Y-%m-%d %H:%M:%S')}. "
        "Booking (8001), Lock (8002) and Payment (8003) run as separate processes on one computer.",
        "The raw log of the three services and the test script, in time order, is `combined_log.txt`.",
        "",
        f"**Result: {ok_tests} of {len(tests)} tests passed ({sum(1 for c in all_checks if c[1])} of {len(all_checks)} checks).**",
        "",
        "Functional requirements and properties are defined in the README (FR1-FR4, P1-P4).",
        "",
        "## Summary",
        "",
        "| ID | Category | Test | Covers | Expected | Actual | Result |",
        "|---|---|---|---|---|---|---|",
    ]
    for t in tests:
        lines.append(f"| {t['id']} | {cell(t['category'])} | {cell(t['title'])} | {t['covers']} | "
                     f"{cell(t['expected'])} | {cell(t['actual'])} | {'PASS' if t['ok'] else 'FAIL'} |")
    lines += ["", "## Evidence per test", "",
              "Each block is the part of `combined_log.txt` written during that test (the test script and the services).", ""]
    for t in tests:
        excerpt = t["excerpt"].strip("\n").splitlines()
        shown = excerpt[:70]
        lines += [f"### {t['id']}: {t['title']}", "", f"Category: {t['category']}. Covers: {t['covers']}.", "",
                  "Checks:", ""]
        lines += [f"- {'PASS' if ok else 'FAIL'}: {label}" for label, ok in t["checks"]]
        lines += ["", "```"] + shown
        if len(excerpt) > len(shown):
            lines.append(f"... ({len(excerpt) - len(shown)} more lines, see combined_log.txt)")
        lines += ["```", ""]
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ main
def main():
    try:
        say("CINEMA SEAT BOOKING - COMBINED LOG OF ALL TESTS")
        say("Services: Booking (8001), Lock (8002, lease locks), Payment (8003). Seats A1-A5, B1-B5, price 2500.")
        say("Mechanisms: lease lock (the lock expires by itself) and duplicate protection (idempotency keys).")

        busy = [f"{n} ({p})" for n, p in (("Booking", 8001), ("Lock", 8002), ("Payment", 8003)) if port_open(p)]
        if busy:
            say("ERROR: these ports are already in use: " + ", ".join(busy))
            say("An old service is still running (for example one started by hand, or left over from an earlier run).")
            say("Close it, or find and kill it:  netstat -ano | findstr \":8001 :8002 :8003\"   then   taskkill /PID <number> /F")
            return

        step("Starting Lock (8002), Payment (8003) and Booking (8001)")
        start("lock")
        start("payment")
        start("booking")
        for name, url in (("Lock", LOCK), ("Payment", PAYMENT), ("Booking", BOOKING)):
            if not wait_healthy(url):
                say(f"ERROR: {name} did not start. Are ports 8001-8003 free?")
                return
        say("    All three services are running.")

        for fn in (t1_normal_booking, t2_two_seats, t3_same_seat, t4_duplicates, t5_lease_expiry,
                   t6_declined, t7_slow_payment, t8_payment_down, t9_recovery):
            fn()

        say("\n" + "=" * 78 + "\nRESULTS\n" + "=" * 78)
        width = max(len(f"{t['id']} {t['title']}") for t in tests)
        for t in tests:
            ok = sum(1 for c in t["checks"] if c[1])
            say(f"{t['id'] + ' ' + t['title']:<{width}}  {'PASS' if t['ok'] else 'FAIL'}  ({ok}/{len(t['checks'])} checks)")
        total = sum(len(t["checks"]) for t in tests)
        total_ok = sum(1 for t in tests for c in t["checks"] if c[1])
        say()
        say(f"TOTAL: {sum(1 for t in tests if t['ok'])}/{len(tests)} tests passed, {total_ok}/{total} checks passed")
        say("test_report.md was written (expected / actual table and log excerpt for every test).")
        write_report()
    finally:
        for name in list(procs):
            stop(name)


if __name__ == "__main__":
    main()