# monitor-loop

A real `ostag run` with the reporter env (`OSTAG_MONITOR_ENABLED`, instance `local-c`, central URL = the loopback monitor) writes the run ledger; `ostag monitor reporter run-once` tails it and posts signed events.

| check | expected |
|---|---|
| `run-once` | `flushed` > 0, `pending_events` 0, no `last_error` |
| `reporter status` | enabled, instance `local-c`, no pending events, 0 errors |
| central board (admin token, `?page_size=100`) | a card with the run id, status `done`, instance `local-c`, title contains the request |
| `/v1/instances` | lists `local-c` |
| second `run-once` | no duplicate card |

The board paginates (`/v1/board`, default `page_size` 6, cards ordered by task id). In a full `session.sh` run the reporter also forwards the earlier `cli` / `governance` runs from the shared ledger, so the loop run's card can fall off page 1; the board is therefore read with `page_size=100`.
