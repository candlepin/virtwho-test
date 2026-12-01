"""Self-tests for the selftest harness's sandbox exec preflight.

The harness sandboxes under /dev/shm (or the tmpfs
VIRTWHO_SELFTEST_SHM names) and every PATH-injected stub is a
script WRITTEN INTO the sandbox and exec'd through PATH -- so the
sandbox tmpfs must be exec-mounted. A noexec /dev/shm (Docker's
default; some Fedora hosts) used to kill the suite with dozens of
cascading FileNotFoundError noise: the scripts under test swallow
the stub's exec PermissionError behind their own 2>/dev/null, so
every test died blaming the stub's missing log file (Snyder's
#301 review P1: 44 failed / 291 passed on a noexec host, every
failure misattributed).

The fix, pinned here: _utils.SHM_DIR honors VIRTWHO_SELFTEST_SHM,
and conftest.py's pytest_configure runs _utils.shm_exec_problem()
ONCE before any test, failing the session with the actual cause
and the override hint instead of the per-test cascade.

The noexec failure is simulated with a probe chmod'd
non-executable: the kernel answers the exec of a noexec-mounted
file and the exec of a file without the x-bit with the SAME EACCES
(the errno shm_exec_problem's PermissionError path keys on), so
the failure mode is exercised without the root privileges a real
noexec mount would need to create; a sandbox dir that cannot be
created at all exercises the session-level abort end to end.

Run: python -m pytest systemtest/selftest/ -v
"""

import sys
from pathlib import Path

from _utils import REPO_ROOT, run, shm_exec_problem

SELFTEST_DIR = Path(__file__).resolve().parent


class TestShmExecProblem:
    def test_noexec_is_reported_with_the_override_hint(self, sandbox):
        # the noexec simulation: a probe chmod'd non-executable
        # raises the same EACCES a noexec-mounted exec does (see
        # the module docstring) -- the report must name the dir it
        # probed, the cause and the override that fixes it
        problem = shm_exec_problem(shm_dir=sandbox, probe_mode=0o644)
        assert problem is not None
        assert str(sandbox) in problem, (
            "the failure does not name the sandbox dir it probed")
        assert "noexec" in problem
        assert "VIRTWHO_SELFTEST_SHM" in problem, (
            "the failure does not name the override that fixes it")

    def test_a_healthy_dir_reports_no_problem_and_leaves_no_trace(
            self, sandbox):
        assert shm_exec_problem(shm_dir=sandbox) is None
        assert list(sandbox.iterdir()) == [], (
            "the probe left files behind in the probed dir")

    def test_a_missing_dir_is_reported_not_raised(self, sandbox):
        # an unwritable/absent sandbox dir is a REPORT with the
        # same override hint, never an uncaught exception
        missing = sandbox / "absent-tmpfs"
        problem = shm_exec_problem(shm_dir=missing)
        assert problem is not None
        assert str(missing) in problem
        assert "VIRTWHO_SELFTEST_SHM" in problem


class TestShmDirOverride:
    def test_the_default_is_dev_shm_and_the_override_wins(
            self, sandbox):
        # a fresh interpreter import of _utils reads the knob at
        # module load. run_env() strips the ambient VIRTWHO_*
        # family (this harness's own knob included) before the
        # explicit overrides land, so the child sees exactly the
        # two cases under test whatever the operator exported
        script = "import _utils; print(_utils.SHM_DIR)"
        default = run([sys.executable, "-c", script],
                      cwd=SELFTEST_DIR)
        assert default.returncode == 0, default.stderr
        assert default.stdout.strip() == "/dev/shm"
        target = sandbox / "override-tmpfs"
        target.mkdir()
        override = run(
            [sys.executable, "-c", script], cwd=SELFTEST_DIR,
            env={"VIRTWHO_SELFTEST_SHM": str(target)})
        assert override.returncode == 0, override.stderr
        assert override.stdout.strip() == str(target)


class TestPreflightWiring:
    def test_a_broken_shm_dir_fails_the_session_once_at_configure(
            self, sandbox):
        # the wiring, end to end: a session whose sandbox dir cannot
        # even be created aborts at configure with the preflight
        # message -- ONE clear failure naming the cause and the
        # override, before any test runs, never the per-test
        # cascade the review found
        missing = sandbox / "no-such-tmpfs"
        proc = run(
            [sys.executable, "-m", "pytest", "systemtest/selftest/",
             "-q"],
            cwd=REPO_ROOT,
            env={"VIRTWHO_SELFTEST_SHM": str(missing)})
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert "selftest sandbox preflight" in combined
        assert str(missing) in combined
        assert "VIRTWHO_SELFTEST_SHM" in combined
        assert combined.count("selftest sandbox preflight") == 1, (
            "the preflight must fail the session exactly once")
        assert " passed" not in proc.stdout and \
            " failed" not in proc.stdout, (
            "tests ran although the preflight should have aborted "
            "the session before collection")
