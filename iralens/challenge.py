# -*- coding: utf-8 -*-
"""Detection of interactive-verification and access-block interstitials.

A rendered challenge page is **not** research content. Returning one as if it
were a successful read is the worst failure mode in this area: the agent
receives a plausible-looking artifact whose text says "verify you are human"
and treats it as evidence. This module exists to make that state explicit,
machine-readable, and non-retryable.

Design rules
------------
* **Detection only.** Nothing here circumvents, solves, or defeats anything.
  We classify the page and get out of the way.
* **Conservative.** A false positive turns a perfectly readable page into a
  failure, so markers are specific widget/script identifiers and
  interstitial phrasing, never a bare word like "captcha" in running prose.
* **Corroboration.** Weak markers only count when a second independent signal
  is present (a status code, a provider reference id, or a second marker).
* **Honest providers.** Where the interstitial is recognisable it is named
  (cloudflare / datadome / akamai / hcaptcha / recaptcha / turnstile); when it
  is not, ``provider`` stays empty rather than guessing.

What this deliberately does NOT do
----------------------------------
It does not solve CAPTCHAs, mint or forge challenge tokens, replay sessions,
rotate identities to get another attempt, or interfere with verification
endpoints. Blocking trackers (see ``--block-trackers``) never blocks a
CAPTCHA or verification resource.
"""

from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

#: No interstitial detected; the content is whatever it is.
KIND_NONE = "none"
#: A CAPTCHA widget is present (reCAPTCHA / hCaptcha / Turnstile).
KIND_CAPTCHA = "captcha"
#: A JavaScript or browser-check interstitial (Cloudflare "Just a moment", etc).
KIND_BOT_CHALLENGE = "bot_challenge"
#: The resource needs credentials the caller has not supplied.
KIND_AUTH_REQUIRED = "auth_required"
#: The origin refused access (403 / block page) in a way retries won't fix.
KIND_ACCESS_DENIED = "access_denied"

#: Bytes of a response body inspected for markers. Interstitials announce
#: themselves in the head/first screen, so scanning the whole body only adds
#: false-positive surface.
_SCAN_BYTES = 64 * 1024


@dataclass(frozen=True)
class ChallengeVerdict:
    """The result of inspecting one response."""

    kind: str = KIND_NONE
    provider: str = ""
    #: The specific marker that fired, for diagnostics.
    marker: str = ""
    http_status: Optional[int] = None
    #: True when the verdict is confident enough to act on (fail the read).
    confident: bool = False
    challenge: bool = False

    @property
    def detected(self) -> bool:
        return self.kind != KIND_NONE

    def to_dict(self) -> Dict[str, object]:
        data: Dict[str, object] = {
            "kind": self.kind,
            "provider": self.provider,
            "confident": self.confident,
        }
        if self.marker:
            data["marker"] = self.marker
        if self.http_status is not None:
            data["http_status"] = self.http_status
        return data


# --------------------------------------------------------------------- markers
# High-signal: a real widget or a provider's own script/endpoint. These are
# identifiers, not prose, so they do not appear in ordinary article text.
_CAPTCHA_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("g-recaptcha", "recaptcha"),
    ("recaptcha/api.js", "recaptcha"),
    ("google.com/recaptcha", "recaptcha"),
    ("recaptcha.net/recaptcha", "recaptcha"),
    ("hcaptcha.com/1/api.js", "hcaptcha"),
    ("hcaptcha_widget", "hcaptcha"),
    ("data-hcaptcha-sitekey", "hcaptcha"),
    ("challenges.cloudflare.com/turnstile", "turnstile"),
    ("cf-turnstile", "turnstile"),
    ("turnstile.do/turnstile", "turnstile"),
    # PerimeterX / HUMAN "Press & Hold": an interactive widget, so a person
    # can clear it. Its container and script are identifiers, not prose.
    ("px-captcha", "perimeterx"),
    ("captcha-delivery.com", "datadome"),
    ("geo.captcha-delivery.com", "datadome"),
)

# Provider challenge/interstitial scripts. Decisive like a widget identifier,
# but a different situation: there is no puzzle a person solves here, the
# page is gated behind a browser check. Callers need to tell these apart —
# a captcha is something a human can clear; an interstitial is a refusal
# that retrying will not fix.
_CHALLENGE_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("cf_chl_opt", "cloudflare"),
    ("cdn-cgi/challenge-platform", "cloudflare"),
    ("__cf_chl_", "cloudflare"),
    ("_incapsula_resource", "imperva"),
    ("_pxhd", "perimeterx"),
    ("_px3", "perimeterx"),
    ("/px/client/main.min.js", "perimeterx"),
    ("x-kpsdk-ct", "kasada"),
    ("x-kpsdk-cd", "kasada"),
    ("sucuri_cloudproxy", "sucuri"),
    ("token.awswaf.com", "aws-waf"),
    ("challenge.js", "aws-waf"),
)

# Interstitial phrasing. Weaker than widget identifiers because marketing
# copy can contain similar words, so these require corroboration.
_BOT_PHRASES: Tuple[str, ...] = (
    "just a moment",
    "checking your browser before accessing",
    "checking if the site connection is secure",
    "verifying you are human",
    "please enable javascript and cookies to continue",
    "enable javascript and cookies to continue",
    "performing security verification",
    "attention required",
    "ddos protection by",
    "please complete the security check",
    "unusual traffic from your computer network",
    "request blocked by administrative rules",
    "automated access is prohibited",
    # The "prove you are not a robot" family. These are refusals to serve the
    # page until a human acts; IraLens reports them, it does not defeat them.
    "prove you are not a robot",
    "prove you're not a robot",
    "prove that you are not a robot",
    "prove you are human",
    "confirm you are human",
    "confirm you are a human",
    "verify you are a human",
    "verify that you are human",
    "are you a robot",
    "i am not a robot",
    "i'm not a robot",
    "press and hold to confirm",
    "press & hold to confirm",
    "pardon our interruption",
    "please verify you are a human",
    "unusual activity from your",
    "we believe you are using automation tools",
    "access to this page has been denied",
    "complete the captcha",
    "solve the captcha",
)

_PROVIDER_FINGERPRINTS: Tuple[Tuple[str, str], ...] = (
    ("cf-ray", "cloudflare"),
    ("cloudflare", "cloudflare"),
    ("_cfuvid", "cloudflare"),
    ("datadome", "datadome"),
    ("akamai", "akamai"),
    ("reference #", "akamai"),
    ("imperva", "imperva"),
    ("incapsula", "imperva"),
    ("x-datadome", "datadome"),
    ("perimeterx", "perimeterx"),
    ("x-px-", "perimeterx"),
    ("kasada", "kasada"),
    ("x-kpsdk", "kasada"),
    ("sucuri", "sucuri"),
    ("x-sucuri-id", "sucuri"),
    ("awswaf", "aws-waf"),
    ("x-amzn-waf", "aws-waf"),
)

#: Provider *identifiers*: cookie/script/header names that ordinary prose
#: never contains. Their presence is infrastructure evidence anywhere.
_STRONG_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("cf_chl_opt", "cloudflare"),
    ("cdn-cgi/challenge-platform", "cloudflare"),
    ("cdn-cgi/", "cloudflare"),
    ("cf-ray", "cloudflare"),
    ("_cfuvid", "cloudflare"),
    ("_incapsula_resource", "imperva"),
    ("_pxhd", "perimeterx"),
    ("_px3", "perimeterx"),
    ("x-kpsdk", "kasada"),
    ("sucuri_cloudproxy", "sucuri"),
    ("token.awswaf.com", "aws-waf"),
    ("x-amzn-waf", "aws-waf"),
    ("x-sucuri-id", "sucuri"),
    ("x-datadome", "datadome"),
    ("x-px-", "perimeterx"),
)

#: Provider *brand names*: prose says "Cloudflare" when it talks about
#: Cloudflare, so a brand name corroborates only from headers or a thin page —
#: never from the running text of a substantial article.
_BRAND_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("cloudflare", "cloudflare"),
    ("datadome", "datadome"),
    ("akamai", "akamai"),
    ("reference #", "akamai"),
    ("imperva", "imperva"),
    ("incapsula", "imperva"),
    ("perimeterx", "perimeterx"),
    ("kasada", "kasada"),
    ("sucuri", "sucuri"),
    ("awswaf", "aws-waf"),
)

_AUTH_PHRASES: Tuple[str, ...] = (
    "sign in to continue",
    "log in to continue",
    "please log in to view",
    "authentication required",
    "you must be logged in",
    "session has expired",
)

_DENIED_PHRASES: Tuple[str, ...] = (
    "access denied",
    "you don't have permission",
    "you do not have permission",
    "403 forbidden",
    "request blocked",
)

# Reference-id patterns that corroborate a block page ("Ray ID", "Reference #").
_REF_ID_RE = re.compile(
    r"(?:ray\s*id|reference\s*(?:#|id)|incident\s*id|request\s*id)\s*[:#]?\s*[0-9a-f\-]{6,}",
    re.IGNORECASE,
)


def _sample(body: bytes) -> str:
    return (body or b"")[:_SCAN_BYTES].decode("utf-8", errors="ignore").casefold()


def _text_sample(text: str) -> str:
    return (text or "")[:_SCAN_BYTES].casefold()


def _match_any(sample: str, needles: Tuple[str, ...]) -> str:
    for needle in needles:
        if needle in sample:
            return needle
    return ""


# ------------------------------------------------------------- page context
#: Substantial main content: a widget on an otherwise readable page does not
#: make the page a challenge. Same threshold as the browser tier's
#: ``CHALLENGE_PAGE_MAX_TEXT`` (iralens._internal.browser_engine.runtime).
_MAIN_CONTENT_MIN_CHARS = 1000

#: Documentation contexts: code samples, example markup, comments. A marker
#: inside one of these is the page *talking about* challenges — the Wikipedia
#: CAPTCHA article, a docs page with a Turnstile snippet — not serving one.
_DOC_REGION_RE = re.compile(
    r"<pre\b[^>]*>.*?</pre>"
    r"|<code\b[^>]*>.*?</code>"
    r"|<samp\b[^>]*>.*?</samp>"
    r"|<kbd\b[^>]*>.*?</kbd>"
    r"|<tt\b[^>]*>.*?</tt>"
    r"|<var\b[^>]*>.*?</var>"
    r"|<!--.*?-->"
    r"|&lt;[a-zA-Z/][^&]{0,400}?&gt;",
    re.DOTALL,
)

#: Markdown/extracted-text code spans (the browser path feeds markdown).
_MD_CODE_RE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)

#: Anchor tags lose their attributes: an external link to
#: ``developers.google.com/recaptcha`` is a citation, not a widget loading.
_ANCHOR_TAG_RE = re.compile(r"<a\b[^>]*>")

#: Resource loads and inline challenge state: scripts (with bodies), and
#: link/iframe/object/embed tags that *load* something. Canonical/alternate
#: links are metadata, not loads.
_SCRIPT_REGION_RE = re.compile(r"<\s*script\b[^>]*>.*?</\s*script\s*>", re.DOTALL)
_LOAD_TAG_RE = re.compile(
    r"<\s*(?:link|iframe|object|embed)\b(?![^>]*rel\s*=\s*[\"'](?:canonical|alternate))[^>]*>"
)

#: Widget-container attributes on real markup (``class="g-recaptcha"``,
#: ``data-sitekey=...``, ``id="px-captcha"``).
_ATTR_RE = re.compile(r"(?:class|id|data-[\w-]+)\s*=\s*(?:\"[^\"]*\"|'[^']*')")

#: Script/style contents stripped before counting visible text.
_STYLE_REGION_RE = re.compile(r"<\s*(?:script|style)\b[^>]*>.*?</\s*(?:script|style)\s*>",
                              re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

_HTML_RE = re.compile(r"<(?:!doctype|html|head|body|script|div|form|article)\b")

#: A login affordance: the page offers a way to authenticate (an href/action
#: pointing at a login endpoint, or a markdown link to one). RFC prose about
#: authentication has none of these — that is what separates a wall from a
#: document about walls.
_LOGIN_AFFORDANCE_RE = re.compile(
    r"(?:href|src|action)\s*=\s*[\"'][^\"']*(?:login|signin)"
    r"|\]\([^)]*(?:login|signin)"
    r"|(?:login|signin)\.(?:html|php|aspx|do)\b"
)


def _visible_text(html: str) -> str:
    """Visible prose of an HTML sample: tags/scripts stripped, entities read."""
    text = _STYLE_REGION_RE.sub(" ", html)
    text = _TAG_RE.sub(" ", text)
    text = _html.unescape(text)
    return re.sub(r"\s+", " ", text)


def _provider_signal(live: str, header_blob: str, *, rich: bool) -> Tuple[str, bool]:
    """``(provider, hard)`` — infrastructure evidence, not prose mentions.

    Strong identifiers (cookie/script/header names) count anywhere. Brand
    names count only from headers or thin pages: an article that *mentions*
    Cloudflare is not behind Cloudflare's wall.
    """
    for needle, name in _STRONG_MARKERS:
        if needle in live or needle in header_blob:
            return name, True
    for needle, name in _BRAND_MARKERS:
        if needle in header_blob or (needle in live and not rich):
            return name, True
    return "", False


def detect(body: Optional[bytes] = None, *, text: Optional[str] = None,
           http_status: Optional[int] = None,
           headers: Optional[Dict[str, object]] = None) -> ChallengeVerdict:
    """Classify a response as an interstitial, or ``KIND_NONE``.

    ``body`` is the raw response bytes (HTML path); ``text`` is already
    extracted/markdown text (browser path). Supply whichever you have — the
    rendered-text form matters because a challenge page that renders
    successfully must still not be mistaken for content.

    Markers are read *with the page's main content in mind* (R-3): a marker
    inside code samples, example markup, or a citation link is the page
    talking about challenges — the Wikipedia CAPTCHA article, docs that show
    a Turnstile snippet, an RFC about HTTP authentication — not a wall. What
    decides is what the page *hosts*: widget containers, resource loads and
    inline challenge state, or weak phrasing on a page with no substantial
    content. This mirrors the browser tier's rule that a widget on an
    otherwise readable page never blocks the read.
    """
    if body is not None:
        raw = (body or b"")[:_SCAN_BYTES].decode("utf-8", errors="ignore").casefold()
    else:
        raw = (text or "")[:_SCAN_BYTES].casefold()
    if not raw.strip():
        return ChallengeVerdict(http_status=http_status)

    header_blob = " ".join(
        f"{k} {v}" for k, v in (headers or {}).items()
    ).casefold()

    # Contexts: what the page hosts vs. what it merely says. Documentation
    # regions and markdown code spans are excised from both; anchor
    # attributes (external links) are excised from the hosting context.
    no_doc = _MD_CODE_RE.sub(" ", _DOC_REGION_RE.sub(" ", raw))
    if _HTML_RE.search(raw):
        live = _ANCHOR_TAG_RE.sub("<a>", no_doc)
        prose = _visible_text(no_doc)
        machinery = " ".join(
            m.group(0) for m in _SCRIPT_REGION_RE.finditer(live)
        ) + " " + " ".join(m.group(0) for m in _LOAD_TAG_RE.finditer(live)) \
          + " " + " ".join(m.group(0) for m in _ATTR_RE.finditer(live))
    else:
        live = no_doc
        prose = re.sub(r"\s+", " ", no_doc)
        machinery = ""
    rich = len(prose) >= _MAIN_CONTENT_MIN_CHARS

    # 1. A real CAPTCHA widget: decisive when the page hosts it (widget
    #    container, resource load) or when a thin page carries the marker.
    #    A marker merely mentioned by a substantial page is documentation.
    for marker, provider in _CAPTCHA_MARKERS:
        if marker in machinery or (marker in live and not rich):
            return ChallengeVerdict(kind=KIND_CAPTCHA, provider=provider,
                                    marker=marker, http_status=http_status,
                                    confident=True, challenge=True)

    # 2. A provider's own challenge script / inline challenge state. Same
    #    rule, reported as a bot challenge (there is no widget to clear).
    for marker, provider in _CHALLENGE_MARKERS:
        if marker in machinery or (marker in live and not rich):
            return ChallengeVerdict(kind=KIND_BOT_CHALLENGE, provider=provider,
                                    marker=marker, http_status=http_status,
                                    confident=True, challenge=True)

    soft: Optional[ChallengeVerdict] = None

    # 3. Bot-check interstitial phrasing in visible prose. Weak alone: it
    #    needs a hard second signal — refusing status, reference id, or
    #    provider infrastructure. A brand name in prose is not one.
    phrase = _match_any(prose, _BOT_PHRASES)
    if phrase:
        provider, hard = _provider_signal(live, header_blob, rich=rich)
        hard = hard or bool(_REF_ID_RE.search(live)) or http_status in (403, 429, 503)
        if hard:
            return ChallengeVerdict(kind=KIND_BOT_CHALLENGE, provider=provider,
                                    marker=phrase, http_status=http_status,
                                    confident=True, challenge=True)
        soft = ChallengeVerdict(kind=KIND_BOT_CHALLENGE, provider=provider,
                                marker=phrase, http_status=http_status,
                                confident=False, challenge=True)

    # 4. Authentication wall. The page must *offer* authentication (401, or
    #    a login affordance) — an RFC that merely discusses authentication
    #    has neither, and is content.
    auth = _match_any(prose, _AUTH_PHRASES)
    # The affordance check reads `no_doc` (anchor hrefs intact): `href="/login"`
    # is how a page offers authentication — while `live` drops anchor attrs so
    # a citation link cannot masquerade as hosted challenge machinery.
    if auth and (http_status == 401 or _LOGIN_AFFORDANCE_RE.search(no_doc)):
        verdict = ChallengeVerdict(kind=KIND_AUTH_REQUIRED, marker=auth,
                                   http_status=http_status,
                                   confident=(http_status == 401 or not rich),
                                   challenge=True)
        return verdict if verdict.confident else (soft or verdict)

    # 5. Access denied. Only with a refusing status or provider/ref evidence,
    #    so an article that merely quotes "access denied" is not misread.
    denied = _match_any(prose, _DENIED_PHRASES)
    if denied:
        provider, hard = _provider_signal(live, header_blob, rich=rich)
        hard = hard or bool(_REF_ID_RE.search(live)) or http_status in (401, 403)
        if hard:
            return ChallengeVerdict(kind=KIND_ACCESS_DENIED, provider=provider,
                                    marker=denied, http_status=http_status,
                                    confident=True, challenge=True)

    return soft or ChallengeVerdict(http_status=http_status)


#: Status codes that mean "a human or different credentials are needed", not
#: "try again with another transport".
VERIFICATION_STATUSES = frozenset({401, 403})


def is_verification_status(status: Optional[int]) -> bool:
    """Whether a status code should be reported as verification-required."""
    return status in VERIFICATION_STATUSES


__all__ = [
    "ChallengeVerdict",
    "KIND_ACCESS_DENIED",
    "KIND_AUTH_REQUIRED",
    "KIND_BOT_CHALLENGE",
    "KIND_CAPTCHA",
    "KIND_NONE",
    "detect",
    "is_verification_status",
]
