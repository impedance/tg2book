# This module contains functions for interacting with Dropbox.
import os
import subprocess
import logging
import requests
import argparse
from pathlib import Path
import sys
import re

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

from publication_names import bounded_title, today_iso  # noqa: E402

def redact_access_token(text):
    """Redacts the access token from the given text."""
    return re.sub(r'"access_token": ".*?"', '"access_token": "..."', text)

def refresh_access_token(*, timeout=None):
    """Refreshes the Dropbox access token."""
    url = "https://api.dropbox.com/oauth2/token"
    data = {
        "grant_type": "refresh_token",
        "refresh_token": os.getenv("DROPBOX_REFRESH_TOKEN")
    }
    app_key = os.getenv("DROPBOX_APP_KEY")
    app_secret = os.getenv("DROPBOX_APP_SECRET")

    options = {"timeout": timeout} if timeout is not None else {}
    response = requests.post(url, data=data, auth=(app_key, app_secret), **options)
    
    if response.status_code == 200:
        access_token = response.json()["access_token"]
        return access_token
    else:
        logging.error(f"Failed to refresh access token: {response.status_code}")
        return None

DROPBOX_FOLDER = "/Apps/Dropbox PocketBook/from-bot/"

def upload_to_dropbox(file_path, custom_filename=None, *, confirmed=False,
                      verified_sha256=None, single_attempt=False):
    """Uploads a file to Dropbox."""
    if single_attempt and not (confirmed and verified_sha256):
        raise ValueError("single_attempt requires a verified upload")
    if confirmed:
        filename = custom_filename or os.path.basename(file_path)
        if verified_sha256 is None:
            return _upload_confirmed(file_path, filename)
        return _upload_confirmed(file_path, filename, verified_sha256=verified_sha256,
                                 single_attempt=single_attempt)
    try:
        logging.info(f"Начинаем загрузку файла: {file_path}")
        
        # Проверяем существование локального файла
        if not os.path.exists(file_path):
            logging.error(f"Локальный файл не существует: {file_path}")
            return False
        
        file_size = os.path.getsize(file_path)
        logging.info(f"Размер файла: {file_size} байт")

        # Refresh access token
        logging.info("Получаем access token...")
        access_token = refresh_access_token()

        if not access_token:
            logging.error("Failed to obtain access token. Aborting upload.")
            return False

        logging.info("Access token получен успешно")

        # Формируем путь в Dropbox (добавляем имя файла к папке)
        filename = custom_filename if custom_filename else os.path.basename(file_path)
        dropbox_folder = DROPBOX_FOLDER
        dropbox_full_path = dropbox_folder + filename
        
        logging.info(f"Локальный файл: {file_path}")
        logging.info(f"Папка в Dropbox: {dropbox_folder}")
        logging.info(f"Полный путь в Dropbox: {dropbox_full_path}")

        # Construct the upload command
        command = [
            "python3",
            "dropbox-loader.py",
            file_path,
            dropbox_full_path,
            "--access-token",
            access_token
        ]
        
        # Логируем команду (без токена)
        safe_command = command.copy()
        safe_command[-1] = "***HIDDEN***"
        logging.info(f"Команда для выполнения: {safe_command}")

        # Execute the command
        logging.info("Выполняем команду загрузки...")
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = process.communicate()

        # Decode bytes to string if needed
        if isinstance(stdout, bytes):
            stdout = stdout.decode()
        if isinstance(stderr, bytes):
            stderr = stderr.decode()

        logging.info(f"Stdout: {stdout.strip()}")
        
        # Check if upload was actually successful by looking at stdout
        if "Успешно завершено!" in stdout or "Загрузка завершена успешно!" in stdout:
            logging.info(f"Dropbox upload completed successfully")
            if stderr:
                logging.warning(f"Stderr (warnings): {stderr.strip()}")
            return True
        elif stderr:
            logging.error(f"Stderr: {stderr.strip()}")
            return False
        else:
            logging.info(f"Dropbox upload completed successfully")
            return True

    except Exception as e:
        logging.error(f"Error uploading to Dropbox: {e}")
        return False

def _upload_confirmed(file_path, filename, *, verified_sha256=None, single_attempt=False):
    """Use the existing loader and require both exit success and upload confirmation."""
    if not os.path.isfile(file_path):
        return False
    try:
        access_token = refresh_access_token(timeout=5)
        if not access_token:
            return False
        command = [sys.executable, str(Path(__file__).with_name("dropbox-loader.py")),
                   file_path, DROPBOX_FOLDER + filename]
        if verified_sha256 is not None:
            command.extend(["--verified-sha256=" + verified_sha256])
        if single_attempt:
            command.append("--single-attempt")
        result = subprocess.run(
            command,
            env={**os.environ, "TG2BOOK_LOADER_ACCESS_TOKEN": access_token},
            capture_output=True, timeout=20,
        )
        return result.returncode == 0 and "Успешно завершено!".encode() in result.stdout
    except (OSError, ValueError, KeyError, requests.RequestException, subprocess.TimeoutExpired):
        return False


def upload_publication_to_dropbox(file_path, legacy_name, *, title, identifier=None,
                                  verified_sha256=None):
    """Upload via the loader's publication resolver; return (filename, size).

    The loader returns the truthful physical name: the existing copy's
    name on a repeat, a collision suffix for a different publication with
    the same title, or the new human-readable name.
    """
    if not os.path.isfile(file_path) or not (identifier or verified_sha256):
        return None
    try:
        access_token = refresh_access_token(timeout=5)
        if not access_token:
            return None
        command = [sys.executable, str(Path(__file__).with_name("dropbox-loader.py")),
                   file_path, DROPBOX_FOLDER + legacy_name,
                   "--publication-title=" + bounded_title(title),
                   "--publication-date=" + today_iso(),
                   "--publication-legacy-name=" + legacy_name]
        if identifier:
            command.extend(["--epub-identifier=" + identifier])
        if verified_sha256 is not None:
            command.extend(["--verified-sha256=" + verified_sha256])
        result = subprocess.run(
            command,
            env={**os.environ, "TG2BOOK_LOADER_ACCESS_TOKEN": access_token},
            capture_output=True, timeout=20,
        )
    except (OSError, ValueError, KeyError, requests.RequestException, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or "Успешно завершено!".encode() not in result.stdout:
        return None
    filename = size = None
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("TG2BOOK_FILENAME="):
            filename = line.removeprefix("TG2BOOK_FILENAME=").strip()
        elif line.startswith("TG2BOOK_BYTES="):
            try:
                size = int(line.removeprefix("TG2BOOK_BYTES=").strip())
            except ValueError:
                return None
    if (not filename or "/" in filename or "\\" in filename or "\x00" in filename
            or not filename.endswith(".epub") or len(filename.encode("utf-8")) > 255
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in filename)
            or size is None or size <= 0):
        return None
    return filename, size


def manual_upload(file_path):
    """Manually triggers a Dropbox upload and displays logs."""
    logging.info(f"Starting manual upload for: {file_path}")
    success = upload_to_dropbox(file_path)
    if success:
        logging.info(f"Manual upload for {file_path} completed successfully.")
    else:
        logging.error(f"Manual upload for {file_path} failed.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manually upload a file to Dropbox.")
    parser.add_argument("file_path", help="The path to the file to upload.")
    args = parser.parse_args()

    manual_upload(args.file_path)