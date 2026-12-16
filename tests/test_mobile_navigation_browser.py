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
        self,
        width: int,
        *,
        mobile: bool = True,
        empty_history: bool = False,
        empty_models: bool = False,
        initial_hash: str = "",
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
        if empty_models:
            page.route(
                "**/api/models*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body="[]",
                ),
            )
        url = f"{self.base_url}/?simulate=1"
        if initial_hash:
            url += f"#{initial_hash}"
        response = page.goto(url, wait_until="networkidle")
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

    def assert_section_destination(
        self, page, section_id: str, nav_selector: str = "nav.mobile-nav"
    ):
        page.wait_for_url(f"**#{section_id}")
        page.wait_for_function(
            """({id, navSelector}) => {
                const section = document.getElementById(id);
                const link = document.querySelector(`${navSelector} [data-nav="${id}"]`);
                if (!section || link?.getAttribute('aria-current') !== 'location') return false;
                const rect = section.getBoundingClientRect();
                return rect.top <= 160 && rect.bottom > 0;
            }""",
            arg={"id": section_id, "navSelector": nav_selector},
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
        for width in (320, 390):
            context, page = self.open_page(width)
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
                        self.assert_mobile_page_has_no_horizontal_overflow(page, width)
                    else:
                        page.wait_for_url("**/settings")
                        self.assertEqual(
                            page.get_by_role("heading", level=1).inner_text(),
                            "Settings",
                        )
                    self.save_viewport_screenshot(
                        page, f"mobile-{width}-{label.lower()}-keyboard"
                    )
            finally:
                context.close()

    def test_keyboard_focus_stays_above_fixed_mobile_navigation(self):
        for width in (320, 390):
            with self.subTest(width=width):
                context, page = self.open_page(width)
                try:
                    for _ in range(40):
                        if page.locator("#apply-interval").evaluate(
                            "element => element === document.activeElement"
                        ):
                            break
                        page.keyboard.press("Tab")
                    self.assertTrue(
                        page.locator("#apply-interval").evaluate(
                            "element => element === document.activeElement"
                        )
                    )
                    page.keyboard.press("Tab")
                    focus_state = page.evaluate(
                        """() => {
                            const focused = document.activeElement;
                            const rect = focused.getBoundingClientRect();
                            const nav = document.querySelector('.mobile-nav').getBoundingClientRect();
                            return {
                                isMetricInfo: focused.classList.contains('meta-info'),
                                top: rect.top,
                                bottom: rect.bottom,
                                navTop: nav.top,
                            };
                        }"""
                    )
                    self.assertTrue(focus_state["isMetricInfo"], focus_state)
                    self.assertGreaterEqual(focus_state["top"], 0, focus_state)
                    self.assertLessEqual(focus_state["bottom"], focus_state["navTop"], focus_state)
                    self.save_viewport_screenshot(page, f"mobile-{width}-focused-metric-info")
                finally:
                    context.close()

    def test_usage_hash_entry_keeps_mobile_table_scroll_hints(self):
        for width in (320, 390):
            with self.subTest(width=width):
                context, page = self.open_page(
                    width, mobile=True, initial_hash="usage"
                )
                try:
                    page.wait_for_url("**#usage")
                    page.wait_for_function(
                        """() => {
                            const heading = document.querySelector('#usage h2');
                            const nav = document.querySelector('.mobile-nav');
                            if (!heading || !nav) return false;
                            return heading.getBoundingClientRect().bottom
                                <= nav.getBoundingClientRect().top;
                        }"""
                    )
                    usage_link = page.locator(
                        'nav.mobile-nav [data-nav="usage"]'
                    )
                    self.assertEqual(
                        usage_link.get_attribute("aria-current"), "location"
                    )

                    for scroller_selector, hint_id in (
                        ("#models .table-scroll", "model-table-scroll-hint"),
                        ("#usage .table-scroll", "history-table-scroll-hint"),
                    ):
                        scroller = page.locator(scroller_selector)
                        hint = page.locator(f"#{hint_id}")
                        self.assertTrue(hint.is_visible())
                        self.assertEqual(
                            scroller.get_attribute("aria-describedby"), hint_id
                        )
                        dimensions = scroller.evaluate(
                            "el => ({client: el.clientWidth, content: el.scrollWidth})"
                        )
                        self.assertGreater(dimensions["content"], dimensions["client"])
                        self.assertIn("Scroll right", hint.inner_text())
                        scroller.evaluate("el => { el.scrollLeft = el.scrollWidth; }")
                        page.wait_for_function(
                            "hintId => document.getElementById(hintId).textContent.includes('Scroll left')",
                            arg=hint_id,
                        )
                        scroller.evaluate("el => { el.scrollLeft = 0; }")
                        page.wait_for_function(
                            "hintId => document.getElementById(hintId).textContent.includes('Scroll right')",
                            arg=hint_id,
                        )
                        self.assertEqual(
                            usage_link.get_attribute("aria-current"), "location"
                        )

                    self.save_viewport_screenshot(
                        page, f"mobile-{width}-usage-table-scroll-hints"
                    )
                finally:
                    context.close()

    def test_models_selection_wins_equal_bottom_scroll_limit_until_user_scrolls(self):
        for width in (320, 390, 1280):
            with self.subTest(width=width):
                mobile = width <= 800
                nav_selector = "nav.mobile-nav" if mobile else "nav.sidebar-nav"
                context, page = self.open_page(
                    width,
                    mobile=mobile,
                    empty_history=True,
                    empty_models=True,
                )
                try:
                    self.assertTrue(page.get_by_text("No sessions", exact=True).is_visible())
                    self.assertTrue(page.get_by_text("No data", exact=True).is_visible())
                    nav = page.locator(nav_selector)
                    nav.get_by_role("link", name="Models", exact=True).click()
                    page.evaluate(
                        "() => new Promise(resolve => requestAnimationFrame(() => "
                        "requestAnimationFrame(resolve)))"
                    )
                    nav_state = page.evaluate(
                        f"""() => ({{
                            current: document.querySelector(
                                '{nav_selector} [aria-current]'
                            )?.dataset.nav,
                            scrollY: window.scrollY,
                            viewport: window.innerHeight,
                            scrollHeight: document.documentElement.scrollHeight,
                            hash: window.location.hash,
                            selected: explicitlySelectedNavSectionId
                        }})"""
                    )
                    self.assertEqual(nav_state["current"], "models", nav_state)
                    self.assertEqual(nav_state["selected"], "models", nav_state)
                    model_heading = page.get_by_role("heading", name="Model Breakdown")
                    heading_rect = model_heading.evaluate(
                        "element => element.getBoundingClientRect().toJSON()"
                    )
                    self.assertGreaterEqual(heading_rect["top"], 0, heading_rect)
                    self.assertLessEqual(heading_rect["bottom"], 844, heading_rect)
                    page.evaluate(
                        "window.scrollTo(0, document.documentElement.scrollHeight)"
                    )
                    page.wait_for_function(
                        "() => window.scrollY + window.innerHeight >= "
                        "document.documentElement.scrollHeight - 1"
                    )
                    page.wait_for_function(
                        f"""() => document.querySelector(
                            '{nav_selector} [data-nav="models"]'
                        )?.getAttribute('aria-current') === 'location'"""
                    )
                    self.assertEqual(
                        page.evaluate("explicitlySelectedNavSectionId"), "models"
                    )
                    scroll_y = page.evaluate("window.scrollY")
                    if mobile:
                        model_heading.tap()
                    else:
                        model_heading.click()
                    page.evaluate(
                        "() => new Promise(resolve => requestAnimationFrame(() => "
                        "requestAnimationFrame(resolve)))"
                    )
                    self.assertEqual(page.evaluate("window.scrollY"), scroll_y)
                    models_link = nav.get_by_role("link", name="Models", exact=True)
                    self.assertEqual(
                        models_link.get_attribute("aria-current"), "location"
                    )
                    if mobile:
                        table_scroller = page.locator("#models .table-scroll")
                        scroller_box = table_scroller.bounding_box()
                        touch_session = page.context.new_cdp_session(page)
                        touch_x = scroller_box["x"] + scroller_box["width"] - 12
                        touch_y = scroller_box["y"] + scroller_box["height"] / 2
                        initial_scroll_y = page.evaluate("window.scrollY")
                        touch_session.send(
                            "Input.dispatchTouchEvent",
                            {
                                "type": "touchStart",
                                "touchPoints": [
                                    {"x": touch_x, "y": touch_y, "id": 1}
                                ],
                            },
                        )
                        touch_session.send(
                            "Input.dispatchTouchEvent",
                            {
                                "type": "touchMove",
                                "touchPoints": [
                                    {"x": touch_x - 140, "y": touch_y, "id": 1}
                                ],
                            },
                        )
                        touch_session.send(
                            "Input.dispatchTouchEvent",
                            {"type": "touchEnd", "touchPoints": []},
                        )
                        page.evaluate(
                            "() => new Promise(resolve => requestAnimationFrame(() => "
                            "requestAnimationFrame(resolve)))"
                        )
                        self.assertGreater(table_scroller.evaluate("el => el.scrollLeft"), 0)
                        self.assertEqual(page.evaluate("window.scrollY"), initial_scroll_y)
                        self.assertEqual(
                            models_link.get_attribute("aria-current"), "location"
                        )

                    nav.get_by_role("link", name="Usage", exact=True).click()
                    usage_link = nav.get_by_role("link", name="Usage", exact=True)
                    self.assertEqual(
                        usage_link.get_attribute("aria-current"), "location"
                    )
                    page.go_back()
                    page.wait_for_url("**#models")
                    page.wait_for_function(
                        f"""() => document.querySelector(
                            '{nav_selector} [data-nav="models"]'
                        )?.getAttribute('aria-current') === 'location'"""
                    )
                    page.go_forward()
                    page.wait_for_url("**#usage")
                    page.wait_for_function(
                        f"""() => document.querySelector(
                            '{nav_selector} [data-nav="usage"]'
                        )?.getAttribute('aria-current') === 'location'"""
                    )
                    self.save_viewport_screenshot(
                        page,
                        f"{('mobile' if mobile else 'desktop')}-{width}-models-empty-pointer",
                    )

                    nav.get_by_role("link", name="Overview", exact=True).click()
                    page.mouse.wheel(0, 10000)
                    page.wait_for_function(
                        "() => window.scrollY + window.innerHeight >= "
                        "document.documentElement.scrollHeight - 1"
                    )
                    page.wait_for_function(
                        f"""() => document.querySelector(
                            '{nav_selector} [data-nav="usage"]'
                        )?.getAttribute('aria-current') === 'location'"""
                    )
                    self.assertIsNone(
                        page.evaluate("explicitlySelectedNavSectionId")
                    )

                finally:
                    context.close()

    def test_models_hash_entry_and_reload_keep_the_models_link_current(self):
        for width in (320, 390, 800, 801, 1280):
            with self.subTest(width=width):
                mobile = width <= 800
                nav_selector = "nav.mobile-nav" if mobile else "nav.sidebar-nav"
                context, page = self.open_page(
                    width,
                    mobile=mobile,
                    empty_history=True,
                    empty_models=True,
                    initial_hash="models",
                )
                try:
                    for entry_mode in ("direct", "reload"):
                        if entry_mode == "reload":
                            response = page.reload(wait_until="networkidle")
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                        self.assertTrue(
                            page.get_by_text("No sessions", exact=True).is_visible()
                        )
                        self.assertTrue(
                            page.get_by_text("No data", exact=True).is_visible()
                        )
                        page.wait_for_url("**#models")
                        page.evaluate(
                            "() => new Promise(resolve => requestAnimationFrame(() => "
                            "requestAnimationFrame(resolve)))"
                        )
                        nav_state = page.evaluate(
                            f"""() => ({{
                                current: document.querySelector(
                                    '{nav_selector} [aria-current]'
                                )?.dataset.nav,
                                scrollY: window.scrollY,
                                viewport: window.innerHeight,
                                scrollHeight: document.documentElement.scrollHeight,
                                hash: window.location.hash,
                                heading: (() => {{
                                    const rect = document.querySelector('#models h2')?.getBoundingClientRect();
                                    return rect ? {{ top: rect.top, bottom: rect.bottom }} : null;
                                }})(),
                                visibleBottom: (() => {{
                                    const nav = document.querySelector('nav.mobile-nav');
                                    return nav && getComputedStyle(nav).display !== 'none'
                                        ? nav.getBoundingClientRect().top
                                        : window.innerHeight;
                                }})(),
                                selected: explicitlySelectedNavSectionId,
                                entryMode: '{entry_mode}'
                            }})"""
                        )
                        self.assertEqual(nav_state["current"], "models", nav_state)
                        self.assertIsNotNone(nav_state["heading"], nav_state)
                        self.assertGreaterEqual(nav_state["heading"]["top"], 0, nav_state)
                        self.assertLessEqual(
                            nav_state["heading"]["bottom"],
                            nav_state["visibleBottom"],
                            nav_state,
                        )
                    self.save_viewport_screenshot(
                        page,
                        f"{('mobile' if mobile else 'desktop')}-{width}-models-hash-reload",
                    )
                finally:
                    context.close()

    def test_desktop_sidebar_navigation_supports_pointer_and_keyboard(self):
        destinations = (
            ("#cost", "Overview", "cost"),
            ("#models", "Models", "models"),
            ("#usage", "Usage", "usage"),
            ("/settings", "Settings", None),
        )
        for href, label, section_id in destinations:
            with self.subTest(destination=label, method="pointer"):
                context, page = self.open_page(1280, mobile=False)
                try:
                    self.assertTrue(page.locator("nav.sidebar-nav").is_visible())
                    self.assertFalse(page.locator("nav.mobile-nav").is_visible())
                    link = page.locator("nav.sidebar-nav").get_by_role(
                        "link", name=label, exact=True
                    )
                    self.assertEqual(link.get_attribute("href"), href)
                    link.click()
                    if section_id:
                        self.assert_section_destination(
                            page, section_id, "nav.sidebar-nav"
                        )
                    else:
                        page.wait_for_url("**/settings")
                        self.assertEqual(
                            page.get_by_role("heading", level=1).inner_text(),
                            "Settings",
                        )
                    self.save_viewport_screenshot(
                        page, f"desktop-1280-{label.lower()}-pointer"
                    )
                finally:
                    context.close()

            with self.subTest(destination=label, method="keyboard"):
                context, page = self.open_page(1280, mobile=False)
                try:
                    for _ in range(("Overview", "Models", "Usage", "Settings").index(label) + 1):
                        page.keyboard.press("Tab")
                    link = page.locator("nav.sidebar-nav").get_by_role(
                        "link", name=label, exact=True
                    )
                    self.assertTrue(
                        link.evaluate("element => element === document.activeElement")
                    )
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
                        self.assert_section_destination(
                            page, section_id, "nav.sidebar-nav"
                        )
                    else:
                        page.wait_for_url("**/settings")
                        self.assertEqual(
                            page.get_by_role("heading", level=1).inner_text(),
                            "Settings",
                        )
                    self.save_viewport_screenshot(
                        page, f"desktop-1280-{label.lower()}-keyboard"
                    )
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
