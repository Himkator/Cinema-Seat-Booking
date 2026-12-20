# Team tasks

Topic 3: Cinema seat booking (Booking, Lock, Payment). Mechanisms: lease lock and duplicate protection.

| | Student 1 | Student 2 |
|---|---|---|
| Name | Seitkazy Nurym | Abissaliyeva Aruzhan |
| Group | ______ | ______ |

## Suggested split (edit it so that it matches what each of you really does and commits)

| Area | Student 1 | Student 2 |
|---|---|---|
| Lock Service: lease lock, expiry, tokens, validate and release | main | review and tests |
| Payment Service: charge, refund, duplicate protection by payment_key | review and tests | main |
| Booking Service: select flow and the call to Lock | main | review |
| Booking Service: confirm flow, idempotency key, refund on a late lease | review | main |
| Tests T1-T4 (normal, same seat, duplicates) | main | review |
| Tests T5-T9 (timeout, failures, delay, recovery) | review | main |
| README, API table, diagram | shared | shared |
| test_report and slides | shared | shared |

## Rules for both of us

- Each of us must be able to explain the complete system and point to our own contribution.
- At least three meaningful commits from each of us in the Git history (small commits with clear messages, not one bulk upload).
- We disclose external sources, reused code and AI assistance in the README (section 9).

## Planned commits (example, the real history must match what happened)

- Student 1: Lock Service skeleton and `/locks`; lease expiry and validate; tests T3 and T5.
- Student 2: Payment Service and `/payments`; refund and idempotency; tests T4 and T7 to T9.
