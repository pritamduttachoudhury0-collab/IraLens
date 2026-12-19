# -*- coding: utf-8 -*-
"""A bounded PNG of the challenge page's visible DOM and same-session images.

The bundled V8 tier has no GPU rasterizer. This renderer captures actual DOM
text, controls, images and readable canvases; it is deliberately labelled as a
DOM capture, not a pixel-perfect browser screenshot. It never fetches iframe
contents or runs a second browser/identity.
"""

from __future__ import annotations

import base64
import io
import re
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from PIL import Image, ImageDraw, ImageFont

from ...security import scrub_url_credentials

WIDTH = 960
HEIGHT = 720
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGES = 12

DOM_CAPTURE_JS = r"""(function() {
  var out = {title: String(document.title || ''), items: []};
  var skip = /^(script|style|noscript|template|head|title|meta|link|base|svg|object|embed)$/i;
  var block = /^(address|article|aside|blockquote|body|br|dd|div|dl|dt|fieldset|figcaption|figure|footer|form|h[1-6]|header|hr|li|main|nav|ol|p|pre|section|table|tr|ul)$/i;
  function styleHidden(el) {
    if (el.hasAttribute('hidden') || (el.getAttribute('aria-hidden') || '').toLowerCase() === 'true') return true;
    var style = el.getAttribute('style') || '';
    if (/display\s*:\s*none|visibility\s*:\s*hidden/i.test(style)) return true;
    try { var s = getComputedStyle(el); return s.display === 'none' || s.visibility === 'hidden'; } catch (e) { return false; }
  }
  function add(item) { if (out.items.length < 180) out.items.push(item); }
  function text(value, heading) { value = String(value || '').replace(/\s+/g, ' ').trim(); if (value) add({kind:'text', text:value.slice(0, 500), heading:!!heading}); }
  function walk(el, heading) {
    if (!el || out.items.length >= 180) return;
    if (el.nodeType === 3) { text(el.data, heading); return; }
    if (el.nodeType !== 1) return;
    var tag = String(el.tagName || '').toLowerCase();
    if (skip.test(tag) || styleHidden(el)) return;
    if (tag === 'img') { var src = el.getAttribute('src') || el.getAttribute('data-src'); if (src) add({kind:'image', src:String(src), alt:String(el.getAttribute('alt') || ''), width:Number(el.getAttribute('width')) || 0, height:Number(el.getAttribute('height')) || 0}); else text(el.getAttribute('alt') || '', false); return; }
    if (tag === 'iframe') { add({kind:'frame', text:String(el.getAttribute('title') || el.getAttribute('aria-label') || 'Embedded challenge')}); return; }
    if (tag === 'canvas') { try { var data = el.toDataURL('image/png'); if (data && data.indexOf('data:image/') === 0) add({kind:'image', src:data, alt:'Canvas', width:Number(el.width) || 0, height:Number(el.height) || 0}); } catch (e) {} return; }
    if (tag === 'input') { var type = String(el.getAttribute('type') || 'text').toLowerCase(); if (type === 'hidden') return; if (type === 'submit' || type === 'button') text(el.getAttribute('value') || el.getAttribute('aria-label') || '', false); else add({kind:'control', text:String(el.getAttribute('placeholder') || el.getAttribute('aria-label') || (type === 'checkbox' ? 'Checkbox' : '')), checkbox:type === 'checkbox'}); return; }
    if (tag === 'textarea') { add({kind:'control', text:String(el.getAttribute('placeholder') || el.getAttribute('aria-label') || '')}); return; }
    if (tag === 'button') { text(el.textContent || el.getAttribute('aria-label') || '', false); return; }
    var h = heading || /^h[1-6]$/.test(tag);
    if (tag === 'br' || tag === 'hr') { add({kind:'break'}); return; }
    if (block.test(tag) && out.items.length && out.items[out.items.length-1].kind !== 'break') add({kind:'break'});
    for (var i = 0; i < el.childNodes.length; i++) walk(el.childNodes[i], h);
    if (block.test(tag) && out.items.length && out.items[out.items.length-1].kind !== 'break') add({kind:'break'});
  }
  walk(document.body, false);
  return JSON.stringify(out);
})()"""


class _HTMLCapture(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: List[Dict[str, Any]] = []
        self.title = ""
        self._skip = 0
        self._title = False
        self._heading = False
        self._hidden = 0
        self._stack: List[Tuple[str, bool]] = []
        self._textarea = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        values = dict(attrs)
        hidden = "hidden" in values or (values.get("aria-hidden") or "").lower() == "true" or bool(re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", values.get("style") or "", re.I))
        if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"):
            self._stack.append((tag, hidden))
            if hidden:
                self._hidden += 1
        if tag in ("script", "style", "noscript", "template", "head"):
            self._skip += 1
            if tag == "head":
                return
        if tag == "title":
            self._title = True
        if self._skip and tag != "head":
            return
        if hidden or self._hidden:
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading = True
        if tag in ("p", "div", "br", "hr", "li", "form"):
            self.items.append({"kind": "break"})
        if tag == "img" and (values.get("src") or values.get("data-src")):
            self.items.append({"kind": "image", "src": values.get("src") or values.get("data-src"),
                               "alt": values.get("alt", ""), "width": values.get("width", 0),
                               "height": values.get("height", 0)})
        if tag == "iframe":
            self.items.append({"kind": "frame", "text": values.get("title") or "Embedded challenge"})
        if tag == "input" and values.get("type") not in ("hidden", "password"):
            value = values.get("placeholder") or values.get("aria-label") or ""
            if values.get("type") in ("button", "submit"):
                value = values.get("value") or value
            self.items.append({"kind": "control", "text": value, "checkbox": values.get("type") == "checkbox"})
        if tag == "textarea":
            self._textarea += 1
            self.items.append({"kind": "control", "text": values.get("placeholder") or values.get("aria-label") or ""})

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                for _, hidden in self._stack[index:]:
                    if hidden:
                        self._hidden -= 1
                del self._stack[index:]
                break
        if tag == "textarea" and self._textarea:
            self._textarea -= 1
        if tag == "title":
            self._title = False
        if tag in ("script", "style", "noscript", "template", "head") and self._skip:
            self._skip -= 1
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading = False
        if tag in ("p", "div", "li", "form"):
            self.items.append({"kind": "break"})

    def handle_data(self, data: str) -> None:
        if self._title:
            self.title += data
        if not self._skip and not self._hidden and not self._textarea and data.strip():
            self.items.append({"kind": "text", "text": " ".join(data.split())[:500], "heading": self._heading})


def from_html(html: str) -> Dict[str, Any]:
    parser = _HTMLCapture()
    parser.feed(html or "")
    return {"title": parser.title.strip(), "items": parser.items[:180]}


def _font(size: int, bold: bool = False) -> Any:
    for name in (("DejaVuSans-Bold.ttf", "DejaVuSans.ttf") if bold else ("DejaVuSans.ttf",)):
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def _lines(draw: Any, text: str, font: Any, width: int) -> List[str]:
    lines: List[str] = []
    for paragraph in str(text).splitlines():
        line = ""
        for word in paragraph.split():
            trial = f"{line} {word}" if line else word
            if line and draw.textlength(trial, font=font) > width:
                lines.append(line)
                line = word
            else:
                line = trial
        if line:
            lines.append(line)
    return lines


def _image(src: str, base_url: str, fetch: Optional[Callable[[str], bytes]]) -> Optional[Image.Image]:
    if src.startswith("data:image/") and ";base64," in src:
        try:
            raw = base64.b64decode(src.split(",", 1)[1], validate=True)
        except (ValueError, TypeError):
            return None
    elif fetch is not None:
        try:
            raw = fetch(urljoin(base_url, src))
        except Exception:
            return None
    else:
        return None
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_IMAGE_BYTES:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            if img.width * img.height > 16_000_000:
                return None
            return img.convert("RGBA")
    except Exception:
        return None


def render_screenshot(capture: Dict[str, Any], *, page_url: str = "", width: int = WIDTH, height: int = HEIGHT,
                      fetch_image: Optional[Callable[[str], bytes]] = None) -> Tuple[bytes, List[str]]:
    canvas = Image.new("RGB", (width, height), "#f6f8fb")
    draw = ImageDraw.Draw(canvas)
    title_font, body_font, small_font = _font(23, True), _font(16), _font(12)
    warnings: List[str] = []
    x, y, right = 28, 24, width - 28
    title = scrub_url_credentials(str(capture.get("title") or "Verification page"))[:160]
    for line in _lines(draw, title, title_font, right - x)[:2]:
        draw.text((x, y), line, font=title_font, fill="#17233a")
        y += 29
    y += 8
    draw.line((x, y, right, y), fill="#d7dfe9", width=1)
    y += 16
    raw_items = capture.get("items")
    items: List[Any] = raw_items if isinstance(raw_items, list) else []
    i = 0
    image_count = 0
    while i < len(items) and y < height - 20:
        item = items[i]
        i += 1
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind == "break":
            y += 5
        elif kind == "text":
            text = scrub_url_credentials(str(item.get("text") or ""))[:500]
            font = title_font if item.get("heading") else body_font
            for line in _lines(draw, text, font, right - x):
                if y >= height - 20:
                    break
                draw.text((x, y), line, font=font, fill="#17233a")
                y += 28 if item.get("heading") else 23
        elif kind == "control":
            label = scrub_url_credentials(str(item.get("text") or ""))[:120]
            if item.get("checkbox"):
                draw.rectangle((x, y + 3, x + 17, y + 20), fill="white", outline="#69788d", width=2)
                draw.text((x + 28, y), label, font=body_font, fill="#17233a")
                y += 27
            else:
                draw.rounded_rectangle((x, y, min(right, x + 460), y + 33), radius=3, fill="white", outline="#8392a6", width=1)
                draw.text((x + 8, y + 7), label, font=body_font, fill="#65748b")
                y += 42
        elif kind == "frame":
            if "cross-origin iframe content is not rendered; use your own browser if needed" not in warnings:
                warnings.append("cross-origin iframe content is not rendered; use your own browser if needed")
            label = scrub_url_credentials(str(item.get("text") or "Embedded challenge"))[:120]
            draw.rounded_rectangle((x, y, min(right, x + 460), y + 46), radius=4, fill="#edf2f8", outline="#a8b5c7")
            draw.text((x + 10, y + 7), label, font=body_font, fill="#17233a")
            draw.text((x + 10, y + 27), "Embedded content: open the page in your browser", font=small_font, fill="#52627a")
            y += 55
        elif kind == "image":
            group = [item]
            while i < len(items):
                following = items[i]
                if not isinstance(following, dict):
                    break
                if following.get("kind") == "image":
                    group.append(following)
                    i += 1
                elif following.get("kind") == "break":
                    next_index = i
                    while next_index < len(items) and isinstance(items[next_index], dict) and items[next_index].get("kind") == "break":
                        next_index += 1
                    if next_index < len(items) and isinstance(items[next_index], dict) and items[next_index].get("kind") == "image":
                        i = next_index
                    else:
                        break
                else:
                    break
            columns = min(3, max(1, (right - x) // 170)) if len(group) > 1 else 1
            cell_width = 150 if columns > 1 else min(420, right - x)
            row_height = 0
            for index, image in enumerate(group):
                if image_count >= MAX_IMAGES:
                    if "some challenge images were omitted (limit reached)" not in warnings:
                        warnings.append("some challenge images were omitted (limit reached)")
                    break
                image_count += 1
                src = str(image.get("src") or "")
                loaded = _image(src, page_url, fetch_image)
                if loaded is None:
                    if "one or more challenge images could not be captured" not in warnings:
                        warnings.append("one or more challenge images could not be captured")
                    continue
                try:
                    target = min(cell_width, int(image.get("width") or cell_width)) if columns > 1 else cell_width
                except (ValueError, TypeError):
                    target = cell_width
                scale = min(target / max(1, loaded.width), 240 / max(1, loaded.height))
                loaded = loaded.resize((max(1, int(loaded.width * scale)), max(1, int(loaded.height * scale))), Image.Resampling.LANCZOS)
                col = index % columns
                if col == 0 and index:
                    y += row_height + 10
                    row_height = 0
                if y >= height - 20:
                    break
                px = x + col * (cell_width + 12)
                canvas.paste(loaded, (px, y), loaded)
                row_height = max(row_height, loaded.height)
            y += row_height + 10
    if not items:
        draw.text((x, y), "No visible page content could be captured.", font=body_font, fill="#52627a")
        warnings.append("the page exposed no visible DOM content")
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue(), warnings
