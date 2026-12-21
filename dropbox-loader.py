# -*- coding: utf-8 -*-
from hashlib import sha256

import dropbox
import requests
import sys
import os
from dotenv import load_dotenv

load_dotenv()

from publication_names import (  # noqa: E402
    bounded_title,
    collision_filename,
    core_matches_title,
    human_filename,
    parse_human_filename,
)

MAX_EPUB_BYTES = 8 * 1024 * 1024


def dropbox_content_hash(data):
    block_size = 4 * 1024 * 1024
    combined = sha256()
    for offset in range(0, len(data), block_size):
        combined.update(sha256(data[offset:offset + block_size]).digest())
    return combined.hexdigest()

class SingleAttemptSession(requests.Session):
    """Allow at most one HTTP transmission per illustrated uploader invocation."""

    def __init__(self):
        super().__init__()
        self.sent = False

    def send(self, request, **kwargs):
        if self.sent:
            raise requests.ConnectionError("Repeat illustrated upload suppressed")
        self.sent = True
        kwargs["allow_redirects"] = False
        return super().send(request, **kwargs)


def upload_verified(dbx, data, path, digest):
    if sha256(data).hexdigest() != digest:
        return False
    content_hash = dropbox_content_hash(data)

    # Dropbox add mode returns existing metadata for an identical file.
    metadata = dbx.files_upload(
        data, path, mode=dropbox.files.WriteMode.add, autorename=False,
        content_hash=content_hash,
    )
    return (isinstance(metadata, dropbox.files.FileMetadata)
            and metadata.path_lower == path.lower() and metadata.size == len(data)
            and metadata.content_hash == content_hash)


class _FailClosed(Exception):
    """A suitable existing candidate could not be verified; do not upload."""


MAX_FOLDER_ENTRIES = 2000
MAX_CANDIDATE_DOWNLOADS = 32


def _list_folder_entries(dbx, folder):
    # Real Dropbox expects a path without a trailing slash; root is "".
    result = dbx.files_list_folder(folder.rstrip("/"), limit=1000)
    entries = []
    while True:
        entries.extend(result.entries)
        if len(entries) > MAX_FOLDER_ENTRIES:
            raise _FailClosed("folder scan bound exceeded")
        if not result.has_more:
            return entries
        result = dbx.files_list_folder_continue(result.cursor)


def _download_bytes(dbx, path_lower):
    metadata, response = dbx.files_download(path_lower)
    data = response if isinstance(response, (bytes, bytearray)) else response.content
    return metadata, bytes(data)


def _is_path_conflict(exc):
    """Typed Dropbox path/conflict detection (no string matching)."""
    error = getattr(exc, "error", None)
    try:
        if error is not None and error.is_path():
            reason = error.get_path().reason
            return reason is not None and reason.is_conflict()
    except Exception:
        return False
    return False


def _entry_is_same_publication(dbx, entry, data, content_hash, identifier,
                               identity8, sanitized, legacy_name, downloads,
                               verified=False):
    """Whether an existing entry is this publication.

    Returns False for a verified foreign file. Raises _FailClosed when a
    suitable candidate (legacy name or matching human title) cannot be
    verified, so the caller never uploads a possible duplicate.
    """
    is_legacy = bool(legacy_name) and entry.name.lower() == legacy_name.lower()
    parsed = parse_human_filename(entry.name)
    is_candidate = is_legacy
    if parsed is not None and not is_candidate:
        _, raw_core, stripped_core, _ = parsed
        is_candidate = (core_matches_title(raw_core, sanitized, identity8)
                        or core_matches_title(stripped_core, sanitized, identity8))
    if not is_candidate:
        return False
    if verified:
        # Byte-identical publications (ready EPUB, deterministic illustrated
        # EPUB): Dropbox content_hash plus size is the identity, checked
        # against metadata without downloading. Identifier matching is
        # reserved for Markdown, whose rebuilt ZIP bytes may differ.
        return entry.size == len(data) and entry.content_hash == content_hash
    if identifier:
        # Markdown and illustrated publications carry dc:identifier; a
        # legacy name alone is never trusted.
        if entry.size > MAX_EPUB_BYTES:
            return False
        if downloads[0] >= MAX_CANDIDATE_DOWNLOADS:
            raise _FailClosed("candidate download bound exceeded")
        downloads[0] += 1
        from ready_epub import epub_identifier

        try:
            _, blob = _download_bytes(dbx, entry.path_lower)
        except Exception:
            raise _FailClosed("candidate download failed") from None
        return epub_identifier(blob) == identifier
    return False


def _candidate_priority(entry, sanitized, identity8, legacy_name):
    """0 = own deterministic suffix, 1 = legacy name, 2 = bare title."""
    parsed = parse_human_filename(entry.name)
    if parsed is not None:
        _, raw_core, stripped_core, _ = parsed
        for core in (raw_core, stripped_core):
            if core_matches_title(core, sanitized, identity8):
                return 0 if identity8 and core.endswith("-" + identity8) else 2
    if legacy_name and entry.name.lower() == legacy_name.lower():
        return 1
    return None


def upload_publication(dbx, data, folder, *, title, date_part, identifier=None,
                       verified_sha256=None, legacy_name=None, write_dbx_factory=None):
    """Upload under a human name, or return the existing copy's name.

    Returns ``(filename, size)`` or ``None`` when the outcome is not
    confirmed. Existing files are only ever returned, never overwritten:
    uploads use add mode, and a path conflict re-resolves instead of
    replacing another publication that happens to share the title.
    """
    if verified_sha256 is not None and sha256(data).hexdigest() != verified_sha256:
        return None
    if not identifier and not verified_sha256:
        return None
    content_hash = dropbox_content_hash(data)
    sanitized = bounded_title(title)
    if verified_sha256:
        identity8 = verified_sha256[:8]
    else:
        # Markdown identifiers are ``tg2book-publish-<sha256(request_id)>``;
        # the filename truncation marker uses that hash prefix directly.
        tail = identifier.rsplit("-", 1)[-1]
        identity8 = (tail[:8] if len(tail) == 64 and all(c in "0123456789abcdef" for c in tail)
                     else sha256(identifier.encode("utf-8")).hexdigest()[:8])
    date_prefix = folder.rstrip("/") + "/"
    for _attempt in range(16):
        try:
            entries = _list_folder_entries(dbx, folder)
            downloads = [0]
            # Only file entries take part in identity matching (folders
            # have path_lower but no size/content_hash); every entry name
            # still blocks reuse below. Own deterministic-suffix names are
            # checked before other candidates so repeats normally verify
            # at most their own suffixed copy and the bare name.
            candidates = []
            for entry in entries:
                if not (hasattr(entry, "size") and hasattr(entry, "content_hash")):
                    continue
                priority = _candidate_priority(entry, sanitized, identity8, legacy_name)
                if priority is not None:
                    candidates.append((priority, entry))
            for _priority, entry in sorted(candidates, key=lambda item: item[0]):
                if _entry_is_same_publication(
                        dbx, entry, data, content_hash, identifier, identity8,
                        sanitized, legacy_name, downloads,
                        verified=verified_sha256 is not None):
                    return entry.name, entry.size
        except _FailClosed:
            return None
        except Exception:
            return None
        taken = {entry.name.lower() for entry in entries}
        name = human_filename(date_part, sanitized, identity8)
        if name.lower() in taken:
            name = collision_filename(date_part, sanitized, identity8)
            counter = 2
            while name.lower() in taken:
                name = collision_filename(date_part, sanitized, identity8,
                                          counter=counter)
                counter += 1
        # A fresh single-transmission write client per attempt: the read
        # client above may be reused for listing/downloads, but a write is
        # sent exactly once (no redirects, no SDK replay) per attempt.
        writer = write_dbx_factory() if write_dbx_factory is not None else dbx
        try:
            metadata = writer.files_upload(
                data, date_prefix + name, mode=dropbox.files.WriteMode.add,
                autorename=False, content_hash=content_hash,
            )
        except Exception as exc:
            if _is_path_conflict(exc):
                continue
            return None
        if (metadata.path_lower == (date_prefix + name).lower()
                and metadata.size == len(data)
                and metadata.content_hash == content_hash):
            return metadata.name or name, metadata.size
        return None
    return None


def upload_file(local_path, dropbox_path, access_token, *, verified_sha256=None,
                single_attempt=False, publication_title=None, publication_date=None,
                epub_identifier_value=None, publication_legacy_name=None):
    """
    Загружает файл в ЛЮБУЮ папку Dropbox
    Пример пути: "/Work/Project/docs/file.txt"
    """
    try:
        print(f"[LOADER] Инициализация Dropbox клиента...")
        
        print(f"[LOADER] Локальный файл: {local_path}")
        print(f"[LOADER] Исходный путь Dropbox: {dropbox_path}")
        
        # Проверка существования локального файла
        if not os.path.exists(local_path):
            print(f"[LOADER] ОШИБКА: Локальный файл не найден: {local_path}", file=sys.stderr)
            return False
            
        file_size = os.path.getsize(local_path)
        print(f"[LOADER] Размер локального файла: {file_size} байт")
        
        # Проверка и нормализация пути
        if not dropbox_path.startswith('/'):
            dropbox_path = '/' + dropbox_path
            print(f"[LOADER] Путь нормализован: {dropbox_path}")
        else:
            print(f"[LOADER] Путь уже корректный: {dropbox_path}")
            
        print(f"[LOADER] Финальный путь в Dropbox: {dropbox_path}")
        print(f"[LOADER] Начинаем загрузку...")
        
        with open(local_path, "rb") as f:
            file_content = f.read()
            print(f"[LOADER] Файл прочитан, размер: {len(file_content)} байт")
            
            if publication_title is not None:
                if not publication_date or not (epub_identifier_value or verified_sha256):
                    return False
                folder = dropbox_path.rsplit("/", 1)[0] + "/"
                # Reading (list/download) before the single add upload is
                # idempotent; retries stay disabled so an uncertain upload
                # is never silently replayed here. A user-requested retry
                # re-resolves the existing copy by identifier/content hash.
                # Writes use a fresh SingleAttemptSession client per attempt
                # (no redirects or lower-layer replay); reads use the
                # standard client.
                dbx = dropbox.Dropbox(access_token, max_retries_on_error=0,
                                      max_retries_on_rate_limit=0)

                def write_client():
                    return dropbox.Dropbox(
                        access_token, session=SingleAttemptSession(),
                        max_retries_on_error=0, max_retries_on_rate_limit=0)

                resolved = upload_publication(
                    dbx, file_content, folder, title=publication_title,
                    date_part=publication_date, identifier=epub_identifier_value,
                    verified_sha256=verified_sha256,
                    legacy_name=publication_legacy_name,
                    write_dbx_factory=write_client,
                )
                if resolved is None:
                    return False
                filename, size = resolved
                print(f"TG2BOOK_FILENAME={filename}")
                print(f"TG2BOOK_BYTES={size}")
                print(f"Файл загружен в: {folder}{filename}")
                return True
            if single_attempt:
                if verified_sha256 is None:
                    return False
                # requests defaults to zero adapter retries; the session also
                # rejects redirects and the SDK's expired-token resend.
                with SingleAttemptSession() as session:
                    dbx = dropbox.Dropbox(access_token, session=session,
                                          max_retries_on_error=0, max_retries_on_rate_limit=0)
                    return upload_verified(dbx, file_content, dropbox_path, verified_sha256)
            dbx = dropbox.Dropbox(access_token)
            if verified_sha256 is not None:
                return upload_verified(dbx, file_content, dropbox_path, verified_sha256)
            result = dbx.files_upload(
                file_content,
                dropbox_path,
                mode=dropbox.files.WriteMode.overwrite
            )
            
            print(f"[LOADER] Загрузка завершена успешно!")
            print(f"[LOADER] Dropbox file ID: {result.id}")
            print(f"[LOADER] Dropbox file size: {result.size}")
            print(f"[LOADER] Dropbox path confirmed: {result.path_display}")
            print(f"Файл загружен в: {result.path_display}")
            return True
            
    except dropbox.exceptions.ApiError as e:
        # Log only the error type/tag, never the whole SDK response.
        print(f"[LOADER] Ошибка Dropbox API: {type(e.error).__name__}", file=sys.stderr)
    except FileNotFoundError as e:
        print(f"[LOADER] Файл не найден: {e}", file=sys.stderr)
    except PermissionError as e:
        print(f"[LOADER] Нет прав доступа к файлу: {e}", file=sys.stderr)
    except Exception as e:
        print(f"[LOADER] Неожиданная ошибка: {e}", file=sys.stderr)
        print(f"[LOADER] Тип ошибки: {type(e)}", file=sys.stderr)
    return False

import argparse

def main():
    parser = argparse.ArgumentParser(description="Загрузка файла в Dropbox.")
    parser.add_argument("local_path", help="Путь к локальному файлу")
    parser.add_argument("dropbox_path", help="Полный путь в Dropbox")
    parser.add_argument("--access-token", help="Доступный токен Dropbox")
    parser.add_argument("--verified-sha256")
    parser.add_argument("--single-attempt", action="store_true")
    parser.add_argument("--publication-title")
    parser.add_argument("--publication-date")
    parser.add_argument("--epub-identifier")
    parser.add_argument("--publication-legacy-name")
    args = parser.parse_args()

    access_token = args.access_token or os.getenv("TG2BOOK_LOADER_ACCESS_TOKEN")
    if not access_token:
        parser.error("--access-token is required without TG2BOOK_LOADER_ACCESS_TOKEN")

    print(f"[LOADER] Запуск с параметрами:")
    print(f"[LOADER] local_path: {args.local_path}")
    print(f"[LOADER] dropbox_path: {args.dropbox_path}")

    success = upload_file(args.local_path, args.dropbox_path, access_token,
                          verified_sha256=args.verified_sha256, single_attempt=args.single_attempt,
                          publication_title=args.publication_title,
                          publication_date=args.publication_date,
                          epub_identifier_value=args.epub_identifier,
                          publication_legacy_name=args.publication_legacy_name)
    if success:
        print(f"[LOADER] Успешно завершено!")
    else:
        print(f"[LOADER] Завершено с ошибкой!", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()