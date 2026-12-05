# Load-test runs

Every run of `locustfile.py`, newest last, written by `runlog.py`. Each links to its per-route numbers.

| When (UTC) | Scenario | Target | Commit | Users | Time | Requests | Failed | req/s | p50 | p95 | p99 | Details | Note |
|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| 2026-12-02 11:17 | smoke | backend-hub-two.vercel.app | 1059bd3 | 4 Farmer, 1 Admin | 56s | 101 | 0 | 1.8 | 410 | 580 | 920 | [2026-12-02T111754Z](2026-12-02T111754Z.md) | production, first run (docker) |
| 2026-12-02 11:28 | normal day | backend-hub-two.vercel.app | 66ab912 | 45 Farmer, 5 HubCollector, 5 Processor, 5 Researcher, 5 Admin | 9m32s | 13,678 | 0 | 23.9 | 390 | 570 | 790 | [2026-12-02T112823Z](2026-12-02T112823Z.md) | production (docker) |
| 2026-12-02 11:40 | researcher heavy | backend-hub-two.vercel.app | bae675b | 46 Farmer, 5 HubCollector, 5 Processor, 9 Researcher, 5 Admin | 9m32s | 14,286 | 0 | 25.0 | 390 | 580 | 890 | [2026-12-02T114015Z](2026-12-02T114015Z.md) | production (docker) |
| 2026-12-02 11:57 | cold start | backend-hub-two.vercel.app | f473671 | 1 curl | idle 16m | 3 | 0 | - | 21,332 (1st) | - | - | [2026-12-02T115722Z](2026-12-02T115722Z.md) | first /health after 16 min idle; then 503, 372 ms |
