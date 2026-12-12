import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
import requests
from fast_flights import FlightData, Passengers, get_flights

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

HISTORY_FILE = DATA_DIR / "history.json"
NOTIFIED_FILE = DATA_DIR / "notified.json"
OUTPUT_FILE = DATA_DIR / "flights_data.json"

SERPAPI_KEY = os.getenv("SERPAPI_KEY", "").strip()
TRAVELPAYOUTS_TOKEN = os.getenv("TRAVELPAYOUTS_TOKEN", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def load_json(path: Path, default):
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path: Path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def generate_date_pairs(start_str: str, end_str: str, min_days: int, max_days: int, max_samples: int = 3):
    """Generuje równomiernie rozłożone pary (wylot, powrót) w zadanym oknie elastycznym."""
    start = datetime.strptime(start_str, "%Y-%m-%d")
    end = datetime.strptime(end_str, "%Y-%m-%d")
    target_stay = (min_days + max_days) // 2

    latest_depart = end - timedelta(days=min_days)
    if latest_depart < start:
        latest_depart = start

    span_days = (latest_depart - start).days
    if max_samples <= 1 or span_days == 0:
        dep = start
        ret = dep + timedelta(days=target_stay)
        return [(dep.strftime("%Y-%m-%d"), ret.strftime("%Y-%m-%d"))]

    step = max(1, span_days // (max_samples - 1))
    pairs = []
    for i in range(max_samples):
        dep = start + timedelta(days=min(i * step, span_days))
        ret = dep + timedelta(days=target_stay)
        pairs.append((dep.strftime("%Y-%m-%d"), ret.strftime("%Y-%m-%d")))
    return list(dict.fromkeys(pairs))


def parse_price(raw_price) -> int | None:
    if raw_price is None:
        return None
    digits = "".join(ch for ch in str(raw_price) if ch.isdigit())
    return int(digits) if digits else None


def fetch_fast_flights(origin: str, dest: str, depart: str, ret: str) -> list[dict]:
    """Źródło 1: Google Flights (bezpośredni scraping, 0 zł, bez limitu)."""
    offers = []
    try:
        res = get_flights(
            flight_data=[
                FlightData(date=depart, from_airport=origin, to_airport=dest),
                FlightData(date=ret, from_airport=dest, to_airport=origin),
            ],
            trip="round-trip",
            seat="economy",
            passengers=Passengers(adults=1),
            fetch_mode="fallback",
        )
        g_url = (
            f"https://www.google.com/travel/flights?q=Flights%20to%20{dest}"
            f"%20from%20{origin}%20on%20{depart}%20through%20{ret}&curr=PLN&hl=pl"
        )
        for f in (res.flights or [])[:6]:
            price = parse_price(getattr(f, "price", None))
            if not price:
                continue
            offers.append({
                "source": "Google Flights",
                "airline": getattr(f, "name", "Nieznana"),
                "stops": getattr(f, "stops", 1),
                "duration": getattr(f, "duration", "—"),
                "price_pln": price,
                "depart": depart,
                "return": ret,
                "url": g_url,
            })
    except Exception as e:
        print(f"[fast-flights] {origin}->{dest} ({depart}): {e}")
    return offers


def fetch_serpapi(origin: str, dest: str, depart: str, ret: str) -> list[dict]:
    """Źródło 2: SerpApi Google Flights (250 darmowych zapytań/mies.)."""
    if not SERPAPI_KEY:
        return []
    offers = []
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": dest,
        "outbound_date": depart,
        "return_date": ret,
        "currency": "PLN",
        "hl": "pl",
        "api_key": SERPAPI_KEY,
    }
    try:
        r = requests.get("https://serpapi.com/search.json", params=params, timeout=25).json()
        meta_url = r.get("search_metadata", {}).get("google_flights_url", "")
        flights = (r.get("best_flights") or []) + (r.get("other_flights") or [])
        for f in flights[:5]:
            price = parse_price(f.get("price"))
            if not price:
                continue
            legs = f.get("flights", [])
            airlines = ", ".join(dict.fromkeys(leg.get("airline", "") for leg in legs if leg.get("airline")))
            total_min = f.get("total_duration", 0)
            dur_str = f"{total_min // 60}h {total_min % 60}m" if total_min else "—"
            offers.append({
                "source": "SerpApi (Google)",
                "airline": airlines or "Nieznana",
                "stops": max(0, len(legs) - 1),
                "duration": dur_str,
                "price_pln": price,
                "depart": depart,
                "return": ret,
                "url": meta_url,
            })
    except Exception as e:
        print(f"[SerpApi] {origin}->{dest} ({depart}): {e}")
    return offers


def fetch_travelpayouts(origin: str, dest: str, depart: str, ret: str) -> list[dict]:
    """Źródło 3: Travelpayouts / Aviasales Data API (agregatory OTA, bez limitu)."""
    if not TRAVELPAYOUTS_TOKEN:
        return []
    offers = []
    url = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
    params = {
        "origin": origin,
        "destination": dest,
        "departure_at": depart[:7],
        "return_at": ret[:7],
        "currency": "pln",
        "sorting": "price",
        "limit": 5,
        "token": TRAVELPAYOUTS_TOKEN,
    }
    try:
        r = requests.get(url, params=params, timeout=15).json()
        for item in r.get("data", []):
            price = parse_price(item.get("price"))
            if not price:
                continue
            dur = item.get("duration", 0)
            offers.append({
                "source": "Travelpayouts (OTA)",
                "airline": item.get("airline", "N/A"),
                "stops": item.get("transfers", 1),
                "duration": f"{dur // 60}h {dur % 60}m" if dur else "—",
                "price_pln": price,
                "depart": item.get("departure_at", depart)[:10],
                "return": item.get("return_at", ret)[:10],
                "url": f"https://www.aviasales.com{item.get('link', '')}",
            })
    except Exception as e:
        print(f"[Travelpayouts] {origin}->{dest}: {e}")
    return offers


def send_telegram_alert(route_key: str, offer: dict, threshold: int, avg_price: int | None):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    diff_txt = ""
    if avg_price and avg_price > offer["price_pln"]:
        pct = round((1 - offer["price_pln"] / avg_price) * 100)
        diff_txt = f"📉 *-{pct}%* względem średniej ({avg_price} zł)\n"

    text = (
        f"✈️ *OKAZJA LOTNICZA: {route_key}*\n"
        f"💰 Cena: *{offer['price_pln']} zł* (Twój próg: {threshold} zł)\n"
        f"{diff_txt}"
        f"📅 Termin: `{offer['depart']}` → `{offer['return']}`\n"
        f"🛫 Linia: {offer['airline']} | Przesiadki: {offer['stops']} | Czas: {offer['duration']}\n"
        f"🔎 Źródło: {offer['source']}\n"
        f"🔗 [Sprawdź i zarezerwuj]({offer['url']})"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
    except Exception as e:
        print(f"[Telegram] Błąd wysyłki: {e}")


def run_scan():
    config = load_json(Path("config.json"), {})
    settings = config.get("settings", {})
    history = load_json(HISTORY_FILE, {})
    notified = load_json(NOTIFIED_FILE, {})

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M")
    today_str = datetime.now().strftime("%Y-%m-%d")
    max_samples = settings.get("max_date_samples_per_route", 3)
    serp_trigger = settings.get("use_serpapi_only_if_below_pln", 3200)
    min_drop = settings.get("min_drop_for_re_alert_pln", 50)

    all_results = []

    for group in config.get("routes", []):
        date_pairs = generate_date_pairs(
            group["window_start"],
            group["window_end"],
            group["min_days"],
            group["max_days"],
            max_samples=max_samples,
        )
        threshold = group.get("alert_threshold_pln", 3000)

        for origin in group["origins"]:
            for dest in group["destinations"]:
                route_key = f"{origin}-{dest}"
                combined_offers = []

                # 1. Travelpayouts (1 zapytanie na cały miesiąc)
                combined_offers.extend(fetch_travelpayouts(origin, dest, date_pairs[0][0], date_pairs[0][1]))

                # 2. Google Flights (fast-flights) dla próbek dat
                for dep, ret in date_pairs:
                    combined_offers.extend(fetch_fast_flights(origin, dest, dep, ret))
                    time.sleep(1.2)  # delikatny odstęp przeciw blokadom

                # 3. SerpApi tylko gdy cena wygląda obiecująco (oszczędzanie limitu 250/mies.)
                cheapest_so_far = min((o["price_pln"] for o in combined_offers), default=999999)
                if SERPAPI_KEY and cheapest_so_far <= serp_trigger:
                    best_pair = min(combined_offers, key=lambda x: x["price_pln"])
                    combined_offers.extend(fetch_serpapi(origin, dest, best_pair["depart"], best_pair["return"]))

                if not combined_offers:
                    continue

                # Sortowanie od najtańszej oferty
                combined_offers.sort(key=lambda x: x["price_pln"])
                best = combined_offers[0]

                # Aktualizacja historii cen (1 wpis na dzień z najniższą ceną)
                route_hist = history.get(route_key, [])
                if route_hist and route_hist[-1]["date"] == today_str:
                    route_hist[-1]["price"] = min(route_hist[-1]["price"], best["price_pln"])
                else:
                    route_hist.append({"date": today_str, "price": best["price_pln"]})
                history[route_key] = route_hist[-90:]  # trzymaj ostatnie 90 dni

                prices_only = [h["price"] for h in history[route_key]]
                avg_price = round(sum(prices_only) / len(prices_only))
                min_hist = min(prices_only)
                vs_avg_pct = round(((best["price_pln"] - avg_price) / avg_price) * 100) if avg_price else 0

                # Deduplikacja alertów na Telegrama
                last_alert_price = notified.get(route_key, 999999)
                if best["price_pln"] <= threshold and (last_alert_price - best["price_pln"]) >= min_drop:
                    send_telegram_alert(route_key, best, threshold, avg_price)
                    notified[route_key] = best["price_pln"]

                # Zestawienie najlepszej ceny z każdego źródła osobno
                by_source = {}
                for o in combined_offers:
                    src = o["source"]
                    if src not in by_source or o["price_pln"] < by_source[src]["price_pln"]:
                        by_source[src] = o

                all_results.append({
                    "route_key": route_key,
                    "origin": origin,
                    "destination": dest,
                    "threshold_pln": threshold,
                    "best_offer": best,
                    "by_source": list(by_source.values()),
                    "stats": {
                        "avg_price": avg_price,
                        "min_hist": min_hist,
                        "vs_avg_pct": vs_avg_pct,
                    },
                    "history": history[route_key],
                })

    payload = {
        "updated_at": now_iso,
        "transit_costs_pln": config.get("transit_costs_pln", {}),
        "routes": sorted(all_results, key=lambda x: x["best_offer"]["price_pln"]),
    }

    save_json(HISTORY_FILE, history)
    save_json(NOTIFIED_FILE, notified)
    save_json(OUTPUT_FILE, payload)
    print(f"[{now_iso}] Zakończono skan. Zapisano {len(all_results)} tras.")


if __name__ == "__main__":
    run_scan()
