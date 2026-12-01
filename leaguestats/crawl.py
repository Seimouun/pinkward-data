"""Matches von Spielern aus der Rangliste laden.

Ablauf: Spieler der gewählten Tiers aus League-V4 holen, je Elo-Stufe (Emerald, Diamond, Master+) mischen und
abwechselnd besuchen, je Spieler die letzten Ranked-Solo-Matches abfragen und unbekannte Matches speichern, bis das
Ziel erreicht ist. PUUIDs bleiben nur im Speicher; die Datenbank enthält keine Spieler. Über welche Stufe ein Match
gefunden wurde, steht in `matches.seed_tier`; danach trennt der Export (`--min-tier`).

Warum abwechselnd: In Master+ kennen wir nach ein paar Tagen fast jedes Spiel; jede Matchlisten-Anfrage bringt dort
kaum Neues (am 01.12.2026 ≈ 0,05 neue Matches je Anfrage). Abwechselnd bekommt jede Stufe gleich viele Besuche, die
Anfragen fließen also vor allem dahin, wo es noch Spiele zu finden gibt. Mit 100 Matches je Abfrage (statt 20) reicht
es, einen Master-Spieler alle paar Tage zu besuchen. Emerald und Diamond haben zu viele Spieler für eine Liste; der
Crawler zieht dort je Lauf zufällige Seiten der Rangliste (`PAGE_SPREAD`).

Pool-Stichproben (`mastery_rate`): Bei einem Teil der gespeicherten Matches holt der Crawler die Masterys eines
zufälligen Teilnehmers und speichert nur, wie viele Champions seiner Rolle 80 % seiner Punkte in dieser Rolle
ausmachen (`pool_samples`, für die Blindpick-Rechnung). Keine Spieler-ID, kein Bezug zum Match.

Mehrere Server (z. B. EUW und NA) laufen mit `crawl_platforms` parallel in eigenen Threads: Riot zählt das
Rate-Limit je Region, jeder Server hat also sein eigenes Kontingent. Woher ein Match kommt, steht in
`matches.platform`.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from .matches import LadderEntry, SkipMatch, parse_match
from .riot_api import APEX_LEAGUES
from .store import Store

TIERS = ("CHALLENGER", "GRANDMASTER", "MASTER", "DIAMOND", "EMERALD", "PLATINUM", "GOLD", "SILVER", "BRONZE", "IRON")
DIVISIONS = ("I", "II", "III", "IV")
#: Matches je Spieler und Abfrage; 100 ist das Maximum von Match-V5 und kostet dasselbe wie 20.
MATCHES_PER_PLAYER = 100
#: Seiten der Rangliste je Division (à 205 Spieler), aus denen der Crawler je Lauf zufällig wählt.
PAGE_SPREAD = 15
DEFAULT_TIERS = "challenger,grandmaster,master,diamond,emerald"


class Api(Protocol):
    def apex_league(self, tier: str) -> dict | None: ...
    def league_entries(self, tier: str, division: str, page: int) -> list | None: ...
    def match_ids(self, puuid: str, *, start_time: int | None = None, count: int = 20) -> list | None: ...
    def match(self, match_id: str) -> dict | None: ...
    def timeline(self, match_id: str) -> dict | None: ...
    def masteries(self, puuid: str) -> list | None: ...


@dataclass
class CrawlResult:
    players: int = 0
    players_visited: int = 0
    saved: int = 0
    skipped: int = 0


def parse_tiers(value: str) -> list[str]:
    tiers = [tier.strip().upper() for tier in value.split(",") if tier.strip()]
    unknown = [tier for tier in tiers if tier not in TIERS]
    if unknown or not tiers:
        raise ValueError(f"Unbekannte Tiers: {', '.join(unknown) or '(leer)'}. Erlaubt: {', '.join(TIERS).lower()}")
    return tiers


def seed_players(
    api: Api,
    tiers: list[str],
    pages_per_division: int = 2,
    *,
    page_spread: int = 1,
    rng: random.Random | None = None,
) -> dict[str, LadderEntry]:
    """PUUID → Platz in der Rangliste (Reihenfolge wie geladen).

    Dient zweimal: als Startpunkte für den Crawl und, um Spielern in gefundenen Matches ihr Tier und
    ihre LP zuzuordnen, ohne zusätzliche Anfrage. Die PUUIDs bleiben dabei nur im Arbeitsspeicher.
    `page_spread` > `pages_per_division`: zufällige Seiten aus den ersten `page_spread` (je Lauf andere Spieler);
    ist eine Seite leer (Division kleiner), dafür Seite 1.
    """
    rng = rng or random.Random()
    players: dict[str, LadderEntry] = {}
    for tier in tiers:
        if tier in APEX_LEAGUES:
            league = api.apex_league(tier) or {}
            entries = [{**entry, "tier": tier, "rank": None} for entry in league.get("entries", [])]
        else:
            entries = []
            for division in DIVISIONS:
                if page_spread > pages_per_division:
                    pages = sorted(rng.sample(range(1, page_spread + 1), pages_per_division))
                else:
                    pages = list(range(1, pages_per_division + 1))
                for page in pages:
                    batch = api.league_entries(tier, division, page) or []
                    if not batch and page > 1 and 1 not in pages:
                        # Division hat weniger Seiten: dann eben die erste (die höheren sind auch leer)
                        batch = api.league_entries(tier, division, 1) or []
                        entries.extend({**entry, "tier": tier, "rank": entry.get("rank", division)} for entry in batch)
                        break
                    entries.extend({**entry, "tier": tier, "rank": entry.get("rank", division)} for entry in batch)
                    if not batch:
                        break
        for entry in entries:
            if entry.get("puuid"):
                label = entry["tier"] if entry["rank"] is None else f"{entry['tier']} {entry['rank']}"
                players.setdefault(entry["puuid"], LadderEntry(tier=label, league_points=entry.get("leaguePoints")))
    return players


def crawl(
    api: Api,
    store: Store,
    *,
    tiers: list[str],
    max_matches: int,
    days: int = 14,
    timelines: bool = False,
    matches_per_player: int = MATCHES_PER_PLAYER,
    page_spread: int = PAGE_SPREAD,
    log: Callable[[str], None] = print,
    rng: random.Random | None = None,
    now: Callable[[], float] = time.time,
    on_saved: Callable[[int], None] | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    mastery_rate: float = 0.0,
) -> CrawlResult:
    result = CrawlResult()
    rng = rng or random.Random()
    shares = store.role_shares() if mastery_rate > 0 else {}
    ladder = seed_players(api, tiers, page_spread=page_spread, rng=rng)
    players = interleave_stages(ladder, rng)
    result.players = len(players)
    log(f"{len(players)} Spieler aus {', '.join(t.lower() for t in tiers)} gefunden.")

    known = store.known_match_ids()
    start_time = int(now()) - days * 86400

    for puuid in players:
        if result.saved >= max_matches or should_stop():
            break
        result.players_visited += 1
        for match_id in api.match_ids(puuid, start_time=start_time, count=matches_per_player) or []:
            if result.saved >= max_matches or should_stop():
                break
            if match_id in known:
                continue
            known.add(match_id)

            match = api.match(match_id)
            if match is None:
                store.save_skipped(match_id, "not_found")
                result.skipped += 1
                continue
            try:
                parsed = parse_match(
                    match,
                    api.timeline(match_id) if timelines else None,
                    seed_tier=ladder[puuid].tier,
                    ladder=ladder,
                )
            except SkipMatch as skip:
                store.save_skipped(match_id, skip.reason)
                result.skipped += 1
                continue

            if not store.save(parsed):
                continue
            result.saved += 1
            if mastery_rate > 0:
                if result.saved % 1000 == 0:
                    shares = store.role_shares()
                if rng.random() < mastery_rate:
                    sample_pool(api, store, match, shares, rng)
            if result.saved % 50 == 0:
                log(f"  {result.saved}/{max_matches} Matches gespeichert")
            if on_saved:
                on_saved(result.saved)
    return result


def stage_of(tier: str | None) -> str:
    """Elo-Stufe eines Tier-Etiketts ("DIAMOND II" → "DIAMOND"); Challenger und Grandmaster zählen zu Master."""
    name = (tier or "MASTER").split(" ")[0].upper()
    return "MASTER" if name in APEX_LEAGUES else name


def interleave_stages(ladder: dict[str, LadderEntry], rng: random.Random) -> list[str]:
    """Spieler je Elo-Stufe gemischt, die Stufen abwechselnd (Emerald, Diamond, Master, Emerald, …)."""
    groups: dict[str, list[str]] = {}
    for puuid, entry in ladder.items():
        groups.setdefault(stage_of(entry.tier), []).append(puuid)
    for group in groups.values():
        rng.shuffle(group)
    ordered: list[str] = []
    lists = list(groups.values())
    for index in range(max((len(group) for group in lists), default=0)):
        ordered.extend(group[index] for group in lists if index < len(group))
    return ordered


#: Ein Champion gehört zum Pool einer Rolle, wenn er mindestens so oft in dieser Rolle gespielt wird.
POOL_ROLE_SHARE = 0.15
#: Spieler mit weniger Punkten auf Champions der Rolle zählen nicht (zu wenig Erfahrung für einen Pool).
POOL_MIN_POINTS = 50_000


def pool_size(masteries: list[dict], role: str, shares: dict[int, dict[str, float]], cover: float = 0.8) -> int | None:
    """Wie viele Champions der Rolle `cover` der Mastery-Punkte des Spielers in dieser Rolle ausmachen."""
    points = sorted(
        (
            int(m.get("championPoints") or 0)
            for m in masteries
            if shares.get(int(m.get("championId") or 0), {}).get(role, 0.0) >= POOL_ROLE_SHARE
        ),
        reverse=True,
    )
    total = sum(points)
    if total < POOL_MIN_POINTS:
        return None
    running = 0
    for count, value in enumerate(points, start=1):
        running += value
        if running >= cover * total:
            return count
    return len(points)


def sample_pool(api: Api, store: Store, match: dict, shares: dict[int, dict[str, float]], rng: random.Random) -> None:
    """Eine Pool-Stichprobe aus einem zufälligen Teilnehmer des Matches; Fehler sind egal (nur Statistik)."""
    participants = [
        p for p in (match.get("info") or {}).get("participants") or []
        if p.get("puuid") and str(p.get("teamPosition") or "").lower() in ("top", "jungle", "middle", "bottom", "utility")
    ]
    if not participants:
        return
    player = rng.choice(participants)
    role = str(player["teamPosition"]).lower()
    try:
        masteries = api.masteries(player["puuid"])
    except Exception:  # noqa: BLE001 – eine fehlende Stichprobe stört nicht
        return
    size = pool_size(masteries or [], role, shares)
    if size is not None:
        platform = str((match.get("info") or {}).get("platformId") or "") or None
        store.save_pool_sample(role, platform, size)


def crawl_platforms(
    apis: dict[str, Api],
    store: Store,
    *,
    log: Callable[[str], None] = print,
    on_saved: Callable[[int], None] | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    **options,
) -> dict[str, CrawlResult | BaseException]:
    """Crawlt jeden Server in einem eigenen Thread; `max_matches` gilt je Server.

    `on_saved` bekommt die Summe über alle Server. Bricht ein Server mit einem Fehler ab, laufen die anderen
    weiter; der Fehler steht dann statt des Ergebnisses im Rückgabewert. Strg+C stoppt alle.
    """
    stop = threading.Event()
    lock = threading.Lock()
    total = 0
    results: dict[str, CrawlResult | BaseException] = {}

    def saved_one(_: int) -> None:
        nonlocal total
        with lock:
            total += 1
            count = total
        if on_saved:
            on_saved(count)

    def run(platform: str, api: Api) -> None:
        try:
            results[platform] = crawl(
                api,
                store,
                log=lambda message: log(f"[{platform}] {message}"),
                on_saved=saved_one,
                should_stop=lambda: stop.is_set() or should_stop(),
                **options,
            )
        except BaseException as err:  # noqa: BLE001 – Fehler eines Servers sollen die anderen nicht stoppen
            results[platform] = err
            log(f"[{platform}] abgebrochen: {err}")

    threads = [threading.Thread(target=run, args=item, name=f"crawl-{item[0]}", daemon=True) for item in apis.items()]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=0.5)
    except KeyboardInterrupt:
        stop.set()
        for thread in threads:
            thread.join()
        raise
    return results
