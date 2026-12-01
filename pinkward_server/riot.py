"""Die zwei Riot-API-Abfragen der Anmeldung: Riot-ID → PUUID und PUUID → Profil-Icon.

Der Server teilt sich den Key mit dem Crawler; bei 429 wird kurz gewartet und erneut gefragt.
"""

from __future__ import annotations

import asyncio
from typing import Protocol
from urllib.parse import quote

import httpx

PLATFORMS = {
    "EUW1": "europe", "EUN1": "europe", "TR1": "europe", "RU": "europe", "ME1": "europe",
    "NA1": "americas", "BR1": "americas", "LA1": "americas", "LA2": "americas",
    "KR": "asia", "JP1": "asia",
    # account-v1 gibt es nur in americas/asia/europe; Konten sind weltweit gleich
    "OC1": "asia", "SG2": "asia", "TW2": "asia", "VN2": "asia", "PH2": "asia", "TH2": "asia",
}


class RiotError(Exception):
    pass


class NotFound(RiotError):
    pass


class Riot(Protocol):
    async def puuid(self, platform: str, game_name: str, tag_line: str) -> tuple[str, str, str]: ...

    async def profile_icon(self, platform: str, puuid: str) -> int: ...


class RiotApi:
    def __init__(self, api_key: str, client: httpx.AsyncClient | None = None):
        self.api_key = api_key
        self.client = client or httpx.AsyncClient(timeout=10)

    async def _get(self, url: str) -> dict:
        for attempt in range(4):
            response = await self.client.get(url, headers={"X-Riot-Token": self.api_key})
            if response.status_code == 429 and attempt < 3:
                await asyncio.sleep(min(float(response.headers.get("Retry-After", 2)), 10))
                continue
            if response.status_code == 404:
                raise NotFound(url)
            if response.status_code >= 400:
                raise RiotError(f"Riot-API: HTTP {response.status_code}")
            return response.json()
        raise RiotError("Riot-API: zu viele Anfragen")

    async def puuid(self, platform: str, game_name: str, tag_line: str) -> tuple[str, str, str]:
        """PUUID und die Schreibweise der Riot-ID, wie Riot sie führt."""
        region = PLATFORMS[platform]
        data = await self._get(
            f"https://{region}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/"
            f"{quote(game_name, safe='')}/{quote(tag_line, safe='')}"
        )
        return data["puuid"], data.get("gameName", game_name), data.get("tagLine", tag_line)

    async def profile_icon(self, platform: str, puuid: str) -> int:
        data = await self._get(
            f"https://{platform.lower()}.api.riotgames.com/lol/summoner/v4/summoners/by-puuid/{quote(puuid, safe='')}"
        )
        return int(data["profileIconId"])
