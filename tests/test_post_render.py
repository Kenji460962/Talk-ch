import unittest
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import Environment
from post_render import post_html


class Elements(HTMLParser):
    def __init__(self, value):
        super().__init__()
        self.elements = []
        self.feed(str(value))

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class PostRenderTests(unittest.TestCase):
    def test_legacy_and_escaped_posts(self):
        for value in ('<script>marker</script><img src=x onerror=marker>',
                      '&lt;script&gt;marker&lt;/script&gt;&lt;img src=x onerror=marker&gt;'):
            self.assertEqual(Elements(post_html(value)).elements, [])

    def test_links_and_anchors(self):
        result = Elements(post_html('https://example.invalid/a?x=1&y=2 >>12 javascript:marker'))
        self.assertEqual([tag for tag, _ in result.elements], ['a', 'a'])
        self.assertEqual(result.elements[0][1]['href'], 'https://example.invalid/a?x=1&y=2')
        self.assertEqual(result.elements[1][1]['href'], '#post-12')
        self.assertFalse(any(k.startswith('on') for _, attrs in result.elements for k in attrs))

    def test_attribute_breakout(self):
        result = Elements(post_html('https://example.invalid/" onmouseover="marker <b>text</b>'))
        self.assertEqual(len(result.elements), 1)
        self.assertEqual(set(result.elements[0][1]), {'href', 'target', 'rel'})

    def test_script_json_and_admin_detail(self):
        root = Path(__file__).resolve().parents[1] / 'templates'
        env = Environment(autoescape=True)
        for name in ('thread.html', 'index.html'):
            self.assertIn('current_member | tojson', (root / name).read_text(encoding='utf-8'))
        result = env.from_string('<script>const x={{ x|tojson }};</script>').render(
            x='</script><b>marker</b>')
        self.assertEqual([t for t, _ in Elements(result).elements], ['script'])
        admin = (root / 'admin.html').read_text(encoding='utf-8')
        self.assertIn('{{ r.reply_content }}', admin)
        detail = env.from_string('{{ r.reply_content }}').render(r={'reply_content': '<img onerror=marker>'})
        self.assertEqual(Elements(detail).elements, [])
