import asyncio
import contextlib
import locale
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool

# Logs for truncated/background runs live here so the full output survives
# beyond a single ToolResult string.
_LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "..", "tmp", "bash")

_DEFAULT_TIMEOUT = 120
_DEFAULT_MAX_OUTPUT = 8192
_BASH_PATH_ENV = "AGENT_BASH_PATH"

# CWD relay: each bash call spawns a fresh subshell, so a trailing `cd` would
# normally evaporate before the next call. Like Claude Code's BashTool, we don't
# keep a persistent shell — instead we capture `pwd` to a side file after each
# command and feed it back as the cwd of the next one. The capture wrapper uses
# sh syntax (`$?`, `pwd`), so only enable it when commands run under a resolved
# bash executable. If bash cannot be resolved, we fall back to the platform's
# default shell and skip cwd relay to preserve the old behavior.


def _resolve_bash() -> str | None:
    """Resolve the Bash executable, preferring explicit configuration over PATH."""
    configured = os.environ.get(_BASH_PATH_ENV)
    if configured:
        configured_path = os.path.expandvars(os.path.expanduser(configured.strip()))
        if os.path.isfile(configured_path):
            return configured_path
        resolved_configured = shutil.which(configured_path)
        if resolved_configured:
            return resolved_configured

    return shutil.which("bash")


def _log_path() -> str:
    os.makedirs(_LOG_DIR, exist_ok=True)
    name = f"bash-{int(time.time())}-{uuid.uuid4().hex[:8]}.log"
    return os.path.abspath(os.path.join(_LOG_DIR, name))


def _cwd_file() -> str:
    os.makedirs(_LOG_DIR, exist_ok=True)
    name = f"cwd-{int(time.time())}-{uuid.uuid4().hex[:8]}.txt"
    return os.path.abspath(os.path.join(_LOG_DIR, name))


def _windows_slash_path(path: str) -> str:
    """Normalize a Windows path to drive-slash form, e.g. E:/repo."""
    if os.name != "nt":
        return path
    return os.path.abspath(path).replace("\\", "/")


# Git Bash's `cygpath`, resolved once. None when it is not on PATH (a Git Bash
# without it, or a non-Windows host). Tests patch this to exercise the
# "cygpath unavailable" branch.
_cygpath: str | None = None
_cygpath_resolved = False


def _resolve_cygpath() -> str | None:
    """Locate `cygpath` on the first call and remember the answer.

    Resolved lazily so importing the module never touches the filesystem, and
    cached so the per-command hot path does not fork `which` every time. A
    missing cygpath is cached too: this is a per-process fact, not something
    that changes between two bash calls.
    """
    global _cygpath, _cygpath_resolved
    if not _cygpath_resolved:
        _cygpath = shutil.which("cygpath")
        _cygpath_resolved = True
    return _cygpath


def _msys_to_windows_path(path: str) -> str | None:
    """Translate an MSYS path via Git Bash's own mount table, or return None.

    `cygpath -w` is the only authority on what `/tmp` or `/usr/share` mean on
    this host. Guessing instead would invent a path under whatever drive the
    backend happens to sit on (`/tmp` -> `D:/tmp`), and when that invented path
    exists the tool would accept it as the command's real directory.

    Returns the Windows path in drive-slash form (`C:/...`, or `//host/share`
    for a UNC), or None when the path cannot be translated: no cygpath, a
    timeout, a non-zero exit, or output that is not an absolute Windows path
    (e.g. `/proc/self`, which has no Windows spelling). None means "keep the
    previous cwd", never a guess.
    """
    cygpath = _resolve_cygpath()
    if not cygpath:
        return None
    try:
        proc = subprocess.run(
            [cygpath, "-w", path],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    windows = proc.stdout.strip().replace("\\", "/")
    if not re.match(r"^(?:[A-Za-z]:/|//[^/]+/)", windows):
        return None
    return windows


def _bash_to_windows_slash_path(path: str) -> str | None:
    """Convert Git Bash path output to Windows drive-slash form.

    Three shapes of input, checked cheapest first:

    1. Already `D:/...` or `D:\\...`: normalized and returned as is. This is
       the hot path — every relayed cwd the tool itself produced comes back
       in this form.
    2. `/c/...`, `/d/Projects/...`: an MSYS drive mount. The mapping is fixed
       by Git Bash (`/x` <-> `X:/`), so no cygpath call is needed.
    3. Anything else under `/` (`/tmp`, `/usr/share`, ...): a mount that only
       Git Bash's mount table knows. Passed to `cygpath -w`; when that fails
       the answer is None rather than a guess, and the caller leaves the
       relayed cwd alone.

    On non-Windows hosts the input is already a native path and is returned
    unchanged (case 1 and 2 cannot match a POSIX path whose first segment is
    longer than one letter; a real `/c/` directory on Linux would be rewritten
    to `C:/`, which predates this change).
    """
    if os.name != "nt":
        return path
    normalized = path.replace("\\", "/")
    drive_slash = re.match(r"^([A-Za-z]):/(.*)$", normalized)
    if drive_slash:
        drive, remainder = drive_slash.groups()
        return f"{drive.upper()}:/{remainder}"
    msys_root = re.match(r"^/([A-Za-z])(?:/(.*))?$", normalized)
    if msys_root:
        drive, remainder = msys_root.groups()
        return f"{drive.upper()}:/{remainder or ''}"
    return _msys_to_windows_path(normalized)


def _same_dir(a: str | None, b: str | None) -> bool:
    """Whether two paths name the same directory, ignoring presentation.

    Compares the resolved, case-folded forms so that `D:/x`, `d:/x/` and
    `D:\\x` (and a Windows 8.3 short name for the same place) all count as
    equal. Two missing paths count as equal only when both are None.
    """
    if a is None or b is None:
        return a is None and b is None
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except OSError:
        return os.path.normcase(a) == os.path.normcase(b)


def _display_path(path: str | None) -> str:
    """A path as shown to the model in a result header.

    Forward slashes and no trailing separator, so Windows and Git Bash
    spellings of the same directory look alike in the message.
    """
    if not path:
        return "(进程默认)"
    return path.replace("\\", "/").rstrip("/") or "/"


def _result_header(returncode: int, start_cwd: str | None, end_cwd: str | None,
                   fallback_from: str | None) -> str:
    """First line of a foreground result.

    `[exit code: N]` on its own when the directory did not change.

    Two different situations add a note, both on this first line so a long
    output cannot bury it:

    - The command ended in another directory (the model ran `cd`): the new
      directory is shown as `[cwd: ...]`. Only when it changed; a command
      that stays put adds nothing.
    - The command could not run where it was supposed to because that
      directory no longer exists, and ran somewhere else instead: the note
      names both the missing directory and where the command actually ran.
      This is reported once, on the command it happened on, and is the
      model's only signal that it has dropped out of its working directory.
    """
    header = f"[exit code: {returncode}]"
    if fallback_from is not None:
        header += (
            f" [工作目录 {_display_path(fallback_from)} 不存在，"
            f"已切回 {_display_path(end_cwd)}]"
        )
    elif not _same_dir(start_cwd, end_cwd):
        header += f" [cwd: {_display_path(end_cwd)}]"
    return header + "\n"


def _wrap_with_cwd_capture(command: str, cwd_file: str) -> str:
    """Append a `pwd -P` capture using a shell-native path for the side file.

    This does not disturb the command's stdout or exit code.

    The original exit code is saved before `pwd` runs and re-raised via `exit`,
    so the `[exit code: N]` header still reflects the user's command. `pwd` writes
    to its own file (not stdout), so the returned output is unchanged.
    """
    shell_cwd_file = _windows_slash_path(cwd_file)
    quoted = shell_cwd_file.replace('"', '\\"')
    return (
        f"{command}\n"
        f"__az_rc=$?\n"
        f'pwd -P > "{quoted}" 2>/dev/null || true\n'
        f"exit $__az_rc\n"
    )


def _read_cwd_file(cwd_file: str) -> str | None:
    """Read back the captured cwd, validate it's a real directory, and clean up.

    Best-effort: a missing/empty/stale value just leaves the cwd unchanged.
    """
    try:
        with open(cwd_file, encoding="utf-8") as f:
            value = f.read().strip()
    except OSError:
        return None
    finally:
        try:
            os.remove(cwd_file)
        except OSError:
            pass
    # None here means "this path cannot be translated" (no cygpath, or one
    # that refused the path). That is deliberate: rather than invent a
    # Windows path that may happen to exist, return None so the caller keeps
    # the previous cwd and the next command runs where the model last saw
    # itself, instead of somewhere unrelated.
    translated = _bash_to_windows_slash_path(value)
    if translated is None:
        return None
    if os.path.isdir(translated):
        return translated
    return None


@contextlib.contextmanager
def _ignore_dead_process():
    """Swallow the errors a process that already exited raises when killed
    or waited on: ProcessLookupError (uvloop's kill() on a reaped pid) and
    the OSError family (other transports). Cleanup must not turn a finished
    command into a failed turn."""
    try:
        yield
    except (ProcessLookupError, OSError):
        pass


def _decode_process_output(data: bytes) -> str:
    """Decode subprocess output without corrupting non-UTF-8 Windows output.

    UTF-8 is still preferred because most tools emit it. On Windows, however,
    commands launched through the default shell often emit the active ANSI/OEM
    code page, such as cp936 for Simplified Chinese. Decoding those bytes with
    errors="replace" produces permanent replacement characters like "����".
    """
    encodings = [
        "utf-8",
        locale.getpreferredencoding(False),
        sys.getfilesystemencoding(),
    ]
    if os.name == "nt":
        encodings.extend(["mbcs", "oem", "cp936", "gb18030"])

    tried: set[str] = set()
    for encoding in encodings:
        if not encoding:
            continue
        normalized = encoding.lower()
        if normalized in tried:
            continue
        tried.add(normalized)
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue

    return data.decode("utf-8", errors="replace")


@register_tool
class BashTool(BaseTool):
    name = "bash"
    # Relayed working directory: advances when a command ends with a `cd`, so the
    # next bash call resumes where the previous one left off. Initialized lazily
    # from working_dir on first use. Persists for the lifetime of the tool
    # instance (one per session), so it does not survive a backend restart — the
    # session's static working_dir is the fallback.
    _cwd: str | None = None
    _bash_path: str | None = None
    _bash_resolved: bool = False
    description = (
        "Run a shell command on the host and return its combined stdout/stderr. "
        "Use timeout to bound runtime, max_output_length to cap returned text "
        "(overflow is written to a log file), and run_in_background for "
        "long-running commands that should not block."
    )

    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute.",
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Seconds to wait for completion before aborting "
                        f"(default {_DEFAULT_TIMEOUT}). Ignored when "
                        "run_in_background is true."
                    ),
                    "default": _DEFAULT_TIMEOUT,
                },
                "max_output_length": {
                    "type": "integer",
                    "description": (
                        "Max characters of output to return inline (default "
                        f"{_DEFAULT_MAX_OUTPUT}). Longer output is saved to a log "
                        "file and truncated in the result."
                    ),
                    "default": _DEFAULT_MAX_OUTPUT,
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "If true, run detached with all output redirected to a log "
                        "file and return immediately without waiting."
                    ),
                    "default": False,
                },
            },
            "required": ["command"],
        }

    async def execute(
        self,
        command: str,
        timeout: int = _DEFAULT_TIMEOUT,
        max_output_length: int = _DEFAULT_MAX_OUTPUT,
        run_in_background: bool = False,
    ) -> str:
        if run_in_background:
            return await self._run_background(command)
        return await self._run_foreground(command, timeout, max_output_length)

    def _effective_cwd(self) -> str | None:
        """Where the next command runs: the relayed cwd if a prior `cd` advanced
        it, else the session's static working_dir.

        Re-checked on every call because the directory can vanish between two
        bash calls — a command that removes its own cwd, a deleted worktree, a
        cleaned temp dir. Handing a dead path to create_subprocess_* raises
        NotADirectoryError and would fail the whole turn, so a relayed cwd
        that is no longer a directory is dropped here and the next command
        falls back to working_dir.

        Returning None (working_dir itself is gone) is a last resort, not the
        normal path: the child then inherits the backend process's cwd. That is
        still better than refusing to run — the model gets a result and can
        recover — but it is no longer inside the session directory.
        """
        if self._cwd is not None and not os.path.isdir(self._cwd):
            self._cwd = None
        if self.working_dir and not os.path.isdir(self.working_dir):
            return None
        return self._cwd or self.working_dir

    def _get_bash_path(self) -> str | None:
        if not self._bash_resolved:
            self._bash_path = _resolve_bash()
            self._bash_resolved = True
        return self._bash_path

    def _bash_command_args(self, command: str) -> list[str] | None:
        bash_path = self._get_bash_path()
        if not bash_path:
            return None
        return [bash_path, "-lc", command]

    async def _spawn(
        self,
        bash_args: list[str] | None,
        command: str,
        cwd: str | None,
        **kwargs,
    ) -> tuple[asyncio.subprocess.Process | None, OSError | None, bool]:
        """Start the child, retrying once in the backend process's cwd if the
        first attempt fails to start.

        `cwd` is validated by _effective_cwd() right before this, but the
        directory can still disappear in between, or the OS can refuse the
        spawn for another reason. The retry passes cwd=None so the child
        inherits the backend process's directory; the relayed cwd is dropped
        so later calls go back to working_dir.

        Returns (proc, None, False) on the first attempt, (proc, None, True)
        when the retry succeeded, and (None, error, False) when both failed.
        The caller turns the error into a tool result the model can act on,
        instead of letting the OSError escape and take the whole turn down.
        """
        first_error: OSError | None = None
        try:
            return await self._create_subprocess(bash_args, command, cwd, **kwargs), None, False
        except OSError as exc:
            first_error = exc

        self._cwd = None
        try:
            return await self._create_subprocess(bash_args, command, None, **kwargs), None, True
        except OSError as second_error:
            print(
                f"[bash] could not start: {second_error!r} "
                f"(first attempt with cwd={cwd!r}: {first_error!r})",
                file=sys.stderr,
            )
            return None, second_error, False

    async def _create_subprocess(
        self,
        bash_args: list[str] | None,
        command: str,
        cwd: str | None,
        **kwargs,
    ) -> asyncio.subprocess.Process:
        if bash_args:
            return await asyncio.create_subprocess_exec(*bash_args, cwd=cwd, **kwargs)
        return await asyncio.create_subprocess_shell(command, cwd=cwd, **kwargs)

    @staticmethod
    def _spawn_error(error: OSError | None, cwd: str | None) -> str:
        """Tool result for a command that could not be started at all.

        Handled back to the model as an ordinary tool result so it can change
        course (cd elsewhere, recreate the directory, ...) instead of the turn
        dying with the work of its earlier steps already lost.
        """
        shown_cwd = _display_path(cwd)
        error_type = type(error).__name__ if error is not None else "OSError"
        error_text = str(error) if error is not None else "unknown error"
        return f"[bash 无法启动] {error_type}: {error_text}\n工作目录：{shown_cwd}"

    async def _run_background(self, command: str) -> str:
        path = _log_path()
        # Keep the file handle open for the lifetime of the child; the OS closes
        # it when the detached process exits.
        log_file = open(path, "wb")
        bash_args = self._bash_command_args(command)
        cwd = self._effective_cwd()
        proc, error, _retried = await self._spawn(
            bash_args,
            command,
            cwd,
            stdout=log_file,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        if proc is None:
            log_file.close()
            return self._spawn_error(error, cwd)
        return (
            f"[Running in background] pid={proc.pid}\n"
            f"Output is being written to: {path}"
        )

    # How long after the main process exited to keep draining its pipe. A
    # command with no detached children reaches EOF at once; one that left a
    # background child holding the write end never does, and that is what
    # the grace period bounds.
    _PIPE_DRAIN_GRACE = 0.15

    async def _collect(self, proc: asyncio.subprocess.Process, timeout: float) -> tuple[bytes, bool]:
        """The command's stdout/stderr, and whether it ran out of time.

        The output is read while the command runs (a reader task on the
        pipe) and the wait is on the main process itself, not on
        communicate(): with a detached grandchild (`... & disown`) still
        holding the pipe's write end, communicate() never sees EOF and would
        sit for the whole timeout after the shell is long gone. Here the
        main process exiting is what ends the wait; the reader then gets a
        short grace period to drain what is left in the pipe. If it still
        has not reached EOF by then, a background descendant is holding the
        pipe, so the reader is cancelled and the pipe closed, and what was
        read so far is returned. A command with no such descendants behaves
        exactly as before.

        On timeout the process (and, on POSIX, its process group) is
        terminated; on cancellation the same cleanup runs before the
        CancelledError is re-raised. A process that is already gone raises
        ProcessLookupError from kill() under uvloop; that, and any other
        OSError from a dead process, is expected and swallowed.
        """
        buffer = bytearray()

        async def read() -> None:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return
                buffer.extend(chunk)

        reader = asyncio.ensure_future(read())
        try:
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                await self._terminate(proc, reader)
                return bytes(buffer), True
            except BaseException:
                await self._terminate(proc, reader)
                raise
            # The main process is gone; drain what it wrote, with a bound.
            try:
                await asyncio.wait_for(asyncio.shield(reader), timeout=self._PIPE_DRAIN_GRACE)
            except asyncio.TimeoutError:
                # Still open: a detached descendant holds the write end.
                await self._close_pipe(proc, reader)
            except asyncio.CancelledError:
                await self._close_pipe(proc, reader)
                raise
            return bytes(buffer), False
        finally:
            if not reader.done():
                reader.cancel()
                try:
                    await reader
                except (asyncio.CancelledError, Exception):  # noqa: BLE001 — cleanup path
                    pass

    async def _terminate(self, proc: asyncio.subprocess.Process,
                         reader: "asyncio.Future | None" = None) -> None:
        """Stop the command and wait for it, whatever its state.

        Every step tolerates the process having exited on its own in the
        meantime: kill() then raises ProcessLookupError (uvloop) or an
        OSError, and wait() can fail the same way. The reader, if any, is
        cancelled so nothing is left awaiting the pipe.
        """
        with _ignore_dead_process():
            # The whole group when the child leads one (POSIX,
            # start_new_session): a `a & b & wait` would otherwise leave
            # its children running after the shell is killed.
            if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                try:
                    os.killpg(os.getpgid(proc.pid), 9)
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()
            else:
                proc.kill()
        with _ignore_dead_process():
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — cleanup path
                pass
        await self._close_pipe(proc, None)

    async def _close_pipe(self, proc: asyncio.subprocess.Process,
                          reader: "asyncio.Future | None") -> None:
        """Close the read end (and the pipe transport) so no descriptor or
        reader is left hanging on a pipe a detached descendant still holds."""
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 — cleanup path
                pass
        transport = getattr(proc, "_transport", None)
        pipe = getattr(transport, "_pipe", None)
        for closer in (getattr(pipe, "close", None), getattr(transport, "close", None)):
            if closer is not None:
                try:
                    closer()
                except Exception:  # noqa: BLE001 — cleanup path
                    pass
        stdout = proc.stdout
        if stdout is not None:
            try:
                stdout.close()
            except Exception:  # noqa: BLE001 — cleanup path
                pass

    async def _run_foreground(
        self, command: str, timeout: int, max_output_length: int
    ) -> str:
        # CWD relay: wrap the command so it records its final directory to a side
        # file, then read it back to advance self._cwd for the next call. This is
        # only safe when running under bash; fallback shells keep the old static cwd.
        bash_args = self._bash_command_args(command)
        cwd_file = _cwd_file() if bash_args else None
        if cwd_file:
            bash_args = self._bash_command_args(_wrap_with_cwd_capture(command, cwd_file))

        # Where the model believes this command runs, and whether that
        # directory still existed when the call started (checked now, not
        # after the command: the command itself may be what removes it).
        start_cwd = self._cwd or self.working_dir
        start_cwd_gone = bool(start_cwd) and not os.path.isdir(start_cwd)
        cwd = self._effective_cwd()
        # start_new_session (POSIX) puts the child in its own process group so
        # a timeout can kill the whole command (a `a & b & wait` or a pipeline),
        # not just the shell. Windows accepts and ignores the flag.
        proc, error, retried = await self._spawn(
            bash_args,
            command,
            cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        if proc is None:
            if cwd_file:
                _read_cwd_file(cwd_file)  # discard result, just clean up
            return self._spawn_error(error, cwd)

        stdout, timed_out = await self._collect(proc, timeout)
        if timed_out:
            if cwd_file:
                _read_cwd_file(cwd_file)  # discard result, just clean up
            return (
                f"[Timed out] Command exceeded {timeout}s and was terminated:\n"
                f"$ {command}"
            )

        # fallback_from: the directory this command was meant to run in but
        # could not, when it ran somewhere else instead. Either the intended
        # directory was already gone when the call started, or the spawn was
        # retried with cwd=None (then the refused cwd is the one to name).
        # Reported once, here; nothing is remembered.
        fallback_from: str | None = None
        if retried:
            fallback_from = cwd if cwd else start_cwd
        elif start_cwd_gone:
            fallback_from = start_cwd

        if cwd_file:
            new_cwd = _read_cwd_file(cwd_file)
            if retried:
                # The child ran in the backend process's cwd, not where the
                # model thought it was. Adopting that directory as the relayed
                # cwd would silently move the session, so the relay stays unset
                # and the next call resumes from working_dir.
                end_cwd = new_cwd
            elif new_cwd:
                self._cwd = new_cwd
                end_cwd = new_cwd
            elif self._cwd is not None and not os.path.isdir(self._cwd):
                # The command ran but left no usable cwd behind (typically it
                # removed its own directory, so `pwd -P` wrote nothing). Keep
                # the old value only while it still exists; otherwise the next
                # call would be spawned in a dead directory.
                self._cwd = None
                # It did run in the directory it started in, so from the
                # model's point of view nothing moved on this command; the
                # next one reports the fallback.
                end_cwd = start_cwd
                # The command's own last step made its directory disappear:
                # say so now, while the model can still act on it, naming
                # where the next command will run instead.
                if fallback_from is None and not os.path.isdir(start_cwd):
                    fallback_from = start_cwd
                    end_cwd = self._effective_cwd()
            else:
                end_cwd = self._cwd
        else:
            # No cwd capture (fallback shell): the relay is unchanged.
            end_cwd = start_cwd

        output = _decode_process_output(stdout)
        header = _result_header(proc.returncode, start_cwd, end_cwd, fallback_from)

        if len(output) <= max_output_length:
            return header + (output if output else "(no output)")

        path = _log_path()
        with open(path, "w", encoding="utf-8") as f:
            f.write(output)
        return (
            header
            + output[:max_output_length]
            + f"\n\n[Truncated] Output exceeded {max_output_length} characters "
            f"({len(output)} total). Full log saved to: {path}"
        )
