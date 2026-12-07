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
from concurrent.futures import ThreadPoolExecutor

TGIS_KEY = os.environ.get("TGIS_KEY", "")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
GEOCODE_URL = "https://catalog.api.2gis.com/3.0/items/geocode"
MATRIX_URL = "https://routing.api.2gis.com/get_dist_matrix"
TRANSPORT = {"transit": "public_transport", "walk": "walking", "car": "driving"}
TIMEOUT = 10

# Найденные адреса живут в памяти процесса до суток — повторные запросы
# с теми же адресами не дёргают геокодер снова.
GEOCODE_CACHE = {}
GEOCODE_TTL = 24 * 3600
POOL = ThreadPoolExecutor(max_workers=6)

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
    key = query.strip().lower()
    hit = GEOCODE_CACHE.get(key)
    if hit and time.time() - hit[0] < GEOCODE_TTL:
        return hit[1]
    url = (f"{GEOCODE_URL}?q={urllib.parse.quote(query)}"
           f"&fields=items.point,items.full_name,items.type&key={TGIS_KEY}")
    data = _http(url)
    items = (data.get("result") or {}).get("items") or []
    GEOCODE_CACHE[key] = (time.time(), items)
    if len(GEOCODE_CACHE) > 5000:
        GEOCODE_CACHE.clear()
    return items


def _dist_km(a, b):
    return (((a["lat"] - b["lat"]) ** 2
             + ((a["lon"] - b["lon"]) * 0.55) ** 2) ** 0.5) * 111


def _dedup(cands):
    seen, out = set(), []
    for c in cands:
        key = (round(c["lat"], 4), round(c["lon"], 4))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def _geocode_candidates(query, city=None, city_point=None):
    """Все разумные варианты адреса, лучшие первыми.

    Город — не часть адреса, а якорь: адрес пригорода (посёлок Прохладный,
    Берёзовский, Белоярский) к городу не приклеивается — это ломает поиск.
    Вместо этого берём варианты по запросу как есть, отбрасываем явно дальние
    (> 120 км от центра города — это другой регион) и сортируем по близости.
    Возвращает список {"lat","lon","full_name","type","approx"}.
    """
    q = query.strip()
    texts = [q]
    # Подсказка «город + запрос» — только дополнительный вариант, не замена:
    # помогает находить улицу города, когда она без города находится плохо.
    if city and city.lower() not in q.lower():
        texts.append(f"{city}, {q}")
    exact, approx = [], []
    for text in texts:
        items = _geocode_items(text)
        if not items:
            continue
        # Запросы без уточнений сначала возвращают сам населённый пункт —
        # смотрим глубже, пока не соберём точные совпадения.
        for item in items[:6]:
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
    pool = _dedup(exact or approx)
    if city_point:
        pool.sort(key=lambda f: _dist_km(f, city_point))
    return pool


def _geocode(query, city=None, city_point=None):
    pool = _geocode_candidates(query, city=city, city_point=city_point)
    return pool[0] if pool else None


def _pick_nearest(from_point, to_variants, mode):
    """Одним запросом матрицы выбирает реально ближайший вариант назначения."""
    try:
        url = f"{MATRIX_URL}?key={TGIS_KEY}&version=2.0"
        payload = {
            "points": [{"lat": from_point["lat"], "lon": from_point["lon"]}]
                      + [{"lat": c["lat"], "lon": c["lon"]} for c in to_variants],
            "sources": [0],
            "targets": list(range(1, len(to_variants) + 1)),
            "transport": TRANSPORT[mode],
        }
        data = _http(url, payload)
        routes = data.get("routes") or []
        best = None
        for r in routes:
            if r.get("status") != "OK":
                continue
            idx = int(r.get("target_id", 1)) - 1
            dur = int(r.get("duration", 0))
            if 0 <= idx < len(to_variants) and (best is None or dur < best[0]):
                best = (dur, idx)
        if best is not None and best[1] > 0:
            to_variants.insert(0, to_variants.pop(best[1]))
    except Exception:
        pass
    return to_variants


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
    from_cands = _geocode_candidates(from_text, city=city, city_point=city_point)
    if not from_cands:
        return _fail("Не нашёл адрес отправления. Уточни его: посёлок/город, улица, дом.")
    to_cands = _geocode_candidates(to_text, city=city, city_point=city_point)
    if not to_cands:
        return _fail("Не нашёл адрес события. Уточни его: посёлок/город, улица, дом.")

    from_point = from_cands[0]

    # Одно название улицы бывает и в городе, и в пригородах: из вариантов
    # точки назначения берём ближайший к месту отправления. Когда варианты
    # стоят на похожем расстоянии (в пределах 20 км) — это настоящая
    # неоднозначность, и мы честно показываем список, а не угадываем.
    to_exact = [c for c in to_cands if not c.get("approx")]
    to_variants = to_exact[:4] or to_cands[:2]
    to_variants.sort(key=lambda c: _dist_km(from_point, c))
    if to_variants:
        tokens = _street_tokens(to_text, city)
        for token in tokens:
            matches = [c for c in to_variants if token in c["full_name"].lower()]
            if matches and len(matches) < len(to_variants):
                to_variants = matches
                break
        # Фильтр не сузил выбор (совпало слово улицы) и человек не называл
        # местность — это настоящая неоднозначность: показываем варианты.
        named = bool(tokens) and to_variants[0]["full_name"].lower().startswith(tokens[0])
        if not named and len(to_variants) > 1 and _dist_km(from_point, to_variants[1]) - _dist_km(from_point, to_variants[0]) < 20:
            names = []
            for c in to_variants[:3]:
                if c["full_name"] not in names:
                    names.append(c["full_name"])
            if len(names) > 1:
                return _fail("Адрес события встречается в нескольких местах: "
                             + "; ".join(names) + ". Напиши точнее: посёлок/город, улица, дом.")
    to_point = to_variants[0] if to_variants else to_cands[0]

    # Когда и «откуда» неоднозначно — сообщаем варианты, чтобы человек выбрал.
    exact_from = [c for c in from_cands if not c.get("approx")]
    if len(exact_from) > 1:
        names = [c["full_name"] for c in exact_from[:3]]
        if len(set(names)) > 1 and _dist_km(exact_from[0], exact_from[1]) > 3:
            return _fail("Адрес отправления встречается в нескольких местах: "
                         + "; ".join(names) + ". Напиши точнее: посёлок/город, улица, дом.")

    fallback_city = city

    # Защита от «тихой деградации»: просили конкретный дом, а нашли только
    # улицу или посёлок целиком. Без города-якоря такой ответ отклоняем,
    # с якорем — тоже, если названия из запроса в найденном нет.
    for label, point, query in (("отправления", from_point, from_text),
                                ("события", to_point, to_text)):
        if point.get("approx"):
            tokens = _street_tokens(query, fallback_city)
            full = (point.get("full_name") or "").lower()
            if not tokens or not fallback_city or not any(t in full for t in tokens):
                return _fail(
                    f"Карты не нашли точный адрес {label}: вместо него вышел «{point['full_name']}». "
                    "Допиши город/посёлок и улицу — иначе время будет неправильным.")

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


def _chain(legs, city):
    """Вся цепочка дня одним запросом: [{from,to,mode,depart_at}] → минуты.

    Адреса кэшируются внутри вызова: соседние участки делят одну точку,
    поэтому N участков стоят N+1 геокодирований вместо 2N. Один прогрев
    сервера на весь день, а не на каждый участок.
    """
    if not TGIS_KEY:
        return _fail("Сервис карт не настроен (нет ключа).")
    if not isinstance(legs, list) or not legs or len(legs) > 12:
        return _fail("Цепочка пуста или слишком длинная.")
    city = (city or "").strip()[:100] or None
    city_point = _geocode(city) if city else None
    cache = {}

    def resolve(addr):
        key = addr.strip().lower()
        if key in cache:
            return cache[key]
        cands = _geocode_candidates(addr, city=city, city_point=city_point)
        chosen = None
        if cands:
            exact = [c for c in cands if not c.get("approx")]
            if exact:
                chosen = exact[0]
            else:
                # Точного дома нет — берём улицу/местность из запроса,
                # но НИКОГДА не голый центр города: это тихая подмена адреса.
                tokens = _street_tokens(addr, city)
                matches = [c for c in cands
                           if any(t in c["full_name"].lower() for t in tokens)]
                chosen = matches[0] if matches else None
        cache[key] = chosen
        return chosen

    # Сначала разрешаем ВСЕ уникальные адреса параллельно — не ждём друг друга.
    unique = []
    for leg in legs[:12]:
        for a in (str(leg.get("from") or "").strip()[:300], str(leg.get("to") or "").strip()[:300]):
            if a and a.strip().lower() not in cache and a.strip().lower() not in [u.strip().lower() for u in unique]:
                unique.append(a)
    if unique:
        list(POOL.map(resolve, unique))

    out = [None] * min(len(legs), 12)
    matrix_jobs = []

    def matrix_for(i, from_point, to_point, mode, depart_at, arrive_by):
        url = f"{MATRIX_URL}?key={TGIS_KEY}&version=2.0"
        now_ts = int(time.time())
        earliest = depart_at if 0 < depart_at <= now_ts + 14 * 86400 else now_ts + 600
        if not (0 < arrive_by <= now_ts + 14 * 86400):
            arrive_by = 0

        def query(ts):
            payload = {"points": [{"lat": from_point["lat"], "lon": from_point["lon"]},
                                  {"lat": to_point["lat"], "lon": to_point["lon"]}],
                       "sources": [0], "targets": [1], "transport": TRANSPORT[mode]}
            if mode == "transit":
                start = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))
                payload["public_transport_params"] = {
                    "start_time": start,
                    "transport": ["bus", "metro", "tram", "trolleybus",
                                  "suburban_train", "mcd", "shuttle_bus"],
                    "max_result_count": 1}
            elif ts > 0:
                payload["departure_time"] = ts
            data = _http(url, payload)
            routes = data.get("routes") or []
            if not routes or routes[0].get("status") != "OK":
                return None
            return int(routes[0]["duration"]), \
                round(int(routes[0].get("distance", 0)) / 100) / 10

        if mode == "transit" and arrive_by > earliest:
            # «Прибыть к»: ищем САМЫЙ ПОЗДНИЙ рейс, который ещё успевает.
            # Прямой запрос «выехать в момент дедлайна» ловит рейс ПОСЛЕ него
            # и раздувает дорогу до часов ожидания (выход уползает на утро).
            first = query(earliest)
            if first is None:
                return None
            dur, dist = first
            if earliest + dur > arrive_by:
                # Не успеть даже самым ранним рейсом — приложение покажет конфликт.
                return max(1, round(dur / 60)), dist
            best = None
            guess = max(earliest, arrive_by - dur)
            # Пока ловим один и тот же рейс, прибытие не меняется — поэтому
            # шагаем вперёд минимум по 20 минут, иначе застрянем на раннем рейсе.
            for _ in range(6):
                res = query(guess)
                if res is None:
                    break
                d2, dist2 = res
                arrival = guess + d2
                if arrival <= arrive_by:
                    if best is None or guess > best[0]:
                        best = (guess, d2, dist2)
                    nxt = guess + max(arrive_by - arrival, 20 * 60)
                    if nxt >= arrive_by:
                        break
                    guess = nxt
                else:
                    nxt = guess - (arrival - arrive_by)
                    if nxt <= earliest or (best is not None and nxt <= best[0]):
                        break
                    guess = nxt
            if best is not None:
                leave_at, _, dist = best
                # «Длительность» считаем от реального выезда до дедлайна:
                # приложение покажет «выйти в leave_at», и запас сохранится.
                return max(1, round((arrive_by - leave_at) / 60)), dist
            return max(1, round(dur / 60)), dist

        ts = arrive_by if (mode == "driving" and arrive_by) else earliest
        res = query(ts)
        if res is None:
            return None
        return max(1, round(res[0] / 60)), res[1]

    for i, leg in enumerate(legs[:12]):
        frm = str(leg.get("from") or "").strip()[:300]
        to = str(leg.get("to") or "").strip()[:300]
        mode = str(leg.get("mode") or "")
        try:
            depart_at = int(leg.get("depart_at") or 0)
        except (TypeError, ValueError):
            depart_at = 0
        try:
            arrive_by = int(leg.get("arrive_by") or 0)
        except (TypeError, ValueError):
            arrive_by = 0
        entry = {"from": frm, "to": to}
        if mode not in TRANSPORT:
            out[i] = dict(entry, ok=False, error="Неизвестный способ передвижения.")
            continue
        if frm.strip().lower() == to.strip().lower():
            out[i] = dict(entry, ok=True, minutes=0, distance_km=0.0)
            continue
        from_point = resolve(frm)
        if not from_point:
            out[i] = dict(entry, ok=False, error="Не нашёл адрес: " + frm)
            continue
        to_point = resolve(to)
        if not to_point:
            out[i] = dict(entry, ok=False, error="Не нашёл адрес: " + to)
            continue
        dist_m = ((from_point["lat"] - to_point["lat"]) ** 2
                  + (from_point["lon"] - to_point["lon"]) ** 2) ** 0.5 * 111000
        if dist_m < 150:
            out[i] = dict(entry, ok=True, minutes=0, distance_km=0.0,
                          from_found=from_point.get("full_name") or "",
                          to_found=to_point.get("full_name") or "")
            continue
        matrix_jobs.append((i, entry, from_point, to_point,
                            POOL.submit(matrix_for, i, from_point, to_point, mode, depart_at, arrive_by)))

    # Маршруты тоже считаются параллельно — цепочка стоит как один участок.
    for i, entry, from_point, to_point, fut in matrix_jobs:
        try:
            res = fut.result(timeout=TIMEOUT * 4 + 5)  # транспорт ищет лучший рейс в 3-4 запроса
        except Exception:
            res = None
        if not res:
            out[i] = dict(entry, ok=False, error="Маршрут не построился: " + entry["to"])
            continue
        minutes, distance_km = res
        out[i] = dict(entry, ok=True, minutes=minutes, distance_km=distance_km,
                      from_found=from_point.get("full_name") or "",
                      to_found=to_point.get("full_name") or "")
    return 200, {"ok": True, "legs": out}


# ---------- Разбор диктовки дня через ИИ ----------
#
# Живая речь слишком разнообразна для регулярок («а к завтрашним событиям
# танцы и самбо Новгородцевой 13Б»). Здесь текст разбирает языковая модель,
# а приложение валидирует результат и при любой проблеме откатывается на
# локальный парсер. Текст не сохраняется нигде, кроме памяти запроса.
#
# Провайдер выбирается переменными окружения (первый найденный):
#   GEMINI_KEY      — aistudio.google.com, модель из GEMINI_MODEL (по умолчанию gemini-3.5-flash)
#   GROQ_KEY        — console.groq.com, llama-3.3-70b-versatile
#   OPENROUTER_KEY  — openrouter.ai, модель из LLM_MODEL
# Без ключей — бесплатный pollinations.ai (без ключа, как есть).

AI_TIMEOUT = 55

AI_SYSTEM = """Ты — разборщик голосовой диктовки дел для планировщика дня. Пользователь наговаривает дела на русском. Преврати речь в строгий JSON и НИЧЕГО больше (никаких пояснений, markdown и текста вокруг).

Формат ответа:
{"events":[{"name":"...","date":"YYYY-MM-DD","time":"HH:MM","end":"HH:MM","location":"...","attach":false}],"warnings":["..."]}

Правила:
- Каждое отдельное дело — отдельный объект. «потом», «затем», «ещё», «а ещё», «также», «и» в перечислении, перечень через запятую — всё это разделители дел.
- name — короткое название дела как сказал человек, без служебных слов («надо», «нужно», «добавь», «давай», «в течение дня», размышления вслух вроде «эти события могут быть в любое время»).
- date — дата дела в формате YYYY-MM-DD. «сегодня», «завтра», «послезавтра», дни недели и даты считай от даты, которую сообщит пользователь. Если день не назван — сегодняшняя дата пользователя.
- time — время начала строго HH:MM (24 часа), если названо. Не названо — пустая строка. НИКОГДА не выдумывай время. «в 17:30 забрать ребенка» — время 17:30 принадлежит именно этому делу, а не соседним.
- end — HH:MM, если названо окончание или длительность («пробуду полчаса» = +30 минут, «на час» = +60). Иначе пустая строка.
- location — адрес или место, только если явно названы («на Новгородцевой 13Б», «в детский сад»). Иначе пустая строка.
- attach: true, если фраза — уточнение адреса УЖЕ СУЩЕСТВУЮЩЕГО события, а не новое дело. Признаки: «X находится на…», «к событиям X и Y адрес …», «для танцев добавить адрес…», «к самбо добавь …». Тогда name — это название существующего события («самбо»), location — адрес. Одна такая фраза на несколько событий («танцы и самбо») = отдельный attach-объект на каждое событие.
- Если во фразе нет ни одного дела — верни {"events":[],"warnings":["Не расслышал дел — назови, что делаешь и где"]}."""


def _ai_extract_json(text):
    """Вытащить JSON-объект из ответа модели (срезать code-fences и прочее)."""
    if not isinstance(text, str) or not text.strip():
        return None
    t = re.sub(r"```(?:json)?", " ", text).strip()
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(t[start:end + 1])
    except Exception:
        return None


def _ai_http(url, payload, headers=None):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=hdrs)
    with urllib.request.urlopen(req, timeout=AI_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


AI_LAST_ERROR = ""


def _ai_ask(user_text):
    """Спросить модель. Возвращает сырой текст ответа или None."""
    global AI_LAST_ERROR
    AI_LAST_ERROR = ""
    gemini = os.environ.get("GEMINI_KEY", "")
    groq = os.environ.get("GROQ_KEY", "")
    openrouter = os.environ.get("OPENROUTER_KEY", "")
    # Gemini иногда «думает» дольше таймаута — даём одну повторную попытку.
    for attempt in (1, 2):
        try:
            return _ai_ask_once(user_text, gemini, groq, openrouter)
        except Exception as e:
            if attempt == 1 and ("timed out" in str(e).lower() or isinstance(e, TimeoutError)):
                continue
            AI_LAST_ERROR = "%s: %s" % (type(e).__name__, e)
            try:
                body = getattr(e, "read", None) and e.read().decode("utf-8", "replace")[:300]
                if body:
                    AI_LAST_ERROR += " | " + body
            except Exception:
                pass
            return None
    return None


def _ai_ask_once(user_text, gemini, groq, openrouter):
    if gemini:
            gemini_model = os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash"
            r = _ai_http(
                "https://generativelanguage.googleapis.com/v1beta/models/" + gemini_model + ":generateContent?key=" + gemini,
                {"system_instruction": {"parts": [{"text": AI_SYSTEM}]},
                 "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                 "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1500,
                                      "responseMimeType": "application/json"}})
            return "".join(p.get("text", "") for p in
                           (r.get("candidates") or [{}])[0].get("content", {}).get("parts", []))
    if groq:
            r = _ai_http("https://api.groq.com/openai/v1/chat/completions",
                         {"model": "llama-3.3-70b-versatile", "temperature": 0.1, "max_tokens": 1500,
                          "response_format": {"type": "json_object"},
                          "messages": [{"role": "system", "content": AI_SYSTEM},
                                       {"role": "user", "content": user_text}]},
                         {"Authorization": "Bearer " + groq})
            return (r.get("choices") or [{}])[0].get("message", {}).get("content", "")
    if openrouter:
            r = _ai_http("https://openrouter.ai/api/v1/chat/completions",
                         {"model": os.environ.get("LLM_MODEL") or "meta-llama/llama-3.3-70b-instruct",
                          "temperature": 0.1, "max_tokens": 1500,
                          "messages": [{"role": "system", "content": AI_SYSTEM},
                                       {"role": "user", "content": user_text}]},
                         {"Authorization": "Bearer " + openrouter})
            return (r.get("choices") or [{}])[0].get("message", {}).get("content", "")
    # Без ключей — pollinations.ai, бесплатно и без регистрации.
    r = _ai_http("https://text.pollinations.ai/openai",
                 {"model": "openai", "temperature": 0.1, "max_tokens": 1500,
                  "messages": [{"role": "system", "content": AI_SYSTEM},
                               {"role": "user", "content": user_text}]})
    return (r.get("choices") or [{}])[0].get("message", {}).get("content", "")


_VALID_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _ai_validate(data, today):
    """Жёсткая проверка ответа модели. Всё подозрительное — отклоняем,
    приложение тогда разберёт текст локально."""
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return None
    events = []
    for e in data["events"][:20]:
        if not isinstance(e, dict):
            return None
        name = str(e.get("name") or "").strip()[:300]
        if not name:
            continue
        date = str(e.get("date") or "").strip()
        if not _VALID_DATE.match(date):
            date = today
        time_s = str(e.get("time") or "").strip()
        if time_s and not _VALID_TIME.match(time_s):
            return None
        end_s = str(e.get("end") or "").strip()
        if end_s and not _VALID_TIME.match(end_s):
            return None
        if time_s and end_s and end_s <= time_s:
            end_s = ""
        events.append({
            "name": name,
            "date": date,
            "time": time_s,
            "end": end_s,
            "location": str(e.get("location") or "").strip()[:300],
            "attach": e.get("attach") is True,
        })
    if not events:
        return None
    warnings = [str(w)[:200] for w in (data.get("warnings") or []) if isinstance(w, str)][:5]
    return {"events": events, "warnings": warnings}


def _parse_day(text, today, weekday):
    text = str(text or "").strip()[:2000]
    if not text:
        return _fail("Продиктуй дела дня одной фразой.")
    if not _VALID_DATE.match(today or ""):
        today = time.strftime("%Y-%m-%d")
    user = "Сегодня у пользователя %s (%s). Диктовка: %s" % (today, weekday or "", text)
    raw = _ai_ask(user)
    data = _ai_extract_json(raw or "")
    checked = _ai_validate(data, today)
    if not checked:
        resp = {"ok": False, "error": "ИИ не смог разобрать фразу."}
        if AI_LAST_ERROR:
            resp["debug"] = AI_LAST_ERROR[:300]
        return 200, resp
    return 200, {"ok": True, "events": checked["events"], "warnings": checked["warnings"]}


def handle_body(raw):
    try:
        body = json.loads(raw or "{}")
    except Exception:
        return _fail("Некорректный запрос.")
    if isinstance(body.get("parse_day"), str):
        return _parse_day(body.get("parse_day"), str(body.get("today") or ""),
                          str(body.get("weekday") or ""))
    if isinstance(body.get("legs"), list):
        try:
            return _chain(body.get("legs"), str(body.get("city") or ""))
        except urllib.error.URLError:
            return _fail("Сервис карт временно недоступен.")
        except Exception:
            return _fail("Не удалось посчитать цепочку. Укажи время вручную.")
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

        def do_GET(self):
            # Мгновенный ответ для прогрева: не трогает ни карты, ни ИИ,
            # только будит процесс, чтобы реальный запрос не ждал холодного старта.
            self._send(200, {"ok": True, "service": "trevozhnik-proxy"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if self.path.rstrip("/").endswith("wake"):
                self._send(200, {"ok": True})
                return
            status, payload = handle_body(self.rfile.read(min(length, 8192)))
            self._send(status, payload)

        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "8080"))
    print(f"travel_time proxy on :{port}")
    HTTPServer(("0.0.0.0", port), H).serve_forever()
