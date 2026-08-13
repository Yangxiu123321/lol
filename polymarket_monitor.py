#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Polymarket 胜率监测器
====================================
通过 Polymarket 公开 API 监测指定比赛 / 市场的胜率(概率)变化。

数据来源(均无需鉴权):
  - Gamma API(市场元数据): https://gamma-api.polymarket.com
  - CLOB API(实时盘口):     https://clob.polymarket.com

功能:
  * 按 比赛事件 slug / 市场 slug / Polymarket 网址 / 关键词搜索 定位目标
  * 定时轮询各结果 token 的 bid/ask,取中间价作为胜率
  * 概率变化超过阈值时,在终端打出带时间戳的告警(涨绿跌红)
  * 二选一(两支队伍)的胜负市场两结果互补,只显示第一个结果,告警/CSV 同理
  * --lol-stats 可选:同时显示 LOL 比赛实时数据(进行时间/击杀/金币/塔/龙/CS),
    数据来自 Riot 官方公开直播接口 + 官网赛程页,全程无需 API key
  * 可选 --csv 记录完整历史、--webhook 推送告警(通用 JSON POST)
  * 仅依赖 Python3 标准库,无需 pip 安装任何东西

用法示例:
  python3 polymarket_monitor.py --event dota2-boombo-og-2026-08-12
  python3 polymarket_monitor.py --event dota2-boombo-og-2026-08-12 --interval 10 --threshold 1.5
  python3 polymarket_monitor.py --search "champions league"
  python3 polymarket_monitor.py --url https://polymarket.com/event/xxx --csv history.csv
  python3 polymarket_monitor.py --slug some-market-slug --once

  # 自动监测当天 esports 分类下的 LOL 比赛(胜负率实时变化)
  python3 polymarket_monitor.py --lol-today
  python3 polymarket_monitor.py --lol-today --date 2026-08-14 --threshold 2 --csv lol_hist.csv

  # 只监测指定局/系列的胜率(--game 可逗号分隔或重复)
  python3 polymarket_monitor.py --lol-today --game series   # 只看系列总胜率
  python3 polymarket_monitor.py --lol-today --game 1        # 只看 Game 1 胜率
  python3 polymarket_monitor.py --lol-today --game 1,2      # 只看 Game 1/2

  # 同时显示比赛实时数据(进行时间/击杀/金币/塔/龙/CS,来自 Riot 公开直播接口)
  python3 polymarket_monitor.py --lol-today --lol-stats
  python3 polymarket_monitor.py --event lol-wb-nip-2026-08-13 --game 1 --lol-stats
"""

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, date, timedelta, timezone

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
USER_AGENT = "polymarket-prob-monitor/1.0"
DEFAULT_INTERVAL = 10          # 默认轮询间隔(秒)
DEFAULT_THRESHOLD = 1.0        # 默认告警阈值(百分点)
MAX_RETRIES = 3
TIMEOUT = 15
POLL_DELAY = 0.05              # 单次轮询内请求间的间隔,避免触发限流
# LOL 在 Gamma sports 里的系列 id(slug: league-of-legends,属于 esports 分类)
LOL_SERIES_ID = 10311

# ---- LOL 实时比赛数据(Riot 官方公开接口,无需 API key) ----
# 官网赛程页是服务端渲染的 Next.js,内嵌完整赛程 JSON(含 Riot gameId),
# 直接抓 HTML 即可,不需要 x-api-key(该 key 现为服务端持有,已无法从网页获取)。
LOL_ESPORT_URL = "https://lolesports.com/schedule"
LIVESTATS_BASE = "https://feed.lolesports.com/livestats/v1/window"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
LOL_SCHED_REFRESH = 120  # 赛程页抓取间隔(秒),比轮询慢,捕捉比赛开/合局状态


# --------------------------------------------------------------------------- #
# 基础 HTTP 工具
# --------------------------------------------------------------------------- #

def http_get_json(url, timeout=TIMEOUT, retries=MAX_RETRIES):
    """GET 并解析 JSON,带指数退避重试。"""
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt, 8))
    raise last_err


def http_post_json(url, payload, timeout=TIMEOUT, retries=MAX_RETRIES):
    """POST JSON 并解析返回。"""
    last_err = None
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json",
                         "User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt, 8))
    raise last_err


def parse_json_field(obj, key):
    """Gamma API 中 outcomes/outcomePrices/clobTokenIds 是双重编码字符串,这里解一层。"""
    v = obj.get(key)
    if isinstance(v, str):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            return v
    return v


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_prob(p):
    """None -> '--',否则保留一位小数的百分数。"""
    return "--" if p is None else f"{p:.1f}%"


# --------------------------------------------------------------------------- #
# 目标解析:把用户输入的 slug / 网址 / 关键词 变成 market 列表
# --------------------------------------------------------------------------- #

def url_to_target(url):
    """从 Polymarket 网址里提取 slug 和类型(event 或 market)。"""
    path = url.split("?", 1)[0].rstrip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 2:
        kind, slug = parts[-2], parts[-1]
        if kind in ("event", "market"):
            return kind, slug
    raise ValueError(f"无法从网址中识别目标: {url}")


def fetch_event(event_slug):
    """拉取一个比赛事件的完整 JSON。"""
    return http_get_json(f"{GAMMA_BASE}/events/slug/{event_slug}")


def fetch_event_markets(event_slug):
    """拉取一个比赛事件下的全部市场(只保留 active 且未结算的)。"""
    data = fetch_event(event_slug)
    markets = data.get("markets", []) or []
    markets = [m for m in markets
               if m.get("active") and not m.get("closed")]
    return markets


def fetch_single_market(slug):
    """拉取单个市场。"""
    m = http_get_json(f"{GAMMA_BASE}/markets/slug/{slug}")
    return m if m and m.get("active") and not m.get("closed") else None


def fetch_lol_events(day):
    """拉取某天(UTC)的 LOL 比赛事件。LOL 系列事件按 endDate 划分日期,
    用 series_id + end_date 范围过滤,事件列表自带 markets。"""
    start = day.strftime("%Y-%m-%dT00:00:00Z")
    end = day.strftime("%Y-%m-%dT23:59:59Z")
    url = (f"{GAMMA_BASE}/events?series_id={LOL_SERIES_ID}"
           f"&end_date_min={urllib.parse.quote(start)}"
           f"&end_date_max={urllib.parse.quote(end)}&limit=500")
    d = http_get_json(url)
    evs = d if isinstance(d, list) else d.get("events", [])
    prefix = day.strftime("%Y-%m-%d")
    return [e for e in evs if e.get("endDate", "").startswith(prefix)]


# 常见 LOL 联赛代码 -> 标题匹配用正则(带词边界,避免 lpl 误匹配 lplol 等)
LEAGUES = {
    "lck": r"\blck\b",
    "lpl": r"\blpl\b",
    "lec": r"\blec\b",
    "lcs": r"\blcs\b",
    "msi": r"\bmsi\b",
    "worlds": r"\bworlds\b",
    "ljl": r"\bljl\b",
    "pcs": r"\bpcs\b",
    "vcs": r"\bvcs\b",
    "cblol": r"\bcblol\b",
    "lta": r"\blta\b",
    "lcp": r"\blcp\b",
    "nlc": r"\bnlc\b",
    "nacl": r"(?:nacl|north american challengers)",
    "lplol": r"\blplol\b",
    "prime": r"prime league",
    "lfl": r"\blfl\b",
    "ebl": r"\bebl\b",
    "les": r"\bles\b",
    "tcl": r"\btcl\b",
    "arabian": r"arabian league",
    "hitpoint": r"hitpoint",
    "road": r"road of legends",
}


def league_matches(title, leagues):
    """判断比赛标题是否属于指定联赛之一。未知代码按独立词匹配,带空格的按短语匹配。"""
    tl = (title or "").lower()
    for lg in leagues:
        if lg in LEAGUES:
            pat = LEAGUES[lg]
        elif " " in lg:
            pat = re.escape(lg)
        else:
            pat = r"\b" + re.escape(lg) + r"\b"
        if re.search(pat, tl):
            return True
    return False


# 非胜负类的细节市场关键词(一血、击杀、盘口、大龙等),--lol-today 默认不监测
DETAIL_KW = ["o/u", "over/under", "total kills", "first blood", "first tower",
             "baron", "dragon", "inhibitor", "quadra", "penta", "odd/even",
             "win 2", "win 3", "win 1", "score", "handicap", "map", "kills",
             "team with", "team to", "match length"]


def is_winner_market(m):
    """胜负类市场:系列胜负 或 单局(Game 1/2/3...)胜负,排除一血/击杀等明细市场。"""
    ql = (m.get("question") or "").lower()
    return not any(k in ql for k in DETAIL_KW)


# 单局胜负市场的题目标识(Game N Winner / Winner of Game N),slug 形如 ...-gameN
GAME_WIN_RES = [
    re.compile(r"game\s*(\d+)\s*winner", re.IGNORECASE),
    re.compile(r"winner\s+of\s+game\s*(\d+)", re.IGNORECASE),
]


def market_game_number(m):
    """单局胜负市场返回局数(1/2/3...),系列胜负返回 None。"""
    q = m.get("question") or ""
    for rx in GAME_WIN_RES:
        mm = rx.search(q)
        if mm:
            return int(mm.group(1))
    sm = re.search(r"-game(\d+)$", m.get("slug") or "")
    if sm:
        return int(sm.group(1))
    return None


def build_want(args):
    """构造市场过滤器。

    默认只保留胜负类市场(--all-markets 时保留全部);
    指定 --game 时只保留对应局(或系列)的胜负市场。
    """
    games = getattr(args, "game", None)
    if games:
        want_series = any(g == "series" for g in games)
        want_nums = [g for g in games if isinstance(g, int)]

        def want(m):
            if not is_winner_market(m):
                return False
            n = market_game_number(m)
            return (want_series and n is None) or n in want_nums
        return want
    return (lambda m: True) if getattr(args, "all_markets", False) \
        else is_winner_market


def add_market(markets, seen, m):
    if m and m.get("slug") and m["slug"] not in seen and m.get("active") and not m.get("closed"):
        seen.add(m["slug"])
        markets.append(m)


def resolve_targets(args):
    """解析用户输入,记录来源,返回初始 market 列表。"""
    args.resolved_events = list(args.event)
    args.resolved_slugs = list(args.slug)
    args.lol_day = None

    for url in args.url:
        kind, slug = url_to_target(url)
        if kind == "market":
            args.resolved_slugs.append(slug)
        else:
            args.resolved_events.append(slug)

    if args.search:
        args.resolved_events.extend(search_and_pick(args.search, args.limit))

    if getattr(args, "lol_today", False):
        day = (date.fromisoformat(args.date) if args.date else date.today())
        args.lol_day = day
        leagues = [lg.strip().lower()
                   for part in getattr(args, "league", []) or []
                   for lg in part.split(",") if lg.strip()]
        args.lol_leagues = leagues
        tag = "全部" if not leagues else f"{'/'.join(l.upper() for l in leagues)}"
        print(f"[{now_str()}] 目标: 当天({day}) LOL 比赛({tag}联赛)")

    return refresh_markets(args)


def refresh_markets(args):
    """按记录下来的来源重新拉取市场(轮询时刷新,不会再次交互)。
    会自动纳入当天新开盘的 LOL 比赛。"""
    markets, seen = [], set()
    # 事件类目标默认只监测系列与各单局胜负;--game 时只监测指定局/系列;--all-markets 才纳入一血/击杀等细节
    want = build_want(args)
    # 记录本次监测涉及的所有 LOL 事件(--lol-stats 时用于抓取比赛实时数据)
    lol_events = []
    for slug in args.resolved_events:
        ev = fetch_event(slug)
        if slug.startswith("lol-") or (ev.get("title") or "").startswith("LoL"):
            lol_events.append(ev)
        for m in (ev.get("markets") or []):
            if want(m):
                add_market(markets, seen, m)
    for slug in args.resolved_slugs:
        add_market(markets, seen, fetch_single_market(slug))
    if getattr(args, "lol_day", None):
        for ev in fetch_lol_events(args.lol_day):
            if (getattr(args, "lol_leagues", None)
                    and not league_matches(ev.get("title"), args.lol_leagues)):
                continue
            lol_events.append(ev)
            for m in (ev.get("markets") or []):
                if want(m):
                    add_market(markets, seen, m)
    args.lol_events = lol_events
    return markets


def search_and_pick(query, limit=5):
    """关键词搜索 -> 列出候选比赛事件 -> 交互选择(逗号分隔序号,回车=第一个)。"""
    data = http_get_json(f"{GAMMA_BASE}/public-search?q={urllib.parse.quote(query)}&limit={limit}")
    events = data.get("events", []) or []
    events = [e for e in events if e.get("markets")]

    if not events:
        print("没有搜索到匹配的比赛。")
        sys.exit(1)

    print(f"搜索 “{query}” 共找到 {len(events)} 个事件:\n")
    for i, ev in enumerate(events, 1):
        active = [m for m in (ev.get("markets") or [])
                  if m.get("active") and not m.get("closed")]
        title = ev.get("title") or ev.get("ticker") or ev.get("slug")
        print(f"  [{i}] {title}")
        print(f"      slug: {ev.get('slug')}  活跃市场: {len(active)} 个")
        for m in active[:3]:
            print(f"        · {m.get('question', '')[:70]}")
        if len(active) > 3:
            print(f"        · ... 等 {len(active)} 个")
        print()

    choice = input("选择要监测的事件(逗号分隔序号,直接回车选第 1 个): ").strip()
    if not choice:
        idxs = [1]
    else:
        idxs = [int(x) for x in choice.split(",") if x.strip()]
    return [events[i - 1]["slug"] for i in idxs if 1 <= i <= len(events)]


# --------------------------------------------------------------------------- #
# 概率获取
# --------------------------------------------------------------------------- #

def collect_tokens(markets):
    """返回 [(token_id, side)] 列表,side 取 BUY(最优买价)与 SELL(最优卖价)各一条。"""
    pairs = []
    for m in markets:
        tokens = parse_json_field(m, "clobTokenIds") or []
        for t in tokens:
            pairs.append((t, "BUY"))
            pairs.append((t, "SELL"))
    return pairs


def fetch_clob_mid_map(token_pairs, chunk=400):
    """批量调用 CLOB /prices 获取中间价,返回 {token_id: mid_price}。
    接口对单次请求体有大小限制(约 500 项),超出需分块。"""
    mids = {}
    for i in range(0, len(token_pairs), chunk):
        batch = token_pairs[i:i + chunk]
        body = [{"token_id": t, "side": s.lower()} for t, s in batch]
        data = http_post_json(f"{CLOB_BASE}/prices", body)
        for token_id, sides in data.items():
            vals = [float(v) for v in sides.values() if v is not None]
            mids[token_id] = sum(vals) / len(vals) if vals else None
    return mids


def market_probabilities(market, mid_map, args):
    """
    返回 [(outcome, 概率百分比), ...]
    优先用 CLOB 中间价;缺失时回退到 Gamma 的 outcomePrices 快照。
    """
    outcomes = parse_json_field(market, "outcomes") or []
    snapshot = parse_json_field(market, "outcomePrices") or []
    tokens = parse_json_field(market, "clobTokenIds") or []

    result = []
    for i, outcome in enumerate(outcomes):
        prob = None
        if args.source == "clob" and i < len(tokens):
            mid = mid_map.get(tokens[i])
            if mid is not None:
                prob = mid * 100.0
        if prob is None and i < len(snapshot):
            try:
                prob = float(snapshot[i]) * 100.0
            except (TypeError, ValueError):
                prob = None
        result.append((outcome, prob))
    return result


def display_probs(market, probs):
    """决定展示哪些结果。

    二选一(两支队伍/两个互斥结果)的胜负市场,两结果互补,
    只保留第一个结果即可(另一支的概率 = 100% - 该值)。
    """
    if len(probs) == 2:
        return probs[:1]
    return probs


# --------------------------------------------------------------------------- #
# 输出与告警
# --------------------------------------------------------------------------- #

class Colors:
    GREEN = "\033[32m"
    RED = "\033[31m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def color(text, c):
    return f"{c}{text}{Colors.RESET}"


def alert_line(ts, mkt, outcome, old, new, colored=True):
    d = new - old
    arrow = "▲" if d > 0 else "▼"
    sig = "+" if d > 0 else ""
    bar = "#" * int(min(abs(d) / 2, 30)) or "·"
    body = (f"[{ts}] {mkt} | {outcome}: "
            f"{fmt_prob(old)} -> {fmt_prob(new)} ({sig}{d:.1f}pp {arrow}) {bar}")
    if colored:
        c = Colors.GREEN if d > 0 else Colors.RED
        body = f"[{ts}] {mkt} | {outcome}: " + color(
            f"{fmt_prob(old)} -> {fmt_prob(new)} ({sig}{d:.1f}pp {arrow})", c)
    print(body)


def summary_line(ts, mkt, probs, colored=True):
    parts = [f"{o}: {fmt_prob(p)}" for o, p in probs]
    print(f"[{ts}] {mkt} | {' | '.join(parts)}")


# --------------------------------------------------------------------------- #
# LOL 实时比赛数据(Riot livestats + 官网赛程页,全程无需 API key)
# --------------------------------------------------------------------------- #

def fetch_schedule_html():
    """抓取官网赛程页 HTML(服务端渲染,内嵌完整赛程 JSON,含 Riot gameId)。"""
    req = urllib.request.Request(LOL_ESPORT_URL,
                                 headers={"User-Agent": BROWSER_UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def parse_schedule(html):
    """从赛程页 HTML 解析出:比赛列表 + teamId -> 队伍名 映射。"""
    matches, team_map = [], {}
    for blk in re.findall(r'"__typename":"EventMatch".{0,40000}?"streams"',
                          html, re.S):
        mm = re.search(r'"__typename":"Match","id":"(\d+)","state":"(\w+)"', blk)
        mt = re.search(r'"startTime":"([^"]+)"', blk)
        teams = []
        arr = re.search(r'"matchTeams":\[(.*?)\]', blk, re.S)
        if arr:
            # 把 matchTeams 数组按 "MatchTeam" 标记切开,逐个解析两支队伍
            for part in arr.group(1).split('"__typename":"MatchTeam"')[1:]:
                head = part[:900]
                tm = re.search(r'"id":"(\d+):(\d+)"', head)
                nm = re.search(r'"name":"([^"]+)"', head)
                if tm and nm:
                    tid = tm.group(2)
                    cd = re.search(r'"code":"([A-Z0-9]{2,5})"', head)
                    teams.append({"teamId": tid, "name": nm.group(1),
                                  "code": cd.group(1) if cd else ""})
                    team_map.setdefault(tid, nm.group(1))
        games = [{"number": int(n), "id": g, "state": s}
                 for g, s, n in re.findall(
                     r'"__typename":"Game","id":"(\d+)","state":"(\w+)","number":(\d+)',
                     blk)]
        if mm and teams and games:
            matches.append({"id": mm.group(1), "state": mm.group(2),
                            "startTime": mt.group(1) if mt else "",
                            "teams": teams, "games": games})
    return matches, team_map


def refresh_lol_schedule(args):
    """定时抓取并缓存赛程(默认每 120s),返回 (matches, team_map)。"""
    now = time.monotonic()
    if (getattr(args, "lol_schedule", None) is not None
            and now - getattr(args, "lol_sched_at", 0) < LOL_SCHED_REFRESH):
        return args.lol_schedule, args.lol_team_map
    try:
        matches, team_map = parse_schedule(fetch_schedule_html())
        args.lol_schedule, args.lol_team_map = matches, team_map
        args.lol_sched_at = time.monotonic()
    except Exception as e:  # noqa: BLE001
        if not getattr(args, "lol_sched_warned", False):
            print(f"[{now_str()}] [警告] 抓取 lolesports 赛程失败({e}),"
                  f"LOL 实时数据暂不可用,稍后自动重试")
            args.lol_sched_warned = True
    return (getattr(args, "lol_schedule", None) or []), \
           (getattr(args, "lol_team_map", None) or {})


def event_team_names(ev):
    """从 LOL 事件里取两支队伍名:优先用胜负市场 outcomes,回退解析标题。"""
    for m in (ev.get("markets") or []):
        if is_winner_market(m):
            out = parse_json_field(m, "outcomes") or []
            if len(out) >= 2:
                return out[:2]
    mt = re.match(r"LoL:\s*(.+?)\s+vs\s+(.+?)\s*\(BO", ev.get("title") or "")
    if mt:
        return [mt.group(1).strip(), mt.group(2).strip()]
    return []


def norm_team(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def match_schedule(matches, ev):
    """把 Polymarket LOL 事件按队伍名匹配到官网赛程里的比赛(允许双向包含)。"""
    names = event_team_names(ev)
    if len(names) < 2:
        return None
    n1, n2 = norm_team(names[0]), norm_team(names[1])
    for m in matches:
        if len(m["teams"]) < 2:
            continue
        s1, s2 = norm_team(m["teams"][0]["name"]), norm_team(m["teams"][1]["name"])
        if ((n1 in s1 or s1 in n1) and (n2 in s2 or s2 in n2)) or \
           ((n1 in s2 or s2 in n1) and (n2 in s1 or s1 in n2)):
            return m
    return None


def livestats_start():
    """构造 livestats 的 startingTime:当前 UTC 往前 120s,取整到 10s。"""
    t = datetime.now(timezone.utc) - timedelta(seconds=120)
    s = int(t.timestamp())
    s -= s % 10
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_livestats(game_id, starting_time):
    """拉取一局比赛的实时数据窗口,返回原始 JSON;失败返回 None。"""
    url = f"{LIVESTATS_BASE}/{game_id}?startingTime={starting_time}"
    try:
        return http_get_json(url, retries=1)
    except Exception:  # noqa: BLE001
        return None


def fmt_game_time(sec):
    sec = int(sec or 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def team_stats_str(team, label):
    """一队的实时数值:'WBG 11杀 41.2k金 2塔 1大龙 3龙 200CS'。"""
    if not team:
        return f"{label} --"
    kills = team.get("totalKills", 0)
    gold = (team.get("totalGold") or 0) / 1000.0
    cs = sum(p.get("creepScore", 0) for p in team.get("participants") or [])
    dragons = len(team.get("dragons") or [])
    return (f"{label} {kills}杀 {gold:.1f}k金 {team.get('towers', 0)}塔 "
            f"{team.get('barons', 0)}大龙 {dragons}龙 {cs}CS")


def lol_stats_line(ev, matches, team_map, ts):
    """返回某 LOL 事件的实时统计显示行;比赛未直播时返回 None。"""
    m = match_schedule(matches, ev)
    if not m:
        return None
    live = next((g for g in m["games"] if g["state"] == "inProgress"), None)
    if live is None:
        live = next((g for g in m["games"] if g["state"] not in ("unstarted", "")),
                    None)
    if live is None:
        return None
    data = fetch_livestats(live["id"], livestats_start())
    if not data or not (data.get("frames") or []):
        return None
    frame = data["frames"][-1]
    if frame.get("gameState") in ("finished", "completed"):
        return None
    gm = data.get("gameMetadata") or {}
    blu_id = (gm.get("blueTeamMetadata") or {}).get("esportsTeamId")
    red_id = (gm.get("redTeamMetadata") or {}).get("esportsTeamId")

    def label(tid, fb):
        for t in m["teams"]:
            if t["teamId"] == tid:
                return t["code"] or t["name"]
        return team_map.get(tid) or fb

    l1 = label(blu_id, "蓝方")
    l2 = label(red_id, "红方")
    codes = " vs ".join((t["code"] or t["name"]) for t in m["teams"][:2])
    return (f"[{ts}] ⚔ {codes} G{live['number']} "
            f"直播中 {fmt_game_time(frame.get('gameTime'))} | "
            f"{team_stats_str(frame.get('blueTeam') or {}, l1)} | "
            f"{team_stats_str(frame.get('redTeam') or {}, l2)}")


def warn_unmatched_lol_events(args, sched):
    """一次性提示:有些 LOL 事件没在官网赛程页找到,直播数据不可用。"""
    if not sched:
        return
    warned = getattr(args, "lol_unmatched_warned", set())
    for ev in getattr(args, "lol_events", []):
        slug = ev.get("slug") or ""
        if slug in warned:
            continue
        if match_schedule(sched, ev) is None:
            warned.add(slug)
            name = ev.get("title") or slug
            if len(name) > 60:
                name = name[:60] + "…"
            print(f"[{now_str()}] [提示] 未在官网赛程找到 \"{name}\","
                  f"--lol-stats 直播数据不可用(可能改期/换对手或不在赛程页)")
    args.lol_unmatched_warned = warned


# --------------------------------------------------------------------------- #
# 监测主循环
# --------------------------------------------------------------------------- #

def setup_csv(path):
    if not path:
        return None
    new = not os.path.exists(path)
    f = open(path, "a", newline="", encoding="utf-8")
    w = csv.writer(f)
    if new:
        w.writerow(["timestamp", "event", "market_slug", "question",
                    "outcome", "prob_pct", "delta_pct"])
    return f, w


def send_webhook(url, text):
    """通用 webhook:POST {"text": text}。可对接企业微信/钉钉/Slack 等。"""
    try:
        http_post_json(url, {"text": text}, retries=1)
    except Exception as e:  # noqa: BLE001
        print(f"[{now_str()}] [警告] webhook 推送失败: {e}")


def run_monitor(markets, args):
    if not markets:
        print("没有找到活跃的目标市场,退出。")
        sys.exit(1)

    if args.sort:
        order = {"liquidity": "liquidityNum",
                 "volume": "volumeNum",
                 "volume24hr": "volume24hr"}
        key = order.get(args.sort)
        if key:
            markets.sort(key=lambda m: float(m.get(key) or 0), reverse=True)

    csv_out = setup_csv(args.csv)
    colored = sys.stdout.isatty() and not args.no_color

    # 每个 (market_slug, outcome) 的上一次概率与基线
    last = {}
    baseline = {}
    init_done = False
    failed_polls = 0

    print(f"[{now_str()}] 开始监测 {len(markets)} 个市场"
          f"(间隔 {args.interval}s,阈值 {args.threshold}pp,"
          f"价格源 {args.source})")
    print("=" * 78)

    try:
        while True:
            ts = now_str()
            mid_map = {}
            try:
                # 每轮重新拉取市场列表:clob 源能带上新出现的子市场,gamma 源能刷新快照
                markets = refresh_markets(args)
                if args.source == "clob":
                    mid_map = fetch_clob_mid_map(collect_tokens(markets))
                failed_polls = 0
            except Exception as e:  # noqa: BLE001
                failed_polls += 1
                print(f"[{ts}] [警告] 拉取数据失败({failed_polls} 次): {e}")
                if failed_polls >= 5:
                    print(f"[{now_str()}] 连续失败过多,退出。")
                    break
                time.sleep(args.interval)
                continue

            changed_any = False
            for m in markets:
                mkt = m.get("slug", "?")
                probs = display_probs(m, market_probabilities(m, mid_map, args))
                q = (m.get("question") or mkt)[:60]

                # 首次快照:打汇总,不做告警
                if not init_done:
                    summary_line(ts, mkt, probs, colored)
                    for o, p in probs:
                        last[(mkt, o)] = p
                        baseline.setdefault((mkt, o), p)
                    continue

                for o, p in probs:
                    key = (mkt, o)
                    prev = last.get(key)
                    if prev is None or p is None:
                        last[key] = p
                        continue
                    d = p - prev
                    last[key] = p
                    if abs(d) >= args.threshold:
                        changed_any = True
                        alert_line(ts, mkt, o, prev, p, colored)
                        if args.webhook:
                            send_webhook(args.webhook,
                                         f"Polymarket 胜率变动: {mkt} | {o} "
                                         f"{fmt_prob(prev)} -> {fmt_prob(p)} "
                                         f"({'+' if d > 0 else ''}{d:.1f}pp)")

                if csv_out and any(p is not None for _, p in probs):
                    for o, p in probs:
                        if p is None:
                            continue
                        key = (mkt, o)
                        bl = baseline.get(key)
                        csv_out[1].writerow([ts, "", mkt, q, o, f"{p:.2f}",
                                             "" if bl is None else f"{p - bl:.2f}"])

            if init_done and not changed_any and args.verbose:
                for m in markets:
                    probs = display_probs(m, market_probabilities(m, mid_map, args))
                    summary_line(ts, m["slug"], probs, colored)
            init_done = True

            # --lol-stats:每个轮询输出进行中比赛的实时数据(击杀/金币/资源/时间)
            if getattr(args, "lol_stats", False):
                sched, team_map = refresh_lol_schedule(args)
                warn_unmatched_lol_events(args, sched)
                for ev in getattr(args, "lol_events", []):
                    line = lol_stats_line(ev, sched, team_map, ts)
                    if line:
                        print(line)

            if csv_out:
                csv_out[0].flush()

            if args.once:
                print("=" * 78)
                print(f"[{now_str()}] --once 快照完成。")
                break

            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"\n[{now_str()}] 用户中断,退出。")
    finally:
        if csv_out:
            csv_out[0].close()


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

def parse_games(val):
    """'series,1,2' -> ['series', 1, 2];支持 total 作为 series 的别名。"""
    out = []
    for part in val.split(","):
        p = part.strip().lower()
        if p in ("series", "total"):
            out.append("series")
        elif p.isdigit() and 1 <= int(p) <= 5:
            out.append(int(p))
        else:
            raise argparse.ArgumentTypeError(
                f"无法识别的 game: {part!r}(支持 series/total 或 1-5)")
    if not out:
        raise argparse.ArgumentTypeError("--game 不能为空")
    return out


def main():
    p = argparse.ArgumentParser(
        prog="polymarket_monitor.py",
        description="监测 Polymarket 上指定比赛的胜率变化(告警 + CSV 历史)。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    target = p.add_argument_group("目标选择(可组合使用,--search 为独立交互模式)")
    target.add_argument("--event", action="append", default=[],
                        help="比赛事件 slug,监测该事件下的全部市场,可重复")
    target.add_argument("--slug", action="append", default=[],
                        help="单个市场 slug,可重复")
    target.add_argument("--url", action="append", default=[],
                        help="Polymarket 网址(/event/ 或 /market/),可重复")
    target.add_argument("--search", metavar="QUERY",
                        help="关键词搜索比赛事件,交互选择后监测")
    target.add_argument("--limit", type=int, default=5,
                        help="--search 时的候选数量(默认 5)")
    target.add_argument("--lol-today", action="store_true",
                        help="自动监测当天 esports 分类下的 LOL 比赛")
    target.add_argument("--date", metavar="YYYY-MM-DD",
                        help="配合 --lol-today 指定日期,默认今天")
    target.add_argument("--league", action="append", default=[], metavar="LCK",
                        help="配合 --lol-today 按联赛过滤,可重复或逗号分隔"
                             "(如 --league LCK,LPL)。常用代码: LCK LPL LEC LCS "
                             "MSI WORLDS LJL PCS VCS CBLOL LTA LCP NLC NACL 等")
    target.add_argument("--all-markets", action="store_true",
                        help="事件类目标(--event/--url/--lol-today)监测全部市场"
                             "(含一血/击杀等细节);默认只监测系列与各单局胜负")
    target.add_argument("--game", type=parse_games, metavar="GAMES",
                        help="只监测指定局/系列的胜负市场,逗号分隔或重复指定"
                             "(series=系列总胜率,或 1-5 表示单局)。"
                             "如 --game series / --game 1 / --game 1,2。"
                             "默认监测全部胜负市场")
    target.add_argument("--lol-stats", action="store_true",
                        help="配合 LOL 监测,每个轮询显示进行中比赛的实时数据"
                             "(进行时间/击杀/金币/塔/龙/CS)。数据来自 Riot 官方"
                             "公开直播接口与官网赛程页,无需 API key")

    opt = p.add_argument_group("监测参数")
    opt.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                     help=f"轮询间隔秒数(默认 {DEFAULT_INTERVAL})")
    opt.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                     help=f"告警阈值,单位百分点(默认 {DEFAULT_THRESHOLD})")
    opt.add_argument("--source", choices=["clob", "gamma"], default="clob",
                     help="价格源:clob=实时盘口中间价(默认);gamma=Gamma 快照")
    opt.add_argument("--sort", choices=["liquidity", "volume", "volume24hr"],
                     default="liquidity",
                     help="市场展示排序(默认按流动性)")

    out = p.add_argument_group("输出")
    out.add_argument("--csv", metavar="FILE", help="把历史追加写入 CSV")
    out.add_argument("--webhook", metavar="URL",
                     help="每次告警 POST {\"text\": ...} 到该网址")
    out.add_argument("--once", action="store_true",
                     help="只拉一次快照后退出(可用于 cron)")
    out.add_argument("--verbose", action="store_true",
                     help="每次轮询都打印全部市场汇总行")
    out.add_argument("--no-color", action="store_true", help="关闭 ANSI 颜色")

    args = p.parse_args()

    if not any([args.event, args.slug, args.url, args.search, args.lol_today]):
        p.error("请至少指定 --event / --slug / --url / --search / --lol-today 之一")
    if args.date and not args.lol_today:
        p.error("--date 只能配合 --lol-today 使用")

    markets = resolve_targets(args)
    run_monitor(markets, args)


if __name__ == "__main__":
    main()
