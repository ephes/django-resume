from __future__ import annotations

import re
from collections.abc import Callable

from django.http import HttpRequest, HttpResponse
from django.urls import URLPattern, path
from django.views.decorators.http import require_safe

from .base import ResumePage, dispatch_page


# A page path is "" (the resume root) or nonempty slug segments, each ending
# in "/". Converters, regex syntax and leading slashes are not supported.
_PAGE_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)*")

# Fixed non-page routes in ``django_resume.urls`` take precedence over page
# routes, so a page under these would never be served.
RESERVED_PAGE_PATH_PREFIXES = ("delete/", "json-resume/")


# URL names of the fixed routes in ``django_resume.urls``. Page patterns come
# after them, so a page reusing one would take over its ``reverse()``.
RESERVED_PAGE_URL_NAMES = frozenset(
    {
        "list",
        "json-resume-import",
        "delete",
        "json-resume",
        "json-resume-themes",
        "json-resume-theme-install",
        "json-resume-theme-preview",
        "json-resume-theme-use",
        "json-resume-rendered",
        "snapshot-docx",
        "snapshot-pdf",
        "snapshot-delete",
        "cv-redirect",
    }
)


class PageRegistrationError(ValueError):
    """A page declares an invalid or conflicting route."""


class PageRegistry:
    """Registry of resume page classes, mirroring the plugin registry."""

    def __init__(self) -> None:
        self.pages: dict[str, ResumePage] = {}

    def register(self, page_class: type[ResumePage]) -> None:
        self.register_page_list([page_class])

    def register_page_list(self, page_classes: list[type[ResumePage]]) -> None:
        """Validate the whole batch, then publish it at once.

        Re-registering a ``url_name`` replaces that entry. A batch with an
        invalid or reserved route, a repeated submitted ``url_name``, or a path
        collision in the proposed registry raises before any page is instantiated.
        """
        pending: dict[str, type[ResumePage]] = {}
        for page_class in page_classes:
            url_name = page_class.url_name
            page_path = page_class.path
            if not isinstance(url_name, str) or not url_name:
                raise PageRegistrationError(
                    f"Page {page_class.__name__} needs a nonempty url_name"
                )
            if url_name in RESERVED_PAGE_URL_NAMES:
                raise PageRegistrationError(
                    f"Page url_name {url_name!r} is reserved for a fixed route"
                )
            if url_name in pending:
                raise PageRegistrationError(
                    f"Duplicate page url_name {url_name!r} in batch"
                )
            if not isinstance(page_path, str) or not _PAGE_PATH.fullmatch(page_path):
                raise PageRegistrationError(
                    f"Page {url_name!r} has an unsupported path {page_path!r}"
                )
            if page_path.startswith(RESERVED_PAGE_PATH_PREFIXES):
                raise PageRegistrationError(
                    f"Page {url_name!r} path {page_path!r} is reserved"
                )
            pending[url_name] = page_class

        # The old paths of replaced pages are free in the proposed registry.
        path_owners = {
            page.path: url_name
            for url_name, page in self.pages.items()
            if url_name not in pending
        }
        for url_name, page_class in pending.items():
            page_path = page_class.path
            if page_path in path_owners:
                raise PageRegistrationError(
                    f"Page {url_name!r} path {page_path!r} is already "
                    f"served by page {path_owners[page_path]!r}"
                )
            path_owners[page_path] = url_name

        pages = dict(self.pages)
        pages.update(
            {url_name: page_class() for url_name, page_class in pending.items()}
        )
        self.pages = pages

    def unregister(self, page_class: type[ResumePage]) -> None:
        self.pages.pop(page_class.url_name, None)

    def get_page(self, url_name: str) -> ResumePage | None:
        return self.pages.get(url_name)

    def get_all_pages(self) -> list[ResumePage]:
        return list(self.pages.values())

    def get_ordered_pages(self) -> list[ResumePage]:
        """Pages sorted by ``nav_order`` for navigation.

        The sort is stable, so pages with an equal ``nav_order`` keep their
        registration order (``self.pages`` is insertion-ordered). That makes
        navigation deterministic for built-ins plus any third-party pages
        regardless of how many share the same order value."""
        return sorted(self.get_all_pages(), key=lambda page: page.nav_order)

    def get_urls(self) -> list[URLPattern]:
        def make_view(page: ResumePage) -> Callable[[HttpRequest, str], HttpResponse]:
            @require_safe
            def view(request: HttpRequest, slug: str) -> HttpResponse:
                return dispatch_page(request, slug, page)

            return view

        # Sort so the bare "<slug:slug>/" catch-all (path == "") is emitted last.
        pages = sorted(self.get_all_pages(), key=lambda p: (p.path == "", p.path))
        return [
            path(f"<slug:slug>/{page.path}", make_view(page), name=page.url_name)
            for page in pages
        ]


# Module-level singleton (shared across the application).
page_registry = PageRegistry()
