# -*- coding: utf-8 -*-
"""
Журнал клубу в Google Таблицях: читання учнів, оплат і відвідувань, запис оплат і відміток.

Доступ — через службовий акаунт Google (лише до таблиць, якими ви з ним поділилися):
  • Render → Environment → Secret Files: файл google-sa.json (ключ службового акаунта), або
  • змінна GOOGLE_SA_JSON з усім вмістом JSON-ключа.
Таблицю бот запам'ятовує командою /sheet <посилання> (або змінна SHEET_ID).

Будова журналу (як в Excel-файлі клубу): на аркуші групи в колонці A — учні, у B — «Абонемент» /
«Разове», у колонках C…AG — дні місяця 1…31 (сума оплати; 0 — був без оплати), AH — «Інше, грн».
"""

import base64
import json
import logging
import os
import re
import time
from datetime import date

import httpx

import config

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
API = os.getenv("SHEETS_API_URL", "https://sheets.googleapis.com/v4")
SA_FILE = os.getenv("GOOGLE_SA_FILE", "/etc/secrets/google-sa.json")
TIMEOUT = 15

_sa_cache = None
_token = {"value": None, "exp": 0}
_values_cache: dict[str, tuple[float, list]] = {}
VALUES_TTL = 30  # секунд — щоб кнопки /attend не смикали Google на кожне натискання


class SheetError(Exception):
    """Зрозуміла помилка для адміністратора (без технічних деталей і ключів)."""


# ---------- Службовий акаунт ----------

def _service_account():
    global _sa_cache
    if _sa_cache is not None:
        return _sa_cache
    raw = (os.getenv("GOOGLE_SA_JSON") or "").strip()
    if not raw and os.path.exists(SA_FILE):
        with open(SA_FILE, encoding="utf-8") as f:
            raw = f.read()
    if not raw:
        _sa_cache = False
        return False
    try:
        if not raw.startswith("{"):
            raw = base64.b64decode(raw).decode("utf-8")
        data = json.loads(raw)
        assert data.get("client_email") and data.get("private_key")
        _sa_cache = data
    except Exception:
        logger.error("Ключ службового акаунта Google пошкоджений (GOOGLE_SA_JSON / google-sa.json).")
        _sa_cache = False
    return _sa_cache


def configured() -> bool:
    return bool(_service_account())


def service_email() -> str | None:
    sa = _service_account()
    return sa["client_email"] if sa else None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


async def _access_token() -> str:
    if _token["value"] and _token["exp"] > time.time() + 60:
        return _token["value"]
    sa = _service_account()
    if not sa:
        raise SheetError("Google Таблиця не підключена: немає ключа службового акаунта.")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time())
    token_uri = sa.get("token_uri") or "https://oauth2.googleapis.com/token"
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iss": sa["client_email"], "scope": SCOPE, "aud": token_uri, "iat": now, "exp": now + 3600}
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}".encode()
    key = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{signing_input.decode()}.{_b64(signature)}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(token_uri, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    if r.status_code != 200:
        raise SheetError("Google не видав доступ (перевірте ключ службового акаунта).")
    data = r.json()
    _token.update(value=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)))
    return _token["value"]


async def _request(method: str, path: str, **kwargs):
    token = await _access_token()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.request(method, f"{API}{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs)
    if r.status_code == 403 or r.status_code == 404:
        body = r.text[:600]
        logger.warning("Google Sheets %s %s -> %s: %s", method, path.split("?")[0], r.status_code, body)
        if "SERVICE_DISABLED" in body or "has not been used" in body or "is disabled" in body:
            raise SheetError(
                "Google Sheets API не увімкнено в проєкті службового акаунта. "
                "Google Cloud → проєкт FCT Bot → «Google Sheets API» → Enable, зачекайте 3–5 хвилин і спробуйте знову."
            )
        raise SheetError(
            "Бот не має доступу до таблиці. Поділіться таблицею (кнопка «Поділитися» → «Редактор») "
            f"з адресою {service_email()} і перевірте посилання."
        )
    if r.status_code >= 400:
        logger.warning("Google Sheets %s %s -> %s: %s", method, path.split("?")[0], r.status_code, r.text[:600])
        raise SheetError(f"Google Таблиці відповіли помилкою {r.status_code}. Спробуйте пізніше.")
    return r.json() if r.content else {}


# ---------- Адреси клітинок ----------

def col_letter(n: int) -> str:
    """1 → A, 3 → C, 33 → AG."""
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def day_col(day: int) -> str:
    """День місяця → колонка (1 → C, 31 → AG)."""
    return col_letter(2 + day)


def quoted(sheet: str) -> str:
    return "'" + sheet.replace("'", "''") + "'"


def parse_sheet_id(text: str) -> str | None:
    text = (text or "").strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[a-zA-Z0-9_-]{20,}", text):
        return text
    return None


def sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


# ---------- Імена ----------

def norm_name(name: str) -> str:
    s = (name or "").lower().replace("’", "'").replace("ʼ", "'").replace("`", "'")
    s = re.sub(r"[^\w' ]+", " ", s)
    return " ".join(s.split())


_LOOSE = str.maketrans({"є": "е", "ї": "і", "и": "і", "ґ": "г", "ё": "е", "ы": "і", "'": None})


def loose_name(name: str) -> str:
    """Для порівняння: без апострофів, є=е, ї=і=и, ґ=г (типові розбіжності при наборі)."""
    return " ".join(norm_name(name).translate(_LOOSE).split())


def name_matches(query: str, candidate: str) -> bool:
    """«Посацький Віталік» = «Віталік Посацький»; регістр, зайві пробіли, апострофи,
    е/є, і/и/ї, г/ґ не мають значення; по батькові в запиті ігнорується."""
    q, c = loose_name(query), loose_name(candidate)
    if not q or not c:
        return False
    qt, ct = q.split(), c.split()
    if q == c or sorted(qt) == sorted(ct):
        return True
    # «Іваненко Олег Петрович» → «Іваненко Олег»
    return len(ct) >= 2 and len(qt) == len(ct) + 1 and set(ct) <= set(qt)


# Латиниця → кирилиця (зворотна транслітерація, щоб нік «vika.piatnychuk» знаходив «Пятничук Вікторія»)
_LAT_MULTI = [
    ("shch", "щ"), ("zgh", "зг"), ("kh", "х"), ("zh", "ж"), ("ts", "ц"), ("ch", "ч"), ("sh", "ш"),
    ("ya", "я"), ("ia", "я"), ("yu", "ю"), ("iu", "ю"), ("ye", "є"), ("ie", "є"), ("yi", "ї"),
    ("yo", "йо"), ("jo", "йо"), ("ja", "я"), ("ju", "ю"),
]
_LAT_ONE = {
    "a": "а", "b": "б", "v": "в", "h": "г", "g": "г", "d": "д", "e": "е", "z": "з", "y": "и",
    "i": "і", "j": "й", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "r": "р",
    "s": "с", "t": "т", "u": "у", "f": "ф", "c": "к", "w": "в", "x": "кс", "q": "к",
}


def lat_to_cyr(text: str) -> str:
    s = (text or "").lower()
    out, i = [], 0
    while i < len(s):
        for lat, cyr in _LAT_MULTI:
            if s.startswith(lat, i):
                out.append(cyr)
                i += len(lat)
                break
        else:
            out.append(_LAT_ONE.get(s[i], s[i]))
            i += 1
    return "".join(out)


def _plain(name: str) -> str:
    """Для порівняння: без апострофів, «_» і цифр (ніки на кшталт vika_piatnychuk2010)."""
    s = norm_name(name).replace("'", "").replace("_", " ")
    s = re.sub(r"\d+", " ", s)
    return " ".join(s.split())


def _variants(name: str) -> list[str]:
    base = _plain(name)
    out = [base] if base else []
    if re.search(r"[a-z]", base):
        cyr = _plain(lat_to_cyr(base))
        if cyr and cyr not in out:
            out.append(cyr)
    return out


def similar(query: str, candidate: str) -> float:
    """0..1: наскільки ім'я з бота схоже на ім'я в журналі (порядок слів, латиниця, апострофи — не важливі)."""
    from difflib import SequenceMatcher

    c = _plain(candidate)
    if not c:
        return 0.0
    c_tokens = [t for t in c.split() if len(t) > 1]
    best = 0.0
    for q in _variants(query):
        a = SequenceMatcher(None, q, c).ratio()
        b = SequenceMatcher(None, " ".join(sorted(q.split())), " ".join(sorted(c.split()))).ratio()
        # За словами: кожне слово з бота — з найближчим словом у журналі («віка» ~ «вікторія»,
        # «пятничук» = «пятничук»). Збіг прізвища важить найбільше.
        q_tokens = [t for t in q.split() if len(t) > 1]
        tok = 0.0
        if q_tokens and c_tokens:
            scores = []
            for t in q_tokens:
                r = max(SequenceMatcher(None, t, ct).ratio() for ct in c_tokens)
                if any(ct.startswith(t[:3]) or t.startswith(ct[:3]) for ct in c_tokens) and len(t) >= 3:
                    r = max(r, 0.75)
                scores.append(r)
            tok = sum(scores) / len(scores)
            if max(scores) >= 0.9 and len(q_tokens) == 1:
                tok = max(tok, 0.8)  # один нік = прізвище («piatnychuk»)
        best = max(best, a, b, tok)
    return best


# ---------- Читання журналу ----------

def group_titles() -> list[str]:
    return [g[0] for g in config.SHEET_GROUPS]


def group_label(title: str) -> str:
    for t, label in config.SHEET_GROUPS:
        if t == title:
            return label
    return title


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip().replace(" ", "").replace(",", ".")
        if re.fullmatch(r"-?\d+(\.\d+)?", t):
            return float(t)
    return None


def invalidate():
    _values_cache.clear()


async def read_groups(sheet_id: str, use_cache=True) -> dict:
    """{назва аркуша: [ {row, name, kind, days: {день: число}, other} ]} + місяць журналу."""
    key = sheet_id
    cached = _values_cache.get(key)
    if use_cache and cached and time.time() - cached[0] < VALUES_TTL:
        return cached[1]
    result = await read_tabs(sheet_id, [(t, t) for t in group_titles()], with_month=True)
    _values_cache[key] = (time.time(), result)
    return result


async def read_tabs(sheet_id: str, tabs: list[tuple[str, str]], with_month=False) -> dict:
    """Читає аркуші груп. tabs: [(назва групи, назва аркуша)] — аркуш може бути архівним."""
    first, last = config.SHEET_FIRST_ROW, config.SHEET_LAST_ROW
    ranges = [f"{quoted(tab)}!A{first}:AH{last}" for _, tab in tabs]
    if with_month:
        ranges.append(config.SHEET_MONTH_CELL)
    data = await _request(
        "GET", f"/spreadsheets/{sheet_id}/values:batchGet",
        params=[("ranges", r) for r in ranges] + [("valueRenderOption", "UNFORMATTED_VALUE"),
                                                 ("dateTimeRenderOption", "SERIAL_NUMBER")],
    )
    vrs = data.get("valueRanges", [])
    result = {"groups": {}, "month": None}
    for (title, _tab), vr in zip(tabs, vrs):
        students = []
        for i, row in enumerate(vr.get("values", [])):
            name = str(row[0]).strip() if len(row) > 0 and row[0] is not None else ""
            if not name:
                continue
            kind = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
            days = {}
            for d in range(1, 32):
                idx = 1 + d  # A=0, B=1, C=2 → день 1
                if idx < len(row):
                    n = _num(row[idx])
                    if n is not None:
                        days[d] = n
            other = _num(row[33]) if len(row) > 33 else None
            students.append({"sheet": title, "row": first + i, "name": name, "kind": kind,
                             "days": days, "other": other or 0.0})
        result["groups"][title] = students
    # Місяць журналу: серійне число дати Excel/Sheets або текст
    if with_month and len(vrs) > len(tabs):
        vals = vrs[-1].get("values") or [[None]]
        result["month"] = _to_month(vals[0][0] if vals and vals[0] else None)
    return result


def _to_month(v):
    """Повертає (рік, місяць) з клітинки місяця журналу."""
    n = _num(v)
    if n is not None and n > 20000:  # серійна дата (дні від 30.12.1899)
        d = date.fromordinal(date(1899, 12, 30).toordinal() + int(n))
        return (d.year, d.month)
    if isinstance(v, str):
        m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", v)
        if m:
            return (int(m.group(3)), int(m.group(2)))
    return None


def find_students(groups: dict, name: str, sheet: str | None = None) -> list[dict]:
    out = []
    for title, students in groups["groups"].items():
        if sheet and title != sheet:
            continue
        out += [s for s in students if name_matches(name, s["name"])]
    return out


def suggest_students(groups: dict, name: str, sheet: str | None = None, limit=4) -> list[dict]:
    scored = []
    for title, students in groups["groups"].items():
        if sheet and title != sheet:
            continue
        for s in students:
            r = similar(name, s["name"])
            if r >= 0.7:
                scored.append((r, s))
    scored.sort(key=lambda x: -x[0])
    return [s for _, s in scored[:limit]]


def student_total(s: dict) -> float:
    return sum(v for v in s["days"].values() if v > 0) + (s.get("other") or 0)


def student_visits(s: dict) -> int:
    return len(s["days"])


# ---------- Запис ----------

async def read_cell(sheet_id: str, a1: str):
    data = await _request("GET", f"/spreadsheets/{sheet_id}/values/{a1}",
                          params={"valueRenderOption": "UNFORMATTED_VALUE"})
    vals = data.get("values") or [[None]]
    return vals[0][0] if vals and vals[0] else None


async def write_cells(sheet_id: str, updates: list[tuple[str, object]]):
    """updates: [(A1, значення)]. Значення '' очищає клітинку."""
    if not updates:
        return
    body = {"valueInputOption": "RAW",
            "data": [{"range": a1, "values": [[v]]} for a1, v in updates]}
    await _request("POST", f"/spreadsheets/{sheet_id}/values:batchUpdate", json=body)
    invalidate()


async def add_payment(sheet_id: str, sheet: str, row: int, expected_name: str, day: int, amount: float):
    """Додає суму в клітинку дня (0 + 1200 = 1200; 1200 + 200 = 1400). Повертає нове значення."""
    name = await read_cell(sheet_id, f"{quoted(sheet)}!A{row}")
    if not name_matches(expected_name, str(name or "")):
        raise SheetError("Рядок учня в журналі змінився — оновіть і спробуйте ще раз.")
    a1 = f"{quoted(sheet)}!{day_col(day)}{row}"
    current = await read_cell(sheet_id, a1)
    if current not in (None, "") and _num(current) is None:
        raise SheetError(f"У клітинці {day_col(day)}{row} вже є текст — запишіть оплату вручну.")
    new_value = (_num(current) or 0) + amount
    new_value = int(new_value) if float(new_value).is_integer() else new_value
    await write_cells(sheet_id, [(a1, new_value)])
    return new_value


async def check_sheet(sheet_id: str) -> dict:
    """Перевіряє доступ і будову таблиці. Повертає {title, missing, groups, month}."""
    meta = await _request("GET", f"/spreadsheets/{sheet_id}",
                          params={"fields": "properties.title,sheets.properties.title"})
    titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    missing = [t for t in group_titles() if t not in titles]
    info = {"title": meta.get("properties", {}).get("title", ""), "missing": missing}
    if not missing:
        groups = await read_groups(sheet_id, use_cache=False)
        info["groups"] = {t: len(v) for t, v in groups["groups"].items()}
        info["month"] = groups["month"]
    return info


# ---------- Структура таблиці, архів місяців ----------

def archive_title(title: str, month: tuple[int, int]) -> str:
    """«ТБ-1 (6-11)» + (2026, 11) → «ТБ-1 (6-11) · 11.2026»."""
    return f"{title} · {month[1]:02d}.{month[0]}"


def date_serial(d: date) -> int:
    return d.toordinal() - date(1899, 12, 30).toordinal()


async def spreadsheet_meta(sheet_id: str) -> dict:
    """{title, sheets: [{title, id, hidden, index}]}"""
    meta = await _request(
        "GET", f"/spreadsheets/{sheet_id}",
        params={"fields": "properties.title,sheets.properties(sheetId,title,hidden,index)"})
    out = []
    for sh in meta.get("sheets", []):
        p = sh.get("properties", {})
        out.append({"title": p.get("title", ""), "id": p.get("sheetId"), "hidden": bool(p.get("hidden")),
                    "index": p.get("index", 0)})
    return {"title": meta.get("properties", {}).get("title", ""), "sheets": out}


def archived_months(meta: dict) -> list[tuple[int, int]]:
    """Місяці, для яких в таблиці є архівні аркуші всіх груп (нові спершу)."""
    titles = {s["title"] for s in meta["sheets"]}
    months = set()
    for t in titles:
        m = re.search(r" · (\d{2})\.(\d{4})$", t)
        if m:
            months.add((int(m.group(2)), int(m.group(1))))
    ok = [mo for mo in months if all(archive_title(g, mo) in titles for g in group_titles())]
    return sorted(ok, reverse=True)


async def batch_update(sheet_id: str, requests: list[dict]) -> dict:
    if not requests:
        return {}
    res = await _request("POST", f"/spreadsheets/{sheet_id}:batchUpdate", json={"requests": requests})
    invalidate()
    return res


async def read_formulas(sheet_id: str, ranges: list[str]) -> list[list[list]]:
    """Значення як ввели (формули — текстом «=…»)."""
    data = await _request(
        "GET", f"/spreadsheets/{sheet_id}/values:batchGet",
        params=[("ranges", r) for r in ranges] + [("valueRenderOption", "FORMULA")],
    )
    return [vr.get("values", []) for vr in data.get("valueRanges", [])]


async def clear_ranges(sheet_id: str, ranges: list[str]):
    for i in range(0, len(ranges), 500):
        await _request("POST", f"/spreadsheets/{sheet_id}/values:batchClear", json={"ranges": ranges[i:i + 500]})
    invalidate()
