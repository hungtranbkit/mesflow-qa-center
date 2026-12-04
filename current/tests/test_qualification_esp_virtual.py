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


def test_relative_evidence_root_is_found_although_runner_runs_in_the_firmware_repo(service, tmp_path, monkeypatch):
    # The CLI default --evidence-root is relative ("reports/qualification") while the
    # runner subprocess runs with cwd=<esp repo>: --out must be absolute or results.json
    # lands inside the firmware checkout and the suite is wrongly reported FAILED.
    results = [{"id": "S01-boot-offline", "kind": "SIM", "status": "PASS", "detail": "boot"}]
    repo = _fake_repo(tmp_path, results, rc=0)
    qa_cwd = tmp_path / "qa-cwd"
    qa_cwd.mkdir()
    monkeypatch.chdir(qa_cwd)
    run = _run(service, tmp_path)
    result = EspVirtualRunner(Path("reports/qualification")).run(run["id"], esp_repo=repo)
    assert result["status"] == "PASSED", result
    assert (qa_cwd / "reports" / "qualification" / run["id"] / "esp-virtual" / "results.json").is_file()
    assert not (repo / "reports").exists()


@pytest.mark.parametrize("payload", ["not json", json.dumps({"results": [{"id": "S01", "status": "PASS"}]}),
                                     json.dumps({"results": [{"id": "S01", "kind": "SIM", "status": "BLOCKED"}]})])
def test_malformed_runner_report_never_leaves_the_suite_running_or_passed(service, tmp_path, payload):
    repo = tmp_path / "esp-repo"
    (repo / "wokwi").mkdir(parents=True)
    (repo / "wokwi" / "run-wokwi-qa.py").write_text(textwrap.dedent(f"""
        import sys
        from pathlib import Path
        out = Path(sys.argv[sys.argv.index("--out") + 1]); out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text({payload!r})
        sys.exit(2)
    """))
    run = _run(service, tmp_path)
    result = EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=repo)
    suite, _ = _rows(run["id"])
    assert suite["status"] == result["status"] and suite["status"] in {"FAILED", "BLOCKED"}
    assert suite["finished_at"]


def test_virtual_results_never_affect_certification_or_hardware_coverage(service, tmp_path):
    from qualification import coverage, policy
    results = [{"id": "S01-boot-offline", "kind": "SIM", "status": "PASS", "detail": "boot"},
               {"id": "N06-ota", "kind": "SIM", "status": "PASS", "detail": "pretend"}]
    run = _run(service, tmp_path)
    EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=_fake_repo(tmp_path, results, rc=0))
    report = coverage.report([run["id"]])
    hil = [f for f in report["features"] if f["key"].startswith("esp.hil")]
    assert hil and all(not f["covered"] and not f["supporting_scenarios"] for f in hil)
    assert all(not s["scenario_key"].startswith("esp.virtual.") for f in report["features"] for s in f["supporting_scenarios"])

    failing = [{"id": "S07-unicode-po6391", "kind": "SIM", "status": "FAIL", "detail": "bytes=69"}]
    # Same run, later attempt: _decide keeps the LATEST esp_virtual row, which is FAILED.
    assert EspVirtualRunner(tmp_path / "ev2").run(run["id"], esp_repo=_fake_repo(tmp_path / "f", failing, rc=1))["status"] == "FAILED"
    decision = policy._decide(policy.DEFAULT_POLICY, [run["id"]], hil_configured=True)
    assert "esp_virtual" not in decision["failed_suites"] and "esp_virtual" not in decision["satisfied_suites"]
    assert decision["hil_status"] is None and decision["hil_required_missing"] is True


def test_unknown_runner_status_fails_the_suite(service, tmp_path):
    results = [{"id": "S01-boot-offline", "kind": "SIM", "status": "PASS", "detail": "boot"},
               {"id": "S02-scan-employee", "kind": "SIM", "status": "ERROR", "detail": "crash"}]
    run = _run(service, tmp_path)
    assert EspVirtualRunner(tmp_path / "ev").run(run["id"], esp_repo=_fake_repo(tmp_path, results, rc=1))["status"] == "FAILED"
