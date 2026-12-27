"""Staff and portal dashboard cards keep counts clear of labels beside Help."""

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.django_db(transaction=True)

WIDE = {"width": 1440, "height": 900}

# Each lane label (the area's name, a queue's label) against the counts in its own row: the
# lane total in the name, the station count beside a queue. Text boxes are measured, not
# element boxes, so a label that wraps beside its count passes and one drawn under it fails.
OVERLAPS = """() => {
  const range = document.createRange();
  const textBoxes = (element, badge) => {
    const boxes = [];
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (!node.textContent.trim() || badge.contains(node)) continue;
      range.selectNodeContents(node);
      boxes.push(...range.getClientRects());
    }
    return boxes;
  };
  const meet = (a, b) =>
    a.left < b.right - 0.5 && b.left < a.right - 0.5 &&
    a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
  const found = [];
  const check = (label, badge) => {
    if (!badge) return;
    const box = badge.getBoundingClientRect();
    if (textBoxes(label, badge).some((text) => meet(text, box))) {
      found.push(label.textContent.replace(/\\s+/g, " ").trim());
    }
  };
  document.querySelectorAll(".vr-line").forEach((line) => {
    const name = line.querySelector(".vr-line-name");
    check(name, name.querySelector(".vr-line-total"));
    line.querySelectorAll(".vr-station").forEach((station) => {
      check(station.querySelector(".vr-station-body"), station.querySelector(".vr-station-count"));
    });
  });
  return found;
}"""


def open_help(page: Page):
    if not page.locator("body.vr-documentation-open").count():
        page.locator(".vr-topbar [data-vr-documentation-toggle]").click()
    expect(page.locator("#vr-documentation")).to_be_visible()


def card_columns(page: Page) -> int:
    return page.locator(".vr-metrics").first.evaluate(
        "grid => getComputedStyle(grid).gridTemplateColumns.split(' ').length"
    )


def test_dashboard_cards_fit_beside_help_without_a_count_over_its_label(page: Page, sign_in_as):
    """Every staff dashboard page at 1440 px with Help open, then closed."""
    page.set_viewport_size(WIDE)
    sign_in_as("admin")
    pages = page.get_by_role("navigation", name="Dashboard pages")
    expect(pages).to_be_visible()
    open_help(page)
    urls = [link.get_attribute("href") for link in pages.get_by_role("link").all()]
    checked = 0
    for url in urls:
        page.goto(url)
        expect(page.locator("#vr-documentation")).to_be_visible()  # Help stays open
        if not page.locator(".vr-line").count():
            continue  # Laboratory performance shows charts, not lanes
        checked += 1
        assert page.locator(".vr-metrics").evaluate(
            "grid => grid.scrollWidth <= grid.clientWidth"
        ), url
        assert page.evaluate(OVERLAPS) == [], url
    assert checked >= 5

    # With Help closed the four Bench queues fit on one row.
    page.goto(urls[0])
    page.get_by_role("button", name="Close documentation").click()
    expect(page.locator("#vr-documentation")).to_be_hidden()
    assert page.locator(".vr-metrics .vr-station").evaluate_all(
        "cards => cards.length === 4 && cards.every(c => c.offsetTop === cards[0].offsetTop)"
    )
    assert page.evaluate(OVERLAPS) == []
    assert page.console_errors == []


def test_portal_home_cards_fit_beside_help(page: Page, sign_in_as):
    page.set_viewport_size(WIDE)
    sign_in_as("client")
    expect(page.locator(".vr-metrics .vr-station").first).to_be_visible()
    open_help(page)
    assert card_columns(page) < 5
    assert page.evaluate(OVERLAPS) == []
    assert page.console_errors == []
