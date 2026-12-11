import importlib
import importlib.util
import json
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.mark.skipif(os.name != "nt", reason="requires a native Windows AppContainer")
def test_native_workflow(tmp_path, pf_db, pf_pkg, monkeypatch):
    native_settings = {
        "windows_scratch_toolchain": os.getenv("PF_WINDOWS_TEST_TOOLCHAIN"),
        "windows_scratch_workspace": os.getenv("PF_WINDOWS_TEST_MATHLIB"),
        "windows_sandbox_root": os.getenv("PF_WINDOWS_TEST_SANDBOX"),
    }
    if not all(native_settings.values()):
        pytest.skip("requires a provisioned native Lean toolchain, Mathlib template, and sandbox")
    runner = importlib.import_module(f"{pf_pkg}.runner")
    projects = importlib.import_module(f"{pf_pkg}.lean_project")
    windows = importlib.import_module(f"{pf_pkg}.windows_lean")
    tools = importlib.import_module(f"{pf_pkg}.pf_tools")
    settings = runner.RunnerConfig(
        mode="windows", workspaces_root=str(tmp_path / "Proofs é #"),
        **native_settings,
    )
    monkeypatch.setattr(runner, "load_runner_config", lambda: settings)
    monkeypatch.setattr(tools, "load_runner_config", lambda: settings)

    def deny_bash(*args, **kwargs):
        pytest.fail("Native operation attempted to spawn Bash or WSL.")

    monkeypatch.setattr(runner.LeanRunner, "_base_cmd", deny_bash)
    launch = subprocess.Popen

    def only_windows(argv, *args, **kwargs):
        image = Path(argv[0]).stem.lower()
        assert image not in {"wsl", "wslhost", "bash", "sh"}, argv
        return launch(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", only_windows)

    def call(name, **args):
        result = json.loads(getattr(tools, "_handle_" + name)(args))
        assert "error" not in result, result
        return result

    with pytest.raises(ValueError, match="failed to compile"):
        projects.init_project(
            project_id="broken-challenge",
            title="Invalid challenge",
            challenge_code="theorem broken : True := by nonexistent_tactic\n",
        )
    assert not (Path(settings.workspaces_root) / "broken-challenge").exists()

    private = tmp_path / "outside.txt"
    private.write_text("only the test parent can read this", encoding="utf8")
    monkeypatch.setenv("PF_PRIVATE_PARENT", "test-parent")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        script = f"""
import ctypes, math, os, socket, subprocess
assert math.isqrt(169) == 13
assert os.environ.get("PF_PRIVATE_PARENT") is None
assert not ctypes.windll.user32.IsWindowVisible(ctypes.windll.kernel32.GetConsoleWindow())
for mode in ("r", "w"):
    try:
        open({str(private)!r}, mode).close()
    except PermissionError:
        pass
    else:
        raise AssertionError(mode)
with socket.socket() as sock:
    sock.settimeout(0.5)
    try:
        sock.connect(("127.0.0.1", {port}))
    except OSError:
        pass
    else:
        raise AssertionError("loopback")
try:
    subprocess.run([{str(Path(settings.windows_sandbox_root) / "runtime/python/python.exe")!r}, "--version"])
except OSError as exc:
    assert exc.winerror == 367, exc
else:
    raise AssertionError("child process")
open("scratch.txt", "w").write("ok")
print(13)
"""
        math_result = call("math_python", code=script)
        assert math_result["ok"] and math_result["stdout"].strip() == "13", json.dumps(math_result)
    assert private.read_text(encoding="utf8") == "only the test parent can read this"
    assert call("math_python", code="while True: pass", timeout_seconds=1)["timed_out"]
    assert call("math_python", code="print('x'*1000000)")["truncated"]

    code = "theorem demo (n : Nat) : 0 + n = n := by\n  exact Nat.zero_add n\n"
    created = call("create_project", project_id="native-demo", title="Native test", challenge_code=code)
    assert created["project"]["runner_mode"] == "windows"
    workspace = created["project"]["workspace_path"]
    opened = call("status", project_id="native-demo")
    assert opened["project"]["challenge_integrity"]["intact"]
    checked = call("lean_check", project_id="native-demo", code=code)
    assert checked["compiles"], checked
    goal = call("lean_goal", project_id="native-demo", code=code, line=2, col=3)
    assert "0 + n = n" in goal["goals"][0]
    tools.get_lsp_pool().shutdown_all()
    assert call("lean_search", project_id="native-demo", scope="mathlib", query="exists_infinite_primes")["count"] > 0
    # Exercise the same REST route Desktop calls, against native Lean and the test ledger.
    app = FastAPI()
    api_path = Path(__file__).resolve().parents[1] / "dashboard/plugin_api.py"
    spec = importlib.util.spec_from_file_location("pf_native_dashboard_api", api_path)
    assert spec and spec.loader
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    monkeypatch.setattr(api, "_mod", lambda name: importlib.import_module(f"{pf_pkg}.{name}"))
    app.include_router(api.router)
    client = TestClient(app)
    route = "/lemmas/native-demo:demo/submit"
    rejected_submission = client.post(route, json={"code": code.split(":= by")[0] + ":= by sorry\n"})
    assert rejected_submission.status_code == 200, rejected_submission.text
    assert rejected_submission.json()["disallowed_axioms"] == ["sorryAx"]
    assert tools.store.get_project_detail("native-demo")["lemma_counts"]["closed"] == 0
    submission = client.post(route, json={"code": code})
    assert submission.status_code == 200, submission.text
    assert submission.json()["accepted"], submission.json()
    assert tools.store.get_project_detail("native-demo")["lemma_counts"]["closed"] == 1

    def verified(mode):
        result = call("verify", project_id="native-demo", mode=mode)
        vid = result["verification"]["id"]
        again = call("verify", project_id="native-demo", mode=mode)
        assert again["already_running"] and again["verification"]["id"] == vid
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            projects.reconcile_running_verification("native-demo")
            receipt = tools.store.get_verification(vid)
            if receipt["status"] != "running":
                return receipt
            time.sleep(0.5)
        pytest.fail(f"Verification never settled for {mode}: {workspace}")

    plain = verified("plain")
    assert plain["status"] == "accepted", plain
    assert len(plain["kernels"]) == 2, plain
    paranoid = verified("paranoid")
    assert paranoid["status"] == "accepted", paranoid
    assert len(paranoid["kernels"]) == 6, paranoid
    windows.safe_path(Path(workspace) / "src/Main.lean").write_text(
        "theorem demo : True := trivial\n", encoding="utf8"
    )
    rejected = verified("plain")
    assert rejected["status"] == "rejected", rejected
    assert "Native AppContainer verification complete" in rejected["output_tail"], rejected
    assert "error:" in rejected["output_tail"], rejected
    assert "Your solution is okay!" not in rejected["output_tail"], rejected

    challenge_path = windows.safe_path(Path(workspace) / "Challenge.lean")
    challenge_path.write_text("theorem demo : True := trivial\n", encoding="utf8")
    changed = json.loads(tools._handle_verify({"project_id": "native-demo", "mode": "plain"}))
    assert "hash mismatch" in changed["error"], changed

    false_claim = "theorem impossible : True = False := by sorry\n"
    call("create_project", project_id="native-disproof", title="Native disproof", challenge_code=false_claim)
    result = call(
        "submit_disproof", project_id="native-disproof", target_theorem="impossible",
        disproof_theorem="refute", code="theorem refute : (True = False) → False := by\n  intro h\n  exact Eq.mp h True.intro\n",
    )
    assert result["accepted"], result
