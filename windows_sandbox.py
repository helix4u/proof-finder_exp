"""Capability-free AppContainer execution for native Proof Finder jobs.

Processes run with restricted capabilities and in a bounded Windows Job Object.
"""

from __future__ import annotations

import ctypes as C
import msvcrt
import os
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from ctypes import wintypes as W
from pathlib import Path

PROFILE = "Helix4u.HermesProofFinder"
STD_HANDLES = 0x100
HANDLE_LIST = 0x20002
SECURITY_CAPABILITIES = 0x20009
CHILD_PROCESS_POLICY = 0x2000E
STARTUPINFO_EX = 0x80000
UNICODE_ENVIRONMENT = 0x400
SUSPENDED = 0x4
WAIT_OBJECT_0 = 0
MAX_OUTPUT = 12 * 1024 * 1024
JOB_KILL_ON_CLOSE = 0x2000
JOB_ACTIVE_PROCESS = 0x8
JOB_MEMORY = 0x200

kernel = C.WinDLL("kernel32", use_last_error=True)
userenv = C.WinDLL("userenv", use_last_error=True)
advapi = C.WinDLL("advapi32", use_last_error=True)
P = C.c_void_p
SIZE = C.c_size_t


def _api(lib, name, result, *params):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = params
    return fn


def _check(ok):
    if not ok:
        raise C.WinError(C.get_last_error())


class Capabilities(C.Structure):
    _fields_ = [("sid", P), ("caps", P), ("count", W.DWORD), ("reserved", W.DWORD)]


class StartupInfo(C.Structure):
    _fields_ = [
        ("cb", W.DWORD),
        ("reserved", P),
        ("desktop", P),
        ("title", P),
        ("x", W.DWORD),
        ("y", W.DWORD),
        ("width", W.DWORD),
        ("height", W.DWORD),
        ("x_count", W.DWORD),
        ("y_count", W.DWORD),
        ("fill", W.DWORD),
        ("flags", W.DWORD),
        ("show", W.WORD),
        ("reserved_count", W.WORD),
        ("reserved_data", P),
        ("stdin", W.HANDLE),
        ("stdout", W.HANDLE),
        ("stderr", W.HANDLE),
    ]


class StartupInfoEx(C.Structure):
    _fields_ = [("info", StartupInfo), ("attributes", P)]


class ProcessInfo(C.Structure):
    _fields_ = [
        ("process", W.HANDLE),
        ("thread", W.HANDLE),
        ("pid", W.DWORD),
        ("tid", W.DWORD),
    ]


class BasicLimits(C.Structure):
    _fields_ = [
        ("process_time", C.c_longlong), ("job_time", C.c_longlong), ("flags", W.DWORD),
        ("min_ws", SIZE), ("max_ws", SIZE), ("active", W.DWORD), ("affinity", SIZE),
        ("priority", W.DWORD), ("scheduling", W.DWORD),
    ]


class ExtendedLimits(C.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io", C.c_ulonglong * 6), ("process_memory", SIZE),
        ("job_memory", SIZE), ("peak_process_memory", SIZE), ("peak_job_memory", SIZE),
    ]


@contextmanager
def profile_sid(profile, *, create=False):
    sid = P()
    if create:
        create_profile = _api(
            userenv,
            "CreateAppContainerProfile",
            C.c_long,
            W.LPCWSTR,
            W.LPCWSTR,
            W.LPCWSTR,
            P,
            W.DWORD,
            C.POINTER(P),
        )
        code = create_profile(
            profile, "Hermes Proof Finder", "Isolated proof verification", None, 0, C.byref(sid)
        )
        if code not in (0, -2147024713):  # already exists
            raise OSError(
                f"CreateAppContainerProfile failed with HRESULT {code & 0xFFFFFFFF:#x}"
            )
    if not sid.value:
        derive = _api(
            userenv,
            "DeriveAppContainerSidFromAppContainerName",
            C.c_long,
            W.LPCWSTR,
            C.POINTER(P),
        )
        code = derive(profile, C.byref(sid))
        if code != 0:
            raise OSError(
                f"AppContainer SID lookup failed with HRESULT {code & 0xFFFFFFFF:#x}"
            )
    try:
        yield sid
    finally:
        _api(advapi, "FreeSid", P, P)(sid)


def provision_sid(profile) -> str:
    """Explicit installation step. Runtime launches do not edit profiles or ACLs."""
    return get_sid(profile, create=True)


def get_sid(profile, *, create=False) -> str:
    with profile_sid(profile, create=create) as sid:
        value = P()
        _check(
            _api(advapi, "ConvertSidToStringSidW", W.BOOL, P, C.POINTER(P))(
                sid, C.byref(value)
            )
        )
        try:
            return C.wstring_at(value)
        finally:
            _api(kernel, "LocalFree", P, P)(value)


@contextmanager
def _attributes(handles, sid, allow_children):
    initialize = _api(
        kernel,
        "InitializeProcThreadAttributeList",
        W.BOOL,
        P,
        W.DWORD,
        W.DWORD,
        C.POINTER(SIZE),
    )
    update = _api(
        kernel, "UpdateProcThreadAttribute", W.BOOL, P, W.DWORD, SIZE, P, SIZE, P, P
    )
    size = SIZE()
    count = 2 if allow_children else 3
    initialize(None, count, 0, C.byref(size))
    storage = C.create_string_buffer(size.value)
    _check(initialize(storage, count, 0, C.byref(size)))
    capabilities = Capabilities(sid, None, 0, 0)
    child_policy = W.DWORD(1)
    try:
        entries = [
            (HANDLE_LIST, handles),
            (SECURITY_CAPABILITIES, capabilities),
        ]
        if not allow_children:
            entries.append((CHILD_PROCESS_POLICY, child_policy))
        for key, data in entries:
            _check(update(storage, 0, key, C.byref(data), C.sizeof(data), None, None))
        yield storage
    finally:
        _api(kernel, "DeleteProcThreadAttributeList", None, P)(storage)


def _spawn(profile, command, cwd, streams, variables, allow_children):
    exe = str(command[0])
    command_line = C.create_unicode_buffer(
        subprocess.list2cmdline(list(map(str, command)))
    )
    system_root = os.environ["SystemRoot"]
    local = os.environ[
        "LOCALAPPDATA"
    ]  # Windows resolves the AppContainer's profile here.
    values = {"LOCALAPPDATA": local, "SYSTEMROOT": system_root, "WINDIR": system_root, **variables}
    env = C.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in sorted(values.items())) + "\0\0")
    info = ProcessInfo()
    fds = [stream.fileno() for stream in streams]
    handles = (W.HANDLE * 3)(*(msvcrt.get_osfhandle(fd) for fd in fds))
    startup = StartupInfoEx()
    startup.info.cb = C.sizeof(startup)
    startup.info.flags = STD_HANDLES
    startup.info.stdin, startup.info.stdout, startup.info.stderr = handles
    create = _api(
        kernel,
        "CreateProcessW",
        W.BOOL,
        W.LPCWSTR,
        W.LPWSTR,
        P,
        P,
        W.BOOL,
        W.DWORD,
        P,
        W.LPCWSTR,
        P,
        C.POINTER(ProcessInfo),
    )
    with profile_sid(profile) as sid, _attributes(handles, sid, allow_children) as attributes:
        startup.attributes = C.cast(attributes, P)
        try:
            for fd in fds:
                os.set_inheritable(fd, True)
            _check(
                create(
                    exe,
                    command_line,
                    None,
                    None,
                    True,
                    STARTUPINFO_EX | UNICODE_ENVIRONMENT | SUSPENDED,
                    env,
                    str(cwd),
                    C.byref(startup),
                    C.byref(info),
                )
            )
        finally:
            for fd in fds:
                os.set_inheritable(fd, False)
    return info


def process_identity(pid):
    """Use the process creation FILETIME with the PID to recognize a worker."""
    handle = _api(kernel, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)(0x1000, False, pid)
    if not handle:
        return None
    stamps = [W.FILETIME() for _ in range(4)]
    try:
        ok = _api(kernel, "GetProcessTimes", W.BOOL, W.HANDLE, *[C.POINTER(W.FILETIME)] * 4)(
            handle, *(C.byref(stamp) for stamp in stamps)
        )
        return (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime if ok else None
    finally:
        _api(kernel, "CloseHandle", W.BOOL, W.HANDLE)(handle)


def grant(path: Path, sid: str, rights: str) -> None:
    """Grant one identity access to a prepared runtime or job directory."""
    subprocess.run(
        [str(Path(os.environ["SYSTEMROOT"]) / "System32/icacls.exe"), str(path),
         "/grant:r", f"*{sid}:{rights}"],
        check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def run(profile, command, cwd, *, env=None, source=b"", timeout=30,
        allow_children=False, output_limit=MAX_OUTPUT, memory=1024**3):
    """Run as AppContainer, with bounded output and one owned process tree."""
    close = _api(kernel, "CloseHandle", W.BOOL, W.HANDLE)
    wait = _api(kernel, "WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
    terminate = _api(kernel, "TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
    exit_code = _api(kernel, "GetExitCodeProcess", W.BOOL, W.HANDLE, C.POINTER(W.DWORD))
    job = _api(kernel, "CreateJobObjectW", W.HANDLE, P, W.LPCWSTR)(None, None)
    _check(job)
    info = None
    assigned = False
    with tempfile.TemporaryFile("w+b") as input_stream:
        input_stream.write(source)
        input_stream.seek(0)
        pipes = [os.pipe(), os.pipe()]
        with (
            os.fdopen(pipes[0][0], "rb", buffering=0) as out_read,
            os.fdopen(pipes[0][1], "wb", buffering=0) as out_write,
            os.fdopen(pipes[1][0], "rb", buffering=0) as err_read,
            os.fdopen(pipes[1][1], "wb", buffering=0) as err_write,
        ):
            buffers = [bytearray(), bytearray()]
            overflow = threading.Event()
            threads = []

            def drain(pipe, buffer):
                while chunk := pipe.read(65536):
                    room = output_limit - len(buffer)
                    buffer.extend(chunk[:room])
                    if len(chunk) > room:
                        overflow.set()
                        terminate(job, 125)

            try:
                limits = ExtendedLimits()
                limits.basic.flags = JOB_KILL_ON_CLOSE | JOB_ACTIVE_PROCESS | JOB_MEMORY
                limits.basic.active = 12 if allow_children else 1
                limits.job_memory = memory
                _check(_api(kernel, "SetInformationJobObject", W.BOOL, W.HANDLE,
                            C.c_int, P, W.DWORD)(job, 9, C.byref(limits), C.sizeof(limits)))
                info = _spawn(profile, command, cwd, (input_stream, out_write, err_write), env or {}, allow_children)
                _check(_api(kernel, "AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)(job, info.process))
                assigned = True
                out_write.close()
                err_write.close()
                for pipe, buffer in zip((out_read, err_read), buffers):
                    thread = threading.Thread(target=drain, args=(pipe, buffer))
                    thread.start()
                    threads.append(thread)
                resumed = _api(kernel, "ResumeThread", W.DWORD, W.HANDLE)(info.thread)
                _check(resumed != 0xFFFFFFFF)
                result = wait(info.process, max(1, int(timeout * 1000)))
                if result not in (WAIT_OBJECT_0, 0x102):
                    raise C.WinError(C.get_last_error())
                rc = W.DWORD()
                _check(exit_code(info.process, C.byref(rc)))
                timed_out = result == 0x102
            finally:
                if info and not assigned:
                    _api(kernel, "TerminateProcess", W.BOOL, W.HANDLE, W.UINT)(info.process, 1)
                if assigned:
                    terminate(job, 124)
                if info:
                    wait(info.process, 5000)
                    close(info.thread)
                    close(info.process)
                for thread in threads:
                    thread.join()
                close(job)
    return (124 if timed_out else 125 if overflow.is_set() else rc.value,
            bytes(buffers[0]), bytes(buffers[1]), timed_out, overflow.is_set())
