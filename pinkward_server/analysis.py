"""KI-Spielanalyse je Spiel und Team, einmal gerechnet und an alle Pinkward-Nutzer des Teams verteilt.

Ablauf: Der erste Pinkward-Nutzer eines Teams fragt an, der Server rechnet; wer aus demselben Team währenddessen
fragt, wartet auf dieselbe Rechnung (kein zweiter Claude-Aufruf), wer danach fragt, bekommt sie aus der Datenbank.
Das Gegnerteam hat einen anderen Schlüssel und bekommt seine eigene Analyse.

Der Schlüssel enthält den Draft (Champions mit Rollen): Nur wer im Spiel ist, kennt Spiel-ID und Draft, und eine
abweichende Eingabe (z. B. von Hand gesetzte Gegner-Rollen) bekommt eine eigene Analyse statt eine fremde zu ersetzen.

Harte Zahlen (Matchup-Winrates, Gold bei Minute 15, Stärke in der Rolle) rechnet der Server selbst aus den
pinkward-data-Daten; Claude erklärt sie nur.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from .db import Account, Database

Role = Literal["top", "jungle", "middle", "bottom", "utility"]
ROLES: tuple[Role, ...] = ("top", "jungle", "middle", "bottom", "utility")
ROLE_NAMES = {
    "de": {"top": "Top", "jungle": "Jungle", "middle": "Mid", "bottom": "Bot", "utility": "Support"},
    "en": {"top": "Top", "jungle": "Jungle", "middle": "Mid", "bottom": "Bot", "utility": "Support"},
}
#: Wie die Tierliste der App: Winrates zum Schnitt ziehen, damit wenig gespielte Paare nicht ausschlagen
PRIOR_GAMES = 20
TIER_PRIOR_GAMES = 700


class Pick(BaseModel):
    championId: int = Field(gt=0, lt=100_000)
    role: Role | None = None


class AnalysisRequest(BaseModel):
    platform: str = Field(pattern=r"^[A-Z0-9]{2,5}$")
    gameId: int = Field(gt=0)
    team: Literal[100, 200]
    language: Literal["de", "en"] = "de"
    allies: list[Pick] = Field(min_length=1, max_length=5)
    enemies: list[Pick] = Field(min_length=1, max_length=5)

    @field_validator("allies", "enemies")
    @classmethod
    def distinct(cls, picks: list[Pick]) -> list[Pick]:
        if len({pick.championId for pick in picks}) != len(picks):
            raise ValueError("Champion doppelt")
        return picks

    def key(self) -> str:
        def side(picks: list[Pick]) -> str:
            return ",".join(sorted(f"{p.role or '-'}:{p.championId}" for p in picks))

        draft = hashlib.sha256(f"{side(self.allies)}|{side(self.enemies)}".encode()).hexdigest()[:16]
        return f"{self.platform}:{self.gameId}:{self.team}:{self.language}:{draft}"


class LaneTip(BaseModel):
    role: Role
    tip: str


class Analysis(BaseModel):
    """Was Claude liefert (strukturierte Ausgabe)."""

    summary: str
    winCondition: str
    earlyGame: str
    objectives: str
    teamfights: str
    lanes: list[LaneTip]
    watchOut: list[str]


ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "2 Sätze: Wie steht der Draft, worauf läuft das Spiel hinaus"},
        "winCondition": {"type": "string", "description": "Wie dieses Team gewinnt, 1–2 Sätze"},
        "earlyGame": {"type": "string", "description": "Plan für die ersten 14 Minuten (Jungle-Pfad, Lanes mit Prio)"},
        "objectives": {"type": "string", "description": "Drachen, Grubs, Herold, Baron: was wann lohnt"},
        "teamfights": {"type": "string", "description": "Wie und wo kämpfen, wen fokussieren, wen schützen"},
        "lanes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": list(ROLES)},
                    "tip": {"type": "string", "description": "Ein konkreter Satz für diese Lane"},
                },
                "required": ["role", "tip"],
                "additionalProperties": False,
            },
        },
        "watchOut": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2–4 Gefahren des Gegnerteams (Champions, Spikes, Combos)",
        },
    },
    "required": ["summary", "winCondition", "earlyGame", "objectives", "teamfights", "lanes", "watchOut"],
    "additionalProperties": False,
}

SYSTEM = {
    "de": (
        "Du bist Analyst für League of Legends (Solo Queue, Master+). Du bekommst den Draft beider Teams und Zahlen "
        "aus über 100.000 aktuellen High-Elo-Spielen. Schreib dem eigenen Team (sprich es mit „ihr“ an) eine kurze, "
        "konkrete Spielanalyse auf Deutsch. Stütze dich auf die Zahlen und auf bekannte Stärken der Champions "
        "(Power-Spikes, Skalierung, Engage, Schadensart); erfinde keine Zahlen. Wo Zahlen fehlen oder auf wenigen "
        "Spielen beruhen, formuliere vorsichtig. Keine Spielernamen, keine Wertung einzelner Spieler. "
        "Jedes Feld knapp: ein bis zwei Sätze, Lane-Tipps je ein Satz."
    ),
    "en": (
        "You are a League of Legends analyst (solo queue, Master+). You get both teams' draft and numbers from over "
        "100,000 recent high-elo games. Write a short, concrete game analysis in English for the own team (address "
        "them as “you”). Base it on the numbers and on well-known champion strengths (power spikes, scaling, engage, "
        "damage type); never invent numbers. Where numbers are missing or based on few games, phrase it carefully. "
        "No player names, no judgement of individual players. Every field short: one or two sentences, lane tips one "
        "sentence each."
    ),
}


class LimitReached(Exception):
    pass


class NotConfigured(Exception):
    pass


class GameData:
    """matchups.json aus dem Release und die Champion-Namen aus Data Dragon, mit Zwischenspeicher."""

    def __init__(self, matchups_url: str, client: httpx.AsyncClient | None = None, ttl: float = 3 * 3600):
        self.matchups_url = matchups_url
        self.client = client or httpx.AsyncClient(timeout=30, follow_redirects=True)
        self.ttl = ttl
        self._matchups: tuple[float, dict] | None = None
        self._names: dict[str, tuple[float, dict[int, str]]] = {}

    async def matchups(self) -> dict:
        if self._matchups and time.time() - self._matchups[0] < self.ttl:
            return self._matchups[1]
        try:
            response = await self.client.get(self.matchups_url)
            response.raise_for_status()
            self._matchups = (time.time(), response.json())
        except httpx.HTTPError:
            if not self._matchups:
                raise
        return self._matchups[1]

    async def names(self, language: str) -> dict[int, str]:
        locale = "de_DE" if language == "de" else "en_US"
        cached = self._names.get(locale)
        if cached and time.time() - cached[0] < 24 * 3600:
            return cached[1]
        versions = (await self.client.get("https://ddragon.leagueoflegends.com/api/versions.json")).json()
        data = (
            await self.client.get(f"https://ddragon.leagueoflegends.com/cdn/{versions[0]}/data/{locale}/champion.json")
        ).json()
        names = {int(entry["key"]): entry["name"] for entry in data["data"].values()}
        self._names[locale] = (time.time(), names)
        return names


def facts(request: AnalysisRequest, data: dict, names: dict[int, str]) -> dict:
    """Zahlen für Claude: je Lane das Matchup, je Champion die Stärke in seiner Rolle."""
    matchups: dict = data.get("matchups", {})
    roles: dict = data.get("roles", {})
    role_wins: dict = data.get("roleWins", {})
    role_name = ROLE_NAMES[request.language]

    def name(champion_id: int) -> str:
        return names.get(champion_id, f"#{champion_id}")

    def strength(pick: Pick) -> dict:
        info: dict = {"champion": name(pick.championId), "role": role_name[pick.role] if pick.role else None}
        if pick.role:
            games = roles.get(str(pick.championId), {}).get(pick.role, 0)
            wins = role_wins.get(str(pick.championId), {}).get(pick.role, 0)
            info["gamesInRole"] = games
            if games:
                info["winRateInRole"] = round(100 * (wins + TIER_PRIOR_GAMES / 2) / (games + TIER_PRIOR_GAMES), 1)
        return info

    lanes = []
    enemy_by_role = {pick.role: pick for pick in request.enemies if pick.role}
    for ally in request.allies:
        enemy = enemy_by_role.get(ally.role) if ally.role else None
        if not ally.role or not enemy:
            continue
        record = matchups.get(f"{ally.role}:{ally.championId}:{enemy.championId}")
        flip = False
        if record is None:
            record = matchups.get(f"{ally.role}:{enemy.championId}:{ally.championId}")
            flip = record is not None
        lane: dict = {"lane": role_name[ally.role], "ours": name(ally.championId), "theirs": name(enemy.championId)}
        if record and record.get("games"):
            games = record["games"]
            wins = games - record["wins"] if flip else record["wins"]
            lane["games"] = games
            lane["ourWinRate"] = round(100 * (wins + PRIOR_GAMES / 2) / (games + PRIOR_GAMES), 1)
            gold = record.get("goldDiff15")
            if gold is not None:
                lane["ourGoldDiffAt15"] = round(-gold if flip else gold)
        else:
            lane["games"] = 0
        lanes.append(lane)

    return {
        "ourTeam": [strength(pick) for pick in request.allies],
        "enemyTeam": [strength(pick) for pick in request.enemies],
        "laneMatchups": lanes,
        "dataset": {"matches": data.get("matches"), "patches": data.get("patches")},
    }


class Analyzer:
    def __init__(
        self,
        db: Database,
        data: GameData,
        client,  # anthropic.AsyncAnthropic oder ein Ersatz im Test
        model: str,
        daily_per_user: int,
        daily_total: int,
    ):
        self.db = db
        self.data = data
        self.client = client
        self.model = model
        self.daily_per_user = daily_per_user
        self.daily_total = daily_total
        self.inflight: dict[str, asyncio.Task] = {}

    async def get(self, account: Account, request: AnalysisRequest) -> tuple[dict, bool]:
        """Analyse und ob sie von jemand anderem angestoßen wurde (bzw. schon da war)."""
        key = request.key()
        stored = self.db.analysis(key)
        if stored is not None:
            return json.loads(stored), True
        task = self.inflight.get(key)
        if task is not None:
            # shield: Bricht dieser Aufrufer ab, rechnet die Analyse für die anderen weiter.
            return await asyncio.shield(task), True

        if self.client is None:
            raise NotConfigured()
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.db.ai_count(day, account.puuid) >= self.daily_per_user or self.db.ai_count(day) >= self.daily_total:
            raise LimitReached()
        self.db.count_ai(account.puuid, day)

        task = asyncio.create_task(self._compute(key, request))
        self.inflight[key] = task
        task.add_done_callback(lambda _: self.inflight.pop(key, None))
        return await asyncio.shield(task), False

    async def _compute(self, key: str, request: AnalysisRequest) -> dict:
        data, names = await asyncio.gather(self.data.matchups(), self.data.names(request.language))
        payload = facts(request, data, names)
        response = await self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": ANALYSIS_SCHEMA}},
            system=SYSTEM[request.language],
            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("Analyse abgelehnt")
        text = next((block.text for block in response.content if block.type == "text"), None)
        if text is None:
            raise RuntimeError(f"Keine Antwort (stop_reason {response.stop_reason})")
        result = Analysis.model_validate_json(text).model_dump()
        self.db.store_analysis(key, json.dumps(result, ensure_ascii=False))
        return result
