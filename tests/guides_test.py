"""Follow the guides: what they tell readers to do has to work."""

from copy import deepcopy
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import textwrap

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


def code_blocks(name):
    pattern = r"^( *)\.\. code-block:: \S+\n\n((?:\1    *\S.*\n|\s*\n)+)"
    for match in re.finditer(pattern, guide(name), re.M):
        yield textwrap.dedent(match[2]).strip() + "\n"


@pytest.mark.parametrize("plugins_app_first", [True, False])
def test_new_project_built_from_the_guides(tmp_path, plugins_app_first):
    """Copy the code of the installation guide and both tutorials, add nothing."""
    installation = list(code_blocks("installation.txt"))
    settings = next(b for b in installation if b.startswith("MEDIA_URL"))
    urls = next(b for b in installation if "urlpatterns" in b)
    modules = {}
    for tutorial, module in (
        ("creating_simple_plugins.txt", "motto"),
        ("creating_list_plugins.txt", "certifications"),
    ):
        for block in code_blocks(tutorial):
            first = block.split("\n")[0]
            if template := re.match(r"(?:<!--|\{#) (templates/\S+)", first):
                path = tmp_path / template[1]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(block)
            elif f"plugins/{module}.py" in first or block.startswith("class "):
                modules[module] = modules.get(module, "") + block + "\n\n"
            elif first == "# plugins/apps.py":
                modules[f"{module}_apps"] = block
            elif first == "# settings.py" and "TEMPLATES" in block:
                settings += block
    # The second tutorial adds its lines to the files of the first one.
    registration = modules.pop("certifications_apps").split("plugin_registry\n")[1]
    modules["apps"] = modules.pop("motto_apps") + registration
    page = tmp_path / "templates" / CV_TEMPLATE
    page.write_text(
        page.read_text().replace(
            "{% endblock", "{% include motto.templates.main %}{% endblock"
        )
    )
    for name, code in {"__init__": "", **modules}.items():
        path = tmp_path / "plugins" / f"{name}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(code)

    apps = ["django_resume", "plugins"]
    if plugins_app_first:
        apps.reverse()
    (tmp_path / "project_urls.py").write_text(urls)
    (tmp_path / "project_settings.py").write_text(
        "from pathlib import Path\nfrom tests.settings import *\n"
        "BASE_DIR = Path(__file__).parent\nDEBUG = True\n"
        "ROOT_URLCONF = 'project_urls'\n"
        "OPTIONS = TEMPLATES[0]['OPTIONS']\n"
        "DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', "
        "'NAME': ':memory:'}}\n"
        f"INSTALLED_APPS = INSTALLED_APPS[:-1] + {apps}\n{settings}"
        "TEMPLATES[0].update(APP_DIRS=True, OPTIONS=OPTIONS)\n"
    )
    check = """
import re, django
django.setup()
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.test import Client
call_command("migrate", verbosity=0)
client = Client(headers={"host": "localhost"})
assert client.get("/resume/").url == "/admin/login/?next=/resume/"
client.force_login(get_user_model().objects.create_superuser("user"))
client.post("/resume/", {"name": "Jane Doe", "slug": "jane"})
assert client.get("/resume/jane/").status_code == 200
for query in ("", "?edit=true"):
    response = client.get(f"/resume/jane/cv/{query}")
    assert response.status_code == 200
    titles = re.findall(r"<h2>\\s*(.*?)\\s*</h2>", response.content.decode())
    assert titles[-2:] == ["Certifications", "My Motto"], titles
    assert titles.count("Timeline") == 2 and "" not in titles, titles
image = default_storage.url(default_storage.save("uploads/a.png", ContentFile(b"x")))
assert b"".join(client.get(image)) == b"x"
"""
    path = os.pathsep.join([str(tmp_path), str(ROOT), str(ROOT / "src")])
    result = subprocess.run(
        [sys.executable, "-c", check],
        cwd=tmp_path,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "project_settings",
            "PYTHONPATH": path,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "media/uploads/a.png").exists()


def test_documented_imports_exist():
    missing = []
    for path in sorted((ROOT / "docs").rglob("*.txt")):
        statements = re.findall(
            r"^ +from (django_resume[\w.]*) import (\([^)]*\)|.*)",
            path.read_text(),
            re.M,
        )
        for module, names in statements:
            for name in re.findall(r"\w+", re.sub(r" as \w+", "", names)):
                try:
                    exec(f"from {module} import {name}", {})
                except ImportError:
                    missing.append((path.name, module, name))
    assert not missing
