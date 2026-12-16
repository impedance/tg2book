"""Shared offline-reading text checks for the private reader publication path.

The helpers here are intentionally small and dependency-free so both the
Markdown renderer and the offline EPUB preflight use the same rules.  They
identify web/email references in visible text without touching ordinary
numbers, versions, filenames or repository identifiers.
"""
import html
import re


class OfflineContentError(ValueError):
    """External content cannot be removed without losing essential substance."""


_BLOCKED_EXTENSIONS = {
    "py", "pyc", "pyo", "md", "markdown", "rst", "txt", "json", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "env", "csv", "tsv", "xml", "xsl", "xslt",
    "html", "htm", "xhtml", "css", "scss", "sass", "less", "js", "mjs", "cjs",
    "ts", "jsx", "tsx", "go", "rs", "c", "cc", "cpp", "cxx", "h", "hh", "hpp",
    "java", "kt", "kts", "scala", "rb", "php", "pl", "lua", "sql", "sh", "bash",
    "zsh", "fish", "ps1", "bat", "cmd", "lock", "log", "diff", "patch", "bak",
    "tmp", "epub", "mobi", "azw", "azw3", "pdf", "doc", "docx", "xls", "xlsx",
    "ppt", "pptx", "odt", "ods", "odp", "rtf", "png", "jpg", "jpeg", "gif",
    "svg", "webp", "bmp", "ico", "tif", "tiff", "mp3", "mp4", "wav", "ogg",
    "opus", "webm", "mkv", "avi", "mov", "zip", "tar", "gz", "tgz", "bz2",
    "xz", "7z", "rar", "jar", "bin", "exe", "dll", "so", "dmg", "iso", "img",
    "ttf", "otf", "woff", "woff2", "eot", "db", "sqlite", "sqlite3", "wasm",
    "map", "ncx", "opf", "properties", "service", "gitignore", "dockerignore",
    "asc", "sig", "sha", "sha256", "sum", "listing", "out", "orig", "rej",
}

_KNOWN_TLDS = {
    "com", "net", "org", "info", "biz", "edu", "gov", "mil", "int", "ru", "su",
    "by", "ua", "kz", "uz", "kg", "ge", "am", "az", "md", "lv", "lt", "ee", "pl",
    "de", "fr", "uk", "us", "ca", "au", "jp", "cn", "in", "br", "it", "es", "nl",
    "se", "no", "fi", "dk", "ch", "at", "cz", "sk", "hu", "ro", "bg", "gr", "tr",
    "il", "ae", "sa", "za", "mx", "ar", "cl", "kr", "tw", "hk", "sg", "id", "my",
    "th", "vn", "ph", "nz", "ie", "pt", "be", "eu", "io", "dev", "app", "ai",
    "co", "me", "tv", "online", "site", "store", "cloud", "tech", "digital",
    "media", "news", "blog", "page", "xyz", "top", "club", "life", "world",
    "today", "space", "link", "click", "email", "live", "studio", "agency",
    "company", "services", "solutions", "systems", "software", "tools",
    "network", "group", "team", "work", "center", "academy", "school",
    "institute", "university", "travel", "jobs", "museum", "name", "mobi",
    "asia", "tel", "post", "cat", "test", "example", "invalid", "local",
    "localhost", "onion", "рф",
}

_LABEL = r"[A-Za-zА-Яа-яЁё0-9](?:[A-Za-zА-Яа-яЁё0-9-]{0,61}[A-Za-zА-Яа-яЁё0-9])?"
_DOMAIN_CANDIDATE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9_@./-])"
    rf"({_LABEL}(?:\.{_LABEL})+)"
    r"(?::\d{1,5})?(/[^\s<>\"'`]*)?",
    re.IGNORECASE,
)
_URL_SCHEME = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:https?|ftps?|sftp|ssh|git|irc|ws|wss)://[^\s<>\"'`]+"
)
_MAILTO = re.compile(r"(?i)(?<![\w.])(?:mailto|tel|sms):[^\s<>\"'`]+")
_EMAIL = re.compile(
    r"(?i)(?<![\w.+-])[A-Za-zА-Яа-яЁё0-9._%+-]+@"
    r"[A-Za-zА-Яа-яЁё0-9-]+(?:\.[A-Za-zА-Яа-яЁё0-9-]+)+(?![\w-])"
)
_PROTOCOL_RELATIVE = re.compile(
    r"(?<![\w:])//[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?::\d{1,5})?(?:/[^\s<>\"'`]*)?"
)


def _trim_reference(text, start, end):
    while end > start and text[end - 1] in ".,;:!?":
        end -= 1
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while end > start and text[end - 1] == closing:
            if text[start:end].count(closing) > text[start:end].count(opening):
                end -= 1
            else:
                break
    return start, end


def _domain_is_reference(text, match):
    raw = match.group(0)
    host = re.split(r"[:/]", raw, 1)[0].rstrip(".")
    labels = host.split(".")
    if len(labels) < 2 or any(not label for label in labels):
        return False
    if all(label.isdigit() for label in labels):
        return False
    tld = labels[-1].lower()
    if tld in _BLOCKED_EXTENSIONS:
        return False
    if not re.fullmatch(r"[a-z]{2,24}|xn--[a-z0-9-]{2,59}|рф", tld, re.IGNORECASE):
        return False
    if tld in _KNOWN_TLDS:
        return True
    # Explicitly shaped web references (www host, port or path) are accepted
    # even for a new TLD; bare ambiguous file-like tokens are preserved.
    return raw.lower().startswith("www.") or "/" in raw or ":" in raw


def external_reference_spans(text):
    """Return merged (start, end) spans of web/email references in text."""
    spans = []
    for pattern in (_URL_SCHEME, _MAILTO, _EMAIL, _PROTOCOL_RELATIVE):
        for match in pattern.finditer(text):
            start, end = _trim_reference(text, match.start(), match.end())
            if end > start:
                spans.append((start, end))
    for match in _DOMAIN_CANDIDATE.finditer(text):
        if _domain_is_reference(text, match):
            start, end = _trim_reference(text, match.start(), match.end())
            if end > start:
                spans.append((start, end))
    if not spans:
        return []
    spans.sort()
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
            continue
        # Merge a host/domain span immediately following a scheme span.
        if merged and start <= merged[-1][1] + 3 and text[merged[-1][1]:start] == "://":
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            continue
        merged.append((start, end))
    return merged


def contains_external_reference(text):
    """True when visible text contains a URL, bare domain or email address."""
    return bool(external_reference_spans(text))


def _defang_reference(value):
    """Keep a reference readable but unclickable/unambiguous as plain text."""
    marker = "\x00"
    value = value.replace("://", marker)
    value = value.replace(":", "[:]").replace(".", "[.]").replace("@", "[@]")
    return value.replace(marker, "[://]")


def strip_external_references(text):
    """Defang external web/email references instead of deleting them.

    Returns (value, count). Product names such as ASP.NET or Sentry.io and
    address-dependent prose keep their literal notation in a non-clickable
    form, so offline output never silently drops meaningful identifiers.
    """
    if not text:
        return text, 0
    spans = external_reference_spans(text)
    if not spans:
        return text, 0
    parts = []
    position = 0
    changed = 0
    for start, end in spans:
        if start < position:
            continue
        parts.append(text[position:start])
        parts.append(_defang_reference(text[start:end]))
        position = end
        changed += 1
    parts.append(text[position:])
    return "".join(parts), changed


def _without_reference_spans(text):
    spans = external_reference_spans(text)
    if not spans:
        return text
    parts = []
    position = 0
    for start, end in spans:
        if start < position:
            continue
        parts.append(text[position:start])
        position = end
    parts.append(text[position:])
    return "".join(parts)


def has_substantive_text(text):
    """Whether text carries letters or digits outside external references."""
    cleaned = _without_reference_spans(html.unescape(text or ""))
    return any(character.isalnum() for character in cleaned)
