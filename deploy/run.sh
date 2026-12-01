#!/bin/sh
# Dauerschleife des Crawlers auf dem Server: crawlen → aufräumen → exportieren → ins Release hochladen → von vorn.
# Die Datenbank bleibt im Volume /data liegen; nur beim allerersten Start wird sie aus dem Release aufgebaut.
# Einstellungen kommen aus deploy/.env (RIOT_API_KEY, RIOT_PLATFORM, GITHUB_TOKEN, GITHUB_REPO, …).
set -u

DB=/data/stats.duckdb
DIST=/data/dist
CRAWL_MINUTES="${CRAWL_MINUTES:-90}"
PAUSE_SECONDS="${PAUSE_SECONDS:-30}"
CRAWL_TIERS="${CRAWL_TIERS:-challenger,grandmaster,master,diamond,emerald}"
# Rohdaten (Parquet, mehrere 100 MB) nur so oft hochladen; die matchups-Dateien für die App nach jedem Crawl.
SNAPSHOT_HOURS="${SNAPSHOT_HOURS:-24}"
SNAPSHOT_STAMP=/data/last-snapshot-upload

log() { echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] $*"; }

if [ ! -f "$DB" ]; then
  log "Erster Start: Datenbank aus dem Release aufbauen"
  rm -rf /data/snapshot
  # Ohne die alten Daten nicht weitermachen: sonst würde der erste Upload das Release mit fast nichts überschreiben.
  if ! python -m leaguestats.release download /data/snapshot; then
    log "Release nicht erreichbar, neuer Versuch in 5 Minuten"
    sleep 300
    exit 1
  fi
  if ! python -m leaguestats --db "$DB.neu" restore /data/snapshot; then
    log "Wiederherstellen fehlgeschlagen"
    rm -f "$DB.neu"
    exit 1
  fi
  mv "$DB.neu" "$DB"
fi

while true; do
  log "Crawl startet ($CRAWL_MINUTES min, Server: ${RIOT_PLATFORM:-euw1}, Tiers: $CRAWL_TIERS)"
  python -m leaguestats --db "$DB" crawl --timelines --matches 1000000 --no-export --max-minutes "$CRAWL_MINUTES" \
    --tiers "$CRAWL_TIERS" \
    || log "Crawl mit Fehler beendet (Key abgelaufen? Riot down?), Daten werden trotzdem hochgeladen"

  log "Aufräumen und exportieren"
  python -m leaguestats --db "$DB" prune --keep-patches 3
  rm -rf "$DIST" && mkdir -p "$DIST"
  # Je Elo-Stufe eine Datei: matchups.json (Emerald+, Standard der App und älterer Versionen), Diamond+, Master+
  if python -m leaguestats --db "$DB" export --min-tier emerald --out "$DIST/matchups.json" \
    && python -m leaguestats --db "$DB" export --min-tier diamond --out "$DIST/matchups-diamond.json" \
    && python -m leaguestats --db "$DB" export --min-tier master --out "$DIST/matchups-master.json"; then
    python -m leaguestats --db "$DB" status
    FILES="$DIST/matchups.json $DIST/matchups-diamond.json $DIST/matchups-master.json"
    SNAPSHOT=no
    if [ ! -f "$SNAPSHOT_STAMP" ] || [ -n "$(find "$SNAPSHOT_STAMP" -mmin +$((SNAPSHOT_HOURS * 60 - 30)) 2>/dev/null)" ]; then
      if python -m leaguestats --db "$DB" snapshot "$DIST/snapshot"; then
        SNAPSHOT=yes
        FILES="$DIST/snapshot/*.parquet $FILES"
      else
        log "Snapshot fehlgeschlagen, nur die matchups-Dateien werden hochgeladen"
      fi
    fi
    # shellcheck disable=SC2086 – $FILES soll in einzelne Dateien zerfallen
    if python -m leaguestats.release upload $FILES; then
      [ "$SNAPSHOT" = yes ] && touch "$SNAPSHOT_STAMP"
      log "Hochgeladen (Rohdaten: $SNAPSHOT)"
    else
      log "Hochladen fehlgeschlagen, nächster Versuch nach dem nächsten Crawl"
    fi
  else
    log "Export fehlgeschlagen"
  fi
  sleep "$PAUSE_SECONDS"
done
