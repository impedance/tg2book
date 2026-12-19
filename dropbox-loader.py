# -*- coding: utf-8 -*-
from hashlib import sha256

import dropbox
import requests
import sys
import os
from dotenv import load_dotenv

load_dotenv()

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
    block_size = 4 * 1024 * 1024
    combined = sha256()
    for offset in range(0, len(data), block_size):
        combined.update(sha256(data[offset:offset + block_size]).digest())
    content_hash = combined.hexdigest()

    # Dropbox add mode returns existing metadata for an identical file.
    metadata = dbx.files_upload(
        data, path, mode=dropbox.files.WriteMode.add, autorename=False,
        content_hash=content_hash,
    )
    return (isinstance(metadata, dropbox.files.FileMetadata)
            and metadata.path_lower == path.lower() and metadata.size == len(data)
            and metadata.content_hash == content_hash)


def upload_file(local_path, dropbox_path, access_token, *, verified_sha256=None,
                single_attempt=False):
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
        print(f"[LOADER] Ошибка Dropbox API: {e.error}", file=sys.stderr)
        print(f"[LOADER] Тип ошибки: {type(e.error)}", file=sys.stderr)
        if hasattr(e.error, 'get_upload_error'):
            print(f"[LOADER] Детали ошибки загрузки: {e.error.get_upload_error()}", file=sys.stderr)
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
    args = parser.parse_args()

    access_token = args.access_token or os.getenv("TG2BOOK_LOADER_ACCESS_TOKEN")
    if not access_token:
        parser.error("--access-token is required without TG2BOOK_LOADER_ACCESS_TOKEN")

    print(f"[LOADER] Запуск с параметрами:")
    print(f"[LOADER] local_path: {args.local_path}")
    print(f"[LOADER] dropbox_path: {args.dropbox_path}")

    success = upload_file(args.local_path, args.dropbox_path, access_token,
                          verified_sha256=args.verified_sha256, single_attempt=args.single_attempt)
    if success:
        print(f"[LOADER] Успешно завершено!")
    else:
        print(f"[LOADER] Завершено с ошибкой!", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()