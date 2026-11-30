#!/usr/bin/env python3
"""NBA Fantasy 傷病即時提醒

每隔 N 秒檢查 ESPN 傷病報告。只要有「先發」或「場均上場超過 25 分鐘」的球員
出現新的傷病狀態,就立刻推播(Windows 通知 / Discord / Telegram / ntfy),
並從同隊名單挑出值得關注的替補球員。

只用 Python 標準函式庫,不需安裝任何套件。

用法:
    python nba_injury_alert.py                 持續監控
    python nba_injury_alert.py --once          只檢查一次就結束
    python nba_injury_alert.py --once --dry    只印在畫面上,不推播(測試用)
    python nba_injury_alert.py --test-notify   送一則測試通知,確認推播設定
    python nba_injury_alert.py --setup-telegram 自動找出 Telegram chat id 並寫入設定
    python nba_injury_alert.py --alert-existing 第一次執行也把目前已有的傷病全部推播
"""
import argparse
import html as html_lib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from blend import blended_stats, build_per_min
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
STATE_PATH = BASE / "state.json"
CACHE_PATH = BASE / "stats_cache.json"

INJURY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
ROSTER_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{tid}/roster"
STATS_URL = ("https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/"
             "seasons/{year}/types/2/athletes/{pid}/statistics")

DEFAULT_CONFIG = {
    "poll_seconds": 120,
    "min_minutes": 25,
    "starter_ratio": 0.5,
    "min_games_for_current_season": 5,
    "replacements": 3,
    "replacement_min_minutes": 8,
    "ignore_statuses": [],
    "my_players": [],
    "score_weights": {"pts": 1.0, "reb": 1.2, "ast": 1.5, "stl": 3.0, "blk": 3.0,
                      "fg3m": 1.0, "tov": -1.0},
    "notify": {
        "windows_toast": True,
        "discord_webhook": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "ntfy_topic": "",
    },
}

STATUS_ZH = {
    "Out": ("🔴", "確定缺陣"),
    "Doubtful": ("🟠", "極可能缺陣"),
    "Questionable": ("🟡", "出賽成疑"),
    "Day-To-Day": ("🟡", "每日觀察"),
    "Probable": ("🟢", "可能出賽"),
    "Suspension": ("🔴", "禁賽"),
}
POS_GROUP = {"PG": "G", "SG": "G", "G": "G", "SF": "F", "PF": "F", "F": "F", "C": "C"}
STAT_KEYS = {
    "avgMinutes": "min", "gamesPlayed": "gp", "gamesStarted": "gs", "avgPoints": "pts",
    "avgRebounds": "reb", "avgAssists": "ast", "avgSteals": "stl", "avgBlocks": "blk",
    "avgTurnovers": "tov", "avgThreePointFieldGoalsMade": "fg3m",
}
GAMELOG_URL = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{pid}/gamelog"
LONG_DAYS = 14  # Tommy 11/30: flag absences of more than two weeks
OUT_LIKE = ("Out", "Doubtful", "Suspension")
LONG_WORDS = re.compile(r"(\d+)(?:\s*(?:-|to)\s*(\d+))?\s*weeks?|month|indefinite|rest of the season|season-ending|"
                        r"surgery|torn|tear\b|rupture|fracture", re.I)
STATS_TTL = 12 * 3600
ROSTER_TTL = 6 * 3600


# ---------- 基礎工具 ----------

def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def get_json(url, retries=3):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 nba-injury-alert"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == retries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
        except ValueError:  # ESPN 偶爾回傳空白內容,重試後仍然空白就當作沒有資料
            if attempt == retries - 1:
                return None
        time.sleep(1.5 * (attempt + 1))


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config():
    if not CONFIG_PATH.exists():
        save_json(CONFIG_PATH, DEFAULT_CONFIG)
        log(f"已建立設定檔 {CONFIG_PATH.name},可填入推播資訊與你的球員名單")
    user = load_json(CONFIG_PATH, {})
    cfg = {**DEFAULT_CONFIG, **user}
    cfg["notify"] = {**DEFAULT_CONFIG["notify"], **user.get("notify", {})}
    cfg["score_weights"] = {**DEFAULT_CONFIG["score_weights"], **user.get("score_weights", {})}
    # 環境變數優先(雲端用 GitHub Secrets 傳入,token 不必寫進檔案)
    for env, key in (("TELEGRAM_BOT_TOKEN", "telegram_bot_token"),
                     ("TELEGRAM_CHAT_ID", "telegram_chat_id"),
                     ("DISCORD_WEBHOOK", "discord_webhook"),
                     ("NTFY_TOPIC", "ntfy_topic")):
        if os.environ.get(env):
            cfg["notify"][key] = os.environ[env].strip()
    if os.environ.get("MY_PLAYERS"):
        cfg["my_players"] = [n.strip() for n in os.environ["MY_PLAYERS"].split(",") if n.strip()]
    return cfg


# ---------- 資料抓取(含快取) ----------

class Cache:
    def __init__(self):
        raw = load_json(CACHE_PATH, {})
        self.stats = raw.get("stats", {})
        self.rosters = raw.get("rosters", {})

    def save(self):
        save_json(CACHE_PATH, {"stats": self.stats, "rosters": self.rosters})


def fetch_season_stats(pid, year):
    d = get_json(STATS_URL.format(year=year, pid=pid))
    if not d:
        return None
    out = {}
    for cat in d.get("splits", {}).get("categories", []):
        for s in cat.get("stats", []):
            if s["name"] in STAT_KEYS:
                out[STAT_KEYS[s["name"]]] = float(s["value"])
    return out or None


def get_stats(cache, pid, year, cfg):
    """回傳球員場均數據。本季出賽太少(季前賽/開季初)就改用上一季。"""
    key = f"{pid}:{year}"
    hit = cache.stats.get(key)
    if hit and time.time() - hit["t"] < STATS_TTL:
        return hit["v"]
    cur = fetch_season_stats(pid, year)
    if cur and cur.get("gp", 0) >= cfg["min_games_for_current_season"]:
        stats = {**cur, "season": year}
    else:
        prev = fetch_season_stats(pid, year - 1)
        pick = prev or cur
        stats = {**pick, "season": year - 1 if prev else year} if pick else {}
    for k in STAT_KEYS.values():
        stats.setdefault(k, 0.0)
    cache.stats[key] = {"t": time.time(), "v": stats}
    return stats


def get_roster(cache, tid):
    hit = cache.rosters.get(tid)
    if hit and time.time() - hit["t"] < ROSTER_TTL:
        return hit["v"]
    d = get_json(ROSTER_URL.format(tid=tid)) or {}
    players = []
    for a in d.get("athletes", []):
        players.extend(a["items"] if "items" in a else [a])
    roster = [{"id": str(p["id"]), "name": p.get("displayName", "?"),
               "pos": p.get("position", {}).get("abbreviation", "")} for p in players]
    cache.rosters[tid] = {"t": time.time(), "v": roster}
    return roster


def parse_injuries(data):
    """攤平成 [{pid, name, team, tid, pos, status, comment, date, detail}]"""
    rows = []
    for team in data.get("injuries", []):
        for inj in team.get("injuries", []):
            ath = inj.get("athlete", {})
            pid = str(ath.get("id") or "")
            if not pid:
                for link in ath.get("links", []):
                    m = re.search(r"/id/(\d+)", link.get("href", ""))
                    if m:
                        pid = m.group(1)
                        break
            if not pid:
                continue
            det = inj.get("details") or {}
            detail = " ".join(str(x) for x in (det.get("side"), det.get("location"), det.get("type"))
                              if x and x != "Not Specified")
            rows.append({
                "pid": pid,
                "name": ath.get("displayName", "?"),
                "team": ath.get("team", {}).get("abbreviation") or team.get("displayName", "?"),
                "tid": str(team.get("id", "")),
                "pos": ath.get("position", {}).get("abbreviation", ""),
                "status": inj.get("status", ""),
                "comment": inj.get("shortComment") or inj.get("longComment") or "",
                "date": inj.get("date", ""),
                "detail": detail,
                "return_date": (det.get("returnDate") or "")[:10],
            })
    return rows


# ---------- 判斷與建議 ----------

def is_key_player(s, cfg):
    gp = s.get("gp", 0)
    starter = gp > 0 and s.get("gs", 0) / gp >= cfg["starter_ratio"]
    return (s.get("min", 0) > cfg["min_minutes"]) or starter


def fantasy_score(s, cfg):
    return sum(s.get(k, 0.0) * w for k, w in cfg["score_weights"].items())


def season_label(year):
    y = int(year or 0)
    return f"{y - 1}-{str(y)[2:]}賽季" if y else "賽季未知"


def line(s):
    return (f"{s['min']:.1f}分鐘 | {s['pts']:.1f}分 {s['reb']:.1f}板 {s['ast']:.1f}助 "
            f"{s['stl']:.1f}抄 {s['blk']:.1f}阻 {s['fg3m']:.1f}三")


# 傷兵和候選人的位置組別:同組全額、相鄰組(後衛-前鋒、前鋒-中鋒)打對折,其餘幾乎不會接手
POS_FIT = {("G", "G"): 1.0, ("F", "F"): 1.0, ("C", "C"): 1.0,
           ("G", "F"): 0.5, ("F", "G"): 0.5, ("F", "C"): 0.5, ("C", "F"): 0.5}


def suggest_replacements(cache, inj, stats, year, hurt_ids, cfg, taken_ids=frozenset()):
    """推薦最可能接手傷兵上場時間、而且接手後在球隊打法(blend.WEIGHTS)下產出最多的隊友。

    - 排除同隊所有在傷病名單上的人(含每日觀察),以及聯盟已被選走的人(有接 ESPN 時)
    - 數據用今年 + 去年混合(blend.py),今年的上場時間會很快反映新角色
    - 預估分鐘 = 目前分鐘 + 可分到的傷兵時間(最多 40%,依位置相符程度打折,上限 34 分鐘)
    - 開季後今年沒上場、或每場不到 8 分鐘的人不推薦(不在輪替裡)
    - 只推薦預估能多拿 3 分鐘以上的人,依「預估分鐘 × 每分鐘價值」排序
    """
    roster = [p for p in get_roster(cache, inj["tid"])
              if p["id"] != inj["pid"] and p["id"] not in hurt_ids and p["id"] not in taken_ids]
    with ThreadPoolExecutor(max_workers=8) as ex:
        all_stats = list(ex.map(lambda p: blended_stats(p["id"], year, get_json), roster))
    group = POS_GROUP.get(inj["pos"])
    inj_min = stats.get("min") or 28
    cands = []
    for p, s in zip(roster, all_stats):
        if not s or s.get("min", 0) < 10:
            continue
        # 開季後今年還沒上場,或上場但每場不到 8 分鐘,代表不在輪替裡
        if not s.get("cur_gp") or (s.get("cur_min") or 0) < 8:
            continue
        fit = POS_FIT.get((group, POS_GROUP.get(p["pos"])), 0.15) if group else 0.6
        gain = min(max(0.0, 34 - s["min"]), inj_min * 0.4) * fit
        if gain < 3:
            continue
        new_min = s["min"] + gain
        cands.append((build_per_min(s) * new_min, p, s, new_min))
    cands.sort(key=lambda c: -c[0])
    return [(p, s, new_min) for _, p, s, new_min in cands[:cfg["replacements"]]]


def rep_line(s, new_min):
    """依預估分鐘換算的場均產出。"""
    f = new_min / s["min"]
    cur = f"今年{int(s['cur_gp'])}場{s['cur_min']:.0f}分鐘" if s.get("cur_gp") and s.get("cur_min") else "今年未出賽"
    return (f"{cur} → 預估{new_min:.0f}分鐘 | {s.get('pts', 0) * f:.1f}分 {s.get('reb', 0) * f:.1f}板 "
            f"{s.get('ast', 0) * f:.1f}助 {s.get('stl', 0) * f:.1f}抄 {s.get('blk', 0) * f:.1f}帽 "
            f"{s.get('tpm', 0) * f:.1f}三 罰球{s.get('ftp', 0) * 100:.0f}%")


def last_played(pid):
    """Date (YYYY-MM-DD, UTC) of the player's last game with minutes > 0 this season; '' if none; None on API error."""
    try:
        d = get_json(GAMELOG_URL.format(pid=pid)) or {}
    except Exception:
        return None
    names, evs, best = d.get("names") or [], d.get("events", {}), ""
    t = datetime.now(timezone.utc).date()
    cutoff = f"{t.year if t.month >= 8 else t.year - 1}-09-01"  # this season only
    for st in d.get("seasonTypes", []):
        if "Preseason" in st.get("displayName", ""):
            continue
        for cat in st.get("categories", []):
            for ev in cat.get("events", []):
                gd = evs.get(ev["eventId"], {}).get("gameDate", "")[:10]
                try:
                    mins = float(dict(zip(names, ev.get("stats", []))).get("minutes") or 0)
                except ValueError:
                    mins = 0
                if mins > 0 and gd > best and gd >= cutoff:  # ESPN falls back to last season for players with no game yet
                    best = gd
    return best


def severity(inj, last, today=None):
    """(is_long, text). Long = more than two weeks: already missed >= 14 days or no game this season; or, while listed
    Out/Doubtful/Suspended and not played in the last 3 days, an ESPN return date >= 14 days away or a report
    saying weeks (>= 2) / months / surgery / tear / fracture.
    12/01 fix (Giannis false alarm: Day-To-Day, scored 36, injury tagged "Achilles"): body-part names are not severity,
    and report keywords / return dates never make a playing or Day-To-Day player "long"."""
    today = today or datetime.now(timezone.utc).date()
    out_like = inj.get("status", "Out") in OUT_LIKE
    gone = (today - date.fromisoformat(last)).days if last else None
    recent = gone is not None and gone <= 3
    long_, parts = False, []
    if gone is not None:
        if gone >= 2:
            parts.append(f"已缺 {gone} 天(上次出賽 {last[5:]})")
        long_ |= gone >= LONG_DAYS
    elif last == "":
        parts.append("本季還沒出賽")
        long_ = True
    rd = inj.get("return_date")
    if rd:
        ahead = (date.fromisoformat(rd) - today).days
        if ahead >= 2:
            parts.append(f"ESPN 預計 {rd[5:]} 回(還要 {ahead} 天)")
        if out_like and not recent:
            long_ |= ahead >= LONG_DAYS
    m = LONG_WORDS.search(inj.get("comment", "")) if out_like and not recent else None
    if m:
        wk = int(m.group(2) or m.group(1)) if m.group(1) else None
        if wk is None or wk >= 2:
            long_ = True
            parts.append(f"報導:{m.group(0)}")
    if long_:
        return True, "🚨 嚴重傷病:缺席超過兩週 | " + ";".join(parts)
    return False, ("短期:" + ";".join(parts)) if parts else "短期(剛列入傷病名單)"


def build_message(inj, stats, reps, cfg, mine_ids=frozenset(), free_agents_only=False, sev=None):
    emoji, zh = STATUS_ZH.get(inj["status"], ("⚠️", inj["status"]))
    mine = "⭐你的球員 " if inj["pid"] in mine_ids or inj["name"] in cfg["my_players"] else ""
    gp = int(stats.get("gp", 0))
    role = f"先發 {int(stats.get('gs', 0))}/{gp}" if gp else "無出賽紀錄"
    head = f"{emoji} {mine}[{inj['team']}] {inj['name']} {zh}({inj['status']})"
    body = []
    if sev:
        if sev[0]:
            head += " 🚨長期"
        body.append(sev[1])
    if inj["detail"]:
        body.append(f"傷勢:{inj['detail']}")
    if inj["comment"]:
        body.append(inj["comment"])
    body.append(f"{inj['name']}:{role}({season_label(stats.get('season'))})")
    body.append("  " + line(stats))
    short = []
    if reps:
        body.append("建議撿(你聯盟的自由球員):" if free_agents_only else "建議關注:")
        for i, (p, s, new_min) in enumerate(reps, 1):
            body.append(f"{i}. {p['name']} ({p['pos']}) {rep_line(s, new_min)}")
            short.append(p["name"])
    else:
        body.append("(同隊沒有明顯會多拿上場時間的人)")
    return head, "\n".join(body), ("可關注:" + "、".join(short)) if short else ""


# ---------- 推播 ----------

def post_json(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "nba-injury-alert"})
    urllib.request.urlopen(req, timeout=15).read()


def toast(title, text):
    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] > $null;"
        "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$n=$x.GetElementsByTagName('text');"
        "$n.Item(0).AppendChild($x.CreateTextNode($env:NBA_TITLE)) > $null;"
        "$n.Item(1).AppendChild($x.CreateTextNode($env:NBA_BODY)) > $null;"
        "$t=[Windows.UI.Notifications.ToastNotification]::new($x);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($t)"
    )
    env = {**os.environ, "NBA_TITLE": title, "NBA_BODY": text}
    subprocess.run(["powershell", "-NoProfile", "-Command", script], env=env,
                   capture_output=True, timeout=20)


def notify(cfg, head, body, short, html=False):
    """html=True 時 body 是 Telegram HTML(可含 <pre> 等寬表格),其他通道自動轉成純文字。"""
    n = cfg["notify"]
    plain = html_lib.unescape(re.sub(r"</?pre>", "", body)) if html else body
    if html:
        tg_payload = {"chat_id": n["telegram_chat_id"], "parse_mode": "HTML",
                      "text": f"<b>{html_lib.escape(head)}</b>\n{body}"[:4000]}
    else:
        tg_payload = {"chat_id": n["telegram_chat_id"], "text": f"{head}\n{body}"[:4000]}
    discord_body = re.sub(r"</?pre>", "```", html_lib.unescape(body)) if html else body
    channels = [
        ("Windows 通知", n["windows_toast"] and sys.platform == "win32",
         lambda: toast(head, short or plain[:120])),
        ("Discord", n["discord_webhook"],
         lambda: post_json(n["discord_webhook"], {"content": f"**{head}**\n{discord_body}"[:1990]})),
        ("Telegram", n["telegram_bot_token"] and n["telegram_chat_id"],
         lambda: post_json(f"https://api.telegram.org/bot{n['telegram_bot_token']}/sendMessage", tg_payload)),
        ("ntfy", n["ntfy_topic"],
         lambda: post_json("https://ntfy.sh/", {"topic": n["ntfy_topic"], "title": head,
                                                "message": plain, "priority": 4})),
    ]
    for name, enabled, fn in channels:
        if not enabled:
            continue
        try:
            fn()
        except Exception as e:  # 單一通道失敗不影響其他通道
            log(f"推播失敗 ({name}): {e}")


# ---------- 主流程 ----------

def check(cfg, cache, state, dry, alert_existing):
    data = get_json(INJURY_URL)
    year = data["season"]["year"]
    rows = [r for r in parse_injuries(data) if r["status"] not in cfg["ignore_statuses"]]
    first_run = "seen" not in state
    episodes_before = json.dumps(state.get("episodes"), sort_keys=True)
    seen = set(state.get("seen", []))
    hurt_ids = {r["pid"] for r in rows if r["status"] in ("Out", "Doubtful", "Day-To-Day", "Suspension")}

    # Tommy 12/01: one alert per injury episode, not every Out <-> Day-To-Day flip.
    # An episode starts when a player appears on the report after being off it for 3+ days.
    # Status changes inside an episode alert only for MY players (they matter for my lineup).
    today_s = datetime.now(timezone.utc).date().isoformat()
    episodes = state.get("episodes")
    baseline = episodes is None
    episodes = state.setdefault("episodes", {})
    fresh = set()
    for r in rows:
        prev = episodes.get(r["pid"])
        if not baseline and (prev is None or (date.fromisoformat(today_s) - date.fromisoformat(prev)).days > 2):
            fresh.add(r["pid"])
        episodes[r["pid"]] = today_s
    for pid in [k for k, v in episodes.items() if (date.fromisoformat(today_s) - date.fromisoformat(v)).days > 7]:
        del episodes[pid]
    changed = [r for r in rows if f"{r['pid']}:{r['status']}" not in seen]
    mine_now = frozenset()
    if any(r["pid"] not in fresh for r in changed):
        mine_now = my_ids(state)
    new = [r for r in changed if r["pid"] in fresh or r["pid"] in mine_now or r["name"] in cfg["my_players"]]
    with ThreadPoolExecutor(max_workers=8) as ex:  # 先平行抓新傷兵的數據
        stats_list = list(ex.map(lambda r: get_stats(cache, r["pid"], year, cfg), new))

    silent = first_run and not alert_existing
    absence = state.setdefault("absence", {})
    absence_before = json.dumps(absence, sort_keys=True)
    absence_first = not absence  # first run of this feature: build the baseline, don't alert on old returns
    track_absences(cfg, cache, state, absence, rows, year, dry, silent or absence_first)
    if first_run:
        log(f"首次執行:目前共 {len(rows)} 則傷病,"
            + ("僅列出不推播(加 --alert-existing 可一併推播)" if silent else "全部依規則推播"))
    hits = 0
    league = None  # 有關鍵傷病時才連 ESPN 聯盟,平常每 5 分鐘的檢查不打擾 ESPN
    for inj, s in zip(new, stats_list):
        if not is_key_player(s, cfg):
            continue
        hits += 1
        if league is None and not silent:
            from espn_league import league_sets
            league = league_sets()
        taken, mine = league or (frozenset(), frozenset())
        reps = suggest_replacements(cache, inj, s, year, hurt_ids, cfg, taken)
        ab = absence.get(inj["pid"]) or {}
        last = ab["last"] if ab.get("last") is not None else last_played(inj["pid"])
        head, body, short = build_message(inj, s, reps, cfg, mine, bool(taken), severity(inj, last))
        print(f"\n{'=' * 60}\n{head}\n{body}", flush=True)
        if not dry and not silent:
            notify(cfg, head, body, short)
    if not new:
        log("沒有新的傷病更新")
    elif not hits:
        log(f"{len(new)} 則新傷病,但都不是先發/場均超過 {cfg['min_minutes']} 分鐘的球員")

    new_seen = sorted(f"{r['pid']}:{r['status']}" for r in rows)
    if first_run or new_seen != state.get("seen") or json.dumps(absence, sort_keys=True) != absence_before \
            or episodes_before != json.dumps(episodes, sort_keys=True):  # 沒變就不寫檔,雲端才不會每次都產生 commit
        state["seen"] = new_seen
        save_json(STATE_PATH, state)
    cache.save()


POS_IMPACT = {1.0: "同位置,影響大", 0.5: "相鄰位置,可能受影響"}


ROLE_MIN = 20  # only returners who average 20+ min can squeeze a teammate's role
PRE_DAYS = 7  # warn this many days before a long-absent teammate's ESPN return date


def my_ids(state):
    """My ESPN roster ids, cached 6 h in state so the 5-minute job doesn't log in to ESPN every run."""
    c = state.get("mine_cache") or {}
    if time.time() - c.get("t", 0) < 6 * 3600 and c.get("ids"):
        return frozenset(c["ids"])
    from espn_league import league_sets
    _, mine = league_sets()
    if mine:
        state["mine_cache"] = {"t": time.time(), "ids": sorted(mine)}
    return mine


def role_lines(cache, year, cfg, a, mates):
    g0 = POS_GROUP.get(a.get("pos"))
    out = []
    for p in mates:
        ms = get_stats(cache, p["id"], year, cfg) or {}
        fit = POS_FIT.get((g0, POS_GROUP.get(p["pos"])), 0.15) if g0 else 0.6
        out.append(f"• {p['name']} ({p['pos']}) 場均 {ms.get('min', 0):.1f} 分鐘 → {POS_IMPACT.get(fit, '位置不同,影響較小')}")
    return out


def track_absences(cfg, cache, state, absence, rows, year, dry, silent):
    """Tommy 11/30: when a teammate of one of my players comes back from an absence of more than two weeks,
    warn first that my player's role/minutes may shrink.
    absence = {pid: {name, team, tid, pos, last, status, alerted, ...}} for players listed Out/Doubtful/Suspended."""
    if len(rows) < 20:  # a broken/empty injury feed would look like everyone "returned"
        return
    by = {r["pid"]: r for r in rows}
    out_now = [r for r in rows if r["status"] in OUT_LIKE]
    need = [r for r in out_now if r["pid"] not in absence or absence[r["pid"]].get("last") is None]
    with ThreadPoolExecutor(max_workers=8) as ex:
        lasts = list(ex.map(lambda r: last_played(r["pid"]), need))
    for r, last in zip(need, lasts):
        absence.setdefault(r["pid"], {})["last"] = last
    for r in out_now:
        absence[r["pid"]].update(name=r["name"], team=r["team"], tid=r["tid"], pos=r["pos"], status=r["status"],
                                 alerted=False, comment=r.get("comment", "")[:200], return_date=r.get("return_date", ""))
    returning = []
    for pid, a in list(absence.items()):
        r = by.get(pid)
        if r and r["status"] in OUT_LIKE:
            continue
        long_, _ = severity({"comment": a.get("comment", ""), "status": "Out"}, a.get("last"))
        if long_ and not a.get("alerted"):
            returning.append((pid, dict(a), r["status"] if r else "Available"))
        if r:
            a["status"], a["alerted"] = r["status"], True
        else:
            del absence[pid]  # off the injury report: cleared
    today = datetime.now(timezone.utc).date()
    soon = []
    for pid, a in absence.items():
        if a.get("status") not in OUT_LIKE or a.get("pre_alerted") or not a.get("return_date"):
            continue
        ahead = (date.fromisoformat(a["return_date"]) - today).days
        if 0 <= ahead <= PRE_DAYS and severity({"comment": a.get("comment", ""), "status": "Out"}, a.get("last"))[0]:
            soon.append((pid, a, ahead))
    if silent:
        returning = []  # baseline run: past returns are old news; upcoming returns (soon) are still worth a heads-up
    if not (returning or soon):
        return
    mine = my_ids(state)
    if not mine:
        return  # couldn't read my roster; try again next run
    for pid, a, ahead in soon:
        a["pre_alerted"] = True
        mates = [p for p in get_roster(cache, a["tid"]) if p["id"] in mine and p["id"] != pid] if a.get("tid") else []
        if not mates:
            continue
        s = get_stats(cache, pid, year, cfg)
        if (s or {}).get("min", 0) < ROLE_MIN:
            continue  # bench player: his return won't squeeze anyone
        gone = (today - date.fromisoformat(a["last"])).days if a.get("last") else None
        head = f"⏳ [{a['team']}] {a['name']} 長期缺陣,ESPN 預計 {a['return_date'][5:]} 回來(還有 {ahead} 天)"
        body = [f"已缺 {gone} 天(上次出賽 {a['last'][5:]})" if gone is not None else "本季還沒出賽",
                f"{a['name']}:{line(s)}({season_label(s.get('season'))})" if s else a["name"],
                "⚠️ 先提醒:他回來後,你同隊的球員角色可能被壓縮:"] + role_lines(cache, year, cfg, a, mates)
        body.append("ESPN 預計回歸日常常不準;真的回來時會再通知一次。")
        print(f"\n{'=' * 60}\n{head}\n" + "\n".join(body), flush=True)
        if not dry:
            notify(cfg, head, "\n".join(body), f"{a['name']} 快回來了,注意 " + "、".join(p["name"] for p in mates))
    for pid, a, st in returning:
        mates = [p for p in get_roster(cache, a["tid"]) if p["id"] in mine and p["id"] != pid] if a.get("tid") else []
        if not mates:
            continue
        s = get_stats(cache, pid, year, cfg)
        if (s or {}).get("min", 0) < ROLE_MIN:
            continue
        gone = (datetime.now(timezone.utc).date() - date.fromisoformat(a["last"])).days if a.get("last") else None
        _, zh = STATUS_ZH.get(st, ("🟢", "可以出賽"))
        head = f"🔄 [{a['team']}] {a['name']} 長期缺陣後要回來了:{zh}({st})"
        body = [f"缺席 {gone} 天(上次出賽 {a['last'][5:]})" if gone is not None else "本季還沒出賽",
                f"{a['name']}:{line(s)}({season_label(s.get('season'))})" if s else a["name"],
                "⚠️ 你同隊的球員角色可能被壓縮:"] + role_lines(cache, year, cfg, a, mates)
        body.append("建議:看他回來頭 2–3 場,你的球員分鐘數有沒有掉,再決定要不要換。")
        print(f"\n{'=' * 60}\n{head}\n" + "\n".join(body), flush=True)
        if not dry:
            notify(cfg, head, "\n".join(body), f"{a['name']} 回歸,注意 " + "、".join(p["name"] for p in mates))


def setup_telegram(cfg):
    """用 config.json 裡的 bot token 自動找出 chat id 並寫回設定檔。"""
    token = cfg["notify"]["telegram_bot_token"]
    if not token:
        log("請先在 config.json 的 notify.telegram_bot_token 填入 BotFather 給你的 token")
        return
    d = get_json(f"https://api.telegram.org/bot{token}/getUpdates")
    chats = [u[k]["chat"] for u in (d or {}).get("result", [])
             for k in ("message", "channel_post", "my_chat_member") if k in u]
    if not chats:
        log("找不到對話。請先在 Telegram 打開你的 bot,按 Start 並傳一句話,再重新執行此指令")
        return
    chat = chats[-1]
    raw = load_json(CONFIG_PATH, {})
    raw.setdefault("notify", {})["telegram_chat_id"] = str(chat["id"])
    save_json(CONFIG_PATH, raw)
    cfg["notify"]["telegram_chat_id"] = str(chat["id"])
    name = chat.get("first_name") or chat.get("title") or chat.get("username") or ""
    log(f"已綁定 Telegram 對話 {name}({chat['id']}),寫入 config.json")
    notify(cfg, "✅ NBA Fantasy 提醒已連線", "之後有先發/主力球員傷病會即時傳到這裡。", "")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="NBA Fantasy 傷病即時提醒")
    ap.add_argument("--once", action="store_true", help="只檢查一次")
    ap.add_argument("--dry", action="store_true", help="只印出,不推播")
    ap.add_argument("--alert-existing", action="store_true", help="首次執行也推播現有傷病")
    ap.add_argument("--test-notify", action="store_true", help="送測試通知")
    ap.add_argument("--setup-telegram", action="store_true", help="自動綁定 Telegram chat id")
    args = ap.parse_args()

    cfg = load_config()
    if args.setup_telegram:
        setup_telegram(cfg)
        return
    if args.test_notify:
        notify(cfg, "🧪 NBA Fantasy 提醒測試", "推播設定正常。\n建議關注:球員A、球員B", "可關注:球員A、球員B")
        log("已送出測試通知")
        return

    cache, state = Cache(), load_json(STATE_PATH, {})
    log(f"開始監控,每 {cfg['poll_seconds']} 秒檢查一次 (Ctrl+C 結束)")
    while True:
        try:
            check(cfg, cache, state, args.dry, args.alert_existing)
        except Exception as e:
            log(f"檢查失敗,稍後重試: {e}")
        if args.once:
            break
        time.sleep(cfg["poll_seconds"])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
