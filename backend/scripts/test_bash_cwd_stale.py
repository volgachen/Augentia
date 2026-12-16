"""Offline checks for the bash tool's cwd relay when a directory disappears.

No network, no backend, no model: calls BashTool.execute() directly against a
throwaway temp dir. Run from backend/:  python scripts/test_bash_cwd_stale.py

Background: a session's turn died with `NotADirectoryError [WinError 267]`
after a command removed its own working directory. The cwd relay keeps the
last captured directory in ``BashTool._cwd`` and hands it to the next
``create_subprocess_exec(..., cwd=...)``. When that directory is gone the
spawn raises, the exception escapes the tool, and the whole turn fails.

Covers:
  1. the original bug: a command deletes its own cwd -> the next call still
     returns a result instead of raising
  2. after the relayed cwd dies the tool falls back to working_dir
  3. working_dir itself deleted -> the command still runs (process cwd)
  4. the normal relay path is unchanged: `cd sub` then `pwd` stays in sub
  5. background runs survive the same scenario
  6. spawn OSError -> retry with the process cwd; both failing -> readable
     tool error text, no exception
  7. the result's first line: `[cwd: ...]` when a command changed directory,
     a one-time `[工作目录 X 不存在，已切回 Y]` when it fell back, nothing
     when neither happened (also on the truncation path)
  8. a `pwd -P` outside the drive mounts (`/tmp`, `/usr/share`) is translated
     by `cygpath`, not guessed from the backend's drive; when cygpath is
     unavailable or refuses the path, the relayed cwd is left untouched
"""
import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import _common  # noqa: F401 — sys.path + logging

import app.adapters.tools  # noqa: F401 — triggers @register_tool side effects
from app.adapters.tools import bash as bash_module
from app.adapters.tools.registry import load_tools
from _common import fail, info, ok, section

FAILURES: list[str] = []


def check(condition: bool, label: str) -> None:
    if condition:
        ok(label)
    else:
        fail(label)
        FAILURES.append(label)


def norm(path: str) -> str:
    """Comparable form of a path: Windows drive-slash, resolved, case-folded.

    Handles the three shapes a path shows up in here: Git Bash's `/c/...` and
    `/tmp/...` (converted by the tool's own helper), Windows 8.3 short user
    names like `ZHIYAN~1.CHE` (expanded by realpath), and plain drive paths.
    """
    converted = bash_module._bash_to_windows_slash_path(str(path))
    if converted is None:
        # Only reachable if a test feeds a path cygpath cannot translate;
        # nothing in this script does, so make the mistake loud.
        raise ValueError(f"norm() got an untranslatable path: {path!r}")
    return os.path.normcase(os.path.realpath(converted).replace("\\", "/"))


def pwd_of(result: str) -> str:
    """The directory a `pwd -P` result reports (last non-empty output line).

    `pwd -P` is used on purpose: plain `pwd` prints Git Bash's logical
    `/tmp/...` mount for anything under %TEMP%, which the tool's converter
    would map onto `D:/tmp` (the Git install drive) — a path that exists on
    some hosts and is unrelated to the session.
    """
    lines = [ln.strip() for ln in result.splitlines() if ln.strip()]
    if not lines:
        return ""
    return norm(lines[-1])


def new_tool(working_dir: Path):
    (tool,) = load_tools(["bash"])
    tool.working_dir = str(working_dir)
    return tool


def first_line(result: str) -> str:
    return result.splitlines()[0] if result else ""


def cwd_note(result: str) -> str:
    """The `[cwd: ...]` segment of the first line, or '' when there is none."""
    line = first_line(result)
    if "[cwd: " not in line:
        return ""
    return line.split("[cwd: ", 1)[1].split("]", 1)[0]


def fallback_note(result: str) -> str:
    """The `[工作目录 ... 不存在，已切回 ...]` segment, or '' when absent."""
    line = first_line(result)
    start = line.find("[工作目录 ")
    if start == -1:
        return ""
    return line[start:].split("]", 1)[0] + "]"


def _names_path(text: str, path: str) -> bool:
    """Whether `text` contains a spelling of `path` (8.3 short names allowed).

    The note prints whatever the tool held, which on Windows can be the short
    form (`ZHIYAN~1.CHE`) of the long name `path` carries, so compare every
    `[A-Za-z]:[\\/]...` candidate found in the text after resolving it.
    """
    target = norm(path)
    for candidate in re.findall(r"[A-Za-z]:[/\\][^\s\]]+", text):
        if norm(candidate) == target:
            return True
    return False


async def run(tool, command: str, **kwargs) -> str:
    """execute(), failing the check instead of raising when the tool blows up."""
    try:
        return await tool.execute(command=command, **kwargs)
    except Exception as exc:  # noqa: BLE001 — an escaping exception is the bug
        FAILURES.append(f"execute raised {type(exc).__name__}")
        fail(f"execute({command!r}) raised {type(exc).__name__}: {exc}")
        return ""


def make_temp_dirs() -> tuple[Path, Path]:
    root = Path(tempfile.mkdtemp(prefix="augentia-bashcwd-"))
    wd = root / "wd"
    sub = wd / "sub"
    sub.mkdir(parents=True)
    return wd, sub


async def test_original_bug() -> None:
    section("1-2. original bug: a command deletes its own cwd")
    wd, sub = make_temp_dirs()
    tool = new_tool(wd)
    sub_posix = sub.as_posix()

    r = await run(tool, "mkdir -p sub && cd sub && pwd -P")
    check(pwd_of(r) == norm(sub), f"step 1 runs inside sub (got {pwd_of(r)})")
    check(tool._cwd is not None and norm(tool._cwd) == norm(sub),
          f"step 1 relays sub into _cwd (got {tool._cwd})")
    # cd changed the directory: the first line names the new one.
    check(norm(cwd_note(r)) == norm(sub) if cwd_note(r) else False,
          f"step 1 first line carries [cwd: sub] (got {first_line(r)!r})")

    r = await run(tool, f"cd '{sub_posix}' && rm -rf '{sub_posix}'")
    check("[exit code: 0]" in r, f"step 2 (rm -rf of own cwd) succeeds (got {r!r})")
    check(not sub.exists(), "step 2 actually removed sub")
    # The command removed the directory it ran in: say so on this result,
    # naming both that directory and where the next command will run.
    note = fallback_note(r)
    check(note != "", f"step 2 carries the fallback note (got {first_line(r)!r})")
    check(_names_path(note, sub), f"step 2 note names the removed directory (got {note!r})")
    check(_names_path(note, wd), f"step 2 note names the fallback directory (got {note!r})")
    check(cwd_note(r) == "", f"step 2 uses the fallback wording, not [cwd:] (got {first_line(r)!r})")

    # Before the fix this raised NotADirectoryError out of execute().
    r = await run(tool, "pwd -P")
    check(bool(r) and "[exit code: 0]" in r, f"step 3 returns a result, no exception (got {r!r})")
    check(pwd_of(r) == norm(wd), f"step 3 pwd falls back to working_dir (got {pwd_of(r)})")
    check(pwd_of(r) != norm(sub), "step 3 pwd is not the deleted directory")
    check(tool._cwd is None or norm(tool._cwd) == norm(wd),
          f"_cwd no longer points at the deleted dir (got {tool._cwd})")
    # Already reported on step 2; this one ran where it was supposed to.
    check(fallback_note(r) == "" and cwd_note(r) == "",
          f"step 3 does not repeat the note (got {first_line(r)!r})")

    r = await run(tool, "echo again && pwd -P")
    check(pwd_of(r) == norm(wd), "step 4 keeps running from working_dir")
    # Nothing moved on this one: the first line is back to the bare exit code.
    check(first_line(r) == "[exit code: 0]",
          f"step 4 has no cwd segment (got {first_line(r)!r})")
    shutil.rmtree(root_of(wd), ignore_errors=True)


def root_of(wd: Path) -> Path:
    return wd.parent


async def test_working_dir_deleted() -> None:
    section("3. working_dir itself deleted")
    wd, _sub = make_temp_dirs()
    tool = new_tool(wd)
    shutil.rmtree(wd)
    check(not wd.exists(), "working_dir removed before the call")

    r = await run(tool, "echo survived && pwd -P")
    check(bool(r) and "survived" in r, f"command still runs when working_dir is gone (got {r!r})")
    check("[exit code: 0]" in r, f"exit code 0 (got {r!r})")
    check(pwd_of(r) == norm(os.getcwd()), f"ran in the backend process cwd (got {pwd_of(r)})")
    check(pwd_of(r) != norm(wd), "pwd is not the deleted working_dir")
    check(tool._effective_cwd() is None, "_effective_cwd() returns None for a dead working_dir")
    # The fallback is reported once, naming both the missing dir and the real one.
    note = fallback_note(r)
    check(note != "", f"first line carries the fallback note (got {first_line(r)!r})")
    check(_names_path(note, wd),
          f"fallback note names the missing working_dir (got {note!r})")
    check("不存在" in note and "已切回" in note, f"fallback note wording (got {note!r})")
    check(first_line(r).startswith("[exit code: 0] [工作目录 "),
          f"fallback note sits on the exit-code line (got {first_line(r)!r})")
    # Next command: nothing changed, so no note.
    r = await run(tool, "echo again && pwd -P")
    check(fallback_note(r) == "" and cwd_note(r) == "",
          f"the note is not repeated on the next command (got {first_line(r)!r})")
    shutil.rmtree(root_of(wd), ignore_errors=True)


async def test_normal_relay() -> None:
    section("4. normal relay path unchanged")
    wd, sub = make_temp_dirs()
    tool = new_tool(wd)

    r = await run(tool, "cd sub")
    check("[exit code: 0]" in r, f"cd sub succeeds (got {r!r})")
    check(tool._cwd is not None and norm(tool._cwd) == norm(sub),
          f"relay captured sub (got {tool._cwd})")
    check(norm(cwd_note(r)) == norm(sub) if cwd_note(r) else False,
          f"a cd reports the new directory on the first line (got {first_line(r)!r})")

    r = await run(tool, "pwd -P")
    check(pwd_of(r) == norm(sub), f"second command still runs in sub (got {pwd_of(r)})")
    check(first_line(r) == "[exit code: 0]",
          f"a command without cd adds no cwd segment (got {first_line(r)!r})")

    r = await run(tool, "cd .. && pwd -P")
    check(pwd_of(r) == norm(wd), f"cd .. relays back to working_dir (got {pwd_of(r)})")
    check(tool._cwd is not None and norm(tool._cwd) == norm(wd),
          f"_cwd follows back to working_dir (got {tool._cwd})")
    check(norm(cwd_note(r)) == norm(wd) if cwd_note(r) else False,
          f"cd .. reports working_dir (got {first_line(r)!r})")
    shutil.rmtree(root_of(wd), ignore_errors=True)


async def test_background() -> None:
    section("5. background run after the cwd was deleted")
    wd, sub = make_temp_dirs()
    tool = new_tool(wd)
    sub_posix = sub.as_posix()

    r = await run(tool, f"cd '{sub_posix}' && pwd -P")
    check(pwd_of(r) == norm(sub), f"foreground call moves into sub (got {pwd_of(r)})")

    r = await run(tool, f"cd '{sub_posix}' && rm -rf '{sub_posix}'")
    check("[exit code: 0]" in r, f"removal of own cwd succeeds (got {r!r})")

    # Before the fix this raised NotADirectoryError out of execute().
    r = await run(tool, "pwd -P", run_in_background=True)
    check("Running in background" in r and "pid=" in r,
          f"background call returns pid + log path, no exception (got {r!r})")
    if "pid=" in r:
        log_path = r.split("written to:")[-1].strip()
        for _ in range(50):
            if os.path.isfile(log_path) and os.path.getsize(log_path) > 0:
                break
            await asyncio.sleep(0.1)
        with open(log_path, encoding="utf-8", errors="replace") as f:
            logged = f.read().strip()
        info(f"background log: {logged}")
        check(norm(logged) == norm(wd), f"background command ran in working_dir (got {logged})")
        # Detached processes are reaped by the OS; wait so Windows frees the
        # temp dir for cleanup.
        await asyncio.sleep(0.3)
    check(tool._cwd is None, f"stale _cwd cleared (got {tool._cwd})")
    shutil.rmtree(root_of(wd), ignore_errors=True)


async def test_spawn_oserror() -> None:
    section("6. spawn OSError: retry, then readable error text")

    class Boom(OSError):
        pass

    # 6a. First spawn fails, retry with cwd=None succeeds.
    #
    # The race this guards is "a valid cwd at the isdir() check, gone by the
    # time create_subprocess runs", so _effective_cwd is patched to return a
    # path that no longer exists — setting _cwd directly would just be
    # dropped by the isdir() check, which is case 1-2, not this one.
    wd, _sub = make_temp_dirs()
    tool = new_tool(wd)
    ghost = str(wd / "ghost")
    original_spawn = bash_module.BashTool._effective_cwd
    original_create = bash_module.BashTool._create_subprocess
    calls: list[str | None] = []

    async def flaky(self, bash_args, command, cwd, **kwargs):
        calls.append(cwd)
        if len(calls) == 1:
            raise Boom(267, "目录名称无效。")
        return await original_create(self, bash_args, command, cwd, **kwargs)

    # Only the first _effective_cwd() answers with the dead path; later calls
    # see the real working_dir again, as they would once the race has passed.
    cwd_answers = iter([ghost])
    bash_module.BashTool._effective_cwd = lambda self: next(cwd_answers, original_spawn(self))
    bash_module.BashTool._create_subprocess = flaky
    try:
        r = await run(tool, "echo retried")
        check(len(calls) == 2 and norm(calls[0]) == norm(ghost) and calls[1] is None,
              f"first attempt used the cwd, retry used None (got {calls})")
        check("retried" in r and "[exit code: 0]" in r, f"retried command produced output (got {r!r})")
        check(tool._cwd is None, f"_cwd cleared after the retry succeeded (got {tool._cwd})")
        # A retried spawn ran in the process cwd: reported once, both dirs named.
        note = fallback_note(r)
        check(note != "", f"a retried spawn carries the fallback note (got {first_line(r)!r})")
        check(_names_path(note, ghost),
              f"fallback note names the directory it could not use (got {note!r})")
        check(_names_path(note, os.getcwd()),
              f"fallback note names the process cwd it fell back to (got {note!r})")
        r = await run(tool, "pwd -P")
        check(pwd_of(r) == norm(wd),
              f"the call after a process-cwd retry resumes from working_dir (got {pwd_of(r)})")
    finally:
        bash_module.BashTool._effective_cwd = original_spawn
        bash_module.BashTool._create_subprocess = original_create
    shutil.rmtree(root_of(wd), ignore_errors=True)

    # 6b. Both attempts fail -> tool error text, no exception.
    wd, _sub = make_temp_dirs()
    tool = new_tool(wd)
    ghost = str(wd / "ghost")
    original_create = bash_module.BashTool._create_subprocess
    calls = []

    async def dead(self, bash_args, command, cwd, **kwargs):
        calls.append(cwd)
        raise Boom(267, "目录名称无效。")

    bash_module.BashTool._effective_cwd = lambda self: ghost
    bash_module.BashTool._create_subprocess = dead
    try:
        r = await run(tool, "echo never")
        check(len(calls) == 2, f"spawn was attempted twice (got {len(calls)})")
        check("[bash 无法启动]" in r, f"result carries the startup-failure marker (got {r!r})")
        check("Boom" in r and "目录名称无效。" in r, f"result names the error (got {r!r})")
        # cwd in the message may carry an 8.3 short name (ZHIYAN~1.CHE); compare resolved.
        shown = r.split("工作目录：", 1)[-1].strip()
        check(shown and norm(shown) == norm(ghost),
              f"result reports the original cwd (got {r!r})")
        check(tool._cwd is None, f"_cwd dropped after both attempts failed (got {tool._cwd})")

        r = await run(tool, "pwd -P", run_in_background=True)
        check("[bash 无法启动]" in r and len(calls) == 4,
              f"background path reports the same way (got {r!r}, attempts={len(calls) - 2})")
    finally:
        bash_module.BashTool._effective_cwd = original_spawn
        bash_module.BashTool._create_subprocess = original_create
    shutil.rmtree(root_of(wd), ignore_errors=True)


async def test_truncated_keeps_cwd_note() -> None:
    section("7. a truncated result keeps the cwd note on its first line")
    wd, sub = make_temp_dirs()
    tool = new_tool(wd)
    # Long output forces the truncation branch, which builds its own header.
    r = await run(tool, "cd sub && python -c \"print('x' * 5000)\"", max_output_length=200)
    check("[Truncated]" in r, f"output was truncated (got {first_line(r)!r})")
    check(first_line(r).startswith("[exit code: 0] [cwd: ") and _names_path(first_line(r), sub),
          f"truncated result still names the new cwd first (got {first_line(r)!r})")
    shutil.rmtree(root_of(wd), ignore_errors=True)


def _cygpath_w(path: str) -> str | None:
    """`cygpath -w path` with forward slashes, as this script's reference.

    Called directly (not through the module under test) so a bug in
    _msys_to_windows_path cannot make the expected value agree with it.
    None when cygpath is not on PATH; the /tmp check is then skipped, but the
    "do not guess" checks below still run, because they must hold either way.
    """
    cygpath = shutil.which("cygpath")
    if not cygpath:
        return None
    proc = subprocess.run([cygpath, "-w", path], capture_output=True, text=True, timeout=5)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip().replace("\\", "/")


async def test_cygpath_translation() -> None:
    section("8. non-drive paths go through cygpath; no cygpath, no guess")
    if os.name != "nt":
        info("not Windows: the converter is a passthrough here, skipping")
        return

    convert = bash_module._bash_to_windows_slash_path

    # 8a. The drive forms are untouched and cost no subprocess.
    check(convert("/d/Projects/x") == "D:/Projects/x",
          f"/d/Projects/x -> D:/Projects/x (got {convert('/d/Projects/x')!r})")
    check(convert("/c/Users/x") == "C:/Users/x",
          f"/c/Users/x -> C:/Users/x (got {convert('/c/Users/x')!r})")
    check(convert("D:/x") == "D:/x", f"D:/x -> D:/x (got {convert('D:/x')!r})")
    check(convert("d:\\x") == "D:/x", f"d:\\x -> D:/x (got {convert('d:\\x')!r})")

    # 8b. The bullseye: /tmp must be what Git Bash says it is, and must not be
    # the backend drive with /tmp bolted on. Before the fix this returned
    # D:/tmp — which exists on this host, so the tool would have accepted it.
    expected_tmp = _cygpath_w("/tmp")
    if expected_tmp is None:
        info("cygpath not found on PATH; the /tmp equality check is skipped")
    else:
        got = convert("/tmp")
        check(got == expected_tmp, f"/tmp -> cygpath's answer {expected_tmp} (got {got!r})")
        check(got is not None and norm(got) == norm(expected_tmp),
              f"/tmp resolves to the same place cygpath names (got {got!r})")
    guessed = convert("/tmp")
    check(guessed != "D:/tmp",
          f"/tmp is not mapped onto the backend drive (got {guessed!r})")

    # 8c. cygpath unavailable -> None, never a guess. _resolve_cygpath is
    # patched (the cached lookup), not shutil.which, so the test does not
    # depend on which of the two the implementation calls.
    real_resolve = bash_module._resolve_cygpath
    real_which = shutil.which
    bash_module._resolve_cygpath = lambda: None
    bash_module.shutil.which = lambda *_a, **_k: None
    try:
        for posix in ("/usr/share", "/tmp", "/home/me"):
            got = convert(posix)
            check(got is None, f"no cygpath: {posix} -> None (got {got!r})")
            # What the old code would have produced: the backend drive + path.
            old_guess = os.path.abspath(posix).replace("\\", "/")
            check(got != old_guess, f"no cygpath: {posix} is not guessed as {old_guess} (got {got!r})")
        check(convert("/d/Projects/x") == "D:/Projects/x" and convert("/c/Users/x") == "C:/Users/x",
              "no cygpath: the drive forms still convert (they need no cygpath)")
    finally:
        bash_module._resolve_cygpath = real_resolve
        bash_module.shutil.which = real_which

    # 8d. cygpath present but refusing the path (no Windows spelling) -> None.
    expected_proc = _cygpath_w("/proc/self")
    if expected_proc is not None and re.match(r"^[A-Za-z]:/", expected_proc):
        info("cygpath maps /proc/self onto a drive here; the refusal check is skipped")
    else:
        got = convert("/proc/self")
        check(got is None, f"a path cygpath cannot spell in Windows -> None (got {got!r})")

    # 8e. cygpath that fails (non-zero exit / crash / timeout) -> None.
    class _Refuser:
        returncode = 1
        stdout = "C:/should-not-be-used\n"

        def __init__(self, *args, **kwargs):
            pass

    class _Crasher:
        def __init__(self, *args, **kwargs):
            raise OSError("cannot spawn cygpath")

    class _Hanger:
        def __init__(self, *args, **kwargs):
            raise subprocess.TimeoutExpired(args[0] if args else "cygpath", 5)

    real_run = bash_module.subprocess.run
    real_resolve = bash_module._resolve_cygpath
    bash_module._resolve_cygpath = lambda: "cygpath"
    try:
        for stub, label in ((_Refuser, "non-zero exit"), (_Crasher, "OSError"), (_Hanger, "timeout")):
            bash_module.subprocess.run = stub
            got = convert("/usr/share")
            check(got is None, f"cygpath {label} -> None (got {got!r})")
    finally:
        bash_module.subprocess.run = real_run
        bash_module._resolve_cygpath = real_resolve

    # 8f. End to end: a command whose captured cwd cannot be translated leaves
    # the relayed cwd alone. The real bash run is kept (the side file is
    # written by the real wrapper) and only its content is swapped for an
    # untranslatable value, so no real `cd /usr/share` is ever executed.
    wd, sub = make_temp_dirs()
    tool = new_tool(wd)
    r = await run(tool, "cd sub && pwd -P")
    check(pwd_of(r) == norm(sub) and tool._cwd is not None and norm(tool._cwd) == norm(sub),
          f"8f setup: relay holds sub (got _cwd={tool._cwd!r})")

    real_read = bash_module._read_cwd_file
    seen: list[str] = []

    def stub_read(cwd_file: str) -> str | None:
        seen.append(cwd_file)
        with open(cwd_file, "w", encoding="utf-8") as f:
            f.write("/proc/self\n")
        return real_read(cwd_file)

    bash_module._read_cwd_file = stub_read
    try:
        r = await run(tool, "echo stayed && pwd -P")
    finally:
        bash_module._read_cwd_file = real_read
    check(len(seen) == 1 and all(not os.path.exists(p) for p in seen),
          f"8f: the side file was read and cleaned up (got {seen})")
    check("[exit code: 0]" in r and "stayed" in r, f"8f: command ran normally (got {first_line(r)!r})")
    check(tool._cwd is not None and norm(tool._cwd) == norm(sub),
          f"8f: an untranslatable cwd leaves _cwd unchanged (got {tool._cwd!r})")
    # This command did run in sub, so from the model's point of view nothing
    # moved: no [cwd:] and no fallback note on this result.
    check(cwd_note(r) == "" and fallback_note(r) == "",
          f"8f: no cwd note for a command that did not move (got {first_line(r)!r})")
    r = await run(tool, "pwd -P")
    check(pwd_of(r) == norm(sub), f"8f: the next command still runs in sub (got {pwd_of(r)})")
    check(first_line(r) == "[exit code: 0]",
          f"8f: and the one after reports a plain exit code (got {first_line(r)!r})")
    shutil.rmtree(root_of(wd), ignore_errors=True)


async def main() -> int:
    for func in (test_original_bug, test_working_dir_deleted, test_normal_relay,
                 test_background, test_spawn_oserror, test_truncated_keeps_cwd_note,
                 test_cygpath_translation):
        await func()
    if FAILURES:
        print(f"\n{len(FAILURES)} CHECK(S) FAILED")
        return 1
    print("\nALL BASH CWD STALE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
