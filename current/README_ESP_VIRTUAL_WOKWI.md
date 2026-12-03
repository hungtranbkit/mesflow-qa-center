# ESP32-S3 kiosk virtual QA (Wokwi) — opt-in, advisory

`python3 -m qualification.cli esp-virtual --esp-repo <mesflow-esp32-kiosk checkout> [--only S01 S07] [--no-sim] [--allow-dev-network]`

- Thin wrapper (`qualification/esp_virtual.py`), same pattern as `esp_hil.py`: it shells out to the firmware repo's
  own `wokwi/run-wokwi-qa.py` and records what that runner reported. It does not reimplement the rig.
- Suite `esp_virtual`, layer `virtual`, `required=0`: **never a release, flash or OTA gate.** Policy/certify ignore it.
- Simulator scenarios are recorded with driver `WOKWI_SIM`, offline STATIC/HOST/MOCK checks with `HOST_TEST`, both under
  scenario keys `esp.virtual.*`. They never use `ESP_HIL` and never match `esp.hil_ota.*`, so a simulation can never
  mark a hardware feature as covered.
- Status mapping: PASS→PASSED, FAIL→FAILED, SKIP→SKIPPED, BLOCKED→BLOCKED. Suite: FAILED if anything failed; PASSED only
  if at least one simulator scenario really ran and nothing failed or was blocked; otherwise BLOCKED with the reasons
  (no `WOKWI_CLI_TOKEN`, quota guard, stale image, opt-in absent).
- Evidence: `<evidence-root>/<run>/esp-virtual/` (results.json, summary.md, serial logs, screenshots, heap CSV) plus the
  results.json registered as `ESP_VIRTUAL_RESULTS`. Provenance: firmware commit, image SHA-256, wokwi-cli version,
  `MESFLOW_QA_TASK_ID` (defaults to the qualification run id).
- The UI kiosk-testcase view lists these under category `VIRTUAL_SIM` ("Mô phỏng ESP (Wokwi, không phải phần cứng)").
- The token is only read from the environment of the process; QA Center never stores or displays it.
