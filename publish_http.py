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
from bs4 import BeautifulSoup
from markdown_it import MarkdownIt
from markdown_it.token import Token
from markdown_it.rules_block.table import table as parse_table, escapedSplit, getLine

from dropbox_module import upload_to_dropbox
from epub_functions import create_epub
from ready_epub import MAX_EPUB, publish_ready_epub

MAX_BODY = 256 * 1024
SOCKET_DIR = Path("/run/reader-publish")
SOCKET_NAME = "publish.sock"
MARKDOWN = MarkdownIt("commonmark", {"html": False, "maxNesting": 64}).enable("table")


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


def render_markdown(source):
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    tokens = MARKDOWN.parse(source)
    if any(
        token.level >= 63 or any(child.level >= 63 for child in token.children or ())
        for token in tokens
    ):
        return "<pre>" + escape(source) + "</pre>"
    markup = MARKDOWN.renderer.render(tokens, MARKDOWN.options, {})
    soup = BeautifulSoup(markup, "html.parser")
    for image in soup.find_all("img"):
        image.replace_with(f"{image.get('alt', '')} ({image.get('src', '')})")
    return str(soup)


def publish(title, markdown, request_id):
    publication_id = "tg2book-publish-" + sha256(request_id.encode("ascii")).hexdigest()
    filename = publication_id + ".epub"
    with TemporaryDirectory(prefix="tg2book-publish-") as directory:
        path = Path(directory) / filename
        create_epub(title, "tg2book", render_markdown(markdown), str(path),
                    identifier=publication_id, include_cover=False)
        size = path.stat().st_size
        if not upload_to_dropbox(str(path), filename, confirmed=True):
            return 502, {"status": "upload_failed"}
    return 200, {"status": "uploaded", "filename": filename, "bytes": size}


def valid_xml_text(value):
    return not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value)


def create_app(token):
    authorization = ("Bearer " + token).encode("ascii")
    lock = asyncio.Lock()

    async def handle(request):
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
                    status, result = await asyncio.to_thread(publish_ready_epub, data, digest)
                except (TimeoutError, asyncio.IncompleteReadError):
                    return web.json_response({"status": "request_timeout"}, status=408)
                except Exception:
                    logging.error("Internal ready EPUB publication failed")
                    status, result = 500, {"status": "publication_failed"}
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
                status, result = await asyncio.to_thread(publish, **payload)
            except Exception:
                logging.error("Internal EPUB publication failed")
                status, result = 500, {"status": "publication_failed"}
            return web.json_response(result, status=status)

    app = web.Application(client_max_size=MAX_BODY, handler_args={"auto_decompress": False})
    app.router.add_post("/internal/publish", handle)
    app.router.add_post("/internal/publish-epub", handle)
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
