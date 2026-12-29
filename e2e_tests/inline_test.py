import pytest

from playwright.sync_api import Page, expect

from e2e_tests.htmx import wait_for_htmx


def test_resume_list_page(logged_in_page: Page, resume_list_url: str):
    # Given I am logged in on the admin index page
    page = logged_in_page

    # When I go to the resume list page
    page.goto(resume_list_url)

    # Then the title should be "My Resumes"
    assert page.locator("h1:has-text('My Resumes')").count() > 0


def remove_uploads() -> None:
    """Remove the files uploaded by a test (MEDIA_ROOT of e2e_tests.settings)."""
    import shutil

    from django.conf import settings

    shutil.rmtree(settings.MEDIA_ROOT, ignore_errors=True)


def test_create_resume_via_list_page(logged_in_page: Page, resume_list_url: str):
    # Given I am logged in on the admin index page
    page = logged_in_page
    page.goto(resume_list_url)

    # When I fill out the form and click the "Create Resume" button
    page.fill('input[name="name"]', "John Doe")
    page.fill('input[name="slug"]', "john-doe")

    page.click('button[type="submit"]')

    # Then the resume should be created
    page.wait_for_selector("#resume-john-doe", state="visible")
    resume_item = page.locator("#resume-john-doe")

    # Check for the existence of the "Cover" link
    cover_link = resume_item.locator("a.underlined[href='/resume/john-doe/']")
    assert cover_link.is_visible(), "Cover link not found"

    # Check for the existence of the "CV" link
    cv_link = resume_item.locator("a.underlined[href='/resume/john-doe/cv/']")
    assert cv_link.is_visible(), "CV link not found"


def create_resume(page: Page, name: str, slug: str) -> None:
    """Create a resume with the given name and slug."""
    page.fill('input[name="name"]', name)
    page.fill('input[name="slug"]', slug)
    page.click('button[type="submit"]')


@pytest.fixture
def page_with_resume(logged_in_page: Page, resume_list_url: str) -> Page:
    page = logged_in_page
    page.goto(resume_list_url)
    create_resume(page, "John Doe", "john-doe")
    yield page
    # transactional_db (via logged_in_page) removes the resume after the test
    remove_uploads()


def test_create_resume_cover_letter_inline(
    page_with_resume: Page, admin_index_url: str, base_url: str
):
    # Given a resume exists and I am on the resume detail page
    page = page_with_resume

    # When I click on the "Edit Cover Letter" link
    page.click("a.underlined[href='/resume/john-doe/']")

    # And I click on the "Edit Mode" checkbox
    checkbox = page.locator("#edit-mode")
    checkbox.click()

    # And I click on the flat form "Edit" button
    edit_button = page.locator(".edit-icon-h1")
    edit_button.click()
    wait_for_htmx(page)

    # And I fill out the inline form
    page.locator('[contenteditable="true"][data-field="title"]').fill("New Cover Title")
    page.locator('svg.avatar.editable-avatar[data-field="avatar_img"]').click()
    page.set_input_files("#avatar-img", "e2e_tests/fixtures/bartleby-cover.webp")
    page.wait_for_selector(
        'img.avatar.editable-avatar[data-field="avatar_img"]', state="visible"
    )
    page.locator('[contenteditable="true"][data-field="avatar_alt"]').fill(
        "New profile photo description"
    )
    page.locator("#submit-cover").click()
    wait_for_htmx(page)

    # Then I should see the new cover letter title, avatar, and avatar alt text
    expect(page.locator("h1:has-text('New Cover Title')")).to_be_visible()
    expect(page.locator("img[alt='New profile photo description']")).to_be_visible()

    # When I click on the "Add Item" button
    page.locator(".edit-icon-small[hx-target='#cover-items'] use[href='#add']").click()
    wait_for_htmx(page)

    # And I fill out the inline form
    page.locator('[contenteditable="true"][data-field="title"]').fill(
        "New Cover Item Title"
    )
    page.locator('[contenteditable="true"][data-field="text"][data-type="html"]').fill(
        "New cover paragraph content..."
    )

    # And I click on the "Ok" button
    page.locator('[id^="cover-submit-item-"]').click()
    wait_for_htmx(page)

    # Then I should see the new cover item
    expect(page.locator("#cover-items")).to_contain_text("New Cover Item Title")
    expect(page.locator("#cover-items")).to_contain_text(
        "New cover paragraph content..."
    )


def test_create_resume_cv_inline(
    page_with_resume: Page, admin_index_url: str, base_url: str
):
    # Given a resume exists and I am on the resume detail page
    page = page_with_resume

    # When I click on the "Edit CV" link
    page.click("a.underlined[href='/resume/john-doe/cv/']")

    # And I click on the "Edit Mode" checkbox
    checkbox = page.locator("#edit-mode")
    checkbox.click()

    # And I click on the timeline "Edit" button
    page.locator("#freelance_timeline .edit-icon-small").first.click()
    wait_for_htmx(page)

    # And I fill out the inline form and submit it
    page.locator('input.editable-h2[name="title"]').fill("New Timeline Title")
    page.locator('button[type="submit"]').click()
    wait_for_htmx(page)

    # Then I should see the new timeline title
    new_item = page.locator("h2:has-text('New Timeline Title')")
    expect(new_item).to_be_visible()  # expect waits for the element to be visible

    # When I click on the "Add Item" button
    page.locator("#add-freelance_timeline-icon").click()
    wait_for_htmx(page)

    # And I fill out the inline form and submit it
    page.locator('[contenteditable="true"][data-field="company_name"]').fill(
        "New Company Name"
    )
    page.locator('button[type="submit"]').click()
    wait_for_htmx(page)

    # Then I should see the new timeline item
    expect(page.locator("h3:has-text('New Company Name')")).to_be_visible()


def stored_cover_item_text() -> str:
    from django_resume.models import Resume

    resume = Resume.objects.get(slug="john-doe")
    (item,) = resume.plugin_data["cover"]["items"]
    return item["text"]


def test_cover_item_text_entities_survive_unchanged_inline_saves(
    page_with_resume: Page,
):
    # Given a cover item whose text holds ampersands, angle brackets, a
    # nonbreaking space and markup-looking literal text typed by the user
    page = page_with_resume
    typed = "R&D <3\u00a0team <em>literal</em> &lt;tag&gt; a <br> b"
    page.click("a.underlined[href='/resume/john-doe/']")
    page.locator("#edit-mode").click()
    page.locator(".edit-icon-small[hx-target='#cover-items'] use[href='#add']").click()
    wait_for_htmx(page)
    page.locator('[contenteditable="true"][data-field="title"]').fill("Entities")
    text_field = page.locator(
        '[contenteditable="true"][data-field="text"][data-type="html"]'
    )
    text_field.fill(typed)
    assert "&amp;" in text_field.inner_html()
    page.locator('[id^="cover-submit-item-"]').click()
    wait_for_htmx(page)

    # Then the stored text is exactly what was typed and it is shown literally
    item = page.locator('#cover-items [id^="cover-item-"]')
    expect(item).to_contain_text("R&D <3")
    assert stored_cover_item_text() == typed

    # When the item is opened for editing and saved again without changes
    for _ in range(2):
        item.locator(".edit-icon-small").first.click()
        wait_for_htmx(page)
        text_field = page.locator(
            '[contenteditable="true"][data-field="text"][data-type="html"]'
        )
        expect(text_field).to_have_text(typed)
        page.locator('[id^="cover-submit-item-"]').click()
        wait_for_htmx(page)
        expect(item).to_contain_text("R&D <3")

        # Then the stored text does not change and no markup was injected
        assert stored_cover_item_text() == typed
    assert item.locator("script").count() == 0


def test_text_stays_in_the_form_after_the_login_expired(
    page_with_resume: Page, settings
):
    # Given an open form with unsaved text, whose owner is no longer logged in
    settings.LOGIN_URL = "/admin/login/"
    page = page_with_resume
    page.click("a.underlined[href='/resume/john-doe/cv/']")
    page.locator("#edit-mode").click()
    page.locator("#about .edit-icon-small").click()
    wait_for_htmx(page)
    title = page.locator('#about [contenteditable="true"][data-field="title"]')
    title.fill("Unsaved title")
    page.context.clear_cookies(name="sessionid")

    # When I save
    messages = []
    page.on("dialog", lambda dialog: (messages.append(dialog.message), dialog.accept()))
    with page.expect_response("**/plugin/about/edit/post/"):
        page.locator("#submit-about").click()
    wait_for_htmx(page)

    # Then a message says so, and the form still has the text instead of the login page
    expect(title).to_have_text("Unsaved title")
    expect(page.locator("#id_username")).to_have_count(0)
    assert len(messages) == 1 and "Your changes were not saved" in messages[0]
