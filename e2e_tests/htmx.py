"""Browser test helper for content that htmx swaps in."""

from playwright.sync_api import Page, expect


def wait_for_htmx(page: Page) -> None:
    """
    Wait until htmx has set up the content it swapped in. That happens about 20 ms
    after the content is visible; clicks before that do nothing or submit natively.
    """
    pending = ".htmx-request, .htmx-swapping, .htmx-settling, .htmx-added"
    expect(page.locator(pending)).to_have_count(0)
