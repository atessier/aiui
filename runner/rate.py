"""What a US dollar is worth in Canadian dollars: the Bank of Canada's rate, read once a day and kept with
its date, or else the config's `usd_to_cad`. The rate is public, so it is kept as it is, beside the searches."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

import runner.log as log

URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?recent=1"
EVERY, AGAIN = timedelta(days=1), timedelta(hours=1)      # between two reads, and after one that failed
OLDEST = timedelta(days=7)


def read():
    """The Bank's answer, as JSON."""
    import httpx
    with httpx.Client(timeout=15, trust_env=False) as http:
        return http.get(URL).raise_for_status().json()


def latest(said, today) -> dict:
    """{rate, date} in an answer of the Bank. Raises if it is not one."""
    last = said["observations"][-1]
    rate, day = float(last["FXUSDCAD"]["v"]), date.fromisoformat(last["d"])
    if not 0.5 < rate < 3 or day > today + timedelta(days=1):
        raise ValueError("no rate of the US dollar")
    return {"rate": rate, "date": day.isoformat()}


class Rate:
    def __init__(self, cfg, read=read):
        self._cfg, self._read, self._file = cfg, read, cfg.path("cache_dir") / "usd-cad.json"

    def at(self, now: datetime) -> dict:
        """{rate, date} to convert with now. The date is None if the rate is the config's: the Bank's was not
        read, or the last one is more than 7 days old."""
        kept = self._kept()
        if self._since(kept.get("asked"), now) >= (AGAIN if kept.get("failed") else EVERY):
            try:
                kept = {**latest(self._read(), now.date()), "failed": False}
            except Exception:           # the last rate goes on being used, while it is not too old
                log.say("source", source="bankofcanada", reason="unavailable")
                kept = {**kept, "failed": True}
            self._keep({**kept, "asked": now.isoformat()})
        try:
            if now.date() - date.fromisoformat(kept["date"]) <= OLDEST:
                return {"rate": float(kept["rate"]), "date": kept["date"]}
        except (KeyError, TypeError, ValueError):
            pass
        return {"rate": self._cfg.usd_to_cad, "date": None}

    @staticmethod
    def _since(asked, now) -> timedelta:
        try:
            gone = now - datetime.fromisoformat(asked)
        except (TypeError, ValueError):
            return EVERY
        return gone if gone >= timedelta(0) else EVERY      # a clock that was wrong

    def _kept(self) -> dict:
        try:
            kept = json.loads(self._file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return kept if isinstance(kept, dict) else {}

    def _keep(self, kept) -> None:
        try:
            self._file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            part = self._file.with_suffix(".part")
            part.write_text(json.dumps(kept), encoding="utf-8")
            os.replace(part, self._file)
        except OSError:                 # then it is read again next time
            pass
