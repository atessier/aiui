"""Guards over cloudbuild.yaml and, where they are, the two trigger files.

Cloud Build expands every single-$ name found in a step's args from the
substitutions map (or fails the build with "invalid var"); a bash-local
variable inside the deploy script must therefore be written $$NAME. These
tests keep that invariant — and the 2026-12-22 review fixes — enforced:

  * no single-$ bash variables in the step script (the test below);
  * the deploy step runs on gcr.io/google.com/cloudsdktool/cloud-sdk;
  * no --clear-secrets (it conflicts with --set-secrets, and the new
    projects carry no legacy env mounts);
  * _TS_IMAGE is pinned to a release, _GCS_BUCKET defaults to empty;
  * both triggers point at aiui/cloudbuild.yaml and set their own
    _TARGET_PROJECT / _TS_TAG / _GCS_BUCKET / _OWNERS / _TS_HOSTNAME.
"""
import os
import re
import subprocess

import pytest
import yaml

import ui_mode

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.abspath(os.path.join(HERE, "..", ".."))
CB_PATH = os.path.join(APP, "cloudbuild.yaml")
TRIGGERS = os.path.join(os.path.dirname(APP), "cloudbuild")

# Cloud Build built-in substitutions, beyond the file's own map.
BUILTINS = {
    "PROJECT_ID", "PROJECT_NUMBER", "BUILD_ID", "SHORT_SHA", "COMMIT_SHA",
    "BRANCH_NAME", "TAG_NAME", "REPO_NAME", "LOCATION", "REGION", "ZONE",
    "TRIGGER_NAME", "TRIGGER_RUN_ID", "EVENT_ID",
}


def _doc():
    with open(CB_PATH) as f:
        return yaml.safe_load(f)


def _deploy_script(doc):
    for step in doc["steps"]:
        if step.get("entrypoint") == "bash":
            return step["args"][-1]
    raise AssertionError("no bash step in cloudbuild.yaml")


def test_no_single_dollar_bash_vars_in_step_script():
    """Every $Name in the script is a substitution or a built-in; bash locals
    use $$Name (Cloud Build turns $$ into a literal $ before bash sees it)."""
    doc = _doc()
    script = _deploy_script(doc)
    allowed = set(doc.get("substitutions") or {}) | BUILTINS
    # $ followed by a name char, not part of $$ and not a $( / ${ expansion.
    pattern = re.compile(r"(?<!\$)\$(?![({])([A-Za-z_][A-Za-z0-9_]*)")
    bad = sorted({m.group(1) for m in pattern.finditer(script)
                  if m.group(1) not in allowed})
    assert not bad, (
        f"single-$ names in the deploy script that are neither Cloud Build "
        f"substitutions nor built-ins (bash locals must use $$): {bad}")


def test_deploy_step_uses_cloudsdktool_image():
    doc = _doc()
    names = [s["name"] for s in doc["steps"]]
    assert "gcr.io/google.com/cloudsdktool/cloud-sdk" in names
    assert not any("cloud-sdktool" in n for n in names), names


def test_no_clear_secrets():
    """The flag itself must be gone; a comment may still explain why."""
    script = _deploy_script(_doc())
    code = "\n".join(ln for ln in script.splitlines()
                     if not ln.strip().startswith("#"))
    assert "--clear-secrets" not in code


@pytest.mark.parametrize("variable, name, secret", [
    ("SECRET_SERPER_KEY", "_SERPER_SECRET", "aiui-serper-key"), ("SECRET_AGENT_KEY", "_AGENT_SECRET", "aiui-agent-key")])
def test_the_names_of_these_secrets_reach_the_app(variable, name, secret):
    """A trigger may set others."""
    assert _doc()["substitutions"][name] == secret
    assert f"{variable}=${name};" in _deploy_script(_doc())


def test_ts_image_pinned_and_bucket_default_empty():
    subs = _doc()["substitutions"]
    img = str(subs["_TS_IMAGE"])
    assert img.startswith("tailscale/tailscale:")
    assert not img.endswith((":stable", ":latest", ":")), img
    assert subs["_GCS_BUCKET"] == ""


@pytest.mark.skipif(not os.path.isdir(TRIGGERS), reason="the trigger files are not in this repository")
def test_triggers_point_at_the_config_and_set_their_own_values():
    for env in ("dev", "prod"):
        fname = f"trigger-{env}.yaml"
        with open(os.path.join(TRIGGERS, fname)) as f:
            trig = yaml.safe_load(f)
        assert trig["filename"] == "aiui/cloudbuild.yaml", fname
        subs = {k: str(v).strip() for k, v in trig["substitutions"].items()}
        target = subs["_TARGET_PROJECT"]
        assert target.endswith(f"-{env}"), fname
        assert subs["_GCS_BUCKET"] == f"{target}-attachments", fname
        assert re.fullmatch(rf"tag:[a-z-]+-{env}", subs["_TS_TAG"]), fname
        assert subs["_TS_HOSTNAME"].endswith(f"-{env}"), fname
        assert subs["_TAG"] == "$COMMIT_SHA", fname
        owners = subs["_OWNERS"].split()        # spaces: a comma would split the substitutions
        assert owners and all(re.fullmatch(r"[^@,\s]+@[^@,\s]+", o) for o in owners), fname


def _hub_env(owners):
    """The variables the hub's container gets, read as gcloud does ("^;^A=1;B=2"), after
    Cloud Build's substitutions and with bash itself expanding what is left."""
    doc = _doc()
    script = _deploy_script(doc)
    made = re.search(r"^ *OWNERS=.*$", script, re.M).group()
    flag = re.search(r'--set-env-vars ("[^"]*GCP_PROJECT=[^"]*")', script).group(1)
    values = {**doc["substitutions"], "_OWNERS": owners, "_GCS_BUCKET": "my-bucket",
              "SHORT_SHA": "1a2b3c4"}
    text = re.sub(r"(?<!\$)\$(_[A-Z_]+|SHORT_SHA)", lambda m: str(values[m.group(1)]),
                  f"{made}\nprintf %s {flag}").replace("$$", "$")
    said = subprocess.run(["bash", "-c", text], capture_output=True, text=True, check=True).stdout
    delimiter, listed = re.fullmatch(r"\^([^^]+)\^(.*)", said, re.S).groups()
    pairs = [p.partition("=") for p in listed.split(delimiter)]
    assert all(eq and re.fullmatch(r"[A-Z_]+", name) for name, eq, _ in pairs), pairs
    return {name: value for name, _, value in pairs}, values


def test_two_owners_reach_the_app_and_no_other_variable_is_cut(monkeypatch):
    env, subs = _hub_env("one@example.com two@example.com")
    assert env == {
        "GCP_PROJECT": subs["_TARGET_PROJECT"], "AIUI_GATEWAY_URL": subs["_GATEWAY_URL"],
        "AIUI_GATEWAY_ADMIN_URL": subs["_GATEWAY_ADMIN_URL"], "AIUI_MCP_URL": subs["_MCP_URL"],
        "AIUI_RIG_PROXY": subs["_RIG_PROXY"], "AIUI_OWNERS": "one@example.com,two@example.com",
        "SECRET_AUTH": subs["_SECRET_AUTH"],
        "SECRET_ALLOWED_EMAILS": subs["_SECRET_ALLOWED_EMAILS"],
        "SECRET_SERPER_KEY": subs["_SERPER_SECRET"], "SECRET_AGENT_KEY": subs["_AGENT_SECRET"], "GCS_BUCKET": "my-bucket",
        "AIUI_STORED_IN": subs["_STORED_IN"], "AIUI_COMMIT": "1a2b3c4"}
    monkeypatch.setenv("AIUI_OWNERS", env["AIUI_OWNERS"])
    assert ui_mode.owners() == {"one@example.com", "two@example.com"}
    assert _hub_env("one@example.com")[0]["AIUI_OWNERS"] == "one@example.com"
