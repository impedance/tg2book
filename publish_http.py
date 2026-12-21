"""Private EPUB publication in the existing bot process."""
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from hmac import compare_digest
from html import escape
import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat
from tempfile import TemporaryDirectory

from aiohttp import web
from bs4 import BeautifulSoup, Comment
from markdown_it import MarkdownIt
from markdown_it.token import Token
from markdown_it.rules_block.table import table as parse_table, escapedSplit, getLine

from dropbox_module import upload_publication_to_dropbox, upload_to_dropbox
from epub_functions import create_epub
from publication_names import today_iso
from offline_content import (
    OfflineContentError,
    contains_external_reference,
    has_substantive_text,
    strip_external_references,
)
from ready_epub import MAX_EPUB, publish_ready_epub, validate_offline_epub

MAX_BODY = 256 * 1024
SOCKET_DIR = Path("/run/reader-publish")
SOCKET_NAME = "publish.sock"
MARKDOWN = MarkdownIt("commonmark", {"html": False, "maxNesting": 64}).enable("table")
# The fallback keeps deeply nested input as preformatted text instead of
# emitting unbounded nested HTML. Parse it with a deeper limit only to recover
# the visible labels/code so external references can be safely removed.
DEEP_MARKDOWN = MarkdownIt("commonmark", {"html": False, "maxNesting": 256}).enable("table")


def table_with_extra_cells(state, start, end, silent):
    first = len(state.tokens)
    if not parse_table(state, start, end, silent):
        return False
    if silent:
        return True
    tokens = state.tokens[first:]
    columns = sum(token.type == "th_open" for token in tokens)
    additions = []
    row = None
    for index, token in enumerate(tokens):
        if token.type == "tr_open":
            row = token
        elif token.type == "tr_close" and row and row.map[0] > start:
            cells = escapedSplit(getLine(state, row.map[0]).strip())
            if cells and cells[0] == "":
                cells.pop(0)
            if cells and cells[-1] == "":
                cells.pop()
            extra = []
            for value in cells[columns:]:
                opening = Token("td_open", "td", 1)
                opening.level = row.level + 1
                inline = Token("inline", "", 0)
                inline.level = row.level + 2
                inline.content = value.strip()
                inline.children = []
                closing = Token("td_close", "td", -1)
                closing.level = row.level + 1
                extra.extend((opening, inline, closing))
            if extra:
                additions.append((first + index, extra))
    for index, extra in reversed(additions):
        state.tokens[index:index] = extra
    return True


MARKDOWN.block.ruler.at("table", table_with_extra_cells, {"alt": ["paragraph", "reference"]})


class _OfflineReport:
    def __init__(self):
        self.removed_refs = 0
        self.removed_links = 0
        self.removed_images = 0
        self.external_in_code = False

    @property
    def removed_any(self):
        return bool(self.removed_refs or self.removed_links or self.removed_images)


def _offline_code_error():
    return OfflineContentError(
        "external URL, domain or email in code would be lost offline; "
        "prepare a faithful offline version and publish it with reader.publish_epub"
    )


def _offline_loss_error():
    return OfflineContentError(
        "answer would lose essential content offline after removing external references; "
        "prepare a faithful offline version and publish it with reader.publish_epub"
    )


def _offline_remaining_error():
    return OfflineContentError(
        "answer still contains an external reference after offline preparation; "
        "prepare a faithful offline version and publish it with reader.publish_epub"
    )


def _text_token(value, prototype=None):
    token = Token("text", "", 0)
    token.content = value
    if prototype is not None:
        token.level = prototype.level
    return token


def _sanitize_inline_children(children, report):
    result = []
    for token in children or ():
        if token.type in ("link_open", "link_close"):
            if token.type == "link_open":
                report.removed_links += 1
            continue
        if token.type == "image":
            report.removed_images += 1
            alt_tokens = _sanitize_inline_children(token.children, report)
            if alt_tokens:
                result.extend(alt_tokens)
            elif token.content:
                cleaned, removed = strip_external_references(token.content)
                report.removed_refs += removed
                if cleaned:
                    result.append(_text_token(cleaned, token))
            continue
        if token.type == "code_inline":
            if contains_external_reference(token.content):
                report.external_in_code = True
            result.append(token)
            continue
        if token.type in ("text", "html_inline"):
            cleaned, removed = strip_external_references(token.content)
            report.removed_refs += removed
            token.content = cleaned
            if cleaned:
                result.append(token)
            continue
        if token.children:
            token.children = _sanitize_inline_children(token.children, report)
        result.append(token)
    return result


def _sanitize_block_tokens(tokens, report):
    for token in tokens:
        if token.type == "inline":
            token.children = _sanitize_inline_children(token.children or [], report)
        elif token.type in ("fence", "code_block", "code_inline"):
            if contains_external_reference(token.content):
                report.external_in_code = True
        elif token.type == "html_block":
            cleaned, removed = strip_external_references(token.content)
            report.removed_refs += removed
            token.content = cleaned
        elif token.children:
            token.children = _sanitize_inline_children(token.children, report)


def _tokens_plain_text(tokens):
    parts = []
    for token in tokens:
        if token.type == "inline":
            parts.append(_inline_plain_text(token.children or []))
        elif token.type in ("fence", "code_block", "html_block"):
            parts.append(token.content)
    return "\n".join(part for part in parts if part)


def _inline_plain_text(children):
    parts = []
    for token in children:
        if token.type in ("text", "code_inline", "html_inline"):
            parts.append(token.content)
        elif token.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif token.type == "image":
            parts.append(token.content or "")
        elif token.children:
            parts.append(_inline_plain_text(token.children))
    return "".join(parts)


def _clean_rendered_markup(markup, report):
    soup = BeautifulSoup(markup, "html.parser")
    for anchor in list(soup.find_all("a")):
        report.removed_links += 1
        anchor.unwrap()
    for image in list(soup.find_all("img")):
        report.removed_images += 1
        cleaned, removed = strip_external_references(image.get("alt", ""))
        report.removed_refs += removed
        image.replace_with(cleaned)
    for node in list(soup.find_all(string=True)):
        if isinstance(node, Comment):
            continue
        parent = node.parent.name if getattr(node, "parent", None) else ""
        if parent in ("code", "pre"):
            if contains_external_reference(str(node)):
                raise _offline_code_error()
            continue
        original_text = str(node)
        cleaned, removed = strip_external_references(original_text)
        if removed:
            report.removed_refs += removed
            node.replace_with(cleaned)
    if soup.find("a") is not None or soup.find("img") is not None:
        raise _offline_remaining_error()
    visible = soup.get_text("")
    if contains_external_reference(visible):
        raise _offline_remaining_error()
    return str(soup)


def sanitize_offline_title(title):
    original = title or ""
    cleaned, removed = strip_external_references(original)
    if contains_external_reference(cleaned):
        raise _offline_remaining_error()
    if removed and not has_substantive_text(original):
        raise _offline_loss_error()
    return cleaned.strip() if removed else original


def render_markdown(source):
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    tokens = MARKDOWN.parse(source)
    original_text = _tokens_plain_text(tokens)
    report = _OfflineReport()
    _sanitize_block_tokens(tokens, report)
    if report.external_in_code:
        raise _offline_code_error()
    if report.removed_any and not has_substantive_text(original_text):
        raise _offline_loss_error()
    if any(
        token.level >= 63 or any(child.level >= 63 for child in token.children or ())
        for token in tokens
    ):
        deep_tokens = DEEP_MARKDOWN.parse(source)
        deep_original = _tokens_plain_text(deep_tokens)
        deep_report = _OfflineReport()
        _sanitize_block_tokens(deep_tokens, deep_report)
        if deep_report.external_in_code:
            raise _offline_code_error()
        text = _tokens_plain_text(deep_tokens)
        if contains_external_reference(text):
            raise _offline_remaining_error()
        if (report.removed_any or deep_report.removed_any) and not has_substantive_text(deep_original):
            raise _offline_loss_error()
        if not has_substantive_text(deep_original) and has_substantive_text(source):
            raise _offline_loss_error()
        return "<pre>" + escape(text) + "</pre>"
    markup = MARKDOWN.renderer.render(tokens, MARKDOWN.options, {})
    return _clean_rendered_markup(markup, report)


def publish(title, markdown, request_id, human_names=False):
    publication_id = "tg2book-publish-" + sha256(request_id.encode("ascii")).hexdigest()
    filename = publication_id + ".epub"
    try:
        safe_title = sanitize_offline_title(title)
        markup = render_markdown(markdown)
    except OfflineContentError:
        return 400, {"status": "offline_content_required"}
    with TemporaryDirectory(prefix="tg2book-publish-") as directory:
        path = Path(directory) / filename
        create_epub(safe_title, "tg2book", markup, str(path),
                    identifier=publication_id, include_cover=False,
                    offline_reader=True)
        data = path.read_bytes()
        try:
            validate_offline_epub(data)
        except ValueError:
            logging.error("Generated EPUB failed offline validation")
            return 500, {"status": "offline_validation_failed"}
        size = len(data)
        if human_names:
            # The EPUB identifier is the publication identity; rebuilt ZIP
            # bytes may differ, so resolution matches by identifier, never
            # by content hash alone, and never overwrites another file.
            resolved = upload_publication_to_dropbox(
                str(path), filename, title=safe_title, identifier=publication_id)
            if resolved is None:
                return 502, {"status": "upload_failed"}
            final_name, size = resolved
            return 200, {"status": "uploaded", "filename": final_name, "bytes": size,
                         "publication_id": publication_id, "title": safe_title}
        if not upload_to_dropbox(str(path), filename, confirmed=True):
            return 502, {"status": "upload_failed"}
    return 200, {"status": "uploaded", "filename": filename, "bytes": size}


def publish_illustrated(payload, human_names=False):
    from illustrated_epub import compile_article

    data, proof = compile_article(payload)
    digest = proof["sha256"]
    uncertain = {"status": "upload_unconfirmed", "sha256": digest,
                 "bytes": len(data), "filename": f"tg2book-ready-{digest}.epub"}
    if human_names:
        # The physical name depends on collision resolution inside the
        # loader, so an uncertain outcome must not claim a probable one.
        uncertain = {"status": "upload_unconfirmed", "sha256": digest,
                     "bytes": len(data),
                     "title": proof["title"], "publication_id": proof["identifier"]}
    try:
        if human_names:
            status, result = publish_ready_epub(
                data, digest, human_names=True,
                publication_title=proof["title"],
                epub_identifier_value=proof["identifier"])
        else:
            # Use the same byte-preserving, content-addressed, verified upload.
            status, result = publish_ready_epub(data, digest, single_attempt=True)
    except Exception:
        logging.error("Illustrated EPUB upload outcome could not be confirmed")
        return 502, uncertain
    if human_names:
        if status != 200 or result.get("status") != "uploaded" \
                or result.get("sha256") != digest:
            return 502, uncertain
        return status, result
    if status != 200 or result != dict(uncertain, status="uploaded"):
        return 502, uncertain
    return status, result


def valid_xml_text(value):
    return not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value)


def create_app(token):
    authorization = ("Bearer " + token).encode("ascii")
    lock = asyncio.Lock()

    async def handle(request):
        # Human-readable physical names are opt-in per request: only a
        # Toolset that advertises the new receipt contract sends this
        # header. Without it the legacy content-addressed names and upload
        # modes are preserved exactly, so an older Toolset keeps working.
        human_names = request.headers.get("X-Reader-Filename-V2") == "1"
        ready = request.path == "/internal/publish-epub"
        supplied = request.headers.get("Authorization", "").encode(errors="surrogateescape")
        if not compare_digest(supplied, authorization):
            return web.json_response({"status": "unauthorized"}, status=401)
        if (request.content_type != ("application/epub+zip" if ready else "application/json")
                or "Content-Encoding" in request.headers):
            return web.json_response({"status": "unsupported_media_type"}, status=415)
        if lock.locked():
            return web.json_response({"status": "busy"}, status=503)
        async with lock:
            if ready:
                length = request.content_length
                digest = request.headers.get("X-EPUB-SHA256", "")
                if length is None or length > MAX_EPUB:
                    return web.json_response({"status": "payload_too_large"}, status=413)
                if length <= 0 or not re.fullmatch(r"[a-f0-9]{64}", digest):
                    return web.json_response({"status": "invalid_request"}, status=400)
                try:
                    async with asyncio.timeout(5):
                        data = await request.content.readexactly(length)
                    status, result = await asyncio.to_thread(
                        publish_ready_epub, data, digest, human_names=human_names)
                except (TimeoutError, asyncio.IncompleteReadError):
                    return web.json_response({"status": "request_timeout"}, status=408)
                except Exception:
                    logging.error("Internal ready EPUB publication failed")
                    status, result = 500, {"status": "publication_failed"}
                return web.json_response(result, status=status)
            if request.path == "/internal/publish-illustrated":
                from illustrated_epub import IllustratedError, decode
                try:
                    async with asyncio.timeout(5):
                        raw = await request.read()
                    if len(raw) >= MAX_BODY:
                        return web.json_response({"status": "payload_too_large"}, status=413)
                    payload = decode(raw)
                    status, result = await asyncio.to_thread(
                        publish_illustrated, payload, human_names=human_names)
                except web.HTTPRequestEntityTooLarge:
                    return web.json_response({"status": "payload_too_large"}, status=413)
                except TimeoutError:
                    return web.json_response({"status": "request_timeout"}, status=408)
                except IllustratedError as exc:
                    return web.json_response({"status": exc.stage}, status=400)
                except Exception:
                    logging.error("Internal illustrated EPUB publication failed")
                    return web.json_response({"status": "publication_failed"}, status=500)
                return web.json_response(result, status=status)
            try:
                async with asyncio.timeout(5):
                    payload = json.loads((await request.read()).decode("utf-8"))
            except web.HTTPRequestEntityTooLarge:
                return web.json_response({"status": "payload_too_large"}, status=413)
            except TimeoutError:
                return web.json_response({"status": "request_timeout"}, status=408)
            except (ValueError, RecursionError):
                return web.json_response({"status": "invalid_request"}, status=400)
            if (not isinstance(payload, dict) or set(payload) != {"title", "markdown", "request_id"}
                    or not all(isinstance(value, str) and valid_xml_text(value)
                               for value in payload.values())
                    or not 1 <= len(payload["title"].strip()) <= 200
                    or not payload["markdown"].strip()
                    or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", payload["request_id"])):
                return web.json_response({"status": "invalid_request"}, status=400)

            try:
                status, result = await asyncio.to_thread(
                    publish, **payload, human_names=human_names)
            except Exception:
                logging.error("Internal EPUB publication failed")
                status, result = 500, {"status": "publication_failed"}
            return web.json_response(result, status=status)

    app = web.Application(client_max_size=MAX_BODY, handler_args={"auto_decompress": False})
    app.router.add_post("/internal/publish", handle)
    app.router.add_post("/internal/publish-epub", handle)
    app.router.add_post("/internal/publish-illustrated", handle)
    return app


def remove_stale_socket(directory_fd, path, group):
    try:
        existing = os.stat(SOCKET_NAME, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid()
            or existing.st_gid != group):
        raise ValueError("Unexpected entry at publication socket path")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.setblocking(False)
        if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
            raise RuntimeError("Publication socket is active or cannot be checked")
    os.unlink(SOCKET_NAME, dir_fd=directory_fd)


@asynccontextmanager
async def publication_listener():
    enabled = os.getenv("TG2BOOK_PUBLISH_ENABLED", "")
    if not enabled:
        yield
        return
    if enabled != "1":
        raise ValueError("TG2BOOK_PUBLISH_ENABLED must be 1 when set")
    token = os.getenv("TG2BOOK_PUBLISH_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", token):
        raise ValueError("TG2BOOK_PUBLISH_TOKEN requires 32–256 bearer characters")

    path = SOCKET_DIR / SOCKET_NAME
    directory_fd = os.open(SOCKET_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = os.fstat(directory_fd)
        if directory.st_uid != os.geteuid() or stat.S_IMODE(directory.st_mode) != 0o2750:
            raise ValueError("Publication directory must be owned by the producer with mode 2750")
        # A second producer must stop before examining or removing the first one's socket.
        fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remove_stale_socket(directory_fd, path, directory.st_gid)

        runner = web.AppRunner(create_app(token), access_log=None)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            owned = os.stat(SOCKET_NAME, dir_fd=directory_fd, follow_symlinks=False)
            try:
                os.chmod(SOCKET_NAME, 0o660, dir_fd=directory_fd, follow_symlinks=False)
                await runner.setup()
                await web.SockSite(runner, listener).start()
                yield
            finally:
                try:
                    await runner.cleanup()
                finally:
                    try:
                        current = os.stat(SOCKET_NAME, dir_fd=directory_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                            os.unlink(SOCKET_NAME, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
