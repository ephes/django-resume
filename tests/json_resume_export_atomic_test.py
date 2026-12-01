import json
import os
import stat
from io import StringIO

import pytest
from django.core.management import call_command, CommandError

from django_resume.models import Resume
from django_resume.plugins.identity import IdentityPlugin


@pytest.fixture
def export_resume(user):
    user.save()
    resume = Resume.objects.create(name="Zoë 東京", slug="unicode-export", owner=user)
    IdentityPlugin().data.set_data(resume, {"name": "Zoë 東京"})
    resume.save()
    return resume


def export(output):
    call_command(
        "export_json_resume", "unicode-export", output=str(output), stderr=StringIO()
    )


@pytest.mark.django_db
@pytest.mark.parametrize("linked", [False, True])
def test_successful_export_is_complete_unicode(export_resume, tmp_path, linked):
    output = tmp_path / "resume.json"
    output.write_bytes(b"previous export")
    destination = output
    if linked:
        destination = tmp_path / "link.json"
        destination.symlink_to(output)
    export(destination)
    if linked:
        assert destination.is_symlink()
    if os.name != "nt":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert (
        json.loads(output.read_text(encoding="utf-8"))["basics"]["name"] == "Zoë 東京"
    )
    assert "東京" in output.read_text(encoding="utf-8")
    assert output.read_bytes().endswith(b"\n")
    assert set(tmp_path.iterdir()) == {output, destination}


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["publish", "invalid", "replace-fails"])
def test_closed_diagnostics_preserve_file_export_outcome(
    export_resume, tmp_path, monkeypatch, outcome
):
    from django_resume.formats.json_resume import export as exporter

    output = tmp_path / "resume.json"
    previous = b"previous export"
    output.write_bytes(previous)
    stderr = StringIO()
    stderr.close()

    def run():
        call_command(
            "export_json_resume", "unicode-export", output=str(output), stderr=stderr
        )

    if outcome == "invalid":
        monkeypatch.setattr(
            exporter, "validate_document", lambda document: ["synthetic schema error"]
        )
        with pytest.raises(CommandError, match="failed JSON Resume schema validation"):
            run()
    elif outcome == "replace-fails":

        def reject_replace(*args, **kwargs):
            raise OSError("synthetic replacement failure")

        monkeypatch.setattr(os, "replace", reject_replace)
        with pytest.raises(OSError, match="synthetic replacement failure"):
            run()
    else:
        run()

    if outcome == "publish":
        assert json.loads(output.read_bytes())["basics"]["name"] == "Zoë 東京"
        assert output.read_bytes().endswith(b"\n")
    else:
        assert output.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.django_db
@pytest.mark.parametrize("closed", [True, False], ids=["closed", "missing"])
def test_unavailable_stderr_preserves_stdout_schema_rejection(
    export_resume, monkeypatch, closed
):
    from django_resume.formats.json_resume import export as exporter

    monkeypatch.setattr(
        exporter, "validate_document", lambda document: ["synthetic schema error"]
    )
    stdout = StringIO()
    options = {"stdout": stdout}
    if closed:
        stderr = StringIO()
        stderr.close()
        options["stderr"] = stderr
    else:
        monkeypatch.setattr("sys.stderr", None)

    with pytest.raises(CommandError, match="failed JSON Resume schema validation"):
        call_command("export_json_resume", "unicode-export", **options)
    assert stdout.getvalue() == ""


@pytest.mark.django_db
def test_missing_stderr_still_publishes_file_export(
    export_resume, tmp_path, monkeypatch
):
    output = tmp_path / "resume.json"
    # A CLI started with fd 2 closed runs with sys.stderr set to None.
    monkeypatch.setattr("sys.stderr", None)
    call_command("export_json_resume", "unicode-export", output=str(output))
    monkeypatch.undo()
    assert json.loads(output.read_bytes())["basics"]["name"] == "Zoë 東京"


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["short-write", "write", "flush", "replace"])
@pytest.mark.parametrize("linked", [False, True])
def test_failed_export_preserves_previous_bytes(
    export_resume, tmp_path, monkeypatch, failure, linked
):
    from django_resume.management.commands import export_json_resume as command
    import builtins

    output = tmp_path / "resume.json"
    previous = b"previous complete export\n\xff"
    output.write_bytes(previous)
    destination = output
    if linked:
        destination = tmp_path / "link.json"
        destination.symlink_to(output)
    real_open = builtins.open
    injected = []

    class FailingWriter:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def write(self, data):
            if failure == "short-write":
                injected.append(failure)
                return self.handle.write(data[:5])
            if failure == "write":
                self.handle.write(data[:5])
                injected.append(failure)
                raise OSError("injected partial write")
            return self.handle.write(data)

        def flush(self):
            if failure == "short-write":
                return self.handle.flush()
            injected.append(failure)
            raise OSError("injected flush")

    if failure in {"short-write", "write", "flush"}:

        def failing_open(*args, **kwargs):
            return FailingWriter(real_open(*args, **kwargs))

        monkeypatch.setattr(command, "open", failing_open, raising=False)
    else:

        def fail_replace(*args, **kwargs):
            injected.append(failure)
            raise OSError("injected replace")

        monkeypatch.setattr(os, "replace", fail_replace)

    error = OSError if failure == "replace" else CommandError
    with pytest.raises(error) as exc_info:
        export(destination)
    if failure == "replace":
        assert str(exc_info.value) == "injected replace"
    else:
        reason = {
            "short-write": "short write",
            "write": "injected partial write",
            "flush": "injected flush",
        }[failure]
        assert (
            str(exc_info.value)
            == f"Could not stage JSON Resume export for {str(destination)!r}: {reason}"
        )
        assert isinstance(exc_info.value.__cause__, OSError)
    assert injected == [failure]
    assert output.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {output, destination}
    if linked:
        assert destination.is_symlink()
    if failure == "short-write":
        monkeypatch.undo()
        expected = StringIO()
        call_command(
            "export_json_resume", "unicode-export", stdout=expected, stderr=StringIO()
        )
        export(destination)
        assert output.read_bytes() == expected.getvalue().encode("utf-8")
        assert set(tmp_path.iterdir()) == {output, destination}


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_nonregular_output_is_rejected(export_resume, tmp_path, kind):
    output = tmp_path / "destination"
    if kind == "directory":
        output.mkdir()
    else:
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs unavailable on this platform")
        os.mkfifo(output)
    before = output.stat()
    with pytest.raises(CommandError, match="regular file"):
        export(output)
    assert output.stat().st_ino == before.st_ino
    assert output.stat().st_mode == before.st_mode
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.django_db
@pytest.mark.parametrize("fault", ["file", "directory"])
def test_export_sync_failure_reports_publication_outcome(
    export_resume, tmp_path, monkeypatch, fault
):
    output = tmp_path / "resume.json"
    previous = b"previous export"
    output.write_bytes(previous)
    stderr = StringIO()
    synced = []
    real_fsync = os.fsync

    def fsync(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        synced.append(kind)
        assert not stderr.getvalue()
        if kind == "file":
            assert output.read_bytes() == previous
        else:
            assert json.loads(output.read_bytes())["basics"]["name"] == "Zoë 東京"
        if kind == fault:
            raise OSError("synthetic sync failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    if fault == "file":
        with pytest.raises(
            CommandError,
            match="Could not stage JSON Resume export .*: synthetic sync failure",
        ):
            call_command(
                "export_json_resume",
                "unicode-export",
                output=str(output),
                stderr=stderr,
            )
        assert synced == ["file"]
        assert output.read_bytes() == previous
    else:
        with pytest.raises(CommandError, match="visible.*durability is uncertain"):
            call_command(
                "export_json_resume",
                "unicode-export",
                output=str(output),
                stderr=stderr,
            )
        assert synced == ["file", "directory"]
        assert json.loads(output.read_bytes())["basics"]["name"] == "Zoë 東京"
    assert not stderr.getvalue()
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.django_db
@pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory descriptors")
@pytest.mark.parametrize("move_before_replace", [False, True])
def test_export_syncs_directory_used_for_replacement(
    export_resume, tmp_path, monkeypatch, move_before_replace
):
    parent = tmp_path / "exports"
    moved = tmp_path / "moved"
    parent.mkdir()
    output = parent / "resume.json"
    output.write_bytes(b"previous export")
    original_directory = parent.stat()
    real_replace = os.replace
    real_fsync = os.fsync
    synced_directories = []

    def move_parent():
        parent.rename(moved)
        parent.mkdir()
        output.write_bytes(b"unrelated export")

    def replace(src, dst, **kwargs):
        if move_before_replace:
            move_parent()
        real_replace(src, dst, **kwargs)
        if not move_before_replace:
            move_parent()

    def fsync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            synced_directories.append(info)
        real_fsync(fd)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "fsync", fsync)
    export(output)

    (synced_directory,) = synced_directories
    assert os.path.samestat(synced_directory, original_directory)
    assert output.read_bytes() == b"unrelated export"
    moved_output = moved / output.name
    assert json.loads(moved_output.read_bytes())["basics"]["name"] == "Zoë 東京"
    assert list(moved.iterdir()) == [moved_output]


@pytest.mark.django_db
def test_export_without_directory_descriptors_reports_uncertain_durability(
    export_resume, tmp_path, monkeypatch
):
    from django_resume.management.commands import export_json_resume as command

    monkeypatch.setattr(command, "_SUPPORTS_DIRECTORY_FD", False)
    output = tmp_path / "resume.json"

    with pytest.raises(CommandError, match="visible.*durability is uncertain"):
        export(output)

    assert json.loads(output.read_bytes())["basics"]["name"] == "Zoë 東京"
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.django_db
@pytest.mark.parametrize("phase", ["file-sync", "replace"])
def test_cleanup_failure_reports_primary_error_and_stage(
    export_resume, tmp_path, monkeypatch, phase
):
    output = tmp_path / "resume.json"
    previous = {"basics": {"name": "Previous synthetic export"}}
    output.write_text(json.dumps(previous), encoding="utf-8")
    primary_error = OSError(f"synthetic {phase} failure")
    stage_paths = []

    def fail(*args, **kwargs):
        raise primary_error

    def fail_unlink(path, *, dir_fd=None):
        stage_paths.append(output.parent / path)
        raise PermissionError("synthetic cleanup failure")

    monkeypatch.setattr(os, "fsync" if phase == "file-sync" else "replace", fail)
    monkeypatch.setattr(os, "unlink", fail_unlink)
    with pytest.raises(CommandError) as exc_info:
        export(output)

    (stage_path,) = stage_paths
    expected = (
        f"Could not stage JSON Resume export for {str(output)!r}: {primary_error}"
        if phase == "file-sync"
        else str(primary_error)
    )
    assert str(exc_info.value).splitlines() == [
        expected,
        f"Could not remove staging file at {str(stage_path)!r}: "
        "synthetic cleanup failure",
    ]
    if phase == "replace":
        assert exc_info.value.__cause__ is primary_error
    else:
        assert exc_info.value.__cause__.__cause__ is primary_error
    assert json.loads(output.read_bytes()) == previous
    assert json.loads(stage_path.read_bytes())["basics"]["name"] == "Zoë 東京"
    assert set(tmp_path.iterdir()) == {output, stage_path}


@pytest.mark.django_db
def test_directory_sync_failure_is_not_masked_by_cleanup(
    export_resume, tmp_path, monkeypatch
):
    output = tmp_path / "resume.json"
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic directory sync failure")
        real_fsync(fd)

    def unlink(*args, **kwargs):
        raise PermissionError("synthetic cleanup failure")

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(CommandError, match="visible.*durability is uncertain"):
        export(output)
    assert json.loads(output.read_bytes())["basics"]["name"] == "Zoë 東京"
