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


def get_nbp_rates() -> dict[str, float]:
    """Pobiera aktualne średnie kursy walut z API NBP (z bezpiecznym fallbackiem)."""
    rates = {
        "PLN": 1.0,
        "USD": 4.12,
        "EUR": 4.32,
        "GBP": 5.20,
        "CZK": 0.172,
    }
    for code in ["USD", "EUR", "GBP", "CZK"]:
        try:
            resp = requests.get(
                f"https://api.nbp.pl/api/exchangerates/rates/a/{code.lower()}/?format=json",
                timeout=8,
            )
            if resp.status_code == 200:
                mid = resp.json()["rates"][0]["mid"]
                rates[code] = float(mid)
        except Exception as e:
            print(f"[NBP] Nie pobrano kursu {code}, używam fallbacku {rates[code]}: {e}")
    print(f"[NBP] Kursy walut: USD={rates['USD']} zł, EUR={rates['EUR']} zł")
    return rates


def parse_price_to_pln(raw_price, rates: dict[str, float]) -> int | None:
    """Wyciąga kwotę, rozpoznaje walutę i przelicza ją na PLN."""
    if raw_price is None:
        return None
    text = str(raw_price).strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if not digits:
        return None

    amount = int(digits)
    upper = text.upper()

    if "PLN" in upper or "ZŁ" in text.lower():
        rate = 1.0
    elif "EUR" in upper or "€" in text:
        rate = rates.get("EUR", 4.32)
    elif "GBP" in upper or "£" in text:
        rate = rates.get("GBP", 5.20)
    elif "CZK" in upper or "KČ" in upper:
        rate = rates.get("CZK", 0.172)
    elif "USD" in upper or "$" in text:
        rate = rates.get("USD", 4.12)
    else:
        # Gdy brak symbolu waluty (częste w fast-flights z serwerów US), przyjmujemy USD
        rate = rates.get("USD", 4.12)

    return round(amount * rate)


def parse_stops(raw_stops) -> int:
    """Zamienia liczbę przesiadek (int lub tekst np. 'Nonstop', '1 stop') na int."""
    if raw_stops is None:
        return 1
    if isinstance(raw_stops, int):
        return raw_stops
    s = str(raw_stops).strip().lower()
    if "nonstop" in s or "bezpośredni" in s or s == "0":
        return 0
    digits = "".join(ch for ch in s if ch.isdigit())
    return int(digits) if digits else 1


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


def fetch_fast_flights(origin: str, dest: str, depart: str, ret: str, rates: dict[str, float], max_stops: int) -> list[dict]:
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
        for f in (res.flights or [])[:8]:
            stops = parse_stops(getattr(f, "stops", 1))
            if stops > max_stops:
                continue
            price = parse_price_to_pln(getattr(f, "price", None), rates)
            if not price:
                continue
            offers.append({
                "source": "Google Flights",
                "airline": getattr(f, "name", "Nieznana"),
                "stops": stops,
                "duration": getattr(f, "duration", "—"),
                "price_pln": price,
                "depart": depart,
                "return": ret,
                "url": g_url,
            })
    except Exception as e:
        print(f"[fast-flights] {origin}->{dest} ({depart}): {e}")
    return offers


def fetch_serpapi(origin: str, dest: str, depart: str, ret: str, max_stops: int) -> list[dict]:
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
        "stops": max_stops + 1,  # SerpApi: 1 = Nonstop, 2 = 1 stop or fewer
        "api_key": SERPAPI_KEY,
    }
    try:
        r = requests.get("https://serpapi.com/search.json", params=params, timeout=25).json()
        meta_url = r.get("search_metadata", {}).get("google_flights_url", "")
        flights = (r.get("best_flights") or []) + (r.get("other_flights") or [])
        for f in flights[:5]:
            legs = f.get("flights", [])
            stops = max(0, len(legs) - 1)
            if stops > max_stops:
                continue
            raw_p = f.get("price")
            digits = "".join(ch for ch in str(raw_p) if ch.isdigit()) if raw_p is not None else ""
            if not digits:
                continue
            airlines = ", ".join(dict.fromkeys(leg.get("airline", "") for leg in legs if leg.get("airline")))
            total_min = f.get("total_duration", 0)
            dur_str = f"{total_min // 60}h {total_min % 60}m" if total_min else "—"
            offers.append({
                "source": "SerpApi (Google)",
                "airline": airlines or "Nieznana",
                "stops": stops,
                "duration": dur_str,
                "price_pln": int(digits),
                "depart": depart,
                "return": ret,
                "url": meta_url,
            })
    except Exception as e:
        print(f"[SerpApi] {origin}->{dest} ({depart}): {e}")
    return offers


def fetch_travelpayouts(origin: str, dest: str, depart: str, ret: str, max_stops: int) -> list[dict]:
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
            stops = parse_stops(item.get("transfers", 1))
            if stops > max_stops:
                continue
            raw_p = item.get("price")
            digits = "".join(ch for ch in str(raw_p) if ch.isdigit()) if raw_p is not None else ""
            if not digits:
                continue
            dur = item.get("duration", 0)
            offers.append({
                "source": "Travelpayouts (OTA)",
                "airline": item.get("airline", "N/A"),
                "stops": stops,
                "duration": f"{dur // 60}h {dur % 60}m" if dur else "—",
                "price_pln": int(digits),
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
    rates = get_nbp_rates()
    history = load_json(HISTORY_FILE, {})
    notified = load_json(NOTIFIED_FILE, {})

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M")
    today_str = datetime.now().strftime("%Y-%m-%d")
    max_samples = settings.get("max_date_samples_per_route", 3)
    serp_trigger = settings.get("use_serpapi_only_if_below_pln", 2800)
    min_drop = settings.get("min_drop_for_re_alert_pln", 50)
    global_max_stops = settings.get("max_stops", 1)

    all_results = []

    for group in config.get("routes", []):
        date_pairs = generate_date_pairs(
            group["window_start"],
            group["window_end"],
            group["min_days"],
            group["max_days"],
            max_samples=max_samples,
        )
        threshold = group.get("alert_threshold_pln", 2500)
        max_stops = group.get("max_stops", global_max_stops)

        for origin in group["origins"]:
            for dest in group["destinations"]:
                route_key = f"{origin}-{dest}"
                combined_offers = []

                # 1. Travelpayouts (1 zapytanie na cały miesiąc)
                combined_offers.extend(fetch_travelpayouts(origin, dest, date_pairs[0][0], date_pairs[0][1], max_stops))

                # 2. Google Flights (fast-flights) dla próbek dat
                for dep, ret in date_pairs:
                    combined_offers.extend(fetch_fast_flights(origin, dest, dep, ret, rates, max_stops))
                    time.sleep(1.2)

                # 3. SerpApi tylko gdy cena wygląda obiecująco
                cheapest_so_far = min((o["price_pln"] for o in combined_offers), default=999999)
                if SERPAPI_KEY and cheapest_so_far <= serp_trigger:
                    best_pair = min(combined_offers, key=lambda x: x["price_pln"])
                    combined_offers.extend(fetch_serpapi(origin, dest, best_pair["depart"], best_pair["return"], max_stops))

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
                history[route_key] = route_hist[-90:]

                prices_only = [h["price"] for h in history[route_key]]
                avg_price = round(sum(prices_only) / len(prices_only))
                min_hist = min(prices_only)
                vs_avg_pct = round(((best["price_pln"] - avg_price) / avg_price) * 100) if avg_price else 0

                # Deduplikacja alertów na Telegrama (próg 2500 zł)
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
