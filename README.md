# 🎬 Media Pipeline – Renamer + Converter

Vollautomatische Pipeline: Download → KI-Erkennung → Jellyfin-Sortierung → H.265-Konvertierung

```
[/input/]           → Renamer analysiert (Claude Vision + TMDB)
                           │
              ┌────────────┴────────────┐
          Konfidenz hoch            Konfidenz niedrig
              │                         │
         Auto-Sort               Telegram-Frage
              │                    (Inline-Keyboard)
              └────────────┬────────────┘
                           ▼
          /output/movies/  oder  /output/series/
                           │
                      [Converter]
                      Watchdog erkennt neue Datei
                      → H.265 CRF-23 Encoding
                      → Original ersetzen
                      → Telegram: Fertig + Ersparnis
```

## Telegram-Flow

Bei unklaren Dateien bekommt du eine Nachricht wie:

> ❓ **Unklare Datei**
> 📁 `movie.2024.1080p.mkv`
> 🤖 KI: **Some Movie** (2024)
> Konfidenz: `medium`
> _Erkannt durch Dateiname und Bildinhalt_
> 🎬 TMDB-Top: **Some Movie (2024)**
>
> [🎬 Als Film] [📺 Als Serie]
> [✅ KI korrekt] [⏭️ Überspringen]

Nach deiner Antwort läuft die Pipeline automatisch weiter.

Der Converter meldet nach Abschluss:
> ✅ **Konvertierung fertig**
> `Some.Movie.2024.mkv`
> 📦 4.2 GB → 2.1 GB
> 💾 Ersparnis: **50%**
> ⏱️ 1847s

## Setup

### Schnell-Setup (One-Liner)

```bash
git clone https://github.com/stefan-ffr/media-pipeline.git && cd media-pipeline && bash setup.sh && docker compose up -d
```

Oder wenn das Repo bereits geklont ist:

```bash
bash setup.sh && docker compose up -d
```

Der Setup-Wizard fragt alle Einstellungen interaktiv ab und erstellt die `.env` Datei.
Bei erneutem Aufruf werden die bestehenden Werte als Defaults vorgeschlagen.

### Manuelles Setup

<details>
<summary>Klicken fuer manuelles Setup</summary>

#### 1. Telegram Bot erstellen

```
1. @BotFather → /newbot → Name + Username → Token kopieren
2. @userinfobot → Chat-ID kopieren
```

#### 2. API Keys

- **Claude**: https://console.anthropic.com → API Keys
- **TMDB**: https://www.themoviedb.org/settings/api (kostenlos)

#### 3. .env anlegen

```bash
cp .env.example .env
nano .env
```

#### 4. Verzeichnisse prüfen

In `.env` setzen:
```
INPUT_DIR=/mnt/downloads      # dein Download-Ordner
MOVIES_DIR=/mnt/media/movies  # Jellyfin Filme
SERIES_DIR=/mnt/media/series  # Jellyfin Serien
```

</details>

### Starten

```bash
docker compose up -d

# Logs beobachten
docker compose logs -f renamer
docker compose logs -f converter
```

### 6. Web-UI

http://localhost:8765 (oder über Traefik: https://renamer.babsy.ch)

## Traefik

Labels sind in `docker-compose.yml` vorbereitet. Domain anpassen.
Falls kein Traefik: `traefik`-Network und Labels einfach entfernen.

## Jellyfin Naming-Konventionen

| Typ | Format |
|-----|--------|
| Film | `Title (Jahr)/Title (Jahr).mkv` |
| Serie | `Series (Jahr)/Season 01/Series - S01E01 - Ep. Titel.mkv` |

## Converter-Datenbank (SQLite)

```bash
# Job-Status anzeigen
docker exec media-converter sqlite3 /data/converter.db \
  "SELECT status, COUNT(*), ROUND(AVG(savings_pct),1) FROM jobs GROUP BY status"

# Alle failed Jobs
docker exec media-converter sqlite3 /data/converter.db \
  "SELECT file_path, error FROM jobs WHERE status='failed'"
```

## Tipps

**H265_CRF Wahl:**
- `18` – Visuell verlustfrei, ~20% kleiner als Original
- `22` – Sehr gute Qualität, ~40% kleiner
- `23` – Standard, ~50% kleiner *(Empfehlung)*
- `26` – Sichtbare Kompression bei Action-Szenen
- `28` – Maximale Ersparnis, für Serien-Archiv OK

**H265_PRESET Wahl:**
- `fast` – 2-3x schneller als medium, ~5% größer
- `medium` – Gutes Gleichgewicht *(Empfehlung)*
- `slow` – ~10% kleiner als medium, 2-3x länger

**Für NUC (schwache Hardware):** `H265_PRESET=fast` und `H265_CRF=24`
