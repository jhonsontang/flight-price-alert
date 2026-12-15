#!/usr/bin/env python3
"""机票价格提醒:用 SerpApi 查 Google Flights,按订票平台可靠性和退改政策折算“有效价”,便宜了就提醒。

用法:
  SERPAPI_KEY=xxx python flight_alert.py              # 正常检查
  python flight_alert.py --demo                       # 用内置样例数据跑一遍,不调用 API
"""
import argparse
import json
import os
import re
import smtplib
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import requests
import yaml

HERE = Path(__file__).resolve().parent
API = "https://serpapi.com/search.json"


# ---------- 读取配置 ----------
def load_yaml(name):
    with open(HERE / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_state():
    p = HERE / "state.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_state(state):
    (HERE / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- API ----------
class SerpApi:
    def __init__(self, key, cfg):
        self.key, self.cfg, self.calls = key, cfg, 0

    def get(self, **params):
        base = {"engine": "google_flights", "api_key": self.key, "currency": self.cfg["currency"],
                "hl": self.cfg.get("hl", "en"), "gl": self.cfg.get("gl", "us")}
        r = requests.get(API, params={**base, **params}, timeout=90)
        self.calls += 1
        r.raise_for_status()
        data = r.json()
        if "error" in data:
            raise RuntimeError(data["error"])
        return data


def trip_params(trip):
    p = {"departure_id": trip["from"], "arrival_id": trip["to"], "outbound_date": trip["depart"],
         "adults": trip.get("adults", 1), "sort_by": 2}
    if trip.get("return"):
        p.update(type=1, return_date=trip["return"])
    else:
        p["type"] = 2
    if trip.get("travel_class"):
        p["travel_class"] = {"economy": 1, "premium": 2, "business": 3, "first": 4}[trip["travel_class"]]
    if trip.get("airlines"):
        p["include_airlines"] = trip["airlines"]
    if "max_stops" in trip:
        p["stops"] = {0: 1, 1: 2, 2: 3}.get(trip["max_stops"], 0)
    return p


def all_flights(data):
    return sorted(data.get("best_flights", []) + data.get("other_flights", []),
                  key=lambda f: f.get("price") or 1e9)


def describe(itin):
    segs = itin.get("flights", [])
    if not segs:
        return "?"
    route = " → ".join([segs[0]["departure_airport"]["id"]] + [s["arrival_airport"]["id"] for s in segs])
    airlines = "/".join(dict.fromkeys(s.get("airline", "?") for s in segs))
    hours = itin.get("total_duration", 0) / 60
    return f"{route}({airlines},{segs[0]['departure_airport'].get('time', '')},{hours:.1f}h)"


def fetch_candidates(api, trip, cfg):
    """返回 [(行程描述, booking_options, price_insights)]"""
    params = trip_params(trip)
    first = api.get(**params)
    insights = first.get("price_insights", {})
    flights = all_flights(first)
    # 多个出发机场一起查时 Google 往往不给价格走势:改用最便宜行程的出发机场单独再查一次
    if not insights.get("price_history") and flights and "," in str(trip["from"]):
        origin = flights[0]["flights"][0]["departure_airport"]["id"]
        insights = api.get(**{**params, "departure_id": origin}).get("price_insights", {}) or insights
        if insights:
            insights["_origin"] = origin
    out = []
    for itin in flights[: trip.get("top_n_itineraries", cfg["top_n_itineraries"])]:
        desc = describe(itin)
        token = itin.get("booking_token")
        shown_price = itin.get("price")
        if not token and itin.get("departure_token"):  # 往返:还要选回程
            back = all_flights(api.get(**params, departure_token=itin["departure_token"]))
            if not back:
                continue
            desc += " | 回程 " + describe(back[0])
            token = back[0].get("booking_token")
            shown_price = back[0].get("price", shown_price)
        if not token:
            continue
        opts = api.get(**params, booking_token=token).get("booking_options", [])
        if not shown_price:
            print(f"[{trip['name']}] Google 找到行程但没有显示价格:{desc}")
        if not opts and shown_price:  # Google 没列出订票渠道时,先用搜索结果显示的价格记录
            opts = [{"together": {"book_with": "Google 显示价(未列出订票渠道)", "price": shown_price,
                                  "_unlisted": True}}]
        out.append((desc, opts, insights))
    return out


# ---------- 评分 ----------
def seller_score(name, is_airline, sellers, unlisted=False):
    if unlisted:
        return 70, "需去航司官网核实"
    if is_airline:
        return sellers["airline_direct_score"], "航司官网直订"
    low = (name or "").lower()
    for s in sellers["sellers"]:
        if any(p.lower() in low for p in s["patterns"]):
            return s["score"], s["name"]
    return 35, "未知"


def bag_cost(baggage_prices, bags, legs):
    """从 Google 的行李文字里估算托运费;返回 (费用, 是否确定)"""
    if bags <= 0:
        return 0, True
    text = " ".join(baggage_prices or []).lower()
    if re.search(r"(free|included|免费|含).{0,15}(checked|托运)", text) or re.search(r"checked bags? included", text):
        return 0, True
    m = re.search(r"1st checked bag[^0-9]*([\d.,]+)", text) or re.search(r"第一件托运行李[^0-9]*([\d.,]+)", text)
    if m:
        return float(m.group(1).replace(",", "")) * bags * legs, True
    return 0, False


def evaluate(options, trip, cfg, sellers):
    legs = 2 if trip.get("return") else 1
    rows = []
    for opt in options:
        t = opt.get("together", {})
        price = t.get("price")
        if price is None:
            continue
        score, group = seller_score(t.get("book_with"), t.get("airline"), sellers, t.get("_unlisted"))
        ext = [e.lower() for e in t.get("extensions", [])]
        bags, bags_known = bag_cost(t.get("baggage_prices") or opt.get("baggage_prices"), trip.get("checked_bags", 0), legs)
        flags = []
        eff = price + bags
        eff += price * (100 - score) / 100 * cfg["risk_weight"]
        if any("no refund" in e or "不可退" in e for e in ext):
            eff += cfg.get("non_refundable_penalty", 0)
            flags.append("不可退")
        if opt.get("separate_tickets"):
            eff += cfg.get("separate_tickets_penalty", 0)
            flags.append("分开出票")
        if t.get("estimated_phone_service_fee"):
            eff += t["estimated_phone_service_fee"]
            flags.append("需电话订票")
        if not bags_known:
            flags.append("行李费未知")
        rows.append({"seller": t.get("book_with", "?"), "group": group, "score": score, "price": price,
                     "bags": bags, "effective": round(eff), "fare": t.get("option_title", ""),
                     "flags": flags, "ok": score >= cfg["min_seller_score"]})
    return rows


# ---------- 通知 ----------
def notify(cfg, title, body):
    n = cfg.get("notify", {})
    method = n.get("method", "stdout")
    topic = os.environ.get("NTFY_TOPIC") or n.get("ntfy_topic")
    if method == "ntfy" and topic:
        requests.post("https://ntfy.sh/", json={"topic": topic, "title": title, "message": body[:3900],
                                                "tags": ["airplane"], "priority": 4}, timeout=30).raise_for_status()
    elif method == "email" and n.get("email_to"):
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = title, os.environ["SMTP_USER"], n["email_to"]
        msg.set_content(body)
        with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 465))) as s:
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            s.send_message(msg)
    print(f"\n=== {title} ===\n{body}")


# ---------- 历史价格与趋势预测 ----------
def percentile(vals, q):
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def slope_per_day(points):
    """points: [(unix秒, 价格)];最小二乘斜率,单位 价格/天"""
    if len(points) < 5:
        return 0.0
    xs = [t / 86400 for t, _ in points]
    ys = [p for _, p in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else 0.0


def market_analysis(insights, own_history, trip, cfg):
    """结合 Google 近 60 天价格走势和本地记录,算自动目标价和简单趋势预测"""
    pts = [(int(t), float(pr)) for t, pr in insights.get("price_history", []) if pr]
    for h in own_history:
        try:
            ts = datetime.strptime(h["t"], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()
            pts.append((int(ts), float(h["price"])))
        except (KeyError, ValueError):
            pass
    pts.sort()
    prices = [p for _, p in pts]
    rng = insights.get("typical_price_range") or [None, None]
    a = cfg.get("auto_target", {})
    pct = a.get("percentile", 25) / 100

    enough = len(prices) >= a.get("min_points", 7)   # 数据太少时不自动定目标价,避免误报
    hist_p = percentile(prices, pct) if enough else None
    candidates = [x for x in (rng[0], hist_p) if x]
    auto = min(candidates) if candidates else None
    target = trip.get("target_price") or auto   # 手动目标价优先

    now = datetime.now(timezone.utc).timestamp()
    recent = [(t, p) for t, p in pts if t >= now - a.get("trend_days", 21) * 86400] or pts[-21:]
    sl = slope_per_day(recent)
    avg = sum(prices) / len(prices) if prices else None
    horizon = a.get("forecast_days", 14)
    days_left = (datetime.strptime(trip["depart"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() - now) / 86400
    return {"target": round(target) if target else None, "auto_target": round(auto) if auto else None,
            "avg": round(avg) if avg else None, "min": round(min(prices)) if prices else None,
            "p25": round(percentile(prices, 0.25)) if prices else None, "slope": sl,
            "forecast": round(prices[-1] + sl * horizon) if prices else None, "horizon": horizon,
            "n": len(prices), "enough": enough, "range": rng, "level": insights.get("price_level"), "days_left": round(days_left)}


def advice(price, m):
    """返回 (建议, 理由列表, 是否提醒)"""
    reasons, alert = [], False
    if m["target"] and price <= m["target"]:
        reasons.append(f"低于目标价 {m['target']}")
        alert = True
    if m["enough"] and m["avg"] and m["slope"] > 0 and price <= m["avg"]:
        reasons.append(f"低于均价 {m['avg']} 且价格在上涨(约 +{m['slope'] * 7:.0f}/周)")
        alert = True
    if m["enough"] and m["min"] and price <= m["min"]:
        reasons.append(f"追平/低于有记录以来最低 {m["min"]}")
        alert = True
    if alert:
        return "建议现在买", reasons, True
    if m["slope"] < 0:
        return "再等等(价格在下跌)", [f"近期约 {m['slope'] * 7:.0f}/周,预计 {m['horizon']} 天后 ≈ {m['forecast']}"], False
    return "观望", [], False


# ---------- 主流程 ----------
def check_trip(trip, candidates, cfg, sellers, state):
    cur = cfg["currency"]
    best, report = None, []
    for desc, options, _ in candidates:
        rows = sorted(evaluate(options, trip, cfg, sellers), key=lambda r: r["effective"])
        report.append(f"✈ {desc}")
        for r in rows[:5]:
            mark = "" if r["ok"] else "  [平台分太低,已排除]"
            extra = f" +行李{r['bags']:.0f}" if r["bags"] else ""
            flags = f" ⚠{'、'.join(r['flags'])}" if r["flags"] else ""
            report.append(f"   {r['seller']}({r['group']} {r['score']}分) 票价 {r['price']}{extra} → 有效价 {r['effective']} {cur}"
                          f" {r['fare']}{flags}{mark}")
        for r in rows:
            if r["ok"] and (best is None or r["effective"] < best["effective"]):
                best = {**r, "itinerary": desc}

    insights = candidates[0][2] if candidates else {}
    cur_key = trip["name"]
    s = state.setdefault(cur_key, {"best_effective": None, "history": []})
    m = market_analysis(insights, s["history"], trip, cfg)
    lvl = {"low": "偏低", "typical": "正常", "high": "偏高"}.get(m["level"], m["level"] or "?")
    rng = m["range"]
    market = []
    if rng[0]:
        src = f"(按 {insights['_origin']} 出发)" if insights.get("_origin") else ""
        market.append(f"市场{src}:Google 判断当前价格{lvl},常见区间 {rng[0]}–{rng[1]} {cur}")
    else:
        market.append("市场:Google 没有提供这条航线的价格区间")
    if m["enough"]:
        market += [f"历史:{m['n']} 个价格点,均价 {m['avg']},最低 {m['min']},25 分位 {m['p25']}",
                   f"趋势:{m['slope'] * 7:+.0f} {cur}/周,{m['horizon']} 天后预测 ≈ {m['forecast']};距出发 {m['days_left']} 天"]
    else:
        market.append(f"历史:目前只有 {m['n']} 个价格点,正在积累数据,攒够 7 个后才自动定目标价和预测趋势;距出发 {m['days_left']} 天")
    market.append(f"目标价:{m['target']}" + ("(手动)" if trip.get("target_price") else "(自动:常见区间下限与历史 25 分位取低者)")
                  if m["target"] else "目标价:数据不足,暂未设定")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    if best:
        s["history"] = (s["history"] + [{"t": now, "effective": best["effective"], "price": best["price"],
                                          "seller": best["seller"]}])[-200:]
    prev = s["best_effective"]
    verdict, reasons, alert = advice(best["price"], m) if best else ("没有可靠报价", [], False)
    if best and prev and best["effective"] <= prev * (1 - cfg["drop_alert_pct"] / 100):
        reasons.append(f"有效价比本地记录最低 {prev} 又降了 {100 - best['effective'] / prev * 100:.0f}%")
        alert = True
    if not best:
        s["no_price"] = True
    elif s.pop("no_price", False):
        reasons.append("这条航线之前查不到价格，现在有报价了")
        alert = True
    if best and (prev is None or best["effective"] < prev):
        s["best_effective"] = best["effective"]

    head = (f"{verdict}:{best['seller']} {best['price']} {cur}(有效价 {best['effective']})\n{best['itinerary']}"
            if best else "没有找到符合平台分要求的报价")
    if reasons:
        head += "\n理由:" + ";".join(reasons)
    body = head + "\n\n" + "\n".join(market) + "\n\n" + "\n".join(report)
    if alert:
        notify(cfg, f"机票提醒:{cur_key} — {verdict}", body)
    else:
        print(f"\n--- {cur_key}:{verdict},未触发提醒 ---\n{body}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="用 demo_data.json 跑,不调用 API")
    ap.add_argument("--test-notify", action="store_true", help="发一条测试通知到手机")
    args = ap.parse_args()
    cfg, sellers, state = load_yaml("config.yaml"), load_yaml("sellers.yaml"), load_state()

    if args.test_notify:
        notify(cfg, "机票提醒测试", "如果你在手机上看到这条，说明推送设置成功 ✈")
        return

    if args.demo:
        demo = json.loads((HERE / "demo_data.json").read_text(encoding="utf-8"))
        cfg["notify"] = {"method": "stdout"}  # 演示不真的发通知
        for trip in cfg["trips"]:
            check_trip(trip, [(d["desc"], d["booking_options"], demo["price_insights"]) for d in demo["itineraries"]],
                       cfg, sellers, {})
        return

    key = os.environ.get("SERPAPI_KEY")
    if not key:
        sys.exit("缺少环境变量 SERPAPI_KEY")
    api = SerpApi(key, cfg)
    for trip in cfg["trips"]:
        try:
            check_trip(trip, fetch_candidates(api, trip, cfg), cfg, sellers, state)
        except Exception as e:  # 一条航线失败不影响其他
            print(f"[{trip['name']}] 出错:{e}", file=sys.stderr)
    save_state(state)
    print(f"\n本次共调用 SerpApi {api.calls} 次")


if __name__ == "__main__":
    main()
