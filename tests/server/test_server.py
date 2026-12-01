"""Server-Tests mit nachgebauter Riot-API und nachgebautem Claude-Aufruf (kein Netz, kein Key)."""

import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi", reason="Server-Abhängigkeiten fehlen (pip install -r requirements-dev.txt)")
from fastapi.testclient import TestClient  # noqa: E402

from pinkward_server.analysis import AnalysisRequest, Analyzer, facts
from pinkward_server.app import Services, create_app
from pinkward_server.db import Database
from pinkward_server.riot import NotFound

ANSWER = {
    "summary": "Ihr skaliert besser.",
    "winCondition": "Bis 25 Minuten sauber farmen.",
    "earlyGame": "Vi geht Top.",
    "objectives": "Grubs zuerst.",
    "teamfights": "Jinx schützen.",
    "lanes": [{"role": "middle", "tip": "Vor Level 6 vorsichtig."}],
    "watchOut": ["LeBlanc ab Level 6"],
}


class FakeRiot:
    def __init__(self):
        # Riot-ID → (puuid, Symbol)
        self.accounts = {"anna#euw": ["puuid-anna", 7], "ben#euw": ["puuid-ben", 3]}

    def _get(self, game_name, tag_line):
        try:
            return self.accounts[f"{game_name.lower()}#{tag_line.lower()}"]
        except KeyError:
            raise NotFound(game_name)

    async def puuid(self, platform, game_name, tag_line):
        return self._get(game_name, tag_line)[0], game_name, tag_line

    async def profile_icon(self, platform, puuid):
        return next(icon for p, icon in self.accounts.values() if p == puuid)


class FakeData:
    async def matchups(self):
        return {
            "matches": 1000,
            "patches": ["16.23"],
            "matchups": {"middle:103:7": {"games": 80, "wins": 36, "goldDiff15": -250}},
            "roles": {"103": {"middle": 5000}},
            "roleWins": {"103": {"middle": 2600}},
        }

    async def names(self, language):
        return {103: "Ahri", 7: "LeBlanc", 222: "Jinx", 202: "Jhin"}


class FakeClaude:
    def __init__(self, delay=0.0):
        self.calls = 0
        self.delay = delay
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.calls += 1
        await asyncio.sleep(self.delay)
        assert kwargs["output_config"]["format"]["type"] == "json_schema"
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(ANSWER))])


@pytest.fixture
def setup(tmp_path):
    db = Database(tmp_path / "server.db")
    riot = FakeRiot()
    claude = FakeClaude()
    analyzer = Analyzer(db, FakeData(), claude, model="test", daily_per_user=2, daily_total=100)
    services = Services(db, riot, analyzer)
    with TestClient(create_app(services)) as client:
        yield SimpleNamespace(client=client, riot=riot, claude=claude, db=db)


def sign_in(s, name):
    start = s.client.post("/v1/auth/start", json={"gameName": name, "tagLine": "EUW", "platform": "EUW1"}).json()
    s.riot.accounts[f"{name.lower()}#euw"][1] = start["iconId"]
    response = s.client.post("/v1/auth/verify", json={"challengeId": start["challengeId"]})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_sign_in_needs_the_icon(setup):
    start = setup.client.post("/v1/auth/start", json={"gameName": "Anna", "tagLine": "EUW", "platform": "EUW1"}).json()
    assert start["iconId"] != 7
    assert setup.client.post("/v1/auth/verify", json={"challengeId": start["challengeId"]}).status_code == 409
    setup.riot.accounts["anna#euw"][1] = start["iconId"]
    ok = setup.client.post("/v1/auth/verify", json={"challengeId": start["challengeId"]})
    assert ok.json()["account"]["gameName"] == "Anna"
    # Einmal verbraucht
    assert setup.client.post("/v1/auth/verify", json={"challengeId": start["challengeId"]}).status_code == 404
    assert setup.client.post("/v1/auth/start", json={"gameName": "X", "tagLine": "EUW", "platform": "EUW1"}).status_code == 404


def test_requests_without_token_are_rejected(setup):
    assert setup.client.get("/v1/friends").status_code == 401
    assert setup.client.get("/v1/friends", headers={"Authorization": "Bearer falsch"}).status_code == 401


def test_friends_and_presence(setup):
    anna, ben = sign_in(setup, "Anna"), sign_in(setup, "Ben")
    assert setup.client.post("/v1/friends", json={"gameName": "nobody", "tagLine": "EUW"}, headers=anna).status_code == 404
    added = setup.client.post("/v1/friends", json={"gameName": "ben", "tagLine": "euw"}, headers=anna).json()
    assert added["status"] == "pending" and added["outgoing"] == [{"gameName": "Ben", "tagLine": "EUW"}]
    incoming = setup.client.get("/v1/friends", headers=ben).json()["incoming"]
    assert incoming == [{"gameName": "Anna", "tagLine": "EUW"}]
    setup.client.post("/v1/friends/accept", json={"gameName": "Anna", "tagLine": "EUW"}, headers=ben)

    setup.client.post("/v1/presence", json={"status": "inGame", "championId": 103}, headers=ben)
    friends = setup.client.post("/v1/presence", json={"status": "online"}, headers=anna).json()["friends"]
    assert friends[0]["online"] and friends[0]["status"] == "inGame" and friends[0]["championId"] == 103
    # Keine PUUID nach außen
    assert "puuid" not in json.dumps(friends)

    setup.client.post("/v1/presence/offline", headers=ben)
    assert setup.client.get("/v1/friends", headers=anna).json()["friends"][0]["online"] is False
    setup.client.post("/v1/friends/remove", json={"gameName": "Ben", "tagLine": "EUW"}, headers=anna)
    assert setup.client.get("/v1/friends", headers=ben).json()["friends"] == []


def test_delete_account_removes_everything(setup):
    anna, ben = sign_in(setup, "Anna"), sign_in(setup, "Ben")
    setup.client.post("/v1/friends", json={"gameName": "Ben", "tagLine": "EUW"}, headers=anna)
    assert setup.client.delete("/v1/me", headers=anna).json() == {"ok": True}
    assert setup.client.get("/v1/me", headers=anna).status_code == 401
    assert setup.client.get("/v1/friends", headers=ben).json()["incoming"] == []
    assert setup.db.account("puuid-anna") is None
    # Wieder anmelden geht, als neues Konto
    sign_in(setup, "Anna")


def test_mutual_requests_become_friends(setup):
    anna, ben = sign_in(setup, "Anna"), sign_in(setup, "Ben")
    setup.client.post("/v1/friends", json={"gameName": "Ben", "tagLine": "EUW"}, headers=anna)
    assert setup.client.post("/v1/friends", json={"gameName": "Anna", "tagLine": "EUW"}, headers=ben).json()["status"] == "accepted"


def test_lobby_shows_only_visible_and_recent_users(setup):
    anna, ben = sign_in(setup, "Anna"), sign_in(setup, "Ben")
    setup.client.post("/v1/presence", json={"status": "lobby"}, headers=ben)
    body = {"players": [{"gameName": "Ben", "tagLine": "EUW"}, {"gameName": "Fremd", "tagLine": "EUW"}]}
    assert setup.client.post("/v1/lobby", json=body, headers=anna).json()["players"] == [{"gameName": "Ben", "tagLine": "EUW"}]
    setup.client.patch("/v1/me", json={"showInLobby": False}, headers=ben)
    assert setup.client.post("/v1/lobby", json=body, headers=anna).json()["players"] == []


def analysis_body(team=100, enemy_roles=True):
    return {
        "platform": "EUW1",
        "gameId": 123456,
        "team": team,
        "language": "de",
        "allies": [{"championId": 103, "role": "middle"}, {"championId": 222, "role": "bottom"}],
        "enemies": [
            {"championId": 7, "role": "middle" if enemy_roles else None},
            {"championId": 202, "role": "bottom" if enemy_roles else None},
        ],
    }


def test_one_analysis_per_team(setup):
    anna, ben = sign_in(setup, "Anna"), sign_in(setup, "Ben")
    first = setup.client.post("/v1/analysis", json=analysis_body(), headers=anna).json()
    second = setup.client.post("/v1/analysis", json=analysis_body(), headers=ben).json()
    assert first["analysis"] == second["analysis"] == ANSWER
    assert (first["shared"], second["shared"]) == (False, True)
    assert setup.claude.calls == 1
    # Das andere Team bekommt eine eigene
    setup.client.post("/v1/analysis", json=analysis_body(team=200), headers=ben)
    assert setup.claude.calls == 2


def test_daily_limit(setup):
    anna = sign_in(setup, "Anna")
    for game in (1, 2):
        assert setup.client.post("/v1/analysis", json={**analysis_body(), "gameId": game}, headers=anna).status_code == 200
    assert setup.client.post("/v1/analysis", json={**analysis_body(), "gameId": 3}, headers=anna).status_code == 429


def test_waiting_requests_share_one_call(tmp_path):
    db = Database(tmp_path / "s.db")
    db.upsert_account("p1", "A", "EUW", "EUW1")
    db.upsert_account("p2", "B", "EUW", "EUW1")
    claude = FakeClaude(delay=0.05)
    analyzer = Analyzer(db, FakeData(), claude, model="test", daily_per_user=5, daily_total=5)
    request = AnalysisRequest.model_validate(analysis_body())

    async def run():
        return await asyncio.gather(*(analyzer.get(db.account(p), request) for p in ("p1", "p2", "p1")))

    results = asyncio.run(run())
    assert claude.calls == 1
    assert [shared for _, shared in results] == [False, True, True]


def test_facts_contain_lane_numbers():
    request = AnalysisRequest.model_validate(analysis_body())
    data = asyncio.run(FakeData().matchups())
    result = facts(request, data, {103: "Ahri", 7: "LeBlanc"})
    mid = result["laneMatchups"][0]
    assert mid["ours"] == "Ahri" and mid["games"] == 80 and mid["ourGoldDiffAt15"] == -250
    assert 45 < mid["ourWinRate"] < 47
