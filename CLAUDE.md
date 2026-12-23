# CLAUDE.md — 롤 전적 디스코드 알림 봇

이 파일은 Claude Code가 세션을 시작할 때 자동으로 읽는 프로젝트 안내서예요.
사용자가 어떤 말로 시작하든, 아래 내용을 이미 알고 있는 상태로 바로 작업을 이어 가면 돼요.

---

## 0. 가장 중요한 규칙

1. **답변은 항상 한국어로만 한다.** 중간에 영어로 답하지 않는다. 답을 보내기 전에 한국어인지 마지막으로 확인한다. (코드, 명령어, 로그 인용은 예외)
2. **세션을 시작하면 먼저 조용히 세팅한다.** 사용자의 첫 메시지가 무엇이든 작업 전에 아래를 한 번 실행하고, 결과는 문제가 있을 때만 짧게 알린다.
   - `git pull` 로 최신 코드 받기
   - `python -m py_compile lol_notifier.py` 로 문법 확인
   - 필요한 패키지가 없으면 `pip install requests pillow matplotlib`
3. **커밋·푸시 전에는 바뀐 내용을 짧게 보여 주고 확인을 받는다.** 사용자가 "올려 줘", "푸시해 줘"라고 하면 그때 커밋하고 `main`에 푸시한다. 푸시하면 다음 cron-job 실행(최대 5분 뒤)부터 바로 적용된다.
4. **이 저장소는 공개(Public)다.** 코드, 이 파일, 커밋 메시지에 API 키, 웹후크 URL, GitHub 토큰, 친구들의 Riot ID나 디스코드 ID 같은 개인정보를 절대 적지 않는다. 그런 값은 전부 GitHub Secrets에만 있다.
5. 사용자는 코딩을 막 배우는 중이다. 설명은 쉽게, 화면에서 어디를 눌러야 하는지 구체적으로 안내한다. 코드가 담긴 사진을 보내면 바로 붙여넣을 수 있는 코드로 답한다.

---

## 1. 프로젝트 개요

- 친구 6명 정도가 쓰는 디스코드 서버에, 롤(리그 오브 레전드) 게임 시작·결과 등을 **디스코드 웹후크**로 자동 알리는 봇.
- 데이터 분석 포트폴리오 목적도 있다. 경기 데이터를 CSV로 쌓아 두고 나중에 분석한다 (예: 15분 지표로 승패 요인 로지스틱 회귀, 듀오 시너지).
- 서버(KR) 기준, 한국 시간(KST) 기준.

### 동작 구조

```
cron-job.org (5분마다)
   └─ GitHub API로 workflow_dispatch 호출 (Run workflow 버튼을 대신 누름)
        └─ GitHub Actions: .github/workflows/lol-notifier.yml
             ├─ 캐시에서 상태(state/) 복원
             ├─ python lol_notifier.py 실행 (한 번 확인하고 끝)
             └─ 성공하면 상태를 캐시에 저장
                  └─ Riot API 조회 → 디스코드 웹후크로 알림
```

- GitHub의 `schedule`(cron)도 워크플로에 남아 있지만, 이 저장소에서는 거의 실행되지 않았다. 그래서 **실제 주기 실행은 cron-job.org가 담당**한다. 둘 다 돌아도 중복 알림은 생기지 않는다.
- 실행은 매번 "그 순간 한 번 확인하고 끝나는" 방식이다. 상시 실행되는 봇이 아니다.

---

## 2. 파일

| 파일 | 역할 |
|---|---|
| `lol_notifier.py` | 봇 전체 코드 (약 1,900줄, 단일 파일) |
| `.github/workflows/lol-notifier.yml` | GitHub Actions 워크플로 |
| `test_notifier.py` | 네트워크 없이 도는 점검 (`python test_notifier.py`) |
| `CLAUDE.md` | 이 안내서 |
| `README.md` | 저장소 설명 |

`state/` 폴더는 저장소에 없다. Actions 캐시에만 있다 (아래 4번 참고).

---

## 3. 외부 서비스와 시크릿

### GitHub Secrets (Settings → Secrets and variables → Actions → Repository secrets)

| 이름 | 내용 |
|---|---|
| `RIOT_API_KEY` | Riot **개인용(Personal) API 키**. 24시간 만료 없음. Riot 개발자 포털의 "Match Notifier & Analytics" 앱 |
| `DISCORD_WEBHOOK_URL` | 알림 채널 웹후크 |
| `LEADERBOARD_WEBHOOK_URL` | 티어 현황 채널 웹후크 (없으면 리더보드 기능만 꺼짐) |
| `RIOT_PLAYERS` | `닉네임#태그=디스코드숫자ID,닉네임#태그=디스코드숫자ID,...` (`=ID`는 생략 가능, 줄바꿈·전각 쉼표·전각 ＃도 인식, 부캐는 같은 디스코드 ID로 따로 적음) |

- 시크릿 값은 GitHub에서 다시 볼 수 없다. 수정하려면 값 전체를 새로 넣어야 한다.
- 시크릿을 바꾸면 다음 실행부터 바로 적용된다. 다시 Run할 필요 없다.
- 디스코드 ID는 사용자명(예: honggildong123)이 아니라 17~19자리 숫자다. 개발자 모드 → 프로필 우클릭 → 사용자 ID 복사.

### cron-job.org

- 5분마다 `POST https://api.github.com/repos/filmlet1/lol-match-notifier/actions/workflows/lol-notifier.yml/dispatches`, body `{"ref":"main"}`
- 헤더: `Accept: application/vnd.github+json`, `Authorization: Bearer <fine-grained 토큰>`, `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`
- 토큰: GitHub fine-grained 토큰 "cron-job lol notifier". 권한은 이 저장소만, **Actions: Read and write**. **2027-12-15 만료** → 만료 전에 새로 만들어 cron-job.org의 Authorization 값만 교체.
- 응답 204 = 성공. 403 = 토큰 권한/저장소 선택 문제(실제로 한 번 겪음), 401 = 토큰 오타, 404 = URL 오타, 422 = body 문제.
- cron-job.org는 연속 실패하면 작업을 자동으로 끄고 메일을 보낸다.

### Riot API

- 호스트: `asia.api.riotgames.com` (Account-V1, Match-V5), `kr.api.riotgames.com` (Spectator-V5, League-V4, Champion-Mastery-V4)
- 개인용 키 한도: 1초 20회, 2분 100회 (지역별). 현재 사용량은 여유 있음.
- 401/403이면 디스코드에 "🔑 Riot API 키 문제" 알림을 보내고 종료한다.
- 챔피언 한국어 이름·아이콘은 Data Dragon(`ddragon.leagueoflegends.com`)에서 가져온다.

---

## 4. 상태 저장 (중요)

- 상태는 `state/state.json`, `state/matches.csv`, `state/metrics.csv`이며, **GitHub Actions 캐시**(`lol-state-<run_id>`)에 저장된다. 실행마다 가장 최근 캐시를 복원하고, 성공하면 새 키로 저장한다.
- **Actions → Management → Caches의 `lol-state-*`는 지우면 안 된다.** 지우면 친구 등록, 기준점, 연승·최고 킬·숙련도 기록, 티어 그래프 기록, 경기 데이터 CSV가 전부 사라진다.
- 다른 캐시: `noto-cjk-kr-v1`(한글 글꼴), `py-...`(파이썬 패키지). 실행 속도를 위한 것이라 지워도 다음 실행에서 다시 만들어진다.
- **실패한 실행은 상태를 저장하지 않는다.** 그래서 실패해도 알림이 사라지지 않고, 다음 성공 실행 때 나간다. (단, 친구별 최근 10판만 확인하므로 오래 고장 나 있으면 오래된 판은 빠짐)
- **실행 기록(Actions 목록)은 지워도 상관없다.** 상태는 캐시에 따로 있다.

### state.json 주요 키

`puuids`(Riot ID → PUUID), `seen`(친구별 알린 경기 ID), `announced`(시작 알림 보낸 게임 ID), `streak`, `best_kills`, `rank`(솔랭·자랭·5인 랭크 티어/LP/승패), `mastery`(챔피언별 숙련도 레벨), `tier_history`(`[시각, 솔랭점수, 자랭점수, 5인랭크점수]` 하루 한 점, 예전 기록은 더 짧음), `last_daily`, `last_weekly`, `lb_day`, `lb_messages`(리더보드 메시지 ID 3개), `rank_queues`(기준점을 잡은 랭크 큐), `metrics_backlog`(지표를 아직 못 채운 경기 수)

### 기준점(baseline) 규칙

- 친구가 **처음 등록되는 실행**에서는 최근 경기를 "이미 알린 것"으로 저장만 하고 알림을 보내지 않는다 (예전 경기 수십 개가 한꺼번에 올라오는 것 방지).
- 숙련도, 최고 킬, 티어(승급)도 처음 본 값은 기준으로만 저장하고, 그다음 변화부터 알린다.

---

## 5. 기능 목록 (lol_notifier.py)

`main()` 실행 순서:

1. **Riot ID → PUUID** (`riot_get` Account-V1, 처음 한 번만)
2. **끝난 경기 찾기**: 친구별 최근 10판 중 안 알린 경기 → 경기별 한 번만 상세 조회
3. **결과 알림** (`build_result_embed`): 같은 판 친구들은 메시지 하나로 묶고, 모두 같은 팀이면 승패는 제목에 한 번만 표시. 하이라이트는 백틱으로 감싸 배지처럼 보이게 함. 승리 😆 / 패배 🥲, 전원 패배면 "🫂 수고했어요! 다음 판은 꼭 이길 거예요", 3명 이상 함께 승리 시 "🎉 N명이 함께 승리!". 하이라이트: 펜타·쿼드라, 노데스, 최고 킬 경신(10킬 이상), 3연승 이상, 숙련도 5단위 달성(`check_mastery`). 5분 미만 다시하기 판은 생략. 보낸 경기는 `log_match`로 CSV에 기록.
4. **승급·배치 완료 알림** (`check_promotions`): 솔랭·자랭·5인 랭크 티어/디비전이 오르면 알림. **강등은 알리지 않음.**
5. **게임 시작 알림** (`check_live_games`, Spectator-V5): 같은 게임 ID면 한 번만, 같은 판 친구 전원 멘션. `LIVE_STYLE="text"`(기본, 블루팀/레드팀 2칸 임베드, 닉네임 `#태그` 생략 + `NAME_MAX`자 제한으로 정렬 유지) 또는 `"image"`(Pillow로 5vs5 그림, 투명 배경). 랭크면 평균 티어 표시. 로딩 화면이 시작돼야 잡힌다 (챔피언 선택 중엔 안 잡힘).
6. **하루 요약 / 주간 리포트** (`send_daily_summary`, `send_weekly_report`): 기준 시각 `DAY_START_HOUR=6`(KST). 매일 6시 이후 첫 실행에 "어제", 월요일 6시 이후에 "지난주". 판 수, 함께한 판 승패, 최다 딜, 최고 KDA, 펜타·쿼드라, 친구별 판 수·모스트, MVP(최다 승리), 베스트 듀오, 칭찬 타이틀(`weekly_titles`: 오브젝트 사냥꾼·시야왕·15분 부자는 같은 포지션 상대와의 차이로 정하고 앞선 사람만 받음, 간판 픽).
7. **포지션별 지표 수집** (`collect_metrics`): `matches.csv`의 협곡 경기(신속 대전 제외)마다 Match-V5 타임라인까지 조회해 `state/metrics.csv`에 저장. 예전 경기도 실행마다 최대 20판씩 최신순으로 채운다. 15분 골드·경험치·CS 차이와 시야·오브젝트 차이는 같은 포지션 상대 기준. `METRIC_FIELDS`를 바꾸면 옛 파일은 `metrics.csv.old`로 두고 전부 다시 채운다.
8. **티어·지표 화면** (`update_leaderboard`): 별도 채널에 **이미지 메시지 3개**(`tiers` 티어 표, `trend` 사람별 티어 변화, `stats` 포지션별 지표)를 올려 두고 **하루 한 번(6시 이후)** 수정. 밀린 지표를 다 채운 순간에도 한 번 갱신. 하나라도 지워지면 순서 유지를 위해 3개를 지우고 새로 올림. 포지션마다 보여 줄 지표는 `POSITION_METRICS`에서 바꾼다. 지표 표에는 순위·종합 점수를 넣지 않는다 (6번 정책).
9. **전적 분석 그림** (`send_analysis`): 월요일 주간 리포트가 나간 실행에서 쌓인 전체 기록을 분석한 그림을 전적 채널에 올림.
- 7~9번은 `run_safely`로 감싸서 실패해도 상태는 저장된다. 실패하면 Actions 실행 화면에 경고로 표시.
- **5인 랭크**: 큐 번호 710, League-V4 값 `RANKED_PREMADE_5x5`. Riot 공식 `queues.json`에는 아직 없다. 2027-01-07까지로 알려진 기간 한정 모드.

### 주요 설정값 (파일 위쪽)

`BOT_NAME`(디스코드 표시 이름, `None`이면 웹후크 설정 이름 사용), `LIVE_STYLE`, `NAME_MAX`, `STREAK_ALERT`, `BEST_KILLS_MIN`, `MASTERY_STEP`, `DAY_START_HOUR`, `HISTORY_DAYS`, `QUEUE_NAMES`

- 봇 프로필 사진은 코드에서 지정하지 않는다 → 디스코드 웹후크 설정의 사진이 쓰인다.
- `BOT_NAME`을 바꾸면 워크플로의 웹후크 테스트 단계 `username`도 같이 바꾼다.

### 워크플로 수동 실행 옵션 (Run workflow 창)

- `test_webhook`: 디스코드에 연결 테스트 메시지 전송
- `post_analysis`: 쌓인 전적을 분석한 그림을 전적 채널에 바로 한 번 올림 (월요일 자동 전송과 별개)
- `post_report`: 친구마다 **가장 많이 가는 라인 하나**의 최근 랭크(솔랭·자랭·5인 랭크 합산) 20판 리포트를 전적 채널에 올림 (`send_reports`). 그림 2장: 요약(챔피언 초상화 포함), 상세 지표. 지표는 `REPORT_SECTIONS`에서 바꾼다. 한타·로밍·갱킹은 타임라인으로 직접 정한 기준이라 전적 사이트 값과 다를 수 있다. 비교 대상은 같은 판의 맞라이너이고 앞서면 파란 ▲, 뒤처지면 빨간 ▼ (개선용으로 사용자가 요청). 경기당 API 2회라 2분에 100회 한도에 걸려 10분쯤 걸리고, 그동안 5분 주기 실행은 기다린다.
- `export_data`: `state/`의 CSV 2개(`matches.csv`, `metrics.csv`)를 Artifacts(`match-data`, 7일 보관)로 내려받기 (엑셀 한글 깨짐 방지를 위해 utf-8-sig)

---

## 6. Riot 정책 (반드시 지킬 것)

개인용 키 신청서에 아래 내용을 약속했다. 새 기능도 이 범위를 지킨다.

- **플레이어를 망신 주는 기능 금지.** 연패 경보, 놀리는 멘트, 꼴등 발표, 최저 순위 강조 등. **칭찬·축하는 허용.** 패배는 담담하게 결과만 + 위로 문구.
- **공식 랭크를 대신하는 자체 실력 점수(MMR/ELO 계산기) 금지.** 공식 티어를 높은 순으로 나열하는 리더보드는 괜찮다.
- 문서화되지 않은 경로(롤 클라이언트 LCU API, 전적 사이트 크롤링 등) 사용 금지. 공식 Riot API만 사용.
- Riot 공식 로고 사용 금지 (챔피언 아이콘 등 게임 내 아트는 허용).
- API 키를 코드에 넣지 않는다. 결과는 친구 서버와 정적 분석 글(GitHub/블로그)로만 공유. 공개 조회 서비스(전적 검색 사이트 등)를 만들면 개인용 키로는 안 되고 프로덕션 키가 필요하다.
- 발로란트는 개인용 키를 주지 않는다.

---

## 7. 자주 헷갈렸던 것 (실제로 겪은 문제)

- **Re-run jobs는 실패 당시의 옛 코드로 다시 돈다.** 코드를 고친 뒤에는 반드시 워크플로 목록 화면의 **Run workflow**로 새로 실행한다.
- **exit code 2** = 파이썬 파일을 못 찾음 (파일 이름·위치 문제). **exit code 1** = 파이썬 에러 (예: `pillow` 미설치로 `ModuleNotFoundError`).
- 로그에 `플레이어 0명 확인` + `[경고]` 없음 = `RIOT_PLAYERS` 시크릿이 비었거나 이름이 틀림/다른 곳(Variables, Codespaces, 다른 저장소)에 넣음.
- Node.js 20 deprecated 경고는 무시해도 됨.
- 첫 실행(기준점)에서 알림이 안 오는 건 정상.
- 결과 알림은 게임 종료 후 Riot 기록 반영(1~3분) + 다음 실행까지 기다려야 해서 보통 몇 분 뒤에 온다.
- 디스코드 임베드 안 이미지는 작게 보인다 → 큰 그래프는 임베드 밖 별도 메시지로 올린다.
- 카카오톡 단톡방으로 보내는 공식 API는 없다. "나에게 보내기"만 가능 (토큰 갱신 필요).

---

## 8. 앞으로 해 볼 만한 것 (아직 안 함)

- 게임 시작 알림의 챔피언 아이콘: 디스코드 애플리케이션 이모지(봇 앱, 최대 2,000개) 방식 검토
- 포트폴리오: 쌓인 `metrics.csv`의 15분 지표로 로지스틱 회귀 분석, 듀오 시너지(표본이 작으니 베이지안 추정)
- 카카오톡 "나에게 보내기" 개인 알림
- 롤 외 기능: 배그 전적(공식 API), 에픽·스팀 무료 게임 알림 등
