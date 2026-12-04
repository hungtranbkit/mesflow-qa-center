"""esp_virtual: OPT-IN ESP32-S3 kiosk *virtual* QA suite (Wokwi simulator).

Like esp_hil.py this is a thin, honest wrapper. It never reimplements the
rig: it shells out to the firmware repo's own runner
(`mesflow-esp32-kiosk/wokwi/run-wokwi-qa.py`), then records what that runner
actually reported.

Separation from hardware evidence is the point of this module:
  - suite_key 'esp_virtual', layer 'virtual', required=0 (never a release gate);
  - simulator scenarios are recorded with driver WOKWI_SIM, offline checks
    (static/host/mock) with driver HOST_TEST -- never ESP_HIL;
  - scenario keys live under 'esp.virtual.' so coverage.py's prefix match can
    never mark a hardware feature (e.g. esp.hil_ota) as covered from a
    simulation.

Statuses come straight from the runner: PASS -> PASSED, FAIL -> FAILED,
SKIP -> SKIPPED, BLOCKED -> BLOCKED (missing WOKWI_CLI_TOKEN, quota guard,
stale image, opt-in absent). Suite status: FAILED if anything failed,
PASSED only if at least one simulator scenario really ran and nothing
failed or was blocked, otherwise BLOCKED with the runner's reasons.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from .evidence import EvidenceStore
from .store import connect, now

DEFAULT_ESP_REPO = Path(os.environ.get("MESFLOW_ESP_KIOSK_REPO", str(Path.home() / "workspace" / "mesflow-esp32-kiosk")))
RUNNER_REL = Path("wokwi/run-wokwi-qa.py")
STATUS = {"PASS": "PASSED", "FAIL": "FAILED", "SKIP": "SKIPPED", "BLOCKED": "BLOCKED"}


class EspVirtualRunner:
    def __init__(self, evidence_root: Path):
        self.conn = connect()
        self.evidence = EvidenceStore(evidence_root)
        # Absolute: the runner subprocess runs with cwd=<esp repo>, so a relative
        # --out (the CLI default is relative) would land inside the firmware checkout.
        self.evidence_root = Path(evidence_root).resolve()

    def run(self, run_id: str, *, esp_repo: Path = DEFAULT_ESP_REPO, only: list[str] | None = None,
            allow_dev_network: bool = False, no_sim: bool = False, timeout_seconds: int = 3600) -> dict[str, Any]:
        suite_id = f"suite-{uuid.uuid4().hex}"
        runner = esp_repo / RUNNER_REL
        command = [sys.executable, str(runner), "--out", str(self.evidence_root / run_id / "esp-virtual")]
        if only:
            command += ["--only", *only]
        if allow_dev_network:
            command.append("--allow-dev-network")
        if no_sim:
            command.append("--no-sim")
        self.conn.execute("""INSERT INTO qa_suite_runs(id,qualification_run_id,suite_key,layer,required,status,
          started_at,command_json) VALUES(?,?,'esp_virtual','virtual',0,'RUNNING',?,?)""",
                          (suite_id, run_id, now(), json.dumps(command)))
        self.conn.commit()
        if not runner.is_file():
            return self._finish(suite_id, run_id, "NOT_CONFIGURED", {
                "reason": f"firmware repo runner not found at {runner} (set MESFLOW_ESP_KIOSK_REPO)"})
        task_env = {**os.environ, "MESFLOW_QA_TASK_ID": os.environ.get("MESFLOW_QA_TASK_ID", run_id)}
        try:
            completed = subprocess.run(command, cwd=str(esp_repo), env=task_env, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, timeout=timeout_seconds)
            output, rc = completed.stdout.decode("utf-8", "replace"), completed.returncode
        except subprocess.TimeoutExpired:
            return self._finish(suite_id, run_id, "FAILED", {"reason": f"runner timeout after {timeout_seconds}s"})
        except OSError as exc:
            return self._finish(suite_id, run_id, "FAILED", {"reason": f"runner could not start: {exc}"})
        results_path = self.evidence_root / run_id / "esp-virtual" / "results.json"
        if not results_path.is_file():
            return self._finish(suite_id, run_id, "FAILED", {
                "reason": f"runner exited {rc} without results.json", "runner_output_tail": output.splitlines()[-80:]})
        try:
            report = json.loads(results_path.read_text(encoding="utf-8"))
            items = report["results"]
            if not isinstance(items, list) or not all(
                    isinstance(i, dict) and all(isinstance(i.get(k), str) and i.get(k) for k in ("id", "kind", "status"))
                    for i in items):
                raise ValueError("every result needs string id/kind/status")
        except (ValueError, KeyError, TypeError) as exc:
            # Never leave the suite RUNNING and never infer a status from an unreadable report.
            return self._finish(suite_id, run_id, "FAILED", {
                "reason": f"malformed runner results.json: {exc}", "runner_exit": rc,
                "runner_output_tail": output.splitlines()[-80:]})
        for item in items:
            driver = "WOKWI_SIM" if item["kind"] == "SIM" else "HOST_TEST"
            key = f"esp.virtual.{item['kind'].lower()}.{item['id']}"
            self._record_scenario(suite_id, key, driver, STATUS.get(item["status"], "FAILED"),
                                  None if item["status"] == "PASS" else item.get("detail"))
        sims = [r for r in items if r["kind"] == "SIM"]
        # Decide on the mapped statuses, so an unknown runner status counts as FAILED here too.
        statuses = {STATUS.get(r["status"], "FAILED") for r in items}
        if "FAILED" in statuses:
            status = "FAILED"
        elif "BLOCKED" not in statuses and any(r["status"] == "PASS" for r in sims):
            status = "PASSED"
        else:
            status = "BLOCKED"
        blocked = sorted({str(r.get("detail") or "blocked (no detail)") for r in items if r["status"] == "BLOCKED"})
        self.evidence.add_file(run_id, results_path, kind="ESP_VIRTUAL_RESULTS", suite_run_id=suite_id,
                               metadata={"repo_commit": report.get("repo_commit"), "wokwi_cli": report.get("wokwi_cli")})
        return self._finish(suite_id, run_id, status, {
            "reason": "; ".join(blocked) if status == "BLOCKED" else None,
            "counts": report.get("counts"), "repo_commit": report.get("repo_commit"),
            "image": report.get("image"), "token_present": report.get("token_present"),
            "release_gate": False, "runner_exit": rc, "results_dir": str(results_path.parent),
        })

    def _record_scenario(self, suite_id: str, scenario_key: str, driver: str, status: str, failing: str | None) -> None:
        scenario_id = f"scenario-{uuid.uuid4().hex}"
        self.conn.execute("""INSERT INTO qa_scenario_runs(id,suite_run_id,scenario_key,scenario_version,driver,
          status,started_at,finished_at,first_failing_step) VALUES(?,?,?,?,?,?,?,?,?)""",
                          (scenario_id, suite_id, scenario_key, "esp-virtual-v1", driver, status, now(), now(), failing or ""))
        self.conn.execute("INSERT INTO qa_attempts(scenario_run_id,attempt_no,status,fingerprint,started_at,finished_at) "
                          "VALUES(?,1,?,?,?,?)", (scenario_id, status, "", now(), now()))
        self.conn.commit()

    def _finish(self, suite_id: str, run_id: str, status: str, payload: dict[str, Any]) -> dict[str, Any]:
        evidence = self.evidence.write_json(run_id, "esp-virtual-result.json", payload, kind="ESP_VIRTUAL_EVIDENCE",
                                            suite_run_id=suite_id)
        summary = {"evidence_id": evidence["id"], "release_gate": False}
        if payload.get("reason"):
            summary["reason"] = payload["reason"]
        self.conn.execute("UPDATE qa_suite_runs SET status=?,finished_at=?,summary_json=? WHERE id=?",
                          (status, now(), json.dumps(summary), suite_id))
        self.conn.commit()
        return {"suite_id": suite_id, "status": status, "evidence": evidence, **payload}
