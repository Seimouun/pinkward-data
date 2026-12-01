import random

from factories import make_match

from leaguestats.blind import blindability, counter_probability, true_spread
from leaguestats.crawl import pool_size, sample_pool
from leaguestats.export import build_export
from leaguestats.matches import parse_match


def test_noise_is_subtracted_from_the_spread():
    # Nur Zufall: gemessene Streuung ≈ Rauschen, echte Streuung 0
    rng = random.Random(3)
    effects = [(100, rng.gauss(0, 3.0), 9.0) for _ in range(400)]
    measured, noise, spread = true_spread(effects)
    assert abs(measured - 3.0) < 0.3 and abs(noise - 3.0) < 1e-9
    assert spread < 1.0
    # Echte Unterschiede (±2) plus Rauschen (3): echt² = gemessen² − Rauschen²
    effects = [(100, rng.choice((-2.0, 2.0)) + rng.gauss(0, 3.0), 9.0) for _ in range(4000)]
    assert abs(true_spread(effects)[2] - 2.0) < 0.3


def test_counter_probability_shrinks_noisy_matchups():
    # Gleiche Messung, aber verrauschter: weniger sicher ein Counter
    sure = counter_probability(-5.0, 0.5, 2.0, 2.0)
    noisy = counter_probability(-5.0, 20.0, 2.0, 2.0)
    assert sure > 0.9 and noisy < sure
    assert counter_probability(0.0, 1.0, 0.0, 2.0) == 0.0


def insert_games(store, rng, champions, counter=None, games=60):
    """Mid-Spiele zwischen allen Paaren; `counter=(a, b, gold)`: a liegt gegen b um `gold` hinten."""
    matches, rows = [], {"match_id": [], "team_id": [], "champion_id": [], "win": [], "gold_15": []}
    for a in champions:
        for b in champions:
            if a >= b:
                continue
            for _ in range(games):
                match_id = f"EUW1_{len(matches)}"
                matches.append(match_id)
                gold = rng.gauss(0, 1500)
                if counter and {a, b} == {counter[0], counter[1]}:
                    gold += counter[2] if a == counter[0] else -counter[2]
                a_wins = gold + rng.gauss(0, 2500) > 0
                for team, champion, win, gold_15 in ((100, a, a_wins, 6000 + gold / 2), (200, b, not a_wins, 6000 - gold / 2)):
                    for key, value in zip(rows, (match_id, team, champion, win, int(gold_15))):
                        rows[key].append(value)
    store.con.execute(
        "INSERT INTO matches BY NAME SELECT unnest(?) AS match_id, '16.23' AS patch, 1800 AS duration_s, true AS has_timeline",
        [matches],
    )
    store.con.execute(
        "INSERT INTO participants BY NAME SELECT unnest(?) AS match_id, unnest(?) AS team_id, 'middle' AS role, "
        "unnest(?) AS champion_id, unnest(?) AS win, unnest(?) AS gold_15",
        [rows["match_id"], rows["team_id"], rows["champion_id"], rows["win"], rows["gold_15"]],
    )


def test_finds_the_counter_and_the_risky_blind_pick(store):
    rng = random.Random(7)
    champions = list(range(1, 21))
    insert_games(store, rng, champions, counter=(1, 2, -900), games=150)
    blind = blindability(store.con, 900)
    one = blind["middle:1"]
    assert one["counters"][0][0] == 2 and one["counters"][0][1] < -6
    neutral = sorted(blind[f"middle:{c}"]["risk"] for c in champions[2:])
    assert one["risk"] > neutral[len(neutral) // 2]
    assert one["pool"] == 7.0  # noch keine Stichproben


def test_export_contains_blind(store):
    insert_games(store, random.Random(1), list(range(1, 15)), games=80)
    data = build_export(store)
    assert "middle:5" in data["blind"]


def test_pool_size_counts_champions_for_80_percent():
    shares = {1: {"middle": 1.0}, 2: {"middle": 0.9}, 3: {"middle": 0.5}, 4: {"top": 1.0}}
    masteries = [
        {"championId": 1, "championPoints": 300_000},
        {"championId": 2, "championPoints": 100_000},
        {"championId": 3, "championPoints": 100_000},
        {"championId": 4, "championPoints": 900_000},  # Top-Champion zählt für Mid nicht
    ]
    assert pool_size(masteries, "middle", shares) == 2  # 300k + 100k = 80 % von 500k
    assert pool_size(masteries[:1], "middle", shares) == 1
    assert pool_size([{"championId": 1, "championPoints": 1000}], "middle", shares) is None


class MasteryApi:
    def __init__(self):
        self.asked = []

    def masteries(self, puuid):
        self.asked.append(puuid)
        return [{"championId": 1, "championPoints": 200_000}, {"championId": 3, "championPoints": 60_000}]


def test_sample_pool_stores_only_the_number(store):
    store.save(parse_match(make_match("EUW1_9")))
    api = MasteryApi()
    match = make_match("EUW1_9")
    sample_pool(api, store, match, {1: {"top": 1.0}, 3: {"top": 1.0}}, random.Random(0))
    rows = store.con.execute("SELECT * FROM pool_samples").fetchall()
    assert len(api.asked) == 1
    if rows:  # nur, wenn der Zufall einen Top-Spieler gezogen hat
        role, platform, pool_80, _ = rows[0]
        assert (role, pool_80) == ("top", 2)
        assert "puuid" not in str(rows)


def test_snapshot_keeps_pool_samples(store, tmp_path):
    from leaguestats.store import Store

    store.save(parse_match(make_match("A")))
    store.save_pool_sample("middle", "EUW1", 6)
    store.snapshot(tmp_path / "snap")
    copy = Store(":memory:")
    try:
        copy.restore(tmp_path / "snap")
        assert copy.con.execute("SELECT role, pool_80 FROM pool_samples").fetchall() == [("middle", 6)]
    finally:
        copy.close()
