"""Native Windows math and independent proof verification."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from .windows_lean import safe_path

PRIMITIVES = (
    "Nat.add Nat.sub Nat.mul Nat.pow Nat.gcd Nat.div Nat.mod Nat.beq Nat.ble "
    "Nat.land Nat.lor Nat.xor Nat.shiftLeft Nat.shiftRight String.ofList Char.ofNat "
    "List eagerReduce Nat String String.mk Char optParam autoParam semiOutParam outParam"
).split()


def sandbox_root(config):
    if not config.windows_sandbox_root:
        raise RuntimeError("Configure and provision windows_sandbox_root for native isolation.")
    root = safe_path(config.windows_sandbox_root)
    if not (root / "runtime/ready").is_file():
        raise RuntimeError("The native Windows sandbox runtime is not provisioned.")
    return root


def job_dir(root, role, *, writable=True):
    from .windows_sandbox import PROFILE, get_sid, grant

    job = tempfile.TemporaryDirectory(prefix=f"{role}-", dir=root / "jobs")
    directory = Path(job.name)
    profile = f"{PROFILE}.{role}"
    try:
        sid = get_sid(profile)
        grant(directory, sid, "(OI)(CI)(M)" if writable else "(OI)(CI)(RX)")
        if not writable:
            scratch = directory / "tmp"
            scratch.mkdir()
            grant(scratch, sid, "(OI)(CI)(M)")
    except BaseException:
        job.cleanup()
        raise
    return job, directory, profile


def job_env(runtime, directory):
    return {
        "PATH": os.pathsep.join(map(str, (runtime / "lean/bin", runtime / "shims", Path(os.environ["SYSTEMROOT"]) / "System32"))),
        "TEMP": str(directory),
        "TMP": str(directory),
        "HOME": str(directory),
        "USERPROFILE": str(directory),
        "LEAN_ABORT_ON_PANIC": "1",
        "RUST_MIN_STACK": "134217728",
    }


def math_python(config, code, timeout, max_output_chars):
    from .windows_sandbox import run
    from .windows_lean import build_lock

    start = time.monotonic()
    root = sandbox_root(config)
    runtime = root / "runtime"
    with build_lock(root / "jobs/math-lock"):
        job, directory, profile = job_dir(root, "Math")
        with job:
            rc, out, err, expired, truncated = run(
                profile, [runtime / "python/python.exe", "-I", "-S", "-"], directory,
                env=job_env(runtime, directory), source=code.encode("utf-8"),
                timeout=max(1.0, min(float(timeout or 30.0), 120.0)),
                output_limit=max_output_chars * 4,
            )
    out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    truncated = truncated or len(out) > max_output_chars or len(err) > max_output_chars // 2
    return {
        "ok": rc == 0, "exit_code": rc, "timed_out": expired, "sandbox": "windows-appcontainer",
        "stdout": out[:max_output_chars], "stderr": err[:max_output_chars // 2],
        "elapsed_ms": int((time.monotonic() - start) * 1000), "truncated": truncated,
    }


def verify(runner, project, mode, expected_solution, timeout, log):
    from .lean_project import _build_lakefile, _lake_package_name
    from .store import STANDARD_AXIOMS
    from .windows_lean import build_lock
    from .windows_sandbox import run

    root = sandbox_root(runner.config)
    runtime = root / "runtime"
    template = runner.detect_mathlib_template()
    if not template:
        raise RuntimeError("Native Mathlib template is missing.")
    workspace = safe_path(project["workspace_path"])
    challenge = safe_path(workspace / "Challenge.lean").read_bytes()
    if hashlib.sha256(challenge).hexdigest() != project["challenge_sha256"]:
        raise ValueError("Challenge.lean changed before verification began.")
    sources = sorted((workspace / "src").rglob("*.lean"))
    files = [(source.relative_to(workspace), safe_path(source).read_bytes()) for source in sources]
    main = next((data for path, data in files if path.as_posix() == "src/Main.lean"), None)
    if main is None or hashlib.sha256(main).hexdigest() != expected_solution:
        raise ValueError("Main.lean changed before verification began.")
    axioms = sorted(STANDARD_AXIOMS)
    names = project["theorem_names"]
    targets = [*names, *axioms, *PRIMITIVES, "Quot", "Quot.mk", "Quot.lift", "Quot.ind"]
    deadline = time.monotonic() + timeout
    bin_dir = runtime / "lean/bin"

    def invoke(profile, directory, argv, env, *, export=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Native proof verification timed out.")
        rc, out, err, expired, truncated = run(
            profile, argv, directory, env=env, timeout=remaining, allow_children=True,
            output_limit=192 * 1024**2 if export else 2 * 1024**2, memory=12 * 1024**3,
        )
        if not export:
            log.write(out.decode("utf-8", "replace"))
        stderr = err.decode("utf-8", "replace")
        if argv[1] == "comparator":
            stderr = stderr.replace(
                "WARNING: Sandbox disabled, this run is not trustworthy.",
                "The comparator and its kernels ran inside Windows AppContainer.",
            )
        log.write(stderr)
        log.flush()
        if expired or truncated:
            raise RuntimeError("Windows proof job exceeded its time or output limit.")
        if rc > 2:
            raise RuntimeError(f"Windows proof subprocess exited unexpectedly ({rc}).")
        return rc, out

    with build_lock(root / "jobs/verify-lock", timeout=timeout):
        judge, judge_dir, judge_profile = job_dir(root, "Judge", writable=False)
        with judge:
            for module in ("Challenge", "Main"):
                job, directory, profile = job_dir(root, module)
                with job:
                    packages = runtime / "packages"
                    rev = runner.scaffold(template, directory, _lake_package_name(project["id"]), packages)
                    (directory / "lakefile.toml").write_text(
                        _build_lakefile(project["id"], rev, packages.as_posix()), encoding="utf-8"
                    )
                    (directory / "Challenge.lean").write_bytes(challenge)
                    if module == "Main":
                        for rel, data in files:
                            target = directory / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(data)
                    env = job_env(runtime, directory)
                    rc, _ = invoke(profile, directory, [bin_dir / "lake.exe", "build", module], env)
                    if rc:
                        raise RuntimeError(f"Lake could not build the {module} snapshot (exit {rc}).")
                    rc, exported = invoke(
                        profile, directory,
                        [bin_dir / "lake.exe", "env", bin_dir / "leanexport.exe", module, "--", *targets],
                        env, export=True,
                    )
                    if rc or not exported:
                        raise RuntimeError(f"Lean could not export the {module} snapshot (exit {rc}).")
                (judge_dir / f"{module}.ndjson").write_bytes(exported)
            options = {
                "challenge_module": "Challenge", "solution_module": "Main",
                "theorem_names": names, "permitted_axioms": axioms,
                "external_kernels": {"nanoda": ["nanoda_bin"]} if mode == "plain" else {},
            }
            (judge_dir / "comparator.json").write_text(json.dumps(options), encoding="utf-8")
            # Lean 4.35 refuses to start with its Linux wrapper on Windows. All steps,
            # including this comparator and its kernels, run under the AppContainer.
            command = [
                bin_dir / "lake.exe", "comparator", "--inadvisably-no-sandbox",
                "--challenge-from-export", "Challenge.ndjson", "--solution-from-export", "Main.ndjson",
            ]
            if mode == "paranoid":
                command.append("--paranoid")
            rc, out = invoke(judge_profile, judge_dir, command, job_env(runtime, judge_dir / "tmp"))
    expected = {"Lean default", "nanoda"}
    if mode == "paranoid":
        expected.update(("Lean paranoid", "lean4lean", "con-leche", "con-ron"))
    output = out.decode("utf-8", "replace")
    accepts = {name for name in expected if f"{name} kernel accepts the solution" in output}
    if rc == 0 and (expected != accepts or "Your solution is okay!" not in output):
        raise RuntimeError("Comparator exited without all required verifier receipts.")
    return rc, sorted(accepts)
