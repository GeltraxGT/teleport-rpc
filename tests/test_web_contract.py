"""Contract tests for the static web demo (slice C).

These are file-content tests: the demo is plain HTML/CSS/JS with no build
step, so the contract is what the shipped files must contain/guarantee.
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")


def read(name):
    with open(os.path.join(WEB, name), encoding="utf-8") as fh:
        return fh.read()


class WebFilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read("index.html")
        cls.css = read("teleport.css")
        cls.js = read("teleport.js")

    def test_three_files_exist_and_are_linked(self):
        for name in ("index.html", "teleport.css", "teleport.js"):
            self.assertTrue(os.path.isfile(os.path.join(WEB, name)), name)
        self.assertIn('href="teleport.css"', self.html)
        self.assertIn('src="teleport.js"', self.html)

    def test_no_external_resources(self):
        for name, text in (("html", self.html), ("css", self.css), ("js", self.js)):
            self.assertNotRegex(text, r"https?://", f"external URL in {name}")
            self.assertNotRegex(text, r'(?:src|href)="//', f"protocol-relative URL in {name}")
            self.assertNotIn("@import", text, name)
            self.assertNotRegex(text, r"url\(\s*['\"]?https?:", name)

    def test_loading_state_first_never_blank(self):
        # Loading markup precedes the app and is visible without JS having run.
        self.assertLess(self.html.index('id="loading"'), self.html.index('id="app"'))
        self.assertIn("Warming up the dataset", self.html)
        self.assertIn("<noscript>", self.html)
        self.assertIn('aria-busy="true"', self.html)
        # JS dismisses it only after init.
        self.assertIn('classList.add("done")', self.js)

    def test_client_and_server_panels_with_presets(self):
        self.assertIn('id="client-heading"', self.html)
        self.assertIn('id="server-heading"', self.html)
        for preset in ("filter", "group", "topk"):
            self.assertIn(f'value="{preset}"', self.html)
            self.assertIn(f"{preset}:", self.js)
        # Editable source.
        self.assertRegex(self.html, r'<textarea id="source"')
        self.assertIn('for="source"', self.html)

    def test_animated_packet_both_directions(self):
        self.assertIn('id="packet"', self.html)
        self.assertIn("flyPacket", self.js)
        self.assertIn("returning", self.js)
        # Packet label carries the byte count of what is travelling.
        self.assertIn("fmtBytes(counts.teleportUp)", self.js)
        self.assertIn("fmtBytes(counts.teleportDown)", self.js)

    def test_byte_counters_bench_or_illustrative(self):
        self.assertIn('id="tp-total"', self.html)
        self.assertIn('id="raw-total"', self.html)
        self.assertIn("bench/results.json", self.js)
        self.assertIn("Illustrative numbers", self.js)
        self.assertIn("Measured numbers from bench/results.json", self.js)

    def test_keyboard_accessible(self):
        # Native controls only: radios, select, button, textarea.
        self.assertIn('<button id="run" type="button">', self.html)
        self.assertIn('<select id="size">', self.html)
        self.assertGreaterEqual(self.html.count('type="radio"'), 3)
        self.assertIn(":focus-visible", self.css)
        self.assertIn('aria-live="polite"', self.html)
        # No click-only divs pretending to be buttons.
        self.assertNotRegex(self.html, r"<div[^>]*onclick")

    def test_reduced_motion_respected(self):
        self.assertIn("prefers-reduced-motion", self.css)
        self.assertIn("prefers-reduced-motion", self.js)

    def test_dataset_sizes_match_contract(self):
        for size in ("1000", "10000", "100000"):
            self.assertIn(f'value="{size}"', self.html)

    def test_honest_limits_stated(self):
        self.assertIn("not production isolation", self.html)
        # Edited source is counted, not silently executed/ignored.
        self.assertIn("not executed here", self.html)


if __name__ == "__main__":
    unittest.main()
