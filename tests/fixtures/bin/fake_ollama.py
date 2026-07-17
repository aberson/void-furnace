"""Fake `ollama` binary for ``run_role_local`` tests.

Behavior is controlled via environment variables so tests can configure
each invocation without rewriting the script:

    FAKE_OLLAMA_LIST_RC         -- exit code when invoked as `ollama list`
                                   (default "0").
    FAKE_OLLAMA_LIST_STDOUT     -- stdout when invoked as `ollama list`
                                   (default "NAME ID SIZE MODIFIED\n").
    FAKE_OLLAMA_RUN_STDOUT      -- stdout when invoked as `ollama run <model>`
                                   (default "fake response\n").
    FAKE_OLLAMA_RUN_STDERR      -- stderr when invoked as `ollama run <model>`
                                   (default "").
    FAKE_OLLAMA_RUN_RC          -- exit code when invoked as `ollama run <model>`
                                   (default "0").
    FAKE_OLLAMA_RUN_SLEEP_S     -- seconds to sleep before exiting `ollama run`
                                   (default "0"). Used by the timeout test.
    FAKE_OLLAMA_ECHO_STDIN      -- if "1", append the stdin payload to stdout
                                   (so tests can assert the prompt was passed).
"""

from __future__ import annotations

import os
import sys
import time


def _emit(stream_name: str, text: str) -> None:
    stream = sys.stdout if stream_name == "stdout" else sys.stderr
    stream.write(text)
    stream.flush()


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return 0
    sub = args[0]
    if sub == "list":
        rc = int(os.environ.get("FAKE_OLLAMA_LIST_RC", "0"))
        stdout = os.environ.get(
            "FAKE_OLLAMA_LIST_STDOUT",
            "NAME              ID    SIZE    MODIFIED\n",
        )
        _emit("stdout", stdout)
        return rc
    if sub == "run":
        sleep_s = float(os.environ.get("FAKE_OLLAMA_RUN_SLEEP_S", "0"))
        if sleep_s > 0:
            time.sleep(sleep_s)
        stdin_payload = ""
        if os.environ.get("FAKE_OLLAMA_ECHO_STDIN") == "1":
            stdin_payload = sys.stdin.read()
        else:
            # Drain stdin even when not echoing -- otherwise the parent
            # process can block when writing a large prompt to the pipe.
            try:
                sys.stdin.read()
            except OSError:
                pass
        stdout = os.environ.get("FAKE_OLLAMA_RUN_STDOUT", "fake response\n")
        stderr = os.environ.get("FAKE_OLLAMA_RUN_STDERR", "")
        if stdin_payload:
            stdout = stdout + stdin_payload
        _emit("stdout", stdout)
        if stderr:
            _emit("stderr", stderr)
        rc = int(os.environ.get("FAKE_OLLAMA_RUN_RC", "0"))
        return rc
    # Unknown subcommand: behave like a real CLI -- nonzero with a hint.
    _emit("stderr", f"fake_ollama: unknown subcommand {sub!r}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
