"""esp_virtual (Wokwi virtual QA wrapper): honest status mapping and strict
separation from hardware (ESP_HIL) evidence. Uses a fake firmware-repo runner
that writes a results.json, so no simulator, token or network is involved."""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from engine import qa_store
from qualification.esp_virtual import EspVirtualRunner
from qualification.service import QualificationService
from qualification.store import connect


@pytest.fixture
def service(tmp_path):
    qa_store.reset_for_tests(tmp_path / "meta.sqlite3")
    return QualificationService()


def _run(service, tmp_path):
    path = tmp_path / "sim-manifest.json"
    path.write_text("{}")
    artifact = service.register_artifact(application_version="wokwi-sim.gabc", git_commit="abc", path=path)
    env = service.attest_environment(name="esp-virtual", kind="TEST", target_url="http://wokwi-simulator.invalid",
                                     database_identity="none-simulator")
    return service.start_run(artifact_id=artifact["id"], environment_id=env["id"], profile="esp-virtual",
                             dataset_version="synthetic-nvs-v1", scenario_set_version="wokwi-catalog-v1", run_kind="FUNCTIONAL")


def _fake_repo(tmp_path, results, rc=2):
    repo = tmp_path / "esp-repo"
    (repo / "wokwi").mkdir(parents=True)
    (repo / "wokwi" / "run-wokwi-qa.py").write_text(textwrap.dedent(f"""
        import json, sys
        from pathlib import Path
        out = Path(sys.argv[sys.argv.index("--out") + 1]); out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(json.dumps({json.dumps({"repo_commit": "abc", "counts": {}, "results": results})}))
        sys.exit({rc})
    """))
    return repo


def _rows(run_id):
    conn = connect()
    suite = conn.execute("SELECT * FROM qa_suite_runs WHERE qualification_run_id=? AND suite_key='esp_virtual'", (run_id,)).fetchone()
    scenarios = conn.execute("SELECT scenario_key,driver,status FROM qa_scenario_runs WHERE suite_run_id=?", (suite["id"],)).fetchall()
    return suite, [dict(r) for r in scenarios]


def test_not_configured_without_runner(service, tmp_path):
    run = _run(service, tmp_path)
    result = EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=tmp_path / "nowhere")
    assert result["status"] == "NOT_CONFIGURED"
    suite, scenarios = _rows(run["id"])
    assert suite["required"] == 0 and suite["layer"] == "virtual" and scenarios == []


def test_blocked_without_token_records_offline_checks_as_host_not_hardware(service, tmp_path):
    results = [{"id": "ST04-sim-image", "kind": "STATIC", "status": "PASS", "detail": "ok"},
               {"id": "MK-gm65", "kind": "MOCK", "status": "PASS", "detail": "ok"},
               {"id": "S02-scan-employee", "kind": "SIM", "status": "BLOCKED", "detail": "WOKWI_CLI_TOKEN not set"},
               {"id": "N02-watchdog-trigger", "kind": "SIM", "status": "SKIP", "detail": "HIL only"}]
    run = _run(service, tmp_path)
    result = EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=_fake_repo(tmp_path, results))
    assert result["status"] == "BLOCKED" and "WOKWI_CLI_TOKEN" in result["reason"]
    assert result["release_gate"] is False
    _, scenarios = _rows(run["id"])
    by_key = {s["scenario_key"]: s for s in scenarios}
    assert by_key["esp.virtual.sim.S02-scan-employee"] == {"scenario_key": "esp.virtual.sim.S02-scan-employee",
                                                           "driver": "WOKWI_SIM", "status": "BLOCKED"}
    assert by_key["esp.virtual.mock.MK-gm65"]["driver"] == "HOST_TEST"
    assert by_key["esp.virtual.sim.N02-watchdog-trigger"]["status"] == "SKIPPED"
    assert all(s["driver"] != "ESP_HIL" and not s["scenario_key"].startswith("esp.hil") for s in scenarios)


def test_passed_only_when_a_simulation_really_ran(service, tmp_path):
    results = [{"id": "S01-boot-offline", "kind": "SIM", "status": "PASS", "detail": "boot"},
               {"id": "N01-wifi-reconnect", "kind": "SIM", "status": "SKIP", "detail": "HIL"}]
    run = _run(service, tmp_path)
    assert EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=_fake_repo(tmp_path, results, rc=0))["status"] == "PASSED"


def test_any_failure_fails_the_suite(service, tmp_path):
    results = [{"id": "S01-boot-offline", "kind": "SIM", "status": "PASS", "detail": "boot"},
               {"id": "S07-unicode-po6391", "kind": "SIM", "status": "FAIL", "detail": "bytes=69"}]
    run = _run(service, tmp_path)
    result = EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=_fake_repo(tmp_path, results, rc=1))
    assert result["status"] == "FAILED"
