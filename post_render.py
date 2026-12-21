"""Render stored plain or once-escaped post text without trusting stored HTML."""
import html
import re
from markupsafe import Markup, escape

_TOKEN = re.compile(r'https?://[^\s<>"\'\x00-\x1f]+|>>(\d+)', re.IGNORECASE)


def post_html(value):
    text = html.unescape(str(value or ""))
    parts = []
    end = 0
    for match in _TOKEN.finditer(text):
        parts.append(escape(text[end:match.start()]))
        token = match.group()
        if match.group(1):
            n = match.group(1)
            parts.append(Markup('<a href="#post-{}" class="post-anchor">&gt;&gt;{}</a>').format(n, n))
        else:
            url = token.rstrip('.,)」』、。')
            parts.append(Markup('<a href="{}" target="_blank" rel="noopener noreferrer nofollow">{}</a>').format(url, url))
            parts.append(escape(token[len(url):]))
        end = match.end()
    parts.append(escape(text[end:]))
    return Markup('').join(parts)
