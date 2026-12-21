"""Offline rendering probes. No process execution, browser or network."""
import json
import unittest
from html.parser import HTMLParser

from jinja2 import Environment


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)


def tags(html):
    parser = Tags()
    parser.feed(html)
    return parser.tags


class RenderingBoundaryTests(unittest.TestCase):
    def test_safe_filter_trusts_raw_stored_html(self):
        env = Environment(autoescape=True)
        template = env.from_string("{{ content | safe }}")
        self.assertIn("b", tags(template.render(content="<b>marker</b>")))
        escaped = env.from_string("{{ content }}").render(content="<b>marker</b>")
        self.assertNotIn("b", tags(escaped))

    def test_json_dumps_does_not_protect_script_boundary(self):
        data = json.dumps({"value": "</script><b>marker</b>"})
        self.assertIn("b", tags("<script>const x = " + data + ";</script>"))
        env = Environment(autoescape=True)
        safe = env.from_string("<script>const x = {{ value | tojson }};</script>")
        self.assertNotIn("b", tags(safe.render(value={"value": "</script><b>marker</b>"})))


if __name__ == "__main__":
    unittest.main()
