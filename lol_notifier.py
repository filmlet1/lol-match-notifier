"""
친구들 롤 게임 시작·결과를 디스코드 웹후크로 알려 주는 스크립트.
- 게임 시작 알림: 친구 여러 명이 같은 판이면 메시지 1개만 전송
- 게임 결과 알림: 같은 판이면 한 메시지로 묶어서 전송
- 알림은 중립 또는 축하 위주 (Riot 정책: 망신 주기·순위 매기기 금지)
- GitHub Actions에서 주기적으로 실행되며, 상태는 state/state.json 에 저장

필요한 환경변수
  RIOT_API_KEY         Riot 개인용 API 키
  DISCORD_WEBHOOK_URL  디스코드 웹후크 URL
  RIOT_PLAYERS         "닉네임#태그=디스코드ID,닉네임#태그=디스코드ID,..."
                       (=디스코드ID 는 생략 가능. 생략하면 멘션 대신 닉네임 표시)
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.parse import quote

import requests
from PIL import Image, ImageDraw, ImageFont

API_KEY = os.environ["RIOT_API_KEY"].strip()
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"].strip()
STATE_PATH = os.environ.get("STATE_PATH", "state/state.json")

ASIA_HOST = "https://asia.api.riotgames.com"  # Account-V1, Match-V5
KR_HOST = "https://kr.api.riotgames.com"      # Spectator-V5, League-V4
BOT_NAME = "전적 알림"
KST = timezone(timedelta(hours=9))

MATCHES_PER_CHECK = 10   # 실행마다 플레이어별로 확인할 최근 경기 수
SEEN_KEEP = 30           # 플레이어별로 기억해 둘 경기 ID 수
ANNOUNCED_KEEP = 50      # 시작 알림을 보낸 게임 ID를 기억해 둘 개수
LIVE_STYLE = "text"      # 게임 시작 알림 모양: "text"(2칸 글자) 또는 "image"(5vs5 그림)
NAME_MAX = 8             # text 모양에서 닉네임 최대 글자 수 (넘으면 … 처리, 줄바꿈 방지)
STREAK_ALERT = 3         # 몇 연승부터 알릴지
BEST_KILLS_MIN = 10      # 최고 킬 경신 알림의 최소 킬 수
MASTERY_STEP = 5         # 숙련도 레벨이 5, 10, 15 ... 를 넘을 때 축하
DAY_START_HOUR = 6       # 하루의 기준 시각 (KST). 새벽 게임까지 '어제'로 묶기 위함
LEADERBOARD_WEBHOOK_URL = os.environ.get("LEADERBOARD_WEBHOOK_URL", "").strip()
HISTORY_DAYS = 60              # 그래프에 보여 줄 기간 (일). 리더보드는 매일 DAY_START_HOUR에 갱신
DATA_PATH = os.path.join(os.path.dirname(os.environ.get("STATE_PATH", "state/state.json")) or ".",
                         "matches.csv")  # 포트폴리오용 경기 데이터 누적 파일

QUEUE_NAMES = {
    420: "개인/2인 랭크",
    440: "자유 랭크",
    400: "일반(드래프트)",
    430: "일반(블라인드)",
    490: "빠른 대전",
    450: "칼바람 나락",
    2400: "증강 칼바람",
    1700: "아레나",
    1900: "URF",
    900: "우르프",
    0: "사용자 설정 게임",
}
NO_STREAK_QUEUES = {0, 1700}  # 연승 계산에서 뺄 큐 (사용자 설정, 아레나)
RANKED_QUEUE_TYPE = {420: "RANKED_SOLO_5x5", 440: "RANKED_FLEX_SR"}  # 평균 티어 계산용

TIERS = ["IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD", "DIAMOND"]
TIER_LETTER = {"IRON": "I", "BRONZE": "B", "SILVER": "S", "GOLD": "G",
               "PLATINUM": "P", "EMERALD": "E", "DIAMOND": "D"}
DIVISION = {"IV": 0, "III": 1, "II": 2, "I": 3}
APEX_TIERS = {"MASTER", "GRANDMASTER", "CHALLENGER"}


def parse_players(raw):
    players, discord_ids = [], {}
    # 쉼표, 줄바꿈, 전각 쉼표로 구분해도 되고, 전각 ＃도 # 로 인식
    raw = raw.replace("＃", "#").replace("，", ",").replace("\n", ",").replace(";", ",")
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        rid, _, did = item.partition("=")
        rid, did = rid.strip(), did.strip()
        players.append(rid)
        if did.isdigit():
            discord_ids[rid] = did
    return players, discord_ids


PLAYERS, DISCORD_IDS = parse_players(os.environ["RIOT_PLAYERS"])

session = requests.Session()
session.headers["X-Riot-Token"] = API_KEY


# ---------------------------------------------------------------- 상태 저장
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    for key in ("puuids", "seen", "streak", "best_kills", "rank", "mastery", "tier_history"):
        state.setdefault(key, {})
    state.setdefault("announced", [])
    return state


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- 디스코드
def post_webhook(payload, image_bytes=None, filename="image.png"):
    for _ in range(5):
        if image_bytes is None:
            r = requests.post(WEBHOOK_URL, json=payload, timeout=15)
        else:
            r = requests.post(
                WEBHOOK_URL,
                data={"payload_json": json.dumps(payload, ensure_ascii=False)},
                files={"files[0]": (filename, image_bytes, "image/png")},
                timeout=30,
            )
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 1)) + 0.5)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("디스코드 웹후크 전송 실패 (429 반복)")


def alert_key_problem(status):
    post_webhook({
        "username": BOT_NAME,
        "content": f"🔑 Riot API 키 문제로 전적을 불러오지 못했어요 (HTTP {status}). "
                   "https://developer.riotgames.com 에서 키 상태를 확인해 주세요.",
    })


# ---------------------------------------------------------------- Riot API
def riot_get(path, params=None, host=ASIA_HOST):
    """성공하면 JSON, 404면 None. 키 문제(401/403)면 알림 후 종료."""
    for attempt in range(5):
        r = session.get(host + path, params=params, timeout=15)
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        if r.status_code == 429:
            time.sleep(int(r.headers.get("Retry-After", 10)) + 1)
            continue
        if r.status_code in (401, 403):
            alert_key_problem(r.status_code)
            sys.exit(1)
        if r.status_code >= 500:
            time.sleep(2 * (attempt + 1))
            continue
        r.raise_for_status()
    raise RuntimeError(f"Riot API 요청 반복 실패: {path}")


def load_champions():
    """Data Dragon에서 한국어 챔피언 이름을 가져온다.
    반환: (버전, 영문ID 소문자 -> (ID, 이름), 숫자키 -> (ID, 이름))"""
    try:
        ver = requests.get(
            "https://ddragon.leagueoflegends.com/api/versions.json", timeout=10
        ).json()[0]
        data = requests.get(
            f"https://ddragon.leagueoflegends.com/cdn/{ver}/data/ko_KR/champion.json",
            timeout=10,
        ).json()["data"]
        by_name = {key.lower(): (key, info["name"]) for key, info in data.items()}
        by_id = {int(info["key"]): (key, info["name"]) for key, info in data.items()}
        return ver, by_name, by_id
    except Exception:
        return None, {}, {}


# ---------------------------------------------------------------- 티어
def rank_score(puuid, queue_type):
    """티어를 숫자로 (아이언4 0점 ~ 다이아1 2799점, 마스터 이상 2800+LP)."""
    entries = riot_get(f"/lol/league/v4/entries/by-puuid/{puuid}", host=KR_HOST) or []
    for e in entries:
        if e.get("queueType") != queue_type:
            continue
        tier, lp = e.get("tier"), min(e.get("leaguePoints", 0), 100)
        if tier in APEX_TIERS:
            return 2800 + e.get("leaguePoints", 0)
        if tier in TIERS:
            return TIERS.index(tier) * 400 + DIVISION.get(e.get("rank"), 0) * 100 + lp
    return None


def score_to_tier(score):
    if score >= 2800:
        return "마스터+"
    tier = TIERS[int(score // 400)]
    division = 4 - int((score % 400) // 100)
    return f"{TIER_LETTER[tier]}{division}"


def average_tier(participants, queue_id):
    queue_type = RANKED_QUEUE_TYPE.get(queue_id)
    if not queue_type:
        return None
    scores = []
    for p in participants:
        if p.get("puuid"):
            s = rank_score(p["puuid"], queue_type)
            if s is not None:
                scores.append(s)
    if not scores:
        return None
    return score_to_tier(sum(scores) / len(scores))


# ---------------------------------------------------------------- 게임 시작 이미지
# 배경은 투명. 글자는 모두 밝은 카드 안에 있어서 라이트·다크 모드 어디서든 잘 보임
BG = (0, 0, 0, 0)
ROW, FRIEND_BG = (242, 243, 245, 255), (226, 230, 255, 255)
ACCENT, TEXT, SUB = (88, 101, 242, 255), (32, 34, 37, 255), (96, 100, 108, 255)
BLUE, RED, MID = (45, 125, 230, 255), (225, 70, 70, 255), (138, 143, 152, 255)
FONT_FILES = [
    os.path.expanduser("~/fonts-cache/NotoSansCJK-{w}.ttc"),  # GitHub Actions 캐시
    "/usr/share/fonts/opentype/noto/NotoSansCJK-{w}.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-{w}.ttc",
]
_font_cache, _icon_cache = {}, {}


def get_font(size, bold=False):
    """Noto Sans CJK 파일 안에서 한국어(KR) 글꼴을 찾아 쓴다."""
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    weight = "Bold" if bold else "Regular"
    for pattern in FONT_FILES:
        path = pattern.format(w=weight)
        if not os.path.exists(path):
            continue
        for idx in range(10):
            try:
                f = ImageFont.truetype(path, size, index=idx)
            except OSError:
                break
            if "KR" in f.getname()[0]:
                _font_cache[key] = f
                return f
    f = ImageFont.load_default(size)  # 한글 글꼴이 없을 때 (한글은 깨짐)
    _font_cache[key] = f
    return f


def get_icon(champ_key, ver, size):
    if champ_key in _icon_cache:
        return _icon_cache[champ_key]
    icon = None
    if champ_key and ver:
        try:
            r = requests.get(
                f"https://ddragon.leagueoflegends.com/cdn/{ver}/img/champion/{champ_key}.png",
                timeout=10,
            )
            r.raise_for_status()
            icon = Image.open(BytesIO(r.content)).convert("RGB").resize((size, size), Image.LANCZOS)
        except Exception:
            icon = None
    if icon is None:
        icon = Image.new("RGB", (size, size), (70, 72, 78))
    _icon_cache[champ_key] = icon
    return icon


def fit_text(draw, text, font, max_width):
    if draw.textlength(text, font=font) <= max_width:
        return text
    while text and draw.textlength(text + "…", font=font) > max_width:
        text = text[:-1]
    return text + "…"


def render_live_image(teams, friends, champs_by_id, ver, title, subtitle):
    blue, red = teams[100], teams[200]
    rows = max(len(blue), len(red))
    W, P, HEAD, LABEL, RH, GAP, VSW, ICON = 920, 4, 74, 36, 72, 8, 70, 56
    H = P + HEAD + LABEL + rows * (RH + GAP) - GAP + P
    colw = (W - 2 * P - VSW) // 2

    img = Image.new("RGBA", (W, H), BG)
    d = ImageDraw.Draw(img)
    f_title, f_sub = get_font(28, True), get_font(18)
    f_label, f_name, f_champ, f_vs = get_font(18, True), get_font(20, True), get_font(16), get_font(18, True)

    mask = Image.new("L", (ICON, ICON), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, ICON - 1, ICON - 1), radius=10, fill=255)

    d.rounded_rectangle((P, P, W - P, P + HEAD - 12), radius=12, fill=ROW)
    mid_y = P + (HEAD - 12) // 2
    d.text((P + 18, mid_y), title, font=f_title, fill=TEXT, anchor="lm")
    if subtitle:
        d.text((W - P - 18, mid_y), subtitle, font=f_sub, fill=SUB, anchor="rm")
    y = P + HEAD
    d.text((P + 4, y), "블루팀", font=f_label, fill=BLUE)
    d.text((W - P - 4, y), "레드팀", font=f_label, fill=RED, anchor="ra")
    y += LABEL

    def draw_player(p, x, y, side):
        is_friend = p.get("puuid") in friends
        d.rounded_rectangle(
            (x, y, x + colw, y + RH), radius=12,
            fill=FRIEND_BG if is_friend else ROW,
            outline=ACCENT if is_friend else None, width=2,
        )
        key, champ_ko = champs_by_id.get(p.get("championId"), (None, "?"))
        icon = get_icon(key, ver, ICON)
        iy = y + (RH - ICON) // 2
        text_w = colw - ICON - 36
        name = fit_text(d, p.get("riotId") or "?", f_name, text_w)
        if side == "left":
            img.paste(icon, (x + 8, iy), mask)
            tx = x + 8 + ICON + 14
            d.text((tx, y + 10), name, font=f_name, fill=TEXT)
            d.text((tx, y + 40), champ_ko, font=f_champ, fill=SUB)
        else:
            img.paste(icon, (x + colw - 8 - ICON, iy), mask)
            tx = x + colw - 8 - ICON - 14
            d.text((tx, y + 10), name, font=f_name, fill=TEXT, anchor="ra")
            d.text((tx, y + 40), champ_ko, font=f_champ, fill=SUB, anchor="ra")

    for i in range(rows):
        if i < len(blue):
            draw_player(blue[i], P, y, "left")
        if i < len(red):
            draw_player(red[i], P + colw + VSW, y, "right")
        d.text((W // 2, y + RH // 2), "VS", font=f_vs, fill=MID, anchor="mm")
        y += RH + GAP

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- 게임 시작 알림
def display_name(rid):
    return rid.split("#")[0]


def check_live_games(friends, state, champs_by_id, champ_ver=None):
    """친구들이 지금 하고 있는 게임을 찾아, 게임마다 한 번만 시작 알림을 보낸다."""
    announced = set(state["announced"])
    games = {}  # gameId -> 게임 정보

    for puuid in friends:
        game = riot_get(f"/lol/spectator/v5/active-games/by-summoner/{puuid}", host=KR_HOST)
        if not game:
            continue
        gid = str(game["gameId"])
        if gid in announced:
            continue
        games[gid] = game  # 친구 여러 명이 같은 판이면 같은 gameId라 하나로 합쳐짐

    sent = 0
    for gid, game in games.items():
        queue_id = game.get("gameQueueConfigId", 0)
        queue = QUEUE_NAMES.get(queue_id, "기타 모드")
        participants = game.get("participants", [])
        in_game = [p for p in participants if p.get("puuid") in friends]

        # 멘션 문구
        mention_ids, names = [], []
        for p in in_game:
            rid = friends[p["puuid"]]
            if rid in DISCORD_IDS:
                mention_ids.append(DISCORD_IDS[rid])
                names.append(f"<@{DISCORD_IDS[rid]}>")
            else:
                names.append(f"**{display_name(rid)}**")
        content = f"{' '.join(names)} 님 {queue} 게임 시작!"

        teams = {}
        for p in participants:
            teams.setdefault(p.get("teamId"), []).append(p)

        info_parts = []
        avg = average_tier(participants, queue_id)
        if avg:
            info_parts.append(f"평균 티어 {avg}")
        length = game.get("gameLength", 0)
        if length and length > 60:
            info_parts.append(f"시작한 지 약 {length // 60}분")

        payload = {
            "username": BOT_NAME,
            "content": content,
            "allowed_mentions": {"users": mention_ids},
        }

        if set(teams) == {100, 200} and LIVE_STYLE == "text":
            # 블루팀/레드팀 2칸. 줄을 짧게 유지해서 위아래가 맞도록 함
            def short_line(p):
                champ = champs_by_id.get(p.get("championId"), (None, "?"))[1]
                name = (p.get("riotId") or "?").split("#")[0]
                if len(name) > NAME_MAX:
                    name = name[:NAME_MAX] + "…"
                text = f"{champ} · {name}"
                return f"**{text}**" if p.get("puuid") in friends else text

            embed = {
                "title": f"🎮 {queue}",
                "color": 0x5865F2,
                "fields": [
                    {"name": "🔵 블루팀", "value": "\n".join(short_line(p) for p in teams[100]), "inline": True},
                    {"name": "🔴 레드팀", "value": "\n".join(short_line(p) for p in teams[200]), "inline": True},
                ],
            }
            if info_parts:
                embed["description"] = " · ".join(info_parts)
            payload["embeds"] = [embed]
            post_webhook(payload)
        elif set(teams) == {100, 200}:
            # 5 vs 5 이미지를 그려서 첨부
            image = render_live_image(teams, friends, champs_by_id, champ_ver,
                                      queue, " · ".join(info_parts))
            post_webhook(payload, image_bytes=image, filename="live.png")
        else:
            # 아레나처럼 팀이 여러 개인 모드는 친구들만 글자로 표시
            lines = []
            for p in in_game:
                champ = champs_by_id.get(p.get("championId"), (None, "?"))[1]
                lines.append(f"**{champ} · {p.get('riotId') or '?'}**")
            embed = {"title": f"🎮 {queue}", "color": 0x5865F2,
                     "fields": [{"name": "참가 중", "value": "\n".join(lines)}]}
            if info_parts:
                embed["description"] = " · ".join(info_parts)
            payload["embeds"] = [embed]
            post_webhook(payload)
        state["announced"].insert(0, gid)
        sent += 1
        time.sleep(1)

    state["announced"] = state["announced"][:ANNOUNCED_KEEP]
    return sent


# ---------------------------------------------------------------- 공통 도우미
def mention(rid):
    """(멘션 문구, 디스코드 ID 또는 None)"""
    did = DISCORD_IDS.get(rid)
    return (f"<@{did}>", did) if did else (f"**{display_name(rid)}**", None)


def summary_window(now=None):
    """하루 기준 시각(DAY_START_HOUR)으로 자른 '오늘의 시작' 시각."""
    now = now or datetime.now(KST)
    start = now.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    return start


# ---------------------------------------------------------------- 숙련도
def check_mastery(puuid, champion_id, champ_ko, state):
    """챔피언 숙련도가 5, 10, 15 ... 단계를 넘었으면 축하 문구를 돌려준다."""
    if champion_id is None:
        return None
    data = riot_get(
        f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}/by-champion/{champion_id}",
        host=KR_HOST,
    )
    if not data:
        return None
    level = data.get("championLevel", 0)
    store = state["mastery"].setdefault(puuid, {})
    prev = store.get(str(champion_id))
    store[str(champion_id)] = level
    if prev is not None and level // MASTERY_STEP > prev // MASTERY_STEP:
        return f"✨ {champ_ko} 숙련도 {level // MASTERY_STEP * MASTERY_STEP} 달성"
    return None


# ---------------------------------------------------------------- 승급 알림
TIER_KO = {"IRON": "아이언", "BRONZE": "브론즈", "SILVER": "실버", "GOLD": "골드",
           "PLATINUM": "플래티넘", "EMERALD": "에메랄드", "DIAMOND": "다이아몬드",
           "MASTER": "마스터", "GRANDMASTER": "그랜드마스터", "CHALLENGER": "챌린저"}
TIER_ORDER = TIERS + ["MASTER", "GRANDMASTER", "CHALLENGER"]
DIV_NUM = {"IV": 4, "III": 3, "II": 2, "I": 1}
QUEUE_TYPE_KO = {"RANKED_SOLO_5x5": "개인/2인 랭크", "RANKED_FLEX_SR": "자유 랭크"}


def tier_value(tier, rank):
    if tier not in TIER_ORDER:
        return -1
    i = TIER_ORDER.index(tier)
    if tier in APEX_TIERS:
        return len(TIERS) * 4 + (i - len(TIERS))
    return i * 4 + DIVISION.get(rank, 0)


def tier_text(tier, rank):
    name = TIER_KO.get(tier, tier)
    return name if tier in APEX_TIERS else f"{name} {DIV_NUM.get(rank, '')}"


def check_promotions(friends, state):
    """티어가 오르거나 배치를 마치면 축하 메시지. 강등은 알리지 않음."""
    sent = 0
    for puuid, rid in friends.items():
        entries = riot_get(f"/lol/league/v4/entries/by-puuid/{puuid}", host=KR_HOST)
        if entries is None:
            continue
        now = {e["queueType"]: {"tier": e.get("tier"), "rank": e.get("rank"),
                                "lp": e.get("leaguePoints", 0),
                                "wins": e.get("wins", 0), "losses": e.get("losses", 0)}
               for e in entries if e.get("queueType") in QUEUE_TYPE_KO}
        first_check = puuid not in state["rank"]
        prev_all = state["rank"].get(puuid, {})
        state["rank"][puuid] = now
        if first_check:
            continue  # 처음 확인할 때는 기준만 저장

        for qtype, cur in now.items():
            prev = prev_all.get(qtype)
            text, did = mention(rid)
            queue = QUEUE_TYPE_KO[qtype]
            if prev is None:
                msg = f"🎉 {text} 님 {queue} 배치 완료! **{tier_text(cur['tier'], cur['rank'])}**"
            elif tier_value(cur["tier"], cur["rank"]) > tier_value(prev["tier"], prev["rank"]):
                msg = (f"🎉 {text} 님 {queue} 승급! "
                       f"{tier_text(prev['tier'], prev['rank'])} → **{tier_text(cur['tier'], cur['rank'])}**")
            else:
                continue
            post_webhook({"username": BOT_NAME, "content": msg,
                          "allowed_mentions": {"users": [did] if did else []}})
            sent += 1
            time.sleep(1)
    return sent


# ---------------------------------------------------------------- 경기 데이터 저장 (포트폴리오용)
CSV_FIELDS = ["match_id", "game_end_kst", "queue_id", "queue_name", "duration_s",
              "riot_id", "puuid", "champion_id", "champion", "team_id", "position", "win",
              "kills", "deaths", "assists", "cs", "damage", "gold", "vision_score",
              "penta", "quadra", "friends_in_match"]


def log_match(match, friends, champs_by_name):
    info = match["info"]
    end_ts = info.get("gameEndTimestamp") or info.get("gameCreation", 0)
    end_kst = datetime.fromtimestamp(end_ts / 1000, KST).isoformat(timespec="seconds")
    in_match = [p for p in info["participants"] if p["puuid"] in friends]
    rows = []
    for p in in_match:
        champ_ko = champs_by_name.get(p["championName"].lower(), (None, p["championName"]))[1]
        rows.append({
            "match_id": match["metadata"]["matchId"],
            "game_end_kst": end_kst,
            "queue_id": info.get("queueId"),
            "queue_name": QUEUE_NAMES.get(info.get("queueId"), "기타 모드"),
            "duration_s": info.get("gameDuration", 0),
            "riot_id": friends[p["puuid"]],
            "puuid": p["puuid"],
            "champion_id": p.get("championId"),
            "champion": champ_ko,
            "team_id": p.get("teamId"),
            "position": p.get("teamPosition", ""),
            "win": int(bool(p.get("win"))),
            "kills": p["kills"], "deaths": p["deaths"], "assists": p["assists"],
            "cs": p.get("totalMinionsKilled", 0) + p.get("neutralMinionsKilled", 0),
            "damage": p.get("totalDamageDealtToChampions", 0),
            "gold": p.get("goldEarned", 0),
            "vision_score": p.get("visionScore", 0),
            "penta": p.get("pentaKills", 0),
            "quadra": p.get("quadraKills", 0),
            "friends_in_match": len(in_match),
        })
    os.makedirs(os.path.dirname(DATA_PATH) or ".", exist_ok=True)
    new_file = not os.path.exists(DATA_PATH)
    with open(DATA_PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if new_file:
            w.writeheader()
        w.writerows(rows)


def read_rows(start, end):
    if not os.path.exists(DATA_PATH):
        return []
    out = []
    with open(DATA_PATH, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            t = datetime.fromisoformat(r["game_end_kst"])
            if start <= t < end and r["queue_id"] != "0":
                for k in ("win", "kills", "deaths", "assists", "cs", "damage",
                          "penta", "quadra", "friends_in_match", "duration_s"):
                    r[k] = int(r[k])
                out.append(r)
    return out


# ---------------------------------------------------------------- 하루·주간 요약
def kda_of(r):
    return (r["kills"] + r["assists"]) / max(r["deaths"], 1)


def highlight_lines(rows):
    lines = []
    top_dmg = max(rows, key=lambda r: r["damage"])
    lines.append(f"💥 최다 딜: **{display_name(top_dmg['riot_id'])}** "
                 f"{top_dmg['champion']} {top_dmg['damage']:,}")
    top_kda = max(rows, key=kda_of)
    lines.append(f"🎯 최고 KDA: **{display_name(top_kda['riot_id'])}** {top_kda['champion']} "
                 f"{top_kda['kills']}/{top_kda['deaths']}/{top_kda['assists']}")
    for r in rows:
        if r["penta"]:
            lines.append(f"🏆 펜타킬: **{display_name(r['riot_id'])}** {r['champion']}")
        elif r["quadra"]:
            lines.append(f"⚡ 쿼드라킬: **{display_name(r['riot_id'])}** {r['champion']}")
    return lines


def team_results(rows):
    """친구 2명 이상이 함께한 판의 (승, 패)."""
    by_match = {}
    for r in rows:
        if r["friends_in_match"] >= 2 and r["queue_id"] != "1700":
            by_match.setdefault(r["match_id"], r["win"])
    wins = sum(by_match.values())
    return wins, len(by_match) - wins


def send_daily_summary(state, now=None):
    today_start = summary_window(now)
    key = today_start.date().isoformat()
    if state.get("last_daily") == key:
        return 0
    state["last_daily"] = key
    rows = read_rows(today_start - timedelta(days=1), today_start)
    if not rows:
        return 0

    matches = len({r["match_id"] for r in rows})
    w, l = team_results(rows)
    lines = [f"🎮 총 **{matches}판**"]
    if w + l:
        lines.append(f"🤝 함께한 판 {w + l}판 · **{w}승 {l}패**")
    lines += highlight_lines(rows)
    post_webhook({"username": BOT_NAME, "embeds": [{
        "title": "🌅 어제의 롤 요약",
        "description": "\n".join(lines),
        "color": 0xF1C40F,
    }]})
    return 1


def send_weekly_report(state, now=None):
    today_start = summary_window(now)
    monday = today_start - timedelta(days=today_start.weekday())
    key = monday.date().isoformat()
    if state.get("last_weekly") == key:
        return 0
    state["last_weekly"] = key
    rows = read_rows(monday - timedelta(days=7), monday)
    if not rows:
        return 0

    # 플레이어별 요약 (판 수 순서로 나열, 순위 매기기 없음)
    players = {}
    for r in rows:
        players.setdefault(r["riot_id"], []).append(r)
    player_lines = []
    for rid, rs in sorted(players.items(), key=lambda x: -len(x[1])):
        champs = {}
        for r in rs:
            champs[r["champion"]] = champs.get(r["champion"], 0) + 1
        most = max(champs, key=champs.get)
        player_lines.append(f"**{display_name(rid)}** · {len(rs)}판 {sum(r['win'] for r in rs)}승 · 모스트 {most}")

    # MVP: 가장 많이 이긴 사람 (동률이면 평균 KDA)
    def mvp_key(item):
        rs = item[1]
        return (sum(r["win"] for r in rs), sum(kda_of(r) for r in rs) / len(rs))
    mvp_rid, mvp_rows = max(players.items(), key=mvp_key)

    # 베스트 듀오: 함께 가장 많이 이긴 두 사람 (2판 이상)
    by_match = {}
    for r in rows:
        by_match.setdefault(r["match_id"], []).append(r)
    duos = {}
    for rs in by_match.values():
        names = sorted({r["riot_id"] for r in rs})
        win = rs[0]["win"]
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                g, wcount = duos.get((names[i], names[j]), (0, 0))
                duos[(names[i], names[j])] = (g + 1, wcount + win)
    duos = {k: v for k, v in duos.items() if v[0] >= 2 and v[1] > 0}

    lines = [f"🎮 이번 주 총 **{len(by_match)}판**", ""]
    lines += player_lines
    lines += ["", f"👑 이번 주 MVP: **{display_name(mvp_rid)}** "
                  f"({sum(r['win'] for r in mvp_rows)}승)"]
    if duos:
        (a, b), (g, wcount) = max(duos.items(), key=lambda x: (x[1][1], x[1][0]))
        lines.append(f"🤝 베스트 듀오: **{display_name(a)} + {display_name(b)}** ({g}판 {wcount}승)")
    lines += highlight_lines(rows)

    post_webhook({"username": BOT_NAME, "embeds": [{
        "title": "📅 주간 롤 리포트",
        "description": "\n".join(lines),
        "color": 0x9B59B6,
    }]})
    return 1


# ---------------------------------------------------------------- 티어 리더보드 + 변화 그래프
def entry_score(e):
    """공식 티어를 그래프용 숫자로 (아이언4 0 ~ 다이아1 2799, 마스터 이상 2800+LP)."""
    if not e:
        return None
    if e["tier"] in APEX_TIERS:
        return 2800 + e.get("lp", 0)
    if e["tier"] not in TIERS:
        return None
    return TIERS.index(e["tier"]) * 400 + DIVISION.get(e["rank"], 0) * 100 + min(e.get("lp", 0), 100)


LB_QUEUES = ["RANKED_SOLO_5x5", "RANKED_FLEX_SR"]
LB_ICON = {"RANKED_SOLO_5x5": "🗡️", "RANKED_FLEX_SR": "👥"}
LINE_COLORS = ["#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd",
               "#8c564b", "#e377c2", "#17becf", "#bcbd22", "#7f7f7f"]


def hist_value(point, qi):
    """기록 한 점에서 큐별 점수. 예전 형식([시각, 솔랭])도 읽음."""
    return point[1 + qi] if len(point) > 1 + qi else None


def score_label(t, step):
    if t >= 2800:
        return "마스터" if t == 2800 else f"M+{t - 2800}"
    tier = TIERS[t // 400]
    if step >= 400:
        return TIER_KO[tier]
    return f"{TIER_LETTER[tier]}{4 - (t % 400) // 100}"


def setup_korean_font(plt):
    from matplotlib import font_manager
    for path in [p.format(w="Regular") for p in FONT_FILES]:
        if os.path.exists(path):
            font_manager.fontManager.addfont(path)
            plt.rcParams["font.family"] = "Noto Sans CJK KR"
            return


def render_queue_chart(friends, state, qi):
    """큐 하나의 티어 변화 그래프 (디스코드에서 크게 보이도록 가로로 넓고 글자 크게)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    setup_korean_font(plt)

    fig, ax = plt.subplots(figsize=(12, 6.2), dpi=100)
    cutoff = datetime.now(KST) - timedelta(days=HISTORY_DAYS)
    scores, all_x = [], []
    for idx, (puuid, rid) in enumerate(friends.items()):
        pts = [(datetime.fromisoformat(p[0]), hist_value(p, qi))
               for p in state["tier_history"].get(puuid, [])
               if datetime.fromisoformat(p[0]) >= cutoff]
        pts = [(x, y) for x, y in pts if y is not None]
        if not pts:
            continue
        xs, ys = zip(*pts)
        scores += ys
        all_x += xs
        ax.plot(xs, ys, marker="o", markersize=7, linewidth=3, label=display_name(rid),
                color=LINE_COLORS[idx % len(LINE_COLORS)])  # 같은 사람은 두 그래프에서 같은 색

    ax.set_title(f"{QUEUE_TYPE_KO[LB_QUEUES[qi]]} 티어 변화",
                 loc="left", fontsize=22, pad=14)
    if scores:
        lo = max(0, (min(scores) // 100) * 100 - 100)
        hi = (max(scores) // 100) * 100 + 200
        step = 100 if hi - lo <= 800 else 400
        ticks = list(range(int(lo // step * step), int(hi) + 1, step))
        ax.set_yticks(ticks)
        ax.set_yticklabels([score_label(t, step) for t in ticks], fontsize=15)
        ax.set_ylim(lo, hi)
        for t in range(0, int(hi) + 1, 400):  # 티어 경계선 (마스터 시작 포함)
            if lo <= t <= hi:
                ax.axhline(t, color="#888888", linewidth=1.2, alpha=0.6)
        if max(all_x) - min(all_x) < timedelta(days=2):  # 기록이 하루치뿐일 때 날짜축 정리
            mid = min(all_x)
            ax.set_xlim(mid - timedelta(days=3), mid + timedelta(days=3))
        ax.legend(loc="upper left", bbox_to_anchor=(1.01, 1), frameon=False, fontsize=15)
    else:
        ax.text(0.5, 0.5, "아직 기록된 티어가 없어요", ha="center", va="center",
                transform=ax.transAxes, fontsize=18)
        ax.set_yticks([])
    ax.tick_params(axis="x", labelsize=14)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d", tz=KST))
    ax.grid(axis="y", alpha=0.25)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    buf = BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


def leaderboard_lines(friends, state, qtype):
    rows = []
    for puuid, rid in friends.items():
        e = state["rank"].get(puuid, {}).get(qtype)
        rows.append((entry_score(e), rid, e))
    rows.sort(key=lambda r: (r[0] is None, -(r[0] or 0)))
    lines = []
    for i, (score, rid, e) in enumerate(rows, 1):
        if e is None or score is None:
            lines.append(f"{i}. **{display_name(rid)}** · 배치 전")
            continue
        games = e["wins"] + e["losses"]
        rate = f" · {e['wins'] / games * 100:.0f}% ({e['wins']}승 {e['losses']}패)" if games else ""
        lines.append(f"{i}. **{display_name(rid)}** · {tier_text(e['tier'], e['rank'])} · {e['lp']}LP{rate}")
    return lines


def lb_send(method, msg_id=None, payload=None, image=None):
    """리더보드 채널 웹후크로 보내기/수정/삭제. 새로 보내면 메시지 ID를 돌려줌."""
    data, files = None, None
    if image is not None:
        payload = dict(payload, attachments=[{"id": 0, "filename": "tier.png"}])
        files = {"files[0]": ("tier.png", image, "image/png")}
    if payload is not None:
        data = {"payload_json": json.dumps(payload, ensure_ascii=False)}
    if method == "post":
        r = requests.post(LEADERBOARD_WEBHOOK_URL, params={"wait": "true"}, data=data, files=files, timeout=30)
        r.raise_for_status()
        return r.json()["id"]
    url = f"{LEADERBOARD_WEBHOOK_URL}/messages/{msg_id}"
    r = requests.request(method.upper(), url, data=data, files=files, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return msg_id


def update_leaderboard(friends, state):
    """하루에 한 번(DAY_START_HOUR 이후 첫 실행) 리더보드 1개 + 그래프 2개 메시지를 갱신."""
    if not LEADERBOARD_WEBHOOK_URL or not friends:
        return 0
    now = datetime.now(KST)
    day_key = summary_window(now).date().isoformat()
    msgs = state.get("lb_messages", {})
    if state.get("lb_day") == day_key and len(msgs) == 3:
        return 0
    state["lb_day"] = day_key

    # 티어 기록: 하루 한 점 [시각, 솔랭 점수, 자랭 점수]
    cutoff = now - timedelta(days=HISTORY_DAYS + 30)
    for puuid in friends:
        cur = [entry_score(state["rank"].get(puuid, {}).get(q)) for q in LB_QUEUES]
        hist = state["tier_history"].setdefault(puuid, [])
        if hist and hist[-1][0][:10] == now.date().isoformat():
            hist[-1] = [now.isoformat(timespec="seconds")] + cur  # 같은 날이면 덮어쓰기
        else:
            hist.append([now.isoformat(timespec="seconds")] + cur)
        state["tier_history"][puuid] = [h for h in hist if datetime.fromisoformat(h[0]) >= cutoff]

    desc = []
    for q in LB_QUEUES:
        desc.append(f"**{LB_ICON[q]} {QUEUE_TYPE_KO[q]}**")
        desc += leaderboard_lines(friends, state, q)
        desc.append("")
    board = {"username": BOT_NAME, "embeds": [{
        "title": "🏆 롤 티어 현황",
        "description": "\n".join(desc).strip(),
        "color": 0xE67E22,
        "footer": {"text": f"{now.strftime('%m/%d %H:%M')} 갱신 · 매일 오전 {DAY_START_HOUR}시 자동 갱신"},
    }]}
    chart_msg = {"username": BOT_NAME, "content": ""}
    parts = [("board", board, None),
             ("solo", chart_msg, render_queue_chart(friends, state, 0)),
             ("flex", chart_msg, render_queue_chart(friends, state, 1))]

    # 기존 메시지 3개를 수정. 하나라도 지워졌으면 순서를 지키려고 전부 새로 올림
    if len(msgs) == 3:
        ok = all(lb_send("patch", msgs[k], p, img) for k, p, img in parts)
        if ok:
            return 1
        for mid in msgs.values():
            lb_send("delete", mid)
    new = {}
    for k, p, img in parts:
        new[k] = lb_send("post", payload=p, image=img)
        time.sleep(1)
    state["lb_messages"] = new
    return 1


# ---------------------------------------------------------------- 게임 결과 알림
def fmt_duration(seconds):
    return f"{seconds // 60}분 {seconds % 60:02d}초"


def build_result_embed(match, friends, state, champ_ver, champs):
    info = match["info"]
    queue_id = info.get("queueId", -1)
    queue = QUEUE_NAMES.get(queue_id, "기타 모드")
    duration = info.get("gameDuration", 0)
    end_ts = info.get("gameEndTimestamp") or info.get("gameCreation", 0)
    end_kst = datetime.fromtimestamp(end_ts / 1000, KST).strftime("%m/%d %H:%M")
    minutes = duration / 60

    fields, any_win, wins_together, thumb = [], False, 0, None

    for p in info["participants"]:
        rid = friends.get(p["puuid"])
        if rid is None:
            continue

        puuid = p["puuid"]
        k, d, a = p["kills"], p["deaths"], p["assists"]
        cs = p.get("totalMinionsKilled", 0) + p.get("neutralMinionsKilled", 0)
        dmg = p.get("totalDamageDealtToChampions", 0)
        win = bool(p.get("win"))
        any_win |= win
        wins_together += win

        key, champ_ko = champs.get(p["championName"].lower(), (p["championName"], p["championName"]))
        if thumb is None and champ_ver:
            thumb = f"https://ddragon.leagueoflegends.com/cdn/{champ_ver}/img/champion/{key}.png"

        kda = "Perfect" if d == 0 else f"{(k + a) / d:.2f}"
        highlights = []

        if p.get("pentaKills", 0) > 0:
            highlights.append("🏆 펜타킬!")
        elif p.get("quadraKills", 0) > 0:
            highlights.append("⚡ 쿼드라킬!")

        if d == 0 and k + a >= 5 and minutes >= 15:
            highlights.append("🛡️ 노데스 경기")

        prev_best = state["best_kills"].get(puuid)
        if prev_best is not None and k > prev_best and k >= BEST_KILLS_MIN:
            highlights.append(f"📈 최고 킬 기록 경신 ({k}킬)")
        state["best_kills"][puuid] = max(prev_best or 0, k)

        mastery_msg = check_mastery(puuid, p.get("championId"), champ_ko, state)
        if mastery_msg:
            highlights.append(mastery_msg)

        if queue_id not in NO_STREAK_QUEUES:
            streak = state["streak"].get(puuid, 0)
            streak = streak + 1 if win else 0
            state["streak"][puuid] = streak
            if streak >= STREAK_ALERT:
                highlights.append(f"🔥 {streak}연승 중")

        if queue_id == 1700:
            result = f"🏅 {p.get('placement', '?')}등"
        else:
            result = "😆 승리" if win else "🥲 패배"

        value = f"{champ_ko} · {k}/{d}/{a} (KDA {kda})\nCS {cs} · 딜량 {dmg:,}"
        if highlights:
            value += "\n" + " ".join(highlights)
        fields.append({"name": f"{result} · {display_name(rid)}", "value": value, "inline": False})

    desc = f"{fmt_duration(duration)} · {end_kst} 종료"
    if wins_together >= 3 and queue_id != 1700:
        desc = f"🎉 {wins_together}명이 함께 승리!\n" + desc
    elif not any_win and queue_id != 1700:
        desc = "🫂 수고했어요! 다음 판은 꼭 이길 거예요\n" + desc

    embed = {
        "title": f"{queue} 결과",
        "description": desc,
        "color": 0x2ECC71 if any_win else 0x95A5A6,
        "fields": fields[:25],
    }
    if thumb:
        embed["thumbnail"] = {"url": thumb}
    return embed


# ---------------------------------------------------------------- 메인
def main():
    state = load_state()
    champ_ver, champs_by_name, champs_by_id = load_champions()
    print(f"RIOT_PLAYERS에서 읽은 플레이어: {len(PLAYERS)}명")
    if not PLAYERS:
        print("[경고] RIOT_PLAYERS 시크릿이 비어 있거나 이름이 다름 (Settings → Secrets 확인)")

    # 1) Riot ID -> PUUID (처음 한 번만 조회)
    for i, rid in enumerate(PLAYERS):
        if rid in state["puuids"]:
            continue
        if "#" not in rid:
            print(f"[경고] {i + 1}번째 플레이어 형식이 '닉네임#태그'가 아님")
            continue
        name, tag = rid.rsplit("#", 1)
        acc = riot_get(f"/riot/account/v1/accounts/by-riot-id/{quote(name)}/{quote(tag)}")
        if acc is None:
            print(f"[경고] {i + 1}번째 플레이어 계정을 찾지 못함")
            continue
        state["puuids"][rid] = acc["puuid"]

    friends = {state["puuids"][rid]: rid for rid in PLAYERS if rid in state["puuids"]}

    # 2) 끝난 경기 찾기
    new_ids = set()
    for puuid in friends:
        ids = riot_get(
            f"/lol/match/v5/matches/by-puuid/{puuid}/ids",
            params={"start": 0, "count": MATCHES_PER_CHECK},
        ) or []
        seen = state["seen"].get(puuid)
        if seen is None:
            # 처음 등록된 플레이어는 지난 경기를 알리지 않고 기준점만 저장
            state["seen"][puuid] = ids[:SEEN_KEEP]
            continue
        new_ids.update(m for m in ids if m not in seen)
        state["seen"][puuid] = (ids + [m for m in seen if m not in ids])[:SEEN_KEEP]

    # 3) 경기별로 한 번씩만 상세 조회 후, 오래된 경기부터 결과 전송
    matches = []
    for mid in new_ids:
        m = riot_get(f"/lol/match/v5/matches/{mid}")
        if m:
            matches.append(m)
    matches.sort(key=lambda m: m["info"].get("gameEndTimestamp") or m["info"].get("gameCreation", 0))

    results_sent = 0
    for m in matches:
        info = m["info"]
        # 다시하기(조기 항복) 경기는 알리지 않음
        if info.get("gameDuration", 0) < 300 or any(
            p.get("gameEndedInEarlySurrender") for p in info["participants"]
        ):
            continue
        if not any(p["puuid"] in friends for p in info["participants"]):
            continue
        embed = build_result_embed(m, friends, state, champ_ver, champs_by_name)
        post_webhook({"username": BOT_NAME, "embeds": [embed]})
        log_match(m, friends, champs_by_name)
        results_sent += 1
        time.sleep(1)

    # 4) 승급·배치 완료 알림
    promos_sent = check_promotions(friends, state)

    # 5) 진행 중인 게임 시작 알림
    starts_sent = check_live_games(friends, state, champs_by_id, champ_ver)

    # 6) 하루 요약 (매일 DAY_START_HOUR 이후 첫 실행) / 주간 리포트 (월요일 같은 시각)
    summaries_sent = send_daily_summary(state) + send_weekly_report(state)

    # 7) 티어 리더보드·그래프 (별도 채널, 메시지 하나를 계속 수정)
    update_leaderboard(friends, state)

    save_state(state)
    print(f"완료: 플레이어 {len(friends)}명 확인, 시작 알림 {starts_sent}개, 결과 알림 {results_sent}개, "
          f"승급 알림 {promos_sent}개, 요약 {summaries_sent}개 전송")


if __name__ == "__main__":
    main()
