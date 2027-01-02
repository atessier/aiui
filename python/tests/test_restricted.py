"""Who sees a restricted model did not change when the field, the patterns and the functions got the name "restricted".

BEFORE is what the code before the rename (d4a17d6) said of the models in rig-switch's two deploy catalogues, each
with the id and the field it had then. OLD is the word they used, put together here so that it is nowhere in the tree.
"""
import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

PY = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PY), str(PY.parent)]

import dev_local                    # noqa: E402
import grocery_model                # noqa: E402
import llm_backend                  # noqa: E402
import rig_switch                   # noqa: E402
import runner.__main__ as program   # noqa: E402
from runner import config, model    # noqa: E402

OLD = "un" + "censored"
# machine, id then, id now, engine, its flag, was it hidden from who is no owner
BEFORE = [("rig1", "strata", "strata", "strata", False, False),
          ("rig1", "qwen", "qwen", "llama.cpp", False, False),
          ("rig1", "unc", "unc", "llama.cpp", True, True),
          ("rig2", "llama-qwen4", "llama-qwen4", "llama.cpp", False, False),
          ("rig2", f"llama-{OLD}", "llama-restricted", "llama.cpp", True, True),
          ("rig2", "llama-35b", "llama-35b", "llama.cpp", True, True)]     # by its flag alone: no pattern is in its id


def catalogue(machine, field="restricted", then=False):
    models = [{"id": old if then else new, "label": "A label", "engine": engine, "port": 8090, "is_chat": True,
               "state": "inactive", field: flag} for m, old, new, engine, flag, _ in BEFORE if m == machine]
    return {"machine": machine, "engines": sorted({x["engine"] for x in models}), "models": models}


@pytest.mark.parametrize("machine, then, now, engine, flag, hidden", BEFORE)
def test_what_was_flagged_is_flagged(machine, then, now, engine, flag, hidden):
    assert (rig_switch.entry_restricted({"id": now, "restricted": flag}) or rig_switch.is_restricted(now)) is hidden
    assert rig_switch.is_restricted(then) is rig_switch.is_restricted(now)      # an engine keeps the id of its file


@pytest.mark.parametrize("name", [f"qwen3.6-{OLD}-v6", OLD.upper(), f"Qwen4-{OLD.title()}-Q4"])
def test_an_engine_that_still_has_the_old_word_in_its_id_is_hidden(name):
    assert rig_switch.is_restricted(name) and rig_switch.models_restricted(["clean", name])
    assert rig_switch.target_for_label(name) == rig_switch.target_for_label("Qwen restricted v6") == "unc"


@pytest.mark.parametrize("entry, said", [({"restricted": False}, False), ({"restricted": True}, True),
                                         ({OLD: True}, True), ({OLD: False}, True), ({}, True), (None, True)])
def test_an_entry_that_does_not_say_counts_as_restricted(entry, said):
    assert rig_switch.entry_restricted(entry) is said


@pytest.fixture
def offered(monkeypatch, no_live_rigs):
    """offered(owner, catalogue) -> the ids the chat page offers on each of its servers; it has no gateway."""
    for name in ("AIUI_GATEWAY_URL", "K_SERVICE", "K_REVISION", "RIG_SWITCH_UNC_PATTERNS", "AIUI_DEV_EMAIL", "RIG_SWITCH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")

    def ask(owner, cat):
        monkeypatch.setenv("RIG_SWITCH_OWNERS", dev_local.DEFAULT_DEV_EMAIL if owner else "somebody@example.com")
        monkeypatch.setattr(rig_switch, "instances", lambda cfg=None: [{"name": cat["machine"], "url": "http://127.0.0.1:9"}])
        monkeypatch.setattr(rig_switch, "catalog_for", lambda *a, **k: copy.deepcopy(cat))
        llm_backend.invalidate_all()
        at = AppTest.from_file(str(PY / "chat" / "app_chat.py"), default_timeout=60).run()
        ids = set()
        for server in next(s for s in at.selectbox if s.label == "Server").options:
            next(s for s in at.selectbox if s.label == "Server").set_value(server)
            at.run()
            assert not at.exception, [e.value for e in at.exception]
            ids |= {o.rsplit("(", 1)[1].rstrip(")") for s in at.selectbox if s.label == "Model" for o in s.options}
        return ids
    return ask


@pytest.mark.parametrize("machine", ["rig1", "rig2"])
def test_the_page_hides_the_same_models_from_the_same_people(offered, machine):
    cat = catalogue(machine)
    assert offered(True, cat) == {now for m, _, now, *_ in BEFORE if m == machine}
    assert offered(False, cat) == {now for m, _, now, _, _, hidden in BEFORE if m == machine and not hidden}


def test_a_rig_switch_with_the_old_field_opens_nothing(offered):
    """llama-35b is flagged by that field alone. With a field that is not known, nothing is offered but to owners."""
    cat = catalogue("rig2", OLD, then=True)
    assert offered(False, cat) == set()
    assert "llama-35b" in offered(True, cat)


@pytest.mark.parametrize("more, used", [({"restricted": False}, True), ({"restricted": True}, False), ({OLD: True}, False), ({}, False)])
def test_agents_use_only_what_is_known_not_to_be_restricted(monkeypatch, more, used):
    entry = {"id": "m/one", "state": "active", **more}
    gateway = grocery_model.rig_gateway
    monkeypatch.setattr(gateway, "enabled", lambda cfg: True)
    monkeypatch.setattr(gateway, "catalog", lambda: ({}, None))
    monkeypatch.setattr(gateway, "model_entries", lambda cat: [{"id": "m/one", "state": "active", "entry": entry}])
    monkeypatch.setattr(gateway, "client", lambda cfg, timeout: ("client", None))
    runs = model.Gateway(SimpleNamespace(models=["m/one"]))
    monkeypatch.setattr(runs, "_headers", lambda address=None: {})
    monkeypatch.setattr(runs, "_send", lambda *a, **k: SimpleNamespace(
        status_code=200, json=lambda: {"machines": [{"models": [entry]}]}))
    if used:
        assert grocery_model.pick({}) == ("client", "m/one") and runs.choose() == "m/one"
    else:
        with pytest.raises(grocery_model.Failed, match="No model is running"):
            grocery_model.pick({})
        with pytest.raises(model.NoModel, match="none running"):
            runs.choose()


@pytest.mark.parametrize("name", [OLD, f"allow_{OLD}"])
def test_the_runner_does_not_start_with_an_old_setting(tmp_path, capsys, name):
    path = tmp_path / "config.toml"
    path.write_text(f'project = "p"\nservice_account_file = "f"\n{name} = true\n')
    with pytest.raises(config.Bad, match=f"^unknown setting: {name}$"):
        config.load(path)
    assert program.main(["--config", str(path)]) == 2
    assert f"config: unknown setting: {name}" in capsys.readouterr().err
