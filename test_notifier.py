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
    assert (r["vision_diff"], r["objectives_diff"]) == (0, 0)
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


def test_result_embed():
    match, _ = make_match("KR_1")
    match["info"]["participants"][1].update(kills=14, deaths=0, pentaKills=1)
    bot.riot_get = lambda *a, **k: None
    state = {"best_kills": {"p1": 12}, "streak": {"p1": 2}, "mastery": {}}
    embed = bot.build_result_embed(match, {"p1": "친구#KR1", "p2": "둘째#KR1"}, state, None, {})
    assert embed["title"] == "😆 5인 랭크 승리" and embed["fields"][0]["name"] == "친구 · Ahri"
    assert embed["fields"][0]["value"].split("\n")[0] == "`🏆 펜타킬` `🛡️ 노데스` `📈 최고 킬 경신 12→14` `🔥 3연승 중`"
    both = bot.build_result_embed(match, {"p1": "친구#KR1", "p7": "둘째#KR1"}, state, None, {})
    assert both["title"] == "5인 랭크 결과" and both["fields"][1]["name"].startswith("🥲 패배")


def test_weekly_titles():
    end = datetime.now(bot.KST)
    start = end - timedelta(days=7)
    when = (end - timedelta(days=1)).isoformat()
    with open(bot.METRICS_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = bot.csv.DictWriter(f, fieldnames=bot.METRIC_FIELDS)
        w.writeheader()
        for puuid, gold, vision in [("a", 300, -1), ("b", -50, -0.5)] * 3 + [("c", 9000, 9)]:  # c는 판 수 부족
            w.writerow({"match_id": "m", "puuid": puuid, "game_end_kst": when, "gold_diff15": gold, "vision_diff": vision})
    rows = [{"puuid": p, "riot_id": p + "#KR1", "champion": "아리", "win": w}
            for p, w in [("a", 1), ("a", 1), ("a", 0), ("b", 0), ("b", 0), ("b", 1), ("c", 1)]]
    lines = bot.weekly_titles(rows, start, end)
    assert lines == ["💰 15분 부자 **a** · 15분에 상대보다 +300골드", "⭐ 간판 픽 **a**의 아리 · 3판 2승"], lines


def test_ranked_report():
    match, timeline = make_match("KR_1", queue=420)

    def kill(minute, killer, victim, helpers=(), x=7000, y=7000):
        return {"type": "CHAMPION_KILL", "timestamp": minute * 60_000, "killerId": killer, "victimId": victim,
                "assistingParticipantIds": list(helpers), "position": {"x": x, "y": y}}

    # 참가자 3번(미드) 기준: 상대 미드 8번, 아군 정글 2번, 상대 정글 7번
    timeline["info"]["frames"][5]["events"] = [
        {"type": "LEVEL_UP", "participantId": 3, "level": 2, "timestamp": 90_000},
        {"type": "LEVEL_UP", "participantId": 8, "level": 2, "timestamp": 95_000},
        kill(3, 3, 8),                                  # 6렙 전 솔로킬
        {"type": "LEVEL_UP", "participantId": 3, "level": 6, "timestamp": 360_000},
        kill(7, 3, 8, [2]),                             # 정글과 함께 잡은 킬
        kill(9, 3, 10, x=13_500, y=2000),               # 바텀 로밍 킬
        kill(10, 8, 3, [7]),                            # 갱킹 사망
        kill(20, 1, 6), kill(20.1, 3, 7), kill(20.2, 9, 3)]  # 한타
    for frame in timeline["info"]["frames"]:
        for f in frame["participantFrames"].values():
            f["level"] = 9
    match["info"]["teams"] = [{"teamId": 100, "objectives": {"dragon": {"kills": 3}}}]
    v = bot.report_game(match, timeline, "p2")["values"]
    assert v["전체 솔로킬"] == (1, 0) and v["6렙 전 솔로킬"] == (1, 0) and v["6~10렙 솔로킬"] == (0, 0)
    assert v["6~10렙 갱킹 킬"][0] == 1 and v["15분 전 갱킹 사망"][0] == 1
    assert v["15분 전 로밍 킬"] == (1, 0) and v["15분 전 로밍 사망"][0] == 0
    assert v["선 2렙"] == (1, 0) and v["선 3렙"] == (None, None)
    assert v["한타 참여율"] == (1, 0) and v["한타 사망률"] == (1, None)
    assert v["팀 용 처치"] == (3, None) and v["적 정글 몬스터"] == (None, None)
    assert bot.report_game(match, timeline, "p1")["values"]["15분 전 로밍 킬"] == (None, None)  # 정글은 로밍 제외
    assert bot.report_game(match, None, "p2")["gaps"] == {}
    assert bot.in_lane("TOP", 1500, 9000) and bot.in_lane("TOP", 6000, 13_500) and not bot.in_lane("TOP", 7000, 7000)
    assert bot.in_lane("UTILITY", 13_000, 6000) and not bot.in_lane("BOTTOM", 1500, 9000)

    # 다른 라인(p2는 최근 판 3개가 탑)과 다시하기는 빼고 주 라인 20판을 채운다
    calls = []

    def fake_get(path, params=None, **k):
        calls.append(path)
        if path.endswith("/ids"):
            start = {420: 0, 440: 100, 710: 200}[params["queue"]]  # 5인 랭크가 가장 최근
            return [f"KR_{start + i}" for i in range(10)]
        if path.endswith("/timeline"):
            return timeline
        mid = path.rsplit("_", 1)[1]
        out = make_match("KR_0", minutes=3 if mid == "209" else 30)[0]
        if mid in ("208", "207", "206"):
            for p in out["info"]["participants"]:
                p["teamPosition"] = {"MIDDLE": "TOP", "TOP": "MIDDLE"}.get(p["teamPosition"], p["teamPosition"])
        return out

    bot.riot_get = fake_get
    bot.get_icon = lambda key, ver, size: bot.Image.new("RGB", (size, size))
    games = bot.ranked_games("p2", {})
    assert len(games) == 20 and {g["position"] for g in games} == {"MIDDLE"}
    assert sum(c.endswith("/timeline") for c in calls) == 20 and len(calls) == 3 + 24 + 20
    posts = []
    bot.post_webhook = lambda payload, image_bytes=None, **k: posts.append(image_bytes)
    calls.clear()
    bot.send_reports({"p2": "친구#KR1", "p7": "둘째#KR1"}, {"rank": {}}, {}, None)
    assert len(posts) == 4 and all(posts) and len(calls) == 2 * 3 + 24 + 20  # 같은 판은 한 번만 조회


def test_new_metric_fields_refill():
    with open(bot.METRICS_PATH, "w", encoding="utf-8-sig") as f:
        f.write("match_id,puuid\nKR_0,p1\n")
    bot.riot_get = lambda path, **k: None
    state = {}
    bot.collect_metrics(state, {})
    assert os.path.exists(bot.METRICS_PATH + ".old") and state["metrics_backlog"] > 0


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
