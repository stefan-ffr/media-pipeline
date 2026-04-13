"""
Jellyfin Media Renamer – v2
- Numerische Konfidenz 0-100% aus Claude
- Schwelle 95%: darunter → Telegram mit Frame-Fotos + Inline-Keyboard
- Settings-API (JSON-File) für Sonarr, Radarr, HW-Encoding, Audio-Transcode
- Sonarr/Radarr Scan-Trigger nach erfolgreichem Move
"""

import os, base64, subprocess, tempfile, json, shutil, re, asyncio, logging, time, io
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import anthropic

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Bot, InputMediaPhoto
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters, ContextTypes

logging.basicConfig(level=logging.INFO, format="%(asctime)s [RENAMER] %(message)s")
log = logging.getLogger(__name__)

# ─── Config ──────────────────────────────────────────────────────────────────
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
TMDB_API_KEY      = os.getenv("TMDB_API_KEY", "")
TELEGRAM_TOKEN    = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID  = os.getenv("TELEGRAM_CHAT_ID", "")

WATCH_DIR      = Path(os.getenv("WATCH_DIR", "/input"))
OUTPUT_MOVIES  = Path(os.getenv("OUTPUT_MOVIES", "/output/movies"))
OUTPUT_SERIES  = Path(os.getenv("OUTPUT_SERIES", "/output/series"))
SETTINGS_FILE  = Path(os.getenv("SETTINGS_FILE", "/data/settings.json"))
CONFIDENCE_THRESHOLD = int(os.getenv("CONFIDENCE_THRESHOLD", "95"))

OUTPUT_MOVIES.mkdir(parents=True, exist_ok=True)
OUTPUT_SERIES.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".wmv", ".m4v", ".ts", ".flv", ".webm"}
anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
app = FastAPI(title="Media Renamer v2")

# key → { 'future': asyncio.Future, 'tmdb': list[dict], 'media_type': str, 'file_ext': str }
_pending: dict[str, dict] = {}
# chat_id → pending_key  (wartet auf Freitext-Eingabe)
_awaiting_manual: dict[int, str] = {}
_tg_bot: Optional[Bot] = None

# ─── Settings ─────────────────────────────────────────────────────────────────
DEFAULT_SETTINGS = {
    "confidence_threshold": CONFIDENCE_THRESHOLD,
    "sonarr_enabled": False,
    "sonarr_url": "",
    "sonarr_api_key": "",
    "radarr_enabled": False,
    "radarr_url": "",
    "radarr_api_key": "",
    "hw_encoding": "cpu",
    "audio_transcode": False,
    "audio_bitrate": "192k",
}

def load_settings() -> dict:
    if SETTINGS_FILE.exists():
        try:
            return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_FILE.read_text())}
        except Exception:
            pass
    return DEFAULT_SETTINGS.copy()

def save_settings(s: dict):
    SETTINGS_FILE.write_text(json.dumps(s, indent=2))

# ─── Models ──────────────────────────────────────────────────────────────────
class ScanRequest(BaseModel):
    path: str

class AnalyzeRequest(BaseModel):
    file_path: str
    num_frames: int = 3

class RenameRequest(BaseModel):
    source_path: str
    dest_path: str
    create_dirs: bool = True

class AutoProcessRequest(BaseModel):
    path: Optional[str] = None

class TmdbSearchRequest(BaseModel):
    title: str
    year: Optional[int] = None
    media_type: str = "movie"

class SettingsModel(BaseModel):
    confidence_threshold: Optional[int] = None
    sonarr_enabled: Optional[bool] = None
    sonarr_url: Optional[str] = None
    sonarr_api_key: Optional[str] = None
    radarr_enabled: Optional[bool] = None
    radarr_url: Optional[str] = None
    radarr_api_key: Optional[str] = None
    hw_encoding: Optional[str] = None
    audio_transcode: Optional[bool] = None
    audio_bitrate: Optional[str] = None

# ─── Frame Extraction ─────────────────────────────────────────────────────────
def extract_frames(video_path: str, num_frames: int = 3) -> list[bytes]:
    frames = []
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", video_path],
            capture_output=True, text=True, timeout=30
        )
        duration = 120.0
        try:
            duration = float(json.loads(probe.stdout)["format"]["duration"])
        except Exception:
            pass
        with tempfile.TemporaryDirectory() as tmpdir:
            for i, p in enumerate([0.10, 0.35, 0.65, 0.82][:num_frames]):
                fp = os.path.join(tmpdir, f"f{i}.jpg")
                subprocess.run(
                    ["ffmpeg", "-ss", str(duration * p), "-i", video_path,
                     "-vframes", "1", "-q:v", "3", "-vf", "scale=640:-1", fp, "-y"],
                    capture_output=True, timeout=30
                )
                if os.path.exists(fp) and os.path.getsize(fp) > 0:
                    with open(fp, "rb") as f:
                        frames.append(f.read())
    except Exception as e:
        log.warning(f"Frame extraction: {e}")
    return frames

# ─── Claude Vision ────────────────────────────────────────────────────────────
def identify_with_claude(filename: str, frame_bytes: list[bytes]) -> dict:
    content = []
    for i, b in enumerate(frame_bytes):
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.b64encode(b).decode()}
        })
        content.append({"type": "text", "text": f"Frame {i+1}"})

    content.append({"type": "text", "text": f"""Identifiziere diese Videodatei für eine Jellyfin-Mediathek.
Dateiname: {filename}

Antworte NUR mit gültigem JSON (kein Markdown):
{{
  "title": "Offizieller Titel",
  "year": 2023,
  "type": "movie",
  "season": null,
  "episode": null,
  "episode_title": null,
  "confidence_pct": 92,
  "reasoning": "Kurze Begründung"
}}

confidence_pct Skala (sei streng!):
95-100: Titel klar erkennbar im Bild ODER Dateiname eindeutig
80-94:  Starke Vermutung
60-79:  Plausible Schätzung
<60:    Unbekannt/unklar"""})

    try:
        resp = anthropic_client.messages.create(
            model="claude-opus-4-5", max_tokens=500,
            messages=[{"role": "user", "content": content}]
        )
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", resp.content[0].text.strip())
        result = json.loads(raw)
        if "confidence_pct" not in result:
            result["confidence_pct"] = 50
        return result
    except Exception as e:
        return {"error": str(e), "confidence_pct": 0}

# ─── TMDB ─────────────────────────────────────────────────────────────────────
async def search_tmdb(title: str, year: Optional[int], media_type: str) -> list[dict]:
    if not TMDB_API_KEY:
        return []
    ep = "movie" if media_type == "movie" else "tv"
    params = {"api_key": TMDB_API_KEY, "query": title, "language": "de-DE"}
    if year:
        params["year" if ep == "movie" else "first_air_date_year"] = year
    async with httpx.AsyncClient() as c:
        try:
            r = await c.get(f"https://api.themoviedb.org/3/search/{ep}", params=params, timeout=10)
            results = []
            for item in r.json().get("results", [])[:5]:
                t  = item.get("title" if ep == "movie" else "name", "")
                ot = item.get("original_title" if ep == "movie" else "original_name", "")
                yr = (item.get("release_date" if ep == "movie" else "first_air_date") or "")[:4]
                results.append({
                    "tmdb_id": item["id"], "title": t, "original_title": ot, "year": yr,
                    "poster": f"https://image.tmdb.org/t/p/w92{item['poster_path']}" if item.get("poster_path") else None,
                    "overview": item.get("overview", "")[:200],
                })
            return results
        except Exception as e:
            log.warning(f"TMDB: {e}")
            return []

async def get_episode_title(series_id: int, season: int, episode: int) -> Optional[str]:
    if not TMDB_API_KEY:
        return None
    async with httpx.AsyncClient() as c:
        try:
            r = await c.get(
                f"https://api.themoviedb.org/3/tv/{series_id}/season/{season}/episode/{episode}",
                params={"api_key": TMDB_API_KEY, "language": "de-DE"}, timeout=10
            )
            return r.json().get("name")
        except Exception:
            return None

# ─── Naming ───────────────────────────────────────────────────────────────────
def sanitize(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "", s).strip(". ")

def movie_path(title: str, year: Optional[int], ext: str, base: Path) -> Path:
    folder = sanitize(f"{title} ({year})" if year else title)
    fname  = sanitize(f"{title} ({year})" if year else title) + ext
    return base / folder / fname

def series_path(title: str, year: Optional[int], season: int, episode: int,
                ep_title: Optional[str], ext: str, base: Path) -> Path:
    show    = sanitize(f"{title} ({year})" if year else title)
    sn      = f"Season {season:02d}"
    ep_part = f" - {sanitize(ep_title)}" if ep_title else ""
    fname   = sanitize(f"{title} - S{season:02d}E{episode:02d}{ep_part}") + ext
    return base / show / sn / fname

# ─── Sonarr / Radarr ──────────────────────────────────────────────────────────
async def notify_arr(dest_path: Path, media_type: str):
    s = load_settings()
    async with httpx.AsyncClient() as c:
        if media_type == "movie" and s.get("radarr_enabled") and s.get("radarr_url"):
            try:
                await c.post(
                    f"{s['radarr_url'].rstrip('/')}/api/v3/command",
                    headers={"X-Api-Key": s["radarr_api_key"]},
                    json={"name": "DownloadedMoviesScan", "path": str(dest_path.parent)},
                    timeout=10
                )
                log.info("Radarr scan triggered")
            except Exception as e:
                log.warning(f"Radarr: {e}")
        if media_type == "series" and s.get("sonarr_enabled") and s.get("sonarr_url"):
            try:
                await c.post(
                    f"{s['sonarr_url'].rstrip('/')}/api/v3/command",
                    headers={"X-Api-Key": s["sonarr_api_key"]},
                    json={"name": "DownloadedEpisodesScan", "path": str(dest_path.parent)},
                    timeout=10
                )
                log.info("Sonarr scan triggered")
            except Exception as e:
                log.warning(f"Sonarr: {e}")

# ─── Telegram ─────────────────────────────────────────────────────────────────
async def tg_send(text: str, reply_markup=None) -> Optional[object]:
    if not _tg_bot or not TELEGRAM_CHAT_ID:
        return None
    try:
        return await _tg_bot.send_message(
            chat_id=TELEGRAM_CHAT_ID, text=text,
            parse_mode="Markdown", reply_markup=reply_markup
        )
    except Exception as e:
        log.warning(f"tg_send: {e}")
        return None

def _build_tmdb_keyboard(tmdb: list[dict], key: str) -> InlineKeyboardMarkup:
    """Erstellt Inline-Keyboard mit TMDB-Treffern + Aktions-Buttons."""
    rows = []
    for i, t in enumerate(tmdb[:5]):
        year = f" ({t['year']})" if t.get("year") else ""
        icon = "\U0001f4fa" if t.get("media_type") == "tv" else "\U0001f3ac"
        label = f"{icon} {t['title']}{year}"
        if len(label) > 40:
            label = label[:38] + "\u2026"
        rows.append([InlineKeyboardButton(label, callback_data=f"tm|{i}|{key}")])
    rows.append([
        InlineKeyboardButton("\u270f\ufe0f Eigenen Titel eingeben", callback_data=f"manual|{key}"),
        InlineKeyboardButton("\u23ed\ufe0f Skip", callback_data=f"skip|{key}"),
    ])
    return InlineKeyboardMarkup(rows)


async def ask_telegram_decision(file_path: Path, ai: dict, tmdb: list[dict],
                                frame_bytes: list[bytes]) -> dict:
    key = str(time.time_ns())
    loop = asyncio.get_event_loop()
    fut  = loop.create_future()
    _pending[key] = {
        "future":     fut,
        "tmdb":       tmdb,
        "media_type": ai.get("type", "movie"),
        "file_ext":   file_path.suffix.lower(),
    }

    conf_pct = ai.get("confidence_pct", 0)
    caption = (
        "\u2753 *Unklare Datei* \u2014 Konfidenz: *" + str(conf_pct) + "%*\n\n"
        "\U0001f4c1 `" + file_path.name + "`\n"
        "\U0001f916 KI-Vermutung: *" + str(ai.get('title','?')) + "* (" + str(ai.get('year','?')) + ")\n"
        "_" + str(ai.get('reasoning', '')) + "_"
    )

    # 1. Frames als Foto-Gruppe senden
    if frame_bytes and _tg_bot:
        try:
            media = []
            for i, b in enumerate(frame_bytes):
                buf = io.BytesIO(b)
                buf.name = f"frame_{i}.jpg"
                media.append(InputMediaPhoto(
                    media=buf,
                    caption=caption if i == 0 else None,
                    parse_mode="Markdown" if i == 0 else None
                ))
            await _tg_bot.send_media_group(chat_id=TELEGRAM_CHAT_ID, media=media)
        except Exception as e:
            log.warning(f"Media group: {e}")
            await tg_send(caption)

    # 2. TMDB-Treffer als auswählbare Buttons
    kb = _build_tmdb_keyboard(tmdb, key)
    tmdb_lines = "\n".join(
        ("  \U0001f4fa " if t.get("media_type") == "tv" else "  \U0001f3ac ") + t["title"] + (" (" + t.get("year","") + ")" if t.get("year") else "")
        for t in tmdb[:5]
    ) if tmdb else "  _(keine TMDB-Treffer)_"
    msg = (
        "\U0001f446 *Welcher Titel ist korrekt?*\n\n"
        "TMDB-Vorschl\xe4ge:\n" + tmdb_lines + "\n\n"
        "Oder eigenen Titel eingeben / \xfcberspringen:"
    )
    await tg_send(msg, kb)

    try:
        return await asyncio.wait_for(fut, timeout=86400)
    except asyncio.TimeoutError:
        _pending.pop(key, None)
        return {"action": "skip"}


async def tg_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data  = query.data or ""
    parts = data.split("|")

    # Format: "tm|idx|key"  -> TMDB-Treffer auswaehlen
    if parts[0] == "tm" and len(parts) == 3:
        idx, key = int(parts[1]), parts[2]
        state = _pending.get(key)
        if not state or state["future"].done():
            await query.edit_message_text("\u26a0\ufe0f Bereits verarbeitet.")
            return
        tmdb_item = state["tmdb"][idx] if idx < len(state["tmdb"]) else None
        if not tmdb_item:
            await query.edit_message_text("\u26a0\ufe0f Ungueltiger Index.")
            return
        label = tmdb_item["title"] + (" (" + tmdb_item.get("year","") + ")" if tmdb_item.get("year") else "")
        await query.edit_message_text("\u2705 Gewaehlt: *" + label + "*", parse_mode="Markdown")
        _pending.pop(key)
        state["future"].set_result({"action": "tmdb", "tmdb": tmdb_item})
        return

    # Format: "manual|key"
    if parts[0] == "manual" and len(parts) == 2:
        key = parts[1]
        state = _pending.get(key)
        if not state or state["future"].done():
            await query.edit_message_text("\u26a0\ufe0f Bereits verarbeitet.")
            return
        _awaiting_manual[int(TELEGRAM_CHAT_ID)] = key
        await query.edit_message_text(
            "\u270f\ufe0f *Eigenen Titel eingeben*\n\n"
            "Sende den korrekten Titel:\n"
            "`Filmtitel Jahr`  oder  `Serientitel`\n\n"
            "_Beispiel: Inception 2010_",
            parse_mode="Markdown"
        )
        return

    # Format: "skip|key" oder "ok|key"
    if len(parts) == 2:
        action, key = parts[0], parts[1]
        state = _pending.pop(key, None)
        if not state or state["future"].done():
            await query.edit_message_text("\u26a0\ufe0f Bereits verarbeitet.")
            return
        labels = {"ok": "\u2705 KI-Ergebnis \xfcbernommen", "skip": "\u23ed\ufe0f \xfcbersprungen"}
        await query.edit_message_text(labels.get(action, action))
        state["future"].set_result({"action": action})


async def tg_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Verarbeitet Freitext-Eingabe nach 'Eigenen Titel eingeben'."""
    if not update.message or not update.message.text:
        return
    chat_id = update.message.chat_id
    key = _awaiting_manual.pop(chat_id, None)
    if not key:
        return

    state = _pending.get(key)
    if not state or state["future"].done():
        await update.message.reply_text("\u26a0\ufe0f Keine offene Anfrage.")
        return

    raw = update.message.text.strip()
    import re as _re
    year_match = _re.search(r'\b(19\d{2}|20\d{2})\b', raw)
    year = int(year_match.group(1)) if year_match else None
    title = _re.sub(r'[\(\)]*\b(19|20)\d{2}\b[\(\)]*', '', raw).strip()

    await update.message.reply_text(
        "\U0001f50d Suche TMDB: *" + title + "*" + (" (" + str(year) + ")" if year else "") + "\u2026",
        parse_mode="Markdown"
    )

    new_tmdb = await search_tmdb(title, year, state["media_type"])

    if new_tmdb:
        state["tmdb"] = new_tmdb
        kb = _build_tmdb_keyboard(new_tmdb, key)
        preview = "\n".join(
            ("  \U0001f4fa " if t.get("media_type") == "tv" else "  \U0001f3ac ") + t["title"] + (" (" + t.get("year","") + ")" if t.get("year") else "")
            for t in new_tmdb[:5]
        )
        await update.message.reply_text(
            "\U0001f3af *Neue Treffer f\xfcr \"" + title + "\"*:\n" + preview + "\n\nWelcher ist korrekt?",
            parse_mode="Markdown", reply_markup=kb
        )
    else:
        await update.message.reply_text(
            "\u26a0\ufe0f Kein TMDB-Treffer. Verwende: *" + title + "*",
            parse_mode="Markdown"
        )
        _pending.pop(key, None)
        state["future"].set_result({"action": "manual", "title": title, "year": year})


# ─── Core Processing ──────────────────────────────────────────────────────────
async def process_file(file_path: Path, send_telegram_if_unclear: bool = True) -> dict:
    log.info(f"Processing: {file_path.name}")
    s         = load_settings()
    threshold = s.get("confidence_threshold", CONFIDENCE_THRESHOLD)

    frame_bytes = extract_frames(str(file_path))
    ai          = identify_with_claude(file_path.name, frame_bytes)

    if "error" in ai and not ai.get("title"):
        return {"file": str(file_path), "status": "error", "error": ai.get("error")}

    media_type = ai.get("type", "movie")
    conf_pct   = ai.get("confidence_pct", 0)
    tmdb       = await search_tmdb(ai.get("title", file_path.stem), ai.get("year"), media_type)

    log.info(f"Confidence: {conf_pct}% (threshold {threshold}%) — {ai.get('title')}")

    if conf_pct < threshold and send_telegram_if_unclear:
        decision = await ask_telegram_decision(file_path, ai, tmdb, frame_bytes)
        action = decision.get("action")

        if action == "skip":
            return {"file": str(file_path), "status": "skipped"}

        elif action == "tmdb":
            # Benutzer hat einen konkreten TMDB-Treffer gewählt
            chosen = decision["tmdb"]
            best_title = chosen["title"]
            best_year  = int(chosen["year"]) if chosen.get("year") else ai.get("year")
            tmdb_id    = chosen.get("tmdb_id")
            # Typ aus TMDB ableiten falls nicht klar
            if chosen.get("media_type") == "tv":
                media_type = "series"
            # Direkt zum Move
            log.info(f"Telegram choice: {best_title} ({best_year})")

        elif action == "manual":
            # Freitext ohne TMDB-Treffer
            best_title = decision.get("title", ai.get("title", file_path.stem))
            best_year  = decision.get("year") or ai.get("year")
            tmdb_id    = None
            log.info(f"Manual title: {best_title}")

        elif action in ("movie", "series"):
            media_type = action
            ai["type"] = media_type
            best_title = ai.get("title", file_path.stem)
            best_year  = ai.get("year")
            tmdb_id    = tmdb[0]["tmdb_id"] if tmdb else None
            if tmdb:
                best_title = tmdb[0]["title"]
                best_year  = int(tmdb[0]["year"]) if tmdb[0].get("year") else best_year

        else:
            # "ok" → KI-Ergebnis + ersten TMDB-Treffer verwenden
            best_title = tmdb[0]["title"] if tmdb else ai.get("title", file_path.stem)
            best_year  = int(tmdb[0]["year"]) if tmdb and tmdb[0].get("year") else ai.get("year")
            tmdb_id    = tmdb[0]["tmdb_id"] if tmdb else None

    else:
        # Automatisch: bester TMDB-Treffer
        best_title = ai.get("title", file_path.stem)
        best_year  = ai.get("year")
        tmdb_id    = None
        if tmdb:
            best_title = tmdb[0]["title"]
            best_year  = int(tmdb[0]["year"]) if tmdb[0].get("year") else best_year
            tmdb_id    = tmdb[0]["tmdb_id"]
    
    ext = file_path.suffix.lower()
    if media_type == "series":
        season   = ai.get("season") or 1
        episode  = ai.get("episode") or 1
        ep_title = None
        if tmdb_id and TMDB_API_KEY:
            ep_title = await get_episode_title(tmdb_id, season, episode)
        dest = series_path(best_title, best_year, season, episode, ep_title, ext, OUTPUT_SERIES)
    else:
        dest = movie_path(best_title, best_year, ext, OUTPUT_MOVIES)

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_stem(dest.stem + f"_{int(time.time())}")

    shutil.move(str(file_path), str(dest))
    log.info(f"Moved → {dest}")

    await tg_send(f"✅ *Sortiert* ({conf_pct}%)\n`{file_path.name}`\n→ `{dest}`")
    await notify_arr(dest, media_type)

    return {"file": str(file_path), "status": "moved", "dest": str(dest),
            "confidence_pct": conf_pct, "media_type": media_type}

# ─── API Endpoints ────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def root():
    return (Path(__file__).parent / "static" / "index.html").read_text()

@app.get("/api/health")
async def health():
    s = load_settings()
    return {
        "tmdb_key": bool(TMDB_API_KEY),
        "anthropic_key": bool(ANTHROPIC_API_KEY),
        "telegram": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID),
        "watch_dir": str(WATCH_DIR),
        "output_movies": str(OUTPUT_MOVIES),
        "output_series": str(OUTPUT_SERIES),
        "confidence_threshold": s.get("confidence_threshold", CONFIDENCE_THRESHOLD),
    }

@app.get("/api/settings")
async def get_settings():
    return load_settings()

@app.post("/api/settings")
async def update_settings(data: SettingsModel):
    s = load_settings()
    for field, val in data.model_dump(exclude_none=True).items():
        s[field] = val
    save_settings(s)
    return s

@app.post("/api/scan")
async def scan_directory(req: ScanRequest):
    p = Path(req.path)
    if not p.exists() or not p.is_dir():
        raise HTTPException(400, "Verzeichnis nicht gefunden")
    files = [
        {"path": str(f), "name": f.name,
         "size_mb": round(f.stat().st_size/1024/1024, 1), "ext": f.suffix.lower()}
        for f in sorted(p.rglob("*")) if f.suffix.lower() in VIDEO_EXT and f.is_file()
    ]
    return {"files": files, "count": len(files)}

@app.post("/api/analyze")
async def analyze_file(req: AnalyzeRequest):
    p = Path(req.file_path)
    if not p.exists():
        raise HTTPException(404, "Datei nicht gefunden")
    s           = load_settings()
    frame_bytes = extract_frames(str(p), req.num_frames)
    ai          = identify_with_claude(p.name, frame_bytes)
    tmdb        = await search_tmdb(ai.get("title", p.stem), ai.get("year"), ai.get("type", "movie"))

    proposal = None
    if tmdb:
        t, y = tmdb[0]["title"], int(tmdb[0]["year"]) if tmdb[0].get("year") else ai.get("year")
        if ai.get("type") == "series":
            sn, ep = ai.get("season") or 1, ai.get("episode") or 1
            ep_t = await get_episode_title(tmdb[0]["tmdb_id"], sn, ep) if tmdb[0].get("tmdb_id") and TMDB_API_KEY else None
            proposal = str(series_path(t, y, sn, ep, ep_t, p.suffix.lower(), OUTPUT_SERIES))
        else:
            proposal = str(movie_path(t, y, p.suffix.lower(), OUTPUT_MOVIES))

    threshold = s.get("confidence_threshold", CONFIDENCE_THRESHOLD)
    return {
        "file": str(p), "ai": ai, "tmdb": tmdb, "proposal": proposal,
        "frames_extracted": len(frame_bytes),
        "below_threshold": ai.get("confidence_pct", 0) < threshold,
        "threshold": threshold,
    }

@app.post("/api/rename")
async def rename_file(req: RenameRequest):
    src, dst = Path(req.source_path), Path(req.dest_path)
    if not src.exists():
        raise HTTPException(404, "Quelldatei nicht gefunden")
    if dst.exists():
        raise HTTPException(409, "Zieldatei existiert bereits")
    if req.create_dirs:
        dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"success": True, "source": str(src), "dest": str(dst)}

@app.post("/api/auto-process")
async def auto_process(req: AutoProcessRequest, background_tasks: BackgroundTasks):
    scan_path = Path(req.path) if req.path else WATCH_DIR
    if not scan_path.exists():
        raise HTTPException(400, "Verzeichnis nicht gefunden")
    files = [f for f in scan_path.rglob("*") if f.suffix.lower() in VIDEO_EXT and f.is_file()]
    background_tasks.add_task(_run_auto_process, files)
    return {"queued": len(files), "files": [f.name for f in files]}

async def _run_auto_process(files: list[Path]):
    if _tg_bot and TELEGRAM_CHAT_ID:
        await tg_send(f"🚀 Auto-Processing: *{len(files)} Dateien*")
    results = []
    for f in files:
        try:
            results.append(await process_file(f, send_telegram_if_unclear=True))
        except Exception as e:
            log.error(f"Error: {f}: {e}")
            results.append({"file": str(f), "status": "error", "error": str(e)})
    moved   = sum(1 for r in results if r.get("status") == "moved")
    skipped = sum(1 for r in results if r.get("status") == "skipped")
    errors  = sum(1 for r in results if r.get("status") == "error")
    if _tg_bot and TELEGRAM_CHAT_ID:
        await tg_send(f"✅ *Fertig*\n✔️ {moved} | ⏭️ {skipped} | ❌ {errors}")

@app.post("/api/tmdb-search")
async def tmdb_search_ep(req: TmdbSearchRequest):
    return {"results": await search_tmdb(req.title, req.year, req.media_type)}

@app.on_event("startup")
async def startup():
    global _tg_bot
    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        tg_app = Application.builder().token(TELEGRAM_TOKEN).build()
        tg_app.add_handler(CallbackQueryHandler(tg_callback_handler))
        tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, tg_message_handler))
        _tg_bot = tg_app.bot
        asyncio.create_task(_run_telegram(tg_app))
        s = load_settings()
        await tg_send(
            f"🟢 *Media Renamer v2 gestartet*\n"
            f"🎯 Konfidenz-Schwelle: *{s.get('confidence_threshold', CONFIDENCE_THRESHOLD)}%*"
        )

async def _run_telegram(tg_app: Application):
    async with tg_app:
        await tg_app.initialize()
        await tg_app.start()
        await tg_app.updater.start_polling(drop_pending_updates=True)
        while True:
            await asyncio.sleep(3600)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.post("/api/build-path")
async def build_path(data: dict):
    title    = data.get("title", "Unknown")
    year     = data.get("year")
    mtype    = data.get("type", "movie")
    season   = data.get("season", 1)
    episode  = data.get("episode", 1)
    ext      = data.get("ext", ".mkv")
    tmdb_id  = data.get("tmdb_id")

    if mtype == "series":
        ep_title = None
        if tmdb_id and TMDB_API_KEY:
            ep_title = await get_episode_title(tmdb_id, season, episode)
        p = series_path(title, year, season, episode, ep_title, ext, OUTPUT_SERIES)
    else:
        p = movie_path(title, year, ext, OUTPUT_MOVIES)

    return {"path": str(p)}
