"""Ownership checks for the packaged desktop backend bridge."""
import json

import pytest

from tools import desktop_backend, ocean_lifecycle


@pytest.mark.parametrize("recorded_instance,stops", [("owned-instance", True), ("foreign-instance", False)])
def test_stop_requires_the_original_instance(tmp_path, monkeypatch, recorded_instance, stops):
    state = {"instance_id": recorded_instance, "status": "running"}
    (tmp_path / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps(state), encoding="utf-8")
    calls = []

    def stop(workspace):
        calls.append(workspace)
        return {"stopped": True}

    monkeypatch.setattr(ocean_lifecycle, "down_for_workspace", stop)
    if stops:
        desktop_backend._stop_owned_runtime(tmp_path, "owned-instance")
        assert calls == [tmp_path]
    else:
        with pytest.raises(desktop_backend.DesktopRuntimeError, match="fremde Ocean-Instanz"):
            desktop_backend._stop_owned_runtime(tmp_path, "owned-instance")
        assert not calls
