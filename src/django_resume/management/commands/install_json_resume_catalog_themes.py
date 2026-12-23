from django.core.management.base import BaseCommand, CommandError

from ...formats.json_resume.themes import (
    JsonResumeThemeError,
    cache_dir,
    catalog_themes_installed,
    install_catalog_themes,
    requested_catalog_themes,
)


class Command(BaseCommand):
    help = (
        "Install pinned JSON Resume catalog themes and the pinned resumed renderer "
        "into the local theme cache (npm lifecycle scripts are not run). Does "
        "nothing if all of them are already there in the pinned versions."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "keys",
            nargs="*",
            help="Catalog keys to install (default: every enabled catalog theme)",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help=(
                "Fetch every package of the theme cache again, for example to "
                "replace damaged files"
            ),
        )

    def handle(self, *args, **options):
        keys = options["keys"] or None
        try:
            entries = requested_catalog_themes(keys)
            if not options["force"] and catalog_themes_installed(entries):
                action = "Already installed:"
            else:
                install_catalog_themes(keys, rebuild=options["force"])
                action = "Installed"
        except JsonResumeThemeError as exc:
            raise CommandError(str(exc)) from exc
        for entry in entries:
            self.stdout.write(f"{action} {entry.package}@{entry.version}")
        self.stdout.write(f"Theme cache: {cache_dir()}")
