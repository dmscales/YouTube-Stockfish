"""Pull publicly listed emails and links out of text and HTML."""

from __future__ import annotations

import html as htmllib
import re
import urllib.parse

EMAIL_RE = re.compile(r"(?<![\w.+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24})(?![\w-])")
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'()\[\]{}]+", re.I)

# name [at] domain [dot] com, name(at)domain(dot)com, name {at} domain . com
_BRACKET_AT = re.compile(r"\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*", re.I)
_BRACKET_DOT = re.compile(r"\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*", re.I)
# name at domain dot com (only when it has the full shape, so "look at this" is untouched)
_PLAIN_OBF = re.compile(
    r"\b([A-Za-z0-9._%+-]+)\s+(?:at|AT)\s+([A-Za-z0-9-]+(?:\s+(?:dot|DOT)\s+[A-Za-z0-9-]+)*\s+(?:dot|DOT)\s+[A-Za-z]{2,24})\b"
)

_PLAIN_TLDS = {"com", "net", "org", "io", "co", "uk", "ca", "au", "de", "fr", "es", "it", "nl", "us", "me",
               "tv", "gg", "ai", "app", "agency", "media", "studio", "info", "biz", "in", "nz", "ie", "eu"}
_STOPWORDS = {"this", "that", "the", "it", "my", "our", "your", "me", "us", "them", "him", "her", "home",
              "least", "all", "first", "once", "which", "what", "a", "an", "look", "aim", "best", "last"}

_JUNK_EMAIL_DOMAINS = {
    "example.com", "example.org", "domain.com", "email.com", "yourdomain.com", "yoursite.com",
    "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "sentry.wixpress.com",
}
# Addresses that belong to a platform or a machine, never to the creator: meeting IDs, and the
# support inboxes of the course/community/store/hosting services creators link to.
_SYSTEM_EMAIL_DOMAINS = {
    "gbl.spaces", "teams.microsoft.com", "microsoft.com", "zoom.us", "calendar.google.com", "google.com",
    "reply.github.com", "github.com", "amazon.com", "amazonaws.com", "amazon.co.uk", "skool.com", "kajabi.com",
    "teachable.com", "thinkific.com", "gumroad.com", "stan.store", "linktr.ee", "beacons.ai", "shopify.com",
    "squarespace.com", "wix.com", "wordpress.com", "wordpress.org", "godaddy.com", "mailchimp.com",
    "convertkit.com", "kit.com", "hubspot.com", "calendly.com", "apple.com", "stripe.com", "paypal.com",
    "cloudflare.com", "clickfunnels.com", "gohighlevel.com", "leadconnectorhq.com", "msgsndr.com",
    "systeme.io", "podia.com", "circle.so", "patreon.com", "youtube.com", "tiktok.com", "instagram.com",
    "facebook.com", "meta.com", "fb.com", "x.com", "twitter.com", "discord.com", "spotify.com", "webflow.com",
    "carrd.co", "typeform.com", "jotform.com", "zendesk.com", "intercom.io", "substack.com", "ghost.io",
    "samcart.com", "thrivecart.com", "kartra.com", "linkedin.com", "pinterest.com", "reddit.com",
}
FREEMAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
            "me.com", "protonmail.com", "proton.me", "aol.com", "gmx.com", "zoho.com", "mail.com", "pm.me"}
# Redirectors: follow them, then judge the page they land on.
SHORTENERS = {"bit.ly", "tinyurl.com", "geni.us", "rebrand.ly", "t.co", "ow.ly", "buff.ly", "lnkd.in",
              "shorturl.at", "cutt.ly", "rb.gy", "tiny.cc", "is.gd", "s.id", "bitly.com", "linkin.bio"}
_JUNK_EMAIL_LOCALS = {"you", "your", "name", "yourname", "email", "user", "username", "someone"}
_FILE_TLDS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "css", "js", "ico", "mp4", "avif"}

# Links that never have the creator's email on them (or forbid scraping).
SKIP_DOMAINS = {
    "youtube.com", "youtu.be", "google.com", "goo.gl", "instagram.com", "tiktok.com", "twitter.com",
    "x.com", "facebook.com", "fb.me", "fb.com", "discord.gg", "discord.com", "twitch.tv", "patreon.com",
    "reddit.com", "pinterest.com", "snapchat.com", "threads.net", "spotify.com", "apple.com",
    "amazon.com", "amzn.to", "amzn.eu", "linkedin.com", "t.me", "whatsapp.com", "wa.me", "paypal.me",
    "paypal.com", "microsoft.com", "zoom.us", "calendly.com", "ko-fi.com", "buymeacoffee.com", "gofundme.com", "skool.com", "onlyfans.com",
}
SOCIAL_LABELS = {
    "instagram.com": "instagram", "tiktok.com": "tiktok", "twitter.com": "x", "x.com": "x",
    "facebook.com": "facebook", "linkedin.com": "linkedin", "twitch.tv": "twitch",
    "patreon.com": "patreon", "discord.gg": "discord", "discord.com": "discord", "threads.net": "threads",
}
# Link-in-bio pages: often list a mailto. Fetch just that one page.
LINK_IN_BIO = {"linktr.ee", "beacons.ai", "stan.store", "hoo.be", "bio.link", "campsite.bio", "carrd.co", "lnk.bio", "koji.to"}

_BUSINESS_HINTS = ("business", "collab", "partner", "sponsor", "booking", "book", "inquir", "enquir",
                   "contact", "hello", "hi@", "media", "press", "brand", "mgmt", "management", "team", "work")
_LOW_VALUE_HINTS = ("noreply", "no-reply", "donotreply", "support@", "privacy", "abuse", "webmaster", "postmaster", "dmca", "legal")


def deobfuscate(text: str) -> str:
    text = _BRACKET_AT.sub("@", text)
    text = _BRACKET_DOT.sub(".", text)

    def plain(m: re.Match) -> str:
        labels = re.split(r"\s+(?:dot|DOT)\s+", m.group(2))
        if labels[-1].lower() not in _PLAIN_TLDS or labels[0].lower() in _STOPWORDS or m.group(1).lower() in _STOPWORDS:
            return m.group(0)  # prose like "look at this dot com", leave alone
        return f"{m.group(1)}@{'.'.join(labels)}"

    return _PLAIN_OBF.sub(plain, text)


def _valid_email(email: str) -> bool:
    local, _, domain = email.lower().rpartition("@")
    if not local or not domain:
        return False
    if domain in _JUNK_EMAIL_DOMAINS or local in _JUNK_EMAIL_LOCALS:
        return False
    if domain.rsplit(".", 1)[-1] in _FILE_TLDS:  # e.g. logo@2x.png
        return False
    if re.fullmatch(r"[0-9a-f]{24,}", local):  # tracking hashes
        return False
    if re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}", local) or len(local) > 40:  # meeting/system IDs
        return False
    if any(domain == d or domain.endswith("." + d) for d in _SYSTEM_EMAIL_DOMAINS):
        return False
    return len(email) <= 254


_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")


def _unescape_js(text: str) -> str:
    """Page source often has JSON-escaped text: "\u003ehelp@site.com" must read ">help@site.com"."""
    return _ESCAPE_RE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), text)


def find_emails(text: str) -> list[str]:
    """Emails in plain text, including common obfuscations. Order kept, deduped (case-insensitive)."""
    if not text:
        return []
    text = htmllib.unescape(_unescape_js(text))
    found: list[str] = []
    seen: set[str] = set()
    for candidate in EMAIL_RE.findall(text) + EMAIL_RE.findall(deobfuscate(text)):
        email = candidate.strip(".").lower()
        email = re.sub(r"^(?:u00[0-9a-f]{2})+", "", email)  # escape whose backslash was already stripped
        if email not in seen and _valid_email(email):
            seen.add(email)
            found.append(email)
    return found


def _decode_cfemail(hexstr: str) -> str:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i : i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def find_emails_in_html(page: str) -> list[str]:
    parts = [page]
    parts += [urllib.parse.unquote(m) for m in re.findall(r"mailto:([^\"'?>\s]+)", page, re.I)]
    parts += [_decode_cfemail(h) for h in re.findall(r"data-cfemail=[\"']([0-9a-fA-F]+)[\"']", page)]
    parts.append(re.sub(r"<[^>]+>", " ", page))  # visible text, for obfuscated forms split by tags
    return find_emails("\n".join(parts))


def find_urls(text: str) -> list[str]:
    out, seen = [], set()
    for u in URL_RE.findall(text or ""):
        u = u.rstrip(".,;:!?")
        if u.lower().startswith("www."):
            u = "https://" + u
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def domain_of(url: str) -> str:
    host = urllib.parse.urlparse(url).hostname or ""
    return host.lower().removeprefix("www.").removeprefix("m.")


_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}


def registrable_domain(host_or_url: str) -> str:
    """shop.solohouseflipper.com -> solohouseflipper.com; foo.co.uk -> foo.co.uk (good-enough heuristic)."""
    host = domain_of(host_or_url) if "/" in host_or_url else host_or_url.lower().removeprefix("www.")
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_platform_email(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in _SYSTEM_EMAIL_DOMAINS)


def _matches(host: str, domains: set[str]) -> str | None:
    for d in domains:
        if host == d or host.endswith("." + d):
            return d
    return None


def classify_links(urls: list[str]) -> tuple[list[str], dict[str, str]]:
    """Split links into crawlable websites (own sites + link-in-bio pages) and known socials."""
    websites: list[str] = []
    socials: dict[str, str] = {}
    seen_hosts: set[str] = set()
    for u in urls:
        host = domain_of(u)
        if not host:
            continue
        social = _matches(host, set(SOCIAL_LABELS))
        if social:
            socials.setdefault(SOCIAL_LABELS[social], u)
            continue
        if _matches(host, SKIP_DOMAINS):
            continue
        site = host if _matches(host, LINK_IN_BIO | SHORTENERS) else registrable_domain(host)
        key = u if _matches(host, SHORTENERS) else site
        if key in seen_hosts:
            continue  # several links to the same site: crawl it once
        seen_hosts.add(key)
        websites.append(u)
    # Own domains before link-in-bio pages.
    websites.sort(key=lambda u: _matches(domain_of(u), LINK_IN_BIO) is not None)
    return websites, socials


def rank_emails(emails: list[str], website_domains: list[str] | None = None) -> list[str]:
    """Best outreach address first: business-looking, on the creator's own domain, not no-reply."""
    own = {d.lower() for d in (website_domains or [])}

    def score(e: str) -> int:
        s = 0
        domain = e.rsplit("@", 1)[-1]
        if any(h in e for h in _BUSINESS_HINTS):
            s += 3
        if domain in own:
            s += 2
        if any(h in e for h in _LOW_VALUE_HINTS):
            s -= 5
        return s

    return sorted(emails, key=score, reverse=True)


_OFFER_DOMAINS = {
    "skool.com": "paid community (Skool)", "circle.so": "community (Circle)", "kajabi.com": "online course",
    "teachable.com": "online course", "thinkific.com": "online course", "podia.com": "digital products",
    "gumroad.com": "digital products", "stan.store": "digital products", "calendly.com": "booked calls",
    "patreon.com": "Patreon", "shopify.com": "merch/store", "myshopify.com": "merch/store",
    "substack.com": "newsletter", "beehiiv.com": "newsletter", "convertkit.com": "newsletter",
    "amzn.to": "Amazon affiliate", "amazon.com": "Amazon affiliate", "geni.us": "affiliate links",
}
_OFFER_WORDS = [
    (r"\b(course|masterclass|academy|bootcamp|program)\b", "course/program"),
    (r"\b(coaching|mentorship|1[- ]on[- ]1|one[- ]on[- ]one|work with me|book a call|strategy call)\b", "coaching/calls"),
    (r"\b(community|mastermind|membership|skool|discord)\b", "community"),
    (r"\b(newsletter|subscribe to my email)\b", "newsletter"),
    (r"\b(merch|store|shop)\b", "merch/store"),
    (r"\b(agency|done[- ]for[- ]you|our services|consultation|free quote)\b", "services/agency"),
    (r"\b(sponsored by|this video is sponsored|use code|promo code|#ad\b|affiliate)", "sponsors/affiliates"),
]


def detect_offers(urls: list[str], texts: list[str]) -> list[str]:
    """Rough read on how the channel makes money, from the links and words it uses."""
    found: list[str] = []
    for u in urls:
        d = _matches(domain_of(u), set(_OFFER_DOMAINS))
        if d and _OFFER_DOMAINS[d] not in found:
            found.append(_OFFER_DOMAINS[d])
    blob = " ".join(texts).lower()
    for pattern, label in _OFFER_WORDS:
        if label not in found and re.search(pattern, blob):
            found.append(label)
    return found
