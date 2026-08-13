#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Polymarket 当天 LOL 比赛查询
===============================
列出 Polymarket 上 esports 分类下,指定日期的所有 League of Legends 比赛,
并显示每个市场的当前胜率。

数据来源:
  - Gamma API: https://gamma-api.polymarket.com (无需鉴权)
  - LOL 官方赛程: https://lolesports.com/schedule (SSR 内嵌数据,无需鉴权,
    用于显示准确的比赛开赛时间;Polymarket 只提供结算时间)

用法:
  python3 lol_today.py              # 默认今天,显示未结束比赛(系列+各单局胜负率)
  python3 lol_today.py 2026-08-14   # 指定日期
  python3 lol_today.py --league LCK,LPL   # 按联赛过滤
  python3 lol_today.py --series-only      # 只显示系列胜负,不显示各局
  python3 lol_today.py --all-markets      # 展开每个比赛的全部市场
  python3 lol_today.py --include-closed   # 连已结束的比赛一起显示
  python3 lol_today.py --min-volume 1000   # 只显示成交量 >= 1000 的比赛
  python3 lol_today.py --no-time          # 不抓官网赛程,显示 Polymarket 结算时间
"""

import argparse
import datetime
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA_BASE = "https://gamma-api.polymarket.com"
USER_AGENT = "polymarket-lol-today/1.0"
# LOL 系列在 Gamma 里的 id (sports 端点的 series=10311, seriesSlug=league-of-legends)
LOL_SERIES_ID = 10311
TZ = datetime.timezone(datetime.timedelta(hours=8))  # 北京时间展示
# LOL 官方赛程页:SSR 内嵌完整赛程 JSON,提供准确的比赛开赛时间(UTC)
# /schedule 及 /en-US/schedule 会按地域 307/308 重定向(urllib 不自动跟随 308),
# 用跟随重定向后的稳定地址 /en-US
RIOT_SCHED_URL = "https://lolesports.com/en-US"
RIOT_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def get(url, retries=3):
    last_err = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(1)
    raise last_err


def fetch_day_lol_events(day):
    """拉取 series_id=10311 中 endDate 落在 day 当天的事件(列表自带 markets)。"""
    start = day.strftime("%Y-%m-%dT00:00:00Z")
    end = day.strftime("%Y-%m-%dT23:59:59Z")
    url = (f"{GAMMA_BASE}/events?series_id={LOL_SERIES_ID}"
           f"&end_date_min={urllib.parse.quote(start)}"
           f"&end_date_max={urllib.parse.quote(end)}&limit=500")
    d = get(url)
    evs = d if isinstance(d, list) else d.get("events", [])
    # 只保留 endDate 确实在今天的事件(接口范围查询偶有边界数据)
    out = []
    for ev in evs:
        ed = ev.get("endDate", "")
        if ed.startswith(day.strftime("%Y-%m-%d")):
            out.append(ev)
    out.sort(key=lambda e: e.get("endDate", ""))
    return out


def fetch_riot_schedule():
    """抓取 lolesports.com 官网赛程页,解析出每场比赛 {start_utc, league, teams}。

    官网页面是 Next.js SSR,赛程以 JSON 内嵌在 HTML 里(EventMatch 对象),
    无需 API key。返回可能包含多个联赛(LCK/LPL/LEC/...)。
    """
    req = urllib.request.Request(RIOT_SCHED_URL, headers={"User-Agent": RIOT_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read().decode("utf-8", "ignore")

    pat = '"__typename":"EventMatch"'
    seen = {}
    start = 0
    while True:
        i = html.find(pat, start)
        if i == -1:
            break
        brace = html.rfind("{", 0, i)          # 对象起始 '{'
        depth, k = 0, brace
        for k in range(brace, len(html)):
            if html[k] == "{":
                depth += 1
            elif html[k] == "}":
                depth -= 1
                if depth == 0:
                    break
        try:
            obj = json.loads(html[brace:k + 1])
            if obj.get("matchTeams"):
                seen[obj["id"]] = {
                    "start_utc": obj.get("startTime"),
                    "league": (obj.get("league") or {}).get("name"),
                    "teams": [(t.get("code"), t.get("name"))
                              for t in obj["matchTeams"]],
                }
        except Exception:  # noqa: BLE001
            pass
        start = k + 1
    return list(seen.values())


def _norm(s):
    """队伍名归一化:去空格/符号、小写,便于匹配。"""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _names_match(a, b):
    """两个归一化队名是否对应(相等,或一方是另一方的子串)。"""
    return a == b or (len(a) >= 4 and a in b) or (len(b) >= 4 and b in a)


def extract_teams(title):
    """从 Polymarket 标题 'LoL: A vs B (BOx) - 联赛' 提取两队名。"""
    m = re.search(r"LoL:\s*(.*?)\s+vs\.?\s+(.*?)\s*\(BO", title, re.I)
    if not m:
        return None
    a = m.group(1).strip()
    b = re.split(r"\s*\(BO", m.group(2).strip())[0].strip()
    return a, b


def match_start_time(title, schedule):
    """在官网赛程中按两队名匹配,返回比赛开赛时间(UTC ISO 字符串)或 None。"""
    t = extract_teams(title)
    if not t or not schedule:
        return None
    na, nb = _norm(t[0]), _norm(t[1])
    cands = []
    for sch in schedule:
        names = [_norm(x[1]) for x in sch["teams"]]
        if len(names) < 2:
            continue
        if (_names_match(na, names[0]) and _names_match(nb, names[1]) or
                _names_match(na, names[1]) and _names_match(nb, names[0])):
            cands.append(sch)
    if len(cands) == 1:
        return cands[0]["start_utc"]
    return None


# 非胜负类的细节市场关键词(盘口、击杀、首杀等)
DETAIL_KW = ["o/u", "over/under", "total kills", "first blood", "first tower",
             "baron", "dragon", "inhibitor", "quadra", "penta", "odd/even",
             "win 2", "win 3", "win 1", "score", "handicap", "map", "kills",
             "team with", "team to", "match length"]


def is_winner_market(m):
    """胜负类市场:系列胜负 或 单局(Game 1/2/3...)胜负,排除盘口与明细市场。"""
    ql = (m.get("question") or "").lower()
    return not any(k in ql for k in DETAIL_KW)


def game_label(m):
    """市场标签:系列 / 第 N 场。"""
    mth = re.search(r"game\s*(\d+)", m.get("question") or "", re.I)
    return f"第{mth.group(1)}场" if mth else "系列"


def game_sort_key(m):
    """排序键:系列排最前,然后按第几场排序。"""
    mth = re.search(r"game\s*(\d+)", m.get("question") or "", re.I)
    return (0,) if not mth else (int(mth.group(1)),)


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


def market_probs(m):
    """解析市场 outcomes + outcomePrices,返回 [(outcome, 百分比)]。"""
    outs, prices = m.get("outcomes"), m.get("outcomePrices")
    try:
        outs = json.loads(outs) if isinstance(outs, str) else outs
        prices = json.loads(prices) if isinstance(prices, str) else prices
    except (json.JSONDecodeError, TypeError):
        return []
    pct = []
    for o, pr in zip(outs or [], prices or []):
        if pr not in (None, ""):
            try:
                pct.append((o, float(pr) * 100))
            except (TypeError, ValueError):
                continue
    return pct


def main():
    p = argparse.ArgumentParser(description="列出 Polymarket 当天 LOL 比赛及胜率")
    p.add_argument("date", nargs="?", default=None, help="日期 YYYY-MM-DD,默认今天")
    p.add_argument("--min-volume", type=float, default=0,
                   help="只显示成交量 >= 该值的比赛(默认全部)")
    p.add_argument("--include-closed", action="store_true",
                   help="连已结束的比赛一起显示(默认只显示未结束的)")
    p.add_argument("--league", action="append", default=[], metavar="LCK",
                   help="按联赛过滤,可重复或逗号分隔(如 --league LCK,LPL),"
                        "常用代码: LCK LPL LEC LCS MSI WORLDS LJL PCS VCS "
                        "CBLOL LTA LCP NLC NACL LJLOL PRIME LFL EBL LES TCL 等")
    p.add_argument("--all-markets", action="store_true",
                   help="显示每个比赛的全部市场(默认显示系列与各单局胜负)")
    p.add_argument("--series-only", action="store_true",
                   help="只显示系列胜负,不显示各单局(Game 1/2/3)胜负")
    p.add_argument("--sort", choices=["time", "volume"], default="time",
                   help="比赛排序:time=开赛时间(默认), volume=成交量降序")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--no-time", action="store_true",
                   help="不抓 LOL 官网赛程,显示 Polymarket 的结算时间(默认用官网开赛时间)")
    args = p.parse_args()

    # 展开 --league: 支持重复参数与逗号分隔
    leagues = [lg.strip().lower()
               for part in args.league for lg in part.split(",") if lg.strip()]

    day = (datetime.date.today() if not args.date
           else datetime.date.fromisoformat(args.date))
    evs = fetch_day_lol_events(day)

    rows = []
    for ev in evs:
        if args.min_volume and (ev.get("volume") or 0) < args.min_volume:
            continue
        if not args.include_closed and ev.get("closed"):
            continue
        if leagues and not league_matches(ev.get("title"), leagues):
            continue
        rows.append(ev)

    if not rows:
        print(f"{day} 没有符合条件的 LOL 比赛。")
        sys.exit(0)

    if args.sort == "volume":
        rows.sort(key=lambda e: e.get("volume") or 0, reverse=True)

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return

    # 抓官网赛程用于显示真实开赛时间;失败则回退 Polymarket 结算时间
    schedule = []
    if not args.no_time:
        try:
            schedule = fetch_riot_schedule()
        except Exception as e:  # noqa: BLE001
            print(f"[提示] 拉取 LOL 官网赛程失败,改用 Polymarket 结算时间: {e}",
                  file=sys.stderr)

    print(f"=== Polymarket LOL 比赛 {day}(共 {len(rows)} 场) ===")
    for i, ev in enumerate(rows, 1):
        status = "进行中" if not ev.get("closed") else "已结束"
        st_utc = match_start_time(ev.get("title"), schedule) if schedule else None
        if st_utc:
            ko = datetime.datetime.fromisoformat(st_utc.replace("Z", "+00:00"))
            time_str = ko.astimezone(TZ).strftime("%Y-%m-%d %H:%M")
        else:
            ed = datetime.datetime.fromisoformat(ev["endDate"].replace("Z", "+00:00"))
            time_str = (ed.astimezone(TZ).strftime("%Y-%m-%d %H:%M") + "(结算)")
        print(f"\n[{i}] {ev.get('title')}")
        print(f"    开赛(北京时间): {time_str}   状态: {status}  "
              f"成交量: {ev.get('volume', 0):,.0f}")
        print(f"    slug: {ev.get('slug')}")
        markets = [m for m in (ev.get("markets") or [])
                   if m.get("active") and not m.get("closed")]
        if not markets:
            print("      (无活跃市场)")
            continue
        if args.all_markets:
            shown = markets
        else:
            winner = [m for m in markets if is_winner_market(m)]
            if args.series_only:
                winner = [m for m in winner if not re.search(
                    r"game\s*\d", m.get("question") or "", re.I)]
            shown = sorted(winner, key=game_sort_key) if winner else markets[:1]
        for m in shown:
            probs = market_probs(m)
            line = " | ".join(f"{o} {p:.1f}%" for o, p in probs) if probs else "--"
            print(f"      [{game_label(m)}] {m.get('question', '')[:55]}")
            print(f"        {line}")


if __name__ == "__main__":
    main()
