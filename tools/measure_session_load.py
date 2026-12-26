"""What a page load costs the Sessions area — measured, not guessed.

Run:  .venv/bin/python -I tools/measure_session_load.py

The Firestore here is a fake that *injects* latency (the numbers below say
which), because no project or credential is available to this session and the
rules forbid reading one. What is measured is the part that is ours: how many
clients get built, how many list queries run, and the ms of each step, cold
and on a plain rerun.
"""
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

# Dev mode, so get_client() takes the ADC branch (firestore.Client(project=…))
# instead of looking a service account up in Secret Manager.
os.environ.setdefault("AIUI_DEV_LOCAL", "1")
os.environ.setdefault("AIUI_DEV_EMAIL", "dev@example.invalid")
os.environ.setdefault("AIUI_GCP_PROJECT", "measured-proj")

import session_cache        # noqa: E402
import session_store        # noqa: E402

BUILD_MS = 400.0            # what a real ADC/service-account build costs
QUERY_MS = 250.0            # what a real .stream() round trip costs
USER = "dev@example.invalid"
CFG = {"gcp_project": "measured-proj"}


class SlowFake:
    """Counting fake with the two latencies above."""

    def __init__(self):
        self.built = 0
        self.queries = 0
        self.docs = {"aiui_chat_sessions": {
            "s1": {"app": "chat", "user": USER, "title": "Old chat",
                   "messages": [], "updated_at": "2026-12-21T00:00:00+00:00"}}}

    def module(self):
        outer = self

        class Client:
            def __init__(self, **kwargs):
                outer.built += 1
                time.sleep(BUILD_MS / 1000)

            def collection(self, name):
                return Coll(outer, name)

        class Coll:
            def __init__(self, store, name):
                self.store, self.name, self.filters = store, name, []

            def where(self, filter=None, **kwargs):
                self.filters.append(filter)
                return self

            def limit(self, n):
                return self

            def stream(self):
                self.store.queries += 1
                time.sleep(QUERY_MS / 1000)
                return [SimpleNamespace(id=k, to_dict=lambda d=v: dict(d))
                        for k, v in self.store.docs.get(self.name, {}).items()]

            def document(self, doc_id):
                raise NotImplementedError

        class Filter:
            def __init__(self, field, op, value):
                self.field, self.value = field, value

        return SimpleNamespace(Client=Client, FieldFilter=Filter)


def main():
    import streamlit as st
    global SLOW
    SLOW = SlowFake()
    session_store.firestore = SLOW.module()
    st.cache_resource.clear()
    session_cache.invalidate()
    del session_cache.TIMINGS[:]

    t0 = time.perf_counter()
    session_cache.session_list(CFG, "chat", USER)          # cold: a rerun's first load
    cold = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    session_cache.session_list(CFG, "chat", USER)          # the plain rerun
    warm = (time.perf_counter() - t0) * 1000

    fake = SLOW
    print(f"cold run (client build + list query): {cold:.0f} ms")
    print(f"plain rerun (both cached):            {warm:.3f} ms")
    print(f"clients built: {fake.built}   list queries: {fake.queries}")
    for step, ms in session_cache.TIMINGS:
        print(f"  [aiui:sessions] {step}: {ms:.1f} ms")
    print("injected: %.0f ms per client build, %.0f ms per query (fake)"
          % (BUILD_MS, QUERY_MS))


if __name__ == "__main__":
    main()