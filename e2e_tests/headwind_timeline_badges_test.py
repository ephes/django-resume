"""Owners edit the badges of timeline entries in the headwind theme."""

from playwright.sync_api import Page, expect

from django_resume.models import Resume
from e2e_tests.htmx import wait_for_htmx


def test_new_timeline_entry_badges_can_be_edited(
    logged_in_page: Page, test_user, base_url
):
    page = logged_in_page
    resume = Resume.objects.create(
        name="Synthetic",
        slug="synthetic",
        owner=test_user,
        plugin_data={
            "theme": {"name": "headwind"},
            "token": {"flat": {"token_required": False}},
        },
    )
    page.goto(f"{base_url}/resume/synthetic/cv/?edit=true")
    page.click("#add-employed_timeline-icon")
    form = page.locator("#employed_timeline editable-form")
    editor = form.locator("badge-editor")
    expect(editor.locator(".project-badge-name")).to_have_text("Some Badge")
    wait_for_htmx(page)
    editor.locator(".badge-delete-button").click()
    editor.get_by_placeholder("Add badge").fill("Synthetic badge")
    editor.get_by_role("button", name="Add", exact=True).click()
    form.get_by_role("button", name="Save Entry").click()
    expect(form).to_have_count(0)

    resume.refresh_from_db()
    (item,) = resume.plugin_data["employed_timeline"]["items"]
    assert item["badges"] == ["Synthetic badge"]

    page.goto(f"{base_url}/resume/synthetic/cv/")
    timeline = page.locator("#employed_timeline")
    expect(timeline.get_by_text("Synthetic badge")).to_be_visible()
    expect(page.locator("#identity")).to_have_count(0)
