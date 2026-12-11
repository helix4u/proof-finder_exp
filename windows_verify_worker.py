"""Own a detached native verification and publish its final status atomically."""

import json
import os
import subprocess
import sys
import tempfile
import types
from dataclasses import asdict
from pathlib import Path


def launch(runner, project, mode, solution_sha, log_path):
    from .windows_sandbox import process_identity
    from .windows_lean import hidden_console, safe_path

    path = safe_path(log_path)
    path.parent.mkdir(exist_ok=True)
    payload = dict(config=asdict(runner.config), project=project, mode=mode,
                   solution=solution_sha, log=log_path)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="native-verify-", delete=False,
                                     mode="w", encoding="utf-8") as spec:
        json.dump(payload, spec)
        spec_path = spec.name
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), spec_path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, **hidden_console(),
        )
        identity = process_identity(child.pid)
        if identity is not None:
            write_receipt(path.with_suffix(path.suffix + ".pid"), f"{child.pid} {identity}")
    except OSError:
        Path(spec_path).unlink(missing_ok=True)
        raise


def write_receipt(path, data):
    staging = path.with_suffix(path.suffix + ".new")
    staging.write_text(data, encoding="ascii")
    os.replace(staging, path)


def main():
    # Running by filename avoids depending on the plugin loader's synthetic module name.
    package = types.ModuleType("native_proof_finder")
    package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[package.__name__] = package
    from native_proof_finder.runner import RunnerConfig
    from native_proof_finder.windows_lean import WindowsRunner, safe_path
    from native_proof_finder.windows_operations import math_python, verify

    if sys.argv[1:] == ["--math"]:
        payload = json.load(sys.stdin)
        config = RunnerConfig(windows_sandbox_root=payload["sandbox"])
        json.dump(math_python(config, payload["code"], payload["timeout"], payload["max_output_chars"]), sys.stdout)
        return

    spec = safe_path(sys.argv[1])
    payload = json.loads(spec.read_text(encoding="utf-8"))
    spec.unlink()
    path = safe_path(payload["log"])
    runner = WindowsRunner(RunnerConfig(**payload["config"]))
    mode = payload["mode"]
    timeout = max(60, runner.config.comparator_timeout_seconds)
    if mode == "paranoid":
        timeout = max(timeout, 14400)
    exit_path = path.with_suffix(path.suffix + ".exit")
    with path.open("w", encoding="utf-8") as stream:
        try:
            rc, kernels = verify(runner, payload["project"], mode, payload["solution"], timeout, stream)
            stream.write(f"\nNative AppContainer verification complete. Kernels: {', '.join(kernels)}\n")
        except Exception as exc:
            rc = 2
            stream.write(f"\nNative verification error: {exc}\n")
    write_receipt(exit_path, str(rc))


if __name__ == "__main__":
    main()
