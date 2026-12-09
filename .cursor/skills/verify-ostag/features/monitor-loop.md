# monitor-loop

A real `ostag run` with the reporter env (`OSTAG_MONITOR_ENABLED`, instance `local-c`, central URL = the loopback monitor) writes the run ledger; `ostag monitor reporter run-once` tails it and posts signed events.

| check | expected |
|---|---|
| `run-once` | `flushed` > 0, `pending_events` 0, no `last_error` |
| `reporter status` | enabled, instance `local-c`, no pending events, 0 errors |
| central board (admin token) | a card with the run id, status `done`, instance `local-c`, title contains the request |
| `/v1/instances` | lists `local-c` |
| second `run-once` | no duplicate card |
