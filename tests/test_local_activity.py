import json
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from config.settings import Settings
from src.database.activity import ActivityStore, Span
from src.graph.state import Registry
from src.integrations.activity_summary import collect_local_work, match_project, summarize
from src.integrations.local_watcher import (
    ActivityWatcher, Sample, SessionRecorder, parse_window,
)
from src.web.app import create_app

START = datetime(2026, 11, 16, 9, 0, tzinfo=timezone.utc)
CODE = ("VS Code", "acme-api")
WORD = ("Word", "Offer.docx")


def at(seconds):
    return START + timedelta(seconds=seconds)


@pytest.mark.parametrize("process,title,label", [
    ("Code.exe", "● app.py - acme-api - Visual Studio Code", "acme-api"),
    ("Code.exe", "app.py - acme-api - Work profile - Visual Studio Code", "acme-api"),
    ("Code.exe", "Notes - draft.md - acme-api - Visual Studio Code", "acme-api"),
    ("Code.exe", "acme-api [WSL: Ubuntu] - Visual Studio Code [Administrator]", "acme-api"),
    ("devenv.exe", "Acme.Billing (Running) - Microsoft Visual Studio", "Acme.Billing"),
    ("pycharm64.exe", "billing [C:\\Users\\me\\billing] – app.py", "billing"),
    ("WINWORD.EXE", "Offer.docx - Compatibility Mode - Word", "Offer.docx"),
    ("EXCEL.EXE", "Budget - Globex.xlsx  -  Schreibgeschützt - Excel", "Budget - Globex.xlsx"),
    ("Acrobat.exe", "Spec.pdf - Adobe Acrobat Reader (64-bit)", "Spec.pdf"),
    ("acad.exe", "Autodesk AutoCAD 2026 - [C:\\clients\\acme\\Plant.dwg]", "Plant.dwg"),
    # Unknown formats keep the application only, never the raw title.
    ("Code.exe", "secret https://example.invalid/token", ""),
    ("WINWORD.EXE", "Salary review for J. Doe", ""),
])
def test_titles_are_reduced_to_a_folder_or_document_name(process, title, label):
    assert parse_window(process, title)[1] == label


def test_other_applications_are_not_recorded():
    assert parse_window("chrome.exe", "Online banking - Google Chrome") is None


def test_recorder_splits_on_switch_trims_idle_and_skips_sleep(tmp_path):
    with ActivityStore(tmp_path / "activity.db") as store:
        recorder = SessionRecorder(store, timedelta(seconds=15))
        recorder.observe(at(0), Sample(0, CODE))
        recorder.observe(at(5), Sample(0, CODE))
        recorder.observe(at(10), Sample(0, WORD))
        recorder.observe(at(15), Sample(0, None))
        recorder.observe(at(20), Sample(0, CODE))
        recorder.observe(at(25), Sample(5, CODE))
        recorder.observe(at(325), Sample(305, CODE))  # computer asleep in between
        recorder.observe(at(3600), Sample(0, CODE))
        recorder.observe(at(3605), Sample(0, CODE))
        spans = store.spans(at(0), at(7200))

    assert [(span.app, (span.start - START).total_seconds(), (span.end - START).total_seconds())
            for span in spans] == [
        ("VS Code", 0, 10), ("Word", 10, 15), ("VS Code", 20, 25), ("VS Code", 3600, 3605),
    ]


def test_recorder_removes_time_after_the_last_input(tmp_path):
    with ActivityStore(tmp_path / "activity.db") as store:
        recorder = SessionRecorder(store, timedelta(seconds=600))
        recorder.observe(at(0), Sample(0, CODE))
        recorder.observe(at(290), Sample(190, CODE))
        recorder.observe(at(400), Sample(300, CODE))
        assert store.spans(at(0), at(1000))[0].end == at(100)


def test_recorder_continues_after_captured_data_is_deleted(tmp_path):
    with ActivityStore(tmp_path / "activity.db") as store:
        recorder = SessionRecorder(store, timedelta(seconds=15))
        recorder.observe(at(0), Sample(0, CODE))
        store.delete_sessions()
        recorder.observe(at(5), Sample(0, CODE))
        recorder.observe(at(10), Sample(0, CODE))
        assert [(span.start, span.end) for span in store.spans(at(0), at(60))] == [(at(5), at(10))]


def make_registry(**extra):
    return Registry.model_validate({
        "projects": [
            {"code": "P1", "client": "Acme", "keywords": ["acme"],
             "repositories": ["C:\\code\\billing-service", "github:acme/web-shop"]},
            {"code": "P2", "client": "Globex", "keywords": ["globex"], **extra},
        ],
        "excel": {"sheet_name": "T", "header_row": 1, "project_column": 1, "first_project_row": 2},
    })


def test_matching_prefers_assignment_then_repository_then_keyword():
    registry = make_registry(workspaces=["web-shop"])
    assert match_project("Billing-Service", registry) == "P1"
    assert match_project("web-shop", registry) == "P2"
    assert match_project("Globex_Budget.xlsx", registry) == "P2"
    assert match_project("acme and globex.docx", registry) is None
    assert match_project("acmecorp.docx", registry) is None
    assert match_project("", registry) is None


def test_a_name_cannot_be_assigned_to_two_projects():
    data = make_registry(workspaces=["shared"]).model_dump()
    data["projects"][0]["workspaces"] = ["Shared"]
    with pytest.raises(ValueError, match="only one project"):
        Registry.model_validate(data)


def test_summary_counts_only_the_local_day():
    zone = ZoneInfo("Europe/Berlin")
    midnight = datetime(2026, 11, 17, 0, 0, tzinfo=zone)
    spans = [
        Span("VS Code", "billing-service", midnight - timedelta(minutes=30), midnight + timedelta(minutes=10)),
        Span("Word", "note.docx", midnight - timedelta(hours=2), midnight - timedelta(hours=2, seconds=-20)),
    ]
    summary = summarize(spans, make_registry(), date(2026, 11, 16), zone)
    assert summary["items"] == [
        {"application": "VS Code", "label": "billing-service", "minutes": 30, "project_code": "P1"}
    ]
    assert summary["total_minutes"] == 30


def test_local_work_is_opt_in_matched_and_excludes_meetings(tmp_path):
    path = tmp_path / "activity.db"
    nine = datetime(2026, 11, 16, 9, 0, tzinfo=ZoneInfo("Europe/Berlin"))

    def minutes(value):
        return nine + timedelta(minutes=value)

    with ActivityStore(path) as store:
        for label, start, end in (
            ("billing-service", 0, 150), ("web-shop", 150, 156), ("holiday-photos", 160, 400),
        ):
            store.set_end(store.add("VS Code", label, minutes(start)), minutes(end))
    events = [
        {"attendee_count": 3, "start": minutes(60).isoformat(), "end": minutes(90).isoformat()},
        {"attendee_count": 0, "start": minutes(0).isoformat(), "end": minutes(150).isoformat()},
    ]
    commits = [
        {"project_code": "P1", "commit": "during", "at": minutes(30).isoformat()},
        {"project_code": "P1", "commit": "soon-after", "at": minutes(166).isoformat()},
        {"project_code": "P1", "commit": "much-later", "at": minutes(400).isoformat()},
        {"project_code": "P2", "commit": "other-project", "at": minutes(30).isoformat()},
    ]

    def collect():
        return collect_local_work(
            path, make_registry(), "2026-11-16", "Europe/Berlin", events, commits
        )

    assert collect() == []
    with ActivityStore(path) as store:
        store.set_preferences(use_in_proposals=True)
    assert collect() == [{
        "project_code": "P1",
        # 150 minutes minus the 30 minute meeting, plus 6 minutes, to the nearest quarter.
        "measured_hours": 2.0,
        "worked_on": [
            {"application": "VS Code", "name": "billing-service", "minutes": 120},
            {"application": "VS Code", "name": "web-shop", "minutes": 6},
        ],
        "commits": ["during", "soon-after"],
    }]


def test_watcher_records_only_while_enabled_and_not_paused(tmp_path):
    path = tmp_path / "activity.db"
    samples = []

    def sample():
        samples.append(1)
        return Sample(0, CODE)

    watcher = ActivityWatcher(lambda: path, sample=sample, interval=0.02, supported=True)
    watcher.resume()
    assert watcher.status()["enabled"] is False and not watcher.running and not path.exists()
    watcher.configure(enabled=True, paused=False)
    deadline = time.monotonic() + 10
    while len(samples) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert watcher.running
    watcher.configure(enabled=True, paused=True)
    assert not watcher.running
    everything = (START - timedelta(days=3650), START + timedelta(days=3650))
    recorded = watcher.spans(*everything)
    # A slow runner can split the session, so the number of rows is not fixed.
    assert {(span.app, span.label) for span in recorded} == {CODE}
    time.sleep(0.1)
    assert watcher.spans(*everything) == recorded
    watcher.configure(enabled=True, paused=False)
    watcher.close()
    watcher.configure(enabled=True, paused=False)
    assert not watcher.running


def test_dashboard_controls_capture_and_deletes_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "registry.json").write_text(make_registry().model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("PROJECTS_REGISTRY_PATH", str(tmp_path / "registry.json"))
    monkeypatch.setenv("ACTIVITY_DATABASE_PATH", str(tmp_path / "activity.db"))
    headers = {"x-timesheet-token": "token", "host": "127.0.0.1:8765"}
    client = TestClient(create_app("token"), client=("127.0.0.1", 50000))

    state = client.get("/api/activity?day=2026-11-16", headers=headers).json()
    assert (state["enabled"], state["items"], state["retention_days"]) == (False, [], 14)
    assert not (tmp_path / "activity.db").exists()
    assert client.get("/api/activity").status_code == 403

    recent = datetime.now(timezone.utc) - timedelta(days=1)
    with ActivityStore(tmp_path / "activity.db") as store:
        for label, moment in (("billing-service", recent), ("old", recent - timedelta(days=30))):
            store.set_end(store.add("VS Code", label, moment), moment + timedelta(minutes=5))
    day = recent.astimezone(ZoneInfo(Settings().timezone)).date().isoformat()
    items = client.get(f"/api/activity?day={day}", headers=headers).json()["items"]
    assert [(item["label"], item["project_code"]) for item in items] == [("billing-service", "P1")]
    with ActivityStore(tmp_path / "activity.db") as store:
        assert len(store.spans(recent - timedelta(days=60), recent + timedelta(days=1))) == 1

    assert client.delete("/api/activity", headers=headers).status_code == 200
    assert client.get(f"/api/activity?day={day}", headers=headers).json()["items"] == []
    assert b"billing-service" not in (tmp_path / "activity.db").read_bytes()

    for body, expected in (
        ({"enabled": False, "use_in_proposals": True}, True),
        ({"enabled": False}, True),  # Other controls leave the choice alone.
        ({"enabled": False, "use_in_proposals": False}, False),
    ):
        response = client.put("/api/activity", headers=headers, json=body)
        assert response.json()["use_in_proposals"] is expected
