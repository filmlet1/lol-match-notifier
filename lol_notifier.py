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
import traceback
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
    710: "5인 랭크",
    400: "일반(드래프트)",
    430: "일반(블라인드)",
    480: "신속 대전",
    490: "빠른 대전",
    450: "칼바람 나락",
    2400: "증강 칼바람",
    1700: "아레나",
    1900: "URF",
    900: "우르프",
    0: "사용자 설정 게임",
}
NO_STREAK_QUEUES = {0, 1700}  # 연승 계산에서 뺄 큐 (사용자 설정, 아레나)
RANKED_QUEUE_TYPE = {420: "RANKED_SOLO_5x5", 440: "RANKED_FLEX_SR",
                     710: "RANKED_PREMADE_5x5"}  # 평균 티어 계산용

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
QUEUE_TYPE_KO = {"RANKED_SOLO_5x5": "개인/2인 랭크", "RANKED_FLEX_SR": "자유 랭크",
                 "RANKED_PREMADE_5x5": "5인 랭크"}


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
    # 새로 지원하는 큐는 첫 실행에서 기준만 저장 (이미 배치를 마친 사람에게 축하가 가지 않게)
    known = state.get("rank_queues", ["RANKED_SOLO_5x5", "RANKED_FLEX_SR"])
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
            if qtype not in known:
                continue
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
    state["rank_queues"] = list(QUEUE_TYPE_KO)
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


TITLE_MIN_GAMES = 3  # 타이틀 후보가 되는 최소 판 수
WEEKLY_TITLES = [    # (타이틀, 지표, 설명). 포지션이 달라도 공평하게 같은 포지션 상대와의 차이로 정한다
    ("🐉 오브젝트 사냥꾼", "objectives_diff", "상대보다 용·바론·전령 +{:.1f}회"),
    ("👁️ 시야왕", "vision_diff", "상대보다 분당 시야 +{:.2f}"),
    ("💰 15분 부자", "gold_diff15", "15분에 상대보다 +{:,.0f}골드"),
]


def weekly_titles(rows, start, end):
    """지난주 칭찬 타이틀. 상대보다 앞선 사람만 받고, 해당자가 없으면 그 타이틀은 쉰다."""
    names = {r["puuid"]: display_name(r["riot_id"]) for r in rows}
    metrics = [r for r in read_csv(METRICS_PATH)
               if r["puuid"] in names and start <= datetime.fromisoformat(r["game_end_kst"]) < end]
    lines = []
    for title, field, text in WEEKLY_TITLES:
        values = {}
        for r in metrics:
            if r.get(field):
                values.setdefault(r["puuid"], []).append(float(r[field]))
        avgs = {p: sum(v) / len(v) for p, v in values.items() if len(v) >= TITLE_MIN_GAMES}
        best = max(avgs, key=avgs.get, default=None)
        if best and avgs[best] > 0:
            lines.append(f"{title} **{names[best]}** · {text.format(avgs[best])}")
    picks = {}
    for r in rows:
        picks.setdefault((r["puuid"], r["champion"]), []).append(r["win"])
    picks = {k: v for k, v in picks.items() if len(v) >= TITLE_MIN_GAMES and sum(v) * 2 > len(v)}
    if picks:
        (puuid, champ), wins = max(picks.items(), key=lambda x: (sum(x[1]), sum(x[1]) / len(x[1])))
        lines.append(f"⭐ 간판 픽 **{names[puuid]}**의 {champ} · {len(wins)}판 {sum(wins)}승")
    return lines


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
    titles = weekly_titles(rows, monday - timedelta(days=7), monday)
    if titles:
        lines += ["", "**🏅 칭찬 타이틀**"] + titles

    post_webhook({"username": BOT_NAME, "embeds": [{
        "title": "📅 주간 롤 리포트",
        "description": "\n".join(lines),
        "color": 0x9B59B6,
    }]})
    return 1


# ---------------------------------------------------------------- 포지션별 지표
# 15분 골드·경험치·CS 차이는 승패와 관련이 크다고 알려진 초반 지표라, 같은 포지션 상대와 비교해 저장한다.
RIFT_QUEUES = {"400", "420", "430", "440", "490", "710"}  # 신속 대전(480)은 성장 속도가 달라 제외
METRICS_PATH = os.path.join(os.path.dirname(DATA_PATH), "metrics.csv")
METRICS_PER_RUN = 20     # 실행마다 채울 경기 수 (경기당 API 최대 2회, 한도는 2분에 100회)
METRICS_MIN_GAMES = 3    # 이 판 수 이상인 포지션만 화면에 표시
METRIC_FIELDS = ["match_id", "game_end_kst", "queue_id", "puuid", "position", "win",
                 "gold_diff15", "xp_diff15", "cs_diff15", "kill_part", "dmg_share",
                 "dpm", "cs_min", "gold_min", "vision_min", "control_wards",
                 "objectives", "solo_kills", "vision_diff", "objectives_diff"]
POSITION_KO = {"TOP": "탑", "JUNGLE": "정글", "MIDDLE": "미드", "BOTTOM": "원딜", "UTILITY": "서포터"}
# 포지션마다 역할이 달라서 보여 줄 지표도 다르다: (필드, 제목, 표시 형식)
GOLD15, CS_MIN = ("gold_diff15", "15분 골드차", "{:+,.0f}"), ("cs_min", "분당 CS", "{:.1f}")
KILL_PART, DMG_SHARE = ("kill_part", "킬 관여", "{:.0%}"), ("dmg_share", "딜 비중", "{:.0%}")
VISION = ("vision_min", "분당 시야", "{:.2f}")
POSITION_METRICS = {
    "TOP": [GOLD15, ("cs_diff15", "15분 CS차", "{:+.1f}"), CS_MIN, DMG_SHARE],
    "JUNGLE": [GOLD15, KILL_PART, ("objectives", "오브젝트", "{:.1f}회"), VISION],
    "MIDDLE": [GOLD15, CS_MIN, KILL_PART, DMG_SHARE],
    "BOTTOM": [GOLD15, CS_MIN, ("dpm", "분당 딜", "{:,.0f}"), DMG_SHARE],
    "UTILITY": [("xp_diff15", "15분 경험치차", "{:+,.0f}"), KILL_PART, VISION,
                ("control_wards", "제어 와드", "{:.1f}개")],
}


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def frame_at(frames, minute):
    """그 시각의 participantFrames. 마지막 프레임은 게임이 끝난 순간이라 번호가 아니라 시각으로 찾는다."""
    start = minute * 60_000 - 5_000
    return next((f["participantFrames"] for f in frames if start <= f["timestamp"] < start + 60_000), None)


def objectives_of(p):
    ch = p.get("challenges")
    return sum(ch.get(k, 0) for k in ("dragonTakedowns", "baronTakedowns", "riftHeraldTakedowns")) if ch else ""


def metric_row(match, timeline, puuid):
    """경기 하나에서 한 사람의 지표. 15분 전에 끝났거나 상대를 못 찾으면 15분 값은 빈칸."""
    info = match["info"]
    people = info["participants"]
    p = next(x for x in people if x["puuid"] == puuid)
    team = [x for x in people if x["teamId"] == p["teamId"]]
    minutes = max(info.get("gameDuration", 0) / 60, 1)
    kills = sum(x["kills"] for x in team)
    damage = sum(x.get("totalDamageDealtToChampions", 0) for x in team)
    ch = p.get("challenges", {})
    position = p.get("teamPosition", "")
    my_damage = p.get("totalDamageDealtToChampions", 0)
    row = {
        "puuid": puuid, "position": position, "win": int(bool(p.get("win"))),
        "kill_part": round((p["kills"] + p["assists"]) / kills, 4) if kills else "",
        "dmg_share": round(my_damage / damage, 4) if damage else "",
        "dpm": round(my_damage / minutes, 1),
        "cs_min": round((p.get("totalMinionsKilled", 0) + p.get("neutralMinionsKilled", 0)) / minutes, 2),
        "gold_min": round(p.get("goldEarned", 0) / minutes, 1),
        "vision_min": round(p.get("visionScore", 0) / minutes, 2),
        "control_wards": p.get("detectorWardsPlaced", ""),
        "objectives": objectives_of(p),
        "solo_kills": ch.get("soloKills", ""),
    }
    rivals = [x for x in people if position and x.get("teamPosition") == position
              and x["teamId"] != p["teamId"]]
    if len(rivals) == 1:
        row["vision_diff"] = round((p.get("visionScore", 0) - rivals[0].get("visionScore", 0)) / minutes, 2)
        if "" not in (objectives_of(p), objectives_of(rivals[0])):
            row["objectives_diff"] = objectives_of(p) - objectives_of(rivals[0])
    frame = frame_at(timeline["info"]["frames"], 15) if timeline else None
    if frame and len(rivals) == 1:
        me, rival = (frame[str(x["participantId"])] for x in (p, rivals[0]))
        row["gold_diff15"] = me["totalGold"] - rival["totalGold"]
        row["xp_diff15"] = me["xp"] - rival["xp"]
        row["cs_diff15"] = (me["minionsKilled"] + me["jungleMinionsKilled"]
                            - rival["minionsKilled"] - rival["jungleMinionsKilled"])
    return row


def collect_metrics(state, fetched):
    """matches.csv의 협곡 경기 중 지표가 없는 것을 최신 경기부터 채운다 (예전 경기 포함)."""
    old = read_csv(METRICS_PATH)
    if old and list(old[0]) != METRIC_FIELDS:  # 지표 항목이 바뀌면 옛 파일은 남겨 두고 처음부터 다시 채운다
        os.replace(METRICS_PATH, METRICS_PATH + ".old")
        old = []
    done = {r["match_id"] for r in old}
    todo = {}
    for r in read_csv(DATA_PATH):
        if r["queue_id"] in RIFT_QUEUES and r["match_id"] not in done:
            todo.setdefault(r["match_id"], []).append(r)
    order = sorted(todo, key=lambda m: todo[m][0]["game_end_kst"], reverse=True)
    state["metrics_backlog"] = len(order)
    for mid in order[:METRICS_PER_RUN]:
        base = todo[mid]
        match = fetched.get(mid) or riot_get(f"/lol/match/v5/matches/{mid}")
        timeline = riot_get(f"/lol/match/v5/matches/{mid}/timeline") if match else None
        ended = datetime.fromisoformat(base[0]["game_end_kst"])
        if timeline is None and datetime.now(KST) - ended < timedelta(days=1):
            continue  # Riot 기록이 늦는 것일 수 있어 다음 실행에서 다시 시도
        rows = []
        for b in base:
            row = metric_row(match, timeline, b["puuid"]) if match else {"puuid": b["puuid"]}
            rows.append({**row, "match_id": mid, "game_end_kst": b["game_end_kst"], "queue_id": b["queue_id"]})
        new_file = not os.path.exists(METRICS_PATH)
        with open(METRICS_PATH, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=METRIC_FIELDS)
            if new_file:
                w.writeheader()
            w.writerows(rows)
        state["metrics_backlog"] -= 1


def position_stats(friends, now=None):
    """{포지션: [(이름, 판 수, 승률, [표시할 값...])]}. 한 사람당 많이 한 포지션 2개까지."""
    cutoff = (now or datetime.now(KST)) - timedelta(days=HISTORY_DAYS)
    games = {}
    for r in read_csv(METRICS_PATH):
        if (r["puuid"] in friends and r["position"] in POSITION_KO
                and datetime.fromisoformat(r["game_end_kst"]) >= cutoff):
            games.setdefault(r["puuid"], {}).setdefault(r["position"], []).append(r)
    out = {pos: [] for pos in POSITION_KO}
    for puuid, rid in friends.items():
        top = sorted(games.get(puuid, {}).items(), key=lambda x: -len(x[1]))[:2]
        for pos, rows in top:
            if len(rows) < METRICS_MIN_GAMES:
                continue
            values = []
            for field, _, fmt in POSITION_METRICS[pos]:
                nums = [float(r[field]) for r in rows if r[field] != ""]
                values.append(fmt.format(sum(nums) / len(nums)) if nums else "-")
            out[pos].append((display_name(rid), len(rows), sum(r["win"] == "1" for r in rows) / len(rows), values))
    return {pos: rows for pos, rows in out.items() if rows}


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


LB_QUEUES = ["RANKED_SOLO_5x5", "RANKED_FLEX_SR", "RANKED_PREMADE_5x5"]
LB_KEYS = ["tiers", "trend", "stats"]  # 채널에 올려 두는 메시지 3개
QUEUE_COLORS = ["#338ced", "#e76624", "#00a888"]  # 어두운 배경에서 색각 이상까지 검증한 조합
CARD_BG, CARD_ROW, CARD_TEXT, CARD_SUB = "#191919", "#262626", "#efefef", "#b4b4b4"
TIER_COLORS = {"IRON": "#7d7573", "BRONZE": "#b0713f", "SILVER": "#9fb0ba", "GOLD": "#e0b04a",
               "PLATINUM": "#3fb5ac", "EMERALD": "#2fbf71", "DIAMOND": "#6f8cf0",
               "MASTER": "#b06be0", "GRANDMASTER": "#e05656", "CHALLENGER": "#f2d06b"}
CARD_W, CARD_PAD = 1000, 28


def hist_value(point, qi):
    """기록 한 점에서 큐별 점수. 큐가 적던 예전 기록도 읽음."""
    return point[1 + qi] if len(point) > 1 + qi else None


def score_label(t):
    if t >= 2800:
        return "마스터" if t == 2800 else f"M+{t - 2800}"
    tier = TIERS[t // 400]
    return TIER_KO[tier] if t % 400 == 0 else f"{TIER_LETTER[tier]}{4 - (t % 400) // 100}"


def setup_korean_font(plt):
    from matplotlib import font_manager
    for path in [p.format(w="Regular") for p in FONT_FILES]:
        if os.path.exists(path):
            font_manager.fontManager.addfont(path)
            plt.rcParams["font.family"] = "Noto Sans CJK KR"
            return


def new_card(height, title, note):
    img = Image.new("RGB", (CARD_W, height), CARD_BG)
    d = ImageDraw.Draw(img)
    d.text((CARD_PAD, 24), title, font=get_font(38, True), fill=CARD_TEXT)
    d.text((CARD_PAD, 78), note, font=get_font(23), fill=CARD_SUB)
    return img, d


def png_bytes(img):
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_tiers(friends, state, now):
    """친구 × 큐 표. 공식 솔로 랭크 티어가 높은 순."""
    people = sorted(friends.items(),
                    key=lambda x: -(entry_score(state["rank"].get(x[0], {}).get(LB_QUEUES[0])) or -1))
    top, row_h, name_w = 176, 96, 214
    col_w = (CARD_W - 2 * CARD_PAD - name_w) // len(LB_QUEUES)
    img, d = new_card(top + row_h * len(people) + 20, "롤 티어 현황",
                      f"{now.strftime('%m/%d %H:%M')} 갱신 · 매일 오전 {DAY_START_HOUR}시 · LP · 승률 (판 수)")
    for qi, q in enumerate(LB_QUEUES):
        d.text((CARD_PAD + name_w + qi * col_w + 20, 130), QUEUE_TYPE_KO[q], font=get_font(25, True), fill=CARD_SUB)
    for i, (puuid, rid) in enumerate(people):
        y = top + i * row_h
        d.rounded_rectangle((CARD_PAD, y, CARD_W - CARD_PAD, y + row_h - 8), radius=12, fill=CARD_ROW)
        name_font = get_font(28, True)
        d.text((CARD_PAD + 18, y + (row_h - 8) // 2), fit_text(d, display_name(rid), name_font, name_w - 26),
               font=name_font, fill=CARD_TEXT, anchor="lm")
        for qi, q in enumerate(LB_QUEUES):
            x = CARD_PAD + name_w + qi * col_w
            e = state["rank"].get(puuid, {}).get(q)
            if entry_score(e) is None:
                d.text((x + 20, y + (row_h - 8) // 2), "배치 전", font=get_font(24), fill=CARD_SUB, anchor="lm")
                continue
            d.rounded_rectangle((x + 4, y + 16, x + 10, y + row_h - 24), radius=3, fill=TIER_COLORS[e["tier"]])
            games = e["wins"] + e["losses"]
            rate = f" · {e['wins'] / games:.0%} ({games}판)" if games else ""
            d.text((x + 20, y + 10), tier_text(e["tier"], e["rank"]), font=get_font(28, True), fill=CARD_TEXT)
            sub_font = get_font(21)
            d.text((x + 20, y + 50), fit_text(d, f"{e['lp']}LP{rate}", sub_font, col_w - 24),
                   font=sub_font, fill=CARD_SUB)
    return png_bytes(img)


def render_trend(friends, state, now):
    """사람마다 칸을 나눠 선이 겹치지 않게 그린 티어 변화 그래프. 선은 큐별로 하나씩."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    setup_korean_font(plt)

    cutoff = now - timedelta(days=HISTORY_DAYS)
    panels = []
    for puuid, rid in friends.items():
        hist = [(datetime.fromisoformat(p[0]), p) for p in state["tier_history"].get(puuid, [])]
        lines = {}
        for qi in range(len(LB_QUEUES)):
            pts = [(t, hist_value(p, qi)) for t, p in hist if t >= cutoff and hist_value(p, qi) is not None]
            if pts:
                lines[qi] = pts
        if lines:
            panels.append((display_name(rid), lines))
    rows = max(1, (len(panels) + 1) // 2)
    height = 1.45 + 2.75 * rows
    fig, axes = plt.subplots(rows, 2, figsize=(10, height), dpi=100, squeeze=False, facecolor=CARD_BG)
    fig.text(0.028, 1 - 0.24 / height, f"티어 변화 · 최근 {HISTORY_DAYS}일", fontsize=27, color=CARD_TEXT,
             fontweight="bold", va="top")
    first = min((pts[0][0] for _, ls in panels for pts in ls.values()), default=now)
    first = min(first, now - timedelta(days=6))  # 기록이 며칠뿐이어도 날짜축이 너무 좁지 않게
    for ax, panel in zip(axes.flat, panels + [None] * (rows * 2 - len(panels))):
        if panel is None:
            ax.axis("off")
            continue
        name, lines = panel
        for qi, pts in lines.items():
            xs, ys = zip(*pts)
            ax.plot(xs, ys, linewidth=2.6, color=QUEUE_COLORS[qi], solid_capstyle="round")
            ax.plot(xs[-1:], ys[-1:], "o", markersize=9, color=QUEUE_COLORS[qi],
                    markeredgecolor=CARD_BG, markeredgewidth=2)
        ys = [y for pts in lines.values() for _, y in pts]
        lo, hi = min(ys) // 100 * 100, max(ys) // 100 * 100 + 100
        step = 100 if hi - lo <= 300 else 200 if hi - lo <= 800 else 400
        lo = lo // step * step
        ax.set_ylim(lo - step * 0.15, hi + step * 0.15)
        ticks = range(lo, hi + 1, step)
        ax.set_yticks(list(ticks), [score_label(t) for t in ticks])
        ax.set_xlim(first, now + timedelta(days=1))
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=2, maxticks=4, tz=KST))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d", tz=KST))
        ax.set_title(name, loc="left", fontsize=19, color=CARD_TEXT, fontweight="bold")
        ax.tick_params(colors=CARD_SUB, labelsize=15, length=0)
        ax.grid(axis="y", color="#383838", linewidth=1)
        ax.set_facecolor(CARD_BG)
        ax.spines[:].set_visible(False)
    if panels:
        handles = [plt.Line2D([], [], color=c, linewidth=4) for c in QUEUE_COLORS]
        fig.legend(handles, [QUEUE_TYPE_KO[q] for q in LB_QUEUES], loc="upper left", ncols=3, frameon=False,
                   bbox_to_anchor=(0.015, 1 - 0.68 / height), fontsize=16, labelcolor=CARD_TEXT)
    else:
        fig.text(0.5, 0.4, "아직 기록된 티어가 없어요", ha="center", fontsize=20, color=CARD_SUB)
    fig.tight_layout(rect=(0.01, 0.01, 0.99, 1 - 1.15 / height), h_pad=1.6, w_pad=2)
    buf = BytesIO()
    fig.savefig(buf, format="png", facecolor=CARD_BG)
    plt.close(fig)
    return buf.getvalue()


def render_stats(stats):
    """포지션별로 묶은 지표 표. 순위 없이 등록 순서대로 보여 준다."""
    top, head_h, row_h, name_w = 128, 58, 66, 340
    height = top + sum(head_h + row_h * len(rows) + 14 for rows in stats.values()) + 14 if stats else 230
    img, d = new_card(height, "포지션별 지표",
                      f"최근 {HISTORY_DAYS}일 협곡 평균 · {METRICS_MIN_GAMES}판 이상 · 15분 차이는 같은 포지션 상대 기준")
    if not stats:
        d.text((CARD_PAD, 150), "아직 모인 경기가 부족해요", font=get_font(28), fill=CARD_SUB)
    col_w = (CARD_W - 2 * CARD_PAD - name_w) // 4
    y = top
    for pos, rows in stats.items():
        d.text((CARD_PAD, y + 12), POSITION_KO[pos], font=get_font(30, True), fill=CARD_TEXT)
        for i, (_, title, _) in enumerate(POSITION_METRICS[pos]):
            d.text((CARD_PAD + name_w + (i + 1) * col_w - 14, y + 20), title,
                   font=get_font(21), fill=CARD_SUB, anchor="ra")
        y += head_h
        for name, games, rate, values in rows:
            d.rounded_rectangle((CARD_PAD, y, CARD_W - CARD_PAD, y + row_h - 6), radius=10, fill=CARD_ROW)
            mid, name_font = y + (row_h - 6) // 2, get_font(26, True)
            d.text((CARD_PAD + 16, mid), fit_text(d, name, name_font, 170), font=name_font, fill=CARD_TEXT, anchor="lm")
            d.text((CARD_PAD + name_w - 10, mid), f"{games}판 승률 {rate:.0%}", font=get_font(20), fill=CARD_SUB, anchor="rm")
            for i, v in enumerate(values):
                d.text((CARD_PAD + name_w + (i + 1) * col_w - 14, mid), v,
                       font=get_font(27, True), fill=CARD_TEXT, anchor="rm")
            y += row_h
        y += 14
    return png_bytes(img)


def tiers_alt(friends, state):
    """이미지를 볼 수 없을 때 읽히는 설명글."""
    lines = []
    for puuid, rid in friends.items():
        parts = [f"{QUEUE_TYPE_KO[q]} {tier_text(e['tier'], e['rank'])} {e['lp']}LP"
                 for q in LB_QUEUES if (e := state["rank"].get(puuid, {}).get(q)) and entry_score(e) is not None]
        lines.append(f"{display_name(rid)}: {', '.join(parts) or '배치 전'}")
    return "\n".join(lines)


def stats_alt(stats):
    lines = [f"{POSITION_KO[pos]} {name} {games}판: "
             + ", ".join(f"{m[1]} {v}" for m, v in zip(POSITION_METRICS[pos], values))
             for pos, rows in stats.items() for name, games, _, values in rows]
    return "\n".join(lines) or "아직 모인 경기가 부족해요"


def lb_send(method, msg_id=None, image=None, alt=""):
    """리더보드 채널 웹후크로 보내기/수정/삭제. 새로 보내면 메시지 ID를 돌려줌."""
    data, files = None, None
    if image is not None:
        payload = {"username": BOT_NAME, "content": "",
                   "attachments": [{"id": 0, "filename": "tier.png", "description": alt[:1024]}]}
        files = {"files[0]": ("tier.png", image, "image/png")}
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


def update_leaderboard(friends, state, force=False):
    """하루에 한 번(DAY_START_HOUR 이후 첫 실행) 이미지 메시지 3개를 갱신. force면 바로 갱신."""
    if not LEADERBOARD_WEBHOOK_URL or not friends:
        return 0
    now = datetime.now(KST)
    day_key = summary_window(now).date().isoformat()
    msgs = state.get("lb_messages", {})
    if not force and state.get("lb_day") == day_key and set(msgs) == set(LB_KEYS):
        return 0

    # 티어 기록: 하루 한 점 [시각, 솔랭 점수, 자랭 점수, 5인 랭크 점수]
    cutoff = now - timedelta(days=HISTORY_DAYS + 30)
    for puuid in friends:
        cur = [entry_score(state["rank"].get(puuid, {}).get(q)) for q in LB_QUEUES]
        hist = state["tier_history"].setdefault(puuid, [])
        if hist and hist[-1][0][:10] == now.date().isoformat():
            hist[-1] = [now.isoformat(timespec="seconds")] + cur  # 같은 날이면 덮어쓰기
        else:
            hist.append([now.isoformat(timespec="seconds")] + cur)
        state["tier_history"][puuid] = [h for h in hist if datetime.fromisoformat(h[0]) >= cutoff]

    stats = position_stats(friends, now)
    parts = {"tiers": (render_tiers(friends, state, now), tiers_alt(friends, state)),
             "trend": (render_trend(friends, state, now), "친구별 큐별 티어 변화 그래프"),
             "stats": (render_stats(stats), stats_alt(stats))}
    state["lb_day"] = day_key

    # 기존 메시지 3개를 수정. 하나라도 없으면 순서를 지키려고 전부 새로 올림
    if set(msgs) == set(LB_KEYS):
        if all(lb_send("patch", msgs[k], *parts[k]) for k in LB_KEYS):
            return 1
    for mid in msgs.values():
        lb_send("delete", mid)
    new = state["lb_messages"] = {}  # 중간에 실패해도 올린 메시지를 다음에 지울 수 있게 바로 기록
    for k in LB_KEYS:
        new[k] = lb_send("post", None, *parts[k])
        time.sleep(1)
    return 1


# ---------------------------------------------------------------- 전적 분석 (월요일 주간 리포트와 함께 전송)
def analyze(friends):
    """쌓인 전체 기록 요약: 이긴 판과 진 판 비교 + 친구별 기록."""
    games = [r for r in read_csv(DATA_PATH) if r["puuid"] in friends and r["queue_id"] != "0"]
    metrics = [r for r in read_csv(METRICS_PATH) if r["puuid"] in friends and r["position"]]

    def average(rows, field):
        nums = [float(r[field]) for r in rows if r[field] != ""]
        return sum(nums) / len(nums) if nums else 0

    def win_rate(rows):
        return average(rows, "win")

    won, lost = ([r for r in metrics if r["win"] == w] for w in "10")
    gold = [r for r in metrics if r["gold_diff15"] != ""]
    ahead = [r for r in gold if float(r["gold_diff15"]) > 0]
    behind = [r for r in gold if float(r["gold_diff15"]) < 0]
    compare = [  # (제목, 표시 형식, [(이름, 값), (이름, 값)])
        ("용·바론·전령 처치 관여 (한 판 평균)", "{:.1f}회",
         [("이긴 판", average(won, "objectives")), ("진 판", average(lost, "objectives"))]),
        ("15분에 같은 포지션 상대와 골드를 비교한 승률", "{:.0%}", [("앞선 판", win_rate(ahead)), ("뒤처진 판", win_rate(behind))]),
        ("우리 팀 딜 중 내 비중", "{:.0%}", [("이긴 판", average(won, "dmg_share")), ("진 판", average(lost, "dmg_share"))]),
    ]
    people = []
    for puuid, rid in friends.items():
        rows = [r for r in games if r["puuid"] == puuid]
        if not rows:
            continue
        champs = {}
        for r in rows:
            champs.setdefault(r["champion"], []).append(r)
        most = max(champs, key=lambda c: len(champs[c]))
        good = [c for c in champs if len(champs[c]) >= 3 and win_rate(champs[c]) >= 0.5]
        best = max(good, key=lambda c: (win_rate(champs[c]), len(champs[c])), default=None)
        people.append((display_name(rid), len(rows), sum(r["win"] == "1" for r in rows),
                       f"{most} {len(champs[most])}판" if len(champs[most]) > 1 else "여러 챔피언",
                       f"{best} {win_rate(champs[best]):.0%} ({len(champs[best])}판)" if best else "-"))
    people.sort(key=lambda p: -p[1])
    days = sorted(r["game_end_kst"][:10] for r in games)
    period = f"{days[0][5:].replace('-', '/')}~{days[-1][5:].replace('-', '/')}" if days else ""
    return {"period": period, "matches": len({r["match_id"] for r in games}),
            "metric_matches": len({r["match_id"] for r in metrics}), "compare": compare, "people": people}


def render_analysis(a):
    block_h, row_h = 132, 66
    people_top = 190 + block_h * len(a["compare"]) + 20
    img, d = new_card(people_top + 98 + row_h * len(a["people"]) + 20, "우리들의 롤 분석",
                      f"{a['period']} · {a['matches']}판 (비교는 협곡 {a['metric_matches']}판) · 판 수가 적어 재미로만 봐 주세요")
    right = CARD_W - CARD_PAD
    d.text((CARD_PAD, 132), "이긴 판은 뭐가 달랐을까?", font=get_font(30, True), fill=CARD_TEXT)
    y = 190
    for title, fmt, pair in a["compare"]:
        d.text((CARD_PAD, y), title, font=get_font(23), fill=CARD_SUB)
        biggest = max(v for _, v in pair) or 1
        for i, (label, value) in enumerate(pair):
            by = y + 36 + i * 40
            d.text((CARD_PAD, by + 15), label, font=get_font(24), fill=CARD_TEXT, anchor="lm")
            x = CARD_PAD + 130
            end = x + max(8, int((right - x - 110) * value / biggest))
            d.rounded_rectangle((x, by + 2, end, by + 28), radius=4, fill=QUEUE_COLORS[0] if i == 0 else "#6b6b6b")
            d.text((end + 12, by + 15), fmt.format(value), font=get_font(25, True), fill=CARD_TEXT, anchor="lm")
        y += block_h
    y = people_top
    d.text((CARD_PAD, y), "친구별 기록", font=get_font(30, True), fill=CARD_TEXT)
    cols = [CARD_PAD + 16, CARD_PAD + 230, CARD_PAD + 400, CARD_PAD + 650]
    for x, text in zip(cols[1:], ["전적", "많이 한 챔피언", "잘 맞는 챔피언 (3판 이상)"]):
        d.text((x, y + 54), text, font=get_font(21), fill=CARD_SUB)
    y += 90
    for name, games, wins, most, best in a["people"]:
        d.rounded_rectangle((CARD_PAD, y, right, y + row_h - 6), radius=10, fill=CARD_ROW)
        for x, text, bold, width in zip(cols, [name, f"{games}판 {wins}승", most, best], [True, False, False, True],
                                        [200, 160, 240, 280]):
            font = get_font(25, bold)
            d.text((x, y + (row_h - 6) // 2), fit_text(d, text, font, width), font=font, fill=CARD_TEXT, anchor="lm")
        y += row_h
    return png_bytes(img)


def send_analysis(friends):
    a = analyze(friends)
    if a["people"]:
        post_webhook({"username": BOT_NAME, "content": "📊 **지금까지 쌓인 전적을 분석해 봤어요!**"},
                     image_bytes=render_analysis(a), filename="analysis.png")


# ---------------------------------------------------------------- 랭크 리포트 (Run workflow에서 고를 때만)
REPORT_GAMES = 20        # 최근 랭크 몇 판으로 만들지 (RANKED_QUEUE_TYPE의 큐를 모두 합쳐서)
REPORT_MIN_GAMES = 5     # 이보다 적으면 리포트를 만들지 않음
BEHIND_COLOR = "#ff5c5c"
GAP_MINUTES = [5, 10, 15, 20, 25, 30]
GAP_FIELDS = [("CS 격차", lambda f: f["minionsKilled"] + f["jungleMinionsKilled"]),
              ("골드 격차", lambda f: f["totalGold"]), ("경험치 격차", lambda f: f["xp"])]


def challenge(*keys):
    """challenges 항목의 합. Riot이 값을 주지 않은 판은 None(평균에서 제외)."""
    def get(p, ctx):
        ch = p.get("challenges", {})
        return sum(ch.get(k, 0) for k in keys) if any(k in ch for k in keys) else None
    return get


def per_minute(*keys):
    return lambda p, ctx: sum(p.get(k, 0) for k in keys) / ctx["minutes"]


def frame_value(field_func):
    """15분 시점의 값. 15분 전에 끝난 판은 None."""
    return lambda p, ctx: field_func(ctx["frame15"][str(p["participantId"])]) if ctx["frame15"] else None


def share_of_team(value):
    def get(p, ctx):
        total = sum(value(x) for x in ctx["people"] if x["teamId"] == p["teamId"])
        return value(p) / total if total else None
    return get


def kill_part(p, ctx):
    kills = sum(x["kills"] for x in ctx["people"] if x["teamId"] == p["teamId"])
    return (p["kills"] + p["assists"]) / kills if kills else None


def early_takedowns(other_lane):
    """15분 전 킬 관여 수. other_lane이면 같은 포지션 상대가 아닌 사람을 잡은 것만 센다."""
    def get(p, ctx):
        if not ctx["frame15"]:
            return None
        me, rival = p["participantId"], ctx["rival_of"][p["participantId"]]
        return sum(1 for e in ctx["early_kills"]
                   if (e.get("killerId") == me or me in e.get("assistingParticipantIds", []))
                   and not (other_lane and e.get("victimId") == rival))
    return get


# (묶음, [(이름, 표시 형식, 계산, 낮을수록 좋은지)]). 왼쪽 칸과 오른쪽 칸
REPORT_COLUMNS = [
    [("성장", [("분당 CS", "{:.1f}", per_minute("totalMinionsKilled", "neutralMinionsKilled"), False),
             ("분당 골드", "{:.0f}", per_minute("goldEarned"), False),
             ("분당 골드 소비", "{:.0f}", per_minute("goldSpent"), False),
             ("분당 경험치", "{:.0f}", per_minute("champExperience"), False),
             ("적 정글 몬스터", "{:.1f}", challenge("enemyJungleMonsterKills"), False)]),
     ("교전", [("킬 관여", "{:.0%}", kill_part, False),
             ("분당 딜", "{:.0f}", per_minute("totalDamageDealtToChampions"), False),
             ("딜 비중", "{:.0%}", share_of_team(lambda p: p.get("totalDamageDealtToChampions", 0)), False),
             ("솔로 킬", "{:.1f}", challenge("soloKills"), False),
             ("한 판 데스", "{:.1f}", lambda p, ctx: p["deaths"], True),
             ("분당 사망 시간", "{:.1f}초", per_minute("totalTimeSpentDead"), True)])],
    [("라인전", [("15분 레벨", "{:.1f}", frame_value(lambda f: f["level"]), False),
              ("15분 CS", "{:.0f}", frame_value(GAP_FIELDS[0][1]), False),
              ("포탑 방패", "{:.1f}", challenge("turretPlatesTaken"), False)]),
     ("로밍·갱킹", [("15분 전 킬 관여", "{:.1f}", early_takedowns(False), False),
                ("다른 라인 킬 관여", "{:.1f}", early_takedowns(True), False)]),
     ("오브젝트", [("용", "{:.1f}", challenge("dragonTakedowns"), False),
               ("바론·전령", "{:.1f}", challenge("baronTakedowns", "riftHeraldTakedowns"), False),
               ("포탑", "{:.1f}", challenge("turretTakedowns"), False)]),
     ("시야", [("분당 시야", "{:.2f}", per_minute("visionScore"), False),
             ("제어 와드", "{:.1f}", lambda p, ctx: p.get("detectorWardsPlaced"), False),
             ("와드 제거", "{:.1f}", lambda p, ctx: p.get("wardsKilled"), False)])],
]


def report_game(match, timeline, puuid):
    """한 판에서 나와 맞라이너의 값. 맞라이너를 찾을 수 없는 판은 None."""
    info = match["info"]
    people = info["participants"]
    me = next(p for p in people if p["puuid"] == puuid)
    lanes = {}
    for p in people:
        lanes.setdefault(p.get("teamPosition"), []).append(p)
    pair = lanes.get(me.get("teamPosition"), [])
    if me.get("teamPosition") not in POSITION_KO or len(pair) != 2 or pair[0]["teamId"] == pair[1]["teamId"]:
        return None
    rival = pair[0] if pair[1] is me else pair[1]
    rival_of = {me["participantId"]: rival["participantId"], rival["participantId"]: me["participantId"]}
    frames = timeline["info"]["frames"] if timeline else []
    frame15 = frame_at(frames, 15)
    ctx = {"people": people, "minutes": max(info["gameDuration"] / 60, 1), "rival_of": rival_of, "frame15": frame15,
           "early_kills": [e for f in frames for e in f.get("events", [])
                           if e.get("type") == "CHAMPION_KILL" and e["timestamp"] < 900_000]}
    values = {label: (func(me, ctx), func(rival, ctx))
              for column in REPORT_COLUMNS for _, rows in column for label, _, func, _ in rows}
    gaps = {}
    for minute in GAP_MINUTES:
        at = frame_at(frames, minute)
        if at:
            a, b = at[str(me["participantId"])], at[str(rival["participantId"])]
            gaps[minute] = [func(a) - func(b) for _, func in GAP_FIELDS]
    return {"win": bool(me["win"]), "queue": info.get("queueId"), "position": me["teamPosition"], "champion": me["championName"],
            "kda": (me["kills"], me["deaths"], me["assists"]), "minutes": ctx["minutes"],
            "end": info.get("gameEndTimestamp") or info.get("gameCreation", 0), "values": values, "gaps": gaps}


def ranked_games(puuid, cache):
    """솔랭·자랭·5인 랭크를 합친 최근 REPORT_GAMES판 (최신 경기가 앞). 다시하기는 건너뛴다."""
    ids = []
    for queue_id in RANKED_QUEUE_TYPE:
        ids += riot_get(f"/lol/match/v5/matches/by-puuid/{puuid}/ids",
                        params={"queue": queue_id, "start": 0, "count": REPORT_GAMES + 5}) or []
    ids.sort(key=lambda mid: int(mid.split("_")[1]), reverse=True)  # 경기 번호는 시간순으로 커진다
    games = []
    for mid in ids:
        if len(games) == REPORT_GAMES:
            break
        if mid not in cache:
            match = riot_get(f"/lol/match/v5/matches/{mid}")
            played = match and match["info"].get("gameDuration", 0) >= 300
            cache[mid] = (match, riot_get(f"/lol/match/v5/matches/{mid}/timeline")) if played else None
        game = report_game(*cache[mid], puuid) if cache[mid] else None
        if game:
            games.append(game)
    return games


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def render_gaps(games):
    """시간대별 맞라이너와의 격차. 이긴 판과 진 판을 나눠 그린다."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    setup_korean_font(plt)
    fig, axes = plt.subplots(1, 3, figsize=(9.44, 2.9), dpi=100, facecolor=CARD_BG)
    for i, (ax, (title, _)) in enumerate(zip(axes, GAP_FIELDS)):
        ax.axhline(0, color="#8a8a8a", linewidth=1.2)
        for win, color in ((True, QUEUE_COLORS[0]), (False, QUEUE_COLORS[1])):
            pts = []
            for minute in GAP_MINUTES:
                vals = [g["gaps"][minute][i] for g in games if g["win"] == win and minute in g["gaps"]]
                if len(vals) >= 2:  # 한 판짜리 점은 튀어서 뺀다
                    pts.append((minute, mean(vals)))
            if pts:
                ax.plot(*zip(*pts), marker="o", markersize=6, linewidth=2.4, color=color)
        ax.set_title(title, loc="left", fontsize=16, color=CARD_TEXT)
        ax.set_xticks(GAP_MINUTES[1::2], [f"{m}분" for m in GAP_MINUTES[1::2]])
        ax.yaxis.set_major_locator(plt.MaxNLocator(4, integer=True))
        ax.yaxis.set_major_formatter(lambda v, _: f"{v:+,.0f}" if v else "0")
        ax.set_xlim(3, 32)
        ax.tick_params(colors=CARD_SUB, labelsize=13, length=0)
        ax.grid(axis="y", color="#383838", linewidth=1)
        ax.set_facecolor(CARD_BG)
        ax.spines[:].set_visible(False)
    fig.tight_layout(w_pad=1.5)
    buf = BytesIO()
    fig.savefig(buf, format="png", facecolor=CARD_BG)
    plt.close(fig)
    return Image.open(buf).convert("RGB")


def count_text(items, limit):
    """[(이름, 승리 여부)] → '미드 14판 8승 · 정글 6판 3승'"""
    groups = {}
    for name, win in items:
        groups.setdefault(name, []).append(win)
    top = sorted(groups.items(), key=lambda x: -len(x[1]))[:limit]
    return " · ".join(f"{name} {len(w)}판 {sum(w)}승" for name, w in top)


def render_report(name, tier, games, champs_by_name):
    row_h, head_h, gap = 42, 50, 14
    heights = [sum(head_h + row_h * len(rows) + gap for _, rows in column) for column in REPORT_COLUMNS]
    table_top = 744
    days = [datetime.fromtimestamp(g["end"] / 1000, KST).strftime("%m/%d") for g in games]
    img, d = new_card(table_top + max(heights) + 20, f"{name} 랭크 리포트",
                      f"{tier} · 최근 {len(games)}판 ({days[-1]}~{days[0]}) · 비교 대상은 같은 판의 맞라이너")

    wins = sum(g["win"] for g in games)
    k, de, a = (sum(g["kda"][i] for g in games) for i in range(3))
    tiles = [("승률", f"{wins / len(games):.0%}"), ("전적", f"{wins}승 {len(games) - wins}패"),
             ("KDA", f"{(k + a) / max(de, 1):.2f}"), ("평균 경기 시간", f"{mean([g['minutes'] for g in games]):.0f}분")]
    tile_w = (CARD_W - 2 * CARD_PAD - 3 * 12) // 4
    for i, (label, value) in enumerate(tiles):
        x = CARD_PAD + i * (tile_w + 12)
        d.rounded_rectangle((x, 124, x + tile_w, 214), radius=12, fill=CARD_ROW)
        d.text((x + 18, 134), label, font=get_font(20), fill=CARD_SUB)
        d.text((x + 18, 162), value, font=get_font(32, True), fill=CARD_TEXT)
    champ_items = [(champs_by_name.get(g["champion"].lower(), (None, g["champion"]))[1], g["win"]) for g in games]
    for y, label, text in ((232, "랭크", count_text([(QUEUE_NAMES[g["queue"]].replace(" 랭크", ""), g["win"]) for g in games], 3)),
                           (270, "포지션", count_text([(POSITION_KO[g["position"]], g["win"]) for g in games], 3)),
                           (308, "챔피언", count_text(champ_items, 3))):
        d.text((CARD_PAD, y), label, font=get_font(22), fill=CARD_SUB)
        d.text((CARD_PAD + 90, y), fit_text(d, text, get_font(23, True), CARD_W - 2 * CARD_PAD - 90),
               font=get_font(23, True), fill=CARD_TEXT)

    d.text((CARD_PAD, 364), "시간대별 맞라이너와의 격차", font=get_font(28, True), fill=CARD_TEXT)
    for x, label, color in ((CARD_W - 270, "이긴 판", QUEUE_COLORS[0]), (CARD_W - 140, "진 판", QUEUE_COLORS[1])):
        d.rounded_rectangle((x, 378, x + 24, 384), radius=3, fill=color)
        d.text((x + 32, 381), label, font=get_font(21), fill=CARD_TEXT, anchor="lm")
    img.paste(render_gaps(games), (CARD_PAD, 412))
    for x, mark, color, text in ((CARD_PAD, "▲", QUEUE_COLORS[0], "맞라이너보다 앞섬"),
                                 (CARD_PAD + 230, "▼", BEHIND_COLOR, "맞라이너보다 뒤처짐")):
        d.text((x, 722), mark, font=get_font(17), fill=color, anchor="lm")
        d.text((x + 26, 722), text, font=get_font(20), fill=CARD_SUB, anchor="lm")

    col_w = (CARD_W - 2 * CARD_PAD - 32) // 2
    for ci, column in enumerate(REPORT_COLUMNS):
        x, y = CARD_PAD + ci * (col_w + 32), table_top
        mine_x, rival_x = x + col_w - 112, x + col_w - 12
        for title, rows in column:
            d.text((x, y + 8), title, font=get_font(26, True), fill=CARD_TEXT)
            d.text((mine_x, y + 16), "나", font=get_font(19), fill=CARD_SUB, anchor="ra")
            d.text((rival_x, y + 16), "상대", font=get_font(19), fill=CARD_SUB, anchor="ra")
            y += head_h
            d.rounded_rectangle((x, y - 4, x + col_w, y + row_h * len(rows) + 2), radius=10, fill=CARD_ROW)
            for label, fmt, _, lower_better in rows:
                pairs = [g["values"][label] for g in games]
                pairs = [p for p in pairs if None not in p]
                mine, rival = mean([p[0] for p in pairs]), mean([p[1] for p in pairs])
                mid = y + row_h // 2
                d.text((x + 14, mid), label, font=get_font(22), fill=CARD_SUB, anchor="lm")
                if mine is None:
                    d.text((mine_x, mid), "-", font=get_font(24, True), fill=CARD_TEXT, anchor="rm")
                else:
                    text = fmt.format(mine)
                    ahead = mine < rival if lower_better else mine > rival
                    d.text((mine_x, mid), text, font=get_font(24, True), fill=CARD_TEXT, anchor="rm")
                    if text != fmt.format(rival):  # 화면에 같은 숫자로 보이면 표시하지 않는다
                        d.text((mine_x - d.textlength(text, font=get_font(24, True)) - 10, mid), "▲" if ahead else "▼",
                               font=get_font(17), fill=QUEUE_COLORS[0] if ahead else BEHIND_COLOR, anchor="rm")
                    d.text((rival_x, mid), fmt.format(rival), font=get_font(22), fill=CARD_SUB, anchor="rm")
                y += row_h
            y += gap
    return png_bytes(img)


def send_reports(friends, state, champs_by_name):
    """친구마다 랭크 리포트 한 장씩. 한 명이 실패해도 나머지는 계속한다."""
    cache, skipped = {}, []

    def one(puuid, rid):
        games = ranked_games(puuid, cache)
        if len(games) < REPORT_MIN_GAMES:
            skipped.append(display_name(rid))
            return
        e = state["rank"].get(puuid, {}).get("RANKED_SOLO_5x5")
        tier = f"솔랭 {tier_text(e['tier'], e['rank'])} {e['lp']}LP" if entry_score(e) is not None else "솔랭 배치 전"
        post_webhook({"username": BOT_NAME, "content": ""},
                     image_bytes=render_report(display_name(rid), tier, games, champs_by_name), filename="report.png")
        time.sleep(1)

    for puuid, rid in friends.items():
        run_safely("랭크 리포트", one, puuid, rid)
    if skipped:
        post_webhook({"username": BOT_NAME,
                      "content": f"📈 {', '.join(skipped)} 님은 최근 랭크가 {REPORT_MIN_GAMES}판이 안 돼서 이번 리포트는 쉬어요."})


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
    # 친구가 모두 같은 팀이면 승패는 제목에 한 번만 쓴다 (아레나·상대 팀으로 만난 판은 사람마다)
    team_wins = {bool(p.get("win")) for p in info["participants"] if p["puuid"] in friends}
    same_result = queue_id != 1700 and len(team_wins) == 1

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
            highlights.append("🏆 펜타킬")
        elif p.get("quadraKills", 0) > 0:
            highlights.append("⚡ 쿼드라킬")

        if d == 0 and k + a >= 5 and minutes >= 15:
            highlights.append("🛡️ 노데스")

        prev_best = state["best_kills"].get(puuid)
        if prev_best is not None and k > prev_best and k >= BEST_KILLS_MIN:
            highlights.append(f"📈 최고 킬 경신 {prev_best}→{k}")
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

        value = f"**{k}/{d}/{a}** · KDA {kda} · CS {cs} · 딜 {dmg:,}"
        if highlights:  # `글자`는 디스코드에서 배지처럼 보인다
            value = " ".join(f"`{h}`" for h in highlights) + "\n" + value
        name = f"{display_name(rid)} · {champ_ko}"
        fields.append({"name": name if same_result else f"{result} · {name}", "value": value, "inline": False})

    desc = f"{fmt_duration(duration)} · {end_kst} 종료"
    if wins_together >= 3 and queue_id != 1700:
        desc = f"🎉 {wins_together}명이 함께 승리!\n" + desc
    elif not any_win and queue_id != 1700:
        desc = "🫂 수고했어요! 다음 판은 꼭 이길 거예요\n" + desc

    embed = {
        "title": f"{'😆' if any_win else '🥲'} {queue} {'승리' if any_win else '패배'}" if same_result else f"{queue} 결과",
        "description": desc,
        "color": 0x2ECC71 if any_win else 0x95A5A6,
        "fields": fields[:25],
    }
    if thumb:
        embed["thumbnail"] = {"url": thumb}
    return embed


# ---------------------------------------------------------------- 메인
def run_safely(label, func, *args):
    """부가 기능이 실패해도 상태는 저장되게 한다 (저장이 안 되면 같은 결과 알림이 반복됨)."""
    try:
        func(*args)
    except Exception as e:
        line = traceback.extract_tb(e.__traceback__)[-1].lineno
        print(f"::warning::{label} 실패: {type(e).__name__} ({line}번째 줄)")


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
    daily_sent, weekly_sent = send_daily_summary(state), send_weekly_report(state)

    # 7) 포지션별 지표 수집. 밀린 경기를 다 채운 순간에는 화면도 바로 갱신
    had_backlog = state.get("metrics_backlog", 0) > 0
    run_safely("지표 수집", collect_metrics, state, {m["metadata"]["matchId"]: m for m in matches})
    caught_up = had_backlog and state.get("metrics_backlog") == 0

    # 8) 티어·지표 화면 (별도 채널, 메시지 3개를 계속 수정)
    run_safely("티어 화면", update_leaderboard, friends, state, caught_up)

    # 9) 전적 분석 그림: 주간 리포트가 나간 실행(월요일) 또는 Run workflow에서 직접 고를 때
    if weekly_sent or os.environ.get("POST_ANALYSIS") == "true":
        run_safely("전적 분석", send_analysis, friends)

    save_state(state)
    if os.environ.get("POST_REPORT") == "true":  # 몇 분 걸려서 상태를 저장한 뒤에 만든다
        run_safely("랭크 리포트", send_reports, friends, state, champs_by_name)
    print(f"완료: 플레이어 {len(friends)}명 확인, 시작 알림 {starts_sent}개, 결과 알림 {results_sent}개, "
          f"승급 알림 {promos_sent}개, 요약 {daily_sent + weekly_sent}개 전송")


if __name__ == "__main__":
    main()
