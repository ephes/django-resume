"""Owners and visitors on a phone: everything is reachable without scrolling sideways."""

from io import BytesIO

import pytest
from playwright.sync_api import Browser, Page, expect
from pypdf import PdfReader

PASSWORD = "small-screen-pw"
LONG_NAME = "Donaudampfschifffahrtsgesellschaft mbH"
WIDER_THAN_SCREEN = (
    "document.documentElement.scrollWidth - document.documentElement.clientWidth"
)


@pytest.fixture
def phone(browser: Browser, live_server, transactional_db, django_user_model):
    from django_resume.models import Resume

    owner = django_user_model.objects.create_superuser(
        username="phone", email="phone@example.com", password=PASSWORD
    )
    entry = {
        "id": "a",
        "company_name": LONG_NAME,
        "company_url": "",
        "role": "Role",
        "description": "Text",
        "start": "2020",
        "end": "2021",
        "badges": ["Accessibility", "Machine learning", LONG_NAME],
        "position": 0,
    }
    for theme in ("plain", "headwind", "editorial"):
        Resume.objects.create(
            name=f"Application for a position at {LONG_NAME}",
            slug=theme,
            owner=owner,
            plugin_data={
                "theme": {"name": theme},
                "employed_timeline": {"flat": {"title": "Work"}, "items": [entry]},
            },
        )
    context = browser.new_context(
        viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
    )
    page = context.new_page()
    page.goto(f"{live_server.url}/admin/login/")
    page.fill("#id_username", "phone")
    page.fill("#id_password", PASSWORD)
    page.click('input[type="submit"]')
    page.wait_for_url(f"{live_server.url}/admin/")
    yield page
    context.close()


def test_overview_shows_all_links_of_a_long_name(phone: Page, live_server):
    phone.goto(f"{live_server.url}/resume/")
    row = phone.locator("#resume-plain")
    right_edge = row.locator(".resume-delete-button").bounding_box()["x"]
    for link in row.get_by_role("link").all():
        box = link.bounding_box()
        assert box["x"] + box["width"] <= right_edge
    assert phone.evaluate(WIDER_THAN_SCREEN) <= 0


@pytest.mark.parametrize("theme", ["plain", "headwind", "editorial"])
def test_cv_and_its_forms_fit_the_screen(phone: Page, live_server, theme):
    url = f"{live_server.url}/resume/{theme}/cv/"
    phone.goto(url)
    expect(phone.get_by_role("heading", name=LONG_NAME)).to_be_visible()
    assert phone.evaluate(WIDER_THAN_SCREEN) <= 0

    for editor in ("flat/", "item/a"):
        phone.goto(f"{url}?edit=true")
        control = phone.locator(f"[hx-get*='employed_timeline/edit/{editor}']")
        # Controls shown on hover only would be invisible without a mouse.
        assert (
            control.evaluate(
                "e => getComputedStyle(e.closest('.opacity-0') || e).opacity"
            )
            == "1"
        )
        control.click()
        expect(phone.locator("form[hx-post]")).to_have_count(1)
        assert phone.evaluate(WIDER_THAN_SCREEN) <= 0


def test_edit_mode_switch_matches_the_page_after_going_back(phone: Page, live_server):
    url = f"{live_server.url}/resume/plain/cv/"
    phone.goto(url)
    phone.locator("#edit-mode").click()
    phone.wait_for_url(f"{url}?edit=true")
    expect(phone.locator("#edit-mode")).to_be_checked()
    phone.go_back()
    phone.wait_for_url(url)
    expect(phone.locator("#edit-mode")).not_to_be_checked()


# What the Tailwind script of the headwind theme adds to the page, without network.
TAILWIND_RESET = """
new MutationObserver((_, observer) => {
  if (!document.body) return;
  const style = document.createElement("style");
  style.textContent = "ol,ul{list-style:none;margin:0;padding:0}a{text-decoration:inherit}";
  document.head.prepend(style);
  observer.disconnect();
}).observe(document, {childList: true, subtree: true});
window.tailwind = {};
"""


def test_lists_and_links_in_headwind_text_stay_visible(phone: Page, live_server):
    from django_resume.models import Resume

    resume = Resume.objects.get(slug="headwind")
    entry = resume.plugin_data["employed_timeline"]["items"][0]
    entry["description"] = "- One\n- Two\n\n[Site](https://example.com/)"
    resume.save()
    phone.route(
        "https://cdn.tailwindcss.com/**",
        lambda route: route.fulfill(
            content_type="text/javascript", body=TAILWIND_RESET
        ),
    )
    phone.goto(f"{live_server.url}/resume/headwind/cv/")
    expect(phone.locator(".prose li", has_text="Two")).to_have_css(
        "list-style-type", "disc"
    )
    expect(phone.locator(".prose").get_by_role("link", name="Site")).to_have_css(
        "text-decoration-line", "underline"
    )


def test_long_editorial_cover_letter_starts_on_the_first_printed_page(
    phone: Page, live_server, browser_name
):
    if browser_name != "chromium":
        pytest.skip("Only Chromium prints to PDF")
    from django_resume.models import Resume

    resume = Resume.objects.get(slug="editorial")
    paragraph = "A sentence of the cover letter that fills the page. " * 8
    resume.plugin_data["cover"] = {
        "flat": {"title": "Cover", "salutation": "Dear reader,"},
        "items": [
            {"id": f"c{i}", "title": "", "text": paragraph, "position": i}
            for i in range(12)
        ],
    }
    resume.save()
    phone.goto(f"{live_server.url}/resume/editorial/")
    pages = PdfReader(BytesIO(phone.pdf(prefer_css_page_size=True))).pages
    assert len(pages) > 1
    assert "Dear reader" in pages[0].extract_text()


def test_printed_headings_stay_with_their_section(phone: Page, live_server):
    phone.goto(f"{live_server.url}/resume/plain/cv/")
    phone.emulate_media(media="print")
    expect(phone.get_by_role("heading", name="Work")).to_have_css(
        "break-after", "avoid"
    )
