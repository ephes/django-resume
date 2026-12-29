import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, router, transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render, get_object_or_404
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_http_methods
from django.views.decorators.cache import never_cache

from .formats.json_resume.export import export_resume
from .formats.json_resume.import_preview import (
    IMPORT_PREVIEW_MAX_AGE_SECONDS,
    ImportConfirmationError,
    ImportPreviewClaims,
    check_confirmation_inputs,
    check_confirmation_plan,
    import_mode,
    input_digest,
    load_import_preview,
    sign_import_preview,
)
from .formats.json_resume.importer import (
    JsonResumeImport,
    JsonResumeImportError,
    MAX_INPUT_BYTES,
    PreparedJsonResumeImport,
    create_prepared_import,
    load_document_bytes,
    load_document_url,
    import_resume_document,
    prepare_resume_import,
)
from .formats.json_resume.themes import (
    CatalogThemeNotInstalled,
    JsonResumeThemeError,
    ThemeCatalogEntry,
    ThemeOwnershipChanged,
    ThemeSearchResult,
    UnknownThemeCatalogKey,
    catalog_theme,
    catalog_theme_install_allowed,
    catalog_theme_installed,
    dynamic_theme_install_allowed,
    execution_flag,
    install_catalog_theme,
    install_theme,
    render_catalog_theme,
    render_selected_theme,
    search_themes,
    selected_catalog_theme_key,
    selected_theme_name,
    set_selected_catalog_theme,
    set_selected_theme,
    theme_catalog,
)
from .interchange.coordinator import PathConflictError
from .forms import JsonResumeImportForm, ResumeForm
from .models import Resume, ResumeSnapshot
from .plugins.editing import forbid_anonymous_htmx
from .snapshots import (
    UnsupportedCharactersError,
    pdf_available,
    snapshot_docx,
    snapshot_filename,
    snapshot_pdf,
)


def _resume_list_context(request: HttpRequest, **extra: Any) -> dict[str, Any]:
    assert request.user.is_authenticated
    context: dict[str, Any] = {
        "request": request,
        "is_editable": True,  # needed to include edit styles in the base
        "resumes": Resume.objects.filter(owner=request.user),
        "snapshots": ResumeSnapshot.objects.filter(owner=request.user).defer("content"),
        "snapshot_pdf_available": pdf_available(),
        "form": ResumeForm(),
        "import_form": JsonResumeImportForm(),
    }
    context.update(extra)
    return context


@forbid_anonymous_htmx
@login_required
@require_http_methods(["GET", "POST"])
def resume_list(request: HttpRequest) -> HttpResponse:
    """
    The main resume list view. Only authenticated users can see it.

    You can add and delete your resumes from this view.
    """
    assert request.user.is_authenticated  # type guard just to make mypy happy
    context = _resume_list_context(request)
    if request.method == "POST":
        form = ResumeForm(request.POST)
        context["form"] = form
        if form.is_valid():
            resume = form.save(commit=False)
            resume.owner = request.user
            alias = router.db_for_write(Resume, instance=resume)
            try:
                with transaction.atomic(using=alias):
                    resume.save(using=alias)
            except IntegrityError:
                # Query after the savepoint has rolled back, on the writer database.
                if not Resume.objects.using(alias).filter(slug=resume.slug).exists():
                    raise
                form.add_error(
                    "slug", "This slug was just taken. Choose a different slug."
                )
            else:
                context["new_resume"] = resume
                # Clear the create inputs once the resume exists.
                context["form"] = ResumeForm()
        return render(
            request, "django_resume/pages/plain/resume_list_main.html", context=context
        )
    else:
        # just render the complete template on GET
        return render(
            request, "django_resume/pages/plain/resume_list.html", context=context
        )


IMPORT_ACTION_PREVIEW = "preview"
IMPORT_ACTION_CREATE = "create"
IMPORT_ACTION_URL = "import-url"


def _read_uploaded_import(uploaded_file) -> bytes:
    if uploaded_file.size > MAX_INPUT_BYTES:
        raise JsonResumeImportError(
            f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes"
        )
    try:
        data = uploaded_file.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise JsonResumeImportError("Could not read uploaded file") from exc
    if len(data) > MAX_INPUT_BYTES:
        raise JsonResumeImportError(
            f"Input exceeds maximum size of {MAX_INPUT_BYTES} bytes"
        )
    return data


def _prepare_uploaded_import(
    request: HttpRequest, form: JsonResumeImportForm, data: bytes
) -> PreparedJsonResumeImport:
    document = load_document_bytes(data, source=form.cleaned_data["file"].name)
    return prepare_resume_import(
        document,
        slug=form.cleaned_data["slug"],
        name=form.cleaned_data["name"] or None,
        owner=request.user,
        restore_django_resume_data=not form.cleaned_data["portable_only"],
    )


def _plugin_outline(plugin_data: dict) -> list[dict[str, Any]]:
    outline = []
    for plugin_name, payload in sorted(plugin_data.items()):
        items = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(items, list):
            flat = payload.get("flat")
            fields = len(flat) if isinstance(flat, dict) else 0
            item_count: int | None = len(items)
        else:
            fields = len(payload) if isinstance(payload, dict) else 0
            item_count = None
        outline.append({"name": plugin_name, "fields": fields, "items": item_count})
    return outline


def _confirmation_options(
    request: HttpRequest, form: JsonResumeImportForm
) -> dict[str, str]:
    assert request.user.is_authenticated
    return {
        "owner": str(request.user.pk),
        "slug": form.cleaned_data["slug"],
        "name": form.cleaned_data["name"] or "",
        "mode": import_mode(portable_only=form.cleaned_data["portable_only"]),
    }


def _add_validation_errors(
    form: JsonResumeImportForm, prepared: PreparedJsonResumeImport, field: str
) -> None:
    for error in prepared.report.validation_errors:
        form.add_error(field, error)


def _preview_uploaded_import(
    request: HttpRequest, form: JsonResumeImportForm, context: dict[str, Any]
) -> None:
    """Render what a file-upload import would create without writing anything."""
    uploaded_file = form.cleaned_data["file"]
    data = _read_uploaded_import(uploaded_file)
    prepared = _prepare_uploaded_import(request, form, data)
    if prepared.plan is None:
        _add_validation_errors(form, prepared, "file")
        return
    plan = prepared.plan
    if Resume.objects.filter(slug=plan.slug).exists():
        raise JsonResumeImportError(
            f"A resume with slug {plan.slug!r} already exists", field="slug"
        )
    options = _confirmation_options(request, form)
    digest = input_digest(data)
    token = sign_import_preview(
        ImportPreviewClaims(
            owner=options["owner"],
            input_digest=digest,
            slug=options["slug"],
            name=options["name"],
            mode=options["mode"],
            plan_digest=plan.digest(prepared.report),
        )
    )
    context["import_preview"] = {
        "plan": plan,
        "report": prepared.report,
        "outline": _plugin_outline(plan.plugin_data),
        "owner_name": request.user.get_username(),
        "file_name": uploaded_file.name,
        "file_size": len(data),
        "input_digest": digest,
        "portable_only": form.cleaned_data["portable_only"],
        "keeps_source_document": "source_document"
        in plan.integration_data.get("json_resume", {}),
        "confirmation": token,
        "max_age_minutes": IMPORT_PREVIEW_MAX_AGE_SECONDS // 60,
    }


def _confirm_uploaded_import(
    request: HttpRequest, form: JsonResumeImportForm
) -> JsonResumeImport | None:
    """Create a previewed file-upload import if file, options and plan still match."""
    claims = load_import_preview(request.POST.get("confirmation", ""))
    data = _read_uploaded_import(form.cleaned_data["file"])
    options = _confirmation_options(request, form)
    check_confirmation_inputs(
        claims,
        owner=options["owner"],
        data_digest=input_digest(data),
        slug=options["slug"],
        name=options["name"],
        mode=options["mode"],
    )
    prepared = _prepare_uploaded_import(request, form, data)
    if prepared.plan is None:
        _add_validation_errors(form, prepared, "file")
        return None
    check_confirmation_plan(claims, prepared.plan.digest(prepared.report))
    return create_prepared_import(prepared, owner=request.user)


def _import_from_url(
    request: HttpRequest, form: JsonResumeImportForm
) -> JsonResumeImport | None:
    """Fetch and create in one step; URL imports are not part of the preview."""
    try:
        document = load_document_url(form.cleaned_data["source_url"])
    except JsonResumeImportError as exc:
        form.add_error(exc.field or "source_url", str(exc))
        return None
    result = import_resume_document(
        document,
        owner=request.user,
        slug=form.cleaned_data["slug"],
        name=form.cleaned_data["name"] or None,
        restore_django_resume_data=not form.cleaned_data["portable_only"],
    )
    if not result.report.valid:
        for error in result.report.validation_errors:
            form.add_error("source_url", error)
        return None
    return result


@forbid_anonymous_htmx
@login_required
@require_http_methods(["POST"])
def import_json_resume(request: HttpRequest) -> HttpResponse:
    """Import a JSON Resume document as a new owned resume.

    Uploaded files are previewed first (``action=preview``) and created only
    by a later ``action=create`` request that re-uploads the same file with the
    signed preview confirmation. URL imports fetch and create in one request
    with ``action=import-url`` or with the action field omitted by legacy clients.
    """
    assert request.user.is_authenticated
    form = JsonResumeImportForm(request.POST, request.FILES)
    context = _resume_list_context(request, import_form=form)
    action = request.POST.get("action")
    status = 200
    if form.is_valid():
        result = None
        try:
            if form.cleaned_data.get("file") is None:
                if action not in {None, IMPORT_ACTION_URL}:
                    raise JsonResumeImportError(
                        "URL imports are not previewed; use Import from URL to "
                        "create the resume directly.",
                        field="source_url",
                    )
                result = _import_from_url(request, form)
            elif action == IMPORT_ACTION_PREVIEW:
                _preview_uploaded_import(request, form, context)
            elif action == IMPORT_ACTION_CREATE:
                result = _confirm_uploaded_import(request, form)
            else:
                form.add_error(
                    "file",
                    "Preview the uploaded file before creating the resume. "
                    "Import from URL only imports from a JSON Resume URL.",
                )
        except JsonResumeImportError as exc:
            form.add_error(exc.field or "file", str(exc))
            context.pop("import_preview", None)
        except ImportConfirmationError as exc:
            form.add_error(exc.field, str(exc))
            if exc.conflict:
                status = 409
        if result is not None:
            context = _resume_list_context(
                request,
                imported_resume=result.resume,
                import_report=result.report,
            )
    return render(
        request,
        "django_resume/pages/plain/resume_list_main.html",
        context=context,
        status=status,
    )


@login_required
@require_http_methods(["DELETE"])
def resume_delete(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Delete a resume.

    Only the owner of the resume can delete it.
    """
    database = router.db_for_write(Resume)
    with transaction.atomic(using=database):
        resume = get_object_or_404(
            Resume.objects.using(database).select_for_update(), slug=slug
        )
        if resume.owner_id != request.user.pk:
            return HttpResponse(status=403)
        resume.delete(using=database)
    return HttpResponse(status=200)  # 200 instead of 204 for htmx compatibility


@never_cache
@login_required
@require_http_methods(["GET"])
def export_json_resume(request: HttpRequest, slug: str) -> HttpResponse:
    """Download one owned resume as a JSON Resume document."""
    database = router.db_for_write(Resume)
    try:
        resume = Resume.objects.using(database).get(slug=slug)
    except Resume.DoesNotExist:
        return HttpResponse(status=404)
    if resume.owner_id != request.user.pk:
        return HttpResponse(status=404)
    try:
        result = export_resume(resume)
    except PathConflictError:
        return HttpResponse(
            "Adapter configuration error",
            content_type="text/plain; charset=utf-8",
            status=500,
        )
    if not result.report.valid:
        return HttpResponse(
            "\n".join(result.report.validation_errors),
            content_type="text/plain; charset=utf-8",
            status=422,
        )
    payload = json.dumps(result.document, indent=2, ensure_ascii=False) + "\n"
    response = HttpResponse(payload, content_type="application/json; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{resume.slug}.json"'
    response["Cache-Control"] = "private, no-store"
    return response


SNAPSHOT_WRITERS = {
    "docx": (
        snapshot_docx,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    "pdf": (snapshot_pdf, "application/pdf"),
}


@never_cache
@login_required
@require_http_methods(["GET"])
def download_snapshot(request: HttpRequest, pk: int, extension: str) -> HttpResponse:
    """Download one owned resume snapshot as a Word or PDF file."""
    database = router.db_for_write(ResumeSnapshot)
    snapshot = (
        ResumeSnapshot.objects.using(database)
        .filter(pk=pk, owner_id=request.user.pk)
        .first()
    )
    if snapshot is None or (extension == "pdf" and not pdf_available()):
        return HttpResponse(status=404)
    write, content_type = SNAPSHOT_WRITERS[extension]
    try:
        payload = write(snapshot)
    except UnsupportedCharactersError as exc:
        return HttpResponse(
            str(exc), content_type="text/plain; charset=utf-8", status=422
        )
    response = HttpResponse(payload, content_type=content_type)
    response["Content-Disposition"] = str(
        content_disposition_header(True, snapshot_filename(snapshot, extension))
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["DELETE"])
def delete_snapshot(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete one owned resume snapshot."""
    database = router.db_for_write(ResumeSnapshot)
    deleted, _ = (
        ResumeSnapshot.objects.using(database)
        .filter(pk=pk, owner_id=request.user.pk)
        .delete()
    )
    # 200 instead of 204 for htmx compatibility
    return HttpResponse(status=200 if deleted else 404)


def _theme_selector_response(
    request: HttpRequest,
    resume: Resume,
    *,
    query: str = "",
    results: Sequence[ThemeSearchResult] = (),
    error: str = "",
    status: int = 200,
) -> HttpResponse:
    context = {
        "resume": resume,
        "catalog": theme_catalog(),
        "query": query,
        "results": results,
        "selected_theme": selected_theme_name(resume),
        "selected_catalog_key": selected_catalog_theme_key(resume),
        "allow_dynamic_install": dynamic_theme_install_allowed(),
        "allow_catalog_install": catalog_theme_install_allowed(),
        "error": error,
        "is_editable": True,
    }
    template = "django_resume/json_resume/theme_selector.html"
    return render(request, template, context, status=status)


@never_cache
@login_required
@require_http_methods(["GET"])
def json_resume_theme_selector(request: HttpRequest, slug: str) -> HttpResponse:
    """Browse JSON Resume catalog themes for one owned resume."""
    resume = get_object_or_404(Resume, slug=slug)
    if resume.owner != request.user:
        return HttpResponse(status=404)
    query = request.GET.get("q", "")
    results = []
    error = ""
    if dynamic_theme_install_allowed():
        try:
            results = search_themes(query)
        except JsonResumeThemeError as exc:
            error = str(exc)
    return _theme_selector_response(
        request, resume, query=query, results=results, error=error
    )


@never_cache
@login_required
@require_http_methods(["POST"])
def install_json_resume_theme(request: HttpRequest, slug: str) -> HttpResponse:
    """Install a dynamic JSON Resume npm theme when explicitly enabled."""
    resume = get_object_or_404(Resume, slug=slug)
    if resume.owner != request.user:
        return HttpResponse(status=404)
    if not dynamic_theme_install_allowed():
        return HttpResponse(status=404)
    package_name = request.POST.get("package", "")
    query = request.POST.get("q", "")
    try:
        install_theme(package_name)
        set_selected_theme(resume, package_name, expected_owner_id=request.user.pk)
    except ThemeOwnershipChanged:
        return HttpResponse(status=404)
    except JsonResumeThemeError as exc:
        results = []
        try:
            results = search_themes(query)
        except JsonResumeThemeError:
            pass
        return _theme_selector_response(
            request, resume, query=query, results=results, error=str(exc), status=400
        )
    url = reverse("django_resume:json-resume-themes", kwargs={"slug": resume.slug})
    if query:
        url = f"{url}?{urlencode({'q': query})}"
    return redirect(url)


def _ensure_catalog_theme(entry: ThemeCatalogEntry) -> None:
    """Install a pinned catalog theme, or require it to be installed already.

    Installing runs ``npm install`` on the server, so owners may only trigger
    it when ``DJANGO_RESUME_JSON_RESUME_ALLOW_CATALOG_THEME_INSTALL`` is on.
    Otherwise only themes the operator has installed can be previewed or used.
    """
    if catalog_theme_install_allowed():
        install_catalog_theme(entry.key)
    elif not catalog_theme_installed(entry):
        raise CatalogThemeNotInstalled(
            f"The {entry.display_name} theme is not installed on this site, "
            "and installing catalog themes from the browser is disabled."
        )


@never_cache
@login_required
@require_http_methods(["POST"])
def preview_json_resume_catalog_theme(
    request: HttpRequest, slug: str, key: str
) -> HttpResponse:
    """Render a catalog theme without changing the selected theme."""
    resume = get_object_or_404(Resume, slug=slug)
    if resume.owner != request.user:
        return HttpResponse(status=404)
    try:
        entry = catalog_theme(key)
        _ensure_catalog_theme(entry)
        rendered = render_catalog_theme(resume, entry.key)
    except UnknownThemeCatalogKey as exc:
        raise Http404 from exc
    except CatalogThemeNotInstalled as exc:
        return HttpResponse(
            str(exc),
            content_type="text/plain; charset=utf-8",
            status=403,
        )
    except JsonResumeThemeError as exc:
        return HttpResponse(
            str(exc),
            content_type="text/plain; charset=utf-8",
            status=422,
        )
    return _theme_html_response(request, resume, rendered.html)


@never_cache
@login_required
@require_http_methods(["POST"])
def use_json_resume_catalog_theme(
    request: HttpRequest, slug: str, key: str
) -> HttpResponse:
    """Install a pinned catalog theme and persist it as selected."""
    resume = get_object_or_404(Resume, slug=slug)
    if resume.owner != request.user:
        return HttpResponse(status=404)
    try:
        entry = catalog_theme(key)
        _ensure_catalog_theme(entry)
        set_selected_catalog_theme(resume, entry.key, expected_owner_id=request.user.pk)
    except ThemeOwnershipChanged:
        return HttpResponse(status=404)
    except UnknownThemeCatalogKey as exc:
        raise Http404 from exc
    except JsonResumeThemeError as exc:
        status = 403 if isinstance(exc, CatalogThemeNotInstalled) else 400
        return _theme_selector_response(request, resume, error=str(exc), status=status)
    return redirect("django_resume:json-resume-themes", slug=resume.slug)


@never_cache
@login_required
@require_http_methods(["GET"])
def render_json_resume_theme(request: HttpRequest, slug: str) -> HttpResponse:
    """Render the selected JSON Resume theme as private HTML."""
    resume = get_object_or_404(Resume, slug=slug)
    if resume.owner != request.user:
        return HttpResponse(status=404)
    try:
        rendered = render_selected_theme(resume)
    except JsonResumeThemeError as exc:
        return HttpResponse(
            str(exc),
            content_type="text/plain; charset=utf-8",
            status=422,
        )
    return _theme_html_response(request, resume, rendered.html)


def _theme_html_response(
    request: HttpRequest, resume: Resume, html: str
) -> HttpResponse:
    """Return rendered HTML, unless the resume changed hands while it rendered."""
    if (
        not Resume.objects.using(resume._state.db)
        .filter(pk=resume.pk, owner_id=request.user.pk)
        .exists()
    ):
        return HttpResponse(status=404)
    response = HttpResponse(html, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "private, no-store"
    response["Content-Security-Policy"] = _theme_content_security_policy()
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


def _theme_content_security_policy() -> str:
    style_src = "style-src 'unsafe-inline'"
    script_src = ""
    if execution_flag("DJANGO_RESUME_JSON_RESUME_ALLOW_THEME_SCRIPTS"):
        style_src = "style-src 'unsafe-inline' https://fonts.googleapis.com"
        script_src = " script-src 'unsafe-inline';"
    return (
        "default-src 'none'; img-src 'self' data: https:; "
        f"{style_src};{script_src} font-src data: https:; "
        "base-uri 'none'; form-action 'none'"
    )
