"""python -m runner --config FILE [--check | --list | --agent ID --now]"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from datetime import datetime, timezone

import runner.config as config
import runner.lock as lock
import runner.log as log


END_S = 3 * 60          # over the time limit, for saving what there is: less than what lock.AFTER_S leaves


def _end():
    log.say("stopped", reason="over the time limit")
    os._exit(1)


def watch(limit_s) -> threading.Timer:
    """End this process if it is there long after its time limit, whatever it waits for: so it does not go on
    when the next start clears its lock."""
    timer = threading.Timer(limit_s + END_S, _end)
    timer.daemon = True
    timer.start()
    return timer


def connect(cfg):
    """(Firestore client, FieldFilter, what reads the agent secret), with the service account's
    file and never with this machine's gcloud login. The secret is read when it is asked for:
    a start that has nothing to do needs none."""
    from google.cloud import firestore, secretmanager
    path = str(config.private(cfg.path("service_account_file"), "service_account_file"))
    client = firestore.Client.from_service_account_json(path, project=cfg.project)

    def secret():
        secrets = secretmanager.SecretManagerServiceClient.from_service_account_json(path)
        name = f"projects/{cfg.project}/secrets/{cfg.agent_secret}/versions/latest"
        return secrets.access_secret_version(request={"name": name}, timeout=30).payload.data.decode()
    return client, firestore.FieldFilter, secret


def now():
    return datetime.now(timezone.utc)


def build(cfg, client, field_filter, secret):
    import agent_format
    from runner.model import Gateway
    from runner.rate import Rate
    from runner.run import Runner
    from runner.search import Cache, Searcher
    value = secret()
    return Runner(cfg, client, field_filter, agent_format.Keys(value),
                  Searcher(cfg, Cache(cfg.path("cache_dir"), value)), Gateway(cfg), rate=Rate(cfg))


def listed(client) -> None:
    """The agents by id, for --agent: nothing of a brief or an owner."""
    for doc in client.collection("aiui_agents").stream():
        f = doc.to_dict()
        print(doc.id, f.get("status"), "made", str(f.get("created_at"))[:16], "last run",
              str(f.get("last_run_at") or "never")[:16])


def check(cfg) -> bool:
    """Try each thing the runner needs, once, and write nothing."""
    import runner.rate as rate
    from runner.model import Gateway, NoModel
    from runner.search import Failed, call
    ok = True

    def step(name, fn):
        nonlocal ok
        try:
            print(f"ok    {name}{fn() or ''}")
        except (config.Bad, NoModel, Failed) as e:
            ok = False
            print(f"FAIL  {name}: {e}")
        except Exception as e:
            ok = False
            print(f"FAIL  {name}: {type(e).__name__}")
    got = []
    step("service account, and the secret aiui-agent-key", lambda: got.extend(connect(cfg)) or got.append(got[2]()))
    if got:
        step("Firestore", lambda: f": {len(list(got[0].collection('aiui_agents').stream()))} agents")
        import agent_format
        step("the secret can be used", lambda: agent_format.Keys(got[3]) and "")
    step("web search on the MCP proxy",
         lambda: f": {len(call(cfg.mcp_url, 'safe-web', 'web_search', {'query': 'bicycle', 'max_results': 1}, 30))} answer")
    step("the Bank of Canada's rate of the US dollar", lambda: ": {rate} on {date}".format(**rate.latest(rate.read(), now().date())))
    if cfg.models:
        step("the gateway", lambda: f": would use {Gateway(cfg).choose()}")
    else:
        print("ok    no models named: basic matching only")
    return ok


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="runner")
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true", help="try everything the runner needs; write nothing")
    ap.add_argument("--list", action="store_true", help="the agents by id, and when they ran")
    ap.add_argument("--agent", help="only this agent, by its id")
    ap.add_argument("--now", action="store_true", help="with --agent: also if it ran less than 4 hours ago")
    args = ap.parse_args(argv)
    if args.now and not args.agent:
        ap.error("--now needs --agent")
    from runner.run import announce, due
    from runner.search import clean
    log.quiet()
    os.umask(0o077)
    try:
        cfg = config.load(args.config)
        if args.check:
            return 0 if check(cfg) else 1
        if args.list:
            listed(connect(cfg)[0])
            return 0
        with lock.hold(cfg.path("cache_dir"), cfg.max_minutes * 60):
            watchdog, began = watch(cfg.max_minutes * 60), time.monotonic()
            log.say("start")
            clean(cfg.path("cache_dir"))
            client, field_filter, secret = connect(cfg)
            started = now()
            ids, count = due(client, field_filter, started, cfg.every_hours, args.agent, args.now, alone=True), {"agents": 0}
            announce(client, cfg, started, bool(ids))
            if ids:
                try:
                    count = build(cfg, client, field_filter, secret).run_all(args.agent, args.now, ids)
                finally:
                    announce(client, cfg, now(), False, started)
            watchdog.cancel()
            log.say("end", ms=(time.monotonic() - began) * 1000, **count)
            return 1 if count.get("failed") else 0
    except lock.Held as e:
        log.say("waiting for lock", **({"pid": e.pid, "held_s": max(0, round(time.time() - e.since))} if e.pid else {}))
        if args.now:
            print("Not run: " + (f"the runner with pid {e.pid} has the lock since {datetime.fromtimestamp(e.since):%H:%M:%S}, for "
                                 f"{max(0, round(time.time() - e.since))} s." if e.pid else "another runner has the lock."))
        return 0
    except config.Bad as e:
        print(f"config: {e}", file=sys.stderr)
        return 2
    except Exception as e:          # its text may quote anything: the kind only
        log.say("failed", kind=type(e).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
