"""Blindpick-Sicherheit je Champion und Rolle: Wie stark schwanken seine Matchups, und wie wahrscheinlich bekommt er
einen Counter vorgesetzt, wenn er zuerst pickt?

Methode wie im Video „The math behind champion blindability“, angepasst an unsere Datenmenge:

1. **Abweichung von der Erwartung** statt roher Matchup-Werte, damit ein gerade starker Champion nicht überall als
   „Counter“ gilt. Gemessen wird das Gold bei Minute 15 gegen den Lane-Gegner: Es rauscht pro Spiel viel weniger als
   Sieg/Niederlage (bei ≈ 200 Spielen je Matchup ±1 statt ±3,5 Prozentpunkte). Erwartet ist die Differenz der
   beiden Champions gegen alle anderen (`g_a − g_b`), umgerechnet in Winrate über den Zusammenhang Gold → Sieg der
   Rolle (`k`, Steigung). Am 30.11.2026 (Mid, 150k Spiele) folgte die Matchup-Winrate dieser Gold-Abweichung mit
   Steigung 1,07, die Umrechnung trägt also.
2. **Streuung** der Abweichungen über alle Gegner, gewichtet nach Spielen (= wie oft man den Gegner trifft).
3. **Rauschen abziehen:** Auch gleich starke Matchups streuen durch Zufall; wie stark, folgt aus Varianz und Zahl
   der Spiele. Varianzen addieren sich: gemessen² = echt² + Rauschen², also echt = √(gemessen² − Rauschen²).
4. **Wahrscheinlichkeit gecountert zu werden:** P = 1 − (1 − q)^N. q = Anteil der Gegner (nach Pickrate in der
   Rolle), gegen die man mindestens `COUNTER_PP` Prozentpunkte unter der Erwartung liegt; je Matchup als
   Wahrscheinlichkeit aus der geschrumpften Schätzung (Normalverteilung, Prior N(0, echt²)), Gegner ohne genug
   Spiele mit dem Prior allein. N = Zahl der Champions im Pool des Gegners (aus `pool_samples`, sonst 7).
"""

from __future__ import annotations

import math
from typing import Any

#: Ab so vielen Prozentpunkten unter der Erwartung gilt ein Matchup als Counter.
COUNTER_PP = 2.0
#: Pool-Größe, solange keine eigenen Stichproben da sind (Wert aus dem Video: Mid-Spieler brauchen im Schnitt
#: 7 Champions für 80 % ihrer Mastery).
DEFAULT_POOL = 7.0
#: Mindestzahl an Spielen mit Gold @15 für einen Champion in einer Rolle bzw. für ein Matchup.
MIN_CHAMPION_GAMES = 1000
MIN_PAIR_GAMES = 20
#: Mindestens so viele bekannte Gegner, sonst ist die Streuung nicht schätzbar.
MIN_OPPONENTS = 10

LANE_SQL = """
SELECT a.role, a.champion_id, b.champion_id,
       count(*)                     AS games,
       avg(a.win::INTEGER)          AS win_rate,
       avg(a.gold_15 - b.gold_15)   AS gold_diff,
       var_samp(a.gold_15 - b.gold_15) AS gold_var
FROM participants a
JOIN participants b ON a.match_id = b.match_id AND a.role = b.role AND a.team_id <> b.team_id
JOIN matches m ON m.match_id = a.match_id
WHERE m.duration_s >= ? AND a.gold_15 IS NOT NULL AND b.gold_15 IS NOT NULL
GROUP BY ALL
"""

SLOPE_SQL = """
SELECT a.role, regr_slope(a.win::INTEGER, a.gold_15 - b.gold_15)
FROM participants a
JOIN participants b ON a.match_id = b.match_id AND a.role = b.role AND a.team_id <> b.team_id
JOIN matches m ON m.match_id = a.match_id
WHERE m.duration_s >= ? AND a.gold_15 IS NOT NULL AND b.gold_15 IS NOT NULL
GROUP BY a.role
"""

POOL_SQL = """
SELECT role, avg(pool_80), count(*)
FROM pool_samples
GROUP BY role
"""
#: So viele Stichproben je Rolle, bevor die gemessene Pool-Größe die Annahme ersetzt.
MIN_POOL_SAMPLES = 100


def normal_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def true_spread(effects: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    """(gemessene Streuung, Rauschen, echte Streuung) aus (Gewicht, Abweichung, Rausch-Varianz) je Gegner."""
    total = sum(w for w, _, _ in effects)
    mean = sum(w * x for w, x, _ in effects) / total
    measured2 = sum(w * (x - mean) ** 2 for w, x, _ in effects) / total
    noise2 = sum(w * v for w, _, v in effects) / total
    return math.sqrt(measured2), math.sqrt(noise2), math.sqrt(max(measured2 - noise2, 0.0))


def counter_probability(effect: float, noise_var: float, spread: float, threshold: float) -> float:
    """Wahrscheinlichkeit, dass das echte Matchup mindestens `threshold` unter der Erwartung liegt.

    Schätzung zum Prior N(0, spread²) hin geschrumpft (je mehr Rauschen, desto stärker)."""
    if spread <= 0:
        return 0.0
    prior = spread * spread
    if noise_var <= 0:
        mean, var = effect, 0.0
    else:
        shrink = prior / (prior + noise_var)
        mean, var = effect * shrink, prior * noise_var / (prior + noise_var)
    if var <= 0:
        return 1.0 if mean <= -threshold else 0.0
    return normal_cdf((-threshold - mean) / math.sqrt(var))


def blindability(con, min_duration_s: int) -> dict[str, dict[str, Any]]:
    """`blind["<rolle>:<championId>"]` für die App (siehe Modul-Doku). Werte in Prozentpunkten Winrate."""
    slopes = {role: k for role, k in con.execute(SLOPE_SQL, [min_duration_s]).fetchall() if k}
    pools: dict[str, float] = {}
    try:
        for role, pool, samples in con.execute(POOL_SQL).fetchall():
            if samples >= MIN_POOL_SAMPLES:
                pools[role] = float(pool)
    except Exception:  # noqa: BLE001 – alte Datenbanken ohne Tabelle
        pass

    pairs: dict[str, dict[int, dict[int, tuple[int, float, float, float]]]] = {}
    for role, a, b, games, win_rate, gold_diff, gold_var in con.execute(LANE_SQL, [min_duration_s]).fetchall():
        pairs.setdefault(role, {}).setdefault(int(a), {})[int(b)] = (
            int(games),
            float(win_rate),
            float(gold_diff or 0.0),
            float(gold_var or 0.0),
        )

    result: dict[str, dict[str, Any]] = {}
    for role, by_champion in pairs.items():
        k = slopes.get(role)
        if not k:
            continue
        # Stärke jedes Champions in der Lane: mittlere Gold-Differenz gegen alle, und seine Spiele
        games = {a: sum(p[0] for p in opp.values()) for a, opp in by_champion.items()}
        gold = {a: sum(p[0] * p[2] for p in opp.values()) / games[a] for a, opp in by_champion.items() if games[a]}
        total_games = sum(games.values())
        pool = pools.get(role, DEFAULT_POOL)

        for a, opponents in by_champion.items():
            if games[a] < MIN_CHAMPION_GAMES:
                continue
            effects: list[tuple[float, float, float]] = []
            known: dict[int, tuple[float, float]] = {}
            for b, (n, _, gold_diff, gold_var) in opponents.items():
                if n < MIN_PAIR_GAMES or b not in gold:
                    continue
                effect = 100 * k * (gold_diff - (gold[a] - gold[b]))
                noise_var = (100 * k) ** 2 * gold_var / n
                effects.append((n, effect, noise_var))
                known[b] = (effect, noise_var)
            if len(effects) < MIN_OPPONENTS:
                continue
            measured, noise, spread = true_spread(effects)

            # q: Anteil der Gegner (nach Pickrate in der Rolle, ohne a selbst), die a countern
            q = 0.0
            weight = 0.0
            counters: list[tuple[float, int]] = []
            for b, b_games in games.items():
                if b == a:
                    continue
                share = b_games / total_games
                effect, noise_var = known.get(b, (0.0, spread * spread * 1e6))
                p = counter_probability(effect, noise_var, spread, COUNTER_PP)
                q += share * p
                weight += share
                if b in known and p >= 0.5:
                    counters.append((effect, b))
            q = q / weight if weight else 0.0
            risk = 1 - (1 - q) ** pool
            counters.sort()
            result[f"{role}:{a}"] = {
                "spread": round(spread, 2),
                "measured": round(measured, 2),
                "noise": round(noise, 2),
                "q": round(q, 4),
                "risk": round(risk, 3),
                "pool": round(pool, 1),
                "games": games[a],
                "opponents": len(effects),
                # Die schlimmsten Counter (höchstens 5): [Gegner, Prozentpunkte unter der Erwartung]
                "counters": [[b, round(effect, 1)] for effect, b in counters[:5]],
            }
    return result
