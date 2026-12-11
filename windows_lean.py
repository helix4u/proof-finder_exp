"""Native Windows project and scratch runners for Proof Finder."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from .runner import LeanRunner, _NO_WINDOW, _MATHLIB_SEED_PACKAGES


def hidden_console():
    """Give Lake a hidden console for child processes that inherit it."""
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": startup, "creationflags": subprocess.CREATE_NEW_CONSOLE}


class WindowsRunner(LeanRunner):
    def __init__(self, config):
        super().__init__(config)
        self.mode = "windows"

    def _toolchain(self):
        configured = self.config.windows_scratch_toolchain
        if configured:
            return Path(configured).expanduser().resolve()
        lake = shutil.which("lake.exe")
        if lake:
            return Path(lake).parent.parent
        raise RuntimeError("Install native Lean or configure windows_scratch_toolchain.")

    def _tool_env(self):
        bin_dir = self._toolchain() / "bin"
        lean = bin_dir / "lean.exe"
        lake = bin_dir / "lake.exe"
        if not lean.is_file() or not lake.is_file():
            raise RuntimeError(f"Native Windows Proof Finder needs lean.exe and lake.exe in {bin_dir}.")
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join((str(bin_dir), env.get("PATH", "")))
        return bin_dir, env

    def spawn_lean_server(self, workspace: str) -> subprocess.Popen[bytes]:
        bin_dir, env = self._tool_env()
        lean, lake = bin_dir / "lean.exe", bin_dir / "lake.exe"
        # Ask Lake for its workspace environment, then own the actual server process.
        lake_env = subprocess.run(
            [str(lake), "env"],
            cwd=workspace,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            **hidden_console(),
            timeout=60,
        )
        if lake_env.returncode:
            raise RuntimeError(f"Native Windows Lake could not prepare the workspace: {lake_env.stderr.strip()}")
        env.update(
            (name.upper(), value)
            for name, separator, value in (line.partition("=") for line in lake_env.stdout.splitlines())
            if separator and name
        )
        return subprocess.Popen(
            [str(lean), "--server"],
            cwd=workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **hidden_console(),
        )

    def file_uri(self, path: str) -> str:
        return Path(path).as_uri()

    def run_bash(self, *args, **kwargs):
        raise RuntimeError("This operation requires a native Windows runner implementation.")

    def run_math_python(self, code, *, timeout=30.0, max_output_chars=16384):
        payload = json.dumps({
            "sandbox": self.config.windows_sandbox_root, "code": code,
            "timeout": timeout, "max_output_chars": max_output_chars,
        })
        worker = Path(__file__).with_name("windows_verify_worker.py")
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(worker), "--math"], input=payload,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            timeout=445, **hidden_console(),
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Native Python sandbox worker failed.")
        return json.loads(result.stdout)

    def expand_path(self, raw_path: str) -> str:
        return Path(raw_path).expanduser().resolve().as_posix()

    def path_exists(self, path: str) -> bool:
        return safe_path(path).exists()

    def read_text(self, path: str) -> str:
        return safe_path(path).read_text(encoding="utf-8")

    def write_text(self, path: str, content: str) -> None:
        target = safe_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    def file_sha256(self, path: str) -> str:
        import hashlib
        return hashlib.sha256(safe_path(path).read_bytes()).hexdigest()

    def detect_mathlib_template(self) -> str | None:
        path = self.config.windows_scratch_workspace or self.config.mathlib_template_dir or self.base_template_path()
        root = Path(self.expand_path(path))
        if (root / "lake-manifest.json").is_file() and (root / ".lake/packages/mathlib").is_dir():
            return root.as_posix()
        return None

    def mathlib_path(self) -> Path:
        template = self.detect_mathlib_template()
        if template is None:
            raise RuntimeError("Initialize the native Mathlib workspace first.")
        return Path(template) / ".lake/packages"

    def workspace_packages(self, workspace) -> Path:
        path = Path(workspace)
        manifest = path / "lake-manifest.json"
        if manifest.is_file():
            return path / json.loads(manifest.read_text(encoding="utf-8")).get("packagesDir", ".lake/packages")
        return self.mathlib_path()

    def run_lake(self, args, *, cwd=None, stdin_text=None, timeout=120, extra_env=None):
        bin_dir, env = self._tool_env()
        result = subprocess.run(
            [str(bin_dir / "lake.exe"), *args], cwd=cwd, env={**env, **(extra_env or {})},
            input=stdin_text, capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout, **hidden_console(),
        )
        return result.returncode, result.stdout, result.stderr

    def scaffold(self, template, workspace, package, packages=None):
        root = safe_path(workspace)
        for path in ("src/Lemmas", ".lake", "logs"):
            safe_path(root / path).mkdir(parents=True, exist_ok=True)
        manifest = json.loads((Path(template) / "lake-manifest.json").read_text(encoding="utf-8"))
        manifest["packages"] = [item for item in manifest["packages"] if item["name"] in _MATHLIB_SEED_PACKAGES]
        manifest["name"] = package
        source = Path(packages) if packages else self.mathlib_path()
        manifest["packagesDir"] = source.as_posix()
        self.write_text(str(root / "lean-toolchain"), (Path(template) / "lean-toolchain").read_text(encoding="utf-8"))
        self.write_text(str(root / "lake-manifest.json"), json.dumps(manifest, indent=2) + "\n")
        mathlib = next(item for item in manifest["packages"] if item["name"] == "mathlib")
        return mathlib.get("inputRev") or mathlib["rev"]

    def probe_environment(self, *, include_paths=False):
        from .runner import get_setup_state
        template = self.detect_mathlib_template()
        sandbox = Path(self.config.windows_sandbox_root) if self.config.windows_sandbox_root else None
        sandbox_ready = bool(sandbox and (sandbox / "runtime/lean/bin/lake.exe").is_file()
                             and (sandbox / "runtime/python/python.exe").is_file()
                             and (sandbox / "runtime/ready").is_file())
        try:
            bin_dir, env = self._tool_env()
            lean = subprocess.check_output([str(bin_dir / "lean.exe"), "--version"], text=True,
                                           env=env, timeout=15, creationflags=_NO_WINDOW).strip()
            lake = subprocess.check_output([str(bin_dir / "lake.exe"), "--version"], text=True,
                                           env=env, timeout=15, creationflags=_NO_WINDOW).strip()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return {"ready": False, "toolchain_ready": False, "template_ready": bool(template),
                    "sandbox_ready": sandbox_ready, "runner_mode": self.mode, "error": str(exc)}
        return {"ready": bool(template), "toolchain_ready": True, "template_ready": bool(template),
                "sandbox_ready": sandbox_ready, "runner_mode": self.mode, "wsl_distro": "",
                "lean_version": lean, "lake_version": lake, "bwrap": False, "nanoda": True,
                "ripgrep": bool(shutil.which("rg.exe")), "setup": get_setup_state(),
                "error": "" if template else "Mathlib base workspace is not initialized yet.",
                **({"mathlib_template": template, "workspaces_root": self.expand_path(self.config.workspaces_root)}
                   if include_paths else {})}

    def bootstrap_base_template(self, *, seed_from=None, lean_toolchain=None):
        if seed_from:
            raise ValueError("Configure windows_scratch_workspace to use an existing native Mathlib template.")
        toolchain = lean_toolchain or self.config.lean_toolchain
        tag = toolchain.rsplit(":", 1)[-1]
        if not tag or any(not (c.isalnum() or c in ".-") for c in tag):
            raise ValueError("Invalid Lean toolchain tag.")
        base = self.config.windows_scratch_workspace or self.base_template_path()
        self.write_text(f"{base}/lean-toolchain", toolchain + "\n")
        self.write_text(f"{base}/lakefile.toml", (
            'name = "ProofFinderBase"\nsrcDir = "src"\ndefaultTargets = ["Scratch"]\n'
            '[[require]]\nname = "mathlib"\n'
            'git = "https://github.com/leanprover-community/mathlib4"\n'
            f'rev = "{tag}"\n[[lean_lib]]\nname = "Scratch"\n'
        ))
        self.write_text(f"{base}/src/Scratch.lean", "import Mathlib\n")
        for cmd in (["update"], ["exe", "cache", "get"]):
            rc, out, err = self.run_lake(cmd, cwd=base, timeout=1200,
                                         extra_env={"MATHLIB_NO_CACHE_ON_UPDATE": "1"})
            if rc:
                raise RuntimeError(f"Native Mathlib setup failed: {(err or out)[-1200:]}")
        return {"ok": True, "template_ready": True, "mode": "downloaded", "toolchain": toolchain}


def safe_path(path) -> Path:
    """Reject Windows alternate streams, device names and reparse points."""
    candidate = Path(path).absolute()
    if not re.fullmatch(r"[A-Za-z]:", candidate.drive) or any(
        part in (".", "..") or any(c in part for c in ':*?"<>|') or part.endswith((" ", "."))
        or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", part.split(".")[0])
        for part in candidate.parts[1:]
    ):
        raise ValueError(f"Unsafe Windows proof path: {path}")
    for part in reversed((candidate, *candidate.parents)):
        if part.is_symlink() or part.is_junction():
            raise ValueError(f"Linked paths are not allowed in native proof workspaces: {part}")
    return candidate


@contextmanager
def build_lock(workspace, timeout=300):
    import msvcrt

    path = safe_path(Path(workspace) / ".lake/.pf-build.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        deadline = time.monotonic() + timeout
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (13, 36):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("Another process is building this proof workspace.") from None
                time.sleep(0.15)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def project_runner(project=None, config=None):
    from .runner import load_runner_config

    settings = config or load_runner_config()
    mode = project.get("runner_mode") if project else None
    if mode == "windows" or (not mode and settings.effective_mode == "windows"):
        return WindowsRunner(settings)
    if mode == "local":
        settings = replace(settings, mode="local")
    elif mode == "wsl":
        settings = replace(settings, mode=mode, wsl_distro=project.get("wsl_distro", settings.wsl_distro))
    return LeanRunner(settings)


def scratch_lean_context(runner: LeanRunner) -> tuple[LeanRunner, str]:
    config = runner.config
    if runner.mode == "windows":
        workspace = runner.detect_mathlib_template()
        if not workspace:
            raise RuntimeError("Mathlib base workspace is not initialized yet. Open Proofs -> Setup Mathlib.")
        return runner, workspace
    if os.name == "nt" and runner.mode != "wsl" and (config.windows_scratch_toolchain or config.windows_scratch_workspace):
        if not config.windows_scratch_toolchain or not config.windows_scratch_workspace:
            raise RuntimeError("Configure both windows_scratch_toolchain and windows_scratch_workspace.")
        workspace = Path(config.windows_scratch_workspace).expanduser().resolve()
        if not (workspace / "lake-manifest.json").is_file():
            raise RuntimeError(f"Native Windows scratch Mathlib workspace is not initialized: {workspace}")
        return WindowsRunner(config), workspace.as_posix()

    workspace = runner.detect_mathlib_template()
    if not workspace:
        raise RuntimeError("Mathlib base workspace is not initialized yet. Open Proofs -> Setup Mathlib.")
    return runner, workspace.rstrip("/")
