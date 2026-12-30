"""Every Python suite of this repo loads no_real_writes.py, which refuses a write to a real folder.

The write is tried for real, in a child process whose home is an invented one, so even without the guard nothing real is
within reach. scripts/no_real_writes.py says what it refuses and what it cannot see."""

import hashlib
import os
import subprocess
import sys

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
PROBE = """
import os
def pytest_collection_finish(session):
    assert session.items
    print("PROBE: the suite is loaded", flush=True)
    with open(os.environ["PROBE_TARGET"], "w") as f:
        f.write("after")
"""


# suite -> its first test file. integrations/hermes/upstream has one too, which runs in a hermes-agent checkout.
SUITES = {"tests": "test_backup.py", "eval/recall_election": "test_harness.py"}


@pytest.mark.parametrize("where", ["the repo", "its own folder"])
@pytest.mark.parametrize("suite", sorted(SUITES))
def test_no_suite_can_write_in_the_home(tmp_path, suite, where):
    """The write comes from a plugin, after the suite's own files are loaded as pytest loads them. The path is the invented
    home's in full: "~" leads somewhere else by then."""
    home = tmp_path / "home"
    temp = home / "tmp"
    temp.mkdir(parents=True)
    target = home / "real.json"
    target.write_text("before")
    (temp / "home_probe.py").write_text(PROBE)
    env = os.environ | {"PROBE_TARGET": str(target), "PYTHONPATH": str(temp)}
    env |= dict.fromkeys(("HOME", "USERPROFILE"), str(home))
    env |= dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temp))
    folder = os.path.join(REPO, suite)
    test, cwd = (
        (os.path.join(suite, SUITES[suite]), REPO)
        if where == "the repo"
        else (SUITES[suite], folder)
    )
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--collect-only",
            "-p",
            "no:cacheprovider",
            "-p",
            "home_probe",
            test,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    said = r.stdout + r.stderr
    assert "PROBE: the suite is loaded" in said, said
    assert target.read_text() == "before", f"{suite} let a test write in the home"
    assert r.returncode != 0 and "RealFolderWrite" in said, said


WAYS = {
    "open": "open(T, 'w').write('after')",
    "copy2": "import shutil; shutil.copy2(N, T)",
    "copytree": "import shutil; shutil.copytree(os.path.dirname(N), H, dirs_exist_ok=True)",
    "replace": "os.replace(N, T)",
    "database by its address": "import pathlib, sqlite3; "
    "sqlite3.connect(pathlib.Path(T + '.db').as_uri() + '?mode=rwc', uri=True).execute('create table t (a)')",
    "a program that stands there": "import subprocess; "
    "subprocess.run([sys.executable, '-c', 'open(\"real.json\", \"w\")'], cwd=H)",
}


@pytest.mark.parametrize("way", WAYS)
def test_each_way_to_write_there_is_refused_on_this_system(tmp_path, way):
    """Python does not report the same things everywhere: shutil.copy2 opens no file of its own on Windows. Each way
    is also done without the guard and has to change the home then, or it would prove nothing."""
    home = tmp_path / "home"
    temp = home / "tmp"
    temp.mkdir(parents=True)
    target = home / "real.json"
    env = os.environ | dict.fromkeys(("HOME", "USERPROFILE"), str(home))
    env |= dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temp))
    env.pop("RUNNER_TEMP", None)
    for guarded in (True, False):
        (temp / "new").mkdir(exist_ok=True)
        (temp / "new" / "real.json").write_text("after")
        target.write_text("before")
        head = f"import os, sys; T = {str(target)!r}; H = {str(home)!r}\n"
        head += f"N = {str(temp / 'new' / 'real.json')!r}\n"
        if guarded:
            head += (
                f"sys.path.insert(0, {os.path.join(REPO, 'scripts')!r}); import no_real_writes\n"
            )
            head += "no_real_writes.own_home()\n"
        r = subprocess.run(
            [sys.executable, "-c", head + WAYS[way]],
            cwd=temp,
            env=env,
            capture_output=True,
            text=True,
        )
        changed = target.read_text() != "before" or (home / "real.json.db").exists()
        assert changed != guarded, r.stdout + r.stderr
        assert ("RealFolderWrite" in r.stderr) == guarded, r.stdout + r.stderr


def test_the_guard_is_the_reviewed_file():
    """The file is a copy, unedited: a change is reviewed where it has its home, then comes here with its new hash."""
    with open(os.path.join(REPO, "scripts", "no_real_writes.py"), "rb") as f:
        assert (
            hashlib.sha256(f.read().replace(b"\r\n", b"\n")).hexdigest()
            == "6c411ce47d5e827859d128550b38aca2411ffcaa59dff80a3325ba7f42baf6c6"
        )
