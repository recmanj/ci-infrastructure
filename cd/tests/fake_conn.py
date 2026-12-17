# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

"""A stub of the cluster connection."""

from __future__ import annotations

from typing import Any


class FakeProc:
    """A finished process, as troika's connection.execute() returns it."""

    def __init__(self, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b"") -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode

    def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr


class FakeConnection:
    """Records execute/sendfile/getfile calls; execute returns a canned proc."""

    def __init__(self, exec_returncode: int = 0, exec_stderr: bytes = b"") -> None:
        self.executed: list[list[str]] = []
        self.sent: list[tuple[str, str]] = []
        self.fetched: list[tuple[str, str]] = []
        self._exec_returncode = exec_returncode
        self._exec_stderr = exec_stderr

    def execute(self, command: Any, stdout: Any = None, stderr: Any = None, dryrun: bool = False) -> FakeProc:
        self.executed.append([str(c) for c in command])
        return FakeProc(returncode=self._exec_returncode, stderr=self._exec_stderr)

    def sendfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        self.sent.append((str(src), str(dst)))

    def getfile(self, src: Any, dst: Any, dryrun: bool = False) -> None:
        self.fetched.append((str(src), str(dst)))
