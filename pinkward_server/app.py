"""Pinkward-Server: Anmeldung per Profil-Icon, Freunde, Online-Status, Lobby-Abzeichen, KI-Analyse.

Start: `uvicorn pinkward_server.app:app` (Einstellungen über Umgebungsvariablen, siehe `deploy/env.example`).
Die App spricht ihn unter https://api.pinkward.net an (Caddy davor, siehe `deploy/Caddyfile`).
"""

from __future__ import annotations

import os
import random
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .analysis import AnalysisRequest, Analyzer, GameData, LimitReached, NotConfigured
from .db import Account, Database
from .riot import PLATFORMS, NotFound, Riot, RiotApi, RiotError

#: Symbole, die jedes Konto hat (die Standard-Symbole 0–28); eins davon setzt man zur Anmeldung.
VERIFY_ICONS = range(0, 29)
CHALLENGE_SECONDS = 15 * 60
#: Wer so lange nicht gemeldet hat, zählt in Lobbys nicht mehr als Pinkward-Nutzer
LOBBY_SECONDS = 10 * 60
DEFAULT_MATCHUPS_URL = "https://github.com/Seimouun/pinkward-data/releases/download/data/matchups.json"


class StartBody(BaseModel):
    gameName: str = Field(min_length=1, max_length=32)
    tagLine: str = Field(min_length=1, max_length=8)
    platform: str
    #: Aktuelles Symbol laut Client, damit das vorgegebene ein anderes ist
    currentIconId: int | None = None


class VerifyBody(BaseModel):
    challengeId: str


class MeBody(BaseModel):
    showInLobby: bool


class PresenceBody(BaseModel):
    status: Literal["online", "lobby", "queue", "champSelect", "inGame"]
    championId: int | None = None
    queueId: int | None = None


class RiotIdBody(BaseModel):
    gameName: str = Field(min_length=1, max_length=32)
    tagLine: str = Field(min_length=1, max_length=8)


class LobbyBody(BaseModel):
    players: list[RiotIdBody] = Field(max_length=10)


class Services:
    def __init__(self, db: Database, riot: Riot, analyzer: Analyzer):
        self.db = db
        self.riot = riot
        self.analyzer = analyzer


def services_from_env() -> Services:
    db = Database(os.environ.get("PINKWARD_DB", "/data/server.db"))
    riot = RiotApi(os.environ.get("RIOT_API_KEY", ""))
    client = None
    if os.environ.get("ANTHROPIC_API_KEY"):
        import anthropic

        client = anthropic.AsyncAnthropic()
    analyzer = Analyzer(
        db,
        GameData(os.environ.get("MATCHUPS_URL", DEFAULT_MATCHUPS_URL)),
        client,
        model=os.environ.get("AI_MODEL", "claude-opus-5-5"),
        daily_per_user=int(os.environ.get("AI_DAILY_PER_USER", "20")),
        daily_total=int(os.environ.get("AI_DAILY_TOTAL", "300")),
    )
    return Services(db, riot, analyzer)


def create_app(services: Services | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.services = services or services_from_env()
        yield

    app = FastAPI(title="Pinkward", lifespan=lifespan, docs_url=None, redoc_url=None)
    # Die App läuft unter tauri://localhost bzw. http://tauri.localhost; Anmeldung per Bearer-Token, keine Cookies.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    def svc(request: Request) -> Services:
        return request.app.state.services

    def bearer(authorization: str | None) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "not_signed_in")
        return authorization.removeprefix("Bearer ").strip()

    def current(request: Request, authorization: str | None = Header(default=None)) -> Account:
        account = svc(request).db.session_account(bearer(authorization))
        if account is None:
            raise HTTPException(401, "not_signed_in")
        return account

    @app.get("/v1/health")
    async def health():
        return {"ok": True}

    # Anmeldung: Die App nennt ihre Riot-ID, der Server gibt ein Standard-Symbol vor, der Spieler setzt es im
    # Client, der Server prüft es über die Riot-API. Danach gibt es ein Token; das Symbol kann wieder weg.


    @app.post("/v1/auth/start")
    async def auth_start(body: StartBody, request: Request):
        s = svc(request)
        if body.platform not in PLATFORMS:
            raise HTTPException(400, "unknown_platform")
        try:
            puuid, game_name, tag_line = await s.riot.puuid(body.platform, body.gameName, body.tagLine)
            icon = await s.riot.profile_icon(body.platform, puuid)
        except NotFound:
            raise HTTPException(404, "riot_id_not_found")
        except RiotError:
            raise HTTPException(503, "riot_unavailable")
        choices = [i for i in VERIFY_ICONS if i not in (icon, body.currentIconId)]
        icon_id = random.choice(choices)
        challenge_id, expires = s.db.create_challenge(puuid, game_name, tag_line, body.platform, icon_id, CHALLENGE_SECONDS)
        return {"challengeId": challenge_id, "iconId": icon_id, "expiresAt": int(expires * 1000)}


    @app.post("/v1/auth/verify")
    async def auth_verify(body: VerifyBody, request: Request):
        s = svc(request)
        challenge = s.db.challenge(body.challengeId)
        if challenge is None:
            raise HTTPException(404, "challenge_expired")
        try:
            icon = await s.riot.profile_icon(challenge["platform"], challenge["puuid"])
        except RiotError:
            raise HTTPException(503, "riot_unavailable")
        if icon != challenge["icon_id"]:
            raise HTTPException(409, "icon_mismatch")
        s.db.delete_challenge(body.challengeId)
        s.db.upsert_account(challenge["puuid"], challenge["game_name"], challenge["tag_line"], challenge["platform"])
        token = s.db.create_session(challenge["puuid"])
        return {"token": token, "account": me_json(s.db.account(challenge["puuid"]))}

    def me_json(account: Account) -> dict:
        return {**account.riot_id, "platform": account.platform, "showInLobby": account.show_in_lobby}

    @app.get("/v1/me")
    async def me(account: Account = Depends(current)):
        return me_json(account)


    @app.patch("/v1/me")
    async def update_me(body: MeBody, request: Request, account: Account = Depends(current)):
        svc(request).db.set_show_in_lobby(account.puuid, body.showInLobby)
        return me_json(svc(request).db.account(account.puuid))

    @app.delete("/v1/me")
    async def delete_me(request: Request, account: Account = Depends(current)):
        """Konto löschen: Riot-ID, PUUID, Sitzungen, Freundschaften und Zähler sind danach weg."""
        svc(request).db.delete_account(account.puuid)
        return {"ok": True}

    @app.post("/v1/auth/logout")
    async def logout(request: Request, authorization: str | None = Header(default=None)):
        s = svc(request)
        token = bearer(authorization)
        account = s.db.session_account(token)
        if account:
            s.db.go_offline(account.puuid)
        s.db.delete_session(token)
        return {"ok": True}

    # Online-Status und Freunde

    def friends_json(s: Services, account: Account) -> dict:
        now = time.time()
        result: dict[str, list] = {"friends": [], "incoming": [], "outgoing": []}
        for kind, other in s.db.friend_rows(account.puuid):
            entry = other.riot_id
            if kind == "friend":
                online = other.online(now)
                entry.update(
                    online=online,
                    status=other.status if online else "offline",
                    championId=other.champion_id if online else None,
                    queueId=other.queue_id if online else None,
                    lastSeen=int(other.last_seen * 1000) if other.last_seen else None,
                )
                result["friends"].append(entry)
            else:
                result["incoming" if kind == "incoming" else "outgoing"].append(entry)
        result["friends"].sort(key=lambda f: (not f["online"], f["gameName"].casefold()))
        return result


    @app.post("/v1/presence")
    async def presence(body: PresenceBody, request: Request, account: Account = Depends(current)):
        """Lebenszeichen der App (alle 30 s und bei jedem Wechsel); Antwort ist gleich die Freundesliste."""
        s = svc(request)
        s.db.set_presence(account.puuid, body.status, body.championId, body.queueId)
        return friends_json(s, account)

    @app.post("/v1/presence/offline")
    async def offline(request: Request, account: Account = Depends(current)):
        svc(request).db.go_offline(account.puuid)
        return {"ok": True}

    @app.get("/v1/friends")
    async def friends(request: Request, account: Account = Depends(current)):
        return friends_json(svc(request), account)


    def other(s: Services, body: RiotIdBody, account: Account) -> Account:
        target = s.db.account_by_name(body.gameName, body.tagLine)
        if target is None:
            raise HTTPException(404, "not_on_pinkward")
        if target.puuid == account.puuid:
            raise HTTPException(400, "self")
        return target

    @app.post("/v1/friends")
    async def add_friend(body: RiotIdBody, request: Request, account: Account = Depends(current)):
        s = svc(request)
        status = s.db.request_friend(account.puuid, other(s, body, account).puuid)
        return {"status": status, **friends_json(s, account)}

    @app.post("/v1/friends/accept")
    async def accept_friend(body: RiotIdBody, request: Request, account: Account = Depends(current)):
        s = svc(request)
        if not s.db.accept_friend(account.puuid, other(s, body, account).puuid):
            raise HTTPException(404, "no_request")
        return friends_json(s, account)

    @app.post("/v1/friends/remove")
    async def remove_friend(body: RiotIdBody, request: Request, account: Account = Depends(current)):
        """Entfernt einen Freund, lehnt eine Anfrage ab oder zieht die eigene zurück."""
        s = svc(request)
        s.db.remove_friend(account.puuid, other(s, body, account).puuid)
        return friends_json(s, account)

    # Lobby: Wer von den Spielern nutzt gerade Pinkward? Nur, wer das erlaubt, und nur bis zu 10 Namen je Anfrage
    # (eine Lobby bzw. ein Spiel).


    @app.post("/v1/lobby")
    async def lobby(body: LobbyBody, request: Request, account: Account = Depends(current)):
        s = svc(request)
        now = time.time()
        using = []
        for player in body.players:
            target = s.db.account_by_name(player.gameName, player.tagLine)
            if target and target.show_in_lobby and now - target.last_seen < LOBBY_SECONDS:
                using.append(target.riot_id)
        return {"players": using}

    # KI-Analyse

    @app.post("/v1/analysis")
    async def analysis(body: AnalysisRequest, request: Request, account: Account = Depends(current)):
        try:
            result, shared = await svc(request).analyzer.get(account, body)
        except NotConfigured:
            raise HTTPException(503, "ai_not_configured")
        except LimitReached:
            raise HTTPException(429, "ai_limit")
        return {"analysis": result, "shared": shared}

    return app


app = create_app()
