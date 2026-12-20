# governance

| check | expected |
|---|---|
| `apply 1234` as the default `propose` actor, governed writes on | reply says apply `requires 'write'`; no receipt created |
| same text, governed writes at default | still refused |
| 把需求 R-1 的负责人改成 张三 with no Base configured | run `failed`; reply names `OSTAG_AUTO_BASE_DEFAULT_BASE_TOKEN`; nothing written |

BLOCKED: propose -> approve -> apply against a real Feishu Base / GitHub / GitLab (needs `lark-cli` / `gh` sessions). The unit suite exercises it with fakes under `ci-gates`.
