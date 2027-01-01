"""Real bubblewrap instances: homes, exit codes and bus modes."""

from __future__ import annotations

import os
import shutil
import sys
from unittest.mock import patch
import time

import harness

from deskcage import config
from deskcage.instance import Instance, InstanceError
from deskcage.profile import Profile


def wait_status(instance: Instance, pid: int, timeout: float = 20.0) -> int:
    harness.wait_until(lambda: instance.process(pid).status is not None, timeout)
    info = instance.process(pid)
    assert info is not None and info.status is not None, "process did not exit"
    return info.status


def log_of(instance: Instance, pid: int) -> str:
    info = instance.process(pid)
    assert info is not None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            return open(info.log, encoding="utf-8", errors="replace").read()
        except OSError:
            time.sleep(0.02)
    return ""


def wait_state(instance: Instance, states: tuple[str, ...], timeout: float = 20.0) -> None:
    harness.wait_until(lambda: instance.state in states, timeout)
    assert instance.state in states, f"state is {instance.state}"


def test_none(env: harness.TestEnv) -> None:
    profile = Profile(id="none", home="tmp", bus="none", keep_alive=False)
    instance = Instance("none-1", profile, env.address)
    instance.start()
    try:
        script = (
            "echo home=$HOME; "
            "test -w $HOME && echo home-writable; "
            "test -d /run/dcage && echo control-ok; "
            "test -S /run/dcage/control.sock && echo agent-socket; "
            "test -z \"$DBUS_SESSION_BUS_ADDRESS\" && echo no-bus; "
            "python3 -c 'import pty; pty.openpty()' && echo pty-ok; "
            "exit 9"
        )
        info = instance.spawn(["sh", "-c", script])
        assert wait_status(instance, info.pid) == 9
        text = log_of(instance, info.pid)
        assert "home-writable" in text, text
        assert "control-ok" in text, text
        assert "no-bus" in text, text
        assert "pty-ok" in text, text
        assert instance.bus is not None and instance.bus.address is None
        # keep_alive=False: the whole sandbox goes away after the last child.
        wait_state(instance, ("exited", "failed"))
        assert instance.proc is not None
        assert instance.proc.poll() is not None
    finally:
        instance.stop()


def test_no_home(env: harness.TestEnv) -> None:
    profile = Profile(id="no-home", home="none", bus="none", x11=False)
    instance = Instance("no-home", profile, env.address, caller_env={"HOME": "/home/no-mount"})
    instance.start()
    try:
        script = 'test "$HOME" = /home/no-mount && test ! -e "$HOME" && pwd'
        for cwd, expected in (("", "/"), ("/tmp", "/tmp")):
            info = instance.spawn(["sh", "-c", script], cwd=cwd)
            assert wait_status(instance, info.pid) == 0
            assert log_of(instance, info.pid).strip() == expected
    finally:
        instance.stop()


def test_isolated(env: harness.TestEnv) -> None:
    profile = Profile(id="iso", home="tmp", bus="isolated", keep_alive=True)
    instance = Instance("iso-1", profile, env.address)
    instance.start()
    try:
        info = instance.spawn(
            [
                "sh",
                "-c",
                "dbus-send --session --print-reply --dest=org.freedesktop.DBus "
                "/org/freedesktop/DBus org.freedesktop.DBus.ListNames; exit 0",
            ]
        )
        assert wait_status(instance, info.pid) == 0
        text = log_of(instance, info.pid)
        assert "org.freedesktop.DBus" in text, text
        assert "org.freedesktop.Notifications" not in text, text
    finally:
        instance.stop()
    assert not (instance.run_dir / "bus").exists()


def test_bridge(env: harness.TestEnv) -> None:
    if not config.find_bus_bridge():
        print("bridge: skipped (no bus-bridge)")
        return
    profile = Profile(id="br", home="tmp", bus="bridge", keep_alive=True)
    instance = Instance("br-1", profile, env.address)
    instance.start()
    try:
        info = instance.spawn(
            [
                "sh",
                "-c",
                "dbus-send --session --print-reply --dest=org.freedesktop.DBus "
                "/org/freedesktop/DBus org.freedesktop.DBus.ListNames; exit 0",
            ]
        )
        assert wait_status(instance, info.pid) == 0
        text = log_of(instance, info.pid)
        assert "org.freedesktop.DBus" in text, text
        assert "org.freedesktop.Notifications" in text, text
        assert "org.kde.StatusNotifierWatcher" in text, text
    finally:
        instance.stop()


def test_tmpbind_strict(env: harness.TestEnv) -> None:
    profile = Profile(
        id="strict",
        bus="none",
        home="tmp",
        tmpbind=["/no/such/tmpbind/path"],
        tmpbind_strict=True,
    )
    instance = Instance("strict-1", profile, env.address)
    try:
        instance.start()
    except InstanceError as exc:
        assert "tmpbind_strict" in str(exc), exc
    else:
        raise AssertionError("strict tmpbind profile started")


def test_release(env: harness.TestEnv) -> None:
    """An exited instance frees its name and runtime dir but keeps its logs."""

    profile = Profile(id="release", home="tmp", bus="isolated", keep_alive=False)
    instance = Instance("release-1", profile, env.address)
    instance.start()
    info = instance.spawn(["sh", "-c", "echo released-line; exit 3"])
    assert wait_status(instance, info.pid) == 3
    assert harness.wait_until(lambda: instance.released, 20), "instance was not released"
    exits = [payload for kind, payload in instance.take_events() if kind == "exit"]
    assert exits == [(info.pid, 3)], exits
    assert instance.take_events() == [], "an exit was announced twice"
    assert not instance.dir.exists(), instance.dir
    assert instance.log_dir.is_dir(), instance.log_dir
    assert (instance.log_dir / "bus.log").is_file()
    assert "released-line" in log_of(instance, info.pid)


def test_slirp(env: harness.TestEnv) -> None:
    profile = Profile(id="private", network="slirp", bus="none", slirp_mtu=1500)
    with patch("deskcage.instance.shutil.which", return_value=None):
        try:
            Instance("missing", profile, env.address).start()
        except InstanceError as exc:
            assert "requires" in str(exc)
        else:
            raise AssertionError("started without a slirp helper")
    if not shutil.which("slirp4netns"):
        return
    with patch.dict(os.environ, PATH=str(env.dir) + os.pathsep + os.environ["PATH"]):
        failing = env.dir / "slirp4netns"
        failing.write_text("#!/bin/sh\nexit 1\n")
        failing.chmod(0o700)
        broken = Instance("broken", profile, env.address)
        try:
            broken.start()
        except InstanceError as exc:
            assert "did not become ready" in str(exc), exc
            assert broken.released and broken.proc is None and broken._network is None
        else:
            broken.stop()
            raise AssertionError("network setup failure ignored")
    src = env.dir / "home"
    src.mkdir()
    (src / "marker").write_text("private-home")
    profile.home = "none"
    profile.mounts.insert(1, {"type": "rw", "src": str(src), "dst": "~"})
    instance = Instance("private-test", profile, env.address)
    instance.start()
    try:
        helper = instance._network.proc
        assert helper.poll() is None
        assert "--disable-host-loopback" in helper.args
        info = instance.spawn(["/usr/bin/python3", "-c", (
            "import os,socket; print(os.readlink('/proc/self/ns/net')); "
            "print(socket.if_nameindex()); print(open('/etc/resolv.conf').read()); "
            "print(open('marker').read())"
        )])
        assert wait_status(instance, info.pid) == 0
        text = log_of(instance, info.pid)
        assert os.readlink("/proc/self/ns/net") not in text, text
        assert "tap0" in text and "nameserver 10.0.2.3" in text and "private-home" in text, text
    finally:
        instance.stop()
    assert instance.wait_released() and helper.poll() is not None


def main() -> int:
    with harness.TestEnv() as env:
        test_slirp(env)
        test_none(env)
        test_no_home(env)
        test_isolated(env)
        test_bridge(env)
        test_tmpbind_strict(env)
        test_release(env)
    print("instance: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
