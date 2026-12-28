import logging
import os
import re
import subprocess
import time
import requests
import dotenv
import yt_dlp

from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import or_

dotenv.load_dotenv()

KARATUBEVPN_API_URL = os.getenv("KARATUBEVPN_API_URL", "http://127.0.0.1:8000")
INBOX = Path(os.getenv("DOWNLOAD_FOLDER", "/app/downloads")).resolve()
OUTPUT = Path(os.getenv("OUTPUT_FOLDER", "/app/songs")).resolve()
LOG_DIR = Path(os.getenv("LOG_FOLDER", "/app/logs")).resolve()
TARGET_LUFS = os.getenv("TARGET_LUFS", "-16")
POLL_SECONDS = int(os.getenv("TIME_SLEEP", "30"))
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "8"))
RETRY_BASE_SECONDS = int(os.getenv("RETRY_BASE_SECONDS", "60"))
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
YT_BASE_URL = "https://www.youtube.com/watch?v="

for folder in (INBOX, OUTPUT, LOG_DIR):
    folder.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        TimedRotatingFileHandler(
            LOG_DIR / "karatuben.log",
            when="midnight",
            interval=1,
            backupCount=3,
            encoding="utf-8",
        ),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)
db = SQLAlchemy()


class Song(db.Model):
    # Kept for compatibility with the existing table and queue producer.
    youtubeid = db.Column(db.String(100), primary_key=True)
    name = db.Column(db.String(100))
    artist = db.Column(db.String(100))
    downloaded = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.current_timestamp())
    updated_at = db.Column(
        db.DateTime,
        server_default=db.func.current_timestamp(),
        onupdate=db.func.current_timestamp(),
    )
    status = db.Column(db.String(20), default="pending", nullable=False)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    next_attempt_at = db.Column(db.DateTime)
    claimed_at = db.Column(db.DateTime)
    last_error = db.Column(db.Text)


app = Flask(__name__)
db_user = os.getenv("MYSQL_USER", "root")
db_pass = os.getenv("MYSQL_ROOT_PASSWORD", "")
db_host = os.getenv("MYSQL_HOST", "localhost")
db_port = os.getenv("MYSQL_PORT", "3306")
db_name = os.getenv("MYSQL_DATABASE", "karatube")
app.config["SQLALCHEMY_DATABASE_URI"] = (
    f"mysql+pymysql://{db_user}:{db_pass}@{db_host}:{db_port}/{db_name}"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "connect_args": {"connect_timeout": 10, "read_timeout": 30, "write_timeout": 30}
}
db.init_app(app)


def restart_karatubenvpn(timeout=120):
    base_url = os.environ["KARATUBEVPN_API_URL"].rstrip("/")
    status_url = f"{base_url}/v1/vpn/status"
    username = os.getenv("GLUETUN_API_USER")
    password = os.getenv("GLUETUN_API_PASSWORD")
    if (username is None) != (password is None):
        raise RuntimeError("Set both GLUETUN_API_USER and GLUETUN_API_PASSWORD")
    auth = (username, password) if username is not None else None
    logger.info("Starting Karatubenvpn restart; waiting up to %s seconds for running status", timeout)

    try:
        logger.info("Requesting Karatubenvpn stop")
        response = requests.put(status_url, json={"status": "stopped"}, auth=auth, timeout=15)
        response.raise_for_status()
        logger.info("Karatubenvpn stop request accepted (HTTP %s)", response.status_code)

        logger.info("Requesting Karatubenvpn start")
        response = requests.put(status_url, json={"status": "running"}, auth=auth, timeout=15)
        response.raise_for_status()
        logger.info("Karatubenvpn start request accepted (HTTP %s)", response.status_code)
    except requests.RequestException:
        logger.exception("Karatubenvpn restart request failed")
        raise

    deadline = time.monotonic() + timeout
    attempt = 0

    while time.monotonic() < deadline:
        attempt += 1
        try:
            response = requests.get(status_url, auth=auth, timeout=10)
            response.raise_for_status()
            vpn_status = response.json().get("status")
            logger.info("Karatubenvpn status check %d: %s", attempt, vpn_status)
            if vpn_status == "running":
                logger.info("Karatubenvpn restart completed successfully")
                return True
        except requests.RequestException:
            logger.warning("Karatubenvpn status check %d failed", attempt, exc_info=True)
        except (ValueError, AttributeError):
            logger.warning("Karatubenvpn status check %d returned invalid JSON", attempt, exc_info=True)

        time.sleep(2)

    logger.error("Karatubenvpn did not report running within %s seconds", timeout)
    raise TimeoutError("Karatube VPN did not reconnect within the timeout.")


def download_media(song_id: str) -> Path:
    """Download a media URL using yt-dlp's regular extractor behavior."""
    if not ID_PATTERN.fullmatch(song_id):
        raise ValueError("Invalid media ID")
    source_url = YT_BASE_URL + song_id
    ydl_options = {
        "outtmpl": str(INBOX / f"{song_id}.%(ext)s"),
        "format": "bestvideo*+bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
        "retries": 2,
        "fragment_retries": 2,
        # The local bgutil HTTP service generates YouTube PO tokens on demand.
        "extractor_args": {
            "youtubepot-bgutilhttp": {
                "base_url": os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416")
            }
        },
    }
    cookies_file = os.getenv("YT_COOKIES_FILE")
    if cookies_file:
        cookie_path = Path(cookies_file)
        if not cookie_path.is_file():
            raise FileNotFoundError(f"YT_COOKIES_FILE does not exist: {cookie_path}")
        ydl_options["cookiefile"] = str(cookie_path)
        logger.info("Using configured YouTube cookie file at %s", cookie_path)
    else:
        logger.info("No YT_COOKIES_FILE configured; trying YouTube without cookies")

    last_progress_percent = -10

    def report_progress(status):
        nonlocal last_progress_percent
        if status.get("status") == "finished":
            logger.info("yt-dlp finished transferring %s", song_id)
            return
        if status.get("status") != "downloading":
            return
        total = status.get("total_bytes") or status.get("total_bytes_estimate")
        downloaded = status.get("downloaded_bytes", 0)
        if total:
            percent = int(downloaded * 100 / total)
            if percent >= last_progress_percent + 10:
                last_progress_percent = (percent // 10) * 10
                logger.info("Download progress for %s: %s%%", song_id, percent)

    logger.info("Starting YouTube download for %s", song_id)
    ydl_options["progress_hooks"] = [report_progress]
    for attempt in range(2):
        last_progress_percent = -10
        try:
            with yt_dlp.YoutubeDL(ydl_options) as ydl:
                info = ydl.extract_info(source_url, download=True)
                candidates = []
                for value in (info.get("filepath"), info.get("_filename"), ydl.prepare_filename(info)):
                    if value:
                        path = Path(value)
                        candidates.extend((path, path.with_suffix(".mp4")))
                for candidate in candidates:
                    candidate = candidate.resolve()
                    if candidate.parent == INBOX and candidate.is_file() and candidate.stat().st_size:
                        logger.info(
                            "Download complete for %s: %s (%d bytes)",
                            song_id,
                            candidate.name,
                            candidate.stat().st_size,
                        )
                        return candidate
        except Exception:
            if attempt:
                logger.exception("YouTube download still failed after Karatubenvpn restart for %s", song_id)
                raise

            logger.exception("YouTube download failed for %s; restarting Karatubenvpn", song_id)
            restart_succeeded = True
            try:
                restart_karatubenvpn()
                logger.info("Karatubenvpn restart completed after YouTube download failure for %s", song_id)
            except Exception as restart_error:
                restart_succeeded = False
                logger.error(
                    "Karatubenvpn restart failed after YouTube download failure for %s: %s",
                    song_id,
                    restart_error,
                )
            if not restart_succeeded:
                raise
            logger.info("Retrying YouTube download once after Karatubenvpn restart for %s", song_id)
    raise FileNotFoundError(f"yt-dlp produced no media file for {song_id}")


def normalize_media(source: Path, destination: Path) -> None:
    logger.info("Normalizing %s to %s", source.name, destination.name)
    temporary = destination.with_name(f".{destination.stem}.partial{destination.suffix}")
#    command = [
#        "ffmpeg-normalize", str(source), "-c:a", "aac", "-b:a", "256k",
#        "-nt", "ebu", "-t", TARGET_LUFS, "-o", str(temporary),
#    ]
    command = [
        "ffmpeg-normalize", str(source),
        "-nt", "ebu",
        "-t", TARGET_LUFS,
        "-tp", "-1.5",
        "-c:a", "aac",
        "-b:a", "256k",
        "-o", str(temporary),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=3600)
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError("Normalizer completed without producing a non-empty file")
        os.replace(temporary, destination)
        logger.info(
            "Normalization complete: %s (%d bytes)", destination.name, destination.stat().st_size
        )
    finally:
        temporary.unlink(missing_ok=True)


def claim_one():
    """Claim one due row under a short transaction, safe across worker replicas."""
    with db.session.begin():
        query = (
            Song.query.filter(
                Song.downloaded == 0,
                or_(
                    Song.status.in_(["pending", "retry"])
                    & or_(Song.next_attempt_at.is_(None), Song.next_attempt_at <= datetime.utcnow()),
                    (Song.status == "processing")
                    & (Song.claimed_at <= datetime.utcnow() - timedelta(hours=1)),
                ),
            )
            .order_by(Song.created_at)
            .with_for_update(skip_locked=True)
        )
        song = query.first()
        if song is None:
            return None
        song.status = "processing"
        song.attempts = (song.attempts or 0) + 1
        song.claimed_at = datetime.utcnow()
        db.session.flush()
        logger.info(
            "Claimed song %s (attempt %s): %s - %s",
            song.youtubeid,
            song.attempts,
            song.artist or "",
            song.name or "",
        )
        return song.youtubeid, song.name, song.artist, song.attempts


def record_failure(song_id: str, attempts: int, error: Exception) -> None:
    # Invalid IDs are terminal; extractor and network failures get bounded retries.
    terminal = isinstance(error, ValueError) or attempts >= MAX_ATTEMPTS
    wait = min(RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)), 6 * 60 * 60)
    with db.session.begin():
        song = db.session.get(Song, song_id)
        song.status = "failed" if terminal else "retry"
        song.last_error = str(error)[:4000]
        song.claimed_at = None
        song.next_attempt_at = None if terminal else datetime.utcnow() + timedelta(seconds=wait)
    logger.warning(
        "Song %s failed on attempt %s (terminal=%s, retry delay=%ss): %s",
        song_id,
        attempts,
        terminal,
        0 if terminal else wait,
        error,
    )


def process_one() -> bool:
    logger.debug("Checking database for a due song")
    claimed = claim_one()
    if claimed is None:
#        logger.info("No due songs in the queue; checking again in %s seconds", POLL_SECONDS)
        return False
    song_id, name, artist, attempts = claimed
    try:
        logger.info("Processing song %s: %s - %s", song_id, artist or "", name or "")
        source = download_media(song_id)
        destination = OUTPUT / f"{song_id}.mp4"
        normalize_media(source, destination)
        with db.session.begin():
            song = db.session.get(Song, song_id)
            song.downloaded = 1
            song.status = "done"
            song.last_error = None
            song.next_attempt_at = None
            song.claimed_at = None
        source.unlink(missing_ok=True)
        logger.info("Processed %s - %s (%s)", artist or "", name or song_id, song_id)
    except Exception as error:
        db.session.rollback()
        record_failure(song_id, attempts, error)
        return True
    return True


def run_worker() -> None:
    restart_karatubenvpn()
    logger.info(
        "Worker started (poll=%ss, max_attempts=%s, inbox=%s, output=%s)",
        POLL_SECONDS,
        MAX_ATTEMPTS,
        INBOX,
        OUTPUT,
    )
    while True:
        with app.app_context():
            try:
                processed = process_one()
            except Exception:
                # The session is only valid while the Flask context is active.
                db.session.rollback()
                logger.exception("Worker iteration failed")
                processed = False
            finally:
                db.session.remove()
        if not processed:
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    run_worker()
