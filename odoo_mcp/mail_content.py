"""Content checks for mail template fields written through the MCP.

Templates end up in mail sent to customers, and AI clients may draft them from untrusted text,
so the MCP refuses content that has no place in an email and reports content worth a human look:

- Refused (``unsafe_content``): active elements (scripts, frames, embedded objects, forms, base,
  meta and link tags), event-handler attributes (also QWeb ``t-att-on*``/``t-attf-on*``), and
  ``javascript:``, ``vbscript:`` or ``data:text/html`` URLs.
- Reported as warnings, never refused: images or CSS loaded from other hosts (they can track
  opens), dynamic expressions that Odoo evaluates when it renders the template (QWeb directives,
  ``{{ }}`` and legacy ``${ }`` placeholders), and unescaped QWeb output (``t-raw``).

Odoo still decides who may save dynamic content (``mail.group_mail_template_editor``) and renders
it in its own sandbox; these checks only add a first, explicit layer.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

BLOCKED_TAGS = frozenset({"script", "iframe", "frame", "frameset", "object", "embed", "applet",
                          "base", "meta", "form", "link"})
URL_ATTRIBUTES = frozenset({"href", "src", "action", "formaction", "background", "poster", "xlink:href",
                            "data", "srcset"})
EXTERNAL_IMAGE_ATTRIBUTES = frozenset({"src", "background", "srcset", "poster"})
UNSAFE_SCHEMES = re.compile(r"^\s*(javascript|vbscript|data\s*:\s*text/html)", re.IGNORECASE)
# Control characters and whitespace browsers ignore inside a scheme ("java\tscript:").
SCHEME_NOISE = re.compile(r"[\x00-\x20]+")
CSS_URL = re.compile(r"url\(\s*['\"]?\s*((?:https?:)?//[^'\")\s]+)", re.IGNORECASE)
INLINE_EXPRESSION = re.compile(r"\{\{.*?\}\}|\$\{.*?\}", re.DOTALL)
TEXT_FIELDS = ("subject", "email_from", "email_to", "email_cc", "reply_to", "lang", "name")


class TemplateContentError(ValueError):
    """Validation error with a stable ``code`` (also the message prefix)."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _host(url: str) -> str | None:
    """Host of an absolute or protocol-relative http(s) URL; None for anything local."""
    value = url.strip()
    if value.startswith("//"):
        value = "https:" + value
    parts = urlsplit(value)
    if parts.scheme.lower() in {"http", "https"} and parts.hostname:
        return parts.hostname.lower()
    return None


class _BodyScanner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.unsafe: list[str] = []
        self.external_hosts: set[str] = set()
        self.directives: set[str] = set()
        self.raw_output = False
        self._in_style = False

    def _check_attribute(self, tag: str, name: str, value: str) -> None:
        if name.startswith("on") or re.match(r"t-att(f)?-on", name):
            self.unsafe.append(f"event handler attribute {name!r} on <{tag}>")
        if name.startswith("t-"):
            directive = name
            for prefix in ("t-attf-", "t-att-"):
                if name.startswith(prefix):
                    directive = prefix + "*"
                    break
            self.directives.add(directive)
            if name == "t-raw":
                self.raw_output = True
        target = name[len("t-attf-"):] if name.startswith("t-attf-") else name
        if target in URL_ATTRIBUTES:
            for candidate in (value.split(",") if target == "srcset" else [value]):
                if UNSAFE_SCHEMES.match(SCHEME_NOISE.sub("", candidate)):
                    self.unsafe.append(f"{target}={candidate.strip()[:40]!r} on <{tag}>")
                host = _host(candidate.strip().split(" ")[0]) if candidate.strip() else None
                if host and (target in EXTERNAL_IMAGE_ATTRIBUTES and tag != "a"):
                    self.external_hosts.add(host)
        if name == "style":
            self._check_css(value)

    def _check_css(self, css: str) -> None:
        if re.search(r"expression\s*\(|javascript\s*:", css, re.IGNORECASE):
            self.unsafe.append("script inside CSS")
        for url in CSS_URL.findall(css):
            host = _host(url)
            if host:
                self.external_hosts.add(host)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in BLOCKED_TAGS:
            self.unsafe.append(f"<{tag}> element")
        for name, value in attrs:
            self._check_attribute(tag, name.lower(), value or "")
        self._in_style = tag == "style"

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._check_css(data)


def check_template_content(values: dict[str, Any]) -> list[dict[str, Any]]:
    """Raise TemplateContentError for unsafe body content; return warnings for the rest.

    ``values`` holds the template fields about to be written (body_html and the text fields).
    Each warning is ``{"code", "field", "detail"}``, plus ``hosts`` for external images.
    """
    warnings: list[dict[str, Any]] = []
    body = values.get("body_html")
    if isinstance(body, str) and body:
        scanner = _BodyScanner()
        scanner.feed(body)
        scanner.close()
        if scanner.unsafe:
            found = "; ".join(dict.fromkeys(scanner.unsafe))
            raise TemplateContentError(
                "unsafe_content",
                f"body_html contains content that is not allowed in an email template: {found}. "
                "Remove it; nothing was written.",
            )
        if scanner.external_hosts:
            hosts = sorted(scanner.external_hosts)
            warnings.append({"code": "external_image", "field": "body_html", "hosts": hosts,
                             "detail": "Images or CSS load from other hosts when the mail is opened, "
                                       "which can track recipients: " + ", ".join(hosts)})
        expressions = INLINE_EXPRESSION.findall(body)
        if scanner.directives or expressions:
            names = sorted(scanner.directives) + (["{{ }}"] if expressions else [])
            warnings.append({"code": "dynamic_expression", "field": "body_html",
                             "detail": "Odoo evaluates these when it renders the template; review "
                                       "them before the template sends mail: " + ", ".join(names)})
        if scanner.raw_output:
            warnings.append({"code": "unescaped_output", "field": "body_html",
                             "detail": "t-raw writes its value without HTML escaping; prefer t-out."})
    for field in TEXT_FIELDS:
        value = values.get(field)
        if isinstance(value, str) and INLINE_EXPRESSION.search(value):
            warnings.append({"code": "dynamic_expression", "field": field,
                             "detail": "Odoo evaluates the {{ }} placeholders in this field when it "
                                       "renders the template; review them before it sends mail."})
    return warnings
