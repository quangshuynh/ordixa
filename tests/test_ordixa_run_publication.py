"""
tests for publishing a run: the hidden staging folder becomes run-<id> in a
single rename, and on Windows a rename refused while another program briefly
has the folder or a file in it open is retried for a few seconds
"""

import errno
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
from ordixa_helpers import EXPORTS_DIR, PROFILE_PATH, build_profile

from app.ordixa import manifest
from app.ordixa.cli import EXIT_OUTPUT, main
from app.ordixa.manifest import MANIFEST_NAME, publish_run, write_run_outputs
from app.ordixa.pipeline import process

ACCESS_DENIED = 5
SHARING_VIOLATION = 32
REAL_RENAME = os.rename


def refusal(winerror, kind=PermissionError, code=errno.EACCES, text=None):
    """
    describes an error Windows raises for a refused rename
    :param winerror: Windows error code
    :param kind: exception class Python raises for it
    :param code: matching errno value
    :param text: Windows message, defaulting to the access-denied text
    :returns: function(source, target) building the exception
    """

    def build(source, target):
        error = kind(
            code, text or "Access is denied", str(source), winerror, str(target)
        )
        # Windows sets winerror from the constructor; other platforms ignore it
        error.winerror = winerror
        return error

    return build


class Renames:
    """
    stands in for os.rename: raises the queued errors in turn (or one error
    on every attempt), otherwise renames for real; records each attempt and
    each pause the publisher takes between attempts
    """

    def __init__(self, monkeypatch, errors=(), always=None, windows=True):
        """
        :param monkeypatch: pytest monkeypatch fixture
        :param errors: error builders raised on the first attempts, in order
        :param always: error builder raised on every attempt instead
        :param windows: whether the publisher behaves as on Windows
        """
        self.errors = list(errors)
        self.always = always
        self.attempts = []
        self.raised = []
        self.sleeps = []
        monkeypatch.setattr(os, "rename", self.rename)
        monkeypatch.setattr(manifest, "sleep", self.sleeps.append)
        monkeypatch.setattr(manifest, "WINDOWS", windows)

    def rename(self, source, target):
        """
        :param source: staging directory
        :param target: run directory
        :returns: none
        """
        self.attempts.append(Path(target).name)
        build = self.always or (self.errors.pop(0) if self.errors else None)
        if build is not None:
            self.raised.append(build(source, target))
            raise self.raised[-1]
        REAL_RENAME(source, target)


def publish(out_dir):
    """
    publishes a one-file run through publish_run
    :param out_dir: parent output directory
    :returns: tuple of run directory and manifest dictionary
    """

    def write(staging_dir, final_name, run_id):
        (staging_dir / MANIFEST_NAME).write_text(f"{run_id}\n", encoding="utf-8")
        return {"execution": {"output_directory": final_name}}

    return publish_run(out_dir, datetime.now(timezone.utc), write)


@pytest.mark.parametrize(
    ("winerror", "text"),
    [
        (ACCESS_DENIED, "Access is denied"),
        (
            SHARING_VIOLATION,
            "The process cannot access the file because it is being used by "
            "another process",
        ),
    ],
)
def test_briefly_refused_rename_is_retried_until_the_run_is_published(
    tmp_path, monkeypatch, capsys, winerror, text
):
    """
    a rename refused twice, as while a scanner reads the new files, is
    attempted again after short pauses and the complete run is published
    :param tmp_path: pytest temporary directory
    :param monkeypatch: pytest monkeypatch fixture
    :param capsys: pytest output capture
    :param winerror: Windows error code of the refusal
    :param text: Windows message for that code
    :returns: none
    """
    refused = refusal(winerror, text=text)
    renames = Renames(monkeypatch, [refused, refused])

    run_dir, run_manifest = write_run_outputs(
        process(build_profile(), EXPORTS_DIR / "clean"), tmp_path
    )

    assert renames.attempts == [run_dir.name] * 3
    assert len(renames.sleeps) == 2
    assert all(0 < pause <= 2 for pause in renames.sleeps)
    assert [path.name for path in tmp_path.iterdir()] == [run_dir.name]
    assert all(passed for _, passed in manifest.verify_run(run_dir))
    assert run_manifest["execution"]["output_directory"] == run_dir.name
    notice = capsys.readouterr().err
    assert "note:" in notice
    assert run_dir.name in notice
    assert f"WinError {winerror}" in notice


def test_rename_refused_throughout_fails_after_a_few_seconds(tmp_path, monkeypatch):
    """
    a rename that stays refused is attempted a bounded number of times over
    a few seconds, then fails with the Windows error, both folder names, and
    the number of attempts; the staging folder is removed
    :param tmp_path: pytest temporary directory
    :param monkeypatch: pytest monkeypatch fixture
    :returns: none
    """
    renames = Renames(monkeypatch, always=refusal(ACCESS_DENIED))

    with pytest.raises(PermissionError) as raised:
        publish(tmp_path)

    attempts = len(renames.attempts)
    assert 2 <= attempts <= 10
    assert len(renames.sleeps) == attempts - 1
    assert 1 <= sum(renames.sleeps) <= 5
    error = raised.value
    assert error.errno == errno.EACCES
    assert f"{attempts} attempts" in str(error)
    assert Path(error.filename).name.endswith(".partial")
    assert Path(error.filename2).name == renames.attempts[0]
    assert error.__cause__ is renames.raised[-1]
    assert list(tmp_path.iterdir()) == []


def test_cli_reports_a_rename_still_refused_as_an_output_error(
    tmp_path, monkeypatch, capsys
):
    """
    the command exits with the output error code, says the rename was
    refused and how often it was tried, and keeps no run directory
    :param tmp_path: pytest temporary directory
    :param monkeypatch: pytest monkeypatch fixture
    :param capsys: pytest output capture
    :returns: none
    """
    renames = Renames(monkeypatch, always=refusal(ACCESS_DENIED))
    out_dir = tmp_path / "out"

    code = main(
        [
            "run",
            "--profile",
            str(PROFILE_PATH),
            "--input",
            str(EXPORTS_DIR / "clean"),
            "--out",
            str(out_dir),
        ]
    )

    err = capsys.readouterr().err
    assert code == EXIT_OUTPUT
    assert "output error:" in err
    assert "Access is denied" in err
    assert f"{len(renames.attempts)} attempts" in err
    assert list(out_dir.iterdir()) == []


def test_existing_run_directory_is_neither_replaced_nor_retried(tmp_path, monkeypatch):
    """
    when run-<id> appears before the rename, publishing fails at the first
    attempt and the earlier directory keeps its contents
    :param tmp_path: pytest temporary directory
    :param monkeypatch: pytest monkeypatch fixture
    :returns: none
    """
    renames = Renames(monkeypatch)

    def write(staging_dir, final_name, run_id):
        (staging_dir / MANIFEST_NAME).write_text("new run\n", encoding="utf-8")
        earlier = tmp_path / final_name
        earlier.mkdir()
        (earlier / MANIFEST_NAME).write_text("earlier run\n", encoding="utf-8")
        return {}

    with pytest.raises(OSError):
        publish_run(tmp_path, datetime.now(timezone.utc), write)

    assert len(renames.attempts) == 1
    assert renames.sleeps == []
    assert [path.name for path in tmp_path.iterdir()] == renames.attempts
    assert (tmp_path / renames.attempts[0] / MANIFEST_NAME).read_text(
        encoding="utf-8"
    ) == "earlier run\n"


@pytest.mark.parametrize(
    "build",
    [
        refusal(
            183,
            FileExistsError,
            errno.EEXIST,
            "Cannot create a file when that file already exists",
        ),
        refusal(19, PermissionError, errno.EACCES, "The media is write protected"),
        refusal(
            3,
            FileNotFoundError,
            errno.ENOENT,
            "The system cannot find the path specified",
        ),
        refusal(
            17,
            OSError,
            errno.EXDEV,
            "The system cannot move the file to a different disk drive",
        ),
        lambda source, target: PermissionError(
            errno.EACCES, "Permission denied", str(source)
        ),
    ],
    ids=[
        "target-exists",
        "write-protected",
        "path-not-found",
        "other-drive",
        "no-winerror",
    ],
)
def test_other_rename_errors_fail_at_once(tmp_path, monkeypatch, build):
    """
    errors that waiting cannot resolve are raised unchanged at the first
    attempt, and the staging folder is removed
    :param tmp_path: pytest temporary directory
    :param monkeypatch: pytest monkeypatch fixture
    :param build: builder of the error the rename raises
    :returns: none
    """
    renames = Renames(monkeypatch, [build])

    with pytest.raises(OSError) as raised:
        publish(tmp_path)

    assert raised.value is renames.raised[0]
    assert len(renames.attempts) == 1
    assert renames.sleeps == []
    assert list(tmp_path.iterdir()) == []


def test_refused_rename_is_not_retried_on_other_platforms(tmp_path, monkeypatch):
    """
    outside Windows a refused rename is a real permission problem and fails
    at the first attempt
    :param tmp_path: pytest temporary directory
    :param monkeypatch: pytest monkeypatch fixture
    :returns: none
    """
    renames = Renames(monkeypatch, [refusal(ACCESS_DENIED)], windows=False)

    with pytest.raises(PermissionError) as raised:
        publish(tmp_path)

    assert raised.value is renames.raised[0]
    assert len(renames.attempts) == 1
    assert renames.sleeps == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows rename behavior")
def test_run_is_published_once_a_file_held_open_is_closed(tmp_path, capsys):
    """
    on Windows, an open handle to a file in the staging folder makes the
    rename fail with error 5; the run is published once it is closed, as
    when an antivirus scan of a new file finishes
    :param tmp_path: pytest temporary directory
    :param capsys: pytest output capture
    :returns: none
    """

    def write(staging_dir, final_name, run_id):
        path = staging_dir / MANIFEST_NAME
        path.write_text("complete\n", encoding="utf-8")
        handle = path.open("rb")
        threading.Timer(0.3, handle.close).start()
        return {}

    run_dir, _ = publish_run(tmp_path, datetime.now(timezone.utc), write)

    assert [path.name for path in tmp_path.iterdir()] == [run_dir.name]
    assert (run_dir / MANIFEST_NAME).read_text(encoding="utf-8") == "complete\n"
    assert "WinError 5" in capsys.readouterr().err
