"""A logo under every email the native providers send.

Off by default: email goes out as plain text. With
``channels.email.signature.logo`` set, Gmail, Microsoft 365 and SMTP send
each email as HTML, with the logo embedded in the message itself (an inline
``cid:`` image), so it shows without the recipient allowing remote images.
Gmail and SMTP also carry the same plain text as the HTML's alternative.

The words are the ones Sellbird wrote, unchanged: the HTML is that text,
escaped, with its paragraphs and line breaks kept and its web addresses made
clickable. The pre-send gate checks that text, so the only link the HTML adds
is the logo's own ``link``, which you set.

A logo that's missing, too big or not an image never lets an email go out
without it: the sender holds the outbox (``signature_problem``) and the
providers refuse to send (``SignatureError``).
"""

import hashlib
import html
import re
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

from sellbird.paths import PROJECT_ROOT

# Bigger images hurt deliverability, and a logo never needs more.
MAX_LOGO_BYTES = 100_000
MAX_LOGO_PIXELS = 20_000

_URL = re.compile(r"https?://[!#-;=?-~]+")   # printable ASCII except space, " < >
_URL_TRAILING = ".,;:!?)]}'"


class SignatureError(ValueError):
    pass


@dataclass(frozen=True)
class Signature:
    data: bytes
    mime: str             # image/png, image/jpeg or image/gif
    filename: str
    content_id: str       # the src="cid:..." the HTML points at
    width: int
    height: int
    alt: str
    link: str
    direction: str        # rtl, ltr or auto


def _settings(config):
    email = getattr(getattr(config, "channels", None), "email", None)
    return getattr(email, "signature", None)


def load_signature(config) -> Signature | None:
    """The configured signature, or None when there isn't one. Raises
    SignatureError when there is one but its logo can't be used."""
    settings = _settings(config)
    logo = (getattr(settings, "logo", "") or "").strip()
    if not logo:
        return None
    try:
        path = Path(logo).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        size = path.stat().st_size
        if size > MAX_LOGO_BYTES:
            raise SignatureError(
                f"logo {path.name} is {size // 1000} KB; keep it under "
                f"{MAX_LOGO_BYTES // 1000} KB")
        data = path.read_bytes()
    except FileNotFoundError:
        raise SignatureError(f"logo file not found: {path}") from None
    except (OSError, RuntimeError, ValueError) as e:   # ~nouser, a NUL in the path
        raise SignatureError(f"logo file can't be read: {logo} ({e})") from None
    mime = _image_type(data)
    if not mime:
        raise SignatureError(f"logo {path.name} isn't a PNG, JPEG or GIF image")
    width = int(getattr(settings, "width", 120) or 120)
    size_px = _image_size(data, mime)
    # A header with no usable size is a corrupt file, which would show as a
    # broken image in every email.
    if not size_px or not all(0 < n <= MAX_LOGO_PIXELS for n in size_px):
        raise SignatureError(f"logo {path.name} is a damaged image")
    height = round(width * size_px[1] / size_px[0])
    company = getattr(getattr(config, "persona", None), "company", "") or ""
    return Signature(
        data=data,
        mime=mime,
        filename=path.name,
        content_id=f"logo-{hashlib.sha256(data).hexdigest()[:16]}",
        width=width,
        height=height,
        alt=(getattr(settings, "alt", "") or company or "logo").strip(),
        link=(getattr(settings, "link", "") or "").strip(),
        direction=(getattr(settings, "direction", "") or "auto").strip().lower(),
    )


def signature_problem(config) -> str:
    """Why the configured signature can't be used, or "" when it can (or
    when there's none)."""
    try:
        load_signature(config)
    except SignatureError as e:
        return str(e)
    return ""


def footer_box_lines(config, body: str) -> list[str]:
    """The address and opt-out lines to draw as a box under this email, or
    [] (leave them as plain text). Only when ``compliance.footer_style`` is
    "box" and the body really ends with those lines, as the sender leaves it
    for cold email. Replies carry no footer, so they never get a box."""
    from sellbird.config import compliance_footer_lines, compliance_of
    if getattr(compliance_of(config), "footer_style", "plain") != "box":
        return []
    lines = compliance_footer_lines(config)
    if lines and _split_footer(body, lines) is not None:
        return lines
    return []


def _split_footer(body: str, lines: list[str]) -> str | None:
    """The body without its footer, or None when it doesn't end with it."""
    text = body.replace("\r\n", "\n").rstrip()
    footer = "\n".join(lines)
    if not text.endswith(footer):
        return None
    return text[: len(text) - len(footer)].rstrip()


def _footer_box(lines: list[str]) -> str:
    """A small grey box: muted, smaller text, the same words as the plain
    footer. A table, because Outlook's desktop renderer ignores padding and
    background on a div. No links are added, so the pre-send gate's view of
    the email (its text) is still the whole story."""
    rows = "\n".join(
        f'<p style="margin:0 0 6px 0">{html.escape(line, quote=False)}</p>' for line in lines
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin-top:28px"><tr>'
        '<td bgcolor="#f3f4f6" style="background:#f3f4f6;padding:16px 20px;border-radius:4px;'
        'font-family:Arial,Helvetica,sans-serif;font-size:12px;line-height:1.5;color:#6b7280">\n'
        f"{rows}\n</td></tr></table>"
    )


def render_html(body: str, sig: Signature | None, footer: list[str] | tuple[str, ...] = ()) -> str:
    """The email as HTML: Sellbird's text, then the logo (when there is one),
    then the footer lines in a box (when ``footer`` is given; the body must
    end with them, and they're drawn once, in the box)."""
    box = ""
    if footer:
        rest = _split_footer(body, list(footer))
        if rest is not None:
            body, box = rest, _footer_box(list(footer))
    paragraphs = [p for p in re.split(r"\n[ \t]*\n", body.replace("\r\n", "\n").strip()) if p.strip()]
    text = "\n".join(
        f'<p style="margin:0 0 1em 0">{_paragraph(p)}</p>' for p in paragraphs
    )
    logo = ""
    if sig is not None:
        img = (
            f'<img src="cid:{sig.content_id}" width="{sig.width}" height="{sig.height}" '
            f'alt="{html.escape(sig.alt)}" '
            f'style="display:block;border:0;width:{sig.width}px;height:auto">'
        )
        if sig.link:
            img = f'<a href="{html.escape(sig.link)}">{img}</a>'
        logo = f'<div style="margin-top:1.5em">{img}</div>\n'
    direction_setting = sig.direction if sig is not None else "auto"
    if direction_setting == "auto":
        direction = 'dir="auto"'
    else:
        # Outlook's desktop renderer ignores dir="auto" and reads the style.
        align = "right" if direction_setting == "rtl" else "left"
        direction = f'dir="{direction_setting}" style="direction:{direction_setting};text-align:{align}"'
    return (
        '<!DOCTYPE html>\n<html><head><meta charset="utf-8"></head><body>\n'
        f'<div {direction}>\n'
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5">\n'
        f"{text}\n"
        f"{logo}"
        f"{box}\n"
        "</div>\n</div>\n</body></html>\n"
    )


def set_body(msg: EmailMessage, body: str, sig: Signature | None,
             footer: list[str] | tuple[str, ...] = ()):
    """Plain text alone, or HTML as well: plain text plus an HTML alternative
    carrying the logo as an inline image and/or the footer box."""
    msg.set_content(body)
    if sig is None and not footer:
        return
    msg.add_alternative(render_html(body, sig, footer), subtype="html")
    if sig is None:
        return
    maintype, subtype = sig.mime.split("/")
    msg.get_payload()[-1].add_related(
        sig.data, maintype=maintype, subtype=subtype,
        cid=f"<{sig.content_id}>", filename=sig.filename, disposition="inline",
    )


def _paragraph(text: str) -> str:
    out, pos = [], 0
    for m in _URL.finditer(text):
        url = m.group(0).rstrip(_URL_TRAILING)
        if len(url) <= len("https://"):
            continue
        out.append(html.escape(text[pos:m.start()], quote=False))
        out.append(f'<a href="{html.escape(url)}">{html.escape(url, quote=False)}</a>')
        pos = m.start() + len(url)
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out).replace("\n", "<br>\n")


def _image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def _image_size(data: bytes, mime: str) -> tuple[int, int] | None:
    """(width, height) from the image's header, or None."""
    if mime == "image/png" and len(data) >= 24 and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if mime == "image/gif" and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if mime == "image/jpeg":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            length = int.from_bytes(data[i + 2:i + 4], "big")
            # Start-of-frame markers carry the size; C4, C8 and CC don't.
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + length
    return None
