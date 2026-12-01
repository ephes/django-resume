import json
import os
import stat
from contextlib import suppress
from pathlib import Path
from secrets import token_hex

from django.core.management.base import BaseCommand, CommandError

from ...formats.json_resume.export import export_resume
from ...interchange.coordinator import PathConflictError
from ...interchange.report import ExportReport
from ...models import Resume


_SUPPORTS_DIRECTORY_FD = {os.open, os.rename, os.stat, os.unlink} <= os.supports_dir_fd


class Command(BaseCommand):
    help = "Export a resume to a JSON Resume v1.0.0 document."

    def add_arguments(self, parser):
        parser.add_argument("slug", type=str, help="Slug of the resume to export")
        parser.add_argument(
            "--output",
            type=str,
            default=None,
            help="Write JSON to this file instead of stdout",
        )

    def handle(self, *args, **options):
        slug = options["slug"]
        try:
            resume = Resume.objects.get(slug=slug)
        except Resume.DoesNotExist:
            raise CommandError(f"No resume found with slug {slug!r}")

        try:
            result = export_resume(resume)
        except PathConflictError as exc:
            raise CommandError(f"Adapter configuration error: {exc}")

        report = result.report
        output = options["output"]
        if output and report.valid:
            payload = json.dumps(result.document, indent=2, ensure_ascii=False)
            self._publish_file(output, payload)

        # Diagnostics must not replace the export outcome.
        # A CLI started with fd 2 closed has sys.stderr set to None.
        stderr_missing = getattr(self.stderr, "_out", self.stderr) is None
        if not stderr_missing:
            with suppress(OSError, ValueError):
                self._write_report(report)
                if output and report.valid:
                    self.stderr.write(self.style.SUCCESS(f"Wrote {output}"))

        if not report.valid:
            raise CommandError(
                "Export failed JSON Resume schema validation; no output written."
            )
        if not output:
            self.stdout.write(json.dumps(result.document, indent=2, ensure_ascii=False))

    def _write_report(self, report: ExportReport) -> None:
        self.stderr.write(
            f"Mapped plugins: {', '.join(report.mapped_plugins) or '(none)'}"
        )
        omitted = (
            ", ".join(
                f"{name} ({reason})" for name, reason in report.omitted_plugins.items()
            )
            or "(none)"
        )
        self.stderr.write(f"Omitted plugins: {omitted}")
        for note in report.notes:
            self.stderr.write(f"note: {note}")

        if not report.valid:
            for error in report.validation_errors:
                self.stderr.write(f"validation error: {error}")

    @staticmethod
    def _publish_file(output: str, payload: str) -> None:
        destination = Path(output).resolve()
        directory_fd = None
        if _SUPPORTS_DIRECTORY_FD:
            try:
                directory_fd = os.open(
                    destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                )
            except OSError as exc:
                raise CommandError(
                    f"Could not stage JSON Resume export for {output!r}: {exc}"
                ) from exc

        try:
            Command._stage_and_replace(output, destination, payload, directory_fd)
            try:
                if directory_fd is None:
                    raise OSError("directory descriptors are unavailable")
                os.fsync(directory_fd)
            except OSError as exc:
                raise CommandError(
                    f"Export is visible at {output!r}, but publication durability "
                    "is uncertain; inspect the file before retrying."
                ) from exc
        finally:
            if directory_fd is not None:
                # This read-only descriptor has no writes to flush on close.
                with suppress(OSError):
                    os.close(directory_fd)

    @staticmethod
    def _stage_and_replace(
        output: str, destination: Path, payload: str, directory_fd: int | None
    ) -> None:
        # Relative operations keep staging, replacement and cleanup in the
        # directory that will be synced, even if its pathname changes.
        target = destination if directory_fd is None else Path(destination.name)
        with suppress(FileNotFoundError):
            if not stat.S_ISREG(os.stat(target, dir_fd=directory_fd).st_mode):
                raise CommandError("--output must name a regular file.")

        stage = target.with_name(f".resume-export-{token_hex(16)}.tmp")
        temporary = None

        def open_stage(path: str, flags: int) -> int:
            nonlocal temporary
            fd = os.open(path, flags, 0o600, dir_fd=directory_fd)
            temporary = path
            return fd

        try:
            try:
                with open(stage, "x", encoding="utf-8", opener=open_stage) as handle:
                    document = payload + "\n"
                    if handle.write(document) != len(document):
                        raise OSError("short write")
                    handle.flush()
                    os.fsync(handle.fileno())
            except (OSError, UnicodeError) as stage_error:
                raise CommandError(
                    f"Could not stage JSON Resume export for {output!r}: {stage_error}"
                ) from stage_error
            os.replace(stage, target, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        except BaseException as exc:
            if temporary is not None:
                try:
                    with suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=directory_fd)
                except OSError as cleanup_error:
                    if isinstance(exc, (CommandError, OSError)):
                        stage_path = destination.parent / temporary
                        raise CommandError(
                            f"{exc}\nCould not remove staging file at "
                            f"{str(stage_path)!r}: {cleanup_error}"
                        ) from exc
                    raise exc from cleanup_error
            raise
