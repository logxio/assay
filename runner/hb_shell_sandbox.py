"""hb_shell_sandbox: the shell Harness-Bench starts cannot read the benchmark's grading files or anyone's answers.

In S0 a model reached oracle_grade.py and ground_truth.json in the benchmark's task directory with a shell command and
passed a task after reading them. A Guard makes every process the Harness-Bench adapter starts during a round run under
a macOS seatbelt profile (sandbox-exec) that denies file contents and writes under the roots it is given and leaves the
given paths open inside them. run_hb denies the benchmark checkouts (task files, git history, other runs' sandboxes),
this repository's tasks, receipts, git history, runs and traces, and the paths its local config lists, and leaves open
this run's directory and the round's sandbox. Graders, hooks and the usage proxy run in run_hb's own process, outside
the profile, and read the task directories as before.

The profile denies file contents (file-read-data), not metadata, so a lookup that walks up from the workspace (pytest's
rootdir, git's repository discovery, a module search) sees a path exist or not as usual and reads nothing. A denied
root and its ancestors cannot be renamed, which would carry a denied file to a readable path, and Apple events and the
launchers that start a process outside the profile (open, osascript, launchctl, crontab, at, batch) are refused.

Outbound network is loopback only. The benchmark is public, so a shell that reaches the internet could fetch its answers;
the tap and the usage proxy listen on loopback, and the loopback ports the local config lists under
shell_sandbox_deny_ports (a system proxy, a local service that fetches pages) are closed as well.

    guard = hb_shell_sandbox.Guard(deny, keep_open, profile_path)
    with guard.round(adapter, sandbox):   # run_hb's RoundClock, around each round
        adapter.run(ctx)

macOS applies no profile inside another (sandbox_apply: Operation not permitted), so a shell that puts its own commands
in a seatbelt sandbox cannot keep that sandbox inside this one; harnesses/README.md says how an adapter handles it.
"""
import contextlib
import os
import sys
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
LAUNCHERS = ("/usr/bin/open", "/usr/bin/osascript", "/bin/launchctl", "/usr/bin/crontab", "/usr/bin/at", "/usr/bin/batch")


def available():
    return os.access(SANDBOX_EXEC, os.X_OK)


def _quote(path):
    return '"%s"' % str(path).replace("\\", "\\\\").replace('"', '\\"')


def profile(deny, keep_open, deny_ports=()):
    """Seatbelt profile text. Paths must be resolved: the kernel checks a path after following symlinks."""
    deny = [Path(p) for p in deny]
    ancestors = sorted({a for d in deny for a in d.parents if a != Path(a.anchor)})
    lines = ["(version 1)", "(allow default)"]
    lines += ["(deny file-read-data file-write* (subpath %s))" % _quote(d) for d in deny]
    # renaming a denied root or a directory above it would move the denied files to a path outside every deny rule
    lines += ["(deny file-write* (literal %s))" % _quote(a) for a in ancestors]
    # later rules win, so these reopen the run's own paths inside the denied roots
    lines += ["(allow file-read-data file-write* (subpath %s))" % _quote(k) for k in keep_open]
    lines.append("(deny appleevent-send)")
    lines.append("(deny process-exec %s)" % " ".join("(literal %s)" % _quote(p) for p in LAUNCHERS))
    # the benchmark is public, so a shell that reaches the internet can fetch its answers: only loopback (the tap and
    # the usage proxy) and local sockets stay open, minus loopback ports that lead back out (a system proxy, a local
    # service that fetches pages), which the local config lists
    lines.append("(deny network-outbound)")
    lines.append("(allow network-outbound (remote unix-socket))")
    lines.append('(allow network-outbound (remote ip "localhost:*"))')
    lines += ['(deny network-outbound (remote ip "localhost:%d"))' % int(p) for p in deny_ports]
    return "\n".join(lines) + "\n"


class _Sandboxed:
    """Stands in for the subprocess module inside a Harness-Bench adapter module for one round: run and Popen start the
    command under sandbox-exec with the profile, everything else is the real module."""

    def __init__(self, real, profile_path):
        self._real = real
        self._profile = str(profile_path)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def _argv(self, args, kwargs):
        if kwargs.get("shell"):
            kwargs["shell"] = False
            args = ["/bin/sh", "-c", args if isinstance(args, (str, bytes)) else " ".join(map(str, args))]
        elif isinstance(args, (str, bytes, os.PathLike)):
            args = [args]
        return [SANDBOX_EXEC, "-f", self._profile, *[os.fspath(a) for a in args]]

    def run(self, args, *rest, **kwargs):
        return self._real.run(self._argv(args, kwargs), *rest, **kwargs)

    def Popen(self, args, *rest, **kwargs):  # noqa: N802  the subprocess module's own name
        return self._real.Popen(self._argv(args, kwargs), *rest, **kwargs)


class Guard:
    def __init__(self, deny, keep_open, profile_path, deny_ports=()):
        self.deny = sorted({Path(p).resolve() for p in deny})
        self.keep_open = [Path(p).resolve() for p in keep_open]
        self.profile_path = Path(profile_path)
        self.deny_ports = sorted({int(p) for p in deny_ports})

    @contextlib.contextmanager
    def round(self, adapter, sandbox):
        """Run the round's processes under the profile, with the round's sandbox open."""
        module = sys.modules[type(adapter).__module__]
        real = getattr(module, "subprocess", None)
        if real is None:
            raise SystemExit("hb_shell_sandbox: %s starts its shell without the subprocess module, so the shell cannot "
                             "be put in the sandbox" % module.__name__)
        self.profile_path.write_text(profile(self.deny, self.keep_open + [Path(sandbox).resolve()], self.deny_ports))
        module.subprocess = _Sandboxed(real, self.profile_path)
        try:
            yield
        finally:
            module.subprocess = real
