"""Прокси «Тревожник» → 2ГИС: адрес → время в пути.

Зачем: ключ API нельзя зашивать в APK — его извлекут и выжгут лимиты.
Приложение шлёт сюда {from, to, mode, city?}; прокси геокодирует адреса и
спрашивает у 2ГИС матрицу времени с учётом пробок. Адреса не сохраняются.

Запрос:  POST  {"from": "Тверская 1", "to": "Арбат 5", "mode": "car", "city": "Москва"}
Ответ:   {"ok": true, "minutes": 24, "distance_km": 6.7,
          "from_found": "Москва, Тверская, 1", "to_found": "Москва, Арбат, 5"}
Ошибка:  {"ok": false, "error": "..."}

Переменные окружения:
  TGIS_KEY        — ключ 2ГИС с доступом к Geocoder API и Routing/Distance Matrix API
  ALLOWED_ORIGIN  — необязательно; Origin для CORS (по умолчанию "*")

Работает как функция Yandex Cloud (handler) и как standalone-сервер (python3 travel_time.py).
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request

TGIS_KEY = os.environ.get("TGIS_KEY", "")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
GEOCODE_URL = "https://catalog.api.2gis.com/3.0/items/geocode"
MATRIX_URL = "https://routing.api.2gis.com/get_dist_matrix"
TRANSPORT = {"transit": "public_transport", "walk": "walking", "car": "driving"}
TIMEOUT = 15

# Слова, которые не помогают проверить, тот ли адрес нашли карты.
GENERIC_WORDS = {
    "улица", "ул", "дом", "д", "корпус", "корп", "строение", "стр", "квартира", "кв",
    "город", "г", "посёлок", "поселок", "пос", "снт", "деревня", "дер", "проспект",
    "просп", "пр", "пр-т", "переулок", "пер", "шоссе", "бульвар", "б-р", "набережная",
    "наб", "площадь", "пл", "тупик", "проезд", "тракт", "микрорайон", "мкр", "область",
    "район", "россия", "рф",
}


def _http(url, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def _geocode_items(query):
    url = (f"{GEOCODE_URL}?q={urllib.parse.quote(query)}"
           f"&fields=items.point,items.full_name,items.type&key={TGIS_KEY}")
    data = _http(url)
    return (data.get("result") or {}).get("items") or []


def _dist_km(a, b):
    return (((a["lat"] - b["lat"]) ** 2
             + ((a["lon"] - b["lon"]) * 0.55) ** 2) ** 0.5) * 111


def _geocode(query, city=None, city_point=None):
    """Возвращает {"lat","lon","full_name","type","approx"} или None.

    Город работает как «якорь»: сначала пробуем запрос с городом, потом без;
    среди кандидатов выбираем ближайшего к центру города (до 120 км — это
    покрывает посёлки-спутники вроде Прохладного, чьи адреса в 2ГИС не
    содержат названия города). Без города — первый кандидат, как раньше.

    approx=True означает: карты не нашли дом/объект из запроса, а нашли только
    улицу или населённый пункт целиком — координаты примерные.
    """
    q = query.strip()
    variants = []
    if city and city.lower() not in q.lower():
        variants.append(f"{city}, {q}")
    variants.append(q)
    seen = set()
    exact, approx = [], []
    for text in variants:
        if text in seen:
            continue
        seen.add(text)
        for item in _geocode_items(text):
            point = item.get("point")
            if not point or "lat" not in point or "lon" not in point:
                continue
            found = {"lat": point["lat"], "lon": point["lon"],
                     "full_name": item.get("full_name") or "",
                     "type": item.get("type") or "", "approx": False}
            if city_point and _dist_km(found, city_point) > 120:
                continue  # тёзка в другом регионе — не наш адрес
            if found["type"] in ("building", "attraction", "parking", "gate", "entrance"):
                exact.append(found)
            else:
                approx.append(dict(found, approx=True))
        if exact:
            break
    pool = exact or approx
    if not pool:
        return None
    if city_point:
        pool.sort(key=lambda f: _dist_km(f, city_point))
    return pool[0]


def _street_tokens(query, city=None):
    """Значимые слова запроса: улица/название, без города, цифр и generic-слов."""
    tokens = []
    for word in re.split(r"[\s,]+", query.lower()):
        word = word.strip(".,")
        if len(word) < 3 or word.isdigit() or word in GENERIC_WORDS:
            continue
        if city and word in city.lower():
            continue
        tokens.append(word)
    return tokens


def _fail(message, status=200):
    return status, {"ok": False, "error": message}


def _travel(from_text, to_text, mode, depart_at=0, city=None):
    if not TGIS_KEY:
        return _fail("Сервис карт не настроен (нет ключа).")
    if mode not in TRANSPORT:
        return _fail("Неизвестный способ передвижения.")
    city = (city or "").strip()[:100] or None
    city_point = _geocode(city) if city else None
    from_point = _geocode(from_text, city=city, city_point=city_point)
    if not from_point:
        return _fail("Не нашёл адрес отправления. Уточни его: город, улица, дом.")
    to_point = _geocode(to_text, city=city, city_point=city_point)
    if not to_point:
        return _fail("Не нашёл адрес события. Уточни его: город, улица, дом.")
    fallback_city = city

    # Защита от «тихой деградации»: просили конкретный дом, а нашли только
    # улицу или посёлок без упоминания улицы из запроса — лучше честно сказать.
    for label, point, query in (("отправления", from_point, from_text),
                                ("события", to_point, to_text)):
        if point.get("approx"):
            tokens = _street_tokens(query, fallback_city)
            full = (point.get("full_name") or "").lower()
            if tokens and not any(t in full for t in tokens):
                return _fail(
                    f"Карты не нашли точный адрес {label}: вместо него вышел «{point['full_name']}». "
                    "Допиши город или уточни адрес — иначе время будет неправильным.")

    distance_m = ((from_point["lat"] - to_point["lat"]) ** 2
                  + (from_point["lon"] - to_point["lon"]) ** 2) ** 0.5 * 111000
    if distance_m < 150:
        return _fail("Карты нашли оба адреса в одной точке. Уточни адрес события: город, улица, дом.")

    url = f"{MATRIX_URL}?key={TGIS_KEY}&version=2.0"
    payload = {
        "points": [{"lat": from_point["lat"], "lon": from_point["lon"]},
                   {"lat": to_point["lat"], "lon": to_point["lon"]}],
        "sources": [0],
        "targets": [1],
        "transport": TRANSPORT[mode],
    }
    # depart_at: unix-время выезда. Для транспорта 2ГИС честно считает по
    # расписанию на этот момент; для авто — статично, поэтому разницу между
    # «вечером» и «утром в пробке» догоняет фоновая проверка за 3 часа до выезда.
    depart_ts = depart_at if depart_at > 0 else int(time.time()) + 600
    if mode == "transit":
        start = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(depart_ts))
        payload["public_transport_params"] = {
            "start_time": start,
            "transport": ["bus", "metro", "tram", "trolleybus",
                          "suburban_train", "mcd", "shuttle_bus"],
            "max_result_count": 1,
        }
    elif depart_at > 0:
        payload["departure_time"] = depart_ts
    data = _http(url, payload)
    routes = data.get("routes") or []
    if not routes or routes[0].get("status") != "OK":
        return _fail("Маршрут не построился. Уточни адреса или укажи время вручную.")
    minutes = max(1, round(int(routes[0]["duration"]) / 60))
    distance_km = round(int(routes[0].get("distance", 0)) / 100) / 10
    result = {"ok": True, "minutes": minutes, "distance_km": distance_km,
              "provider": "2gis", "mode": mode,
              "from_found": from_point.get("full_name") or "",
              "to_found": to_point.get("full_name") or ""}
    if from_point.get("approx") or to_point.get("approx"):
        result["note"] = ("Один из адресов карты нашли примерно (без дома). "
                          "Время ориентировочное — проверь по карте.")
    return 200, result


def handle_body(raw):
    try:
        body = json.loads(raw or "{}")
    except Exception:
        return _fail("Некорректный запрос.")
    from_text = str(body.get("from") or "").strip()[:300]
    to_text = str(body.get("to") or "").strip()[:300]
    mode = str(body.get("mode") or "")
    city = str(body.get("city") or "").strip()[:100]
    if not from_text or not to_text:
        return _fail("Укажи оба адреса: откуда и куда.")
    try:
        depart_at = int(body.get("depart_at") or 0)
    except (TypeError, ValueError):
        depart_at = 0
    if depart_at < 0 or depart_at > int(time.time()) + 14 * 86400:
        depart_at = 0
    try:
        return _travel(from_text, to_text, mode, depart_at, city)
    except urllib.error.URLError:
        return _fail("Сервис карт временно недоступен.")
    except Exception:
        return _fail("Не удалось посчитать дорогу. Укажи время вручную.")


def handler(event, context):
    """Точка входа Yandex Cloud Function."""
    status, payload = handle_body(event.get("body") if isinstance(event, dict) else None)
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json; charset=utf-8",
            "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        },
        "body": json.dumps(payload, ensure_ascii=False),
    }


if __name__ == "__main__":
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self._send(200, {"ok": True})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            status, payload = handle_body(self.rfile.read(min(length, 8192)))
            self._send(status, payload)

        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "8080"))
    print(f"travel_time proxy on :{port}")
    HTTPServer(("0.0.0.0", port), H).serve_forever()
