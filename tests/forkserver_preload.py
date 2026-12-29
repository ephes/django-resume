"""Imported once by the helper process that ``process_context`` starts."""

import os

os.environ["DJANGO_SETTINGS_MODULE"] = "tests.settings"

import django  # noqa: E402

django.setup()

# What the children of the tests import. No test state is created here.
import django.core.management  # noqa: E402, F401
import pytest  # noqa: E402, F401

from django_resume.formats.json_resume import themes  # noqa: E402, F401
from django_resume.management.commands import (  # noqa: E402, F401
    create_plugin_from_stdin,
    recover_plugin,
    remove_plugin_by_name,
)
