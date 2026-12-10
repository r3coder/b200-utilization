"""
B200 GPU 클러스터 사용 현황 패널.

- Grafana(Prometheus 프록시)에서 현재 GPU를 점유 중인 파드를 읽어 job 단위로 묶는다.
- 종료 예정시각은 웹페이지에서 사람이 입력 (data/gpu_state.json 에 저장).
- 종료 예정시각이 없는 job은 시작 후 5·10·30·60분, 이후 1시간마다 해당 사용자에게 슬랙 DM (/userset 으로 닉네임 등록한 사람, 사용자별로 모아서 한 통).
- /gpualert(등록자 전용 토글): 빈 GPU가 3분 넘게 그대로면 DM. 채팅창(예전 메모판 자리)은 /gpu/api/chat 로 실시간 공유.
- 페이지는 비밀번호(GPU_PANEL_PASSWORD)로 보호, 한 번 입력하면 브라우저 쿠키로 유지.

app.py 에서 `gpu_panel.init_app(app)` 으로 /gpu/ 아래에 붙는다. 다른 Flask 앱에도 같은 방식으로 붙일 수 있다.
"""
import hashlib
import hmac
import shutil
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from flask import Blueprint, jsonify, make_response, redirect, request, send_from_directory

log = logging.getLogger("gpu_panel")

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.getenv("GPU_DATA_DIR") or BASE_DIR / "data")  # 테스트는 GPU_DATA_DIR 로 다른 폴더를 써서 실제 데이터를 건드리지 않는다
STATE_FILE = DATA_DIR / "gpu_state.json"
USERS_FILE = DATA_DIR / "gpu_users.json"  # {"닉네임": "슬랙 사용자 ID"} — /userset 으로 각자 등록
ALERTS_FILE = DATA_DIR / "gpu_alerts.json"  # /gpualert 켠 사람들 {slack_id: {"name", "since"}}
MEMO_FILE = DATA_DIR / "gpu_memo.json"      # (예전) 메모판 내용 — 채팅으로 바뀐 뒤엔 화면에서 안 쓰지만 데이터는 보존
CHAT_FILE = DATA_DIR / "gpu_chat.json"      # 채팅 기록 {"seq": 마지막 번호, "msgs": [{id, ts, nick, text}]}
SECRET_FILE = DATA_DIR / "gpu_secret"      # 로그인 쿠키 서명용 (최초 1회 자동 생성)

GRAFANA_BASE = os.getenv("GRAFANA_BASE", "").rstrip("/")
GRAFANA_USER = os.getenv("GRAFANA_USER", "")
GRAFANA_PASS = os.getenv("GRAFANA_PASS", "")
NAMESPACE = os.getenv("GPU_NAMESPACE") or GRAFANA_USER
PROM_UID = os.getenv("GPU_PROM_UID", "")  # Grafana 의 Prometheus 데이터소스 UID
POLL_SECONDS = int(os.getenv("GPU_POLL_SECONDS", "60"))
PANEL_URL = os.getenv("GPU_PANEL_URL", "")
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")
PANEL_PASSWORD = os.getenv("GPU_PANEL_PASSWORD", "")
COOKIE_NAME = "gpu_auth"
COOKIE_MAX_AGE = 400 * 86400  # 브라우저가 허용하는 최대치 — 사실상 "1회만 입력"
MAX_NICKNAMES = 5
ALERT_AFTER = int(os.getenv("GPU_ALERT_MINUTES", "3")) * 60  # GPU가 이만큼 계속 비어 있으면 알림
MEMO_MAX = 20000
# Notebook 종료 권고: 노트북이 켜져 있는데 같은 유저명의 GPU 작업이 최근 NB_IDLE_HOURS 시간 동안 없으면 권고
NB_IDLE_HOURS = int(os.getenv("GPU_NOTEBOOK_IDLE_HOURS", "72"))
NB_REFRESH = 300  # 5분마다 갱신
# 유휴 의심: 최근 IDLE_MINUTES 분 평균 GPU utilization 이 IDLE_UTIL% 이하면 메인 화면에 빨간 빗금
IDLE_UTIL = float(os.getenv("GPU_IDLE_UTIL", "10"))
IDLE_MINUTES = int(os.getenv("GPU_IDLE_MINUTES", "60"))
# 메모리 낭비 의심: 최근 IDLE_MINUTES 분 평균 GPU 메모리 사용량(GPU 1장당)이 LOWMEM_GB 미만이면 노란 빗금
LOWMEM_GB = float(os.getenv("GPU_LOWMEM_GB", "20"))
# 업무 시간(KST) HOG_START~HOG_END 시에 한 사람이 GPU 를 HOG_MAX 장 초과해서 쓰면 그 사람의 job 에 빨간 빗금
HOG_START = int(os.getenv("GPU_HOG_START", "10"))
HOG_END = int(os.getenv("GPU_HOG_END", "18"))
HOG_MAX = int(os.getenv("GPU_HOG_MAX", "4"))
# 같은 사람의 서로 다른 유저명 묶음 (예: 노트북 alice2-0 = job alice-...). "a=b,c=d=e" 형식, /userset 없이 고정으로 적용
def _parse_aliases(raw: str) -> list:
    return [{x.strip() for x in grp.split("=") if x.strip()} for grp in raw.split(",") if "=" in grp]


NAME_ALIASES = _parse_aliases(os.getenv("GPU_NAME_ALIASES", ""))
NB_EXCLUDE = {x.strip() for x in os.getenv("GPU_NOTEBOOK_EXCLUDE", "").split(",") if x.strip()}  # 권고 제외(관리용/에이전트 접속용 노트북의 유저명)
# GPU 서빙 파드에 요청만 보내는 CPU 파드 묶음. "클라이언트 접두사=서버 접두사", 쉼표로 여러 개.
# 클라이언트 파드의 CPU는 '기타'로 빼지 않고, 지금 떠 있는 서버 파드 수로 똑같이 나눠 각 서버 쪽에 더해서 보여준다.
CPU_CLIENTS = [tuple(x.strip() for x in grp.split("=", 1))
               for grp in os.getenv("GPU_CPU_CLIENTS", "").split(",") if "=" in grp]
# 종료 예정시각을 입력하지 않은 job에 대한 DM 일정: job이 처음 보인 뒤 N분 시점에 각 1회, 마지막 값 이후엔 REPEAT 분마다
REMIND_MINUTES = [int(x) for x in os.getenv("GPU_REMIND_MINUTES", "5,10,30,60").split(",")]
REMIND_REPEAT_MINUTES = int(os.getenv("GPU_REMIND_REPEAT_MINUTES", "60"))
FALLBACK_CHANNEL = os.getenv("GPU_FALLBACK_CHANNEL", "")  # 매핑 없는 사용자 알림용(선택)
GPU_MEM_BYTES = 180 * 1024 ** 3  # B200 1장 = 180GiB (대시보드의 quota 환산 기준과 동일)
# GPU 사용량 랭킹: 비용 환산 기준(일반적인 B200 온디맨드 단가, 필요하면 .env 로 조정)
PRICE_USD_PER_GPU_HOUR = float(os.getenv("GPU_PRICE_USD_PER_HOUR", "3.5"))  # B200 16장 통째(예약/장기) 대여 기준 단가
KRW_PER_USD = float(os.getenv("GPU_KRW_PER_USD", "1400"))
SCRAPE_SECONDS = int(os.getenv("GPU_SCRAPE_SECONDS", "30"))  # DCGM 수집 주기(샘플 1개 = GPU 1장을 이 시간만큼 점유)
# 랭킹에 항상 포함할 기본 사용자(유저명). /userset 으로 등록한 닉네임은 여기에 더해진다
RANK_USERS = {x.strip() for x in os.getenv("GPU_RANK_USERS", "").split(",") if x.strip()}
# 등록되지 않은 이름의 non-Notebook 사용량을 합산할 이름
RANK_FALLBACK = os.getenv("GPU_RANK_FALLBACK", "others").strip() or "others"
RANK_REFRESH = 30 * 60
RANK_HISTORY_DAYS = 180  # Prometheus 조회/보존 한계(이보다 길면 400) — 남아 있는 데이터 전부 = "역대"
KST = timezone(timedelta(hours=9))
FORGET_AFTER = 15 * 60  # 이만큼 안 보이면 상태에서 제거

bp = Blueprint("gpu_panel", __name__, url_prefix="/gpu")

_lock = threading.Lock()
_state = {"seeded": False, "jobs": {}}
_idle_cache = {"at": 0, "sum": {}, "cnt": {}, "msum": {}, "mcnt": {}}  # 파드별 최근 IDLE_MINUTES 분 평균 사용률의 GPU별 합(%)과 GPU 수 — 5분마다 갱신
_nb_cache = {"at": 0, "data": {"window_h": NB_IDLE_HOURS, "total": 0, "flagged": []}}
_snapshot = {"updated": None, "error": "아직 조회 전", "total": 0, "jobs": [],
             "waiting": {"pending": [], "cronjobs": []}, "cpu": {"total": 0, "owners": {}}}


# ---------------------------------------------------------------- state
def _load_state():
    _state.update(_read_json(STATE_FILE, {}))
    # 서버가 꺼져 있던 시간은 '안 보인 시간'으로 치지 않는다 — 재부팅 직후 15분 동안은 기록을 지우지 않음
    now = int(time.time())
    for rec in _state["jobs"].values():
        rec["last_seen"] = now


def _save_state():
    _write_json(STATE_FILE, _state)


def _load_users() -> dict:
    return _read_json(USERS_FILE, {})


def _write_json(path: Path, obj):
    """전원이 갑자기 꺼져도 데이터가 남도록: 임시 파일에 쓰고 디스크에 강제 반영(fsync)한 뒤 교체하고,
    교체 전 정상 파일은 .bak 으로 보관한다. (읽기 쪽은 본 파일이 깨졌을 때 .bak 으로 복구)"""
    DATA_DIR.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    if path.exists() and path.stat().st_size > 0:
        shutil.copy2(path, path.with_suffix(".bak"))
    tmp.replace(path)
    dfd = os.open(DATA_DIR, os.O_RDONLY)  # 이름 교체(rename)도 디스크에 반영
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _read_json(path: Path, default):
    """본 파일 → 깨졌으면 .bak → 없으면 default. 파일이 아예 없으면 조용히 default."""
    for candidate in (path, path.with_suffix(".bak")):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if candidate != path:
                log.warning("%s 가 깨져 있어 백업(%s)에서 복구함", path.name, candidate.name)
            return data
        except FileNotFoundError:
            continue
        except Exception:
            log.exception("%s 읽기 실패", candidate.name)
    return default


def _save_users(users: dict):
    _write_json(USERS_FILE, users)


def _load_alerts() -> dict:
    return _read_json(ALERTS_FILE, {})


_alerts_lock = threading.Lock()


def gpualert(user_id: str, user_name: str, text: str) -> str:
    """/gpualert 처리. 인자 없음=토글, on/off=명시, status=현재 상태."""
    arg = (text or "").strip().lower()
    if user_id not in _load_users().values():
        return (":warning: `/gpualert` 는 B200 닉네임을 등록한 사람만 쓸 수 있어요.\n"
                "먼저 `/userset 닉네임` 으로 등록해 주세요. (닉네임 = job 이름의 첫 단어, 예: `alice-task-1` → `alice`)")
    with _alerts_lock:
        alerts = _load_alerts()
        on = user_id in alerts
        if arg in ("status", "상태"):
            return (":bell: GPU 빈자리 알림이 *켜져* 있어요." if on else ":no_bell: GPU 빈자리 알림이 *꺼져* 있어요.") \
                + "\n`/gpualert` 로 켜고 끌 수 있어요."
        want = True if arg in ("on", "켜기") else False if arg in ("off", "끄기") else not on
        if want:
            alerts[user_id] = {"name": user_name or user_id, "since": int(time.time())}
        else:
            alerts.pop(user_id, None)
        _write_json(ALERTS_FILE, alerts)
    if want:
        mins = ALERT_AFTER // 60
        return (f":bell: 알림을 *켰어요*. GPU가 비고 {mins}분이 지나도 아무도 안 쓰고 있으면 DM으로 알려드릴게요.\n"
                f"다시 `/gpualert` 를 치면 꺼져요. 현황: <{PANEL_URL}|GPU 패널>")
    return ":no_bell: 알림을 *껐어요*. 다시 켜려면 `/gpualert`"


_free_track = {"since": None, "last": 0, "alerted": False}  # 폴링 스레드에서만 접근


def _free_alert_due(free: int, now: int) -> bool:
    """빈 GPU가 생긴 뒤 ALERT_AFTER 초가 지나도 계속 비어 있으면 True (한 번의 '빈 구간'당 한 번만)."""
    t = _free_track
    if free <= 0:
        t.update(since=None, last=0, alerted=False)
        return False
    if t["since"] is None or free > t["last"]:   # 새로 비었거나 더 비게 됨 → 새 구간
        t.update(since=now, alerted=False)
    t["last"] = free
    return not t["alerted"] and now - t["since"] >= ALERT_AFTER


def notify_free(free: int, cpu_free: float):
    with _alerts_lock:
        alerts = _load_alerts()
    if not alerts:
        return
    if not SLACK_BOT_TOKEN:
        _warn_once("token", "SLACK_BOT_TOKEN 없음 — 슬랙 알림 건너뜀")
        return
    text = (f":zap: GPU *{free}장*이 {ALERT_AFTER // 60}분 넘게 비어 있어요 (남는 CPU {cpu_free:.0f}코어).\n"
            f"쓰실 분은 패널 메모판에 \"내가 쓸게요\"라고 적어주세요 → <{PANEL_URL}|GPU 패널 열기>")
    for uid in alerts:
        try:
            res = _slack("chat.postMessage", channel=uid, text=text)
            if not res.get("ok"):
                log.warning("빈자리 알림 전송 실패(%s): %s", uid, res.get("error"))
        except Exception:
            log.exception("빈자리 알림 예외 (%s)", uid)


# ---------------------------------------------------------------- 메모판 (실시간 공유)
def _diff(a: str, b: str):
    """a→b 를 한 구간 교체(공통 앞/뒤 제외)로 표현: (시작, 지울 길이, 넣을 문자열)."""
    m = min(len(a), len(b))
    p = 0
    while p < m and a[p] == b[p]:
        p += 1
    q = 0
    while q < m - p and a[-1 - q] == b[-1 - q]:
        q += 1
    return p, len(a) - p - q, b[p:len(b) - q]


def merge3(base: str, local: str, remote: str) -> str:
    """base에서 갈라진 두 수정(local, remote)을 합친다. 서로 다른 자리면 둘 다 반영,
    같은 자리를 동시에 고치면 remote가 이긴다. (static/gpu.html 의 merge3 와 같은 규칙)"""
    lp, ld, li = _diff(base, local)
    rp, rd, ri = _diff(base, remote)
    if not ld and not li:
        return remote
    if not rd and not ri:
        return local
    if lp + ld <= rp:
        return base[:lp] + li + base[lp + ld:rp] + ri + base[rp + rd:]
    if rp + rd <= lp:
        return base[:rp] + ri + base[rp + rd:lp] + li + base[lp + ld:]
    return remote


_memo_lock = threading.Lock()
_memo = {"version": 0, "text": "", "history": {}}  # history: 최근 버전 → 본문 (base 복원용)


def _load_memo():
    d = _read_json(MEMO_FILE, None)
    if d:
        try:
            _memo["version"], _memo["text"] = int(d["version"]), str(d["text"])
        except Exception:
            log.exception("gpu_memo.json 형식 오류 — 빈 메모로 시작")
    _memo["history"] = {_memo["version"]: _memo["text"]}


def memo_update(base_version: int, text: str) -> dict:
    """클라이언트가 base_version 을 보고 편집한 전체 text 를 현재 본문에 합쳐 반영."""
    with _memo_lock:
        base = _memo["history"].get(base_version, _memo["text"])
        merged = merge3(base, text, _memo["text"])[:MEMO_MAX]
        if merged != _memo["text"]:
            _memo["version"] += 1
            _memo["text"] = merged
            _memo["history"][_memo["version"]] = merged
            for v in [v for v in _memo["history"] if v < _memo["version"] - 200]:
                del _memo["history"][v]
            _write_json(MEMO_FILE, {"version": _memo["version"], "text": merged})
        return {"version": _memo["version"], "text": _memo["text"]}


# ---------------------------------------------------------------- 채팅 (IRC 스타일: 닉네임 + 메시지)
CHAT_KEEP = 300          # 서버에 남겨 두는 최근 메시지 수
CHAT_NICK_MAX = 20
CHAT_TEXT_MAX = 500
CHAT_RATE = (8, 10)      # IP 당 10초에 8개까지
_chat_lock = threading.Lock()
_chat = {"seq": 0, "msgs": []}
_chat_rate = {}          # ip -> 최근 전송 시각들
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")


def _load_chat():
    d = _read_json(CHAT_FILE, None)
    if d:
        try:
            _chat["seq"], _chat["msgs"] = int(d["seq"]), list(d["msgs"])[-CHAT_KEEP:]
        except Exception:
            log.exception("gpu_chat.json 형식 오류 — 빈 채팅으로 시작")


def chat_post(nick: str, text: str, ip: str):
    """(메시지, None) 또는 (None, 오류문구, 상태코드). 화면에는 textContent 로만 넣으므로 HTML 이스케이프는 따로 안 한다."""
    nick = _CTRL_RE.sub(" ", nick).strip()[:CHAT_NICK_MAX].strip()
    text = _CTRL_RE.sub(" ", text).strip()
    if not nick:
        return None, "닉네임을 입력해 주세요.", 400
    if not text or len(text) > CHAT_TEXT_MAX:
        return None, f"메시지는 1~{CHAT_TEXT_MAX}자로 써 주세요.", 400
    now = time.time()
    with _chat_lock:
        recent = [t for t in _chat_rate.get(ip, []) if now - t < CHAT_RATE[1]]
        if len(recent) >= CHAT_RATE[0]:
            return None, "너무 빨라요. 잠시 후 다시 보내 주세요.", 429
        _chat_rate[ip] = recent + [now]
        _chat["seq"] += 1
        msg = {"id": _chat["seq"], "ts": int(now), "nick": nick, "text": text}
        _chat["msgs"] = (_chat["msgs"] + [msg])[-CHAT_KEEP:]
        _write_json(CHAT_FILE, {"seq": _chat["seq"], "msgs": _chat["msgs"]})
    return msg, None, 200


_users_lock = threading.Lock()
_NICK_RE = re.compile(r"^[a-z0-9]{1,30}$")


def userset(slack_user_id: str, text: str) -> str:
    """/userset 처리. 인자 없음=조회, `clear`=내 등록 삭제, 그 외=닉네임(들)로 교체 등록."""
    words = [w.lower() for w in re.split(r"[\s,]+", (text or "").strip()) if w]
    with _users_lock:
        users = _load_users()
        mine = sorted(n for n, uid in users.items() if uid == slack_user_id)
        if not words:
            if not mine:
                return ("등록된 B200 닉네임이 없어요. `/userset 닉네임` 으로 등록해 주세요.\n"
                        "닉네임 = job/노트북 이름의 첫 단어 (예: `alice-task-1` → `alice`). 노트북 이름과 job 이름이 다르면 공백으로 둘 다 등록하세요 (예: `/userset bob bob-devics`)")
            return f"현재 등록된 닉네임: {', '.join(f'`{n}`' for n in mine)}\n바꾸려면 `/userset 새닉네임`, 지우려면 `/userset clear`"
        if words == ["clear"]:
            for n in mine:
                del users[n]
            _save_users(users)
            with _alerts_lock:   # 등록이 없으면 /gpualert 도 쓸 수 없으니 같이 끈다
                alerts = _load_alerts()
                if alerts.pop(slack_user_id, None) is not None:
                    _write_json(ALERTS_FILE, alerts)
            return "등록을 삭제했어요. 더 이상 DM 알림이 가지 않아요."
        if len(words) > MAX_NICKNAMES:
            return f":warning: 닉네임은 최대 {MAX_NICKNAMES}개까지 등록할 수 있어요."
        bad = [w for w in words if not _NICK_RE.match(w)]
        if bad:
            return f":warning: 닉네임은 영문 소문자/숫자만 가능해요 (job 이름의 첫 단어): {', '.join(bad)}"
        taken = [w for w in words if users.get(w, slack_user_id) != slack_user_id]
        if taken:
            return f":warning: 이미 다른 사람이 등록한 닉네임이에요: {', '.join(taken)}"
        for n in mine:
            del users[n]
        for w in words:
            users[w] = slack_user_id
        _save_users(users)
    return (f":white_check_mark: 등록 완료: {', '.join(f'`{w}`' for w in words)}\n"
            "이제 이 닉네임으로 새 job이 시작되면 종료 예정시각 입력 안내 DM을 보내드려요.")


# ---------------------------------------------------------------- grafana
def _prom(query: str, at: int = None, timeout: int = 20) -> list:
    params = {"query": query}
    if at is not None:
        params["time"] = at
    r = requests.get(
        f"{GRAFANA_BASE}/api/datasources/proxy/uid/{PROM_UID}/api/v1/query",
        params=params,
        auth=(GRAFANA_USER, GRAFANA_PASS),
        timeout=timeout,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("status") != "success":
        raise RuntimeError(f"prometheus: {body.get('error')}")
    return body["data"]["result"]


def _prom_range(query: str, start: int, end: int, step: int, timeout: int = 60) -> list:
    r = requests.get(
        f"{GRAFANA_BASE}/api/datasources/proxy/uid/{PROM_UID}/api/v1/query_range",
        params={"query": query, "start": start, "end": end, "step": step},
        auth=(GRAFANA_USER, GRAFANA_PASS),
        timeout=timeout,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("status") != "success":
        raise RuntimeError(f"prometheus: {body.get('error')}")
    return body["data"]["result"]


_hist_cache = {}  # (start, end, step) -> (계산 시각, 결과)
HIST_MAX_DAYS = 31
HIST_MAX_FRAMES = 400    # step 을 지정하지 않았을 때 자동으로 맞추는 프레임 수
HIST_HARD_FRAMES = 3000  # step 을 지정해도 넘을 수 없는 프레임 수


def fetch_history(start: int, end: int, step: int = None) -> dict:
    """지도 타임랩스용: [start, end] 구간을 step 간격으로, 유저별 (GPU 장수, 평균 util%, GPU별 util%) 프레임.
    frames[i][u] = [gpus, 평균 util%, [GPU별 util%]] — users[u] 의 i번째 시각 값."""
    now = int(time.time())
    end = min(end, now)
    start = min(max(start, end - HIST_MAX_DAYS * 86400), end - 3600)  # 최소 1시간, 최대 31일
    if step:  # 직접 지정(초): 최소 1분, 프레임이 너무 많아지면 1분 단위로 올려서 제한 안에 맞춘다
        step = max(int(step), 60)
        step = max(step, 60 * -(-(end - start) // (60 * HIST_HARD_FRAMES)))
    else:
        step = 300 * max(1, -(-(end - start) // (300 * HIST_MAX_FRAMES)))  # 5분의 배수, 프레임 수 400 이하
    end -= end % step
    start -= start % step
    hit = _hist_cache.get((start, end, step))
    if hit and now - hit[0] < 300:
        return hit[1]
    ns = NAMESPACE
    key = lambda m: (m.get("pod", ""), m.get("Hostname", ""), m.get("gpu", ""))
    gp = {}  # (pod, 호스트, GPU 번호) -> {ts: 1}   GPU 1장 = 시계열 1개
    for s in _prom_range(f'DCGM_FI_DEV_FB_USED{{namespace="{ns}"}}', start, end, step):
        gp[key(s["metric"])] = {int(t) for t, v in s["values"]}
    ut = {}
    for s in _prom_range(f'DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{ns}"}}', start, end, step):
        ut[key(s["metric"])] = {int(t): float(v) for t, v in s["values"]}
    owners = {k[0].split("-")[0] for k in gp} - NB_EXCLUDE
    canon = _canon_names(owners)
    names = sorted(set(canon.values()))
    idx = {n: i for i, n in enumerate(names)}
    ts = list(range(start, end + 1, step))
    frames = [[[] for _ in names] for _ in ts]  # frames[i][u] = [(정렬키, util%)...]
    for k in sorted(gp):
        o = k[0].split("-")[0]
        if o in NB_EXCLUDE:
            continue
        u = idx[canon[o]]
        for i, t in enumerate(ts):
            if t in gp[k]:
                frames[i][u].append(round(ut.get(k, {}).get(t, 0.0) * 100))
    # [GPU 장수, 평균 util%, [GPU별 util%]]
    out = [[[len(g), round(sum(g) / len(g)) if g else 0, g] for g in fr] for fr in frames]
    total = max([sum(c[0] for c in fr) for fr in out] + [16])
    res = {"start": start, "step": step, "end": end, "users": names, "frames": out, "total": total}
    _hist_cache[(start, end, step)] = (now, res)
    return res


_NODE_SUFFIX = re.compile(r"-node-\d+-\d+-[a-z0-9]{5}$")  # TrainJob 파드
_HASH_SUFFIX = re.compile(r"-[a-z0-9]{5}$")               # Job/Deployment 파드
_INDEX_SUFFIX = re.compile(r"-\d+$")                      # StatefulSet(-0) / 병렬 인덱스(-1, -2 ...)


def _base_name(pod: str) -> str:
    for rx in (_NODE_SUFFIX, _HASH_SUFFIX, _INDEX_SUFFIX):
        stripped = rx.sub("", pod)
        if stripped != pod:
            return stripped
    return pod


def _group_jobs(pods: list) -> dict:
    """파드 목록 → job 딕셔너리. 같은 이름에 -0, -1 ... 인덱스만 다른 파드는 하나로 합친다."""
    for p in pods:
        p["base"] = _base_name(p["pod"])
    by_stem = {}
    for p in pods:
        by_stem.setdefault(_INDEX_SUFFIX.sub("", p["base"]), set()).add(p["base"])
    jobs = {}
    for p in pods:
        stem = _INDEX_SUFFIX.sub("", p["base"])
        name = stem if len(by_stem[stem]) > 1 else p["base"]
        job = jobs.setdefault(name, {
            "name": name, "owner": name.split("-")[0],
            "types": set(), "gpus": 0, "nodes": set(), "started": None, "pods": [], "cpus": [], "util": None, "_uw": 0.0, "vram": None,
            "cpu_shared": {},
        })
        for k, v in (p.get("cpu_shared") or {}).items():  # CPU 칸에 더해진 클라이언트 파드 몫 (툴팁용)
            job["cpu_shared"][k] = job["cpu_shared"].get(k, 0.0) + v
        job["types"].add(p["type"])
        job["gpus"] += p["gpus"]
        if p["util"] is not None:  # GPU 수로 가중한 평균을 내기 위해 누적
            job["util"] = (job["util"] or 0.0) + p["util"] * p["gpus"]
            job["_uw"] += p["gpus"]
        if p.get("vram") is not None:  # 지금 쓰고 있는 GPU 메모리(GiB) 합
            job["vram"] = (job["vram"] or 0.0) + p["vram"]
        job["nodes"].add(p["node"])
        job["pods"].append(p["pod"])
        if p["cpus"] is not None:
            job["cpus"].append(p["cpus"])  # 파드별 CPU 코어 수
        if p["started"] and (job["started"] is None or p["started"] < job["started"]):
            job["started"] = p["started"]
    for j in jobs.values():
        j["types"] = sorted(j["types"])
        j["nodes"] = sorted(j["nodes"])
        j["cpus"] = sorted(j["cpus"])
        j["util"] = round(j["util"] / j["_uw"], 1) if j["_uw"] else None  # 최근 5분 평균 GPU 사용률(%)
        del j["_uw"]
    return jobs


def _client_cpu_shares(kind: str) -> tuple:
    """CPU_CLIENTS 클라이언트 파드의 CPU(kind = limits 또는 requests, 실행 중 컨테이너만)를 서버 파드 수로 나눈 몫.
    ({서버 파드: {클라이언트 접두사: 코어}}, 나눠 준 클라이언트 파드 이름 집합). 서버 파드가 없으면 나누지 않는다."""
    if not CPU_CLIENTS:
        return {}, set()
    ns = NAMESPACE
    cores = {s["metric"]["pod"]: float(s["value"][1])
             for s in _prom(f'sum by (pod) (kube_pod_container_resource_{kind}{{namespace="{ns}",resource="cpu"}}'
                            f' and on (namespace, pod, container) kube_pod_container_status_running == 1)')}
    shares, clients = {}, set()
    for client, server in CPU_CLIENTS:
        servers = [p for p in cores if p.startswith(server)]
        mine = [p for p in cores if p.startswith(client)]
        if not servers or not mine:
            continue
        each = sum(cores[p] for p in mine) / len(servers)
        for p in servers:
            shares.setdefault(p, {})[client] = shares.get(p, {}).get(client, 0.0) + each
        clients.update(mine)
    return shares, clients


def fetch_cluster() -> tuple:
    """(total_gpus, {job_name: job}) — 현재 GPU를 점유 중인 job만."""
    ns = NAMESPACE
    limit = _prom(f'max(k8s_gpu_memory_quota_limit{{namespace="{ns}"}})')
    total = round(float(limit[0]["value"][1]) / GPU_MEM_BYTES) if limit else 0

    per_pod = {}
    for s in _prom(f'count by (pod, Hostname) (DCGM_FI_DEV_FB_USED{{namespace="{ns}"}})'):
        m = s["metric"]
        per_pod[m["pod"]] = {"pod": m["pod"], "node": m.get("Hostname", "?"),
                             "gpus": int(float(s["value"][1])), "type": "none", "started": None, "cpus": None, "util": None, "vram": None}
    if not per_pod:
        return total, {}

    names = "|".join(per_pod)  # 파드 이름은 DNS 안전 문자뿐이라 정규식 이스케이프 불필요
    for s in _prom(f'pod_meta{{namespace="{ns}",name=~"{names}"}}'):
        pod = per_pod.get(s["metric"].get("name"))
        if pod:
            pod["type"] = s["metric"].get("pod_type", "none")  # TrainJob / KServe / Notebook / none
    for s in _prom(f'kube_pod_start_time{{namespace="{ns}",pod=~"{names}"}}'):
        pod = per_pod.get(s["metric"].get("pod"))
        if pod:
            pod["started"] = int(float(s["value"][1]))
    for s in _prom(f'sum by (pod) (kube_pod_container_resource_requests{{namespace="{ns}",resource="cpu",pod=~"{names}"}})'
                   f' or sum by (pod) (kube_pod_container_resource_limits{{namespace="{ns}",resource="cpu",pod=~"{names}"}})'):
        pod = per_pod.get(s["metric"].get("pod"))
        if pod:
            pod["cpus"] = float(s["value"][1])
    try:  # 요청만 보내는 CPU 파드(CPU_CLIENTS)의 몫을 서버 파드 CPU에 더함 — 실패해도 나머지 화면은 그대로
        for name, add in _client_cpu_shares("requests")[0].items():
            pod = per_pod.get(name)
            if pod:
                pod["cpus"] = (pod["cpus"] or 0.0) + sum(add.values())
                pod["cpu_shared"] = add
    except Exception:
        log.exception("클라이언트 CPU 몫 조회 실패")
    try:  # 지금 쓰는 GPU 메모리(DCGM 은 MiB) — 파드별 합. 실패해도 나머지 화면은 그대로
        for s in _prom(f'sum by (pod) (DCGM_FI_DEV_FB_USED{{namespace="{ns}",pod=~"{names}"}})'):
            pod = per_pod.get(s["metric"].get("pod"))
            if pod:
                pod["vram"] = float(s["value"][1]) / 1024
    except Exception:
        log.exception("GPU 메모리 조회 실패")
    try:  # 최근 5분 평균 GPU 사용률 — 실패해도 나머지 화면은 그대로
        for s in _prom(f'avg by (pod) (avg_over_time(DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{ns}",pod=~"{names}"}}[5m])) * 100'):
            pod = per_pod.get(s["metric"].get("pod"))
            if pod:
                pod["util"] = min(max(float(s["value"][1]), 0.0), 100.0)
    except Exception:
        log.exception("GPU 사용률 조회 실패")
    jobs = _group_jobs(list(per_pod.values()))
    _mark_idle(jobs)
    _mark_hog(jobs)
    return total, jobs


def _mark_hog(jobs: dict):
    """업무 시간대에 한 사람(같은 사람으로 묶인 닉네임 포함)이 GPU 를 HOG_MAX 장 넘게 쓰면 그 사람의 job 마다 hog=True.
    owner_gpus 는 그 사람이 쓰는 GPU 총 장수. 관리용 계정(NB_EXCLUDE)은 제외."""
    active = HOG_START <= datetime.now(KST).hour < HOG_END
    canon = _canon_names({j["owner"] for j in jobs.values()})
    tot = {}
    for j in jobs.values():
        tot[canon[j["owner"]]] = tot.get(canon[j["owner"]], 0) + j["gpus"]
    for j in jobs.values():
        n = tot[canon[j["owner"]]]
        j["owner_gpus"] = n
        j["hog"] = bool(active and n > HOG_MAX and j["owner"] not in NB_EXCLUDE)


def _mark_idle(jobs: dict):
    """job 마다 idle(bool), avg1h(최근 IDLE_MINUTES 분 평균 사용률%, GPU 수로 가중), mem1h(GPU 1장당 평균 메모리 GiB), lowmem(bool)을 채운다. 시작한 지 IDLE_MINUTES 분이
    안 됐거나 조회에 실패한 파드가 있으면 idle 로 보지 않는다(오탐 방지)."""
    now = int(time.time())
    if now - _idle_cache["at"] >= NB_REFRESH:
        try:
            avg = f'avg_over_time(DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{NAMESPACE}"}}[{IDLE_MINUTES}m])'
            sums = {s["metric"].get("pod", ""): float(s["value"][1]) * 100 for s in _prom(f"sum by (pod) ({avg})", timeout=60)}
            cnts = {s["metric"].get("pod", ""): float(s["value"][1]) for s in _prom(f"count by (pod) ({avg})", timeout=60)}
            mem = f'avg_over_time(DCGM_FI_DEV_FB_USED{{namespace="{NAMESPACE}"}}[{IDLE_MINUTES}m])'   # MiB
            msums = {s["metric"].get("pod", ""): float(s["value"][1]) for s in _prom(f"sum by (pod) ({mem})", timeout=60)}
            mcnts = {s["metric"].get("pod", ""): float(s["value"][1]) for s in _prom(f"count by (pod) ({mem})", timeout=60)}
            _idle_cache.update(sum=sums, cnt=cnts, msum=msums, mcnt=mcnts, at=now)
        except Exception:
            log.exception("유휴 판정 조회 실패 — 이전 값 유지, 1분 뒤 재시도")
            _idle_cache["at"] = now - NB_REFRESH + 60
    sums, cnts, msums, mcnts = _idle_cache["sum"], _idle_cache["cnt"], _idle_cache["msum"], _idle_cache["mcnt"]
    for j in jobs.values():
        n = sum(cnts.get(p, 0) for p in j["pods"])
        ok = n > 0 and all(p in sums for p in j["pods"])
        j["avg1h"] = round(sum(sums[p] for p in j["pods"]) / n, 1) if ok else None
        old = bool(j["started"] and now - j["started"] >= IDLE_MINUTES * 60)
        j["idle"] = bool(j["avg1h"] is not None and j["avg1h"] <= IDLE_UTIL and old)
        # GPU 메모리: 파드별 합(MiB)을 GPU 수로 나눈 1장당 평균(GiB)
        mn = sum(mcnts.get(p, 0) for p in j["pods"])
        mok = mn > 0 and all(p in msums for p in j["pods"])
        j["mem1h"] = round(sum(msums[p] for p in j["pods"]) / mn / 1024, 1) if mok else None
        j["lowmem"] = bool(j["mem1h"] is not None and j["mem1h"] < LOWMEM_GB and old)


def fetch_cpu(job_owners: set) -> dict:
    """네임스페이스 CPU 쿼터(limits.cpu)와 사용자별 사용량(실행 중 컨테이너의 CPU limit 합).
    사용자는 파드 이름의 첫 토큰. 알려진 사용자(GPU job/노트북/등록 닉네임)가 아니면 '기타',
    파드 CPU가 1코어 이하면 'system',
    Notebook 파드는 'Notebook' 하나로 묶는다.
    CPU_CLIENTS 클라이언트 파드는 서버 파드 수로 나눠 각 서버 파드의 사용자 쪽에 더한다."""
    ns = NAMESPACE
    quota = _prom(f'max(k8s_namespace_quota_limit{{namespace="{ns}",resource="limits.cpu"}})')
    total = float(quota[0]["value"][1]) if quota else 0.0
    known = set(job_owners) | set(_load_users())
    notebooks = set()  # Notebook 파드 이름
    for s in _prom(f'pod_meta{{namespace="{ns}",pod_type="Notebook"}}'):
        name = s["metric"].get("name", "")
        notebooks.add(name)
        known.add(name.split("-")[0])
    owners = {}
    detail = {}  # 묶음 안의 내역 (툴팁용): {"Notebook": {소유자: 코어}, "llm": {"llm": 코어, "llm-client": 코어}}
    shares, clients = _client_cpu_shares("limits")
    for s in _prom(f'sum by (pod) (kube_pod_container_resource_limits{{namespace="{ns}",resource="cpu"}}'
                   f' and on (namespace, pod, container) kube_pod_container_status_running == 1)'):
        cores = float(s["value"][1])
        pod = s["metric"]["pod"]
        if pod in clients:
            continue   # 아래에서 서버 파드 쪽에 나눠 더함
        owner = pod.split("-")[0]
        if pod in notebooks:
            detail.setdefault("Notebook", {})[owner] = detail.get("Notebook", {}).get(owner, 0.0) + cores
            owner = "Notebook"   # 노트북 파드는 사용자별이 아니라 'Notebook' 하나로 묶어 보여줌
        elif cores <= 1:
            owner = "system"   # CPU 1코어 이하 파드는 전부 shell/시스템용 → 하나로 합침
        elif owner not in known:
            owner = "기타"
        owners[owner] = owners.get(owner, 0.0) + cores
        if pod in shares:
            d = detail.setdefault(owner, {})
            d[owner] = d.get(owner, 0.0) + cores
            for client, v in shares[pod].items():
                owners[owner] += v
                d[client] = d.get(client, 0.0) + v
    return {"total": total, "owners": owners, "detail": detail}


def fetch_notebook_advice() -> dict:
    """켜져 있는 노트북 중, 같은 유저명으로 올라온 GPU 작업이 최근 NB_IDLE_HOURS 시간 내 없는 것.
    유저명 = 파드 이름의 첫 단어. /userset 으로 같은 슬랙 계정에 묶인 닉네임들은 같은 사람으로 본다
    (예: 노트북 bob-dev + job bob). GPU 작업 = 그 시간 안에 DCGM 에 GPU 점유 기록이 있는 모든 파드(끝난 것 포함)."""
    ns = NAMESPACE
    running = {s["metric"]["pod"] for s in _prom(f'kube_pod_container_status_running{{namespace="{ns}"}} == 1')}
    notebooks = {s["metric"]["name"] for s in _prom(f'pod_meta{{namespace="{ns}",pod_type="Notebook"}}')} & running
    notebooks = {n for n in notebooks if n.split("-")[0] not in NB_EXCLUDE}
    gpu_owners = {s["metric"]["pod"].split("-")[0]
                  for s in _prom(f'count by (pod) (count_over_time(DCGM_FI_DEV_FB_USED{{namespace="{ns}"}}[{NB_IDLE_HOURS}h]))')}
    limits = {s["metric"]["pod"]: float(s["value"][1])
              for s in _prom(f'sum by (pod) (kube_pod_container_resource_limits{{namespace="{ns}",resource="cpu"}}'
                             f' and on (namespace, pod, container) kube_pod_container_status_running == 1)')}
    users = _load_users()
    flagged = []
    for name in sorted(notebooks):
        owner = name.split("-")[0]
        same_person = {n for n, uid in users.items() if uid == users.get(owner)} if owner in users else set()
        names = {owner} | same_person
        for grp in NAME_ALIASES:  # 고정 별칭: 한 이름이라도 속하면 묶음 전체를 같은 사람으로
            if names & grp:
                names |= grp
        if not (names & gpu_owners):
            flagged.append({"name": name, "owner": owner, "cpu_limit": limits.get(name),
                            "aliases": sorted(names - {owner})})
    return {"window_h": NB_IDLE_HOURS, "total": len(notebooks), "flagged": flagged}


# ---------------------------------------------------------------- 사용량 랭킹
_rank_cache = {"at": 0, "data": None}


def _canon_names(owners: set) -> dict:
    """유저명 -> 대표 유저명. 고정 별칭(GPU_NAME_ALIASES)과 /userset 으로 같은 슬랙 계정에 묶인 닉네임은 한 사람으로 합친다."""
    users = _load_users()
    parent = {o: o for o in owners}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        if a in parent and b in parent:
            parent[find(a)] = find(b)

    for grp in NAME_ALIASES:
        g = sorted(grp)
        for n in g[1:]:
            union(g[0], n)
    by_uid = {}
    for n, uid in users.items():
        by_uid.setdefault(uid, []).append(n)
    for names in by_uid.values():
        for n in names[1:]:
            union(names[0], n)
    return {o: find(o) for o in owners}


def _chunks(at: int, hours: int):
    """(평가 시각, 범위) 목록: 서브쿼리가 무거워서 최대 30일씩 나눠 조회."""
    out = []
    while hours > 0:
        h = min(hours, 720)
        out.append((at, f"{h}h"))
        at -= h * 3600
        hours -= h
    return out


def _rank_period(start_len: str, at: int) -> list:
    """at 시각 기준 지난 start_len(예 '24h') 동안의 사용자별 순위 행.
    - gpu_hours/util: Notebook 이 아닌 파드(KServe/TrainJob/일반). 등록 안 된 이름은 RANK_FALLBACK(기본 'others') 으로 합산.
    - nb_hours/nb_util: Notebook 파드 중 GPU Utilization 5% 이상이던 샘플만(= 실제로 일한 시간). 등록된 사용자만."""
    ns = NAMESPACE
    hrs = int(start_len[:-1]) * (1 if start_len.endswith("h") else 24)
    q = lambda expr, t=at: _prom(expr, at=t, timeout=170)
    rng = f'[{start_len}]'
    notebooks = {s["metric"].get("name") for s in q(
        f'count by (name) (count_over_time(pod_meta{{namespace="{ns}",pod_type="Notebook"}}{rng}))')}
    samples = {s["metric"]["pod"]: float(s["value"][1]) for s in q(
        f'sum by (pod) (count_over_time(DCGM_FI_DEV_FB_USED{{namespace="{ns}"}}{rng}))')}
    usum = {s["metric"]["pod"]: float(s["value"][1]) for s in q(
        f'sum by (pod) (sum_over_time(DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{ns}"}}{rng}))')}
    ucnt = {s["metric"]["pod"]: float(s["value"][1]) for s in q(
        f'sum by (pod) (count_over_time(DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{ns}"}}{rng}))')}
    act_cnt, act_sum = {}, {}  # Notebook: 5% 이상 샘플 수 / 그 사용률 합
    for t, r in _chunks(at, hrs):
        for s in q(f'sum by (pod) (count_over_time((DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{ns}"}} >= 0.05)[{r}:30s]))', t):
            act_cnt[s["metric"]["pod"]] = act_cnt.get(s["metric"]["pod"], 0.0) + float(s["value"][1])
        for s in q(f'sum by (pod) (sum_over_time((DCGM_FI_PROF_GR_ENGINE_ACTIVE{{namespace="{ns}"}} >= 0.05)[{r}:30s]))', t):
            act_sum[s["metric"]["pod"]] = act_sum.get(s["metric"]["pod"], 0.0) + float(s["value"][1])

    registered = set(_load_users()) | RANK_USERS  # 기본 사용자 + /userset 으로 등록된 닉네임
    for grp in NAME_ALIASES:
        if grp & registered:
            registered |= grp
    hours = SCRAPE_SECONDS / 3600
    agg = {}  # owner -> [gpu_h, util_sum, util_cnt, nb_h, nb_util_sum, nb_util_cnt]
    for pod, n in samples.items():
        owner = pod.split("-")[0]
        if owner in NB_EXCLUDE:
            continue
        if pod in notebooks:
            if owner not in registered or act_cnt.get(pod, 0) <= 0:
                continue
            a = agg.setdefault(owner, [0.0] * 6)
            a[3] += act_cnt[pod] * hours
            a[4] += act_sum.get(pod, 0.0); a[5] += act_cnt[pod]
        else:
            a = agg.setdefault(owner if owner in registered else RANK_FALLBACK, [0.0] * 6)
            a[0] += n * hours
            a[1] += usum.get(pod, 0.0); a[2] += ucnt.get(pod, 0.0)
    canon = _canon_names(set(agg))
    merged = {}
    for o, a in agg.items():
        m = merged.setdefault(canon[o], {"v": [0.0] * 6, "name": o, "top": 0.0})
        for i in range(6):
            m["v"][i] += a[i]
        if a[0] + a[3] > m["top"]:
            m["name"], m["top"] = o, a[0] + a[3]
    rows = []
    for m in merged.values():
        v = m["v"]
        if v[0] + v[3] <= 0:
            continue
        rows.append({"name": m["name"], "gpu_hours": round(v[0], 2), "util": round(v[1] / v[2] * 100, 1) if v[2] else None,
                     "nb_hours": round(v[3], 2), "nb_util": round(v[4] / v[5] * 100, 1) if v[5] else None})
    return sorted(rows, key=lambda r: -r["gpu_hours"])


def fetch_ranking() -> dict:
    now = int(time.time())
    today0 = int(datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    return {
        "yesterday": _rank_period("24h", today0),
        "lastweek": _rank_period("7d", today0),
        "alltime": _rank_period(f"{RANK_HISTORY_DAYS}d", now),
        "price_usd": PRICE_USD_PER_GPU_HOUR, "fallback": RANK_FALLBACK, "krw_per_usd": KRW_PER_USD,
        "day0": today0, "computed": now,
    }


def _rank_loop():
    while True:
        try:
            data = fetch_ranking()
            _rank_cache.update(at=int(time.time()), data=data)
        except Exception:
            log.exception("사용량 랭킹 조회 실패 — 5분 뒤 재시도")
            time.sleep(300)
            continue
        time.sleep(RANK_REFRESH)


def fetch_waiting() -> dict:
    """대기/예정 작업: Pending 파드(타입별 표시용)와 CronJob 다음 실행 시각.
    Kueue 같은 대기열 정보는 메트릭에 없어서, 실제로 스케줄 대기 중인 파드만 보인다."""
    ns = NAMESPACE
    pending = {}
    for s in _prom(f'kube_pod_status_phase{{namespace="{ns}",phase="Pending"}} == 1'):
        pending[s["metric"]["pod"]] = {"name": s["metric"]["pod"], "type": "none", "gpus": 0, "cpus": None, "since": None}
    if pending:
        names = "|".join(pending)
        for q, key, label in (
            (f'pod_meta{{namespace="{ns}",name=~"{names}"}}', "type", "name"),
            (f'sum by (pod) (kube_pod_container_resource_requests{{namespace="{ns}",resource="nvidia_com_gpu",pod=~"{names}"}})', "gpus", "pod"),
            (f'sum by (pod) (kube_pod_container_resource_requests{{namespace="{ns}",resource="cpu",pod=~"{names}"}})', "cpus", "pod"),
            (f'kube_pod_created{{namespace="{ns}",pod=~"{names}"}}', "since", "pod"),
        ):
            for s in _prom(q):
                pod = pending.get(s["metric"].get(label))
                if not pod:
                    continue
                if key == "type":
                    pod["type"] = s["metric"].get("pod_type", "none")
                elif key == "gpus":
                    pod["gpus"] = int(float(s["value"][1]))
                else:
                    pod[key] = float(s["value"][1]) if key == "cpus" else int(float(s["value"][1]))
    # Kueue 대기열에 걸린 TrainJob 등은 Job 이 suspended 상태이고 파드가 아직 없다 → Job 단위로 대기 표시
    try:
        for s in _prom(f'kube_job_status_suspended{{namespace="{ns}"}} == 1'):
            jn = s["metric"]["job_name"]
            nm = re.sub(r"-node-\d+$", "", jn)
            if nm not in pending:
                pending[nm] = {"name": nm, "type": "TrainJob", "gpus": None, "cpus": None, "since": None, "job": jn}
        for s in _prom(f'kube_job_created{{namespace="{ns}"}}'):
            pod = pending.get(re.sub(r"-node-\d+$", "", s["metric"]["job_name"]))
            if pod and pod.get("job") and pod["since"] is None:
                pod["since"] = int(float(s["value"][1]))
    except Exception:
        pass
    cron = [{"name": s["metric"]["cronjob"], "next": int(float(s["value"][1]))}
            for s in _prom(f'kube_cronjob_next_schedule_time{{namespace="{ns}"}}')]
    return {"pending": sorted(pending.values(), key=lambda x: x["since"] or 0),
            "cronjobs": sorted(cron, key=lambda x: x["next"])}


# ---------------------------------------------------------------- slack
def _slack(method: str, **payload) -> dict:
    r = requests.post(
        f"https://slack.com/api/{method}",
        headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"},
        json=payload, timeout=10,
    )
    return r.json()


_warned = set()  # 같은 설정 미비 경고를 매 폴링마다 반복하지 않기 위함


def _warn_once(key: str, msg: str, *args):
    if key not in _warned:
        _warned.add(key)
        log.warning(msg, *args)


def _reminders_due(first_seen: int, now: int) -> int:
    """first_seen 이후 지금까지 도래한 알림 횟수. (5, 10, 30, 60분 뒤 → 이후 60분마다 1회씩)"""
    count = sum(1 for m in REMIND_MINUTES if first_seen + m * 60 <= now)
    if count == len(REMIND_MINUTES):
        count += (now - (first_seen + REMIND_MINUTES[-1] * 60)) // (REMIND_REPEAT_MINUTES * 60)
    return count


def _fmt_age(sec: int) -> str:
    m = max(sec // 60, 1)
    return f"{m}분" if m < 60 else f"{m // 60}시간 {m % 60}분" if m % 60 else f"{m // 60}시간"


def notify_owner(owner: str, jobs: list) -> bool:
    """owner의 '종료 예정시각 미입력' job들을 DM 한 통으로 알림. 보냈으면 True (설정 미비/실패면 False)."""
    if not SLACK_BOT_TOKEN:
        _warn_once("token", "SLACK_BOT_TOKEN 없음 — 슬랙 알림 건너뜀")
        return False
    lines = "\n".join(f"• *{j['name']}* ({j['gpus']}장) — 시작 후 {_fmt_age(j['age'])} 경과" for j in jobs)
    text = (
        f":alarm_clock: 아직 *종료 예정시각*이 입력되지 않은 GPU job이 {len(jobs)}개 있어요.\n{lines}\n"
        f"다른 사람들이 GPU 빌 시간을 알 수 있게 입력해 주세요 → <{PANEL_URL}|GPU 패널 열기>"
    )
    user_id = _load_users().get(owner)
    try:
        if user_id:
            res = _slack("chat.postMessage", channel=user_id, text=text)
        elif FALLBACK_CHANNEL:
            res = _slack("chat.postMessage", channel=FALLBACK_CHANNEL,
                         text=f"(`{owner}` 님은 슬랙 미등록 — `/userset {owner}` 로 등록하면 DM으로 받아요)\n" + text)
        else:
            _warn_once(f"owner:{owner}", "'%s' 닉네임이 /userset 으로 등록되지 않음 — 알림 보류", owner)
            return False
        if not res.get("ok"):
            log.warning("슬랙 전송 실패(%s): %s", owner, res.get("error"))
            return False
        return True
    except Exception:
        log.exception("슬랙 알림 예외 (%s)", owner)
        return False


# ---------------------------------------------------------------- poller
def poll_once():
    now = int(time.time())
    try:
        total, jobs = fetch_cluster()
    except Exception as e:
        log.exception("클러스터 조회 실패")
        with _lock:
            _snapshot["error"] = f"조회 실패: {e}"
        return

    try:
        waiting = fetch_waiting()
    except Exception:
        log.exception("대기 작업 조회 실패")
        waiting = {"pending": [], "cronjobs": []}

    try:
        cpu = fetch_cpu({j["owner"] for j in jobs.values()})
    except Exception:
        log.exception("CPU 현황 조회 실패")
        cpu = {"total": 0, "owners": {}, "detail": {}}

    if now - _nb_cache["at"] >= NB_REFRESH:
        try:
            _nb_cache["data"] = fetch_notebook_advice()
            _nb_cache["at"] = now
        except Exception:
            log.exception("노트북 종료 권고 조회 실패 — 이전 값 유지, 1분 뒤 재시도")
            _nb_cache["at"] = now - NB_REFRESH + 60

    to_remind = {}  # owner -> [job + age]
    with _lock:
        known = _state["jobs"]
        for name, j in jobs.items():
            rec = known.setdefault(name, {"end": None, "first_seen": now, "reminders": 0})
            rec["last_seen"] = now
            if rec["end"] is None and _reminders_due(rec["first_seen"], now) > rec.get("reminders", 0):
                to_remind.setdefault(j["owner"], []).append({**j, "age": now - rec["first_seen"]})
        _state["seeded"] = True
        if jobs:  # 조회가 비정상적으로 빈 결과일 때(일시 오류) 종료시각 기록을 날리지 않도록
            for name in [n for n, r in known.items() if now - r.get("last_seen", 0) > FORGET_AFTER]:
                del known[name]
        _save_state()

    free = max(total - sum(j["gpus"] for j in jobs.values()), 0) if total else 0
    if _free_alert_due(free, now):
        _free_track["alerted"] = True
        notify_free(free, max(cpu["total"] - sum(cpu["owners"].values()), 0))

    # 도래한 알림은 사용자별로 DM 한 통에 모아서 보낸다. 슬랙 호출은 락 밖에서
    sent = [j["name"] for owner, js in to_remind.items() if notify_owner(owner, js) for j in js]

    with _lock:
        for name in sent:  # 밀린 알림이 여러 회차여도 한 번만 보내고 현재 회차까지 처리한 것으로 기록
            rec = _state["jobs"][name]
            rec["reminders"] = _reminders_due(rec["first_seen"], now)
        if sent:
            _save_state()
        _snapshot.update({
            "updated": now, "error": None, "total": total, "gpu_mem_gb": GPU_MEM_BYTES // 1024 ** 3, "waiting": waiting, "cpu": cpu, "notebook_advice": _nb_cache["data"],
            "jobs": sorted(
                ({**j, "end": _state["jobs"][j["name"]]["end"]} for j in jobs.values()),
                key=lambda x: (x["owner"], x["name"]),
            ),
        })


def _backup_daily():
    """data/backups/YYYY-MM-DD/ 에 하루 한 번 상태·메모·사용자 등록·알림 설정을 복사해 두고 14일치만 보관."""
    day = datetime.now(KST).strftime("%Y-%m-%d")
    dest = DATA_DIR / "backups" / day
    if dest.exists():
        return
    dest.mkdir(parents=True, exist_ok=True)
    for f in (STATE_FILE, USERS_FILE, ALERTS_FILE, MEMO_FILE, CHAT_FILE):
        if f.exists():
            shutil.copy2(f, dest / f.name)
    old = sorted(p for p in (DATA_DIR / "backups").iterdir() if p.is_dir())[:-14]
    for p in old:
        shutil.rmtree(p, ignore_errors=True)


def _poll_loop():
    while True:
        try:
            poll_once()
            _backup_daily()
        except Exception:
            log.exception("poll 루프 예외")
        time.sleep(POLL_SECONDS)


# ---------------------------------------------------------------- http
_fail_log = {}  # ip -> 최근 로그인 실패 시각들 (무차별 대입 방지)


def _auth_token() -> str:
    key = SECRET_FILE.read_bytes()
    return hmac.new(key, f"gpu-auth:{PANEL_PASSWORD}".encode(), hashlib.sha256).hexdigest()


def _authed() -> bool:
    return hmac.compare_digest(request.cookies.get(COOKIE_NAME, ""), _auth_token())


@bp.before_request
def _gate():
    if request.endpoint in ("gpu_panel.index", "gpu_panel.login", "gpu_panel.api_ai", "gpu_panel.map_page"):
        return None
    if not _authed():
        return jsonify({"error": "로그인이 필요합니다."}), 401


@bp.route("/")
def index():
    page = "gpu.html" if _authed() else "gpu_login.html"
    resp = make_response(send_from_directory(BASE_DIR / "static", page))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/map")
def map_page():
    if not _authed():
        return redirect("/gpu/")
    resp = make_response(send_from_directory(BASE_DIR / "static", "gpu_map.html"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/api/history")
def api_history():
    now = int(time.time())
    try:
        if request.args.get("start"):
            start = int(float(request.args["start"]))
            end = int(float(request.args.get("end") or now))
        else:
            end = now
            start = now - min(max(int(request.args.get("hours", "24")), 1), 24 * HIST_MAX_DAYS) * 3600
        step = int(request.args["step"]) if request.args.get("step") else None
    except ValueError:
        return jsonify({"error": "기간 값이 숫자가 아니에요."}), 400
    if end <= start:
        return jsonify({"error": "끝 시각이 시작 시각보다 늦어야 해요."}), 400
    try:
        return jsonify(fetch_history(start, end, step))
    except Exception as e:
        log.warning("history 실패: %s", e)
        return jsonify({"error": "기록을 불러오지 못했어요."}), 502


@bp.route("/login", methods=["POST"])
def login():
    ip = request.headers.get("X-Real-IP") or request.remote_addr
    now = time.time()
    recent = [t for t in _fail_log.get(ip, []) if now - t < 600]
    if len(recent) >= 10:
        return redirect("/gpu/?err=locked")
    pw = request.form.get("password", "")
    if not hmac.compare_digest(pw.encode(), PANEL_PASSWORD.encode()):
        _fail_log[ip] = recent + [now]
        time.sleep(1)
        return redirect("/gpu/?err=1")
    resp = redirect("/gpu/")
    resp.set_cookie(COOKIE_NAME, _auth_token(), max_age=COOKIE_MAX_AGE, httponly=True, samesite="Lax",
                    secure=request.headers.get("X-Forwarded-Proto") == "https")
    return resp


@bp.route("/api/status")
def api_status():
    with _lock:
        snap = dict(_snapshot)
    snap["now"] = int(time.time())
    snap["ranking"] = _rank_cache["data"]
    with _alerts_lock:
        snap["alert_users"] = sorted(a.get("name", "?") for a in _load_alerts().values())
    return jsonify(snap)


@bp.route("/api/memo", methods=["GET"])
def api_memo_get():
    with _memo_lock:
        version, text = _memo["version"], _memo["text"]
    if request.args.get("v", type=int) == version:
        return jsonify({"version": version, "unchanged": True})
    return jsonify({"version": version, "text": text})


@bp.route("/api/memo", methods=["POST"])
def api_memo_post():
    body = request.get_json(silent=True) or {}
    text, base = body.get("text"), body.get("base")
    if not isinstance(text, str) or not isinstance(base, int) or len(text) > MEMO_MAX:
        return jsonify({"error": "잘못된 요청입니다."}), 400
    return jsonify(memo_update(base, text))


@bp.route("/api/chat", methods=["GET"])
def api_chat_get():
    after = request.args.get("after", type=int)
    with _chat_lock:
        seq, msgs = _chat["seq"], _chat["msgs"]
        if not after or after > seq:        # 처음 열었거나(또는 서버 기록이 초기화됨) → 최근 50개부터
            out = msgs[-50:]
        else:
            out = [m for m in msgs if m["id"] > after]
    return jsonify({"last": seq, "msgs": out, "reset": after is not None and after > seq})


@bp.route("/api/chat", methods=["POST"])
def api_chat_post():
    body = request.get_json(silent=True) or {}
    nick, text = body.get("nick"), body.get("text")
    if not isinstance(nick, str) or not isinstance(text, str):
        return jsonify({"error": "잘못된 요청입니다."}), 400
    ip = request.headers.get("X-Real-IP") or request.remote_addr or "?"
    msg, err, code = chat_post(nick, text, ip)
    if err:
        return jsonify({"error": err}), code
    return jsonify({"msg": msg})


@bp.route("/api/end", methods=["POST"])
def api_end():
    body = request.get_json(silent=True) or {}
    name, end = body.get("job"), body.get("end")
    now = time.time()
    if end is not None:
        if not isinstance(end, (int, float)) or not (now - 86400 <= end <= now + 90 * 86400):
            return jsonify({"error": "종료 시각이 올바르지 않습니다."}), 400
        end = int(end)
    with _lock:
        rec = _state["jobs"].get(name)
        if rec is None:
            return jsonify({"error": "알 수 없는(이미 끝난) job 입니다."}), 404
        rec["end"] = end
        _save_state()
        for j in _snapshot["jobs"]:
            if j["name"] == name:
                j["end"] = end
    return jsonify({"ok": True})


_AI_USAGE = (
    'POST /gpu/api/ai  JSON {"auth":"<패널 암호>","tasks":[{"<작업명>":"<시간>"},...]} '
    '— 시간: "2h","90m","1d12h"(지금부터), "2026-10-30 18:00"(KST), 에포크 초, null(해제). '
    '작업명은 현재 Job 이름(고유한 일부만 써도 됨). GET /gpu/api/ai?auth=... 로 현재 Job 목록 조회.'
)
_DUR = re.compile(r"(\d+(?:\.\d+)?)\s*([dhm])", re.I)


def _parse_when(v, now):
    """시간 표현 -> 에포크 초(int). None=해제. 잘못되면 ValueError."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v if v > 1e9 else now + v * 60)  # 작은 수는 분 단위
    v = str(v).strip().lstrip("+")
    if v.lower() in ("none", "null", "clear", "해제"):
        return None
    if re.fullmatch(r"(?:\d+(?:\.\d+)?\s*[dhm]\s*)+", v, re.I):
        mult = {"d": 86400, "h": 3600, "m": 60}
        return int(now + sum(float(n) * mult[u.lower()] for n, u in _DUR.findall(v)))
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(v, fmt).replace(tzinfo=KST).timestamp())
        except ValueError:
            pass
    raise ValueError(f"시간 형식을 알 수 없음: {v}")


def _match_job(name, names):
    if name in names:
        return name
    low = str(name).lower()
    hits = [n for n in names if low in n.lower()]
    return hits[0] if len(hits) == 1 else (None if not hits else hits)


@bp.route("/api/ai", methods=["GET", "POST"])
def api_ai():
    ip = request.headers.get("X-Real-IP") or request.remote_addr
    now = time.time()
    body = request.get_json(silent=True) or {} if request.method == "POST" else {}
    auth = str(body.get("auth", request.args.get("auth", "")))
    recent = [t for t in _fail_log.get(ip, []) if now - t < 600]
    if len(recent) >= 10:
        return jsonify({"error": "too many attempts"}), 429
    if not hmac.compare_digest(auth.encode(), PANEL_PASSWORD.encode()):
        _fail_log[ip] = recent + [now]
        return jsonify({"error": "auth 가 올바르지 않습니다.", "usage": _AI_USAGE}), 401
    with _lock:
        names = list(_state["jobs"])
        if request.method == "GET":
            return jsonify({"usage": _AI_USAGE, "jobs": [
                {"name": n, "end": r.get("end")} for n, r in _state["jobs"].items()]})
        tasks = body.get("tasks")
        if isinstance(tasks, dict):
            tasks = [tasks]
        if not isinstance(tasks, list):
            return jsonify({"error": "tasks 는 배열이어야 합니다.", "usage": _AI_USAGE}), 400
        pairs = []
        for t in tasks:
            if isinstance(t, dict) and set(t) >= {"name", "end"} and len(t) <= 3:
                pairs.append((t["name"], t["end"]))
            elif isinstance(t, dict):
                pairs.extend(t.items())
        results = []
        for name, when in pairs:
            try:
                end = _parse_when(when, now)
                if end is not None and not (now - 86400 <= end <= now + 90 * 86400):
                    raise ValueError("종료 시각 범위 초과(최대 90일)")
            except ValueError as e:
                results.append({"task": name, "ok": False, "error": str(e)})
                continue
            m = _match_job(name, names)
            if m is None:
                results.append({"task": name, "ok": False, "error": "일치하는 Job 없음"})
            elif isinstance(m, list):
                results.append({"task": name, "ok": False, "error": "여러 Job 과 일치", "candidates": m})
            else:
                _state["jobs"][m]["end"] = end
                for j in _snapshot["jobs"]:
                    if j["name"] == m:
                        j["end"] = end
                results.append({"task": name, "ok": True, "job": m, "end": end})
        if any(r["ok"] for r in results):
            _save_state()
    return jsonify({"results": results})


def init_app(app):
    if not GRAFANA_BASE or not PROM_UID or not GRAFANA_USER or not GRAFANA_PASS or not PANEL_PASSWORD:
        log.warning("GRAFANA_BASE/GPU_PROM_UID/GRAFANA_USER/GRAFANA_PASS/GPU_PANEL_PASSWORD 미설정 — GPU 패널 비활성")
        return
    DATA_DIR.mkdir(exist_ok=True)
    if not SECRET_FILE.exists():
        SECRET_FILE.write_bytes(secrets.token_bytes(32))
        SECRET_FILE.chmod(0o600)
    _load_state()
    _load_memo()
    _load_chat()
    app.register_blueprint(bp)
    threading.Thread(target=_poll_loop, daemon=True, name="gpu-poller").start()
    threading.Thread(target=_rank_loop, daemon=True, name="gpu-ranking").start()
