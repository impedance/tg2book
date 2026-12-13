"""Validate the EPUB container before sending its original bytes to Dropbox."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import posixpath
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as ZlibError

from lxml import etree

from dropbox_module import upload_to_dropbox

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


def publish_ready_epub(data, digest):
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
        if not upload_to_dropbox(str(path), filename, confirmed=True, verified_sha256=digest):
            return 502, {"status": "upload_failed"}
    return 200, {"status": "uploaded", "filename": filename, "bytes": len(data), "sha256": digest}
