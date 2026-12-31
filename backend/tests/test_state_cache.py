"""The cache of latest readings (backend/state.py)."""

import json

from backend import state


def test_cache_load_and_receive_time(tmp_path, monkeypatch):
    path = tmp_path / "latest_readings.json"
    path.write_text(json.dumps({"RED": {"temp": 20.0}, "BLUE": None, "PINK": [1]}))
    monkeypatch.setattr(state, "_CACHE_FILE", path)
    monkeypatch.setattr(state, "latest_readings", {})
    state.load_readings_cache()
    assert state.latest_readings == {"RED": {"temp": 20.0}}

    state.update_reading("RED", {"temp": 21.0})
    first = state.latest_readings["RED"]["received_at"]
    state.update_reading("RED", {**state.latest_readings["RED"], "paired": True})  # not a new reading
    assert state.latest_readings["RED"] == {"temp": 21.0, "paired": True, "received_at": first}
    state.update_reading("RED", {"temp": 22.0})
    assert state.latest_readings["RED"]["received_at"] > first
