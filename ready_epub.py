"""Validate the EPUB container before sending its original bytes to Dropbox."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import posixpath
import re
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as ZlibError

from lxml import etree

from dropbox_module import upload_publication_to_dropbox, upload_to_dropbox
from offline_content import contains_external_reference
from publication_names import bounded_title

MAX_EPUB = 8 * 1024 * 1024
MAX_PACKAGES = 32
MIMETYPE = b"application/epub+zip"
CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}"
OPF = "{http://www.idpf.org/2007/opf}"


def package_xml(archive, name):
    if archive.getinfo(name).file_size > 2 * 1024 * 1024:
        raise ValueError("EPUB package metadata exceeds limit")
    root = etree.fromstring(
        archive.read(name),
        parser=etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True),
    )
    if root.getroottree().docinfo.doctype:
        raise ValueError("EPUB package metadata contains a DOCTYPE")
    return root


def validate_epub(data):
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if (not entries or len(entries) > 2048
                or sum(entry.file_size for entry in entries) > 64 * 1024 * 1024):
            raise ValueError("EPUB archive exceeds expansion limits")
        names = set()
        for entry in entries:
            name = entry.filename.rstrip("/")
            if (not name or "\\" in name or "\x00" in entry.orig_filename
                    or any(part in {"", ".", ".."} for part in name.split("/"))
                    or name in names or entry.flag_bits & 1
                    or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}):
                raise ValueError("Invalid EPUB archive entry")
            names.add(name)
        first = entries[0]
        if (first.filename != "mimetype" or first.header_offset != 0
                or first.compress_type != ZIP_STORED or first.extra
                or first.file_size != len(MIMETYPE) or archive.read(first) != MIMETYPE):
            raise ValueError("Invalid EPUB mimetype")
        container = package_xml(archive, "META-INF/container.xml")
        rootfiles = container.findall(f"{CONTAINER}rootfiles/{CONTAINER}rootfile")
        package_names = [rootfile.get("full-path", "") for rootfile in rootfiles]
        if (container.tag != CONTAINER + "container"
                or not 1 <= len(package_names) <= MAX_PACKAGES
                or len(set(package_names)) != len(package_names)):
            raise ValueError("Invalid EPUB package list")
        for package_name in package_names:
            package = package_xml(archive, package_name)
            manifest = package.find(OPF + "manifest")
            spine = package.findall(f"{OPF}spine/{OPF}itemref")
            if (package.tag != OPF + "package" or package.find(OPF + "metadata") is None
                    or manifest is None or not spine):
                raise ValueError("Invalid EPUB package")
            items = {}
            for item in manifest.findall(OPF + "item"):
                item_id = item.get("id")
                url = urlsplit(item.get("href", ""))
                if not item_id or item_id in items or not url.path:
                    raise ValueError("Invalid EPUB manifest")
                path = posixpath.normpath(posixpath.join(
                    posixpath.dirname(package_name), unquote(url.path),
                ))
                items[item_id] = (
                    not (url.scheme or url.netloc) and path in names
                    and not archive.getinfo(path).is_dir()
                )
                if not items[item_id] and not (url.scheme or url.netloc):
                    raise ValueError("Missing EPUB manifest resource")
            if not all(items.get(ref.get("idref"), False) for ref in spine):
                raise ValueError("Invalid EPUB spine")
        if archive.testzip() is not None:
            raise ValueError("EPUB CRC mismatch")


DC = "{http://purl.org/dc/elements/1.1/}"


def _dc_first_text(data, local_name):
    """First non-empty dc:<local_name> text, scanning at most MAX_PACKAGES."""
    try:
        with ZipFile(BytesIO(data)) as archive:
            container = package_xml(archive, "META-INF/container.xml")
            rootfiles = container.findall(f"{CONTAINER}rootfiles/{CONTAINER}rootfile")
            for rootfile in rootfiles[:MAX_PACKAGES]:
                package = package_xml(archive, rootfile.get("full-path", ""))
                metadata = package.find(OPF + "metadata")
                if metadata is None:
                    continue
                for element in metadata.findall(DC + local_name):
                    text = "".join(element.itertext()).strip()
                    if text:
                        return text
    except Exception:
        return ""
    return ""


def epub_title(data):
    """First dc:title of the EPUB, or '' when absent/unreadable."""
    return _dc_first_text(data, "title")


def epub_identifier(data):
    """First dc:identifier of the EPUB, or None when absent/unreadable.

    Only used to match Markdown publications by their generated
    identifier; ready EPUBs are identified by content SHA-256 alone.
    """
    return _dc_first_text(data, "identifier") or None


def publish_ready_epub(data, digest, *, single_attempt=False, human_names=False,
                       publication_title=None, epub_identifier_value=None):
    if sha256(data).hexdigest() != digest:
        return 400, {"status": "checksum_mismatch"}
    try:
        validate_epub(data)
    except (ValueError, KeyError, BadZipFile, etree.XMLSyntaxError, RuntimeError,
            EOFError, OSError, ZlibError):
        return 400, {"status": "invalid_epub"}

    filename = f"tg2book-ready-{digest}.epub"
    with TemporaryDirectory(prefix="tg2book-ready-") as directory:
        path = Path(directory) / filename
        path.write_bytes(data)
        if human_names:
            # Never echo a multi-megabyte OPF title into the bounded receipt
            # or the loader argv; 240 runes cover every fitting filename.
            title = bounded_title(
                publication_title if publication_title is not None else epub_title(data))
            # The verified content SHA is the only identity for a ready
            # EPUB: an arbitrary OPF dc:identifier (up to 2 MiB, routinely
            # shared across editions) is never extracted, passed in argv,
            # or echoed into the receipt. Illustrated compilation passes
            # its own generated identifier explicitly.
            resolved = upload_publication_to_dropbox(
                str(path), filename, title=title, identifier=epub_identifier_value,
                verified_sha256=digest)
            if resolved is None:
                return 502, {"status": "upload_failed"}
            final_name, size = resolved
            return 200, {"status": "uploaded", "filename": final_name, "bytes": size,
                         "sha256": digest, "title": title,
                         "publication_id": epub_identifier_value or digest}
        options = {"single_attempt": True} if single_attempt else {}
        if not upload_to_dropbox(str(path), filename, confirmed=True, verified_sha256=digest, **options):
            return 502, {"status": "upload_failed"}
    return 200, {"status": "uploaded", "filename": filename, "bytes": len(data), "sha256": digest}


# --- Offline reading validator and reusable preflight -----------------------
# These rules are shared by the Markdown publication path before upload and
# by the caller-run preflight for agent-authored EPUB files.  The ready EPUB
# endpoint keeps its existing byte-for-byte structural contract: it does not
# rewrite or reject a supplied book because of reading-content references.

_NS_XMLNS = "http://www.w3.org/2000/xmlns/"
_REFERENCE_ATTRS = {
    "href", "src", "poster", "data", "action", "formaction", "cite",
    "background", "longdesc", "srcset", "imagesrcset", "manifest",
}
_VISIBLE_ATTRS = {"alt", "title", "aria-label", "placeholder"}
_SVG_URL_ATTRS = {
    "fill", "stroke", "filter", "clip-path", "mask", "cursor",
    "marker-start", "marker-mid", "marker-end", "color-profile",
}


def _local_name(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _parse_offline_xml(data, member):
    parser = etree.XMLParser(
        resolve_entities=False, load_dtd=False, no_network=True, recover=False,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(data, parser)
    except (etree.XMLSyntaxError, ValueError, RuntimeError) as exc:
        raise ValueError(f"Invalid XML in EPUB member {member}") from None
    doctype = root.getroottree().docinfo.doctype or ""
    if "[" in doctype:
        raise ValueError(f"Unsafe XML doctype in EPUB member {member}")
    return root


def _check_epub_reference(value, base_member, names, context):
    raw = (value or "").strip()
    if not raw:
        return
    if raw.startswith("#"):
        return
    if raw.lower().startswith("data:"):
        return
    parsed = urlsplit(raw)
    if parsed.scheme or parsed.netloc or raw.startswith("//"):
        raise ValueError(f"External EPUB reference in {context}")
    path = unquote(parsed.path)
    if not path:
        return
    if path.startswith("/"):
        resolved = posixpath.normpath(path.lstrip("/"))
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(base_member), path))
    if (not resolved or resolved in {".", ".."} or resolved.startswith("../")
            or resolved not in names):
        raise ValueError(f"Missing local EPUB resource in {context}")


def _srcset_references(value):
    raw = (value or "").strip()
    if not raw or raw.lower().startswith("data:"):
        return []
    references = []
    for candidate in raw.split(","):
        token = candidate.strip().split(None, 1)[0] if candidate.strip() else ""
        if token:
            references.append(token)
    return references


def _read_css_escape(css, index):
    if index + 1 >= len(css):
        raise ValueError("Invalid EPUB CSS escape")
    nxt = css[index + 1]
    if nxt in "\r\n\f":
        raise ValueError("Invalid EPUB CSS escape")
    hex_digits = ""
    probe = index + 1
    while probe < len(css) and probe < index + 7 and css[probe] in "0123456789abcdefABCDEF":
        hex_digits += css[probe]
        probe += 1
    if hex_digits:
        index = probe
        if index < len(css) and css[index].isspace():
            index += 1
        try:
            return chr(int(hex_digits, 16)), index
        except ValueError:
            return nxt, index
    return nxt, index + 2


def _read_css_name(css, index):
    out = []
    length = len(css)
    while index < length:
        char = css[index]
        if char == "\\" and index + 1 < length:
            decoded, index = _read_css_escape(css, index)
            out.append(decoded)
            continue
        if char.isalnum() or char in "_-":
            out.append(char)
            index += 1
            continue
        break
    return "".join(out), index


def _read_css_string(css, index):
    quote = css[index]
    index += 1
    out = []
    while index < len(css):
        char = css[index]
        if char == "\\" and index + 1 < len(css):
            nxt = css[index + 1]
            if nxt in "\r\n\f":
                index += 2
                if nxt == "\r" and index < len(css) and css[index] == "\n":
                    index += 1
                continue
            decoded, index = _read_css_escape(css, index)
            out.append(decoded)
            continue
        if char == quote:
            return "".join(out), index + 1
        if char in "\r\n\f":
            raise ValueError("Invalid EPUB CSS string")
        out.append(char)
        index += 1
    raise ValueError("Invalid EPUB CSS string")


def _css_tokens(css):
    index = 0
    length = len(css)
    while index < length:
        char = css[index]
        if char.isspace():
            index += 1
            continue
        if css.startswith("/*", index):
            end = css.find("*/", index + 2)
            if end < 0:
                raise ValueError("Invalid EPUB CSS comment")
            index = end + 2
            continue
        if char in "\"'":
            value, index = _read_css_string(css, index)
            yield ("string", value)
            continue
        if char == "@":
            name, probe = _read_css_name(css, index + 1)
            yield ("at", name.lower())
            index = probe
            continue
        if char.isalpha() or char in "_-" or char == "\\":
            ident, probe = _read_css_name(css, index)
            if ident.lower() == "url":
                cursor = probe
                while cursor < length and css[cursor].isspace():
                    cursor += 1
                if cursor < length and css[cursor] == "(":
                    cursor += 1
                    while cursor < length and css[cursor].isspace():
                        cursor += 1
                    if cursor < length and css[cursor] in "\"'":
                        value, cursor = _read_css_string(css, cursor)
                        while cursor < length and css[cursor].isspace():
                            cursor += 1
                        if cursor >= length or css[cursor] != ")":
                            raise ValueError("Invalid EPUB CSS url")
                        cursor += 1
                    else:
                        buf = []
                        while cursor < length:
                            current = css[cursor]
                            if current == "\\" and cursor + 1 < length:
                                decoded, cursor = _read_css_escape(css, cursor)
                                buf.append(decoded)
                                continue
                            if current == ")":
                                break
                            buf.append(current)
                            cursor += 1
                        if cursor >= length:
                            raise ValueError("Invalid EPUB CSS url")
                        cursor += 1
                        value = "".join(buf).strip()
                    yield ("url", value)
                    index = cursor
                    continue
            yield ("ident", ident)
            index = probe
            continue
        yield ("symbol", char)
        index += 1


def _check_css_text(css, base_member, names):
    tokens = list(_css_tokens(css))
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        if kind == "at" and value == "namespace":
            # @namespace ... ; carries a namespace URI, not a loaded resource.
            index += 1
            while index < len(tokens) and tokens[index] != ("symbol", ";"):
                index += 1
            index += 1
            continue
        if kind == "at" and value == "import":
            probe = index + 1
            while probe < len(tokens) and tokens[probe][0] not in {"string", "url"}:
                if tokens[probe] == ("symbol", ";"):
                    break
                probe += 1
            if probe < len(tokens) and tokens[probe][0] in {"string", "url"}:
                _check_epub_reference(tokens[probe][1], base_member, names, "CSS import")
                index = probe + 1
                continue
            index += 1
            continue
        if kind == "url":
            _check_epub_reference(value, base_member, names, "CSS resource")
        index += 1


def _check_element_references(element, base_member, names, context):
    for attr, value in element.attrib.items():
        if not isinstance(attr, str) or attr.startswith("{" + _NS_XMLNS + "}"):
            continue
        name = _local_name(attr)
        if name == "xmlns":
            continue
        if name in {"srcset", "imagesrcset"}:
            for reference in _srcset_references(value):
                _check_epub_reference(reference, base_member, names, context)
        elif name in _REFERENCE_ATTRS:
            _check_epub_reference(value, base_member, names, context)
        elif name == "style":
            _check_css_text(value, base_member, names)


def _collect_visible_text(element, skip_tags):
    parts = []
    def walk(node):
        tag = _local_name(node.tag)
        if tag in skip_tags:
            return
        if node.text:
            parts.append(node.text)
        for child in node:
            walk(child)
            if child.tail:
                parts.append(child.tail)
    walk(element)
    return "".join(parts)


def _check_active_content(element, member):
    local = _local_name(element.tag)
    if local == "script":
        raise ValueError(f"Active script in EPUB reading content in {member}")
    for attr in element.attrib:
        if isinstance(attr, str) and _local_name(attr).startswith("on"):
            raise ValueError(f"Active event handler in EPUB reading content in {member}")


def _has_anchor_reference(element):
    return any(
        isinstance(attr, str) and _local_name(attr) == "href" and value.strip()
        for attr, value in element.attrib.items()
    )


def _check_xhtml(root, member, names, *, allow_navigation=False):
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        _check_active_content(element, member)
        _check_element_references(element, member, names, "reading content")
        local = _local_name(element.tag)
        if local == "a" and not allow_navigation and _has_anchor_reference(element):
            raise ValueError(f"Navigation link in EPUB reading content in {member}")
        if local == "style":
            _check_css_text("".join(element.itertext()), member, names)
        if local == "meta":
            attrs = {
                _local_name(attr): value for attr, value in element.attrib.items()
                if isinstance(attr, str)
            }
            if (attrs.get("http-equiv", "").strip().lower() == "refresh"
                    and contains_external_reference(attrs.get("content", ""))):
                raise ValueError(f"External redirect in EPUB reading content in {member}")
    body = None
    for element in root.iter():
        if isinstance(element.tag, str) and _local_name(element.tag) == "body":
            body = element
            break
    if body is None:
        return
    for element in body.iter():
        if not isinstance(element.tag, str):
            continue
        for attr, value in element.attrib.items():
            if not isinstance(attr, str):
                continue
            if _local_name(attr) in _VISIBLE_ATTRS and contains_external_reference(value):
                raise ValueError(f"External reference in visible EPUB attribute in {member}")
    visible = _collect_visible_text(body, {"script", "style"})
    if contains_external_reference(visible):
        raise ValueError(f"External reference in visible EPUB reading content in {member}")


def _check_svg(root, member, names):
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        _check_active_content(element, member)
        _check_element_references(element, member, names, "SVG")
        local = _local_name(element.tag)
        if local == "a" and _has_anchor_reference(element):
            raise ValueError(f"Navigation link in EPUB reading content in {member}")
        if local == "style":
            _check_css_text("".join(element.itertext()), member, names)
        for attr, value in element.attrib.items():
            if not isinstance(attr, str):
                continue
            name = _local_name(attr)
            if name in _SVG_URL_ATTRS:
                _check_css_text(value, member, names)
    visible = _collect_visible_text(
        root, {"title", "desc", "metadata", "style", "script"}
    )
    if contains_external_reference(visible):
        raise ValueError(f"External reference in visible EPUB SVG in {member}")


def validate_offline_epub(data):
    """Validate EPUB structure plus offline-reading constraints.

    Preserves local TOC/NCX/spine/styles/resources and local fragment/SVG
    references; rejects external navigable links, remote resource URLs,
    CSS imports/urls, visible raw URLs/emails/domains in reading content,
    and malformed XML/CSS. Raises ValueError without echoing content or URLs.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ValueError("EPUB archive is empty")
    if len(data) > MAX_EPUB:
        raise ValueError("EPUB exceeds 8 MiB")
    try:
        validate_epub(data)
    except ValueError:
        raise
    except (KeyError, BadZipFile, etree.XMLSyntaxError, RuntimeError,
            EOFError, OSError, ZlibError):
        raise ValueError("Invalid EPUB archive") from None
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            names = {entry.filename.rstrip("/") for entry in entries if not entry.is_dir()}
            container = package_xml(archive, "META-INF/container.xml")
            package_names = [
                rootfile.get("full-path", "")
                for rootfile in container.findall(
                    f"{CONTAINER}rootfiles/{CONTAINER}rootfile"
                )
            ]
            nav_paths = set()
            for package_name in package_names:
                package = package_xml(archive, package_name)
                manifest = package.find(OPF + "manifest")
                if manifest is None:
                    raise ValueError("Invalid EPUB package")
                for item in manifest.findall(OPF + "item"):
                    href = item.get("href", "")
                    _check_epub_reference(href, package_name, names, "manifest")
                    url = urlsplit(href)
                    if not (url.scheme or url.netloc) and "nav" in (
                        item.get("properties", "").split()
                    ):
                        nav_paths.add(posixpath.normpath(posixpath.join(
                            posixpath.dirname(package_name), unquote(url.path),
                        )))
            for name in sorted(names):
                lower = name.lower()
                if lower.endswith((".xhtml", ".html", ".htm")):
                    _check_xhtml(
                        _parse_offline_xml(archive.read(name), name), name, names,
                        allow_navigation=name in nav_paths,
                    )
                elif lower.endswith(".svg"):
                    _check_svg(
                        _parse_offline_xml(archive.read(name), name), name, names
                    )
                elif lower.endswith(".css"):
                    try:
                        css = archive.read(name).decode("utf-8-sig")
                    except UnicodeDecodeError:
                        raise ValueError(f"Invalid EPUB CSS encoding in {name}") from None
                    _check_css_text(css, name, names)
                elif lower.endswith((".xml", ".opf", ".ncx")):
                    root = _parse_offline_xml(archive.read(name), name)
                    if lower.endswith(".ncx"):
                        for element in root.iter():
                            if isinstance(element.tag, str):
                                _check_element_references(element, name, names, "NCX")
    except ValueError:
        raise
    except (KeyError, BadZipFile, etree.XMLSyntaxError, RuntimeError,
            EOFError, OSError, ZlibError):
        raise ValueError("Invalid EPUB archive") from None


def preflight_epub(path, *, expected_sha256=None):
    """Run the offline preflight on a local EPUB file without modifying it."""
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError("EPUB file is not readable")
    size = file_path.stat().st_size
    if size <= 0 or size > MAX_EPUB:
        raise ValueError("EPUB size outside 1 byte to 8 MiB")
    data = file_path.read_bytes()
    digest = sha256(data).hexdigest()
    if expected_sha256 is not None:
        expected = expected_sha256.lower()
        if not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError("expected SHA-256 must be 64 lowercase hex characters")
        if digest != expected:
            raise ValueError("SHA-256 does not match the EPUB file")
    validate_offline_epub(data)
    return {"sha256": digest, "bytes": len(data)}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Offline preflight for an agent-authored PB970 EPUB. "
                    "Validates without uploading or rewriting the file."
    )
    parser.add_argument("--preflight", "--check", dest="preflight", action="store_true",
                        help="run offline preflight")
    parser.add_argument("--sha256", help="optional expected lowercase SHA-256")
    parser.add_argument("path", nargs="?", help="path to the EPUB file")
    args = parser.parse_args(argv)
    if not args.path:
        parser.error("use --preflight PATH")
    try:
        result = preflight_epub(args.path, expected_sha256=args.sha256)
    except (ValueError, OSError) as exc:
        print(f"preflight failed: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("preflight failed: invalid EPUB archive", file=sys.stderr)
        return 1
    print(f"preflight ok: {result['bytes']} bytes, SHA-256 {result['sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
