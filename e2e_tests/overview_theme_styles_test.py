"""Pages opened from the overview load the stylesheets of their own theme."""

import pytest
from playwright.sync_api import Page

PASSWORD = "overview-styles-pw"
STYLESHEETS = (
    "[...document.styleSheets].map(sheet => sheet.href)"
    ".filter(href => href && href.includes('/django_resume/')).sort()"
)


@pytest.mark.parametrize("theme", ["editorial", "headwind"])
@pytest.mark.parametrize("link", ["Cover", "CV"])
def test_link_from_overview_loads_theme_styles(
    page: Page, live_server, transactional_db, django_user_model, theme, link
):
    from django_resume.models import Resume

    owner = django_user_model.objects.create_superuser(
        username="overview", email="overview@example.com", password=PASSWORD
    )
    Resume.objects.create(
        name="Synthetic",
        slug="synthetic",
        owner=owner,
        plugin_data={"theme": {"name": theme}},
    )
    page.goto(f"{live_server.url}/admin/login/")
    page.fill("#id_username", "overview")
    page.fill("#id_password", PASSWORD)
    page.click('input[type="submit"]')
    page.wait_for_url(f"{live_server.url}/admin/")
    page.goto(f"{live_server.url}/resume/")

    # The list itself uses the plain stylesheet.
    assert any("/css/styles.css" in href for href in page.evaluate(STYLESHEETS))
    page.locator("#resume-synthetic").get_by_role("link", name=link, exact=True).click()
    page.wait_for_url(f"{live_server.url}/resume/synthetic/**")
    page.wait_for_load_state("load")
    opened = page.evaluate(STYLESHEETS)

    page.reload()
    assert opened == page.evaluate(STYLESHEETS)
    assert not any("/css/styles.css" in href for href in opened)
