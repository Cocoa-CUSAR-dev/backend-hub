# LINE load test report: 2026-12-05 (Vercel preview and local)

docs-and-plan#337. How to rerun: [LINE.md](LINE.md).

Two sets of numbers, both with a **fake LINE and a fake LLM**:

- **Vercel preview + Neon** (below): what the targets are judged on.
- **Laptop** (from "Local setup" on): how the code behaves; used to find and explain problems.

Calibration against a real LINE test channel and a real LLM is not done.

## Vercel preview

### Setup

- Preview of `feat/line-loadtest-env` (code of backend-hub `dev` f0a529c plus the load test
  changes), `ENVIRONMENT=staging`. Function region iad1.
- Neon branch of the real database (us-east-2) with real LINE identities removed.
- Stub on Render, free tier, Ohio. Driver on a Windows laptop, about 0.3 s round trip to a warm
  `/health`; that is inside every ack and LIFF time.
- 100 linked farmers, 3 open tasks. Stub delays: LINE 0.1 s, LLM 1 s unless stated.

**Clock correction.** `reply:` and `push:` times compare the stub's clock with the driver's.
The driver's clock was 1.59 s behind, measured after the runs (steady over 12 samples). The
figures in this section have 1.59 s taken off; the files in [runs-line](runs-line/LOG.md) from
2026-12-05 18:46 to 20:07 UTC are raw. `ack:`, LIFF and cron times use one clock and are as
measured. The driver now measures and removes the difference itself.

In the 19:42 UTC `cron` run, "LINE failing", "retry" and "already sent" had nothing to send (the
burst before it had sent that day's reminders). The 19:44 run replaces it.

### Against the targets

| Target (p95) | Preview result | Verdict |
|---|---|---|
| Webhook response under 1 s | warm 0.3-0.4 s; first message after a new start 5.8-6.5 s; some steps 3.6-4.2 s with 30 farmers | Not met |
| Reply without the LLM under 3 s (30 farmers) | most steps 0.4-1.1 s; confirm 4.4-4.6 s; "เริ่ม" 7.0-7.9 s, but 2.1 s in a later warm run | Not met for confirm; "เริ่ม" only when instances are starting |
| Reply with the LLM under 8 s | free text 1.8, 8.3 and 6.0 s in three runs | Not met in 1 of 3 runs |
| Diary push under 20 s | 6.3-7.6 s (100 farmers at once: 6.5 s) | Met |
| First webhook after 15+ min idle: reply under 5 s | ack 6.1 s, reply 7.4 s (one sample, over 20 min idle) | Not met |
| LIFF task list under 1 s (20 farmers) | warm 0.7-0.8 s; first run 1.1 s with a LINE token | Met when warm; 1.02 s with 50 tasks and a LINE token |
| LIFF start and LINE sign-in under 3 s | warm: start 1.0 s, sign-in 1.3 s; first run sign-in 6.8 s, and 6.4 s for 20 arriving together after a one-farmer warm-up | Not met for sign-in when many arrive |
| One reminder run for 2,000 farmers under 30 s | not run on the preview (100 farmers: about 1.5 s warm) | Not measured |
| Duplicate messages or saved answers: none | redelivered event handled again (F3); two overlapping reminder runs sent 458 messages for 229 (F4) | Not met |
| Errors under 1% | none, apart from 20 expected 409s when `/auth/line/link` was run a second time, and one unexplained HTTP 500 on `/auth/line/link` (50-task run) | Met |

### Cold start

- `/health` after a quiet spell: 5.4-6.8 s; the same request again: about 0.4 s. Connecting from
  the driver to Vercel's edge alone took under 0.3 s, so the wait is behind the edge.
- The first "เริ่ม" of a run is acknowledged in about 6 s even with one farmer; the next ones in
  about 0.4 s.
- With 30 or 100 farmers arriving at once, "เริ่ม" is also slow (30 farmers: ack 5.8-6.5 s in
  all three runs; 100: 2.6 s). Probably new instances starting; not confirmed.
- The very first run after seeding had one reply to "เริ่ม" after about 25 s. Cause not
  established.

### Findings on the preview

| Finding | On the preview |
|---|---|
| F2 (`litellm` import) | Not measured directly. In the `slow` run the first LLM group (0.5 s stub delay) was slower than the 4 s group, which would fit |
| F3 (redelivery) | Reproduced |
| F4 (overlapping reminders) | Reproduced: exactly twice the messages |
| F5 (hanging LLM, reply) | Reproduced: about 20 s |
| F6 (hanging LLM, diary) | Reproduced: about 63 s, still delivered 10 of 10 |
| F9 (database pool) | Not seen: one burst of 100 farmers, no errors. Locally it depended on timing |
| F1 (SSL context per send) | Cost on Vercel not measured |
| F7, F8 | F7 seen (5 events answered about 0.4 s apart); F8 not rechecked |

Reminders: after LINE rejected every call, the next run sent all 229 messages and the one after
sent none; with every 2nd call failing, 153 were sent and the next run sent the other 76.

### Slow paths on the preview (10 farmers, p95 seconds)

| LLM | free text | date in words | diary push |
|---|---:|---:|---:|
| 0.5 s (first group) | 7.5 | 6.7 | 2.4 |
| 4 s | 4.9 | 5.0 | 5.3 |
| failing | 7.8 | 3.6 | 4.2 |
| 30 s (over timeout) | 20.4 | 20.1 | 62.7 |

### What to fix first

1. Hanging LLM (#373): the longest waits a farmer can see.
2. Confirm and "เริ่ม" under load (#369, #368), then cold start, which has no issue yet.
3. Duplicates (#371, #372).

## Behaviour and limits

- **The webhook returns 200 before the event is processed**: on the warm preview the ack takes
  about 0.3 s and the reply reaches the stub later.
- **Reply token (about 60 s)**: the slowest reply measured, with a hanging LLM, was about 20 s,
  so it stays inside. The diary takes about 63 s in that case but is a push, which needs no token.
- **Sign-in attempt limit** (backend-hub#47): only wrong passwords are counted (10 per login name
  in 15 minutes, on password sign-in and `/line/link`). LINE ID-token sign-in is not counted, so
  repeated calls with valid credentials are not affected.
- **Timeouts**: cron-job.org closes a request after 30 s
  ([FAQ](https://cron-job.org/en/faq/)). Vercel functions with Fluid compute default to 300 s
  ([limits](https://vercel.com/docs/functions/limitations)); this project's own setting was not
  checked. The reminder caller is therefore the tighter limit.
- **Reminder run against 30 s**: about 1.5 s warm for 229 messages on the preview. A run costs
  about one database statement per message, so thousands of messages could approach 30 s. This
  is an estimate; 2,000 farmers has not been run on the preview.

## Later preview runs (2026-12-05, after the ones above)

Reply times here are corrected by the driver itself.

- **Warm `chat`, 30 farmers**, straight after another run: reply p95 "เริ่ม" 2.1 s, free text
  1.7 s, confirm 4.4 s, diary 6.3 s. So the slow "เริ่ม" of the earlier runs goes with instances
  starting (inferred, not confirmed); the slow confirm does not and stays.
- **`buttons`, 10 farmers** (edit, cancel, multi-choice): no errors. Reply p95 under 1.4 s apart
  from confirm (4.7 s) and "เริ่ม" on a fresh deployment (6.9 s).
- **50 open tasks, 20 farmers** (`liff`): task list p95 0.87 s with our token and 1.02 s with a
  LINE token (3 tasks, warm: 0.7 and 0.8 s); start 1.3 s. Sign-in 6.4 s. One of 20
  `/auth/line/link` calls returned HTTP 500; its cause was not looked up.
- **Slowest queries** (`buttons`, `chat`, `liff`): every statement averaged under 2 ms. No slow
  query at this data size.

## More coverage (local)

Full migrated schema, one uvicorn worker, laptop.

- **Edit, cancel and multi-choice** (`buttons`, 5 farmers): all worked, replies p95 under 1.3 s
  apart from one confirm of 20 s on a freshly started server (like F2). Ticking 2 choices saved
  2 rows for each farmer.
- **3 against 50 open tasks** (`liff`, 10 farmers): task list p50 1.8 s and 1.4 s with our token,
  3.1 s and 2.9 s with a LINE token. No growth visible; laptop times are dominated by F1.
- **50 reminder schedules, 20 farmers**: one run sends 50 multicast calls with 2,052 database
  statements and takes about 7-13 s; two overlapping runs took 58 s each, beyond the 30 s caller
  timeout, and sent everything twice.
- **Slowest queries** (`--query-stats`, `buttons` and `liff`): every statement averaged 2 ms or
  less; the largest totals were conversation and response inserts and the form definition select.
  No slow query was found at this data size.

## Local setup

- backend-hub `dev` (f0a529c) plus this branch, one uvicorn worker, Windows 11 laptop.
- Postgres 16 in Docker with `tests/resources/schema.sql` plus the indexes from the `database`
  migrations (not the full migrated schema).
- Stub delays: LINE 0.1 s, LLM 1 s unless stated. 100 linked farmers, 3 open tasks.
- Times are from sending the webhook to the reply reaching the stub.

## Findings

| # | Finding | Evidence | Severity |
|---|---|---|---|
| F1 | Every LINE send builds a new `AsyncApiClient` (and every ID-token check a new `httpx.AsyncClient`), which loads an SSL context on the event loop: ~90 ms on this laptop | With the context cached (experiment, 30 farmers): reply p50 ~5.5 s to ~1 s, follow 3.6 s to 0.3 s. LIFF (20 farmers) 141 s to 18 s; its 7 HTTP 500s (`httpx.ConnectTimeout`) gone | High |
| F2 | The first LLM call of a process imports `litellm` on the event loop | `import litellm` took 37.5 s and 25.2 s here; first diary push ~39 s after a restart. Lazy since backend-hub#35, so it moved from start-up into a request | High (size on Vercel unknown) |
| F3 | A redelivered LINE event is processed again (`webhookEventId` is not checked) | The same "7" delivered twice was saved as the answer to the next question | High |
| F4 | Two overlapping reminder runs both send | 100 farmers x 3 tasks: 600 messages instead of 300; same at 600 and 2,000 farmers | Medium |
| F5 | A hanging LLM holds a reply ~22 s although `LLM_TIMEOUT_SECONDS` is 6 (probably client retries, not confirmed) | slow scenario, "over timeout" | Medium |
| F6 | With a hanging LLM the diary arrives after ~66 s, inside the webhook request (20 s x 3 attempts) | slow scenario; compare with the Vercel function limit | Medium |
| F7 | Events in one delivery are handled one after another | 5 events: replies at 0.3, 0.65, 0.96, 1.27, 1.56 s | Low |
| F8 | A text question without a `field_validation_rule` accepts anything, and only the final confirm rejects it | seen while building the seed; not a performance issue | To check |
| F9 | A burst of confirms can exhaust the database pool (5 + 10): answers are not saved and events fail. Likely because a confirm holds one connection (the conversation lock) while `submit_task` asks for a second | reminder burst: 30 farmers failed in two of two runs (13-14 confirms not saved, `QueuePool limit ... timed out`); 100 farmers: 28 not saved; 10, 14, 20 and one 40-farmer run were clean, so it depends on timing | High |

How much F1 costs on Linux (Vercel) is not measured; loading the certificate store is usually
much cheaper there than on Windows.

**Worked:** no duplicate answers from a double-tapped confirm; a failing LLM still got a reply
and a diary; reminders that LINE rejected were sent on the next run and not again after that.

## Targets, local run

Set on 2026-12-05 by the owner of #337. Load: 30 farmers chatting at once. The preview verdicts
are above; these are the local run, for orientation only.

| Target | Local result | Local verdict |
|---|---|---|
| Webhook response p95 under 1 s | up to 1.13 s | Not met |
| Reply without the LLM, p95 under 3 s | 5.5-10 s (10 farmers: 1.5-2.9 s) | Not met (F1) |
| Reply with the LLM, p95 under 8 s | free text 12.2 s (10 farmers: 2.8 s) | Not met |
| Diary push p95 under 20 s | 15.9 s | Met |
| First webhook after 15+ min idle: reply under 5 s | not measured | - |
| LIFF task list p95 under 1 s (20 farmers) | 8.4-14.1 s | Not met (F1) |
| LIFF start and LINE sign-in p95 under 3 s (20 farmers) | 12-28 s | Not met (F1) |
| One reminder run for 2,000 farmers under 30 s | 3.1 s | Met |
| Duplicate messages or saved answers: none | F3, F4 | Not met |
| Errors under 1% | chat 0%; LIFF had HTTP 500s | Chat met, LIFF not |

## Not measured

- One reminder run for 2,000 farmers on the preview (decided not to run it).
- Calibration against a real LINE test channel and a real LLM.
- Query plans or per-statement timings.

## Second round (same day)

Statement counts, partial multicast failure, successful `/auth/line/link` and the reminder
burst. Per-run logs: [runs-line/LOG.md](runs-line/LOG.md).

- One reminder run for 600 farmers and 3 tasks: 1,838 database statements, about one per
  message; a run with nothing to send: 27.
- When every 2nd multicast call fails (3 of 6), the next run sends only the 300 messages
  that had failed.
- `/auth/line/link`: 18 of 20 succeeded, p50 15.6 s; the 2 failures and 5 on
  `/auth/line/login` were HTTP 500 (`httpx.ConnectTimeout`, F1).
- Reminder burst: see F9.

## Results

### Chat, 1 farmer

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| ack: 5 events | 1 | 0 | 15 | 15 | 15 | 15 |
| ack: answer date | 2 | 0 | 12 | 12 | 12 | 12 |
| ack: answer number | 2 | 0 | 11 | 11 | 11 | 11 |
| ack: confirm | 1 | 0 | 17 | 17 | 17 | 17 |
| ack: decline autofill | 2 | 0 | 16 | 16 | 16 | 16 |
| ack: double confirm | 2 | 0 | 20 | 20 | 20 | 20 |
| ack: follow | 1 | 0 | 11 | 11 | 11 | 11 |
| ack: free text | 1 | 0 | 10 | 10 | 10 | 10 |
| ack: location | 1 | 0 | 10 | 10 | 10 | 10 |
| ack: redelivered answer | 1 | 0 | 11 | 11 | 11 | 11 |
| ack: start keyword | 1 | 0 | 559 | 559 | 559 | 559 |
| ack: start task | 2 | 0 | 12 | 12 | 12 | 12 |
| ack: sticker | 1 | 0 | 12 | 12 | 12 | 12 |
| ack: unlinked | 1 | 0 | 10 | 10 | 10 | 10 |
| push: diary | 1 | 0 | 1,855 | 1,855 | 1,855 | 1,855 |
| reply: answer date | 2 | 0 | 1,652 | 1,652 | 1,652 | 1,652 |
| reply: answer number | 2 | 0 | 410 | 410 | 410 | 410 |
| reply: confirm | 1 | 0 | 494 | 494 | 494 | 494 |
| reply: decline autofill | 2 | 0 | 388 | 388 | 388 | 388 |
| reply: double confirm | 2 | 0 | 455 | 455 | 455 | 455 |
| reply: event 1 of 5 | 1 | 0 | 331 | 331 | 331 | 331 |
| reply: event 2 of 5 | 1 | 0 | 653 | 653 | 653 | 653 |
| reply: event 3 of 5 | 1 | 0 | 958 | 958 | 958 | 958 |
| reply: event 4 of 5 | 1 | 0 | 1,266 | 1,266 | 1,266 | 1,266 |
| reply: event 5 of 5 | 1 | 0 | 1,562 | 1,562 | 1,562 | 1,562 |
| reply: follow | 1 | 0 | 328 | 328 | 328 | 328 |
| reply: free text | 1 | 0 | 1,395 | 1,395 | 1,395 | 1,395 |
| reply: location | 1 | 0 | 256 | 256 | 256 | 256 |
| reply: redelivered answer | 1 | 0 | 323 | 323 | 323 | 323 |
| reply: start keyword | 1 | 0 | 873 | 873 | 873 | 873 |
| reply: start task | 2 | 0 | 392 | 392 | 392 | 392 |
| reply: sticker | 1 | 0 | 283 | 283 | 283 | 283 |
| reply: unlinked | 1 | 0 | 286 | 286 | 286 | 286 |

### Chat, 10 farmers

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| ack: 5 events | 1 | 0 | 15 | 15 | 15 | 15 |
| ack: answer date | 21 | 0 | 165 | 432 | 587 | 587 |
| ack: answer number | 21 | 0 | 165 | 454 | 819 | 819 |
| ack: confirm | 20 | 0 | 191 | 519 | 519 | 519 |
| ack: decline autofill | 12 | 0 | 183 | 632 | 632 | 632 |
| ack: double confirm | 2 | 0 | 30 | 30 | 30 | 30 |
| ack: follow | 10 | 0 | 105 | 484 | 484 | 484 |
| ack: free text | 10 | 0 | 245 | 362 | 362 | 362 |
| ack: location | 10 | 0 | 70 | 287 | 287 | 287 |
| ack: redelivered answer | 1 | 0 | 16 | 16 | 16 | 16 |
| ack: start keyword | 20 | 0 | 237 | 670 | 670 | 670 |
| ack: start task | 21 | 0 | 196 | 634 | 682 | 682 |
| ack: sticker | 10 | 0 | 253 | 511 | 511 | 511 |
| ack: unlinked | 10 | 0 | 224 | 389 | 389 | 389 |
| push: diary | 20 | 0 | 4,734 | 6,388 | 6,388 | 6,388 |
| reply: answer date | 21 | 0 | 1,625 | 2,104 | 2,648 | 2,648 |
| reply: answer number | 21 | 0 | 1,981 | 2,720 | 2,742 | 2,742 |
| reply: confirm | 20 | 0 | 2,282 | 2,580 | 2,580 | 2,580 |
| reply: decline autofill | 12 | 0 | 2,232 | 2,385 | 2,385 | 2,385 |
| reply: double confirm | 2 | 0 | 581 | 581 | 581 | 581 |
| reply: event 1 of 5 | 1 | 0 | 329 | 329 | 329 | 329 |
| reply: event 2 of 5 | 1 | 0 | 679 | 679 | 679 | 679 |
| reply: event 3 of 5 | 1 | 0 | 1,000 | 1,000 | 1,000 | 1,000 |
| reply: event 4 of 5 | 1 | 0 | 1,339 | 1,339 | 1,339 | 1,339 |
| reply: event 5 of 5 | 1 | 0 | 1,669 | 1,669 | 1,669 | 1,669 |
| reply: follow | 10 | 0 | 863 | 974 | 974 | 974 |
| reply: free text | 10 | 0 | 2,367 | 2,768 | 2,768 | 2,768 |
| reply: location | 10 | 0 | 1,011 | 1,582 | 1,582 | 1,582 |
| reply: redelivered answer | 1 | 0 | 388 | 388 | 388 | 388 |
| reply: start keyword | 20 | 0 | 2,345 | 2,940 | 2,940 | 2,940 |
| reply: start task | 21 | 0 | 1,823 | 2,266 | 2,575 | 2,575 |
| reply: sticker | 10 | 0 | 1,530 | 1,604 | 1,604 | 1,604 |
| reply: unlinked | 10 | 0 | 1,337 | 1,473 | 1,473 | 1,473 |

### Chat, 30 farmers

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| ack: 5 events | 1 | 0 | 23 | 23 | 23 | 23 |
| ack: answer date | 61 | 0 | 561 | 895 | 1,137 | 1,137 |
| ack: answer number | 61 | 0 | 511 | 906 | 1,256 | 1,256 |
| ack: confirm | 60 | 0 | 461 | 845 | 927 | 927 |
| ack: decline autofill | 41 | 0 | 456 | 771 | 1,267 | 1,267 |
| ack: double confirm | 2 | 0 | 33 | 33 | 33 | 33 |
| ack: follow | 30 | 0 | 481 | 1,080 | 1,402 | 1,402 |
| ack: free text | 30 | 0 | 543 | 1,128 | 1,461 | 1,461 |
| ack: location | 30 | 0 | 576 | 1,093 | 1,137 | 1,137 |
| ack: redelivered answer | 1 | 0 | 11 | 11 | 11 | 11 |
| ack: start keyword | 60 | 0 | 356 | 869 | 1,046 | 1,046 |
| ack: start task | 61 | 0 | 530 | 1,037 | 1,195 | 1,195 |
| ack: sticker | 30 | 0 | 539 | 801 | 804 | 804 |
| ack: unlinked | 30 | 0 | 621 | 1,045 | 1,181 | 1,181 |
| push: diary | 60 | 0 | 12,648 | 15,900 | 17,509 | 17,509 |
| reply: answer date | 61 | 0 | 5,517 | 7,260 | 8,059 | 8,059 |
| reply: answer number | 61 | 0 | 5,354 | 7,479 | 9,845 | 9,845 |
| reply: confirm | 60 | 0 | 6,977 | 10,005 | 10,712 | 10,712 |
| reply: decline autofill | 41 | 0 | 5,586 | 6,949 | 8,721 | 8,721 |
| reply: double confirm | 2 | 0 | 516 | 516 | 516 | 516 |
| reply: event 1 of 5 | 1 | 0 | 507 | 507 | 507 | 507 |
| reply: event 2 of 5 | 1 | 0 | 941 | 941 | 941 | 941 |
| reply: event 3 of 5 | 1 | 0 | 1,276 | 1,276 | 1,276 | 1,276 |
| reply: event 4 of 5 | 1 | 0 | 1,638 | 1,638 | 1,638 | 1,638 |
| reply: event 5 of 5 | 1 | 0 | 2,069 | 2,069 | 2,069 | 2,069 |
| reply: follow | 30 | 0 | 3,617 | 5,471 | 6,391 | 6,391 |
| reply: free text | 30 | 0 | 8,454 | 12,151 | 13,409 | 13,409 |
| reply: location | 30 | 0 | 5,389 | 8,108 | 10,629 | 10,629 |
| reply: redelivered answer | 1 | 0 | 345 | 345 | 345 | 345 |
| reply: start keyword | 60 | 0 | 5,643 | 8,343 | 12,420 | 12,420 |
| reply: start task | 61 | 0 | 5,470 | 8,747 | 10,699 | 10,699 |
| reply: sticker | 30 | 0 | 4,712 | 7,457 | 9,637 | 9,637 |
| reply: unlinked | 30 | 0 | 4,705 | 6,623 | 7,432 | 7,432 |

### Slow paths, 10 farmers

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| ack: answer date | 20 | 0 | 231 | 644 | 644 | 644 |
| ack: answer number | 40 | 0 | 188 | 410 | 488 | 488 |
| ack: decline autofill | 40 | 0 | 226 | 720 | 911 | 911 |
| ack: failing: confirm | 10 | 0 | 147 | 785 | 785 | 785 |
| ack: failing: date in words (parse) | 10 | 0 | 308 | 363 | 363 | 363 |
| ack: failing: free text (intent) | 10 | 0 | 149 | 553 | 553 | 553 |
| ack: fast: confirm | 10 | 0 | 259 | 491 | 491 | 491 |
| ack: fast: date in words (parse) | 10 | 0 | 66 | 122 | 122 | 122 |
| ack: fast: free text (intent) | 10 | 0 | 398 | 425 | 425 | 425 |
| ack: over timeout: confirm | 10 | 0 | 189 | 448 | 448 | 448 |
| ack: over timeout: date in words (parse) | 10 | 0 | 171 | 488 | 488 | 488 |
| ack: over timeout: free text (intent) | 10 | 0 | 166 | 495 | 495 | 495 |
| ack: slow: confirm | 10 | 0 | 358 | 637 | 637 | 637 |
| ack: slow: date in words (parse) | 10 | 0 | 142 | 627 | 627 | 627 |
| ack: slow: free text (intent) | 10 | 0 | 91 | 565 | 565 | 565 |
| ack: start keyword | 40 | 0 | 108 | 157 | 176 | 176 |
| ack: start task | 40 | 0 | 151 | 1,035 | 1,107 | 1,107 |
| push: failing: diary | 10 | 0 | 6,795 | 7,682 | 7,682 | 7,682 |
| push: fast: diary | 10 | 0 | 4,641 | 5,367 | 5,367 | 5,367 |
| push: over timeout: diary | 10 | 0 | 65,807 | 66,538 | 66,538 | 66,538 |
| push: slow: diary | 10 | 0 | 7,398 | 7,618 | 7,618 | 7,618 |
| reply: answer date | 20 | 0 | 1,735 | 2,395 | 2,395 | 2,395 |
| reply: answer number | 40 | 0 | 1,811 | 2,245 | 2,360 | 2,360 |
| reply: decline autofill | 40 | 0 | 1,889 | 2,417 | 2,429 | 2,429 |
| reply: failing: confirm | 10 | 0 | 2,460 | 3,817 | 3,817 | 3,817 |
| reply: failing: date in words (parse) | 10 | 0 | 5,223 | 5,735 | 5,735 | 5,735 |
| reply: failing: free text (intent) | 10 | 0 | 5,317 | 5,618 | 5,618 | 5,618 |
| reply: fast: confirm | 10 | 0 | 2,513 | 3,089 | 3,089 | 3,089 |
| reply: fast: date in words (parse) | 10 | 0 | 2,132 | 2,722 | 2,722 | 2,722 |
| reply: fast: free text (intent) | 10 | 0 | 1,804 | 1,865 | 1,865 | 1,865 |
| reply: over timeout: confirm | 10 | 0 | 2,620 | 2,887 | 2,887 | 2,887 |
| reply: over timeout: date in words (parse) | 10 | 0 | 22,490 | 23,283 | 23,283 | 23,283 |
| reply: over timeout: free text (intent) | 10 | 0 | 21,969 | 22,610 | 22,610 | 22,610 |
| reply: slow: confirm | 10 | 0 | 2,006 | 2,191 | 2,191 | 2,191 |
| reply: slow: date in words (parse) | 10 | 0 | 5,831 | 7,108 | 7,108 | 7,108 |
| reply: slow: free text (intent) | 10 | 0 | 6,059 | 6,799 | 6,799 | 6,799 |
| reply: start keyword | 40 | 0 | 1,411 | 2,223 | 2,244 | 2,244 |
| reply: start task | 40 | 0 | 1,954 | 2,866 | 2,935 | 2,935 |

### LIFF, 20 farmers

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| GET /line/liff/tasks (LINE token) | 80 | 2 | 9,020 | 14,062 | 15,907 | 15,907 |
| GET /line/liff/tasks (our token) | 80 | 0 | 5,072 | 8,414 | 10,306 | 10,306 |
| POST /auth/line/link | 20 | 20 | 20,165 | 28,441 | 28,441 | 28,441 |
| POST /auth/line/login | 20 | 4 | 20,412 | 24,459 | 24,459 | 24,459 |
| POST /line/liff/tasks/{id}/start | 80 | 0 | 6,344 | 11,950 | 13,429 | 13,429 |

- POST /auth/line/login: HTTP 500 {"detail":"Internal Server Error"}
- POST /auth/line/link: HTTP 409 {"detail":"บัญชี LINE นี้ถูกผูกกับบัญชีผู้ใช้ไปแล้ว"}
- POST /auth/line/link: HTTP 500 {"detail":"Internal Server Error"}
- GET /line/liff/tasks (LINE token): HTTP 500 {"detail":"Internal Server Error"}

### Cron, 100 farmers

Recipient counts are messages across 3 tasks. Each overlap line shows what both runs sent together.

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| POST /service/notifications (1 users) | 1 | 0 | 295 | 295 | 295 | 295 |
| POST /service/notifications (100 users) | 1 | 0 | 294 | 294 | 294 | 294 |
| pause-idle-conversations | 1 | 0 | 61 | 61 | 61 | 61 |
| recurrence | 1 | 0 | 76 | 76 | 76 | 76 |
| reminders, LINE failing | 1 | 0 | 1,514 | 1,514 | 1,514 | 1,514 |
| reminders, already sent | 1 | 0 | 197 | 197 | 197 | 197 |
| reminders, overlap A | 1 | 0 | 4,291 | 4,291 | 4,291 | 4,291 |
| reminders, overlap B | 1 | 0 | 4,258 | 4,258 | 4,258 | 4,258 |
| reminders, retry | 1 | 0 | 1,439 | 1,439 | 1,439 | 1,439 |

- reminders, LINE failing: 3 multicast calls, 300 recipients
- reminders, retry: 3 multicast calls, 300 recipients
- reminders, already sent: 0 multicast calls, 0 recipients
- reminders, overlap B: 6 multicast calls, 600 recipients
- reminders, overlap A: 6 multicast calls, 600 recipients

### Cron, 600 farmers

Recipient counts are messages across 3 tasks. Each overlap line shows what both runs sent together.

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| POST /service/notifications (1 users) | 1 | 0 | 244 | 244 | 244 | 244 |
| POST /service/notifications (100 users) | 1 | 0 | 246 | 246 | 246 | 246 |
| POST /service/notifications (600 users) | 1 | 0 | 481 | 481 | 481 | 481 |
| pause-idle-conversations | 1 | 0 | 27 | 27 | 27 | 27 |
| recurrence | 1 | 0 | 46 | 46 | 46 | 46 |
| reminders, LINE failing | 1 | 0 | 2,093 | 2,093 | 2,093 | 2,093 |
| reminders, already sent | 1 | 0 | 152 | 152 | 152 | 152 |
| reminders, overlap A | 1 | 0 | 7,767 | 7,767 | 7,767 | 7,767 |
| reminders, overlap B | 1 | 0 | 7,765 | 7,765 | 7,765 | 7,765 |
| reminders, retry | 1 | 0 | 2,792 | 2,792 | 2,792 | 2,792 |

- reminders, LINE failing: 6 multicast calls, 1800 recipients
- reminders, retry: 6 multicast calls, 1800 recipients
- reminders, already sent: 0 multicast calls, 0 recipients
- reminders, overlap A: 12 multicast calls, 3600 recipients
- reminders, overlap B: 12 multicast calls, 3600 recipients

### Cron, 2,000 farmers

Recipient counts are messages across 3 tasks. Each overlap line shows what both runs sent together.

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| POST /service/notifications (1 users) | 1 | 0 | 228 | 228 | 228 | 228 |
| POST /service/notifications (100 users) | 1 | 0 | 233 | 233 | 233 | 233 |
| POST /service/notifications (2000 users) | 1 | 0 | 972 | 972 | 972 | 972 |
| pause-idle-conversations | 1 | 0 | 28 | 28 | 28 | 28 |
| recurrence | 1 | 0 | 38 | 38 | 38 | 38 |
| reminders, LINE failing | 1 | 0 | 3,221 | 3,221 | 3,221 | 3,221 |
| reminders, already sent | 1 | 0 | 183 | 183 | 183 | 183 |
| reminders, overlap A | 1 | 0 | 14,712 | 14,712 | 14,712 | 14,712 |
| reminders, overlap B | 1 | 0 | 14,547 | 14,547 | 14,547 | 14,547 |
| reminders, retry | 1 | 0 | 3,091 | 3,091 | 3,091 | 3,091 |

- reminders, LINE failing: 12 multicast calls, 6000 recipients
- reminders, retry: 12 multicast calls, 6000 recipients
- reminders, already sent: 0 multicast calls, 0 recipients
- reminders, overlap B: 24 multicast calls, 12000 recipients
- reminders, overlap A: 24 multicast calls, 12000 recipients

### Experiment: cached SSL context, chat, 30 farmers

The 3 confirms and 7 diaries slow or missing here coincide with a ~38 s stall, consistent with F2 (not confirmed).

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| ack: 5 events | 1 | 0 | 18 | 18 | 18 | 18 |
| ack: answer date | 61 | 0 | 136 | 243 | 257 | 257 |
| ack: answer number | 61 | 0 | 151 | 332 | 437 | 437 |
| ack: confirm | 60 | 0 | 108 | 554 | 625 | 625 |
| ack: decline autofill | 20 | 0 | 87 | 195 | 195 | 195 |
| ack: double confirm | 2 | 0 | 27 | 27 | 27 | 27 |
| ack: follow | 30 | 0 | 51 | 161 | 162 | 162 |
| ack: free text | 30 | 0 | 85 | 639 | 658 | 658 |
| ack: location | 30 | 0 | 57 | 117 | 146 | 146 |
| ack: redelivered answer | 1 | 0 | 15 | 15 | 15 | 15 |
| ack: start keyword | 60 | 0 | 291 | 415 | 6,539 | 6,539 |
| ack: start task | 61 | 0 | 118 | 225 | 240 | 240 |
| ack: sticker | 30 | 0 | 62 | 106 | 118 | 118 |
| ack: unlinked | 30 | 0 | 37 | 115 | 117 | 117 |
| confirm: not saved | 0 | 13 | 0 | 0 | 0 | 0 |
| push: diary | 40 | 7 | 2,812 | 39,952 | 39,969 | 39,969 |
| reply: answer date | 61 | 0 | 1,153 | 1,966 | 2,428 | 2,428 |
| reply: answer number | 61 | 0 | 941 | 2,184 | 2,373 | 2,373 |
| reply: confirm | 57 | 3 | 1,481 | 37,956 | 38,242 | 38,242 |
| reply: decline autofill | 20 | 0 | 808 | 1,830 | 1,830 | 1,830 |
| reply: double confirm | 2 | 0 | 339 | 339 | 339 | 339 |
| reply: event 1 of 5 | 1 | 0 | 262 | 262 | 262 | 262 |
| reply: event 2 of 5 | 1 | 0 | 477 | 477 | 477 | 477 |
| reply: event 3 of 5 | 1 | 0 | 718 | 718 | 718 | 718 |
| reply: event 4 of 5 | 1 | 0 | 1,100 | 1,100 | 1,100 | 1,100 |
| reply: event 5 of 5 | 1 | 0 | 1,328 | 1,328 | 1,328 | 1,328 |
| reply: follow | 30 | 0 | 320 | 661 | 667 | 667 |
| reply: free text | 30 | 0 | 1,831 | 2,345 | 2,359 | 2,359 |
| reply: location | 30 | 0 | 406 | 742 | 760 | 760 |
| reply: redelivered answer | 1 | 0 | 268 | 268 | 268 | 268 |
| reply: start keyword | 60 | 0 | 1,487 | 2,729 | 8,493 | 8,493 |
| reply: start task | 61 | 0 | 1,104 | 2,292 | 2,919 | 2,919 |
| reply: sticker | 30 | 0 | 402 | 530 | 541 | 541 |
| reply: unlinked | 30 | 0 | 384 | 580 | 582 | 582 |

### Experiment: cached SSL context, LIFF, 20 farmers

| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| GET /line/liff/tasks (LINE token) | 100 | 0 | 840 | 1,559 | 1,839 | 1,839 |
| GET /line/liff/tasks (our token) | 100 | 0 | 559 | 879 | 1,106 | 1,106 |
| POST /auth/line/link | 20 | 20 | 2,390 | 3,496 | 3,496 | 3,496 |
| POST /auth/line/login | 20 | 0 | 1,228 | 1,514 | 1,514 | 1,514 |
| POST /line/liff/tasks/{id}/start | 100 | 0 | 1,082 | 1,673 | 1,743 | 1,743 |

- POST /auth/line/link: HTTP 409 {"detail":"บัญชี LINE นี้ถูกผูกกับบัญชีผู้ใช้ไปแล้ว"}
