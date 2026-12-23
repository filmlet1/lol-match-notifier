"""네트워크 없이 도는 간단한 점검: python test_notifier.py"""
import os
import tempfile
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp()
os.environ.update(RIOT_API_KEY="test", DISCORD_WEBHOOK_URL="http://localhost/a",
                  LEADERBOARD_WEBHOOK_URL="http://localhost/b", RIOT_PLAYERS="친구#KR1",
                  STATE_PATH=os.path.join(TMP, "state.json"))
import lol_notifier as bot  # noqa: E402

bot.time.sleep = lambda s: None
ROLES = list(bot.POSITION_KO)


def make_match(mid, minutes=30, queue=710):
    people = [{"puuid": f"p{i}", "participantId": i + 1, "teamId": 100 if i < 5 else 200,
               "teamPosition": ROLES[i % 5], "win": i < 5, "kills": 2, "deaths": 1, "assists": 3,
               "championName": "Ahri", "championId": 103, "totalMinionsKilled": 150, "neutralMinionsKilled": 30,
               "totalDamageDealtToChampions": 3000 * (i % 5 + 1), "goldEarned": 12000, "visionScore": 30,
               "detectorWardsPlaced": 4,
               "challenges": {"dragonTakedowns": 2, "baronTakedowns": 1, "soloKills": 1}} for i in range(10)]
    end = datetime.now(bot.KST) - timedelta(hours=2)
    match = {"metadata": {"matchId": mid},
             "info": {"queueId": queue, "gameDuration": minutes * 60, "participants": people,
                      "gameEndTimestamp": int(end.timestamp() * 1000)}}
    stamps = [m * 60_000 + 20 * m for m in range(minutes)] + [minutes * 60_000 - 30_000]
    frames = [{"timestamp": t, "participantFrames": {
        str(i + 1): {"totalGold": 5000 + 100 * i, "xp": 6000 + 10 * i, "minionsKilled": 100 + i,
                     "jungleMinionsKilled": 5} for i in range(10)}} for t in stamps]
    return match, {"info": {"frames": frames}}


def test_metric_row():
    match, timeline = make_match("KR_1")
    r = bot.metric_row(match, timeline, "p6")  # 레드팀 정글, 상대는 p1
    assert (r["position"], r["gold_diff15"], r["xp_diff15"], r["cs_diff15"]) == ("JUNGLE", 500, 50, 5)
    assert (r["kill_part"], r["dmg_share"], r["cs_min"], r["objectives"]) == (0.5, 0.1333, 6.0, 3)
    assert "gold_diff15" not in bot.metric_row(*make_match("KR_2", minutes=14), "p6")  # 15분 전 종료
    assert "gold_diff15" not in bot.metric_row(match, None, "p6")


def test_collect_and_board():
    friends = {"p1": "친구#KR1", "p7": "둘째#KR1"}
    api = {f"KR_{i}": make_match(f"KR_{i}") for i in range(25)}
    for match, _ in api.values():
        bot.log_match(match, friends, {})
    bot.log_match(make_match("ARAM", queue=450)[0], friends, {})
    calls = []

    def fake_get(path, params=None, host=None):
        calls.append(path)
        mid = path.split("/")[5]
        return api[mid][1] if path.endswith("/timeline") else api[mid][0]

    bot.riot_get = fake_get
    state = bot.load_state()
    bot.collect_metrics(state, {})
    assert state["metrics_backlog"] == 5 and len(calls) == 40
    bot.collect_metrics(state, {})
    bot.collect_metrics(state, {})
    assert state["metrics_backlog"] == 0 and len(calls) == 50  # 칼바람 제외, 중복 조회 없음
    stats = bot.position_stats(friends)
    assert set(stats) == {"JUNGLE", "MIDDLE"} and stats["JUNGLE"][0][1] == 25

    a = bot.analyze(friends)
    assert a["matches"] == 26 and a["metric_matches"] == 25
    assert a["compare"][0][2] == [("이긴 판", 3.0), ("진 판", 3.0)]
    assert a["people"][0][:3] == ("친구", 26, 26) and bot.render_analysis(a)

    # 예전 형식 메시지(board/solo/flex)는 지우고 새로 올린 뒤, 그다음부터는 수정만 한다
    sent = []
    bot.lb_send = lambda method, msg_id=None, image=None, alt="": sent.append((method, msg_id)) or msg_id or "new"
    state["lb_messages"] = {"board": "1", "solo": "2", "flex": "3"}
    old = (datetime.now(bot.KST) - timedelta(days=3)).isoformat()
    state["tier_history"]["p1"] = [[old, 1500], [old, 1510, 900]]  # 옛 기록 두 형식
    state["rank"]["p1"] = {"RANKED_PREMADE_5x5": {"tier": "GOLD", "rank": "II", "lp": 10, "wins": 0, "losses": 0}}
    bot.update_leaderboard(friends, state)
    assert [s[0] for s in sent] == ["delete"] * 3 + ["post"] * 3
    assert state["tier_history"]["p1"][-1][3] == 1410
    sent.clear()
    assert bot.update_leaderboard(friends, state) == 0 and not sent
    bot.update_leaderboard(friends, state, True)
    assert [s[0] for s in sent] == ["patch"] * 3


def test_new_queue_is_baseline_first():
    entry = {"queueType": "RANKED_PREMADE_5x5", "tier": "GOLD", "rank": "II", "leaguePoints": 1}
    bot.riot_get = lambda *a, **k: [entry]
    posts = []
    bot.post_webhook = lambda payload, *a, **k: posts.append(payload["content"])
    state = {"rank": {"p1": {}}}
    assert bot.check_promotions({"p1": "친구#KR1"}, state) == 0 and not posts
    entry["rank"] = "I"
    assert bot.check_promotions({"p1": "친구#KR1"}, state) == 1 and "5인 랭크 승급" in posts[0]


if __name__ == "__main__":
    for name, func in list(globals().items()):
        if name.startswith("test_"):
            func()
            print("통과:", name)
