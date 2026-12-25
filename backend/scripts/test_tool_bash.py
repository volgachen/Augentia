"""Test the bash tool's branches without running the backend.

Calls BashTool.execute() directly to verify each behavior path:
  - normal completion (exit code + output)
  - timeout (command killed, [Timed out] message)
  - truncation (output > max_output_length saved to a log file, [Truncated])
  - background (detached run, returns pid + log path immediately)

No uvicorn, no model, no network needed.
"""
import asyncio
import os
import sys
import time

import _common  # noqa: F401 — sets sys.path so `app.*` imports resolve

import app.adapters.tools  # noqa: F401 — triggers @register_tool side effects
from app.adapters.tools.registry import load_tools
from _common import ok, fail, info, section


async def main() -> int:
    section("bash tool branches")
    (tool,) = load_tools(["bash"])
    # A real working dir, so the cwd relay (the [cwd:] header) is exercised.
    import tempfile
    tool.working_dir = tempfile.mkdtemp(prefix="bash-tool-test-")
    failures = 0

    # 0. Schema — parameters_schema must forbid unknown properties, and
    # max_output_length is an internal knob (tests pass it to execute()), not
    # something the model should see or set.
    info("--- schema ---")
    schema = tool.parameters_schema()
    if schema.get("additionalProperties") is False:
        ok("schema: additionalProperties is False")
    else:
        fail(f"schema: additionalProperties should be False, got: {schema.get('additionalProperties')!r}")
        failures += 1
    if "max_output_length" not in schema["properties"]:
        ok("schema: max_output_length not exposed to the model")
    else:
        fail(f"schema: max_output_length should not be in properties, got: {sorted(schema['properties'])}")
        failures += 1
    if "max_output_length" not in tool.description:
        ok("schema: description does not mention max_output_length")
    else:
        fail("schema: description should not mention max_output_length")
        failures += 1

    # 1. Normal completion
    info("--- normal completion ---")
    result = await tool.execute(command="echo hello from bash")
    if "exit code: 0" in result and "hello from bash" in result:
        ok("normal: exit code + output present")
    else:
        fail(f"normal: unexpected result: {result!r}")
        failures += 1

    # 2. Timeout — sleep longer than the timeout, expect a kill
    info("--- timeout ---")
    result = await tool.execute(command="sleep 5", timeout=1)
    if "Timed out" in result:
        ok("timeout: command terminated after limit")
    else:
        fail(f"timeout: expected [Timed out], got: {result!r}")
        failures += 1

    # 3. Truncation — emit more than max_output_length chars.
    # Go through python so the command is shell-agnostic (cmd.exe vs bash).
    info("--- truncation ---")
    result = await tool.execute(
        command="python -c \"print('x' * 5000)\"",
        max_output_length=200,
    )
    if "[Truncated]" in result and "Full log saved to:" in result:
        path = result.split("Full log saved to:")[-1].strip()
        if os.path.isfile(path):
            ok(f"truncation: inline capped, full log at {path}")
        else:
            fail(f"truncation: log path missing on disk: {path}")
            failures += 1
    else:
        fail(f"truncation: expected [Truncated], got: {result[:200]!r}")
        failures += 1

    # 4. Background — should return immediately with pid + log path
    info("--- background ---")
    result = await tool.execute(command="sleep 2", run_in_background=True)
    if "Running in background" in result and "pid=" in result:
        ok("background: returned immediately with pid + log path")
    else:
        fail(f"background: unexpected result: {result!r}")
        failures += 1

    failures += await test_detached_child_holding_pipe(tool)
    failures += await test_kill_raises_process_lookup(tool)
    failures += await test_real_timeout_cleans_up(tool)

    if failures:
        print(f"\n{failures} bash branch(es) failed.")
        return 1
    print("\nAll bash branches behaved as expected.")
    return 0


async def test_detached_child_holding_pipe(tool) -> int:
    """A detached grandchild keeps the pipe's write end open after the shell
    exited; the call must still return promptly with the shell's output and
    cwd, instead of sitting for the whole timeout (the reported bug)."""
    section("detached child holding the pipe")
    info("--- detached child keeps stdout open; shell exits at once ---")
    started = time.monotonic()
    result = await tool.execute(
        command="( sleep 60 & disown ) 2>/dev/null; echo MAIN_OUTPUT",
        timeout=30,
    )
    elapsed = time.monotonic() - started
    if elapsed < 5 and "MAIN_OUTPUT" in result and "[exit code: 0]" in result:
        ok(f"detached: returned in {elapsed:.2f}s (timeout 30) with the shell's output")
    else:
        fail(f"detached: took {elapsed:.2f}s, result {result[:200]!r}")
        return 1
    # The cwd relay: a `cd` in the detached-child command must still be
    # reported ([cwd:] appears only when the directory changed).
    import tempfile as _tf
    tool._cwd = None
    target = _tf.mkdtemp(prefix="bash-cd-")
    result = await tool.execute(
        command=f"cd '{target}' && ( sleep 60 & disown ) 2>/dev/null; echo CD_MAIN",
        timeout=30,
    )
    if "CD_MAIN" in result and "[cwd:" in result:
        ok("detached: a cd before the detached child is still relayed as [cwd:]")
    else:
        fail(f"detached: cwd relay lost: {result[:200]!r}")
        return 1
    tool._cwd = None
    # A child that writes to the pipe later must not hold up the result
    # either; what it writes after the grace period is simply not awaited.
    info("--- detached child writes later; result keeps only the shell's output ---")
    started = time.monotonic()
    result = await tool.execute(
        command="( sleep 1; echo LATE ) & disown 2>/dev/null; echo ONLY_MAIN",
        timeout=30,
    )
    elapsed = time.monotonic() - started
    if elapsed < 5 and "ONLY_MAIN" in result and "LATE" not in result:
        ok(f"late writer: returned in {elapsed:.2f}s without waiting for it")
    else:
        fail(f"late writer: took {elapsed:.2f}s, result {result[:200]!r}")
        return 1
    # The shell waiting for its own children is not a detached child: the
    # call must last until `wait` returns and capture every child's output.
    info("--- the shell itself waits (a & b & wait): all output captured ---")
    started = time.monotonic()
    result = await tool.execute(
        command="echo A; (sleep 1; echo B) & (sleep 2; echo C) & wait; echo D",
        timeout=30,
    )
    elapsed = time.monotonic() - started
    if 1.9 <= elapsed < 6 and all(x in result for x in ("A", "B", "C", "D")):
        ok(f"wait: lasted {elapsed:.2f}s until the shell's wait returned, with all output")
    else:
        fail(f"wait: took {elapsed:.2f}s, result {result[:200]!r}")
        return 1
    return 0


async def test_kill_raises_process_lookup(tool) -> int:
    """On a timeout the process may already be gone when kill() runs; under
    uvloop kill() then raises ProcessLookupError. That must not escape: the
    call still returns the ordinary [Timed out] result."""
    section("kill() raises ProcessLookupError on timeout")
    import app.adapters.tools.bash as bash_module

    original_create = bash_module.BashTool._create_subprocess

    async def create_dead_kill(self, bash_args, command, cwd, **kwargs):
        proc = await original_create(self, bash_args, command, cwd, **kwargs)
        real_kill = proc.kill

        def kill() -> None:
            # uvloop: the direct child has exited, its transport is closed.
            # (The real kill runs first so the test process itself does not
            # linger; the raise is what is being reproduced.)
            real_kill()
            raise ProcessLookupError()

        proc.kill = kill  # type: ignore[method-assign]
        # The waiter must still see the real process end.
        return proc

    bash_module.BashTool._create_subprocess = create_dead_kill
    try:
        started = time.monotonic()
        result = await tool.execute(command="sleep 20", timeout=1)
        elapsed = time.monotonic() - started
    finally:
        bash_module.BashTool._create_subprocess = original_create
    if "[Timed out]" in result and elapsed < 8:
        ok(f"process lookup: [Timed out] returned in {elapsed:.2f}s, no exception")
    else:
        fail(f"process lookup: result {result[:200]!r} after {elapsed:.2f}s")
        return 1
    return 0


async def test_real_timeout_cleans_up(tool) -> int:
    """A command that really runs out of time is terminated and reported;
    the tool is usable right after, and a cancelled call cleans up too."""
    section("real timeout and cancellation")
    info("--- sleep 30 with timeout=1 ---")
    started = time.monotonic()
    result = await tool.execute(command="sleep 30", timeout=1)
    elapsed = time.monotonic() - started
    if "[Timed out] Command exceeded 1s" in result and elapsed < 8:
        ok(f"real timeout: terminated and reported in {elapsed:.2f}s")
    else:
        fail(f"real timeout: result {result[:200]!r} after {elapsed:.2f}s")
        return 1
    info("--- cancelled mid-run: cleans up and re-raises ---")
    task = asyncio.ensure_future(tool.execute(command="sleep 30", timeout=60))
    await asyncio.sleep(0.3)
    task.cancel()
    re_raised = False
    try:
        await task
    except asyncio.CancelledError:
        re_raised = True
    if re_raised:
        ok("cancel: CancelledError re-raised after cleanup")
    else:
        fail("cancel: CancelledError was swallowed")
        return 1
    info("--- the tool still works afterwards ---")
    result = await tool.execute(command="echo alive")
    if "alive" in result and "[exit code: 0]" in result:
        ok("post-timeout: a following command runs normally")
    else:
        fail(f"post-timeout: unexpected result {result[:200]!r}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
