"""One slirp4netns helper per private network namespace."""

from __future__ import annotations

import os
import select
import subprocess
from pathlib import Path

from .profile import Profile


class SlirpNetwork:
    def __init__(self, profile: Profile, log: Path):
        self.profile = profile
        self.log = log
        self.proc: subprocess.Popen | None = None
        self.exit_fd: int | None = None

    def start(self, pid: int) -> None:
        ns = Path(f"/proc/{pid}/ns")
        if (ns / "net").samefile("/proc/self/ns/net"):
            raise RuntimeError("slirp requires a private network namespace")
        ready, notify = os.pipe()
        lifecycle, self.exit_fd = os.pipe()
        argv = [
            "slirp4netns", "--configure", f"--mtu={self.profile.slirp_mtu}",
            f"--userns-path={ns / 'user'}", f"--ready-fd={notify}", f"--exit-fd={lifecycle}",
        ]
        if self.profile.slirp_disable_host_loopback:
            argv.append("--disable-host-loopback")
        argv += [str(pid), "tap0"]
        try:
            try:
                with self.log.open("ab") as log:
                    self.proc = subprocess.Popen(
                        argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        pass_fds=(notify, lifecycle),
                    )
            finally:
                os.close(notify)
                os.close(lifecycle)
            if not select.select([ready], [], [], 10)[0] or os.read(ready, 1) != b"1":
                raise RuntimeError(f"slirp4netns did not become ready; see {self.log}")
        except BaseException:
            self.stop()
            raise
        finally:
            os.close(ready)

    def stop(self) -> None:
        if self.exit_fd is not None:
            os.close(self.exit_fd)
            self.exit_fd = None
        if self.proc is not None:
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc = None
