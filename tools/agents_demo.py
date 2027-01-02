#!/usr/bin/env python3
"""The Agents page on fake data: the real app on this computer, over an in-memory Firestore
that is gone when it stops, with a made-up runner that "finds" the same four things for
every new agent. A grocery planner runs the real runner on the made-up prices of tests/grocery_fixtures, and "a model" gives
the saved answers there; "Save these prices" prints what it would send. Nothing reaches Google, a rig or the web.

    .venv/bin/python tools/agents_demo.py [port]        # then http://127.0.0.1:8605/agents

Needs `pip install pynacl pytest`, as the tests do.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

PY = Path(__file__).resolve().parent.parent / "python"
SECRET = "a fake agent key, for the demo"


def groceries(client, field_filter, keys, cache):
    """What runs a grocery planner here: the runner itself, on saved answers. Also the page's model and dataset."""
    import json
    from types import SimpleNamespace

    import grocery_model
    import mcp_tools
    sys.path.append(str(PY.parent))
    import runner.config as config
    from runner.run import Runner
    from runner.search import Cache, Searcher
    saved, model = (json.loads((PY / "tests" / "grocery_fixtures" / f"{n}.json").read_text()) for n in ("answers", "model"))

    def ask(url, server, tool, args, timeout):
        if tool == "deals":
            return [{"stores": {args["store"]: saved["deals"].get(args["store"], [])}}]
        return [{"stores": saved["price"].get(args["query"], {})}]

    class Gateway:
        def choose(self):
            return "demo/model"

        def may_ask(self, address):
            pass

        def ask(self, model, address, system, asked):
            its = {i["name"]: i["item"] for i in json.loads(asked)["list"]}
            return json.dumps([{"item": its.get("chicken breast"), "deal": 0, "quantity": 1, "name": "chicken thighs", "why": "On sale this week"}])

    def create(messages, **_):
        picture = isinstance(messages[1]["content"], list)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(model["receipt" if picture else "list"])))])

    def save(url, server, tool, args, timeout):
        print(f"{server}:{tool}", json.dumps(args, ensure_ascii=False), flush=True)
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps({"saved": len(args["items"]), "duplicates": 0, "errors": []}))])
    grocery_model.pick = lambda cfg, sees=False: (SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), "demo")
    mcp_tools.call_tool = save
    cfg = config.Config(project="demo", service_account_file="-")
    return lambda agent: Runner(cfg, client, field_filter, keys, Searcher(cfg, Cache(cache, SECRET), ask), Gateway()).run_all(agent, True, [agent])


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8605
    for name in ("K_SERVICE", "K_REVISION", "GCS_BUCKET", "AIUI_GATEWAY_URL", "AIUI_GATEWAY_ADMIN_URL",
                 "RIG_SWITCHES", "AIUI_OWNERS"):
        os.environ.pop(name, None)
    os.environ.update(AIUI_DEV_LOCAL="1", AIUI_DEV_EMAIL="dev@example.invalid", AIUI_AGENT_KEY=SECRET,
                      AIUI_GCP_PROJECT="demo", AIUI_MCP_URL="http://127.0.0.1:9",
                      LLM_BACKENDS='[{"label": "nobody", "url": "http://127.0.0.1:9/v1"}]')
    sys.path[:0] = [str(PY), str(PY / "tests")]
    os.chdir(PY)                # where .streamlit/config.toml is
    from streamlit.web import bootstrap

    import agent_format
    import fake_runner          # after conftest's live guard, which test_session_cache brings
    import session_store
    from test_session_cache import TEST_OWNER_KEY, FakeFirestoreModule
    fake = FakeFirestoreModule()
    session_store.firestore = fake.module()
    session_store.open_owner_key = lambda cfg: None
    session_store._owner_key = TEST_OWNER_KEY
    client, keys = fake.module().Client(), agent_format.Keys(SECRET)
    shop = groceries(client, fake.FieldFilter, keys, Path(tempfile.mkdtemp()))

    def runner():
        while True:
            time.sleep(1)
            for agent in list(fake.docs.get("aiui_agents", {})):
                try:
                    its = fake.docs["aiui_agents"][agent]
                    if fake.docs.get(f"aiui_agents/{agent}/runs") and not its.get("run_requested_at"):
                        continue
                    if its["kind"] == agent_format.GROCERY:
                        time.sleep(3)           # its list is being proposed
                        shop(agent)
                    else:
                        fake_runner.run(client, keys, agent, [*fake_runner.FINDS, fake_runner.NO_PRICE])
                except Exception as e:
                    print("fake runner:", type(e).__name__, flush=True)
    threading.Thread(target=runner, daemon=True).start()
    options = {"server.address": "127.0.0.1", "server.port": port, "server.headless": True,
               "browser.gatherUsageStats": False, "server.fileWatcherType": "none"}
    bootstrap.load_config_options(options)
    bootstrap.run(str(PY / "hub.py"), False, [], options)


if __name__ == "__main__":
    main()
