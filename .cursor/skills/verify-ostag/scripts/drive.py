#!/usr/bin/env python3
"""Drive ostag (OS Tag: the self-hosted control plane for human-agent collaboration) the way its CI, its operators and its chat users do, in the isolated namespace.

features: ci-gates cli governance meeting work-monitor monitor-loop blocked   (default: all)
Results: PASS / FAIL (a real defect, reported not fixed) / BLOCKED (needs a real service or a tool this box lacks). Exit 1 if any FAIL or BLOCKED.
Everything is synthetic: mock backend, example events, a synthetic meeting fixture, a loopback work monitor with made-up secrets and tokens.
Evidence (results.json, one log per command) goes to $EVIDENCE_ROOT/<timestamp>/ and survives cleanup.
"""
import hashlib, hmac, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request, uuid
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get("VERIFY_ROOT", "/tmp/verify-ostag"))
RUN, LOGS, WORK = ROOT / "run", ROOT / "logs", ROOT / "work"
CLI_DIR = RUN / "cli"
EVID = Path(os.environ["EVIDENCE_DIR"]) if os.environ.get("EVIDENCE_DIR") else Path(os.environ.get("EVIDENCE_ROOT", ROOT / "evidence")) / time.strftime("%Y%m%d-%H%M%S")
NS_FAILURES = ROOT / "ns-failures.txt"
EVID.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("MONITOR_PORT", 18841))
BASE = f"http://127.0.0.1:{PORT}"
SECRET = {"local-a": "synthetic-secret-instance-a", "local-b": "synthetic-secret-instance-b", "local-c": "synthetic-secret-instance-c"}
MEMBER, ADMIN, UNBOUND = "synthetic-token-alice-member", "synthetic-token-boss-admin", "synthetic-token-mallory-unbound"
DB = str(RUN / "data" / "work_monitor.sqlite3")

BASE_ENV = {"PATH": os.environ["PATH"], "HOME": str(RUN / "home"), "TMPDIR": str(RUN / "home" / "tmp"),
            "OSTAG_BACKEND": "mock", "OSTAG_SKIP_OSSTACK_CROSS_REPO_SMOKE": "1",
            "UV_OFFLINE": "1", "UV_PROJECT_ENVIRONMENT": str(WORK / ".venv"), "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", ""),
            "UV_PYTHON_INSTALL_DIR": os.environ.get("UV_PYTHON_INSTALL_DIR", "")}
(RUN / "home" / "tmp").mkdir(parents=True, exist_ok=True)

results = []
def rec(feat, name, status, detail=""):
    results.append({"feature": feat, "name": name, "status": status, "detail": detail})
    print(f"{status:8} [{feat}] {name}" + (f"  -- {detail}" if detail and status != "PASS" else ""), flush=True)
def check(feat, name, cond, detail=""):
    rec(feat, name, "PASS" if cond else "FAIL", "" if cond else str(detail)[:500]); return bool(cond)
def blocked(feat, name, why): rec(feat, name, "BLOCKED", why)

def run(cmd, cwd, name, timeout=900, env=None, shell=False):
    t = time.time()
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env={**BASE_ENV, **(env or {})}, timeout=timeout, shell=shell)
    out = r.stdout + r.stderr
    (EVID / f"{name}.log").write_text(out)
    return r.returncode, out, time.time() - t

def ostag(args, name, env=None, cwd=None):
    return run(["ostag", *args], cwd or CLI_DIR, name, env=env)

def jload(text):
    try: return json.loads(text)
    except Exception: return None

# ---------------------------------------------------------------- HTTP against the work monitor
def req(method, path, body=None, headers=None):
    r = urllib.request.Request(BASE + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=30) as x: return x.status, dict(x.headers), x.read()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read()
    except urllib.error.URLError as e: return 0, {}, str(e.reason).encode()

def signed(path, body, inst, secret=None, nonce=None, ts=None):
    ts = str(ts if ts is not None else int(time.time())); nonce = nonce or uuid.uuid4().hex
    canon = "\n".join(("v1", "POST", path, inst, ts, nonce, hashlib.sha256(body).hexdigest())).encode()
    sig = hmac.new((secret or SECRET[inst]).encode(), canon, hashlib.sha256).hexdigest()
    return {"X-OStag-Instance": inst, "X-OStag-Timestamp": ts, "X-OStag-Nonce": nonce, "X-OStag-Signature": sig, "content-type": "application/json"}

def post_events(events, inst, **kw):
    body = json.dumps({"events": events}).encode()
    return req("POST", "/v1/events", body, signed("/v1/events", body, inst, **kw))

def event(inst, seq, task_id=None, heartbeat=False, status="running", title=None):
    tid = task_id or f"task-{inst}"
    return {"event_id": f"event-{inst}-{seq}", "instance_id": inst, "sequence": seq,
            "kind": "instance.heartbeat" if heartbeat else "task.started", "occurred_at": "2026-07-13T00:00:00+00:00",
            "task": None if heartbeat else {"task_id": tid, "title": title or f"Task from {inst}", "project": "verify", "status": status, "agent": "codex",
                                            "progress": 20, "duration_seconds": 2, "summary": "fixture", "error_class": None, "evidence_ref": "fixture:x", "version": 1},
            "per_task_capabilities": {tid: ["pause"]} if heartbeat else {}}

def human(path, token=None, method="GET", body=None):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    if body is not None: h["content-type"] = "application/json"
    s, hd, b = req(method, path, body, h)
    return s, hd, b, jload(b.decode("utf-8", "replace"))

def tasks_of(board):
    cards = (board or {}).get("cards", []) if isinstance(board, dict) else []
    return {c.get("task_id"): c for c in cards}

# ================================================================= ci-gates
def f_ci_gates():
    F = "ci-gates"
    py = WORK / ".venv" / "bin" / "python"
    v = run([str(py), "--version"], WORK, "python-version")[1].strip()
    check(F, "product venv is Python 3.11 (ostag-ci.yml pins 3.11)", v.startswith("Python 3.11"), v)
    rc, out, _ = run([str(py), "-m", "compileall", "-q", "ostag"], WORK, "compileall")
    check(F, "compileall ostag", rc == 0, out[-300:])
    rc, out, _ = run([str(py), "-m", "ruff", "check", "ostag", "tests"], WORK, "ruff")
    check(F, "ruff check ostag tests", rc == 0 and "All checks passed" in out, out[-400:])

    rc, out, _ = run([str(py), "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"], WORK, "collect")
    collected = set(re.findall(r"^(tests/test_[^:]*\.py)::", out, re.M))
    on_disk = {f"tests/{p.name}" for p in (WORK / "tests").glob("test_*.py")}
    check(F, f"pytest collection succeeds and every tests/test_*.py module is collected ({len(on_disk)} modules)", rc == 0 and on_disk and not (on_disk - collected), f"rc={rc} missing={sorted(on_disk - collected)[:5]}")

    deselect = []
    if shutil.which("docker") is None:
        for t in ("test_default_compose_uses_named_volume_and_nonroot_image", "test_production_override_uses_explicit_host_path"):
            deselect.append(f"tests/test_work_monitor_container_deploy.py::{t}")
            blocked(F, f"tests/test_work_monitor_container_deploy.py::{t}", "needs the docker CLI (`docker compose config`); not installed here, and the namespace has no network")
    if shutil.which("sqlite3") is None:
        t = "tests/test_copilot_relay_deploy.py::test_legacy_migration_is_once_only_and_preserves_audit_rows"
        deselect.append(t)
        blocked(F, t, "deploy/copilot-relay/migrate-legacy-instance.sh shells out to the sqlite3 CLI; not installed here (CI apt-installs it)")
    cmd = [str(py), "-m", "pytest", "-vv", "-p", "no:cacheprovider", "-o", "faulthandler_timeout=60", *[a for d in deselect for a in ("--deselect", d)]]
    rc, out, secs = run(cmd, WORK, "pytest-full", timeout=2400)
    m = re.search(r"=+ (.*?) in ([\d.]+)s", out.strip().splitlines()[-1] if out.strip() else "")
    tally = dict((k, int(n)) for n, k in re.findall(r"(\d+) (passed|failed|skipped|error|errors|deselected)", m.group(1))) if m else {}
    failed = [l for l in out.splitlines() if l.startswith(("FAILED ", "ERROR "))]
    full = rc == 0 and bool(m) and not tally.get("failed") and not tally.get("errors") and not tally.get("error") and tally.get("passed", 0) > 5000
    label = f"full pytest suite: {tally.get('passed', '?')} passed, {tally.get('skipped', 0)} skipped, {tally.get('failed', 0)} failed"
    if full:
        check(F, label, True)
        NS_FAILURES.write_text("")
    elif m and failed and tally.get("passed", 0) > 5000:
        ids = [l.split(" ", 1)[1].split(" - ")[0] for l in failed]
        NS_FAILURES.write_text("\n".join(ids) + "\n")
        blocked(F, label + " inside the namespace", f"{len(ids)} tests fail here; they are rerun OUTSIDE the namespace by `drive.py --host-rerun` (session.sh does it). Known cause: ostag.core.maintenance_seal requires every path ancestor to be owned by root or the euid, and a uid-mapped namespace shows real root as nobody (no newuidmap on this box)")
    else:
        check(F, label, False, f"rc={rc} tally={tally} first failures: {failed[:3]}")

    sh = lambda name, cmd, **kw: run(["bash", "-c", cmd], WORK, name, **kw)
    rc, out, _ = sh("work-monitor-smoke", "scripts/work_monitor_smoke.sh")
    check(F, "scripts/work_monitor_smoke.sh", rc == 0 and re.search(r"\b1 passed", out), out[-300:])
    rc, out, _ = sh("secret-hygiene", "scripts/secret_hygiene_check.sh")
    rep = jload((WORK / "release" / "secret-hygiene.json").read_text()) if (WORK / "release" / "secret-hygiene.json").exists() else None
    check(F, "scripts/secret_hygiene_check.sh (own scanner over source, docs, deploy, release)", rc == 0 and rep is not None, out[-300:])
    rc, out, _ = sh("launchd-plist", "p=$(scripts/render_launchd_plist.sh) && test -f \"$p\" && rg -q \"$PWD\" \"$p\" && rg -q ostag.main \"$p\" && rg -q -- --live \"$p\"")
    check(F, "render_launchd_plist.sh renders a plist that points at this checkout and ostag.main --live", rc == 0, out[-300:])
    blocked(F, "scripts/copilot_relay_smoke.sh (two-device relay smoke)", "needs a sibling checkout of osstack-copilot-session (OSSTACK_COPILOT_REPO); not part of this repo") if not os.environ.get("OSSTACK_COPILOT_REPO") else None

    # credential-gated evidence: the scripts must fail closed with a machine-readable blocked record (what deploy_preflight.sh asserts)
    rc, out, _ = sh("live-validation-record", "scripts/live_validation_record.sh feishu >/dev/null; rc=$?; rg -q 'blocked_missing_credentials' release/live-validation-feishu.md; exit $((rc + $?))")
    check(F, "live_validation_record.sh feishu without credentials records blocked_missing_credentials (fail-closed)", rc == 0, out[-300:])
    rc, out, _ = sh("live-validation-gate", "scripts/validate_live_validation_record.sh feishu")
    check(F, "validate_live_validation_record.sh refuses a credential-less record with exit 3", rc == 3, f"rc={rc} {out[-200:]}")
    fx = WORK / "release" / "live-validation-gate-fixture"; fx.mkdir(parents=True, exist_ok=True)
    (fx / "audit.log").write_text('{"status": "ok", "event_id": "evt_ci_live_validation"}\n'); (fx / "transcript.txt").write_text("OS Tag replied in the Feishu test group.\n")
    rec_md = fx / "live-validation-feishu-pass.md"
    rec_md.write_text(f"""# OS Tag Live Validation Record

- Platform: `feishu`
- Generated at: `2026-06-28T00:00:00Z`
- App id prefix: `ci_test...`
- Doctor exit code: `0`
- Status: `manual_group_validation_passed`

## Manual Group Test

- Test chat id: oc_ci_live_validation
- Incoming message id: om_ci_live_validation
- Backend: mock
- Audit log path: {fx / 'audit.log'}
- Audit timestamp: 2026-06-28T00:00:01Z
- Result: pass
- Screenshot/transcript: {fx / 'transcript.txt'}
""")
    rc, out, _ = sh("live-validation-fixture", f"scripts/validate_live_validation_record.sh feishu {rec_md}")
    check(F, "validate_live_validation_record.sh accepts a well-formed synthetic pass record (ostag-ci's gate fixture)", rc == 0 and "live validation record passed" in out, out[-300:])
    for plat in ("feishu", "dingtalk", "github", "gitlab"):
        rc, out, _ = sh(f"connector-live-{plat}", f"scripts/connector_live_smoke.sh {plat}")
        art = WORK / "release" / f"connector-live-{plat}.json"
        d = jload(art.read_text()) if art.exists() else None
        check(F, f"connector_live_smoke.sh {plat} without credentials exits 3 with a blocked artifact (fail-closed)", rc == 3 and d and d.get("status") == "blocked" and d.get("read_ready") is False and d.get("write_ready") is False, f"rc={rc} {d and d.get('status')}")
        blocked(F, f"live connector read/write smoke for {plat}", "needs real platform credentials and network")
    for plat in ("github", "gitlab"):
        rc, out, _ = sh(f"provider-evidence-{plat}", f"scripts/provider_evidence_live_smoke.sh {plat}")
        art = WORK / "release" / f"provider-evidence-{plat}.json"
        d = jload(art.read_text()) if art.exists() else None
        check(F, f"provider_evidence_live_smoke.sh {plat} without a change number exits 3 with a blocked artifact", rc == 3 and d and d.get("status") == "blocked", f"rc={rc} {d}")
    rc, out, _ = sh("mfs-record", "scripts/mfs_validation_record.sh >/dev/null && rg -q 'blocked_mfs_disabled' release/mfs-validation.md")
    check(F, "mfs_validation_record.sh records blocked_mfs_disabled while MFS is off", rc == 0, out[-200:])

# ================================================================= cli
EXAMPLES = {"feishu": "feishu_event.json", "lark": "lark_event.json", "slack": "slack_event.json", "dingtalk": "dingtalk_event.json"}
def f_cli():
    F = "cli"
    CLI_DIR.mkdir(parents=True, exist_ok=True)
    ex = WORK / "examples"
    for plat, fn in EXAMPLES.items():
        rc, out, _ = ostag(["--platform", plat, "--dry-run", "--event", str(ex / fn)], f"dryrun-{plat}")
        check(F, f"{plat}: example event, dry-run, mock backend answers with the platform and channel", rc == 0 and "OS Tag mock reply" in out and f"当前平台：{plat}" in out, out[-300:])
    rc, out, _ = ostag(["--platform", "feishu", "--dry-run", "--event", str(ex / "feishu_event.json"), "--doctor"], "doctor")
    oks = re.findall(r"^\[ok\] (\w+)", out, re.M)
    check(F, "--doctor: every check is [ok] (python, safety, audit_log, backend, adapter, event_file)", rc == 0 and not re.search(r"^\[(fail|warn|error)", out, re.M | re.I) and {"python", "safety", "audit_log", "backend", "adapter"} <= set(oks), out[-400:])
    (CLI_DIR / "bad.json").write_text("{not json")
    rc, out, _ = ostag(["--platform", "feishu", "--dry-run", "--event", str(CLI_DIR / "bad.json")], "dryrun-bad-event")
    check(F, "a malformed event file does not produce a reply (non-zero exit)", rc != 0 and "OS Tag mock reply" not in out, f"rc={rc}")

    text = f"Summarize the launch blockers {uuid.uuid4().hex[:6]}"
    rc, out, _ = ostag(["run", "--platform", "feishu", "--chat", "oc_demo", "--text", text, "--json"], "run")
    d = jload(out) or {}
    r = d.get("run", {})
    run_id = r.get("run_id", "")
    check(F, "run: a run is admitted, executed by mock and succeeds, with a reply that quotes the request", rc == 0 and r.get("status") == "succeeded" and r.get("executor_id") == "mock" and text in d.get("reply", ""), out[-300:])
    rc, out, _ = ostag(["runs", "list", "--json"], "runs-list")
    check(F, "runs list contains the run", run_id and any(x.get("run_id") == run_id for x in (jload(out) or [])), out[-200:])
    rc, out, _ = ostag(["status", "--run", run_id], "status")
    check(F, "status --run shows the run as succeeded", rc == 0 and run_id in out and "succeeded" in out, out[-200:])
    rc, out, _ = ostag(["ledger", "export", "--run", run_id], "ledger")
    evs = jload(out) or []
    kinds = [e.get("event_type") for e in evs]
    check(F, "ledger export: run_created first, 5 events, all for this run, ids unique", len(evs) == 5 and kinds[0] == "run_created" and len({e.get("event_id") for e in evs}) == 5, f"{kinds}")
    rc, out, _ = ostag(["context", "export", "--run", run_id], "context")
    c = jload(out) or {}
    cp = c.get("context_packet", {})
    check(F, "context export: packet cites the source message, records mock backend, writes off, carries a hash", cp.get("run_id") == run_id and any(x.startswith("feishu://oc_demo/") for x in cp.get("citations", [])) and cp.get("policy_constraints", {}).get("backend") == "mock"
          and cp.get("policy_constraints", {}).get("apply_enabled") is False and bool(c.get("hash")), out[-300:])
    rc, out, _ = ostag(["receipts", "list", "--pending", "--json"], "receipts")
    check(F, "a plain chat run leaves no pending write receipts", rc == 0 and jload(out) == [], out[-200:])
    rc, out, _ = ostag(["followups", "list", "--json"], "followups")
    check(F, "followups list is valid JSON and empty", rc == 0 and jload(out) == [], out[-200:])
    rc, out, _ = ostag(["connector", "list", "--json"], "connectors")
    cons = jload(out) or []
    plats = {c.get("platform") for c in cons}
    chat_apply = [c.get("platform") for c in cons if c.get("connector") == "chat" and c.get("capabilities", {}).get("can_apply_action")]
    risky = [(c.get("platform"), c.get("connector"), k) for c in cons for k, v in c.get("capabilities", {}).items() if v is True and k.startswith(("can_merge", "can_close", "can_delete"))]
    check(F, "connector list covers all six platforms; chat connectors cannot apply actions; no connector may merge, close or delete", {"feishu", "lark", "slack", "dingtalk", "github", "gitlab"} <= plats and not chat_apply and not risky, f"{plats} chat_apply={chat_apply} risky={risky}")
    rc, out, _ = ostag(["executor", "list", "--json"], "executors")
    exs = jload(out) or []
    by = {e.get("executorId"): e for e in exs}
    check(F, "executor list: the CLI executors are disabled and non-conformant while their command is missing (never silently activated; exit code is not asserted)", bool(exs) and {"claude_cli", "codex_cli", "kimi_cli"} <= set(by)
          and all(e.get("activation") == "disabled" and e.get("conformant") is False for e in by.values()), f"{[(k, e.get('activation'), e.get('conformant')) for k, e in by.items()]}")
    rc, out, _ = ostag(["budget", "status", "--platform", "feishu", "--chat", "oc_demo", "--json"], "budget")
    b = jload(out) or {}
    check(F, "budget status: unlimited by default, the mock run cost nothing", b.get("unlimited") is True and b.get("run_cost") == 0 and b.get("spent_today") == 0, out[-200:])
    rc, out, _ = ostag(["audit", "export", "--json"], "audit")
    a = jload(out) or {}
    check(F, "audit export lists the run with its actor and context packet", any(x.get("run_id") == run_id for x in a.get("runs", [])), out[-200:])
    rc, out, _ = ostag(["channel", "policy", "set", "--platform", "feishu", "--chat", "oc_policy", "--grant", "ou_alice:write", "--daily-cost-budget", "5", "--json"], "policy-set")
    rc2, out2, _ = ostag(["channel", "policy", "show", "--platform", "feishu", "--chat", "oc_policy", "--json"], "policy-show")
    ch = (jload(out2) or {}).get("channel", {})
    check(F, "channel policy set then show round-trips the grant and the budget", rc == 0 and rc2 == 0 and "ou_alice:write" in json.dumps(ch.get("actor_permissions")) and ch.get("daily_cost_budget") in (5, 5.0), out2[-300:])
    rc, out, _ = ostag(["channel", "policy", "show", "--platform", "feishu", "--chat", "oc_other", "--json"], "policy-show-other")
    check(F, "the grant did not leak to another channel", "ou_alice" not in out, out[-200:])

    # feishu-inbox unknown (main, PR #39): read-only listing of unconfirmed Feishu WebSocket dispatches
    inbox_dir = CLI_DIR / "inbox-probe"; (inbox_dir / "logs").mkdir(parents=True, exist_ok=True)
    rc, out, _ = ostag(["feishu-inbox", "unknown", "--json"], "inbox-no-app-id", cwd=inbox_dir)
    check(F, "feishu-inbox unknown without FEISHU_APP_ID is refused (exit 1, 'FEISHU_APP_ID is required')", rc == 1 and "FEISHU_APP_ID is required" in out, f"rc={rc} {out[-200:]}")
    rc, out, _ = ostag(["feishu-inbox", "unknown", "--json"], "inbox-no-db", cwd=inbox_dir, env={"FEISHU_APP_ID": "cli_synthetic"})
    check(F, "feishu-inbox unknown with an app id and no inbox file lists nothing ({'unknown': []}) and creates no file", rc == 0 and jload(out) == {"unknown": []} and not (inbox_dir / "logs" / "feishu-inbox.sqlite3").exists(), f"rc={rc} {out[-200:]}")
    import sqlite3
    dbp = inbox_dir / "logs" / "feishu-inbox.sqlite3"
    with sqlite3.connect(dbp) as db:
        db.execute("CREATE TABLE inbox (id INTEGER PRIMARY KEY AUTOINCREMENT, app TEXT NOT NULL, tenant TEXT NOT NULL, event_id TEXT NOT NULL, message_id TEXT NOT NULL, payload TEXT, state TEXT NOT NULL DEFAULT 'pending', received INTEGER NOT NULL DEFAULT (unixepoch()), UNIQUE(app, tenant, event_id), UNIQUE(app, tenant, message_id))")
        db.executemany("INSERT INTO inbox(app,tenant,event_id,message_id,payload,state) VALUES(?,?,?,?,?,?)", [
            ("cli_synthetic", "t1", "ev_unknown", "om_unknown", None, "unknown"),
            ("cli_synthetic", "t1", "ev_handled", "om_handled", None, "handled"),
            ("cli_other_app", "t1", "ev_other_app", "om_other_app", None, "unknown"),
            ("cli_synthetic", "t1", "ev_pending", "om_pending", "{}", "pending"),
        ])
    dbp.chmod(0o600)
    before = hashlib.sha256(dbp.read_bytes()).hexdigest()
    rc, out, _ = ostag(["feishu-inbox", "unknown", "--json"], "inbox-rows", cwd=inbox_dir, env={"FEISHU_APP_ID": "cli_synthetic"})
    rows = (jload(out) or {}).get("unknown")
    ids = [x.get("event_id") for x in rows] if isinstance(rows, list) else None
    check(F, "feishu-inbox unknown lists only this app's unknown dispatches (not handled, pending or another app's), metadata only", rc == 0 and ids == ["ev_unknown"] and "payload" not in rows[0], f"rc={rc} {out[-300:]}")
    check(F, "feishu-inbox unknown did not modify the inbox file (read-only, no replay)", hashlib.sha256(dbp.read_bytes()).hexdigest() == before, "inbox file changed")
    dbp.chmod(0o644)
    rc, out, _ = ostag(["feishu-inbox", "unknown", "--json"], "inbox-not-private", cwd=inbox_dir, env={"FEISHU_APP_ID": "cli_synthetic"})
    check(F, "feishu-inbox unknown refuses an inbox file that is not private (mode 0644): exit 1, 'Feishu inbox unavailable'", rc == 1 and "Feishu inbox unavailable" in out, f"rc={rc} {out[-200:]}")
    dbp.chmod(0o600)

# ================================================================= governance
def f_governance():
    F = "governance"
    env = {"OSTAG_GOVERNED_WRITES": "true"}
    rc, out, _ = ostag(["run", "--platform", "feishu", "--chat", "oc_gov", "--text", "apply 1234", "--json"], "gov-apply-denied", env=env)
    d = jload(out) or {}
    check(F, "a propose-level actor cannot `apply`: refused, naming the missing 'write' level", "requires 'write'" in d.get("reply", ""), out[-300:])
    rc, out, _ = ostag(["receipts", "list", "--pending", "--json"], "gov-receipts", env=env)
    check(F, "the refused apply created no receipt", jload(out) == [], out[-200:])
    rc, out, _ = ostag(["run", "--platform", "feishu", "--chat", "oc_gov", "--text", "把需求 R-1 的负责人改成 张三", "--json"], "gov-requirement-op", env=env)
    d = jload(out) or {}
    check(F, "a requirement write without a configured Base fails closed and says what to configure (nothing is written)", d.get("run", {}).get("status") == "failed" and "OSTAG_AUTO_BASE_DEFAULT_BASE_TOKEN" in d.get("reply", ""), out[-300:])
    rc, out, _ = ostag(["run", "--platform", "feishu", "--chat", "oc_gov", "--text", "apply 1234", "--json"], "gov-apply-denied-default")
    check(F, "the same apply is refused with governed writes at their default as well", "requires 'write'" in (jload(out) or {}).get("reply", ""), out[-300:])
    blocked(F, "propose -> approve -> apply of a real Feishu Base / GitHub / GitLab write", "the apply step calls lark-cli / gh against the real service; the unit suite covers it with fakes (ci-gates)")

# ================================================================= meeting
def f_meeting():
    F = "meeting"
    fx = WORK / "examples" / "meeting-preview.json"
    rc, out, _ = ostag(["meeting", "preview", "--input", str(fx), "--format", "json"], "meeting-preview-json")
    d = jload(out) or {}
    check(F, "preview (json, exit 3 = needs input): synthetic, simulated authorization, needs_input and never meeting_ready", rc == 3 and d.get("synthetic") is True and d.get("authorization") == "simulated_only" and d.get("status") == "needs_input" and d.get("meeting_ready") is False, out[-300:])
    rc, out, _ = ostag(["meeting", "preview", "--input", str(fx)], "meeting-preview-md")
    check(F, "preview (markdown, exit 3): SYNTHETIC banner, 合并不等于上线 wording, states meeting_ready=false", rc == 3 and "SYNTHETIC LOCAL PREVIEW" in out and "不等于上线" in out and "meeting_ready=false" in out, out[:300])
    rc, out, _ = ostag(["meeting", "collect", "--repo", "osborn-studio/ostag", "--start", "2026-09-13T00:00:00Z", "--end", "2026-09-20T00:00:00Z", "--timezone", "Asia/Shanghai", "--goal", "Weekly review", "--format", "markdown"], "meeting-collect")
    parts = set(re.findall(r'"partition": "([^"]+)"', out))
    check(F, "collect with no gh / lark-cli session fails closed: exit 3, every source partition listed as a gap", rc == 3 and {"github:pulls", "github:issues", "github:commits", "github:releases", "feishu"} <= parts and "Coverage gaps" in out, f"rc={rc} {sorted(parts)}")
    rc, out, _ = ostag(["meeting", "collect", "--repo", "osborn-studio/ostag", "--start", "2026-09-20T00:00:00Z", "--end", "2026-09-13T00:00:00Z", "--timezone", "Asia/Shanghai", "--goal", "x"], "meeting-collect-bad-window")
    check(F, "collect with an end before the start is rejected, not collected", rc != 0 and "Coverage gaps" not in out, f"rc={rc} {out[-200:]}")
    blocked(F, "meeting collect against real GitHub and Feishu, DeepSeek-written Brief", "needs an authenticated gh, lark-cli and the DeepSeek API")

# ================================================================= work-monitor
def f_work_monitor():
    F = "work-monitor"
    s, hd, b = req("GET", "/healthz")
    check(F, "/healthz is 200 {status: ok}", s == 200 and jload(b.decode()) == {"status": "ok"}, f"{s} {b[:100]}")
    ev_a = event("local-a", 1)
    body = json.dumps({"events": [ev_a]}).encode()
    s, _, b = req("POST", "/v1/events", body, {"content-type": "application/json"})
    check(F, "an unsigned event is refused (401)", s == 401, f"{s} {b[:100]}")
    s, _, b = post_events([ev_a], "local-a", secret="wrong-secret")
    check(F, "an event signed with the wrong secret is refused (401)", s == 401, f"{s} {b[:100]}")
    h = signed("/v1/events", body, "local-a"); other = json.dumps({"events": [event("local-a", 1, title="tampered")]}).encode()
    s, _, b = req("POST", "/v1/events", other, h)
    check(F, "a body changed after signing is refused (401)", s == 401, f"{s} {b[:100]}")
    s, _, b = post_events([ev_a], "local-a", ts=int(time.time()) - 3600)
    check(F, "a stale timestamp (1 h old) is refused (401)", s == 401, f"{s} {b[:100]}")
    n = "nonce-" + uuid.uuid4().hex
    s1, _, b1 = req("POST", "/v1/events", body, signed("/v1/events", body, "local-a", nonce=n))
    s2, _, b2 = req("POST", "/v1/events", body, signed("/v1/events", body, "local-a", nonce=n))
    check(F, "a valid signed event is accepted; replaying the same nonce is refused (401)", s1 in (200, 202) and s2 == 401, f"{s1} {b1[:100]} / {s2} {b2[:100]}")
    s, _, b = post_events([event("local-b", 3, task_id="task-spoof")], "local-a")
    check(F, "an event naming another instance than the signer is refused (422)", s == 422, f"{s} {b[:100]}")
    s, _, b = post_events([event("local-b", 1), event("local-b", 2, heartbeat=True)], "local-b")
    check(F, "instance b: a task event and a heartbeat with capabilities are accepted", s in (200, 202), f"{s} {b[:100]}")
    big = b"x" * (2 * 1024 * 1024)
    s, _, b = req("POST", "/v1/events", big, signed("/v1/events", big, "local-a"))
    hs, _, _ = req("GET", "/healthz")
    check(F, "a 2 MiB body is refused without being processed (4xx or the connection is closed) and the monitor stays up", (400 <= s < 500 or s == 0) and hs == 200, f"{s} health={hs}")

    s, _, b, d = human("/v1/board")
    check(F, "board without a token: 401", s == 401, f"{s}")
    s, _, b, d = human("/v1/board", "synthetic-token-not-configured")
    check(F, "board with an unknown token: 401", s == 401, f"{s}")
    s, _, b, d = human("/v1/board", UNBOUND)
    check(F, "board for a human who was never bound: 403", s == 403, f"{s} {b[:100]}")
    s, _, b, d = human("/v1/board", MEMBER)
    t = tasks_of(d)
    check(F, "board for a bound member: both instances' tasks, titles intact, status running", s == 200 and {"task-local-a", "task-local-b"} <= set(t) and t["task-local-a"].get("title") == "Task from local-a" and t["task-local-a"].get("status") == "running", f"{s} {b[:200]}")
    s, _, b, d = human("/v1/tasks/task-local-a", MEMBER)
    check(F, "task detail: 200 with the task id", s == 200 and "task-local-a" in b.decode(), f"{s} {b[:150]}")
    s, _, b, d = human("/v1/tasks/does-not-exist", MEMBER)
    check(F, "task detail for an unknown id: 404", s == 404, f"{s}")
    s, _, b, d = human("/v1/tasks/task-local-a")
    check(F, "task detail without a token: 401", s == 401, f"{s}")
    s, _, b, d = human("/v1/instances", MEMBER)
    check(F, "instances lists local-a and local-b", s == 200 and "local-a" in b.decode() and "local-b" in b.decode(), f"{s} {b[:150]}")
    s, _, b, d = human("/v1/board", ADMIN)
    check(F, "board for the bound admin: 200", s == 200 and "task-local-b" in b.decode(), f"{s}")

    s, hd, b, d = human("/v1/report?scope=team", MEMBER)
    check(F, "team report: 403 for a member", s == 403, f"{s} {b[:100]}")
    s, hd, b, d = human("/v1/report?scope=team", ADMIN)
    check(F, "team report: 200 for an admin", s == 200, f"{s} {b[:100]}")
    s, hd, b, d = human("/v1/report.html", ADMIN)
    low = {k.lower(): v for k, v in hd.items()}
    check(F, "HTML report: 200, text/html, no inline script", s == 200 and "text/html" in low.get("content-type", "") and "<script" not in b.decode("utf-8", "replace").lower(), f"{s} {low.get('content-type')}")
    s, hd, b, d = human("/v1/report?scope=team")
    check(F, "report without a token: 401", s == 401, f"{s}")

    pb = b""
    s, _, b = req("POST", "/v1/commands/poll", pb, signed("/v1/commands/poll", pb, "local-a"))
    check(F, "an instance polls its commands with a signed request: none queued", s == 200 and (jload(b.decode()) or {}).get("commands") == [], f"{s} {b[:100]}")
    s, _, b = req("POST", "/v1/commands/poll", pb, signed("/v1/commands/poll", pb, "local-a", secret="wrong"))
    check(F, "polling commands with the wrong secret: 401", s == 401, f"{s}")
    s, _, b = req("POST", "/v1/commands/poll", pb, {"content-type": "application/json"})
    check(F, "polling commands unsigned: 401", s == 401, f"{s}")

    rc, out, _ = ostag(["monitor", "access", "list", "--json"], "access-list", env={"OSTAG_MONITOR_SERVER_DB": DB})
    check(F, "monitor access list shows the two bindings made at launch (alice member, boss admin)", rc == 0 and "u_alice" in out and "u_boss" in out and "member" in out and "admin" in out, out[-300:])

    # restart: state and replay protection are durable
    rc, out, _ = run([str(SKILL / "scripts" / "services.sh"), "restart", "monitor"], ROOT, "restart-monitor")
    s, _, b, d = human("/v1/board", MEMBER)
    t = tasks_of(d)
    check(F, "after a monitor restart the board still has both tasks (SQLite-backed)", rc == 0 and s == 200 and {"task-local-a", "task-local-b"} <= set(t), f"rc={rc} {s} {b[:150]}")
    s2, _, b2 = req("POST", "/v1/events", body, signed("/v1/events", body, "local-a", nonce=n))
    check(F, "after the restart the old nonce is still refused (replay protection survives)", s2 == 401, f"{s2}")

    menv = {"OSTAG_MONITOR_SERVER_DB": DB}
    rc, out, _ = ostag(["monitor", "access", "revoke-instance", "--instance", "local-a", "--json"], "revoke", env=menv)
    rc2, out2, _ = ostag(["monitor", "access", "list", "--actor", "u_alice", "--json"], "access-after-revoke", env=menv)
    check(F, "revoke-instance removes alice's ownership of local-a from the active bindings", rc == 0 and "u_alice" not in out2 and "local-a" not in out2, f"rc={rc} {out[-100:]} / {out2[-200:]}")
    rc3, out3, _ = ostag(["monitor", "access", "revoke-instance", "--instance", "local-a", "--json"], "revoke-again", env=menv)
    check(F, "revoking an already revoked instance is refused (non-zero exit, 'not found')", rc3 != 0 and "not found" in out3, f"rc={rc3} {out3[-200:]}")
    rc, out, _ = ostag(["monitor", "access", "bind-instance", "--platform", "feishu", "--actor", "u_alice", "--private-chat", "oc_alice", "--instance", "local-a", "--display-name", "Alice (member)", "--role", "member", "--json"], "rebind", env=menv)
    rc2, out2, _ = ostag(["monitor", "access", "list", "--actor", "u_alice", "--json"], "access-after-rebind", env=menv)
    check(F, "binding alice again restores the binding", rc == 0 and "u_alice" in out2 and "local-a" in out2, f"rc={rc} {out2[-200:]}")

# ================================================================= monitor-loop
def f_monitor_loop():
    F = "monitor-loop"
    uniq = f"loop-{uuid.uuid4().hex[:8]}"
    env = {"OSTAG_MONITOR_ENABLED": "true", "OSTAG_MONITOR_INSTANCE_ID": "local-c", "OSTAG_MONITOR_INSTANCE_SECRET": SECRET["local-c"],
           "OSTAG_MONITOR_CENTRAL_URL": BASE, "OSTAG_MONITOR_SPOOL_DB": str(RUN / "cli" / "spool.sqlite3")}
    rc, out, _ = ostag(["run", "--platform", "feishu", "--chat", "oc_loop", "--text", f"Summarize {uniq}", "--json"], "loop-run", env=env)
    run_id = (jload(out) or {}).get("run", {}).get("run_id", "")
    check(F, "a local run completes (the run ledger now holds its events)", rc == 0 and run_id, out[-200:])
    rc, out, _ = ostag(["monitor", "reporter", "run-once", "--json"], "loop-run-once", env=env)
    d = jload(out) or {}
    check(F, "reporter run-once tails the ledger and flushes signed events to the central monitor: flushed > 0, nothing pending, no error", rc == 0 and d.get("flushed", 0) > 0 and d.get("pending_events") == 0 and not d.get("last_error"), out[-300:])
    rc, out, _ = ostag(["monitor", "reporter", "status", "--json"], "loop-status", env=env)
    d = jload(out) or {}
    check(F, "reporter status: enabled, instance local-c, nothing pending, no errors", d.get("enabled") is True and d.get("instance_id") == "local-c" and d.get("pending_events") == 0 and d.get("error_count") == 0, out[-300:])
    s, _, b, board = human("/v1/board?page_size=100", ADMIN)
    card = tasks_of(board).get(run_id)
    check(F, "the central board shows that run as a done card from instance local-c with the request as its title", s == 200 and card and card.get("status") == "done" and card.get("instance_id") == "local-c" and uniq in card.get("title", ""), f"{s} {card} board={[(k, c.get('instance_id')) for k, c in tasks_of(board).items()][:12]}")
    s, _, b, d = human("/v1/instances", ADMIN)
    check(F, "the central monitor lists local-c as an instance", s == 200 and "local-c" in b.decode(), f"{s}")
    rc, out, _ = ostag(["monitor", "reporter", "run-once", "--json"], "loop-run-once-2", env=env)
    d = jload(out) or {}
    s, _, b, board = human("/v1/board?page_size=100", ADMIN)
    n = sum(1 for k in tasks_of(board) if k == run_id)
    check(F, "a second run-once does not duplicate the card", rc == 0 and n == 1, f"rc={rc} n={n}")

# ================================================================= blocked
def f_blocked():
    F = "blocked"
    for name, why in (
        ("docker compose config for deploy/work-monitor (+ production override), image build and scripts/verify_work_monitor_image.py (CI job image-smoke)", "needs docker with network to build the image; the namespace has neither"),
        ("scripts/work_monitor_container_smoke.sh and the Tencent production deploy (deploy-production.yml, promote_production_candidate.sh, inspect_production_host.py)", "needs the production host, SSH access and deploy secrets"),
        ("live Feishu / Lark / DingTalk / Slack / Telegram event delivery, card sending and button callbacks", "need real app credentials and the vendors' servers"),
        ("GitHub / GitLab connectors and apply-enabled governed writes against real repos and Feishu Base", "need real tokens and gh / lark-cli sessions"),
        ("codex_cli / claude_cli / kimi_cli / openai_api executors and the DeepSeek Brief service", "need the vendor CLIs, API keys and the network"),
        ("Brief production activation (OSTAG_BRIEF_* with a real provider) and the ambient monitor against live chat", "needs real provider credentials; disabled by default"),
        ("the osstack cross-repo smoke (OSTAG_SKIP_OSSTACK_CROSS_REPO_SMOKE=0) and copilot relay smoke", "need sibling osstack checkouts outside this repo"),
        ("the CI step that runs the maintenance-seal effective-uid test under sudo as real root", "needs real root; this session runs as a mapped non-root user by design"),
    ):
        blocked(F, name, why)

def host_rerun():
    """Outside the namespace: rerun exactly the tests that failed inside it. A failure here is a real FAIL; a pass proves the namespace caused it."""
    F = "host-rerun"
    ids = [l for l in NS_FAILURES.read_text().splitlines() if l.strip()] if NS_FAILURES.exists() else []
    if not ids:
        print("host-rerun: nothing failed inside the namespace"); return
    home = ROOT / "hosthome"; (home / "tmp").mkdir(parents=True, exist_ok=True)
    env = {"PATH": BASE_ENV["PATH"], "HOME": str(home), "TMPDIR": str(home / "tmp"), "OSTAG_BACKEND": "mock", "OSTAG_SKIP_OSSTACK_CROSS_REPO_SMOKE": "1"}
    py = str(WORK / ".venv" / "bin" / "python")
    t = time.time()
    r = subprocess.run([py, "-m", "pytest", "-vv", "-p", "no:cacheprovider", "-o", "faulthandler_timeout=60", *ids], cwd=WORK, capture_output=True, text=True, env=env, timeout=1800)
    out = r.stdout + r.stderr
    (EVID / "pytest-host-rerun.log").write_text(out)
    m = re.search(r"=+ (.*?) in ([\d.]+)s", out.strip().splitlines()[-1] if out.strip() else "")
    tally = dict((k, int(n)) for n, k in re.findall(r"(\d+) (passed|failed|skipped|error|errors)", m.group(1))) if m else {}
    bad = [l for l in out.splitlines() if l.startswith(("FAILED ", "ERROR "))]
    check(F, f"{len(ids)} tests that failed inside the namespace, rerun outside it (hermetic, env -i, no credentials): {tally.get('passed', 0)} passed, {tally.get('failed', 0)} failed",
          r.returncode == 0 and tally.get("passed", 0) == len(ids) and not bad, f"rc={r.returncode} {tally} {bad[:3]}")
    (EVID / "results-host.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))
    sys.exit(0 if all(x["status"] == "PASS" for x in results) else 1)

FEATURES = {"ci-gates": f_ci_gates, "cli": f_cli, "governance": f_governance, "meeting": f_meeting, "work-monitor": f_work_monitor, "monitor-loop": f_monitor_loop, "blocked": f_blocked}
if __name__ == "__main__":
    if sys.argv[1:] == ["--host-rerun"]: host_rerun()
    want = sys.argv[1:] or list(FEATURES)
    for w in want:
        if w not in FEATURES: sys.exit(f"unknown feature {w}; known: {', '.join(FEATURES)}")
    for w in want:
        try: FEATURES[w]()
        except Exception as e:
            import traceback; (EVID / f"{w}-exception.log").write_text(traceback.format_exc())
            check(w, "driver ran to completion", False, f"{type(e).__name__}: {e}")
    (EVID / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))
    n = {k: sum(r["status"] == k for r in results) for k in ("PASS", "FAIL", "BLOCKED")}
    print(f"\nPASS {n['PASS']}  FAIL {n['FAIL']}  BLOCKED {n['BLOCKED']}   evidence: {EVID}")
    sys.exit(1 if n["FAIL"] or n["BLOCKED"] else 0)
