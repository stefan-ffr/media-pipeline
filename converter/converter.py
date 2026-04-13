"""
Media Converter Service – v2
- Watchdog auf /output/movies + /output/series
- FFmpeg H.265 mit CPU / Intel QSV / NVIDIA NVENC / AMD AMF
- Audio-Transcode: AC3/DTS → AAC (optional)
- SQLite Job-Queue
- REST-API auf Port 8766 (Queue-Status für Web-UI)
- Telegram-Benachrichtigungen
"""

import os, sqlite3, subprocess, json, logging, time, shutil, threading, io
from pathlib import Path
from datetime import datetime

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

logging.basicConfig(level=logging.INFO, format="%(asctime)s [CONVERTER] %(message)s")
log = logging.getLogger(__name__)

# ─── Config ──────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
OUTPUT_MOVIES    = Path(os.getenv("OUTPUT_MOVIES", "/output/movies"))
OUTPUT_SERIES    = Path(os.getenv("OUTPUT_SERIES", "/output/series"))
SETTINGS_FILE    = Path(os.getenv("SETTINGS_FILE", "/data/settings.json"))
WORK_DIR         = Path(os.getenv("WORK_DIR", "/tmp/converter"))
DB_PATH          = Path(os.getenv("DB_PATH", "/data/converter.db"))

# Lokale Defaults (überschrieben durch settings.json wenn vorhanden)
CRF              = int(os.getenv("H265_CRF", "23"))
PRESET           = os.getenv("H265_PRESET", "medium")
MIN_SIZE_MB      = float(os.getenv("MIN_SIZE_MB", "50"))
HW_ENCODING      = os.getenv("HW_ENCODING", "cpu")       # cpu|qsv|nvenc|amf
AUDIO_TRANSCODE  = os.getenv("AUDIO_TRANSCODE", "false").lower() == "true"
AUDIO_BITRATE    = os.getenv("AUDIO_BITRATE", "192k")
SKIP_H265        = os.getenv("SKIP_ALREADY_H265", "true").lower() == "true"

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".flv", ".webm"}
WORK_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

# ─── Settings (shared mit Renamer) ────────────────────────────────────────────
def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text())
        except Exception:
            pass
    return {}

def get_setting(key: str, default):
    return load_settings().get(key, default)

# ─── HW Encoding Codec Map ────────────────────────────────────────────────────
HW_CODEC_MAP = {
    "cpu":   {"vcodec": "libx265",    "extra": []},
    "qsv":   {"vcodec": "hevc_qsv",   "extra": ["-load_plugin", "hevc_hw", "-global_quality", "23"]},
    "nvenc": {"vcodec": "hevc_nvenc", "extra": ["-preset", "p4", "-rc", "vbr", "-cq", "23"]},
    "amf":   {"vcodec": "hevc_amf",   "extra": ["-quality", "balanced", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"]},
}

# ─── Database ─────────────────────────────────────────────────────────────────
_db_lock = threading.Lock()

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def db_init():
    with _db_lock, db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                size_mb REAL,
                size_after_mb REAL,
                savings_pct REAL,
                codec_used TEXT,
                error TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                started_at TEXT,
                finished_at TEXT
            )
        """)
        conn.commit()

def db_add(path: str, size_mb: float) -> bool:
    with _db_lock, db_connect() as conn:
        try:
            conn.execute("INSERT INTO jobs (file_path, size_mb) VALUES (?, ?)", (path, size_mb))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

def db_set(path: str, **kw):
    sets = ", ".join(f"{k}=?" for k in kw)
    vals = list(kw.values()) + [path]
    with _db_lock, db_connect() as conn:
        conn.execute(f"UPDATE jobs SET {sets} WHERE file_path=?", vals)
        conn.commit()

def db_rename(old: str, new: str):
    with _db_lock, db_connect() as conn:
        conn.execute("UPDATE jobs SET file_path=? WHERE file_path=?", (new, old))
        conn.commit()

def db_queued() -> list:
    with _db_lock, db_connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at").fetchall()

def db_jobs(limit: int = 100, status: str = None) -> list:
    with _db_lock, db_connect() as conn:
        if status:
            return conn.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, limit)
            ).fetchall()
        return conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()

def db_stats() -> dict:
    with _db_lock, db_connect() as conn:
        r = conn.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status='queued'     THEN 1 ELSE 0 END) as queued,
                SUM(CASE WHEN status='processing' THEN 1 ELSE 0 END) as processing,
                SUM(CASE WHEN status='done'       THEN 1 ELSE 0 END) as done,
                SUM(CASE WHEN status='failed'     THEN 1 ELSE 0 END) as failed,
                SUM(CASE WHEN status='skipped'    THEN 1 ELSE 0 END) as skipped,
                ROUND(SUM(CASE WHEN status='done' THEN size_mb       ELSE 0 END), 1) as total_before_mb,
                ROUND(SUM(CASE WHEN status='done' THEN size_after_mb ELSE 0 END), 1) as total_after_mb,
                ROUND(AVG(CASE WHEN status='done' THEN savings_pct   END), 1) as avg_savings_pct
            FROM jobs
        """).fetchone()
        return dict(r) if r else {}

# ─── Telegram ─────────────────────────────────────────────────────────────────
def tg_send(text: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        import requests
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"},
            timeout=10
        )
    except Exception as e:
        log.warning(f"Telegram: {e}")

# ─── Codec Detection ─────────────────────────────────────────────────────────
def get_video_codec(path: str) -> str:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "json", path],
            capture_output=True, text=True, timeout=15
        )
        streams = json.loads(r.stdout).get("streams", [])
        return streams[0]["codec_name"] if streams else "unknown"
    except Exception:
        return "unknown"

def get_audio_codec(path: str) -> str:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name", "-of", "json", path],
            capture_output=True, text=True, timeout=15
        )
        streams = json.loads(r.stdout).get("streams", [])
        return streams[0]["codec_name"] if streams else "unknown"
    except Exception:
        return "unknown"

# ─── FFmpeg Conversion ────────────────────────────────────────────────────────
def build_ffmpeg_cmd(src: Path, dst: Path) -> list[str]:
    hw    = get_setting("hw_encoding", HW_ENCODING)
    audio = get_setting("audio_transcode", AUDIO_TRANSCODE)
    abit  = get_setting("audio_bitrate", AUDIO_BITRATE)

    codec_cfg = HW_CODEC_MAP.get(hw, HW_CODEC_MAP["cpu"])
    vcodec = codec_cfg["vcodec"]
    extra  = codec_cfg["extra"]

    cmd = ["ffmpeg", "-i", str(src), "-c:v", vcodec]

    # CPU-spezifisch: CRF + Preset
    if hw == "cpu":
        cmd += ["-crf", str(CRF), "-preset", PRESET]
    else:
        cmd += extra

    cmd += ["-tag:v", "hvc1"]  # Apple-Kompatibilität

    # Audio
    audio_src_codec = get_audio_codec(str(src))
    needs_transcode = audio and audio_src_codec in ("ac3", "dts", "truehd", "eac3", "dts-hd")
    if needs_transcode:
        cmd += ["-c:a", "aac", "-b:a", abit]
        log.info(f"Audio: {audio_src_codec} → AAC {abit}")
    else:
        cmd += ["-c:a", "copy"]

    cmd += ["-c:s", "copy", "-movflags", "+faststart", "-y", str(dst)]
    return cmd, vcodec

def should_convert(p: Path) -> tuple[bool, str]:
    size_mb = p.stat().st_size / 1024 / 1024
    if size_mb < MIN_SIZE_MB:
        return False, f"Zu klein ({size_mb:.0f} MB)"
    if SKIP_H265:
        codec = get_video_codec(str(p))
        if codec in ("hevc", "h265"):
            return False, f"Bereits H.265"
    return True, "OK"

def convert(src: Path) -> dict:
    size_before = src.stat().st_size / 1024 / 1024
    tmp = WORK_DIR / (src.stem + "_h265_tmp.mkv")

    db_set(str(src), status="processing", started_at=datetime.now().isoformat())
    tg_send(f"🔄 *Konvertierung*\n`{src.name}`\n📦 {size_before:.1f} MB")

    try:
        cmd, codec_used = build_ffmpeg_cmd(src, tmp)
        log.info(f"FFmpeg: {' '.join(cmd[:6])}…")
        start = time.time()
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=18000)
        elapsed = time.time() - start

        if result.returncode != 0:
            raise RuntimeError((result.stderr or "")[-600:])
        if not tmp.exists() or tmp.stat().st_size < 1024 * 100:
            raise RuntimeError("Output zu klein oder fehlt")

        size_after   = tmp.stat().st_size / 1024 / 1024
        savings_pct  = round((1 - size_after / size_before) * 100, 1)

        # Atomares Ersetzen: Original → .orig, tmp → .mkv, orig löschen
        backup = src.with_suffix(".orig_bak")
        src.rename(backup)
        dest = src.with_suffix(".mkv")
        tmp.rename(dest)
        backup.unlink()

        if str(dest) != str(src):
            db_rename(str(src), str(dest))

        db_set(str(dest), status="done", size_after_mb=size_after,
               savings_pct=savings_pct, codec_used=codec_used,
               finished_at=datetime.now().isoformat())

        mins = int(elapsed // 60)
        tg_send(
            f"✅ *Fertig*\n`{dest.name}`\n"
            f"📦 {size_before:.1f} GB → {size_after:.1f} GB\n"
            f"💾 *-{savings_pct}%* | ⚙️ {codec_used} | ⏱️ {mins}min"
        )
        log.info(f"Done: {dest.name} — {size_before:.1f}→{size_after:.1f} MB (-{savings_pct}%)")
        return {"status": "done", "savings_pct": savings_pct}

    except Exception as e:
        if tmp.exists():
            tmp.unlink()
        log.error(f"Failed: {src}: {e}")
        db_set(str(src), status="failed", error=str(e)[:500],
               finished_at=datetime.now().isoformat())
        tg_send(f"❌ *Konvertierung fehlgeschlagen*\n`{src.name}`\n`{str(e)[:200]}`")
        return {"status": "failed", "error": str(e)}

# ─── REST API (Port 8766) ─────────────────────────────────────────────────────
api = FastAPI(title="Converter API")
api.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@api.get("/api/stats")
def api_stats():
    return db_stats()

@api.get("/api/jobs")
def api_jobs(limit: int = 50, status: str = None):
    rows = db_jobs(limit, status)
    return {"jobs": [dict(r) for r in rows]}

@api.post("/api/retry/{job_id}")
def api_retry(job_id: int):
    with _db_lock, db_connect() as conn:
        row = conn.execute("SELECT file_path FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return {"error": "Not found"}
        conn.execute("UPDATE jobs SET status='queued', error=NULL WHERE id=?", (job_id,))
        conn.commit()
    return {"queued": row["file_path"]}

@api.delete("/api/jobs/{job_id}")
def api_delete(job_id: int):
    with _db_lock, db_connect() as conn:
        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        conn.commit()
    return {"deleted": job_id}

# ─── Watchdog ─────────────────────────────────────────────────────────────────
class VideoHandler(FileSystemEventHandler):
    def __init__(self, queue: list):
        self.queue = queue

    def _enqueue(self, p: Path):
        if p.suffix.lower() not in VIDEO_EXT or not p.is_file():
            return
        time.sleep(3)  # Warten bis Datei vollständig
        if not p.exists():
            return
        ok, reason = should_convert(p)
        size_mb = p.stat().st_size / 1024 / 1024
        if ok:
            if db_add(str(p), size_mb):
                self.queue.append(p)
                log.info(f"Queued: {p.name}")
        else:
            if db_add(str(p), size_mb):
                db_set(str(p), status="skipped", error=reason)
                log.info(f"Skipped {p.name}: {reason}")

    def on_created(self, event):
        if not event.is_directory:
            self._enqueue(Path(event.src_path))

    def on_moved(self, event):
        self._enqueue(Path(event.dest_path))

# ─── Worker ───────────────────────────────────────────────────────────────────
def worker(queue: list):
    log.info("Worker ready")
    while True:
        if not queue:
            time.sleep(5)
            continue
        p = queue.pop(0)
        if not p.exists():
            log.warning(f"Gone: {p}")
            continue
        convert(p)

# ─── Main ─────────────────────────────────────────────────────────────────────
def main():
    db_init()

    # Processing-Jobs auf queued zurücksetzen (Absturz-Recovery)
    with _db_lock, db_connect() as conn:
        conn.execute("UPDATE jobs SET status='queued' WHERE status='processing'")
        conn.commit()

    queue = []

    # Bestehende queued Jobs wiederherstellen
    for row in db_queued():
        p = Path(row["file_path"])
        if p.exists():
            queue.append(p)

    # Startup-Scan: neue Dateien in Output-Dirs einreihen
    for base in [OUTPUT_MOVIES, OUTPUT_SERIES]:
        for f in base.rglob("*"):
            if f.suffix.lower() in VIDEO_EXT and f.is_file():
                ok, reason = should_convert(f)
                size_mb = f.stat().st_size / 1024 / 1024
                if ok:
                    if db_add(str(f), size_mb):
                        queue.append(f)
                else:
                    if db_add(str(f), size_mb):
                        db_set(str(f), status="skipped", error=reason)

    stats = db_stats()
    hw    = get_setting("hw_encoding", HW_ENCODING)
    tg_send(
        f"🟢 *Converter v2 gestartet*\n"
        f"📋 Queue: {stats.get('queued', 0)} | ✅ Done: {stats.get('done', 0)}\n"
        f"⚙️ H.265 CRF={CRF} | Encoder: {hw.upper()} | Preset: {PRESET}"
    )

    # Watchdog starten
    handler  = VideoHandler(queue)
    observer = Observer()
    observer.schedule(handler, str(OUTPUT_MOVIES), recursive=True)
    observer.schedule(handler, str(OUTPUT_SERIES), recursive=True)
    observer.start()
    log.info(f"Watching {OUTPUT_MOVIES} + {OUTPUT_SERIES}")

    # REST-API in eigenem Thread
    api_thread = threading.Thread(
        target=lambda: uvicorn.run(api, host="0.0.0.0", port=8766, log_level="warning"),
        daemon=True
    )
    api_thread.start()
    log.info("REST API on :8766")

    try:
        worker(queue)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()

if __name__ == "__main__":
    main()
