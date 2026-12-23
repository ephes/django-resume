"""Names that host projects and plugins may import keep their import paths.

The implementations behind these modules may move; these paths may not.
"""

from importlib import import_module

import pytest

PUBLIC_NAMES = {
    "django_resume.plugins.base": """
        ContextDict DELETE_REVISION_FIELD EDIT_REVISION_FIELD EditorTextField
        FormClasses ImageFormMixin ListAdmin ListData ListInline ListItemFormMixin ListPlugin
        ListThemedTemplates LockedResumeMutationMixin Plugin SimpleAdmin
        SimpleData SimpleInline SimpleJsonForm SimplePlugin SimpleTemplateName
        SimpleThemedTemplates StrictObjectJSONField ThemedTemplates
        ThemedTemplatesT URLPatterns edit_revision_claims get_current_theme
        item_delete_is_current prepare_editor_text require_delete_methods
        resolve_fragment_templates set_edit_revision signed_item_delete_url
        valid_edit_form
    """,
    "django_resume.formats.json_resume.importer": """
        BUILTIN_LIST_PLUGINS FORMAT_ID JsonResumeImport JsonResumeImportError
        JsonResumeImportPlan MAX_INPUT_BYTES MAX_INTEGER_DIGITS
        MAX_NESTING_DEPTH MAX_URL_REDIRECTS PreparedJsonResumeImport URL_FETCH_TIMEOUT_SECONDS
        URL_FETCH_TOTAL_SECONDS create_prepared_import get_owner
        import_resume_document import_resume_file load_document
        load_document_bytes load_document_url prepare_resume_import
    """,
    "django_resume.formats.json_resume.themes": """
        CatalogThemeNotInstalled DEFAULT_THEME_CATALOG JsonResumeThemeError
        NPM_SEARCH_URL RESUMED_VERSION RenderedTheme THEME_CATALOG_KEY_RE
        THEME_EXACT_VERSION_RE THEME_PACKAGE_RE THEME_SEARCH_SIZE
        ThemeCatalogEntry ThemeOwnershipChanged ThemePublicationUncertain
        ThemeSearchResult UnknownThemeCatalogKey cache_dir catalog_theme
        catalog_theme_install_allowed catalog_theme_installed
        catalog_themes_installed
        dynamic_theme_install_allowed execution_flag install_catalog_theme
        install_catalog_themes install_theme is_theme_package_name
        render_catalog_theme render_selected_theme render_theme
        requested_catalog_themes resumed_version
        search_themes selected_catalog_theme_key selected_theme_name
        set_selected_catalog_theme set_selected_theme theme_catalog
    """,
}


@pytest.mark.parametrize("module_name", PUBLIC_NAMES)
def test_public_names_keep_their_import_path(module_name):
    module = import_module(module_name)
    missing = [
        name for name in PUBLIC_NAMES[module_name].split() if not hasattr(module, name)
    ]
    assert missing == []
