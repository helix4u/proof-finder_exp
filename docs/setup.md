# Setup and configuration

Configure the Lean 4 execution environment, optional computational math and LaTeX tools, and
plugin settings.

## 1. Install Lean 4 and system tools

For native Windows, see [Native Windows setup](#native-windows-setup). For Linux, macOS, or an explicitly selected WSL runner:

1. Install [`elan`](https://github.com/leanprover/elan#installation) (Lean 4 toolchain manager).
2. On Debian / Ubuntu / WSL, install search, sandboxing, and optional PDF rendering packages:

```bash
sudo apt-get update && sudo apt-get install -y ripgrep bubblewrap poppler-utils
```

For Phase C paper compilation, install [`tectonic`](https://tectonic-typesetting.github.io/) (or
`texlive` with `pdflatex`).

## 2. Optional `math_python` scientific environment

`math_python` automatically uses `<workspaces_root>/.pyvenv/bin/python` if present, falling back
to system `python3`. To give workers symbolic and SMT packages:

```bash
python3 -m venv ~/proof-finder-workspaces/.pyvenv
~/proof-finder-workspaces/.pyvenv/bin/pip install sympy numpy scipy mpmath z3-solver
```

## 3. Initialize the shared Mathlib base workspace

Open **Proofs** (`/proofs`) in Hermes Desktop and click **Setup Mathlib**. This creates
`<workspaces_root>/_base` using the configured `lean_toolchain` and downloads prebuilt Mathlib
`.olean` caches via `lake exe cache get`. New projects hardlink `.lake/packages` from `_base`
with near-zero extra disk usage.

If you already have a prebuilt Lean/Mathlib checkout on the same filesystem, point
`mathlib_template_dir` at it to skip downloading.

## 4. Plugin settings (`config.yaml`)

Configure under `plugins.entries.proof-finder.settings` (environment variables override config):

| Setting | Env override | Default | Description |
| --- | --- | --- | --- |
| `runner_mode` | `PROOF_FINDER_RUNNER_MODE` | `"auto"` | `"auto"` (`windows` on Windows, `local` on Linux/macOS), `"local"`, `"windows"`, or `"wsl"` |
| `wsl_distro` | `PROOF_FINDER_WSL_DISTRO` | `"Ubuntu"` | WSL distribution name on Windows; set `""` to use the default WSL distribution |
| `windows_scratch_toolchain` | — | `""` | Optional native Windows Lean installation containing `bin/lean.exe` and `bin/lake.exe` |
| `windows_scratch_workspace` | — | `""` | Native Windows Mathlib template for new projects and scratch work |
| `windows_sandbox_root` | — | `""` | Provisioned native verification and Python sandbox, with read-only runtime and a separate jobs directory |

| `workspaces_root` | `PROOF_FINDER_WORKSPACES_ROOT` | `"~/proof-finder-workspaces"` | Directory inside the runner holding `_base` and per-project workspaces |
| `mathlib_template_dir` | `PROOF_FINDER_MATHLIB_TEMPLATE` | `""` | Optional existing prebuilt Mathlib template directory |
| `lean_toolchain` | `PROOF_FINDER_LEAN_TOOLCHAIN` | `"leanprover/lean4:v4.35.0"` | Lean 4 toolchain used when bootstrapping `_base` |
| `default_timeout_seconds` | — | `90` | Timeout for warm Lean LSP checks and goal queries |
| `comparator_timeout_seconds` | — | `7200` | Timeout for async `lake comparator` runs (`--paranoid` allows at least `14400`) |
| `paper_author_name` | `PROOF_FINDER_PAPER_AUTHOR` | `"Hermes Agent"` | Author name in Phase C LaTeX preambles and PDF metadata |
| `paper_author_affiliation` | `PROOF_FINDER_PAPER_AFFILIATION` | `""` | Optional affiliation line in Phase C LaTeX preambles and PDF metadata |
| `paper_referee_model` | `PROOF_FINDER_PAPER_REFEREE_MODEL` | `""` | Optional fallback cross-model referee ID for Phase C when none is set on the campaign |
| `paper_referee_provider` | `PROOF_FINDER_PAPER_REFEREE_PROVIDER` | `""` | Optional provider for `paper_referee_model` |

Example `config.yaml` snippet:

```yaml
plugins:
  enabled:
    - proof-finder
  entries:
    proof-finder:
      settings:
        runner_mode: auto
        workspaces_root: ~/proof-finder-workspaces
        paper_author_name: "Your Name"
        paper_author_affiliation: "Your Lab"
```

## Native Windows setup

Use a native **Lean 4.35.0** Windows toolchain, with its full distribution layout and the
comparator kernels, and a prebuilt Mathlib template for that same toolchain. Set
`windows_scratch_toolchain` to the Lean distribution root and `windows_scratch_workspace`
to the directory containing `lean-toolchain`, `lake-manifest.json`, and `.lake/packages`.
New projects share those cached Mathlib packages. Alternatively, point
`windows_scratch_toolchain` at the native distribution and initialize Mathlib from the
Proofs page with Git for Windows on the host PATH. These settings contain local
absolute paths and belong only in the user's own Hermes configuration.

For verification and `math_python`, provision a dedicated directory and assign it to
`windows_sandbox_root`. The runtime expects the following layout:

```text
runtime/
  lean/      Full native Lean distribution, including bin/lake.exe, bin/leanexport.exe,
             bin/nanoda_bin.exe and the paranoid comparator kernels
  packages/  Prebuilt Mathlib packages copied from the template's .lake/packages
  python/    Standalone native Python runtime with python.exe and its standard library
  shims/     Native which.exe built from windows_path_tools.cs, plus Git for Windows
             and the DLLs its local executable needs
  ready     Empty marker created only after provisioning the runtime
jobs/      Plugin-managed, disposable per-job workspaces
```

Create the capability-free AppContainer profiles named by `windows_sandbox.PROFILE` with the
suffixes `.Challenge`, `.Main`, `.Judge`, and `.Math`. The helper
`windows_sandbox.provision_sid(profile_name)` creates an identity and returns its SID. It is a
setup operation. Use those specific SIDs to grant inherited read and execute access on
`runtime`. Keep broad write grants off both directories. Proof Finder grants each identity
access to its own job when launching it. Only the dedicated temp directory in the Judge job
is writable by that identity. Mark the runtime ready after toolchain, package, and permission
setup is complete. Restart the local Hermes backend after configuration changes and check
Proofs for native Lean and Mathlib readiness before launching verification.

The plugin does not download or provision the sandbox bundle automatically. Python jobs
have no network capability and use the standalone runtime's standard library and provisioned
packages. Existing projects explicitly recorded as WSL projects continue to use their
recorded runner. New projects use the configured runner.

To run the native integration test on a provisioned Windows machine, point
`PF_WINDOWS_TEST_TOOLCHAIN`, `PF_WINDOWS_TEST_MATHLIB`, and `PF_WINDOWS_TEST_SANDBOX` at the
three corresponding directories and run `pytest tests/test_native_workflow.py`.

## 5. Ledger and board storage

- Proof ledger SQLite database: `<hermes home>/plugin-data/proof-finder/data.db`
- Campaign Kanban board: `<hermes home>/kanban/boards/proof-finder/kanban.db`
- Lean workspaces: `<workspaces_root>/<project-slug>/`
