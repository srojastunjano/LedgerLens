"""LedgerLens.command, run against fake colima/docker/make/curl/python/open commands.

Nothing here touches the real containers or database: the fakes are the only tools on PATH
(plus /usr/bin and /bin), and the script is copied to a temporary project folder whose name
contains spaces.
"""

import os
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from ledgerlens import web

SCRIPT = Path(__file__).resolve().parents[1] / "LedgerLens.command"

FAKES = {
    "colima": """
echo "colima $*" >> "$STATE/calls"
case "$1" in
  status) [ -e "$STATE/colima-running" ] ;;
  start) touch "$STATE/colima-running" ;;
  stop) echo "STOPPED" >> "$STATE/calls" ;;
esac
""",
    "docker": """
echo "docker[$DOCKER_CONTEXT] $1" >> "$STATE/calls"
case "$1" in
  info) exit 0 ;;
  inspect)
    name=${@: -1}
    [ -e "$STATE/missing-$name" ] && exit 1
    [ -e "$STATE/running-$name" ] && echo true || echo false ;;
  start)
    echo "docker start $2" >> "$STATE/calls"
    [ -e "$STATE/start-fails" ] && exit 1
    touch "$STATE/running-$2" ;;
  exec)
    [ -e "$STATE/db-never-ready" ] && { echo "starting up" >&2; exit 2; }
    [ -e "$STATE/running-ledgerlens-db" ] || exit 1
    sql=${@: -1}
    case "$sql" in
      "SELECT 1") echo 1 ;;
      *max*) echo "$(cat "$STATE/docs")|2026-12-24|${FAKE_FAILED:-0}|0|0" ;;
      *) cat "$STATE/docs" ;;
    esac ;;
esac
""",
    "make": """
echo "make $*" >> "$STATE/calls"
rm -f "$STATE/missing-ledgerlens-db"
touch "$STATE/running-ledgerlens-db"
""",
    "curl": """
case "$*" in
  *127.0.0.1:8082*) [ -e "$STATE/web-down" ] && exit 7; echo "LedgerLens"; exit 0 ;;
esac
[ -e "$STATE/no-internet" ] && exit 6
exit 0
""",
    "open": 'echo "open $*" >> "$STATE/calls"',
    "sleep": "exit 0",
    "caffeinate": """
echo "caffeinate $*" >> "$STATE/calls"
trap 'touch "$STATE/caffeinate-ended"; exit 0' TERM
while [ "$1" != "-w" ]; do shift; done
while kill -0 "$2" 2>/dev/null; do /bin/sleep 0.05; done
touch "$STATE/caffeinate-ended"
""",
}

FAKE_PYTHON = """
echo "python $*" >> "$STATE/calls"
step=$2
if [ "$step" = ledgerlens.db ]; then
  [ -e "$STATE/migrate-fails" ] && { echo "boom" >&2; exit 1; }
  echo "up to date"; exit 0
fi
if [ -e "$STATE/fail-$3" ]; then
  echo "FAILED document 7: SECRET-TOKEN" >&2
  cat "$STATE/fail-$3" >&2
  exit 1
fi
case "$3" in
  discover) echo "queued 2 new documents"; echo $(( $(cat "$STATE/docs") + 2 )) > "$STATE/docs" ;;
  download) echo "downloaded 2 documents" ;;
  process) echo "5 documents, 10 blocks"
           [ -e "$STATE/holding" ] ||  # only the first run is held
           while [ -e "$STATE/hold" ]; do touch "$STATE/holding"; /bin/sleep 0.05; done ;;
  index) echo "5 documents, 9 passages" ;;
  web) [ -e "$STATE/web-broken" ] || rm -f "$STATE/web-down" ;;
esac
"""


class Env:
    def __init__(self, base: Path):
        self.project = base / "Ledger Lens copy"
        self.state = base / "state"
        self.bin = base / "bin"
        self.project.mkdir()
        self.state.mkdir()
        self.bin.mkdir()
        (self.project / ".venv" / "bin").mkdir(parents=True)
        shutil.copy(SCRIPT, self.project / "LedgerLens.command")
        for name, body in FAKES.items():
            self._tool(self.bin / name, body)
        self._tool(self.project / ".venv" / "bin" / "python", FAKE_PYTHON)
        (self.state / "docs").write_text("100")
        for name in ("colima-running", "running-ledgerlens-db", "running-ledgerlens-viewer"):
            self.flag(name)
        self.env = {
            "HOME": str(base),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STATE": str(self.state),
            "TMPDIR": str(base),
        }

    def _tool(self, path: Path, body: str) -> None:
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def flag(self, name: str, content: str = "") -> None:
        (self.state / name).write_text(content)

    def unflag(self, name: str) -> None:
        (self.state / name).unlink()

    def popen(self, *args: str) -> subprocess.Popen:
        return subprocess.Popen(
            [str(self.project / "LedgerLens.command"), *args],
            cwd="/",
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def run(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.project / "LedgerLens.command"), *args],
            cwd="/",
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    @property
    def calls(self) -> list[str]:
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def steps(self) -> list[str]:
        return [c.split()[-1] for c in self.calls if c.startswith("python -m ")]

    @property
    def log_text(self) -> str:
        return "".join(p.read_text() for p in (self.project / "data" / "logs").glob("*.log"))


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_file_is_executable_bash_without_personal_paths():
    assert os.access(SCRIPT, os.X_OK)
    text = SCRIPT.read_text()
    assert text.startswith("#!/bin/bash\n")
    assert "/Users/" not in text


def test_full_update_when_everything_runs(env):
    result = env.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert env.steps() == ["ledgerlens.db", "discover", "download", "process", "index"]
    assert "New filings added:  2" in result.stdout
    assert "Total documents:    102" in result.stdout
    assert "Newest filing:      2026-12-24" in result.stdout
    assert "Problems:           none" in result.stdout
    assert "http://127.0.0.1:8081" in result.stdout
    assert "open http://127.0.0.1:8082" in env.calls
    assert not any(c.startswith("colima start") for c in env.calls)
    assert len(list((env.project / "data" / "logs").glob("ledgerlens-*.log"))) == 1
    assert not (env.project / "data" / ".update.lock").is_symlink()


def test_docker_context_is_set_for_the_script_only(env):
    env.run()
    docker_calls = [c for c in env.calls if c.startswith("docker[")]
    assert docker_calls and all(c.startswith("docker[colima]") for c in docker_calls)
    assert not any("context" in c for c in env.calls)


def test_colima_stopped_is_started_without_settings(env):
    env.unflag("colima-running")
    result = env.run()
    assert result.returncode == 0, result.stdout
    assert "colima start" in env.calls
    assert all(c in ("colima status", "colima start") for c in env.calls if c.startswith("colima"))


def test_colima_is_never_stopped(env):
    env.unflag("colima-running")
    env.flag("db-never-ready")
    env.run()
    assert "STOPPED" not in env.calls
    assert not any(c.startswith("colima stop") for c in env.calls)


def test_stopped_containers_are_started(env):
    env.unflag("running-ledgerlens-db")
    env.unflag("running-ledgerlens-viewer")
    result = env.run()
    assert result.returncode == 0, result.stdout
    assert "docker start ledgerlens-db" in env.calls
    assert "docker start ledgerlens-viewer" in env.calls
    assert env.calls.index("docker start ledgerlens-db") < env.calls.index(
        "docker start ledgerlens-viewer"
    )
    assert "Database: ready" in result.stdout


def test_missing_database_container_uses_make_db_up(env):
    env.unflag("running-ledgerlens-db")
    env.flag("missing-ledgerlens-db")
    result = env.run()
    assert result.returncode == 0, result.stdout
    assert "make db-up" in env.calls
    assert "docker start ledgerlens-db" not in env.calls


def test_missing_viewer_is_reported_and_the_update_goes_on(env):
    env.unflag("running-ledgerlens-viewer")
    env.flag("missing-ledgerlens-viewer")
    result = env.run()
    assert result.returncode == 0, result.stdout
    assert "Viewer:   container not found" in result.stdout
    assert env.steps()[-1] == "index"
    assert [c for c in env.calls if c.startswith("open")] == ["open http://127.0.0.1:8082"]
    assert "http://127.0.0.1:8081" not in result.stdout.split("Summary")[1]


def test_database_never_ready(env):
    env.flag("db-never-ready")
    result = env.run()
    assert result.returncode == 1
    assert env.steps() == []
    assert "did not accept queries within 90 seconds" in result.stdout
    assert "http://127.0.0.1:8081" in result.stdout  # the viewer is still offered
    assert not (env.project / "data" / ".update.lock").is_symlink()


def test_no_internet_still_reads_and_indexes_what_is_downloaded(env):
    env.flag("no-internet")
    result = env.run()
    assert result.returncode == 1
    assert env.steps() == ["ledgerlens.db", "process", "index"]
    assert "SEC could not be reached" in result.stdout
    assert "still running" in result.stdout


def test_failing_step_does_not_stop_the_later_ones_and_hides_raw_errors(env):
    env.flag("fail-discover")
    result = env.run()
    assert result.returncode == 1
    assert env.steps() == ["ledgerlens.db", "discover", "download", "process", "index"]
    assert "Looking for new filings: 1 could not be done" in result.stdout
    assert "SECRET-TOKEN" not in result.stdout
    assert "SECRET-TOKEN" in env.log_text


@pytest.mark.parametrize(
    "error, sentence",
    [
        ("blocked by SEC: 429", "the SEC is limiting requests"),
        ("error: SEC_USER_AGENT is not set.", "(SEC_USER_AGENT) is missing in the .env file"),
    ],
)
def test_a_known_failure_is_explained(env, error, sentence):
    env.flag("fail-download", error)
    result = env.run()
    assert result.returncode == 1
    assert sentence in result.stdout
    assert env.steps()[-2:] == ["process", "index"]


def test_failing_migration_skips_the_steps(env):
    env.flag("migrate-fails")
    result = env.run()
    assert result.returncode == 1
    assert env.steps() == ["ledgerlens.db"]
    assert "could not be updated" in result.stdout


def test_second_run_at_the_same_time_is_refused(env):
    env.flag("hold")
    first = env.popen()
    try:
        for _ in range(200):
            if (env.state / "holding").exists():
                break
            time.sleep(0.05)
        assert (env.state / "holding").exists()
        second = env.run()
        assert second.returncode == 3
        assert "already running" in second.stdout
        assert env.steps().count("discover") == 1
        env.unflag("hold")
        out, _ = first.communicate(timeout=60)
        assert first.returncode == 0, out
    finally:
        if first.poll() is None:
            first.kill()
    assert not (env.project / "data" / ".update.lock").is_symlink()
    assert env.run().returncode == 0


# The start time `ps` prints depends on the language and the time zone of whoever asks.
ONE_PLACE = {"LANG": "en_GB.UTF-8", "TZ": "America/New_York"}
ANOTHER_PLACE = {"LANG": "C", "TZ": "Asia/Tokyo"}


def move_to(monkeypatch, place):
    monkeypatch.delenv("LC_ALL", raising=False)
    for name, value in place.items():
        monkeypatch.setenv(name, value)


@contextmanager
def held_update(env, place):
    """A launcher started in `place`, in the middle of its update."""
    env.flag("hold")
    env.env |= place
    first = env.popen()
    try:
        for _ in range(200):
            if (env.state / "holding").exists():
                break
            time.sleep(0.05)
        assert (env.state / "holding").exists()
        yield
    finally:
        env.unflag("hold")
        first.communicate(timeout=60)


def test_a_launcher_elsewhere_still_sees_the_lock(env):
    with held_update(env, ONE_PLACE):
        env.env |= ANOTHER_PLACE
        assert env.run().returncode == 3


def test_the_page_elsewhere_sees_the_lock_of_the_launcher(env, monkeypatch):
    monkeypatch.setattr(web, "LOCK", env.project / "data" / ".update.lock")
    with held_update(env, ONE_PLACE):
        move_to(monkeypatch, ANOTHER_PLACE)
        with pytest.raises(web.UpdateRunning), web.update_lock():
            pass


def test_a_launcher_elsewhere_sees_the_lock_of_the_page(env, monkeypatch):
    monkeypatch.setattr(web, "LOCK", env.project / "data" / ".update.lock")
    move_to(monkeypatch, ONE_PLACE)
    env.env |= ANOTHER_PLACE
    with web.update_lock():
        assert env.run().returncode == 3
    assert env.steps() == []


def test_documents_marked_failed_are_counted_in_the_summary(env):
    env.env["FAKE_FAILED"] = "3"
    assert "Documents marked failed: 3" in env.run().stdout


def test_stale_lock_of_a_dead_process_does_not_block(env):
    dead = subprocess.Popen(["/usr/bin/true"])
    dead.wait()
    (env.project / "data").mkdir()
    os.symlink(f"{dead.pid}|Mon Jan  1 00:00:00 2024", env.project / "data" / ".update.lock")
    result = env.run()
    assert result.returncode == 0, result.stdout
    assert env.steps().count("discover") == 1


def test_lock_with_a_reused_pid_does_not_block(env):
    # This very process is alive, but it did not start at the time the lock says.
    (env.project / "data").mkdir()
    os.symlink(f"{os.getpid()}|Mon Jan  1 00:00:00 2024", env.project / "data" / ".update.lock")
    assert env.run().returncode == 0


def test_start_only_does_not_update_or_keep_awake(env):
    env.unflag("running-ledgerlens-db")
    result = env.run("--start-only")
    assert result.returncode == 0, result.stdout
    assert env.steps() == []
    assert "docker start ledgerlens-db" in env.calls
    assert not any(c.startswith("caffeinate") for c in env.calls)
    assert "open http://127.0.0.1:8082" in env.calls
    assert "New filings added" not in result.stdout


def test_start_only_works_while_an_update_runs(env):
    env.flag("hold")
    first = env.popen()
    try:
        for _ in range(200):
            if (env.state / "holding").exists():
                break
            time.sleep(0.05)
        assert env.run("--start-only", "--no-open").returncode == 0
    finally:
        env.unflag("hold")
        first.communicate(timeout=60)


def test_no_open(env):
    result = env.run("--no-open")
    assert result.returncode == 0
    assert not any(c.startswith("open") for c in env.calls)
    assert "http://127.0.0.1:8081" in result.stdout


def test_unknown_option(env):
    result = env.run("--bogus")
    assert result.returncode == 2
    assert env.calls == []


def test_caffeinate_runs_during_the_update_and_ends_after(env):
    env.run()
    assert any(c.startswith("caffeinate") and "-w" in c for c in env.calls)
    for _ in range(100):
        if (env.state / "caffeinate-ended").exists():
            break
        time.sleep(0.05)
    assert (env.state / "caffeinate-ended").exists()


def test_only_the_20_latest_logs_are_kept(env):
    logs = env.project / "data" / "logs"
    logs.mkdir(parents=True)
    for n in range(25):
        old = logs / f"ledgerlens-2020010{n % 10}-0000{n:02d}.log"
        old.write_text("old")
        os.utime(old, (1_600_000_000 + n, 1_600_000_000 + n))
    env.run()
    kept = sorted(p.name for p in logs.glob("ledgerlens-*.log"))
    assert len(kept) == 20
    assert any(n.startswith(f"ledgerlens-{time.strftime('%Y%m%d')}") for n in kept)


def test_page_is_started_when_it_is_not_running(env):
    env.flag("web-down")
    # The page starts in the background and `sleep` is fake: give it real time to answer.
    env._tool(env.bin / "sleep", "/bin/sleep 0.1")
    result = env.run("--start-only")
    assert result.returncode == 0, result.stdout
    assert env.steps() == ["web"]
    assert "Page:     started" in result.stdout
    assert "open http://127.0.0.1:8082" in env.calls


def test_page_that_does_not_start_is_a_problem_and_the_viewer_opens(env):
    env.flag("web-down")
    env.flag("web-broken")
    result = env.run()
    assert result.returncode == 1
    assert "page to add companies could not be started" in result.stdout
    assert env.steps()[-1] == "index"
    assert "open http://127.0.0.1:8081" in env.calls
