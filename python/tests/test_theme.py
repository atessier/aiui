"""The look: the theme options, the one CSS file and the fonts the app serves."""
import re
import sys
import tomllib
from pathlib import Path

import pytest

PAGES = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PAGES))

from streamlit import config                     # noqa: E402
from streamlit.testing.v1 import AppTest         # noqa: E402

import version                                   # noqa: E402

CONFIG = tomllib.loads((PAGES / ".streamlit" / "config.toml").read_text())
CSS = (PAGES / "static" / "theme.css").read_text()
PHONE = "@media (max-width: 639.98px) {"


def test_every_theme_option_is_one_streamlit_knows():
    known = config.get_config_options()
    names = [f"theme.{k}" for k, v in CONFIG["theme"].items() if not isinstance(v, dict)]
    names += [f"theme.sidebar.{k}" for k in CONFIG["theme"]["sidebar"]]
    assert len(names) > 15 and [n for n in names if n not in known] == []


def test_fonts_are_served_by_the_app():
    assert CONFIG["server"]["enableStaticServing"] is True
    for face in CONFIG["theme"]["fontFaces"]:
        path = PAGES / face["url"].removeprefix("app/")
        assert path.read_bytes()[:4] == b"wOF2", path
    assert (PAGES / "static" / "fonts" / "OFL.txt").exists()
    text = CSS + str(CONFIG["theme"])
    assert not re.search(r"https?://|//fonts|@import|url\(", text)


def test_the_css_leans_on_stable_selectors_only():
    rules = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    selectors = re.findall(r"([^{}]+)\{", rules.replace(PHONE, ""))
    assert selectors
    for s in selectors:
        assert not re.search(r"\.(st-emotion|st-[a-z]{1,2}\b|css-|e[0-9a-z]{6,})", s), s
        assert re.search(r"data-testid|\.st-key-|st-key-|\.aiui-", s), s
    # a comment right before every rule
    for block in re.split(r"\n\s*\n", CSS.strip()):
        assert block.lstrip().startswith("/*"), block


def test_the_sanitizer_of_st_html_keeps_the_css():
    """It throws a whole <style> away when the text matches this (DOMPurify, in
    Streamlit's bundle); one "<our key>" in a comment cost every rule."""
    assert not re.search(r"<[/\\w!]", CSS)


def test_no_deploy_button():
    assert CONFIG["client"]["toolbarMode"] == "minimal"


def test_apply_puts_the_file_in_the_page_as_a_style():
    at = AppTest.from_string("import theme\ntheme.apply()\n")
    at.run()
    assert not at.exception


# --- the pieces the chat pages draw -------------------------------------------------

import rig_gateway                               # noqa: E402
from test_user_picker import KEY, gateway_env, mock, user_page       # noqa: E402,F401


def html_of(where):
    return [str(h.proto.body) for h in where.get("html")]


def test_a_card_says_what_its_machine_runs():
    def m(name, *states, **more):
        return {"name": name, "models": [{"id": f"{name}/{i}", "label": f"Model {i}", "state": s}
                                         for i, s in enumerate(states)], **more}
    cards = rig_gateway.machine_cards({"machines": [
        m("CA-1", "inactive", "active"), m("CA-2", "starting"), m("CA-3", "inactive"),
        m("CA-4", "out_of_service"), m("CA-5", "active", reachable=False)]})
    assert [(c["name"], c["text"], c["state"]) for c in cards] == [
        ("CA-1", "Model 1", "ok"), ("CA-2", "Model 0 (starting)", "warn"),
        ("CA-3", "no model running", "off"), ("CA-4", "out of service", "warn"),
        ("CA-5", "unreachable", "warn")]


def test_what_comes_from_outside_is_escaped():
    at = AppTest.from_string("""
import theme
bad = "<script>x</script>"
theme.model_chip(bad, bad, "ok")
theme.machine_cards([{"name": bad, "text": bad, "state": "ok"}])
theme.source_chips([bad])
""")
    at.run()
    assert not at.exception
    drawn = html_of(at)
    assert len(drawn) == 3 and all("&lt;script&gt;" in h and "<script" not in h for h in drawn)


def test_the_line_under_an_answer_has_the_context():
    line = rig_gateway.answered_caption(
        "CA-1", model="Qwen4", speed={"tps": 91.6, "first_word_s": 1.4},
        usage={"prompt_tokens": 12000, "completion_tokens": 400})
    assert line == "CA-1 · Qwen4 · 12.4K ctx · 92 t/s · ttft 1.4 s"
    assert rig_gateway.short_count(950) == "950"
    assert rig_gateway.short_count(1_000_000) == "1M"
    assert rig_gateway.short_count(999_960) == "1M"
    assert rig_gateway.short_count(1_048_576) == "1M"
    usage = {"prompt_tokens": 1400, "completion_tokens": 100}
    assert rig_gateway.answered_caption("CA-1", usage=usage) == "CA-1 · 1.5K ctx"
    assert rig_gateway.answered_caption("CA-1", usage=usage, limit=1_000_000) \
        == "CA-1 · 1.5K / 1M ctx"


def test_the_chat_page_in_the_new_layout(gateway_env, mock):
    at = user_page(mock, gateway_env)
    at.session_state["chat_messages"] = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "steps": [
            {"kind": "search", "label": "Searched: rust", "ok": True},
            {"kind": "fetch", "label": "Read: a.example", "ok": True},
            {"kind": "fetch", "label": "Read: a.example", "ok": True},
            {"kind": "fetch", "label": "Read: down.example", "ok": False},
            {"kind": "fetch", "label": "Read: b.example", "ok": True}]}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    # a line for each tool step; a source once, and not the page that failed
    lines = [c.value for c in at.main.caption if c.value.startswith(("Searched", "Read"))]
    assert lines == ["Searched: rust", "Read: a.example", "Read: a.example",
                     "Read: down.example — unavailable", "Read: b.example"]
    chips = next(h for h in html_of(at.main) if "[1]" in h)
    assert "[1] a.example" in chips and "[2] b.example" in chips and "down.example" not in chips
    # the header's chip, and in the sidebar the name first and a card per machine
    chip = next(h for h in html_of(at.main) if "Strata (mock)" in h)
    assert "aiui-ok" in chip and "<b>CA-1</b>" in chip
    side = html_of(at.sidebar)
    assert "aiui-brand" in side[0]
    assert side[-1].count("aiui-card") == len(rig_gateway.machines())
    # a message has our label, and no avatar of Streamlit's
    assert not at.get("chat_message")
    who = [h for h in html_of(at.main) if "aiui-who" in h]
    assert [re.sub("<.*?>", "", h) for h in who] == ["you", "ai"]
    assert not any("avatar" in str(b.proto).lower() for b in at.main if hasattr(b, "proto"))
    # no engine counted this chat: a dash, and compact beside it
    meter = next(m.value for m in at.bottom.markdown if "aiui-meter" in m.value)
    assert ">– / " in meter
    order = [b.type if b.type != "markdown" else "meter" for b in at.bottom
             if b.type in ("chat_input", "markdown", "button", "caption")]
    assert order == ["chat_input", "meter", "button", "caption"]


def test_the_sidebar_is_in_order_and_its_folds_are_closed(gateway_env, mock):
    at = user_page(mock, gateway_env)
    folds = at.sidebar.expander
    assert [f.label for f in folds] == ["MODEL", "MAP"]
    assert not any(f.proto.expanded for f in folds)
    # the picker, its switches and every note about it are in the fold
    fold = folds[0]
    assert [b.label for b in fold.selectbox] == ["Model"]
    assert [t.label for t in fold.toggle] == ["Web access"]
    assert [b.label for b in fold.button] == ["Re-check gateway"]
    outside = [c.value for c in at.sidebar.caption if c.value not in
               [f.value for f in fold.caption]]
    assert outside[-3:] == ["MACHINES", "Signed in as dev@example.invalid", version.LINE]
    assert not any("ateway" in c or "running" in c for c in outside)


def test_what_stops_the_page_is_not_hidden_in_the_closed_fold(gateway_env):
    gateway_env.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")
    gateway_env.setenv("AIUI_GATEWAY_KEY", "not-a-real-key")
    rig_gateway.invalidate(force=True)
    at = AppTest.from_file(str(PAGES / "chat" / "app_chat.py"), default_timeout=60)
    at.run()
    assert [e.value for e in at.main.error if "Cannot reach the gateway" in e.value]
    assert not at.sidebar.error


def test_two_tool_steps_are_two_lines_in_order(gateway_env, mock):
    at = user_page(mock, gateway_env)
    at.session_state["chat_messages"] = [{"role": "assistant", "content": "a", "steps": [
        {"kind": "search", "label": "Searched: rust", "ok": True},
        {"kind": "fetch", "label": "Read: a.example", "ok": True}]}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]

    def boxes(block):
        for child in getattr(block, "children", {}).values():
            if "aiui_steps_" in str(getattr(child.proto, "id", "")):
                yield child
            yield from boxes(child)
    (box,) = boxes(at.main)
    assert box.proto.flex_container.direction == box.proto.flex_container.VERTICAL
    assert [(e.type, e.value) for _, e in sorted(box.children.items())] == [
        ("caption", "Searched: rust"), ("caption", "Read: a.example")]


def test_a_caption_without_its_margin_is_not_pulled_over_the_next():
    """Streamlit gives a caption margin-bottom: -1rem against its paragraph's
    1rem. A rule that drops the one has to drop the other (AppTest sees no CSS)."""
    css = re.sub(r"/\*.*?\*/", "", (PAGES / "static" / "theme.css").read_text(), flags=re.S)
    rules = [([s.strip() for s in head.split(",")], body)
             for head, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)]
    flat = {s for heads, body in rules if re.search(r"margin: 0\b", body) for s in heads}
    boxes = {s.removesuffix(" p") for s in flat if s.endswith('"stCaptionContainer"] p')}
    assert any("aiui_steps_" in s for s in boxes) and boxes <= flat, boxes - flat


def test_a_long_reason_is_folded(gateway_env, mock):
    at = user_page(mock, gateway_env)
    why = "refused because " + "x" * 200
    at.session_state["ui_mode"] = True
    at.session_state["chat_messages"] = [{"role": "assistant", "content": "a", "steps": [
        {"kind": "fetch", "label": "Read: a.example", "ok": False, "reason": why},
        {"kind": "fetch", "label": "Read: b.example", "ok": False, "reason": "timeout"}]}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    lines = [c.value for c in at.main.caption]
    assert "Read: a.example — unavailable" in lines
    assert "Read: b.example — unavailable: timeout" in lines
    folds = [e for e in at.main.expander if e.label == "Why it failed"]
    assert len(folds) == 1 and not folds[0].proto.expanded and folds[0].text[0].value == why


@pytest.mark.parametrize("page, admin", [
    ("home", False), ("home", True), ("chat/app_chat.py", False), ("chat/app_chat.py", True),
    ("account/app_account.py", False), ("account/app_account.py", True)])
def test_every_sidebar_starts_and_ends_the_same(gateway_env, mock, page, admin):
    gateway_env.setenv("AIUI_GATEWAY_URL", mock)
    gateway_env.setenv("AIUI_GATEWAY_KEY", KEY)
    rig_gateway.invalidate(force=True)
    at = AppTest.from_file(str(PAGES / "hub.py"), default_timeout=60)
    at.session_state["ui_mode"] = admin
    at.run()
    if page != "home":
        at.switch_page(page)
        at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert bool(at.bottom.chat_input) == ("chat" in page)
    links = ["Home", "Chat", "Agents", "Account"]
    end = ["Signed in as dev@example.invalid", "Admin mode", version.LINE]
    drawn = [getattr(b, "value", None) if b.type == "caption" else b.label
             for b in at.sidebar if b.type in ("caption", "toggle", "page_link", "button")]
    assert drawn[:len(links)] == links and drawn[-3:] == end
    assert "aiui-brand" in at.sidebar[0].value      # nothing between the name and the links
    assert [at.sidebar[i + 1].type for i in range(len(links))] == ["page_link"] * len(links)
    assert len(at.sidebar.page_link) == len(links)
    assert drawn.count("Admin mode") == 1


def test_the_tab_icon_is_the_mark():
    import theme
    svg = theme.ICON.read_text()
    assert svg.startswith("<svg ") and "#3DD6B5" in svg and "<text" not in svg
    assert "<title>a</title>" in svg and svg.count("<path") == 1
    pages = ["hub.py", "chat/app_chat.py", "account/app_account.py"]
    for page in pages:
        assert "page_title=theme.TITLE, page_icon=theme.ICON" in (PAGES / page).read_text(), page


def test_the_name_is_aiui_without_an_underscore():
    import theme
    paused = (PAGES / "static" / "paused.html").read_text()
    assert theme.TITLE == "aiui" and "<title>aiui</title>" in paused
    assert '<div id="name" aria-hidden="true">aiui</div>' in paused


def test_no_emoji_in_the_pages():
    """Search and scraper have command-line apps of their own; those are not pages."""
    emoji = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")
    found = [f"{p.name}:{n}" for p in PAGES.rglob("*") if p.suffix in (".py", ".html", ".js")
             and not {"tests", "scraper", "search_cli"} & set(p.parts)
             for n, line in enumerate(p.read_text().splitlines(), 1) if emoji.search(line)]
    assert found == []


def test_the_labels_can_be_read():
    """WCAG contrast of the muted colour on every background it is on."""
    def light(colour):
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    for back in ("#10141B", "#0B0E13", "#161B24"):
        assert (light("#8A94A6") + 0.05) / (light(back) + 0.05) >= 4.5, back


# --- a phone (R4) ------------------------------------------------------------

def rules_at(width):
    """{selector: {property: value}} of theme.css in a window this wide."""
    css = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    assert css.count("@") == 1 and css.count(PHONE) == 1        # no other condition
    wide, phone = css.split(PHONE)
    assert phone.rstrip().endswith("}\n}")                      # the last thing in the file
    limit = float(re.search(r"max-width: ([\d.]+)px", PHONE).group(1))
    found = {}
    for part in (wide, phone.rstrip()[:-1]) if width <= limit else (wide,):
        assert part.count("{") == part.count("}")
        for heads, body in re.findall(r"([^{}]+)\{([^{}]*)\}", part):
            for head in re.split(r",\s*(?![^()]*\))", heads.strip()):
                found.setdefault(head, {}).update(
                    (p.strip() for p in d.split(":", 1)) for d in body.split(";") if d.strip())
    return found


def test_an_answer_has_no_scrollbar_of_its_own():
    """Streamlit's row that does not wrap is overflow: auto, and a few pixels too low for its
    content: a second scrollbar beside the page's. AppTest sees no CSS; results.md has the
    measurement in a browser. Code and tables keep a sideways one."""
    wide, phone = rules_at(1440), rules_at(390)
    row = '[class*="st-key-aiui_message_"]'
    text = row + ' [data-testid="stMarkdownContainer"]'
    for rules in (wide, phone):
        assert rules[row]["overflow"] == "visible"
        assert "height" not in rules[row] and "max-height" not in rules[row]
        for box in ("pre", "table"):
            assert rules[f"{text} {box}"]["overflow-x"] == "auto"
            assert rules[f"{text} {box}"]["overflow-y"] == "hidden"


def test_a_desktop_has_none_of_the_phone_rules():
    desk, edge, phone = rules_at(1920), rules_at(640), rules_at(390)
    assert desk == edge and len(phone) > len(desk)
    send = '[data-testid="stChatInputSubmitButton"]'
    assert desk[send]["min-height"] == "44px" and phone[send]["min-height"] == "40px"
    assert not [s for s in desk if "account_row" in s or "chat_head" in s]
    # what was there for every width still is, but for what the phone says anew
    assert set(desk) <= set(phone)


def test_the_phone_rules_say_what_the_task_says():
    phone = rules_at(390)
    one_line = {"overflow": "hidden", "text-overflow": "ellipsis", "white-space": "nowrap"}
    notice = '.st-key-ai_notice [data-testid="stCaptionContainer"]'
    assert one_line.items() <= phone[notice + " p"].items()
    assert phone[notice + " p"]["font-size"] == "11px"
    assert phone[notice + ":hover p"]["white-space"] == "normal"        # a tap
    assert one_line.items() <= phone[".st-key-aiui_chat_head h3"].items()
    head = phone['[data-testid="stLayoutWrapper"]:has(> .st-key-aiui_chat_head)']
    assert head["position"] == "sticky" and head["background"] == CONFIG["theme"]["backgroundColor"]
    assert phone['[data-testid="stHeader"]']["background"] == head["background"]
    assert phone['[data-testid="stLayoutWrapper"]:has(> [class*="st-key-account_rows_head"])'] \
        == {"display": "none"}
    row = '[class*="st-key-account_row_"] [data-testid="stColumn"]:nth-child(%d) '
    title = phone[row % 2 + '[data-testid="stText"] span']
    assert one_line.items() <= title.items() and title["font-weight"] == "700"
    texts = [phone[row % n + f'[data-testid="stText"]::{where}']["content"]
             for n, where in ((3, "before"), (4, "before"), (4, "after"))]
    assert texts == ['"updated "', '"· "', '" msgs"']
    table = '.st-key-aiui_account [data-testid="stMarkdownContainer"] table'
    assert phone[table]["overflow-x"] == "auto"


def test_the_pages_have_the_containers_the_phone_rules_name():
    chat = (PAGES / "chat" / "app_chat.py").read_text()
    account = (PAGES / "account" / "app_account.py").read_text()
    assert 'key="aiui_chat_head"' in chat
    for key in ("_row_{ref}", "_rows_head{suffix}", "_actions_{ref}"):
        assert 'key=f"{APP_ID}' + key + '"' in account, key


def test_captions_have_their_colour_and_no_opacity_on_top():
    """Streamlit's own is 0.6, which made #8A94A6 a #575E6B on the page."""
    for width in (390, 1920):
        rules = rules_at(width)
        assert rules['[data-testid="stCaptionContainer"]'] == {"color": "#AEB6C4", "opacity": "1"}
        assert [s for s, r in rules.items() if "opacity" in r] == ['[data-testid="stCaptionContainer"]']
        for where in ("aiui_section_", "aiui_message_"):
            assert rules[f'[class*="st-key-{where}"] [data-testid="stCaptionContainer"] p'][
                "color"] == "#8A94A6"


# --- the card in front of the app (P8) ---------------------------------------------

def test_the_gate_is_a_third_down_in_the_middle_and_whole_on_a_phone():
    page = '[data-testid="stMainBlockContainer"]:has(.st-key-aiui_gate)'
    card = '[data-testid="stLayoutWrapper"]:has(> .st-key-aiui_gate)'
    desk, phone = rules_at(1920), rules_at(390)
    assert desk[card] == {"margin": "0 auto"}
    # from the top of the window: the bar's 3.75rem are in the padding already
    assert desk[page]["padding"].startswith("3.75rem ")
    assert desk[page + "::before"]["flex"] == "0 1 calc(33.3dvh - 3.75rem)"
    assert phone[card] == {"margin": "0 auto", "width": "100%", "max-width": "none"}
    assert phone[page]["padding"] == "3.75rem 16px 0"


def test_the_gate_has_the_logo_on_top_and_is_440_wide():
    at = AppTest.from_string("import streamlit as st, theme\nwith theme.gate():\n    st.write('x')")
    at.run()
    assert not at.exception
    assert html_of(at) == ['<div class="aiui-brand">aiui</div>']
    card = at.main.children[0]
    assert card.proto.width_config.pixel_width == 440
    assert [c.type for c in card.children.values()] == ["html", "markdown"]
