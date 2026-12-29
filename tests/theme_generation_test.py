"""Install failures must never mutate the renderer's active generation."""

import os
import shutil
import time
import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from django.core.management import CommandError, call_command

from tests.process_helpers import (
    HANG_GUARD,
    ended,
    join,
    process_context,
    wait_for,
)


def seed(target, versions=None):
    from django_resume.formats.json_resume import theme_cache

    versions = versions or {"resumed": "7.0.0", "jsonresume-theme-even": "0.26.1"}
    target.mkdir(parents=True, exist_ok=True)
    (target / "package.json").write_text(json.dumps({"dependencies": versions}))
    for package, version in versions.items():
        directory = target / "node_modules" / package
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "package.json").write_text(json.dumps({"version": version}))
    binary = theme_cache.resumed_bin(target)
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("complete")


def fake_npm(command, *, cwd, timeout):
    versions = (
        json.loads((cwd / "package.json").read_text())["dependencies"]
        if (cwd / "package.json").exists()
        else {}
    )
    for spec in command[command.index("--save-exact") + 1 :]:
        name, separator, version = spec.rpartition("@")
        if not separator or not name:
            name, version = spec, "1.0.0"
        versions[name] = version
    seed(cwd, versions)
    return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def cache(tmp_path, settings, monkeypatch):
    from django_resume.formats.json_resume import themes

    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = tmp_path
    seed(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name: "synthetic-npm")
    monkeypatch.setattr(
        themes,
        "export_resume",
        lambda resume: SimpleNamespace(
            document={}, report=SimpleNamespace(valid=True, notes=())
        ),
    )
    monkeypatch.setattr(themes, "portable_document", lambda document: document)
    return tmp_path


def assert_renders(monkeypatch, expected="complete"):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    def render(command, *, cwd, timeout, file_size_limit):
        assert (
            theme_cache._installed_package_version(cwd, "jsonresume-theme-even")
            == "0.26.1"
        )
        assert theme_cache._installed_package_version(cwd, "resumed") == "7.0.0"
        Path(command[command.index("--output") + 1]).write_text(
            theme_cache.resumed_bin(cwd).read_text()
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(theme_process, "run_process", render)
    assert themes.render_catalog_theme(SimpleNamespace(), "even").html == expected


@pytest.mark.parametrize("catalog", [False, True])
def test_install_can_run_during_export_but_not_during_render(
    cache, settings, monkeypatch, catalog
):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    settings.DJANGO_RESUME_JSON_RESUME_CACHE_LOCK_TIMEOUT = 0.2
    exporting, finish_export = Event(), Event()
    rendering, finish_render = Event(), Event()
    export_resume = themes.export_resume
    render_targets = []

    def export(resume):
        exporting.set()
        assert finish_export.wait(HANG_GUARD)
        return export_resume(resume)

    def run(command, *, cwd, timeout, file_size_limit=None):
        if command[1] == "install":
            return fake_npm(command, cwd=cwd, timeout=timeout)
        render_targets.append(cwd)
        assert json.loads(Path(command[2]).read_text())["basics"]["website"] == ""
        rendering.set()
        assert finish_render.wait(HANG_GUARD)
        Path(command[-1]).write_text("<p>complete</p>")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(themes, "export_resume", export)
    monkeypatch.setattr(theme_process, "run_process", run)
    render = themes.render_catalog_theme if catalog else themes.render_theme
    name = "even" if catalog else "jsonresume-theme-even"
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(render, SimpleNamespace(), name)
        try:
            wait_for(exporting, result.done)
            themes.install_catalog_theme("even")
            generation = theme_cache._active_generation(cache)
            assert generation != cache
            finish_export.set()
            wait_for(rendering, result.done)
            with pytest.raises(themes.JsonResumeThemeError, match="cache is busy"):
                themes.install_catalog_theme("even")
            assert theme_cache._active_generation(cache) == generation
        finally:
            finish_export.set()
            finish_render.set()
        assert result.result(timeout=HANG_GUARD).html == "<p>complete</p>"

    assert render_targets == [generation]
    themes.install_catalog_theme("even")
    assert theme_cache._active_generation(cache) != generation


@pytest.mark.parametrize(
    "failure", ["exit", "interrupt", "incomplete", "lost_existing"]
)
def test_failed_generation_keeps_working_renderer(cache, monkeypatch, failure):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    def broken(command, *, cwd, timeout):
        theme_cache.resumed_bin(cwd).write_text("broken")
        if failure == "interrupt":
            raise KeyboardInterrupt
        if failure == "incomplete":
            theme_cache.resumed_bin(cwd).unlink()
            return SimpleNamespace(returncode=0)
        if failure == "lost_existing":
            fake_npm(command, cwd=cwd, timeout=timeout)
            (cwd / "node_modules/jsonresume-theme-even/package.json").unlink()
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=1, stderr="synthetic failure", stdout="")

    monkeypatch.setattr(theme_process, "run_process", broken)
    with pytest.raises(
        KeyboardInterrupt if failure == "interrupt" else themes.JsonResumeThemeError
    ):
        themes.install_catalog_theme("flat")
    assert_renders(monkeypatch)


def test_successful_generation_is_complete_and_preserves_old_theme(cache, monkeypatch):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    prefixes = []

    def install(command, *, cwd, timeout):
        prefixes.append(cwd)
        result = fake_npm(command, cwd=cwd, timeout=timeout)
        theme_cache.resumed_bin(cwd).write_text("new complete")
        return result

    monkeypatch.setattr(theme_process, "run_process", install)
    themes.install_catalog_theme("flat")
    assert prefixes[0] != cache
    assert themes.catalog_theme_installed(themes.catalog_theme("flat"))
    assert_renders(monkeypatch, "new complete")
    monkeypatch.setattr(theme_process, "run_process", install)
    themes.install_catalog_theme("flat")
    assert not prefixes[0].exists()  # no renderer owns it outside the shared lock
    assert_renders(monkeypatch, "new complete")


@pytest.fixture
def installed_themes(cache, monkeypatch):
    """The command's npm calls after a first install of every enabled theme."""
    from django_resume.formats.json_resume import theme_process

    calls = []

    def install(command, *, cwd, timeout):
        calls.append((cwd / "node_modules").exists())
        return fake_npm(command, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(theme_process, "run_process", install)
    assert "Installed jsonresume-theme-flat@0.3.7" in run_install_command()
    calls.clear()
    return calls


def run_install_command(*args):
    out = StringIO()
    call_command("install_json_resume_catalog_themes", *args, stdout=out)
    return out.getvalue()


def test_install_command_skips_themes_that_are_already_installed(
    cache, installed_themes, monkeypatch
):
    generation = (cache / ".current").read_text()
    monkeypatch.setattr(shutil, "which", lambda name: None)  # not even npm is needed

    for keys in ((), ("flat",)):
        assert "Already installed: jsonresume-theme-flat@0.3.7" in run_install_command(
            *keys
        )

    assert installed_themes == []
    assert (cache / ".current").read_text() == generation


@pytest.mark.parametrize("outdated", ["theme", "renderer", "missing"])
def test_install_command_installs_changed_or_missing_themes(
    cache, settings, installed_themes, outdated
):
    from django_resume.formats.json_resume import theme_cache, themes

    if outdated == "theme":
        settings.DJANGO_RESUME_JSON_RESUME_THEME_CATALOG = [
            {**entry, "version": "0.3.8"} if entry["key"] == "flat" else entry
            for entry in themes.DEFAULT_THEME_CATALOG
        ]
    elif outdated == "renderer":
        settings.DJANGO_RESUME_JSON_RESUME_RESUMED_VERSION = "7.0.1"
    else:
        active = theme_cache._active_generation(cache)
        (active / "node_modules/jsonresume-theme-flat/package.json").unlink()

    assert "Installed jsonresume-theme-flat@" in run_install_command()

    assert installed_themes == [True]
    assert themes.catalog_theme_installed(themes.catalog_theme("flat"))
    assert "Already installed:" in run_install_command()


def test_forced_install_replaces_damaged_packages(cache, installed_themes):
    from django_resume.formats.json_resume import theme_cache, themes

    themes.install_theme("jsonresume-theme-extra")
    installed_themes.clear()
    active = theme_cache._active_generation(cache)
    (active / "node_modules/jsonresume-theme-flat/package.json").write_text("")
    (active / "node_modules/jsonresume-theme-extra/index.js").write_text("damaged")
    with pytest.raises(CommandError, match="Invalid JSON Resume cache manifest"):
        run_install_command()

    assert "Installed jsonresume-theme-flat@0.3.7" in run_install_command("--force")

    assert installed_themes == [False]
    packages = theme_cache._active_generation(cache) / "node_modules"
    assert (packages / "jsonresume-theme-extra/package.json").exists()
    assert not (packages / "jsonresume-theme-extra/index.js").exists()


def _crash_installer(target, barrier, reached, unsafe):
    import django

    django.setup()
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    from django.conf import settings

    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = target
    root = Path(target)
    shutil.which = lambda name: "synthetic-npm"

    def stop(phase):
        if phase == barrier:
            reached.set()
            # The parent kills this process; no Python exception cleanup runs.
            import time

            while True:
                time.sleep(0.1)

    def install(command, *, cwd, timeout):
        theme_cache.resumed_bin(cwd).write_text("partial")
        stop("creation")
        fake_npm(command, cwd=cwd, timeout=timeout)
        theme_cache.resumed_bin(cwd).write_text("new")
        (cwd / "node_modules/jsonresume-theme-even/revision").write_text("new")
        return SimpleNamespace(returncode=0)

    theme_process.run_process = install
    verify = theme_cache._verify_generation
    replace = os.replace

    def verify_at_barrier(*args):
        verify(*args)
        stop("verification")

    def replace_at_barrier(source, destination):
        stop("publication")
        replace(source, destination)
        stop("published")

    theme_cache._verify_generation = verify_at_barrier
    os.replace = replace_at_barrier
    if unsafe:
        # Counterfactual: the former implementation ran npm in the live cache.
        with theme_cache.theme_cache_lock():
            install(
                ["--save-exact", "resumed@7.0.0", "jsonresume-theme-flat@0.3.7"],
                cwd=root,
                timeout=5,
            )
    else:
        themes.install_catalog_theme("flat")


def _restart_renderer(target, result):
    import django

    django.setup()
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    from django.conf import settings

    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = target
    settings.DJANGO_RESUME_JSON_RESUME_CACHE_LOCK_TIMEOUT = HANG_GUARD
    themes.export_resume = lambda resume: SimpleNamespace(
        document={}, report=SimpleNamespace(valid=True, notes=())
    )
    themes.portable_document = lambda document: document

    def render(command, *, cwd, timeout, file_size_limit):
        assert "--output" in command, "ordinary rendering must never install"
        renderer = theme_cache.resumed_bin(cwd).read_text()
        revision = (cwd / "node_modules/jsonresume-theme-even/revision").read_text()
        assert renderer == revision, "mixed or incomplete generation"
        assert theme_cache._installed_package_version(cwd, "resumed") == "7.0.0"
        assert (
            theme_cache._installed_package_version(cwd, "jsonresume-theme-even")
            == "0.26.1"
        )
        Path(command[command.index("--output") + 1]).write_text(renderer)
        return SimpleNamespace(returncode=0)

    theme_process.run_process = render
    try:
        result.put(themes.render_catalog_theme(SimpleNamespace(), "even").html)
    except Exception as exc:
        result.put(f"refused: {exc}")


def crash_and_restart(cache, barrier, unsafe=False):
    from django_resume.formats.json_resume import theme_cache

    ctx = process_context()
    theme_cache.resumed_bin(cache).write_text("old")
    (cache / "node_modules/jsonresume-theme-even/revision").write_text("old")
    reached = ctx.Event()
    installer = ctx.Process(
        target=_crash_installer, args=(str(cache), barrier, reached, unsafe)
    )
    installer.start()
    try:
        wait_for(reached, ended(installer))
    finally:
        installer.kill()
        join(installer)
    assert installer.exitcode != 0
    result = ctx.Queue()
    renderer = ctx.Process(target=_restart_renderer, args=(str(cache), result))
    renderer.start()
    try:
        join(renderer)
        assert renderer.exitcode == 0
        return result.get(timeout=HANG_GUARD)
    finally:
        if renderer.is_alive():
            renderer.kill()
            renderer.join(5)
        result.close()
        result.join_thread()


@pytest.mark.parametrize(
    "barrier", ["creation", "verification", "publication", "published"]
)
def test_killed_install_restarts_with_one_complete_generation(cache, barrier):
    assert crash_and_restart(cache, barrier) == (
        "new" if barrier == "published" else "old"
    )


def test_crash_oracle_detects_former_in_place_mutation(cache):
    assert crash_and_restart(cache, "creation", unsafe=True).startswith("refused:")


def test_relative_cache_path_retains_published_generation(
    tmp_path, settings, monkeypatch
):
    from django_resume.formats.json_resume import theme_process, themes

    monkeypatch.chdir(tmp_path)
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = "relative-cache"
    monkeypatch.setattr(shutil, "which", lambda name: "synthetic-npm")
    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    themes.install_catalog_theme("flat")
    assert themes.catalog_theme_installed(themes.catalog_theme("even"))
    assert themes.catalog_theme_installed(themes.catalog_theme("flat"))


@pytest.mark.parametrize("oversized", ["entries", "bytes", "depth", "elapsed"])
def test_copy_envelope_refuses_before_npm_and_keeps_current(
    cache, monkeypatch, oversized
):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    from unittest.mock import Mock

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    marker = (cache / ".current").read_bytes()
    if oversized == "entries":
        monkeypatch.setattr(theme_cache, "_COPY_MAX_ENTRIES", 1, raising=False)
    elif oversized == "bytes":
        monkeypatch.setattr(theme_cache, "_COPY_MAX_BYTES", 1, raising=False)
    elif oversized == "depth":
        nested = previous / "node_modules"
        for _ in range(66):
            nested /= "deep"
            nested.mkdir()
    else:
        monkeypatch.setattr(theme_cache, "_COPY_TIMEOUT", 0.000000001, raising=False)
    npm = Mock(side_effect=fake_npm)
    monkeypatch.setattr(theme_process, "run_process", npm)
    with pytest.raises(themes.JsonResumeThemeError, match="copy budget"):
        themes.install_catalog_theme("flat")
    npm.assert_not_called()
    assert (cache / ".current").read_bytes() == marker
    assert list(cache.glob("generation-*")) == [previous]
    assert_renders(monkeypatch)


def test_copy_running_deadline_keeps_last_generation(cache, monkeypatch):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    from unittest.mock import Mock

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    original_read = os.read

    def delayed_read(fd, size):
        chunk = original_read(fd, size)
        # Metadata reads are small; force expiry during the bounded copy loop.
        if os.fstat(fd).st_ino == theme_cache.resumed_bin(previous).stat().st_ino:
            clock[0] = 1000
        return chunk

    monkeypatch.setattr(os, "read", delayed_read)
    npm = Mock(side_effect=fake_npm)
    monkeypatch.setattr(theme_process, "run_process", npm)
    with pytest.raises(themes.JsonResumeThemeError, match="copy budget"):
        themes.install_catalog_theme("flat")
    npm.assert_not_called()
    assert theme_cache._active_generation(cache) == previous
    assert list(cache.glob("generation-*")) == [previous]
    assert_renders(monkeypatch)


@pytest.mark.parametrize(
    "failure", ["generation", "root_before", "pointer", "root_after"]
)
def test_durable_publication_failure_keeps_recoverable_generations(
    cache, monkeypatch, failure
):
    import os
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    original_fsync = os.fsync
    hit = []

    def fsync(fd):
        info = os.fstat(fd)
        pointer = cache / ".current-next"
        pointer_inode = pointer.stat().st_ino if pointer.exists() else None
        current = theme_cache._active_generation(cache)
        is_root = info.st_ino == cache.stat().st_ino
        should_fail = (
            (failure == "generation" and not is_root and info.st_ino != pointer_inode)
            or (failure == "pointer" and info.st_ino == pointer_inode)
            or (failure == "root_before" and is_root and current == previous)
            or (failure == "root_after" and is_root and current != previous)
        )
        if should_fail and not hit:
            hit.append(True)
            raise OSError("synthetic sync failure")
        return original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(themes.JsonResumeThemeError) as error:
        themes.install_catalog_theme("flat")
    assert hit == [True]
    assert previous.is_dir()
    current = theme_cache._active_generation(cache)
    if failure == "root_after":
        assert "durability is uncertain" in str(error.value)
        assert current != previous
        assert len(list(cache.glob("generation-*"))) == 2
        theme_cache._verify_generation(current, {"jsonresume-theme-flat": "0.3.7"})
    else:
        assert current == previous
        assert list(cache.glob("generation-*")) == [previous]
    assert_renders(monkeypatch)


def test_publication_syncs_files_directories_pointer_before_retirement(
    cache, monkeypatch
):
    import os
    import stat
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    events = []
    original_fsync, original_replace, original_rmtree = (
        os.fsync,
        os.replace,
        shutil.rmtree,
    )

    def fsync(fd):
        info = os.fstat(fd)
        events.append(
            ("directory" if stat.S_ISDIR(info.st_mode) else "file", info.st_ino)
        )
        return original_fsync(fd)

    def replace(source, destination):
        assert ("file", source.stat().st_ino) in events
        events.append(("replace", 0))
        return original_replace(source, destination)

    def retire(path, **kwargs):
        if path == previous:
            assert events[-1] == ("directory", cache.stat().st_ino)
            assert ("replace", 0) in events
        return original_rmtree(path, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(shutil, "rmtree", retire)
    themes.install_catalog_theme("flat")
    assert not previous.exists()
    assert any(kind == "file" for kind, inode in events)


def test_copy_byte_budget_accounts_growth_after_preflight(cache, monkeypatch):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    from unittest.mock import Mock

    source = cache / "node_modules" / "growing"
    source.write_bytes(b"x")
    inode = source.stat().st_ino
    original_open = os.open
    grown = []

    def open_growing(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if os.fstat(fd).st_ino == inode and not grown:
            grown.append(True)
            source.write_bytes(b"x" * 2048)
        return fd

    monkeypatch.setattr(theme_cache, "_COPY_MAX_BYTES", 1024)
    monkeypatch.setattr(os, "open", open_growing)
    npm = Mock(side_effect=fake_npm)
    monkeypatch.setattr(theme_process, "run_process", npm)
    with pytest.raises(themes.JsonResumeThemeError, match="copy budget"):
        themes.install_catalog_theme("flat")
    assert grown == [True]
    npm.assert_not_called()
    assert theme_cache._active_generation(cache) == cache
    assert not list(cache.glob("generation-*"))


def test_unreadable_generation_directory_fails_publication_closed(cache, monkeypatch):
    import os
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    syncing = []
    original_sync, original_scandir = theme_cache._sync_generation, os.scandir

    def sync(target):
        syncing.append(True)
        return original_sync(target)

    def scandir(path="."):
        # os.walk skips directories it cannot scan unless onerror re-raises.
        named = isinstance(path, (str, os.PathLike))
        if syncing and named and Path(path).name == "jsonresume-theme-flat":
            raise PermissionError("synthetic unreadable directory")
        return original_scandir(path)

    monkeypatch.setattr(theme_cache, "_sync_generation", sync)
    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(themes.JsonResumeThemeError, match="staging/publication"):
        themes.install_catalog_theme("flat")
    monkeypatch.setattr(os, "scandir", original_scandir)
    assert syncing == [True]
    assert theme_cache._active_generation(cache) == previous
    assert list(cache.glob("generation-*")) == [previous]
    assert_renders(monkeypatch)


def test_in_place_payload_edit_during_copy_preserves_current(cache, monkeypatch):
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    from unittest.mock import Mock

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    marker = (cache / ".current").read_bytes()
    payload = previous / "node_modules/jsonresume-theme-even/payload.js"
    payload.write_bytes(b"a" * 131072)
    source_info = payload.stat()
    read = os.read
    edited = False

    def edit_after_read(fd, size):
        nonlocal edited
        chunk = read(fd, size)
        if chunk and not edited and os.fstat(fd).st_ino == source_info.st_ino:
            with payload.open("r+b") as output:
                output.write(b"b" * source_info.st_size)
            # Preserve the length and force a different mtime even on coarse clocks.
            os.utime(
                payload, ns=(source_info.st_atime_ns, source_info.st_mtime_ns - 10**9)
            )
            edited = True
        return chunk

    monkeypatch.setattr(os, "read", edit_after_read)
    npm = Mock(side_effect=fake_npm)
    monkeypatch.setattr(theme_process, "run_process", npm)

    with pytest.raises(themes.JsonResumeThemeError, match="copy source changed"):
        themes.install_catalog_theme("flat")

    assert edited
    npm.assert_not_called()
    assert (cache / ".current").read_bytes() == marker
    assert list(cache.glob("generation-*")) == [previous]
    assert_renders(monkeypatch)


def test_short_copy_write_preserves_active_theme_generation(cache, monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock
    from django_resume.formats.json_resume import theme_cache, theme_process, themes

    monkeypatch.setattr(theme_process, "run_process", fake_npm)
    themes.install_catalog_theme("even")
    previous = theme_cache._active_generation(cache)
    marker = (cache / ".current").read_bytes()
    payload = previous / "node_modules/jsonresume-theme-even/payload.js"
    payload.write_bytes(b"synthetic package payload")
    original_open = Path.open

    @contextmanager
    def short_writer(stream):
        with stream:
            yield SimpleNamespace(write=lambda chunk: stream.write(chunk[:-1]))

    def open_file(path, mode="r", *args, **kwargs):
        stream = original_open(path, mode, *args, **kwargs)
        if mode == "xb" and path.name == payload.name:
            return short_writer(stream)
        return stream

    monkeypatch.setattr(Path, "open", open_file)
    npm = Mock(side_effect=fake_npm)
    monkeypatch.setattr(theme_process, "run_process", npm)

    with pytest.raises(themes.JsonResumeThemeError, match="copy destination"):
        themes.install_catalog_theme("flat")

    npm.assert_not_called()
    assert (cache / ".current").read_bytes() == marker
    assert list(cache.glob("generation-*")) == [previous]
    assert_renders(monkeypatch)
