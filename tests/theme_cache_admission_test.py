"""Damaged/restored caches never acquire renderer or installer authority."""

import subprocess
import sys
import json
import os
import tracemalloc
from types import SimpleNamespace

import pytest

from django_resume.formats.json_resume import theme_cache, theme_process, themes
from . import theme_generation_test
from .process_helpers import HANG_GUARD
from .theme_generation_test import seed

cache = theme_generation_test.cache


@pytest.mark.parametrize(
    "kind",
    ["generation-link", "marker-link", "marker-fifo", "marker-large", "root-link"],
)
def test_cache_refuses_redirected_generation(cache, tmp_path, monkeypatch, kind):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    seed(outside)
    generation = cache / "generation-valid"
    marker = cache / ".current"
    if kind == "generation-link":
        generation.symlink_to(outside, target_is_directory=True)
        marker.write_text(generation.name)
    elif kind == "marker-link":
        (outside / "pointer").write_text("generation-valid")
        marker.symlink_to(outside / "pointer")
    elif kind == "marker-fifo":
        os.mkfifo(marker)
    elif kind == "marker-large":
        marker.write_text("generation-" + "a" * 4096)
    else:
        moved = cache.with_name(cache.name + "-moved")
        cache.rename(moved)
        cache.symlink_to(outside, target_is_directory=True)
    calls = []
    monkeypatch.setattr(
        theme_process, "run_process", lambda *a, **kw: calls.append(True)
    )
    with pytest.raises(themes.JsonResumeThemeError):
        themes.render_catalog_theme(SimpleNamespace(), "even")
    assert calls == []


def test_generation_replacement_before_install_is_refused(cache, monkeypatch):
    seed(cache / "generation-valid")
    (cache / ".current").write_text("generation-valid")
    original = theme_cache._generation_requirements
    calls = []

    def replace(target, **kwargs):
        required = original(target, **kwargs)
        target.rename(cache / "generation-retired")
        seed(target)
        return required

    monkeypatch.setattr(theme_cache, "_generation_requirements", replace)
    monkeypatch.setattr(
        theme_process, "run_process", lambda *a, **kw: calls.append(True)
    )
    with pytest.raises(themes.JsonResumeThemeError, match="changed"):
        themes.install_catalog_theme("flat")
    assert calls == []


@pytest.mark.parametrize("location", ["root", "package"])
@pytest.mark.parametrize(
    "damage", ["large", "fifo", "duplicate", "deep", "scalar", "encoding"]
)
def test_corrupt_manifest_refuses_install_preserves_current(
    cache, monkeypatch, location, damage
):
    manifest = cache / (
        "package.json" if location == "root" else "node_modules/resumed/package.json"
    )
    manifest.unlink()
    if damage == "fifo":
        os.mkfifo(manifest)
    else:
        content = {
            "large": b" " * (1024 * 1024 + 1),
            "duplicate": b'{"version":"7.0.0","version":"8.0.0","dependencies":{},"dependencies":{}}',
            "deep": b'{"extension":' + b"[" * 65 + b"0" + b"]" * 65 + b"}",
            "scalar": b"[]",
            "encoding": b"\xff",
        }[damage]
        manifest.write_bytes(content)
    calls = []
    monkeypatch.setattr(
        theme_process, "run_process", lambda *a, **kw: calls.append(True)
    )
    with pytest.raises(themes.JsonResumeThemeError):
        themes.install_catalog_theme("flat")
    assert calls == []
    assert not (cache / ".current").exists()
    assert theme_cache.resumed_bin(cache).read_text() == "complete"


def test_metadata_reader_bounds_growth(cache, monkeypatch):
    original_read = os.read
    sizes = []

    def growing(fd, size):
        sizes.append(size)
        return b" " * size

    monkeypatch.setattr(os, "read", growing)
    with pytest.raises(themes.JsonResumeThemeError):
        theme_cache._generation_requirements(cache)
    assert sum(sizes) <= 1024 * 1024 + 1
    monkeypatch.setattr(os, "read", original_read)


def test_manifest_depth_check_memory_is_bounded_by_nesting(tmp_path, monkeypatch):
    manifest = tmp_path / "package.json"
    document = {"extension": [{} for _ in range(50_000)]}
    manifest.write_text(json.dumps(document), encoding="utf-8")
    loads = json.loads
    was_tracing = tracemalloc.is_tracing()
    baseline = 0

    def decode(*args, **kwargs):
        nonlocal baseline
        decoded = loads(*args, **kwargs)
        # Measure the depth check after the parser has allocated the document.
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        return decoded

    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", decode)
        if not was_tracing:
            tracemalloc.start()
        try:
            admitted = theme_cache._read_manifest(manifest)
            extra_bytes = tracemalloc.get_traced_memory()[1] - baseline
        finally:
            if not was_tracing:
                tracemalloc.stop()

    assert admitted == document
    assert extra_bytes <= 64 * 1024


@pytest.mark.parametrize("depth", [64, 65])
def test_manifest_container_depth_limit(tmp_path, depth):
    manifest = tmp_path / "package.json"
    value = {}
    for _ in range(depth - 2):
        value = [value]
    document = {"extension": value}
    manifest.write_text(json.dumps(document), encoding="utf-8")

    if depth == 64:
        assert theme_cache._read_manifest(manifest) == document
    else:
        with pytest.raises(themes.JsonResumeThemeError, match="Invalid .* manifest"):
            theme_cache._read_manifest(manifest)


def test_process_keeps_opened_working_directory(tmp_path, monkeypatch):

    working = tmp_path / "working"
    working.mkdir()
    (working / "sentinel").write_text("trusted")
    popen = subprocess.Popen

    def replace_before_launch(*args, **kwargs):
        working.rename(tmp_path / "retired")
        working.mkdir()
        (working / "sentinel").write_text("replacement")
        return popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", replace_before_launch)
    result = theme_process.run_process(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; print(Path('sentinel').read_text())",
        ],
        cwd=working,
        timeout=HANG_GUARD,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "trusted"


def test_generation_replacement_after_pin_check_refuses_renderer(cache, monkeypatch):
    seed(cache / "generation-valid")
    (cache / ".current").write_text("generation-valid")
    original = theme_cache.generation_has_catalog_theme
    calls = []

    def replace(target, entry):
        installed = original(target, entry)
        target.rename(cache / "generation-retired")
        seed(target)
        return installed

    monkeypatch.setattr(theme_cache, "generation_has_catalog_theme", replace)
    monkeypatch.setattr(
        theme_process, "run_process", lambda *a, **kw: calls.append(True)
    )
    with pytest.raises(themes.JsonResumeThemeError, match="changed"):
        themes.render_catalog_theme(SimpleNamespace(), "even")
    assert calls == []


def test_symlinked_cache_ancestor_is_refused(tmp_path, settings):
    actual = tmp_path / "actual"
    actual.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    settings.DJANGO_RESUME_JSON_RESUME_THEME_DIR = alias / "cache"
    with pytest.raises(themes.JsonResumeThemeError):
        themes.catalog_theme_installed(themes.catalog_theme("even"))
    assert not (actual / "cache").exists()
