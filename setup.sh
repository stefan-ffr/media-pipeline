#!/usr/bin/env bash
# ═══ Media Pipeline - Interaktives Setup ═══════════════════════════════
set -euo pipefail

# Farben
R='\033[0;31m' G='\033[0;32m' Y='\033[1;33m' C='\033[0;36m' B='\033[1m' N='\033[0m'

banner() {
  echo ""
  echo -e "${C}╔══════════════════════════════════════════════════╗${N}"
  echo -e "${C}║${B}        Media Pipeline - Setup Wizard             ${C}║${N}"
  echo -e "${C}║${N}  Automatische Video-Erkennung & H.265-Konverter  ${C}║${N}"
  echo -e "${C}╚══════════════════════════════════════════════════╝${N}"
  echo ""
}

# Eingabe mit Default-Wert
ask() {
  local var_name="$1" prompt="$2" default="${3:-}" secret="${4:-}"
  local input
  if [[ -n "$default" ]]; then
    echo -en "${G}>${N} ${prompt} ${Y}[${default}]${N}: "
  else
    echo -en "${G}>${N} ${prompt}: "
  fi
  if [[ "$secret" == "secret" ]]; then
    read -rs input
    echo ""
  else
    read -r input
  fi
  input="${input:-$default}"
  if [[ -z "$input" && -z "$default" ]]; then
    echo -e "${R}  Fehler: Dieses Feld ist erforderlich!${N}"
    ask "$@"
    return
  fi
  eval "$var_name='$input'"
}

# Verzeichnis-Eingabe mit Existenz-Check
ask_dir() {
  local var_name="$1" prompt="$2" default="${3:-}"
  ask "$var_name" "$prompt" "$default"
  local dir_val="${!var_name}"
  if [[ ! -d "$dir_val" ]]; then
    echo -e "${Y}  Hinweis: Verzeichnis '$dir_val' existiert noch nicht.${N}"
    echo -en "${G}>${N} Soll es erstellt werden? ${Y}[J/n]${N}: "
    local yn; read -r yn
    if [[ "${yn,,}" != "n" ]]; then
      mkdir -p "$dir_val" && echo -e "${G}  Erstellt!${N}" || echo -e "${R}  Konnte nicht erstellt werden (evtl. sudo noetig).${N}"
    fi
  fi
}

banner

# Pruefen ob .env schon existiert
if [[ -f .env ]]; then
  echo -e "${Y}Eine .env Datei existiert bereits!${N}"
  echo -en "${G}>${N} Ueberschreiben? ${Y}[j/N]${N}: "
  read -r overwrite
  if [[ "${overwrite,,}" != "j" && "${overwrite,,}" != "y" ]]; then
    echo -e "${R}Abgebrochen.${N}"
    exit 0
  fi
  echo ""
  # Bestehende Werte als Defaults laden
  source .env 2>/dev/null || true
fi

# ── API Keys ──────────────────────────────────────────────────────────
echo -e "${B}${C}[1/4] API-Schluessel${N}"
echo -e "      Benoetigt: Anthropic (Claude), TMDB, Telegram"
echo ""

ask ANTHROPIC_API_KEY "Anthropic API Key" "${ANTHROPIC_API_KEY:-}" secret
ask TMDB_API_KEY      "TMDB API Key"      "${TMDB_API_KEY:-}" secret
echo ""
echo -e "      ${C}Telegram Bot:${N} Erstelle einen Bot via @BotFather"
echo -e "      ${C}Chat-ID:${N}     Sende /start an @userinfobot"
echo ""
ask TELEGRAM_TOKEN    "Telegram Bot Token"  "${TELEGRAM_TOKEN:-}" secret
ask TELEGRAM_CHAT_ID  "Telegram Chat-ID"    "${TELEGRAM_CHAT_ID:-}"

# ── Verzeichnisse ────────────────────────────────────────────────────
echo ""
echo -e "${B}${C}[2/4] Verzeichnisse${N}"
echo -e "      Pfade zu deinen Medien-Ordnern auf dem Host"
echo ""

ask_dir INPUT_DIR  "Download/Input-Verzeichnis"  "${INPUT_DIR:-/mnt/downloads}"
ask_dir MOVIES_DIR "Film-Verzeichnis (Jellyfin)"  "${MOVIES_DIR:-/mnt/media/movies}"
ask_dir SERIES_DIR "Serien-Verzeichnis (Jellyfin)" "${SERIES_DIR:-/mnt/media/series}"

# ── Renamer ──────────────────────────────────────────────────────────
echo ""
echo -e "${B}${C}[3/4] Renamer-Einstellungen${N}"
echo -e "      Wie sicher muss die KI sein, bevor sie automatisch sortiert?"
echo ""

ask CONFIDENCE_THRESHOLD "Konfidenz-Schwelle in % (50-100)" "${CONFIDENCE_THRESHOLD:-95}"

# ── Converter ────────────────────────────────────────────────────────
echo ""
echo -e "${B}${C}[4/4] H.265-Converter${N}"
echo -e "      CRF: 18=beste Qualitaet, 23=empfohlen, 28=max. Kompression"
echo -e "      Preset: ultrafast/fast/medium/slow/veryslow"
echo ""

ask H265_CRF    "CRF-Wert (18-28)"            "${H265_CRF:-23}"
ask H265_PRESET "Encoding-Preset"              "${H265_PRESET:-medium}"
ask MIN_SIZE_MB "Min. Dateigroesse in MB"      "${MIN_SIZE_MB:-50}"

# ── .env schreiben ───────────────────────────────────────────────────
cat > .env << EOF
# ═══ Media Pipeline .env ═══════════════════════════════
# Erstellt via setup.sh am $(date '+%Y-%m-%d %H:%M')

# API Keys
ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}
TMDB_API_KEY=${TMDB_API_KEY}
TELEGRAM_TOKEN=${TELEGRAM_TOKEN}
TELEGRAM_CHAT_ID=${TELEGRAM_CHAT_ID}

# Verzeichnisse
INPUT_DIR=${INPUT_DIR}
MOVIES_DIR=${MOVIES_DIR}
SERIES_DIR=${SERIES_DIR}

# Renamer
CONFIDENCE_THRESHOLD=${CONFIDENCE_THRESHOLD}

# Converter
H265_CRF=${H265_CRF}
H265_PRESET=${H265_PRESET}
MIN_SIZE_MB=${MIN_SIZE_MB}
EOF

echo ""
echo -e "${C}╔══════════════════════════════════════════════════╗${N}"
echo -e "${C}║${G}  .env erfolgreich erstellt!                      ${C}║${N}"
echo -e "${C}╚══════════════════════════════════════════════════╝${N}"
echo ""
echo -e "${B}Naechste Schritte:${N}"
echo -e "  ${G}1.${N} docker compose pull"
echo -e "  ${G}2.${N} docker compose up -d"
echo -e "  ${G}3.${N} Web-UI: http://localhost:8765"
echo ""
echo -e "${Y}Tipp:${N} Zum erneuten Einrichten einfach nochmal ${C}bash setup.sh${N} ausfuehren."
echo ""
