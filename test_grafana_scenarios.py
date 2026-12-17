import asyncio
import json
from pathlib import Path
import re

import numpy as np
import pytest
from fastapi import HTTPException

import backend_api


def test_scenario_run_is_saved_with_dashboard_metadata(monkeypatch):
    saved = []

    def capture_save(measurement, lab_id, timestamp, fields, tags=None):
        saved.append((measurement, lab_id, fields, tags))
        return True

    monkeypatch.setattr(backend_api, "save_to_influx", capture_save)
    monkeypatch.setattr(backend_api, "scenario_catalog_labs", {"lab_01"})
    request = backend_api.ScenarioRunRequest(
        scenario_id="auth_2fa_ok",
        run_id="run-1",
        status="PASS",
        duration_ms=1250,
    )

    result = asyncio.run(backend_api.record_scenario_run(request))

    assert result == {"status": "recorded", "scenario_id": "auth_2fa_ok"}
    assert saved == [(
        "scenario_runs",
        "lab_01",
        {"status": "PASS", "duration_ms": 1250},
        {
            "scenario_id": "auth_2fa_ok",
            "scenario_name": "Poprawna autoryzacja 2FA",
            "scenario_group": "auth",
            "run_id": "run-1",
        },
    )]


def test_unknown_scenario_cannot_be_recorded():
    request = backend_api.ScenarioRunRequest(
        scenario_id="not_a_scenario",
        run_id="run-2",
        status="PASS",
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(backend_api.record_scenario_run(request))

    assert exc_info.value.status_code == 400


def test_scenario_environment_sample_is_saved_when_mqtt_is_offline(monkeypatch):
    saved = []

    def capture_save(measurement, lab_id, timestamp, fields, tags=None):
        saved.append((measurement, lab_id, fields, tags))
        return True

    monkeypatch.setattr(backend_api.mqtt_client, "is_connected", lambda: False)
    monkeypatch.setattr(backend_api, "save_to_influx", capture_save)
    request = backend_api.ScenarioEnvironmentRequest(
        scenario_id="video_motion_analysis",
        sample_type="test",
        sensors={"temperature": 26, "humidity": 65, "lights": 120, "noise": 32},
    )

    result = asyncio.run(backend_api.record_scenario_environment(request))

    assert result == {
        "status": "recorded",
        "scenario_id": "video_motion_analysis",
        "sample_type": "test",
    }
    assert len(saved) == 1
    measurement, lab_id, fields, tags = saved[0]
    assert measurement == "environment"
    assert lab_id == "lab_01"
    assert fields == request.sensors
    assert tags["scenario_id"] == "video_motion_analysis"
    assert tags["sample_type"] == "test"


def test_scenario_environment_rejects_unknown_scenarios():
    request = backend_api.ScenarioEnvironmentRequest(
        scenario_id="not_a_scenario",
        sample_type="test",
        sensors={"temperature": 26, "humidity": 65, "lights": 120, "noise": 32},
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(backend_api.record_scenario_environment(request))

    assert exc_info.value.status_code == 400


def test_catalog_contains_all_fourteen_ui_scenarios():
    assert len(backend_api.SCENARIO_CATALOG) == 14


def test_technician_panel_has_no_outdated_attention_note():
    html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")

    assert "tech-footnote" not in html
    assert "API sterujące nie ma komendy wymuszającej odczyt czujników" not in html


def test_video_motion_analysis_scans_every_frame_and_reports_intervals(tmp_path, monkeypatch):
    video_path = tmp_path / "sample.mp4"
    video_path.touch()
    blank = np.zeros((64, 64, 3), dtype=np.uint8)
    changed = blank.copy()
    changed[8:56, 8:56] = 255

    class FakeCapture:
        def __init__(self):
            self.frames = iter([blank, blank, changed, changed, blank, blank])
            self.frames_read = 0

        def isOpened(self):
            return True

        def get(self, _property):
            return 10.0

        def read(self):
            try:
                frame = next(self.frames)
                self.frames_read += 1
                return True, frame
            except StopIteration:
                return False, None

        def release(self):
            pass

    capture = FakeCapture()
    monkeypatch.setattr(backend_api.cv2, "VideoCapture", lambda _path: capture)

    result = backend_api.analyze_video_motion(str(video_path))

    assert capture.frames_read == 6
    assert result["frame_count"] == 6
    assert result["duration_s"] == pytest.approx(0.6)
    assert [
        (interval["start_frame"], interval["end_frame"], interval["start_s"], interval["end_s"])
        for interval in result["intervals"]
    ] == [(2, 2, 0.2, 0.2), (4, 4, 0.4, 0.4)]


def test_video_motion_analysis_is_saved_as_timeline_and_interval_points(monkeypatch):
    saved = []

    class FakeWriteApi:
        def write(self, bucket, org, record):
            saved.append((bucket, org, record))

    monkeypatch.setattr(backend_api, "write_api", FakeWriteApi())
    analysis = {
        "video": "sample.mp4",
        "fps": 10.0,
        "frame_count": 7,
        "duration_s": 0.7,
        "intervals": [
            {"start_frame": 2, "end_frame": 3, "start_s": 0.2, "end_s": 0.3, "frame_count": 2},
            {"start_frame": 5, "end_frame": 5, "start_s": 0.5, "end_s": 0.5, "frame_count": 1},
        ],
    }

    analysis_id = backend_api.store_video_motion_analysis(analysis, analysis_id="analysis-1", analyzed_at=100.0)

    assert analysis_id == "analysis-1"
    assert saved[0][0:2] == (backend_api.INFLUX_BUCKET, backend_api.INFLUX_ORG)
    motion_lines = [point.to_line_protocol() for point in saved[0][2] if point.to_line_protocol().startswith("video_motion,")]
    interval_lines = [point.to_line_protocol() for point in saved[0][2] if point.to_line_protocol().startswith("video_motion_intervals,")]
    assert len(motion_lines) == 5
    assert [int(re.search(r"motion=(\d+)i", line).group(1)) for line in motion_lines] == [0, 1, 0, 1, 0]
    assert [int(line.rsplit(" ", 1)[1]) for line in motion_lines] == [99300, 99500, 99700, 99800, 99900]
    assert len(interval_lines) == 2
    assert all("analysis_id=analysis-1" in line for line in motion_lines + interval_lines)

    no_motion = {**analysis, "intervals": []}
    backend_api.store_video_motion_analysis(no_motion, analysis_id="analysis-2", analyzed_at=101.0)
    no_motion_lines = [point.to_line_protocol() for point in saved[1][2]]
    assert [int(re.search(r"motion=(\d+)i", line).group(1)) for line in no_motion_lines] == [0, 0]
    assert all(line.startswith("video_motion,") for line in no_motion_lines)


def test_backend_catalog_matches_scenario_cards():
    html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
    ui_ids = set(re.findall(r'^\s+id: "([^"]+)",$', html, re.MULTILINE))

    assert ui_ids == set(backend_api.SCENARIO_CATALOG)


def test_occupied_scenario_drives_presence_and_automatic_return_to_armed():
    html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
    scenario = re.search(
        r'id: "watch_occupied",(.*?)\n      },',
        html,
        re.DOTALL,
    ).group(1)
    runner = re.search(
        r"async function runWatchOccupied\(\) \{(.*?)\n    \}\n\n    async function runVideoMotionAnalysis",
        html,
        re.DOTALL,
    ).group(1)

    assert "Pełny cykl ARMED -> OCCUPIED -> ARMED" in scenario
    assert 'sensors: { motion_camera: 1, presence_pir: 1 }' in runner
    assert "presence_hold_sec: 12" in runner
    assert 'await sleepWithProgress(10000, "Utrzymanie sygnałów ruchu")' in runner
    assert 'sensors: { motion_camera: 0, presence_pir: 0 }' in runner
    assert 'detected.state !== "OCCUPIED"' in runner
    assert 'cleared.state !== "ARMED"' in runner
    assert "nasłuch /api/status (40 s)" not in scenario
    assert backend_api.SCENARIO_CATALOG["watch_occupied"]["name"] == "Pełny cykl ARMED -> OCCUPIED -> ARMED"


def test_every_ui_scenario_changes_and_restores_environment_readings():
    html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
    scenario_ids = set(re.findall(r'^\s+id: "([^\"]+)",$', html, re.MULTILINE))
    execute_scenario = re.search(
        r"async function executeScenario\(sc\) \{(.*?)\n    \}\n\n    async function helperDoValid2FA",
        html,
        re.DOTALL,
    ).group(1)
    apply_environment = re.search(
        r"async function applyScenarioEnvironmentReadings\(sc\) \{(.*?)\n    \}\n\n    async function restoreScenarioEnvironmentReadings",
        html,
        re.DOTALL,
    ).group(1)

    assert len(scenario_ids) == 14
    assert 'addEventListener("click", () => executeScenario(sc))' in html
    assert execute_scenario.index("await applyScenarioEnvironmentReadings(sc)") < execute_scenario.index("await sc.run()")
    assert "await restoreScenarioEnvironmentReadings(sc, previousEnvironment, previousEnvironmentSource)" in execute_scenario
    assert all(key in apply_environment for key in ("temperature", "humidity", "lights", "noise"))
    assert "command.status !== 503" in apply_environment
    assert 'command.data.transport === "edge_http"' in apply_environment
    assert "telemetria oczekuje w outboxie" in apply_environment
    assert 'postScenarioEnvironmentSample(sc.id, "test", readings)' in apply_environment
    restore_environment = re.search(
        r"async function restoreScenarioEnvironmentReadings\(sc, previous, source\) \{(.*?)\n    \}\n\n    async function executeScenario",
        html,
        re.DOTALL,
    ).group(1)
    assert 'postScenarioEnvironmentSample(sc.id, "restore", previous)' in restore_environment


def test_grafana_dashboard_has_catalog_and_execution_history_panels():
    dashboard_path = Path(__file__).parent / "grafana" / "provisioning" / "dashboards" / "labsentinel.json"
    dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
    titles = {panel["title"] for panel in dashboard["panels"]}

    assert "Katalog scenariuszy" in titles
    assert "Ostatnie wyniki scenariuszy" in titles
    assert "Historia uruchomień scenariuszy" in titles
    assert "Ruch w nagraniu — oś czasu" in titles
    assert "Dokładne przedziały ruchu" in titles

    timeline = next(panel for panel in dashboard["panels"] if panel["title"] == "Ruch w nagraniu — oś czasu")
    assert timeline["type"] == "timeseries"
    assert timeline["timeFrom"] == "10m"
    assert '"video_motion"' in timeline["targets"][0]["query"]
    assert timeline["fieldConfig"]["defaults"]["custom"]["lineInterpolation"] == "stepAfter"

    intervals = next(panel for panel in dashboard["panels"] if panel["title"] == "Dokładne przedziały ruchu")
    assert intervals["type"] == "table"
    assert '"video_motion_intervals"' in intervals["targets"][0]["query"]


def test_video_motion_chart_is_not_rendered_in_frontend():
    html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")

    assert "videoMotionChart" not in html
    assert "drawVideoMotionTimeline" not in html
    assert "dashboardzie Grafany" in html