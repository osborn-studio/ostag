# work-monitor

Central service `ostag.work_monitor.server:app` on 127.0.0.1:18841, `--workers 1`, SQLite in `$RUN_DIR/data`. Instance requests are HMAC-signed (`X-OStag-Instance/Timestamp/Nonce/Signature`; canonical string `v1\nPOST\n<path>\n<instance>\n<ts>\n<nonce>\n<sha256(body)>`; 300 s skew; nonce single-use). Humans send `Authorization: Bearer <token>`.

| check | expected |
|---|---|
| `/healthz` | 200 `{"status":"ok"}` |
| unsigned / wrong secret / body changed after signing / 1 h old timestamp | 401 |
| valid event, then the same nonce again | accepted, then 401 |
| event naming another instance than the signer | 422 |
| 2 MiB body | 4xx or closed connection; `/healthz` still 200 |
| board: no token / unknown token / unbound human | 401 / 401 / 403 |
| board: bound member | 200, both instances' tasks, titles intact |
| task detail: known / unknown / no token | 200 / 404 / 401 |
| instances | lists local-a, local-b |
| `/v1/report?scope=team`: member / admin / no token | 403 / 200 / 401 |
| `/v1/report.html` as admin | 200, text/html, no inline script |
| `POST /v1/commands/poll` signed / wrong secret / unsigned | `{"commands":[]}` / 401 / 401 |
| `monitor access list` | alice member, boss admin |
| restart the service | board unchanged; old nonce still 401 |
| `revoke-instance`, again, `bind-instance` | binding gone; second revoke refused ("not found"); binding restored |
