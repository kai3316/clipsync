"""Markup must not smuggle a secret past the sensitive-content filter.

A card number copied from a web page arrives as HTML whose tags and entities
fragment the digits: the raw markup never matches the pattern while the
rendered text is the secret itself.  Detection therefore runs over extracted
visible text (both tag-stripped readings), and a matching HTML payload is
dropped whole — the same policy RTF already had — instead of riding to peers
unredacted beside a [FILTERED] plain text.

Also pins the byte-preservation rule: a payload the filter did not change
passes through verbatim, so a non-UTF-8 text is not transcoded into mojibake.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.clipboard.filter import ALL_CATEGORIES, ContentFilter
from internal.clipboard.format import ClipboardContent, ContentType

CARD = "4111111111111111"  # a Luhn-valid test number


def _filter():
    return ContentFilter(ALL_CATEGORIES)


def test_card_fragmented_by_inline_tags_is_caught():
    # 41111<span>111</span>11111111 renders as the card number; the raw markup
    # does not contain it.
    html = b"<p>41111<span>111</span>11111111</p>"
    content = ClipboardContent(types={
        ContentType.TEXT: CARD.encode(),
        ContentType.HTML: html,
    })
    out = _filter().filter_content(content)
    assert ContentType.HTML not in out.types
    assert b"[FILTERED]" in out.types[ContentType.TEXT]


def test_card_written_as_entities_is_caught():
    html = ("<p>" + "".join(f"&#{ord(c)};" for c in CARD) + "</p>").encode()
    content = ClipboardContent(types={ContentType.HTML: html})
    out = _filter().filter_content(content)
    assert ContentType.HTML not in out.types
    # An HTML-only clip keeps a redacted plain text so it still syncs.
    assert b"[FILTERED]" in out.types[ContentType.TEXT]


def test_double_escaped_entities_are_caught():
    once = "".join(f"&#{ord(c)};" for c in CARD)
    html = ("<p>" + once.replace("&", "&amp;") + "</p>").encode()
    content = ClipboardContent(types={ContentType.HTML: html})
    out = _filter().filter_content(content)
    assert ContentType.HTML not in out.types


def test_clean_html_passes_through_unchanged():
    html = b"<p>hello <b>world</b> &amp; friends</p>"
    content = ClipboardContent(types={ContentType.HTML: html})
    out = _filter().filter_content(content)
    assert out.types[ContentType.HTML] == html


def test_script_body_is_not_displayed_text():
    # A secret inside <script> is not rendered; dropping the payload for it
    # would be a false positive.  (The TEXT half here is clean.)
    html = b"<script>var x = '4111111111111111';</script><p>hi</p>"
    content = ClipboardContent(types={ContentType.HTML: html})
    out = _filter().filter_content(content)
    assert out.types[ContentType.HTML] == html


def test_unchanged_non_utf8_text_is_not_transcoded():
    gbk = "普通中文内容".encode("gbk")
    content = ClipboardContent(types={ContentType.TEXT: gbk})
    out = _filter().filter_content(content)
    assert out.types[ContentType.TEXT] == gbk
