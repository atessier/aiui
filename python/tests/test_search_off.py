"""A search that cannot run says so in the page and to the model, and the
next one looks for the key again. Secret Manager, Serper and the model are fakes.

    .venv/bin/python -m pytest python/tests/test_search_off.py -q
"""
import pytest
from test_owner import PermissionDenied, secrets                         # noqa: F401
from test_shopping import SPEC, serper                                   # noqa: F401
from test_tool_loop import answer_round, gw, run, tool_round  # noqa: F401
from test_user_picker import gateway_env, mock, user_page       # noqa: F401

import mcp_tools
import session_store
import tool_loop

KEY = "made-up-serper-key"
CFG = {"gcp_project": "test-proj", "secret_serper_key": "aiui-serper-key"}
UNREADABLE = "cannot read secret aiui-serper-key (PermissionDenied)"


@pytest.fixture
def key(secrets, monkeypatch):                                           # noqa: F811
    """The Serper secret: `.value`, or an exception to raise. The page is told its name."""
    secrets.value = PermissionDenied(f"no: {KEY}")
    secrets.install()
    monkeypatch.setattr(session_store, "open_owner_key", lambda cfg: None)
    load = session_store.load_config
    monkeypatch.setattr(session_store, "load_config", lambda d: {**load(d), **CFG})
    monkeypatch.setattr(session_store, "get_client", lambda cfg: (None, "no store"))
    return secrets


def test_a_failure_is_not_kept_and_a_key_is(key):
    assert session_store.get_serper_key(CFG) == ("", UNREADABLE)
    key.value = " \n"
    assert session_store.get_serper_key(CFG) == ("", "secret aiui-serper-key is empty")
    key.value = KEY + "\n"
    assert session_store.get_serper_key(CFG) == (KEY, None)
    assert session_store.get_serper_key(CFG) == (KEY, None) and len(key.asked) == 3


def test_a_secret_that_does_not_come_says_that(key, monkeypatch):
    def slow(*a):
        raise session_store._cred_error("test-proj", "aiui-serper-key")
    monkeypatch.setattr(session_store, "_access_secret", slow)
    assert session_store.get_serper_key(CFG)[1] == \
        "cannot read secret aiui-serper-key (no answer in time)"


# --- Chat -----------------------------------------------------------------------------

def test_chat_warns_tells_the_model_and_tries_again(
        gateway_env, mock, key, serper, gw, monkeypatch):                # noqa: F811
    monkeypatch.setenv("AIUI_MCP_TOOLS", SPEC)
    real = tool_loop.run_answer
    monkeypatch.setattr(tool_loop, "run_answer",
                        lambda client, *a, **kw: real(gw.client(), *a, **kw))

    def ask():
        gw.requests.clear()
        gw.script = [tool_round(f"s{n}", "shopping_search", '{"query": "fox"}')
                     for n in range(2)] + [answer_round("done")]
        at.chat_input[0].set_value("what does it cost?").run()
        assert not at.exception, [e.value for e in at.exception]
        return [w.value for w in at.warning], gw.requests[-1]["messages"][-1]["content"]
    at = user_page(mock, gateway_env)
    line = f"Shopping search unavailable: {UNREADABLE}"
    shown, told = ask()
    assert shown == [line] and UNREADABLE in told and not serper.asked      # said once for two
    key.value = KEY
    shown, told = ask()
    assert shown == [line] and [k for k, _ in serper.asked] == [KEY] * 2    # the first answer's
    assert "649.99" in told


def test_a_web_search_whose_server_is_gone_is_marked_and_no_other_tool(monkeypatch):
    def gone(*a):
        raise ConnectionError
    monkeypatch.setattr(mcp_tools, "call_tool", gone)
    monkeypatch.setattr(mcp_tools.Toolset, "schemas", lambda self, force=False: [])
    ts = mcp_tools.Toolset(url="http://fake.invalid", spec="safe-web:web_search,a:other")
    assert ts.run("safe-web__web_search", '{"query": "x"}')[1]["off"] == "Web search"
    assert "off" not in ts.run("a__other", "{}")[1]
    ts._entries = {"safe-web__web_search": {"kind": "search", "prefix": "Searched: ",
                                            "arg": "query"}}
    assert ts.run("safe-web__web_search", '{"query": "x"}')[1]["off"] == "Web search"
