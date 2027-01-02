"""Execute the real workflow shells to verify process deadlines and propagation."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _steps():
    job = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["test"]
    return job, {step.get("name"): step for step in job["steps"]}


def _running(pid):
    # A killed grandchild can briefly remain a zombie awaiting init's reap.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


@pytest.mark.parametrize("case,expected", [("success", 0), ("failure", 17), ("sleep", 124), ("ignore-term", 137)])
def test_workflow_deadline_propagates_status_and_stops_descendants(tmp_path, case, expected):
    job, steps = _steps()
    step = steps["Run tests"]
    assert job["timeout-minutes"] == 20
    assert step["timeout-minutes"] == 13
    assert "--signal=TERM --kill-after=15s 11m" in step["run"]
    assert "faulthandler_timeout=60" in step["run"]
    # Only duration literals change. The pipeline and PIPESTATUS handling
    # execute unchanged.
    script = step["run"].replace("--kill-after=15s 11m", "--kill-after=0.5s 1s")
    executable = tmp_path / "pytest"
    executable.write_text('''#!/usr/bin/env python
import os,signal,subprocess,sys,time
from pathlib import Path
case=os.environ['PYTEST_PROCESS_CASE']
print('mock pytest started',flush=True)
if case in {'success','failure'}:
    print('4 passed' if case == 'success' else 'FAILED mock test',flush=True)
    sys.exit(0 if case == 'success' else 17)
child_code='import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)' if case == 'ignore-term' else 'import time; time.sleep(60)'
child=subprocess.Popen([sys.executable,'-c',child_code])
Path(os.environ['DESCENDANT_PID']).write_text(str(child.pid))
if case == 'ignore-term':
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
else:
    def stop(signal_number,frame):
        child.terminate()
        child.wait(timeout=2)
        raise SystemExit(143)
    signal.signal(signal.SIGTERM,stop)
time.sleep(60)
''')
    executable.chmod(0o755)
    output = tmp_path / "github-output"
    pid_path = tmp_path / "child.pid"
    env = {"PATH": os.pathsep.join((str(tmp_path), str(Path(sys.executable).parent), os.environ["PATH"])),
           "PYTHONPATH": str(REPO_ROOT / "scripts"), "LANG": "C.UTF-8",
           "PYTEST_PROCESS_CASE": case, "GITHUB_OUTPUT": str(output), "DESCENDANT_PID": str(pid_path)}
    started = time.monotonic()
    try:
        result = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env,
                                capture_output=True, timeout=5)
        assert time.monotonic() - started < 3
        assert b"mock pytest started" in (tmp_path / "test-output.txt").read_bytes()
        assert result.returncode == expected
        if pid_path.exists():
            pid = int(pid_path.read_text())
            deadline = time.monotonic() + 1
            while _running(pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not _running(pid), "timeout left a running child holding the tee pipe"
    finally:
        if pid_path.exists() and _running(pid := int(pid_path.read_text())):
            os.kill(pid, signal.SIGKILL)
