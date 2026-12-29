"""Follow the guides: what they tell readers to do has to work."""

from copy import deepcopy
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

from django_resume.plugins import SimplePlugin, plugin_registry

ROOT = Path(__file__).resolve().parents[1]
CV_TEMPLATE = "django_resume/pages/plain/resume_cv.html"


def guide(name):
    return (ROOT / "docs/guide" / name).read_text()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("tutorial", "plugin_name"),
    [
        ("creating_simple_plugins.txt", "motto"),
        ("creating_list_plugins.txt", "certifications"),
    ],
)
def test_tutorial_template_adds_the_plugin_to_the_cv(
    tutorial, plugin_name, client, resume, settings, tmp_path
):
    match = re.search(
        r"^   \{# templates/(\S+) #\}\n((?:   .*\n|\n)+)", guide(tutorial), re.M
    )
    assert match and match[1] == CV_TEMPLATE
    page = tmp_path / CV_TEMPLATE
    page.parent.mkdir(parents=True)
    page.write_text(re.sub("^   ", "", match[0], flags=re.M))
    content = tmp_path / f"django_resume/plugins/{plugin_name}/plain/content.html"
    content.parent.mkdir(parents=True)
    content.write_text("custom section")
    templates = deepcopy(settings.TEMPLATES)
    templates[0]["DIRS"] = [tmp_path]
    settings.TEMPLATES = templates

    plugin = type("TutorialPlugin", (SimplePlugin,), {"name": plugin_name})
    resume.plugin_data = {
        "token": {"flat": {"token_required": False}},
        "about": {"title": "About me", "text": "built-in section"},
    }
    resume.owner.save()
    resume.save()
    plugin_registry.register(plugin)
    try:
        html = client.get(f"/resume/{resume.slug}/cv/").content.decode()
    finally:
        plugin_registry.unregister(plugin)
    assert 0 < html.index("built-in section") < html.index("custom section")


def test_example_project_starts_as_described(tmp_path):
    example = tmp_path / "example"
    shutil.copytree(ROOT / "example", example)
    text = guide("example_project.txt")
    commands = re.findall(r"^    \$ uv run python (manage\.py .*)$", text, re.M)
    assert commands[-1] == "manage.py runserver"
    recipe = (ROOT / "justfile").read_text().split("\nserve-example:\n")[1]
    assert re.findall(r"uv run python (.*)", recipe.split("\n\n")[0]) == commands

    links = re.findall(r"<http://localhost:8000(/resume/.*?)>", text)
    assert "/resume/" in links
    check = (
        "from django.contrib.auth import get_user_model\n"
        "from django.test import Client\n"
        "client = Client(headers={'host': 'localhost'})\n"
        "client.force_login(get_user_model().objects.get(username='user'))\n"
        f"assert [client.get(u).status_code for u in {links}] == {[200] * len(links)}\n"
    )
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "example.settings"}
    for arguments in [*map(shlex.split, commands[:-1]), ["manage.py", "shell"]]:
        result = subprocess.run(
            [sys.executable, *arguments],
            cwd=example,
            env=env,
            input=check if arguments[-1] == "shell" else None,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
