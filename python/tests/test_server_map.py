"""The sidebar map (B5) and its privacy properties (B6).

build_html is pure, so these tests check directly: the pins come from
/catalog, servers at the same spot share one pin, the server in use is
highlighted — and, the part that must never regress, that the HTML contains
no "http" outside the SVG namespace, no script, and nothing that asks the
browser for the user's location. Catalogue values (display_name, location_label) reach the HTML
escaped only: a "<script>" in a label shows as text and never runs.
"""
from pathlib import Path

import server_map

CAT = {
    "machines": [
        {"name": "main", "display_name": "CA-1", "location_label": "Québec, Canada",
         "lat": 54.0, "lon": -70.0},
        {"name": "rig2", "display_name": "CA-2", "location_label": "Québec, Canada",
         "lat": 54.0, "lon": -70.0},          # same spot as main
        {"name": "elsewhere", "display_name": "CA-3", "lat": 45.0, "lon": -73.0},
        {"name": "nolocation"},                # no lat/lon: no pin
    ],
}


def test_pins_come_from_the_catalog():
    groups = server_map.pin_groups(CAT)
    labels = [g["label"] for g in groups]
    # main and rig2 share a spot: one pin, both names
    assert "CA-1 · CA-2" in labels
    assert "CA-3" in labels
    assert not any("nolocation" in lb for lb in labels)
    assert len(groups) == 2


def test_the_server_in_use_is_highlighted():
    html = server_map.build_html(CAT, in_use="rig2")
    g = next(g for g in server_map.pin_groups(CAT, in_use="rig2")
             if g["in_use"])
    # the highlight ring, around that pin
    assert f'<circle cx="{g["x"]:.1f}" cy="{g["y"]:.1f}" r="9"' in html
    # a machine with no location is never highlighted, never pinned
    assert "nolocation" not in html


# The gateway answers with display names now: X-Rig-Machine carries one, and
# the catalog names each machine by it. The highlight matches either way.
CAT_PUBLIC = {
    "machines": [
        {"name": "CA-1", "display_name": "CA-1", "lat": 54.0, "lon": -70.0},
        {"name": "CA-2", "display_name": "CA-2", "lat": 54.0, "lon": -70.0},
    ]
}


def test_in_use_matches_the_display_name():
    groups = server_map.pin_groups(CAT_PUBLIC, in_use="CA-2")
    assert len(groups) == 1                      # same spot: one pin
    assert groups[0]["in_use"] and groups[0]["label"] == "CA-1 · CA-2"
    assert groups[0]["displays"] == ["CA-1", "CA-2"]
    html = server_map.build_html(CAT_PUBLIC, in_use="CA-2")
    assert 'r="9"' in html                       # the highlight ring is drawn


def test_a_name_the_gateway_never_sent_highlights_nothing():
    groups = server_map.pin_groups(CAT_PUBLIC, in_use="rig2")
    assert not any(g["in_use"] for g in groups)


def test_no_http_outside_the_svg_namespace():
    html = server_map.build_html(CAT, in_use="main")
    assert html.count("http") == 1
    assert 'xmlns="http://www.w3.org/2000/svg"' in html
    for bad in ("src=", "url(", "@import", "<img", "<img ", "<link", "<script src"):
        assert bad not in html


def test_the_map_runs_nothing():
    html = server_map.build_html(CAT, in_use="main")
    for bad in ("<script", "onload", "onclick", "javascript:", "navigator"):
        assert bad not in html


def test_nothing_in_the_app_asks_for_a_browser_permission():
    """The map once asked for the user's location. No page may bring up a
    permission prompt: not for that, a camera, a microphone or notifications."""
    root = Path(server_map.__file__).parent
    asks = ("geolocation", "getCurrentPosition", "watchPosition", "isSecureContext",
            "getUserMedia", "requestPermission", "camera_input(", "audio_input(")
    files = [f for f in root.rglob("*") if f.suffix in (".py", ".js", ".html")
             and "tests" not in f.parts]
    assert len(files) > 15
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert not [a for a in asks if a in text], f


def test_a_catalog_without_locations_says_so():
    html = server_map.build_html({"machines": [{"name": "x"}]})
    assert "No server locations configured" in html
    assert "<svg" in html and "<circle" not in html     # the outline, no pin


def test_location_labels_reach_the_html_as_tooltips():
    html = server_map.build_html(CAT)
    assert "<title>Québec, Canada</title>" in html   # both pins share the spot


def test_a_label_with_script_shows_as_text():
    evil = {"machines": [
        {"name": "x", "display_name": "<script>alert(1)</script>",
         "location_label": "<img src=x onerror=alert(2)>",
         "lat": 54.0, "lon": -70.0},
    ]}
    html = server_map.build_html(evil)
    # nothing runs: no raw tag of either value anywhere
    assert "<script>alert" not in html
    assert "<img src=x" not in html
    # both show, escaped, as the catalogue wrote them
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(2)&gt;" in html


# --- the map and its Enlarge button sit together (polish batch) -----------------

def test_the_map_fills_its_frame():
    """The frame's height decides the drawing, never the other way round: the
    wrapper fills the iframe and the SVG scales inside it (meet, so a narrower
    or wider sidebar letterboxes instead of clipping or leaving dead space).
    That is what puts the Enlarge button directly under the map."""
    html = server_map.build_html(CAT)
    assert 'id="sm-wrap"' in html
    assert "height:100%" in html                       # the wrapper fills
    assert "flex:1 1 auto" in html                     # the SVG takes the rest
    assert 'preserveAspectRatio="xMidYMid meet"' in html
    assert "margin:0;padding:0" in html               # no body margin in the frame


def test_the_sidebar_frame_is_sized_to_the_map():
    """At Streamlit's default 300px sidebar (20px padding each side) the map
    draws 260 × 390/600 = 169px tall: the frame is that and nothing more. The old 300px frame left ~130px of empty space that
    pushed the Enlarge button far below the map."""
    content_w = 300 - 2 * 20
    drawn = content_w * server_map.H / server_map.W      # 169
    assert drawn < server_map.SIDEBAR_HEIGHT <= drawn + 20
    assert server_map.SIDEBAR_HEIGHT < server_map.OLD_SIDEBAR_HEIGHT
    # and the page uses the renderer's default rather than a number of its own
    src = Path(CHAT_APP).read_text()
    assert "server_map.render(_cat, in_use=_in_use)\n" in src


def test_nothing_comes_between_the_map_and_its_button():
    """The Enlarge control is the very next element after the map: a divider,
    a header or another block in between would reopen the gap."""
    src = Path(CHAT_APP).read_text()
    i = src.index("server_map.render(_cat, in_use=_in_use)")
    j = src.index('st.button("Enlarge"', i)
    between = src[i:j]
    for bad in ("st.divider", "st.subheader", "st.title", "st.header",
                "st.caption", "st.write", "st.markdown"):
        assert bad not in between, bad


def test_render_uses_st_iframe_not_components_html(monkeypatch):
    """st.components.v1.html is deprecated (removal after 2026-06-01); the
    map renders through st.iframe(html_string, height=…) instead."""
    import streamlit as st
    got = {}
    monkeypatch.setattr(st, "iframe",
                        lambda html_string, height=None: got.update(
                            html=html_string, height=height))
    server_map.render(CAT, in_use="main", height=310)
    assert got["height"] == 310
    assert "<svg" in got["html"]
    src = Path(server_map.__file__).read_text()
    # no *call* of the deprecated element anywhere (the docstring may name it)
    assert "components.v1.html(" not in src
    assert "components.html(" not in src


# --- the enlarged map (userfix part 5) ------------------------------------------

import json                                     # noqa: E402
import os                                       # noqa: E402
import sys                                      # noqa: E402
import threading                                # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CHAT_APP = str(Path(__file__).resolve().parent.parent / "chat" / "app_chat.py")

# A catalogue whose machine carries a location and a hostile display name: the
# enlarged map must escape it exactly like the small one does.
CAT_BIG = {
    "machines": [
        {"name": "CA-1", "display_name": "<script>alert(1)</script>",
         "location_label": "Québec, Canada", "lat": 54.0, "lon": -70.0,
         "has_rig_switch": False, "reachable": True, "auto_switch": False,
         "hold_until": None, "families": [], "family_vision": {},
         "models": [{"id": "CA-1/strata", "engine": "strata", "label": "Strata",
                     "state": "active", "uncensored": False, "family": None,
                     "vision": False}]},
    ],
    "families": [],
}


def test_enlarge_opens_the_very_same_map_in_a_dialog(monkeypatch):
    """User mode, gateway on: the sidebar map has one small "Enlarge"
    button; clicking it opens a dialog whose iframe carries the same HTML at
    the dialog height — and that HTML obeys the same privacy checks as the
    small map (no outside requests, no script, labels escaped)."""
    from streamlit.testing.v1 import AppTest
    import streamlit as st
    import rig_gateway

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            raw = json.dumps(CAT_BIG).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.setenv("AIUI_GATEWAY_URL", f"http://127.0.0.1:{srv.server_address[1]}/v1")
    monkeypatch.setenv("AIUI_GATEWAY_KEY", "test-key-not-real")
    for var in ("AIUI_DEV_EMAIL", "AIUI_OWNERS", "LLM_BACKENDS", "RIG_SWITCHES"):
        monkeypatch.delenv(var, raising=False)

    calls = []
    monkeypatch.setattr(st, "iframe",
                        lambda html_string, height=None: calls.append((html_string, height)))
    rig_gateway.invalidate(force=True)
    try:
        at = AppTest.from_file(CHAT_APP, default_timeout=90)
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        # the small map, once, at the sidebar height; no dialog yet
        assert len(calls) == 1 and calls[0][1] == server_map.SIDEBAR_HEIGHT, calls
        small = calls[0][0]
        enlarge = next((b for b in at.button if b.key == "map_enlarge"), None)
        assert enlarge is not None, [b.label for b in at.button]

        enlarge.click()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert at.get("dialog"), "the dialog did not open"
        # the click's run draws the sidebar map again, then the dialog's
        assert [h for _html, h in calls] == [180, 180, 560], calls
        large = calls[-1][0]
        assert large == small                      # the very same map
        # the same checks as test_no_http_outside_the_svg_namespace /
        # test_the_map_runs_nothing / test_a_label_with_script..., on the large HTML
        assert large.count("http") == 1
        assert 'xmlns="http://www.w3.org/2000/svg"' in large
        for bad in ("src=", "url(", "@import", "<img", "<link", "<script src",
                    "fetch(", "XMLHttpRequest", "postMessage", "sendBeacon",
                    "WebSocket", "EventSource", "location.href", "document.cookie"):
            assert bad not in large, bad
        assert "<script" not in large and "navigator" not in large
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in large
        assert "<title>Québec, Canada</title>" in large
    finally:
        rig_gateway.invalidate(force=True)
        srv.shutdown()
        srv.server_close()