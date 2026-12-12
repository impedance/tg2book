"""Private EPUB publication in the existing bot process."""
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from hmac import compare_digest
from html import escape
from ipaddress import ip_address, ip_network
import json
import logging
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from aiohttp import web
from bs4 import BeautifulSoup
from markdown_it import MarkdownIt
from markdown_it.token import Token

from dropbox_module import upload_to_dropbox
from epub_functions import create_epub

MAX_BODY = 256 * 1024
PRIVATE_NETWORKS = tuple(map(ip_network, (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128",
)))
MARKDOWN = MarkdownIt("commonmark", {"html": False, "maxNesting": 64}).enable("table")


def render_markdown(source):
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    tokens = MARKDOWN.parse(source)
    if any(
        token.level >= 63 or any(child.level >= 63 for child in token.children or ())
        for token in tokens
    ):
        return "<pre>" + escape(source) + "</pre>"
    lines = [line + "\n" for line in source.split("\n")]
    # Keep every table cell, including surplus cells that Markdown-it discards.
    # A literal table also keeps its URLs and original column order.
    rendered_tokens = []
    table = False
    for token in tokens:
        if token.type == "table_open":
            start, end = token.map
            rendered_tokens.append(Token(
                "html_block", "", 0, content="<pre>" + escape("".join(lines[start:end])) + "</pre>",
            ))
            table = True
        elif token.type == "table_close":
            table = False
        elif not table:
            rendered_tokens.append(token)

    markup = MARKDOWN.renderer.render(rendered_tokens, MARKDOWN.options, {})
    soup = BeautifulSoup(markup, "html.parser")
    for image in soup.find_all("img"):
        image.replace_with(f"{image.get('alt', '')} ({image.get('src', '')})")
    for pre in soup.find_all("pre"):
        # PB970 ignores CSS borders and backgrounds here. Reuse the v3 attributes.
        frame = soup.new_tag("table", border="1", cellpadding="6",
                             cellspacing="0", width="100%")
        row = soup.new_tag("tr")
        cell = soup.new_tag("td", bgcolor="#E8E8E8")
        pre.replace_with(frame)
        frame.append(row)
        row.append(cell)
        cell.append(pre)
    return str(soup)


def publish(title, markdown, request_id):
    publication_id = "tg2book-publish-" + sha256(request_id.encode("ascii")).hexdigest()
    filename = publication_id + ".epub"
    with TemporaryDirectory(prefix="tg2book-publish-") as directory:
        path = Path(directory) / filename
        create_epub(title, "tg2book", render_markdown(markdown), str(path),
                    identifier=publication_id, eink=True)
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
        supplied = request.headers.get("Authorization", "").encode(errors="surrogateescape")
        if not compare_digest(supplied, authorization):
            return web.json_response({"status": "unauthorized"}, status=401)
        if request.content_type != "application/json" or "Content-Encoding" in request.headers:
            return web.json_response({"status": "unsupported_media_type"}, status=415)
        if lock.locked():
            return web.json_response({"status": "busy"}, status=503)
        async with lock:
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
    return app


@asynccontextmanager
async def publication_listener():
    bind = os.getenv("TG2BOOK_PUBLISH_BIND")
    if not bind:
        yield
        return
    address = ip_address(bind)
    if not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError("TG2BOOK_PUBLISH_BIND requires a private IP literal")
    token = os.getenv("TG2BOOK_PUBLISH_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", token):
        raise ValueError("TG2BOOK_PUBLISH_TOKEN requires 32–256 bearer characters")
    port = int(os.getenv("TG2BOOK_PUBLISH_PORT", "8765"))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid TG2BOOK_PUBLISH_PORT")
    runner = web.AppRunner(create_app(token), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, bind, port).start()
        yield
    finally:
        await runner.cleanup()
