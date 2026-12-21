"""Human-readable physical Dropbox filenames for reader publications.

The physical name is ``YYYY-MM-DD — <title>.epub``. The publication
identity (EPUB ``dc:identifier`` and/or content SHA-256) stays separate
from the filename: it is used to find an existing copy on repeats, so a
repeat on another calendar day or after a lost upload response returns
the first physical name instead of creating a second file.

The sanitization rules here are mirrored by Toolset (Go) receipt
validation; keep both in sync.
"""
from datetime import date
import re

MAX_FILENAME_BYTES = 255
FALLBACK_TITLE = "без названия"
SEPARATOR = " — "
_FORBIDDEN = set('/\\:*?"<>|')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
    f"LPT{i}" for i in range(1, 10)
}
_HUMAN_RE = re.compile(r"\A(\d{4}-\d{2}-\d{2}) — (.+)\.epub\Z")
_COLLISION_RE = re.compile(r"\A(.*) — ([0-9]+)\Z")


def today_iso():
    return date.today().isoformat()


def sanitize_filename_title(title):
    """Reduce a title to a safe single-line filename stem component."""
    out = []
    pending_space = False
    for char in title or "":
        code = ord(char)
        if char in _FORBIDDEN or code < 0x20 or code == 0x7F:
            char = " "
        if char.isspace():
            pending_space = bool(out)
            continue
        if pending_space:
            out.append(" ")
            pending_space = False
        out.append(char)
    cleaned = "".join(out).strip(" .")
    if not cleaned:
        return FALLBACK_TITLE
    if cleaned.upper() in _RESERVED:
        cleaned += "_"
    return cleaned


def _fit(title, date_part, tail):
    """Truncate *title* by runes so date + title + tail fits the byte limit."""
    budget = MAX_FILENAME_BYTES - len((date_part + SEPARATOR).encode("utf-8")) - len(
        tail.encode("utf-8")
    )
    if budget < 1:
        raise ValueError("filename budget exhausted")
    out = []
    used = 0
    for char in title:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out).rstrip(" .") or FALLBACK_TITLE


MAX_TITLE_RUNES = 240


def bounded_title(title):
    """Sanitized title capped for receipts and subprocess argv.

    An OPF title can be up to 2 MiB; receipts are capped by Toolset and
    argv by the OS. The cap stays above every title length that can fit
    in a 255-byte filename, so filename cores are unaffected.
    """
    cleaned = sanitize_filename_title(title)
    return cleaned[:MAX_TITLE_RUNES].rstrip(" .") or FALLBACK_TITLE


_DATE_PREFIX = "2006-01-02" + SEPARATOR


def _core(title, identity8, *, id_marker, counter=1):
    cleaned = sanitize_filename_title(title)
    suffix = "" if counter == 1 else f" — {counter}"
    marker = f"-{identity8}" if id_marker else ""
    plain = cleaned + marker + suffix
    if len((_DATE_PREFIX + plain + ".epub").encode("utf-8")) <= MAX_FILENAME_BYTES:
        return plain
    if not marker:
        # A truncated bare title carries the identity marker so different
        # long titles sharing a prefix stay distinguishable.
        marker = f"-{identity8}"
    tail = marker + suffix + ".epub"
    return _fit(cleaned, "2006-01-02", tail) + marker + suffix


def human_filename(date_part, title, identity8):
    """Bare physical filename: ``YYYY-MM-DD — <title>.epub``."""
    return f"{date_part}{SEPARATOR}{_core(title, identity8, id_marker=False)}.epub"


def collision_filename(date_part, title, identity8, *, counter=1):
    """Deterministic collision name carrying this publication's suffix.

    ``-<<identity8>>`` is specific to one publication, so a repeat only
    ever needs to verify the bare name and its own suffixed name instead
    of every foreign file with the same title. ``counter`` (>= 2) is a
    last-resort fallback when even that name is occupied.
    """
    core = _core(title, identity8, id_marker=True, counter=counter)
    return f"{date_part}{SEPARATOR}{core}.epub"


def parse_human_filename(name):
    """Return (date, raw_core, stripped_core, collision) or None.

    ``raw_core`` is everything after ``YYYY-MM-DD — ``; ``stripped_core``
    additionally removes a trailing collision suffix (`` — 2`` and up).
    Both forms are kept because a title may itself end with `` — <n>``.
    A valid core is a fixed point of sanitization, truncation marker
    (``-<identity8>``) included.
    """
    match = _HUMAN_RE.match(name or "")
    if not match:
        return None
    date_part, raw_core = match.groups()
    try:
        date.fromisoformat(date_part)
    except ValueError:
        return None
    if not raw_core or raw_core != sanitize_filename_title(raw_core):
        return None
    stripped, collision = raw_core, 1
    suffix = _COLLISION_RE.match(raw_core)
    if suffix and suffix.group(2) == str(int(suffix.group(2))) and int(suffix.group(2)) >= 2:
        stripped, collision = suffix.group(1), int(suffix.group(2))
    return date_part, raw_core, stripped, collision


def core_matches_title(core, sanitized_title, identity8):
    """True when *core* is the sanitized title or its truncated form."""
    if core == sanitized_title:
        return True
    marker = "-" + identity8
    if identity8 and core.endswith(marker):
        prefix = core[: -len(marker)]
        return bool(prefix) and sanitized_title.startswith(prefix)
    return False
