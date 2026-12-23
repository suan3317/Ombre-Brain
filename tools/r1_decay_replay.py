#!/usr/bin/env python3
"""
tools/r1_decay_replay.py — R-1 衰减修订 · 默认浮现的静态反事实回放
========================================
只读分析脚本，不属于施工：只读一份去掉正文和桶名的元数据 JSON（由
tools/r1_extract.py 在副本上导出），在内存里模拟"接下来 60 个来过的日子，每天
睁眼一次默认浮现"。不碰任何桶、不连网。

它不是历史还原：没有历史请求的录像，起点是导出那一刻的库，模拟期间没有检索、
没有强信号、没有触碰。

用法：
  python tools/r1_decay_replay.py verify  data.json            # 和真引擎逐项对账
  python tools/r1_decay_replay.py run     data.json days.json  # 各步出数(JSON 到 stdout)
  python tools/r1_decay_replay.py lanes   data.json days.json  # 修订 2、3:翻页
  python tools/r1_decay_replay.py fallout data.json days.json  # 修订 3:新桶掉出主段后等多久
  python tools/r1_decay_replay.py past    snap.json days.json  # 往回截的主段
days.json: {"<家>": {"A": [...], "A_from": "YYYY-MM-DD"|null, "B": [...]}}，
一天从早上 7 点切。A_from 之前没有确证，按日历天算；null = 全程没有确证。
========================================
"""
from __future__ import annotations

import json
import math
import os
import random
import statistics
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import decay_engine as de  # noqa: E402

LAM, GRACE, HALF, SCALE = 0.05, 0.5, 72.0, 2.0
QUOTA = {"high": 4, "mid": 4, "low": 2}
BANDS = ("high", "mid", "low")
DAYS, RUNS = 60, 200
KNEE = 30


def ts(x):
    return datetime.fromisoformat(x) if x else None


def sday(t: datetime) -> date:
    return (t - timedelta(hours=7)).date()


# ---------- 钟 ----------
class Clock:
    """natural = 自然时间(线上现状)；A / B = 来过的日子，整天计数。"""

    def __init__(self, kind, now0, days=None, unknown_before=None):
        self.kind, self.now0, self.cache = kind, now0, {}
        if kind != "natural":
            self.days = sorted(date.fromisoformat(d) for d in days)
            self.unknown = date.fromisoformat(unknown_before) if unknown_before else None

    def age(self, x: datetime, t: int) -> float:
        if self.kind == "natural":
            return max(0.0, (self.now0 + timedelta(days=t) - x).total_seconds() / 86400)
        d0, d1 = sday(x), sday(self.now0)
        k = d0
        if k not in self.cache:
            n = sum(1 for d in self.days if d0 < d <= d1 and not (self.unknown and d < self.unknown))
            if self.unknown:
                n += max(0, (min(self.unknown - timedelta(days=1), d1) - d0).days)
            if d0 > d1:  # 模拟期间才出生的新桶:出生那天起算,不是从模拟第 0 天起算
                n = -(d0 - d1).days
            self.cache[k] = n
        return float(max(0, self.cache[k] + t))


def make_clock(kind, now0, days):
    if kind == "natural":
        return Clock("natural", now0)
    if kind == "A":
        # 全程没有确证 → 全部按日历天
        frm = days.get("A_from") or (sday(now0) + timedelta(days=1)).isoformat()
        return Clock("A", now0, days["A"], frm)
    return Clock("B", now0, days["B"])


# ---------- 分数 ----------
def tail(shape, lam, d):
    """d<=30 指数；之后接长尾。lam 是有效衰减率(低档宽限时减半)。"""
    if shape == "exp" or d <= KNEE:
        return math.exp(-lam * d)
    k = math.exp(-lam * KNEE)
    if shape == "power":
        return k * (KNEE / d) ** (lam * KNEE)
    if shape == "slow":
        return k * math.exp(-lam / 5 * (d - KNEE))
    if shape == "log":
        return k / (1 + lam * KNEE * math.log(d / KNEE))
    raise ValueError(shape)


def axis(r, t, clock, shape, rounded):
    imp = r["importance"]
    s = r["streak"]
    lam = LAM * (GRACE if imp < 6 and s < 5 else 1)
    v = imp * tail(shape, lam, clock.age(r["created_t"], t))
    if imp < 6 and s >= 10:
        v *= 1 - 0.125
    b = 0.0
    if r["lmg_t"]:
        b = SCALE * math.exp(-clock.age(r["lmg_t"], t) * 24 / HALF)
    return (round(v, 4) + round(b, 4)) if rounded else v + b


def old_score(r, t, now0):
    """calculate_score 的普通路径(非 pinned/feel/seed)。"""
    imp, ac = r["importance"], max(1.0, float(r["activation_count"] or 1))
    x = r["la_t"] or r["created_t"]
    d = max(0.0, (now0 + timedelta(days=t) - x).total_seconds() / 86400)
    ar = min(1.0, max(0.0, r["arousal"]))
    ew, tw = 1 + ar * 0.8, 1 + math.exp(-d * 24 / 36)
    c = tw * .7 + ew * (1 - .7) if d <= 3 else ew * .7 + tw * (1 - .7)
    f = (0.02 if r["digested"] else 0.05) if r["resolved"] else 1.0
    u = 1.5 if ar > .7 and not r["resolved"] else 1.0
    return round(imp * ac ** .3 * math.exp(-LAM * d) * c * f * u, 4)


# ---------- 数据 ----------
def prep(row):
    r = dict(row)
    r["importance"] = max(1, min(10, int(r["importance"] if r["importance"] is not None else 5)))
    r["arousal"] = float(r["arousal"] if r["arousal"] is not None else .3)
    r["valence"] = float(r["valence"] if r["valence"] is not None else .5)
    r["streak"] = int(r["semantic_unused_streak"] or 0)
    r["created_t"], r["la_t"], r["lmg_t"] = ts(r["created"]), ts(r["last_active"]), ts(r["last_meaningful_at"])
    r["band"] = de.band_of(r["importance"])
    return r


def is_superseded(r, now):
    """标了被取代、且生效时间已到；没写生效时间的视为已生效。"""
    return bool(r.get("superseded_by")) and (not r.get("effective_at") or ts(r["effective_at"]) <= now)


NON_DYN = ("permanent", "feel", "plan", "letter", "self", "i")


def eligible(r):
    return (r["can"] and not r["anchor"] and not r["seed"] and not r["resolved"] and r["type"] not in NON_DYN
            and not r["pinned"] and not r["protected"] and not r["dont_surface"])


class Home:
    def __init__(self, d):
        self.now0 = ts(d["now"])
        self.MT, self.MR, self.min_weight = d["MT"], d["MR"], float(d["min_weight"])
        self.rows = [prep(r) for r in d["rows"]]
        self.pins = [r for r in self.rows if (r["pinned"] or r["protected"] or r["type"] == "permanent")
                     and r["can"] and r["type"] != "letter" and not r["anchor"]]
        b = self.MT
        for p in self.pins:
            if p["tok_cat"] <= b:
                b -= p["tok_cat"]
        self.budget = b


# ---------- 一次睁眼 ----------
class Rule:
    def __init__(self, name, clock="natural", min_weight=None, order="legacy", cold="front", shape="exp",
                 rounded=True, rotate=False, passive=True, superseded_out=False):
        self.__dict__.update(locals())


def rank_day(home, rule, clock, t, extra=()):
    """当天的候选和排序(与随机无关,可以按天缓存)。"""
    now = home.now0 + timedelta(days=t)
    mw = home.min_weight if rule.min_weight is None else rule.min_weight
    pool = [r for r in home.rows + [x for x in extra if x["born"] <= t] if eligible(r)
            and not (rule.superseded_out and is_superseded(r, now))
            and old_score(r, t, home.now0) >= mw]
    by = {b: [] for b in BANDS}
    for r in pool:
        by[r["band"]].append((axis(r, t, clock, rule.shape, rule.rounded), r))
    if rule.order == "legacy":
        def key(vr):
            v, r = vr
            return (v, (r["la_t"] or r["created_t"]).timestamp(), (r["arousal"] or .3) * (r["valence"] or .5), r["importance"])
        # 原实现先 band_ranked 归一化再稳定排序:同键时保留候选列表原来的次序
        for b in BANDS:
            by[b].sort(key=key, reverse=True)
    else:
        for b in BANDS:
            by[b].sort(key=lambda vr: (vr[0], vr[1]["id"]), reverse=True)
    cold = [r for r in pool if int(r["activation_count"] or 0) == 0 and r["importance"] >= 8]
    val = {r["id"]: (BANDS[::-1].index(b), v) for b in BANDS for v, r in by[b]}
    seven = now - timedelta(days=7)
    dorm = [r for r in pool if (int(r["activation_count"] or 0) == 0 and r["importance"] >= 8)
            or (r["importance"] >= 9 and (r["la_t"] or r["created_t"]) < seven)]
    chance = [r for r in home.rows if r["can"] and r["resolved"] and r["type"] not in ("feel", "plan", "letter")
              and not r["pinned"] and not r["seed"] and not (rule.superseded_out and is_superseded(r, now))]
    return dict(pool=pool, by={b: [r for _, r in by[b]] for b in BANDS}, cold=cold, val=val, dorm=dorm, chance=chance)


def wake(home, rule, day, rng, rot):
    q = [r for b in BANDS for r in day["by"][b][:QUOTA[b]]]
    if rule.cold == "front":
        cs = day["cold"][:2]
        ids = {r["id"] for r in cs}
        rest = [r for r in q if r["id"] not in ids]
        if len(cs) + len(rest) > 1 and len(rest) > 1:
            p = rest[1:20]
            rng.shuffle(p)
            rest = [rest[0]] + p + rest[20:]
        cand = (cs + rest)[:home.MR]
        cand.sort(key=lambda r: day["val"][r["id"]], reverse=True)
    elif rule.cold == "quota":
        hi = day["by"]["high"]
        cs = [r for r in hi if int(r["activation_count"] or 0) == 0][:2]
        ids = {r["id"] for r in cs}
        keep = {r["id"] for r in cs + [r for r in hi if r["id"] not in ids][:QUOTA["high"] - len(cs)]}
        cand = ([r for r in hi if r["id"] in keep] + [r for b in ("mid", "low") for r in day["by"][b][:QUOTA[b]]])[:home.MR]
    else:
        cand = q[:home.MR]
    left, main, blocked = home.budget, [], False
    for r in cand:
        if r["tok_short"] > left:
            blocked = True
            break
        main.append(r)
        left -= r["tok_short"]
    seen = {r["id"] for r in cand}
    out = dict(main=main, dormant=[], chance=[], rotate=[], tokens=0)
    if rule.passive:
        p = [r for r in day["dorm"] if r["id"] not in seen]
        if p and not blocked:
            rng.shuffle(p)
            for r in p[:2]:
                if r["tok_full"] > left:
                    blocked = True
                    break
                out["dormant"].append(r)
                left -= r["tok_full"]
    if rule.rotate and not blocked:
        if isinstance(rot, Pages):
            out["rotate"] = rot.turn(day, {x["id"] for x in main}, left)
            left -= sum(r["tok_full"] for r in out["rotate"])
        for lane in rot.lanes(day):
            r = lane[0].pick(lane[1], {x["id"] for x in main}, left)
            if r:
                out["rotate"].append(r)
                left -= r["tok_full"]
    if not blocked and rng.random() < 0.03:
        p = [r for r in day["chance"] if r["id"] not in seen]
        if p:
            rng.shuffle(p)
            for r in p[:3]:
                if r["tok_full"] > left:
                    break
                out["chance"].append(r)
                left -= r["tok_full"]
    out["tokens"] = home.budget - left
    if rot:
        rot.shown([r["id"] for k in ("main", "rotate", "chance") for r in out[k]])
    return out


class Rotation:
    """一圈名单冻结;露过面(主段也算)就划掉;轮完再开下一圈。"""

    def __init__(self, first="id"):
        self.last, self.queue, self.n, self.circles, self.first = {}, [], 0, [], first
        self.size = 0

    def lanes(self, day):
        return [(self, day["pool"])]

    def pick(self, pool, main_ids, left):
        self.n += 1
        ok = {r["id"]: r for r in pool}
        self.queue = [i for i in self.queue if i in ok and i not in main_ids]
        if not self.queue:
            if self.size:
                self.circles.append((self.size, self.n - self.start))
            if self.first == "old":
                order = sorted(ok, key=lambda i: (self.last.get(i, 0), ok[i]["created_t"], i))
            elif self.first == "page":
                order = list(ok)  # pool 已按主段次序排好:接着主段往下翻
            else:
                order = sorted(ok, key=lambda i: (self.last.get(i, 0), i))
            self.size, self.start = len(order), self.n
            self.queue = [i for i in order if i not in main_ids]
        for i in self.queue:
            if ok[i]["tok_full"] <= left:
                return ok[i]
        return None

    def shown(self, ids):
        s = set(ids)
        for i in s:
            self.last[i] = self.n
        self.queue = [i for i in self.queue if i not in s]


class TwoLanes:
    """修订 2:高档一条道、中低档一条道(中排完再排低),每次各出至多 1 条。"""

    def __init__(self, first="page"):
        self.hi, self.lo = Rotation(first), Rotation(first)
        self.circles, self.size, self.queue = [], 0, []

    def lanes(self, day):
        by = day["by"]
        return [(self.hi, by["high"]), (self.lo, by["mid"] + by["low"])]

    def shown(self, ids):
        self.hi.shown(ids)
        self.lo.shown(ids)


class Page:
    """一档的翻页:开圈时冻结本档名单(按主段次序);中途掉出主段、名单里没有的接队尾。

    count_main=True:开圈时正在主段的也算进名单(掉下来就不接)——只作对照。"""

    def __init__(self, append, count_main=False):
        self.append, self.count_main, self.queue, self.members = append, count_main, [], set()
        self.circles, self.size, self.start = [], 0, 0

    def take(self, pool, busy, left, wake_no):
        ok = {r["id"]: r for r in pool}
        self.queue = [i for i in self.queue if i in ok and i not in busy]
        if self.append and self.members:
            new = [i for i in ok if i not in self.members and i not in busy]
            self.queue += new
            self.members |= set(new)
        if not self.queue:
            fresh = [i for i in ok if i not in busy]
            if not fresh:
                return None
            if self.size:
                self.circles.append((self.size, wake_no - self.start))
            self.queue, self.members = fresh, set(ok if self.count_main else fresh)
            self.size, self.start = len(fresh), wake_no
        return next((ok[i] for i in self.queue if ok[i]["tok_full"] <= left), None)

    def seen(self, ids):
        self.queue = [i for i in self.queue if i not in ids]


class Pages:
    """修订 3:高档道 + 中低档道(中低 2:1 穿插);没东西可翻的让位;合计至多 2 条。"""

    def __init__(self, append=True, count_main=False):
        self.p = {b: Page(append, count_main) for b in BANDS}
        self.n = self.step = 0
        self.circles, self.size, self.queue = [], 0, []

    def lanes(self, day):
        return []

    def turn(self, day, main_ids, left):
        self.n += 1
        busy, got = set(main_ids), []

        def one(lane):
            nonlocal left
            if lane == "high":
                order = ["high"]
            else:
                order = ["low", "mid"] if self.step % 3 == 2 else ["mid", "low"]
            for b in order:
                r = self.p[b].take(day["by"][b], busy, left, self.n)
                if r:
                    if lane != "high" and b == order[0]:
                        self.step += 1
                    busy.add(r["id"])
                    got.append(r)
                    left -= r["tok_full"]
                    return True
            return False

        a, b = one("high"), one("midlow")
        if not a and b:
            one("midlow")
        elif a and not b:
            one("high")
        return got

    def shown(self, ids):
        for p in self.p.values():
            p.seen(set(ids))


# ---------- 对账 ----------
def verify(data):
    """用同一串随机种子,和真引擎 surface_default 在副本上的输出逐项比。"""
    for h, d in data.items():
        home = Home(d)
        now0 = home.now0

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return now0
        de.datetime = FakeDT
        eng = de.DecayEngine({}, None)
        bad = 0
        clk = Clock("natural", now0)
        for r in home.rows:
            if r["type"] in NON_DYN or r["pinned"] or r["protected"] or r["seed"] or r["anchor"]:
                continue
            m = {k: r[k] for k in ("importance", "arousal", "activation_count", "created", "last_active",
                                   "last_meaningful_at", "semantic_unused_streak", "resolved", "digested")}
            bad += abs(eng.calculate_score(m) - old_score(r, 0, now0)) > 1.5e-4
            bad += abs(eng.retention(m, now0) + eng.activity_bonus(m, now0) - axis(r, 0, clk, "exp", True)) > 1.5e-4
        rule = Rule("base")
        day = rank_day(home, rule, clk, 0)
        same = 0
        for s, ref in enumerate(d["ref"]):
            o = wake(home, rule, day, random.Random(s), None)
            mine = {"浮现记忆": o["main"], "久未浮现": o["dormant"], "偶然想起": o["chance"]}
            same += all([r["id"] for r in v] == ref.get(k, []) for k, v in mine.items())
        print(f"{h}: 分数不一致 {bad} 条;整次输出(主段次序+久未浮现+偶遇)一致 {same}/{len(d['ref'])}")


# ---------- 指标 ----------
def mr(v):
    v = list(v)
    if not v:
        return None
    return [round(statistics.median(v), 3), round(min(v), 3), round(max(v), 3)]


def simulate(home, rule, clock, ev, extra=(), runs=RUNS, rot_first="id"):
    days = [rank_day(home, rule, clock, t, extra) for t in range(1, DAYS + 1)]
    acc = {k: [] for k in ("overlap", "streak", "tokens", "main_n", "bands_ok", "empty")}
    base = [r for r in home.rows if eligible(r)]
    old = {b: {r["id"] for r in base if r["band"] == b and ev.age(r["created_t"], OLD_AT[0]) > KNEE} for b in BANDS}
    recent = {b: {r["id"] for r in base if r["band"] == b and ev.age(r["created_t"], 0) <= KNEE} for b in BANDS}
    m0 = home.now0.date().replace(day=1)
    month = {r["id"] for r in base if r["band"] == "mid" and sday(r["created_t"]) >= m0}
    xid = {x["id"] for x in extra}
    cov = {k: {b: [] for b in BANDS} for k in ("old_main", "old_any", "recent_main", "recent_any")}
    mon, new, newwait, leak, circles, everm = [], [], [], 0, [], {}
    dist_main = []
    for s in range(runs):
        rng, rot = random.Random(10_000 + s), (Rotation(rot_first) if rule.rotate else None)
        prev, run, best, ms, anys, ov = None, {}, (0, ""), set(), set(), []
        first = {}
        for t, day in enumerate(days, 1):
            o = wake(home, rule, day, rng, rot)
            ids = [r["id"] for r in o["main"]]
            act = [r for k in ("main", "dormant", "rotate", "chance") for r in o[k]]
            now = home.now0 + timedelta(days=t)
            leak += sum(r["dont_surface"] or r["anchor"] or r["seed"] for r in act)
            everm["sup"] = everm.get("sup", 0) + sum(is_superseded(r, now) for r in act)
            if prev is not None and prev:
                ov.append(len(set(ids) & set(prev)) / len(prev))
            run = {i: run.get(i, 0) + 1 for i in ids}
            if run:
                m = max(run.items(), key=lambda kv: (kv[1], kv[0]))
                best = max(best, (m[1], m[0]))
            else:
                acc["empty"].append(t)
            prev = ids
            ms |= set(ids)
            anys |= {r["id"] for r in act}
            for i in ids:
                first.setdefault(i, t)
            want = {b: min(QUOTA[b], len(day["by"][b])) for b in BANDS}
            got = {b: sum(r["band"] == b for r in o["main"]) for b in BANDS}
            acc["bands_ok"].append(got == want)
            acc["main_n"].append(len(ids))
            acc["tokens"].append(o["tokens"])
        acc["overlap"].append(statistics.mean(ov) if ov else 0)
        acc["streak"].append(best[0])
        dist_main.append(len(ms))
        for b in BANDS:
            cov["old_main"][b].append(len(old[b] & ms))
            cov["old_any"][b].append(len(old[b] & anys))
            cov["recent_main"][b].append(len(recent[b] & ms))
            cov["recent_any"][b].append(len(recent[b] & anys))
        mon.append(len(month & ms))
        new.append(len(xid & ms))
        newwait += [first[x["id"]] - x["born"] for x in extra if x["id"] in first]
        if rot:
            circles.append((rot.circles, rot.size, len(rot.queue)))
        if s == 0:
            missed = sorted(month - ms)
            miss_recent = sorted(recent["mid"] - ms)
    d1 = days[0]["by"]["mid"]
    pos = {r["id"]: i + 1 for i, r in enumerate(d1)}
    return dict(
        rule=rule.name, clock=clock.kind, eval=ev.kind,
        pool={b: len(days[0]["by"][b]) for b in BANDS},
        old_n={b: len(old[b]) for b in BANDS}, recent_n={b: len(recent[b]) for b in BANDS},
        **{k: {b: mr(v[b]) for b in BANDS} for k, v in cov.items()},
        month_n=len(month), month_main=mr(mon), month_missed=[(i, pos.get(i)) for i in missed],
        recent_mid_missed=[(i, pos.get(i)) for i in miss_recent],
        overlap=mr(acc["overlap"]), streak=mr(acc["streak"]), distinct_main=mr(dist_main),
        main_n=mr(acc["main_n"]), quota_ok=[sum(acc["bands_ok"]), len(acc["bands_ok"])], tokens=mr(acc["tokens"]),
        leak=leak, first_empty_day=min(acc["empty"], default=None), empty_days=round(len(acc["empty"]) / runs, 1), superseded_shown=everm["sup"], new_n=len(xid), new_main=mr(new) if xid else None,
        new_wait=mr(newwait), rotation=circles[0] if circles else None,
        day1=[r["id"] for r in wake(home, rule, days[0], random.Random(1), Rotation() if rule.rotate else None)["main"]],
    )


OLD_AT = [0]


def newcomers(until=DAYS):
    rng = random.Random(7)
    out = []
    for i, t in enumerate(range(1, until + 1, 3)):
        out.append(dict(id="%012x" % rng.getrandbits(48), born=t, imp=6 + i % 2))
    return out


def make_extra(home, until=DAYS):
    ex = []
    for n in newcomers(until):
        c = (home.now0 + timedelta(days=n["born"]) - timedelta(minutes=5)).isoformat()
        r = prep(dict(id=n["id"], type="dynamic", importance=n["imp"], arousal=.3, valence=.5, activation_count=0,
                      created=c, last_active=c, last_meaningful_at=None, semantic_unused_streak=0, resolved=False,
                      digested=False, pinned=False, protected=False, anchor=False, seed=False, dont_surface=False,
                      superseded_by=None, effective_at=None, can=True, n=200, tok_full=300, tok_short=300, tok_cat=40))
        r["born"] = n["born"]
        ex.append(r)
    return ex


def rules():
    fix = dict(min_weight=0.0, order="engine", cold="none")
    out = [("natural", Rule("0 基线")), ("natural", Rule("0b 三台都2.5", min_weight=2.5)),
           ("natural", Rule("2 拆门+修排序", **fix)),
           ("natural", Rule("2c 冷启动纳入档内", **{**fix, "cold": "quota"})),
           ("day", Rule("3 换钟", **fix))]
    for s, n in (("power", "甲"), ("slow", "乙"), ("log", "丙")):
        out.append(("day", Rule(f"4{n} 尾巴", **fix, shape=s, rounded=False)))
    for s, n in (("power", "甲"), ("slow", "乙"), ("log", "丙")):
        out.append(("day", Rule(f"5{n} 轮换", **fix, shape=s, rounded=False, rotate=True, passive=False)))
    for s, n in (("power", "甲"), ("slow", "乙"), ("log", "丙")):
        out.append(("day", Rule(f"8{n} 最终(含7)", **fix, shape=s, rounded=False, rotate=True, passive=False,
                                superseded_out=True)))
    return out


def tails_ok():
    """尾巴硬项:处处为正、单调、同条件更老不占优、宽限仍占便宜。"""
    res = {}
    for s in ("power", "slow", "log"):
        ok = True
        for lam in (LAM, LAM * GRACE):
            v = [tail(s, lam, d / 4) for d in range(0, 4 * 3650)]
            ok &= all(x > 0 for x in v) and all(a > b for a, b in zip(v, v[1:]))
        ok &= all(tail(s, LAM * GRACE, d) >= tail(s, LAM, d) for d in range(3650))
        ok &= abs(tail(s, LAM, 30) - tail(s, LAM, 30.0001)) < 1e-4
        res[s] = dict(ok=ok, d60=round(tail(s, LAM, 60), 4), d120=round(tail(s, LAM, 120), 4), d240=round(tail(s, LAM, 240), 4))
    return res


def run(data, days):
    out = {"tails": tails_ok()}
    for h, d in data.items():
        home = Home(d)
        res = []
        for ck in ("A", "B"):
            ev = make_clock(ck, home.now0, days[h])
            OLD_AT[0] = 10 if (h == "rio" and ck == "B") else 0
            for kind, rule in rules():
                clk = Clock("natural", home.now0) if kind == "natural" else ev
                a = simulate(home, rule, clk, ev, runs=RUNS)
                b = simulate(home, rule, clk, ev, make_extra(home), runs=20 if rule.cold == "front" else 3)
                a["new"] = {k: b[k] for k in ("new_n", "new_main", "new_wait", "overlap", "streak", "distinct_main")}
                if rule.rotate:
                    c = simulate(home, rule, clk, ev, runs=1, rot_first="old")
                    a["rot_old_first"] = {k: c[k] for k in ("old_any", "rotation")}
                res.append(a)
        # 空窗:14 天没来,现状的钟会走,来过的日子不走
        n = Clock("natural", home.now0)
        rb = Rule("x", min_weight=0.0, order="engine", cold="none")
        x, y = ([r["id"] for b in BANDS for r in rank_day(home, rb, n, t)["by"][b][:QUOTA[b]]] for t in (1, 15))
        out[h] = dict(steps=res, sink={k: sink(home, make_clock(k, home.now0, days[h])) for k in ("natural", "A", "B")}, gap14_main_changed=len(set(x) - set(y)), eligible=sum(map(eligible, home.rows)),
                      gap14_below25=[sum(eligible(r) and old_score(r, t, home.now0) < 2.5 for r in home.rows) for t in (0, 14)],
                      superseded=[(r["id"], r["effective_at"], eligible(r)) for r in home.rows if r.get("superseded_by")])
    return out


def sink(home, clock, frac=0.2):
    """沉底:本家同档未舍入两轴最低 20% 与老分数最低 20%(同样条数)的差。"""
    out = {}
    for b in BANDS:
        p = [r for r in home.rows if eligible(r) and r["band"] == b]
        n = int(len(p) * frac)
        two = {r["id"] for r in sorted(p, key=lambda r: (axis(r, 0, clock, "exp", False), r["id"]))[:n]}
        old = {r["id"] for r in sorted(p, key=lambda r: (old_score(r, 0, home.now0), r["id"]))[:n]}
        out[b] = dict(pool=len(p), n=n, same=len(two & old))
    return out


def past(snaps, days):
    out = {}
    for key, d in snaps.items():
        h = d["home"]
        home = Home(d)
        o = {}
        for kind, rule in rules():
            for ck in (("natural",) if kind == "natural" else ("A", "B")):
                if rule.name[0] in "578":
                    continue
                dd = {k: ([x for x in v if x <= sday(home.now0).isoformat()] if isinstance(v, list) else v) for k, v in days[h].items()}
                if dd.get("A_from") and dd["A_from"] > sday(home.now0).isoformat():
                    dd["A_from"] = None
                clk = make_clock(ck, home.now0, dd)
                day = rank_day(home, rule, clk, 0)
                m = wake(home, rule, day, random.Random(1), None)["main"]
                o[f"{rule.name}|{ck}"] = [(r["id"], r["band"], r["created"][:10]) for r in m]
        out[key] = dict(eligible=sum(map(eligible, home.rows)), main=o)
    return out


def lanes(data, days, horizon=600):
    """修订 2 补跑:最终组合(尾巴甲)上,一个位 / 两条道翻页 / 两条道最老先。"""
    out = {}
    for h, d in data.items():
        home, res = Home(d), {}
        month0 = home.now0.date().replace(day=1)
        month = {r["id"] for r in home.rows if eligible(r) and r["band"] == "mid" and sday(r["created_t"]) >= month0}
        base = [r for r in home.rows if eligible(r)]
        for ck in ("A", "B"):
            ev = make_clock(ck, home.now0, days[h])
            at = 10 if (h == "rio" and ck == "B") else 0
            old = {b: {r["id"] for r in base if r["band"] == b and ev.age(r["created_t"], at) > KNEE} for b in BANDS}
            fin = dict(min_weight=0.0, order="engine", cold="none", shape="power", rounded=False, rotate=True,
                       passive=False, superseded_out=True)
            cases = {"线上": (Rule("0"), None, make_clock("natural", home.now0, None)),
                     "一个位": (Rule("8", **fin), lambda: Rotation("id"), ev),
                     "两条道": (Rule("9", **fin), lambda: TwoLanes("page"), ev),
                     "两条道·最老先": (Rule("9o", **fin), lambda: TwoLanes("old"), ev),
                     "修订3": (Rule("10", **fin), Pages, ev)}
            for name, (rule, mk, clk) in cases.items():
                daily = [rank_day(home, rule, clk, t) for t in range(1, DAYS + 1)]
                cov, tok, tok1, full, dup, nrot, q442, bad = {b: [] for b in BANDS}, [], [], [], 0, [], 0, 0
                for s in range(RUNS):
                    rng, rot, seen, done = random.Random(10_000 + s), (mk() if mk else None), set(), None
                    for t, day in enumerate(daily, 1):
                        o = wake(home, rule, day, rng, rot)
                        ids = [r["id"] for k in ("main", "dormant", "rotate", "chance") for r in o[k]]
                        dup += len(ids) - len(set(ids))
                        bad += sum(r["dont_surface"] or r["anchor"] or r["seed"] for k in ("main", "rotate") for r in o[k])
                        if rule.superseded_out:
                            bad += sum(bool(r["superseded_by"]) for k in ("main", "rotate", "chance") for r in o[k])
                        q442 += [sum(r["band"] == b for r in o["main"]) for b in BANDS] == [4, 4, 2]
                        nrot.append(len(o["rotate"]))
                        seen |= set(ids)
                        if done is None and month and month <= seen:
                            done = t
                        tok.append(o["tokens"])
                        if t <= 10:
                            tok1.append(o["tokens"])
                    full.append(done or 999)
                    for b in BANDS:
                        cov[b].append(len(old[b] & seen))
                x = dict(old={b: [mr(cov[b]), len(old[b])] for b in BANDS}, month=[len(month), mr(full)],
                         tokens=mr(tok), tokens_first10=mr(tok1), dup=dup, bad=bad, quota442=q442, rot_per_wake=mr(nrot))
                if mk:
                    rng, rot, circ, seen = random.Random(1), mk(), {}, set()
                    ls = {"高": rot.hi, "中低": rot.lo} if isinstance(rot, TwoLanes) else {"全": rot}
                    if isinstance(rot, Pages):
                        ls = {n: rot.p[b] for n, b in zip("高中低", BANDS) if any(
                            r["id"] not in {m["id"] for m in wake(home, rule, daily[0], random.Random(1), Pages())["main"]}
                            for r in daily[0]["by"][b])}
                    pool = None
                    for t in range(1, horizon + 1):
                        day = rank_day(home, rule, clk, t)
                        pool = pool or {r["id"] for r in day["pool"]}
                        o = wake(home, rule, day, rng, rot)
                        for k, v in ls.items():
                            if v.circles and k not in circ:
                                circ[k] = v.circles[0]
                        seen |= {r["id"] for q in ("main", "rotate") for r in o[q]}
                        if len(circ) == len(ls):
                            break
                    x.update(circle=circ, missed=len(pool - seen))
                res[f"{ck} {name}"] = x
        out[h] = res
    return out


def fallout(data, days, horizon=500):
    """每 3 天加一条中档新桶(一直加):前 60 次里来的 20 条,掉出主段后等几次才被翻到。"""
    out = {}
    fin = dict(min_weight=0.0, order="engine", cold="none", shape="power", rounded=False, rotate=True,
               passive=False, superseded_out=True)
    for h, d in data.items():
        home = Home(d)
        ex = make_extra(home, horizon)
        for ck in ("A", "B"):
            clk = make_clock(ck, home.now0, days[h])
            daily = [rank_day(home, Rule("10", **fin), clk, t, ex) for t in range(1, horizon + 1)]
            for name, mk in (("两条道(上一份)", TwoLanes), ("修订3 不接队尾", lambda: Pages(False)), ("修订3 开圈在主段的也算名单", lambda: Pages(True, True)), ("修订3", Pages)):
                rng, rot = random.Random(1), mk()
                inn, drop, back, dup, bad, q442, n2 = {}, {}, {}, 0, 0, 0, []
                for t, day in enumerate(daily, 1):
                    o = wake(home, Rule("10", **fin), day, rng, rot)
                    m = {r["id"] for r in o["main"]}
                    ro = {r["id"] for r in o["rotate"]}
                    ids = [r["id"] for k in ("main", "rotate", "chance") for r in o[k]]
                    dup += len(ids) - len(set(ids))
                    bad += sum(r["dont_surface"] or r["anchor"] or r["seed"] or bool(r["superseded_by"]) for r in o["main"] + o["rotate"])
                    q442 += [sum(r["band"] == b for r in o["main"]) for b in BANDS] == [4, 4, 2]
                    n2.append(len(ro))
                    for x in ex:
                        i = x["id"]
                        if x["born"] > min(t, DAYS):
                            continue
                        if i in m:
                            inn.setdefault(i, t)
                        elif i not in drop:
                            drop[i] = t
                        if i in drop and i in ro:
                            back.setdefault(i, t)
                w = {i: back[i] - drop[i] for i in back}
                left = sum(i not in back for i in drop)
                stay = [drop[i] - inn[i] for i in drop if i in inn]
                out[f"{h} {ck} {name}"] = dict(new=sum(x["born"] <= DAYS for x in ex), dropped=len(drop), back=len(back), never=left,
                                               stay=mr(stay), wait=mr(w.values()), latest_wake=max(back.values(), default=None),
                                               dup=dup, bad=bad, q442=[q442, len(daily)], rot=mr(n2),
                                               circles={k: rot.p[b].circles[:3] for k, b in zip("高中低", BANDS)} if isinstance(rot, Pages) else None)
    return out


if __name__ == "__main__":
    mode, args = sys.argv[1], [json.load(open(p, encoding="utf-8")) for p in sys.argv[2:]]
    if mode == "verify":
        verify(*args)
    else:
        json.dump({"run": run, "past": past, "lanes": lanes, "fallout": fallout}[mode](*args), sys.stdout, ensure_ascii=False, indent=1)
