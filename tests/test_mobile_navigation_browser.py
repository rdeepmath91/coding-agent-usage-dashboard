from __future__ import annotations

import os
import threading
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

import app as dashboard_app


class MobileNavigationBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.screenshot_dir = os.environ.get("DASHBOARD_NAV_SCREENSHOT_DIR")
        if cls.screenshot_dir:
            Path(cls.screenshot_dir).mkdir(parents=True, exist_ok=True)
        cls.server = make_server("127.0.0.1", 0, dashboard_app.app, threaded=True)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server_thread.join(timeout=5)

    def save_viewport_screenshot(self, page, name: str):
        if not self.screenshot_dir:
            return
        screenshot_path = Path(self.screenshot_dir) / f"{name}.png"
        page.screenshot(path=str(screenshot_path), animations="disabled")

    def open_page(
        self, width: int, *, mobile: bool = True, empty_history: bool = False
    ):
        context = self.browser.new_context(
            viewport={"width": width, "height": 844},
            device_scale_factor=1,
            is_mobile=mobile,
            has_touch=mobile,
            reduced_motion="reduce",
        )
        page = context.new_page()
        if empty_history:
            page.route(
                "**/api/usage-history*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body="[]",
                ),
            )
        response = page.goto(f"{self.base_url}/?simulate=1", wait_until="networkidle")
        self.assertIsNotNone(response)
        self.assertEqual(response.status, 200)
        return context, page

    def assert_mobile_page_has_no_horizontal_overflow(self, page, width: int):
        metrics = page.evaluate(
            """() => ({
                viewport: window.innerWidth,
                clientWidth: document.documentElement.clientWidth,
                scrollWidth: document.documentElement.scrollWidth,
                overflowing: [...document.querySelectorAll('body *')]
                    .map(element => {
                        const rect = element.getBoundingClientRect();
                        return {
                            tag: element.tagName,
                            id: element.id,
                            className: typeof element.className === 'string' ? element.className : '',
                            left: rect.left,
                            right: rect.right,
                        };
                    })
                    .filter(element => element.right > document.documentElement.clientWidth + 0.01)
                    .slice(0, 8),
            })"""
        )
        self.assertLessEqual(metrics["scrollWidth"], width, metrics)

    def assert_section_destination(self, page, section_id: str):
        page.wait_for_url(f"**#{section_id}")
        page.wait_for_function(
            """id => {
                const section = document.getElementById(id);
                const link = document.querySelector(`.mobile-nav [data-nav="${id}"]`);
                if (!section || link?.getAttribute('aria-current') !== 'location') return false;
                const rect = section.getBoundingClientRect();
                return rect.top <= 160 && rect.bottom > 0;
            }""",
            arg=section_id,
        )

    def test_mobile_navigation_has_named_links_with_visible_hit_areas(self):
        destinations = (
            ("#cost", "Overview"),
            ("#models", "Models"),
            ("#usage", "Usage"),
            ("/settings", "Settings"),
        )
        for width in (320, 390):
            with self.subTest(width=width):
                context, page = self.open_page(width)
                try:
                    nav = page.locator("nav.mobile-nav")
                    self.assertTrue(nav.is_visible())
                    self.assertEqual(
                        page.get_by_role("navigation", name="Primary navigation").count(),
                        1,
                    )
                    boxes = []
                    for href, label in destinations:
                        link = nav.get_by_role("link", name=label, exact=True)
                        self.assertEqual(link.get_attribute("href"), href)
                        box = link.bounding_box()
                        self.assertIsNotNone(box)
                        self.assertGreaterEqual(box["width"], 24)
                        self.assertGreaterEqual(box["height"], 24)
                        self.assertGreaterEqual(box["x"], 0)
                        self.assertLessEqual(box["x"] + box["width"], width)
                        boxes.append(box)
                    for left, right in zip(boxes, boxes[1:]):
                        self.assertLessEqual(left["x"] + left["width"], right["x"] + 1)
                    self.assert_mobile_page_has_no_horizontal_overflow(page, width)
                    self.save_viewport_screenshot(
                        page, f"mobile-{width}-navigation-overview"
                    )
                finally:
                    context.close()

    def test_touch_navigation_reaches_each_destination(self):
        destinations = (
            ("#cost", "Overview", "cost"),
            ("#models", "Models", "models"),
            ("#usage", "Usage", "usage"),
            ("/settings", "Settings", None),
        )
        for width in (320, 390):
            for href, label, section_id in destinations:
                with self.subTest(width=width, destination=label):
                    context, page = self.open_page(width)
                    try:
                        link = page.locator("nav.mobile-nav").get_by_role(
                            "link", name=label, exact=True
                        )
                        link.tap()
                        if section_id:
                            self.assert_section_destination(page, section_id)
                            self.assert_mobile_page_has_no_horizontal_overflow(page, width)
                        else:
                            page.wait_for_url("**/settings")
                            self.assertEqual(
                                page.get_by_role("heading", level=1).inner_text(),
                                "Settings",
                            )
                        self.save_viewport_screenshot(
                            page, f"mobile-{width}-{label.lower()}-touch"
                        )
                    finally:
                        context.close()

    def test_usage_remains_active_at_bottom_with_no_sessions(self):
        for width in (320, 390):
            with self.subTest(width=width):
                context, page = self.open_page(width, empty_history=True)
                try:
                    self.assertTrue(
                        page.get_by_text("No sessions", exact=True).is_visible()
                    )
                    page.locator("nav.mobile-nav").get_by_role(
                        "link", name="Usage", exact=True
                    ).tap()
                    page.wait_for_url("**#usage")
                    page.evaluate(
                        "window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})"
                    )
                    page.wait_for_function(
                        "() => window.scrollY + window.innerHeight >= "
                        "document.documentElement.scrollHeight - 1"
                    )
                    page.wait_for_timeout(50)
                    state = page.evaluate(
                        """() => {
                            const rect = document.getElementById('usage').getBoundingClientRect();
                            const link = document.querySelector(
                                '.mobile-nav [data-nav="usage"]'
                            );
                            return {
                                scrollY: window.scrollY,
                                innerHeight: window.innerHeight,
                                scrollHeight: document.documentElement.scrollHeight,
                                active: link?.getAttribute('aria-current'),
                                sectionTop: rect.top,
                                sectionBottom: rect.bottom,
                            };
                        }"""
                    )
                    self.assertEqual(state["active"], "location", state)
                    self.assertLess(state["sectionTop"], state["innerHeight"], state)
                    self.assertGreater(state["sectionBottom"], 0, state)
                    self.save_viewport_screenshot(
                        page, f"mobile-{width}-usage-empty-history-bottom"
                    )
                finally:
                    context.close()

    def test_keyboard_navigation_activates_each_destination_with_visible_focus(self):
        destinations = (
            ("#cost", "Overview", "cost"),
            ("#models", "Models", "models"),
            ("#usage", "Usage", "usage"),
            ("/settings", "Settings", None),
        )
        context, page = self.open_page(320)
        try:
            for tab_count, (href, label, section_id) in enumerate(destinations, start=1):
                if tab_count > 1:
                    response = page.goto(
                        f"{self.base_url}/?simulate=1", wait_until="networkidle"
                    )
                    self.assertIsNotNone(response)
                    self.assertEqual(response.status, 200)
                for _ in range(tab_count):
                    page.keyboard.press("Tab")
                link = page.locator("nav.mobile-nav").get_by_role(
                    "link", name=label, exact=True
                )
                self.assertTrue(link.evaluate("element => element === document.activeElement"))
                focus = page.evaluate(
                    """() => {
                        const style = getComputedStyle(document.activeElement);
                        return {
                            width: parseFloat(style.outlineWidth),
                            style: style.outlineStyle,
                            color: style.outlineColor,
                        };
                    }"""
                )
                self.assertGreaterEqual(focus["width"], 2)
                self.assertEqual(focus["style"], "solid")
                self.assertNotIn("0, 0, 0, 0", focus["color"])
                self.assertEqual(link.get_attribute("href"), href)
                page.keyboard.press("Enter")
                if section_id:
                    self.assert_section_destination(page, section_id)
                    self.assert_mobile_page_has_no_horizontal_overflow(page, 320)
                else:
                    page.wait_for_url("**/settings")
                    self.assertEqual(
                        page.get_by_role("heading", level=1).inner_text(),
                        "Settings",
                    )
                self.save_viewport_screenshot(
                    page, f"mobile-320-{label.lower()}-keyboard"
                )
        finally:
            context.close()

    def test_desktop_sidebar_navigation_remains_available(self):
        context, page = self.open_page(1280, mobile=False)
        try:
            self.assertTrue(page.locator("nav.sidebar-nav").is_visible())
            self.assertFalse(page.locator("nav.mobile-nav").is_visible())
            page.locator("nav.sidebar-nav").get_by_role(
                "link", name="Usage", exact=True
            ).click()
            page.wait_for_url("**#usage")
            page.wait_for_function(
                """() => document.querySelector(
                    'nav.sidebar-nav [data-nav="usage"]'
                )?.getAttribute('aria-current') === 'location'"""
            )
            self.save_viewport_screenshot(page, "desktop-1280-usage-pointer")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
