from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
from mcp.server.mcpserver import MCPServer

VERSION = "1.5.0"
SITE_URL = (os.environ.get("MOODLE_URL") or "https://e.sfu-kras.ru").rstrip("/")
SERVICE = os.environ.get("MOODLE_SERVICE") or "moodle_mobile_app"
USERNAME = (os.environ.get("SFU_USERNAME") or "").strip()
PASSWORD = os.environ.get("SFU_PASSWORD") or ""

MAX_TEXT_CONTENT = 15000
MAX_INDEX_DESC = 400
MAX_SEARCH_LIMIT = 50
KRASNOYARSK_TZ = "Asia/Krasnoyarsk"


def _cache_dir() -> Path:
    override = os.environ.get("SFU_MOODLE_CACHE_DIR")
    if override:
        base = Path(override)
    else:
        local = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
        base = Path(local) / "sfu-moodle-mcp" if local else Path.home() / ".cache" / "sfu-moodle-mcp"
    base.mkdir(parents=True, exist_ok=True)
    return base


CACHE_FILE = _cache_dir() / "index.json"


class MoodleError(Exception):
    def __init__(self, code: str, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


class ResolveError(Exception):
    def __init__(self, message: str, candidates: list[dict[str, Any]]):
        super().__init__(message)
        self.message = message
        self.candidates = candidates


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _json_out(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _error_json(exc: Exception) -> str:
    if isinstance(exc, MoodleError):
        payload: dict[str, Any] = {"ok": False, "error": exc.code, "message": exc.message}
        if exc.extra:
            for key, value in exc.extra.items():
                if key not in payload:
                    payload[key] = value
        return _json_out(payload)
    if isinstance(exc, ResolveError):
        return _json_out(
            {
                "ok": False,
                "error": "ambiguous",
                "message": exc.message,
                "candidates": exc.candidates,
            }
        )
    return _json_out(
        {
            "ok": False,
            "error": "internal_error",
            "message": f"{type(exc).__name__}: {exc}",
        }
    )


class _HTMLTextExtractor(HTMLParser):
    BLOCK_TAGS = {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "main",
        "aside",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "table",
        "ul",
        "ol",
        "hr",
        "figure",
        "figcaption",
    }
    SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.pre = 0
        self.links: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_map = {k.lower(): (v or "") for k, v in attrs}
        if tag in self.SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "br":
            self.out.append("\n")
            return
        if tag == "hr":
            self.out.append("\n")
            return
        if tag == "img":
            alt = attrs_map.get("alt", "").strip()
            if alt:
                self.out.append(f"[{alt}]")
            return
        if tag == "a":
            href = attrs_map.get("href", "").strip()
            if href.startswith("/"):
                href = SITE_URL + href
            if not href or href.startswith("#") or href.lower().startswith("javascript:"):
                href = ""
            self.links.append(href or None)
            return
        if tag == "li":
            self.out.append("\n- ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag in self.BLOCK_TAGS:
            self.out.append("\n")
        if tag == "pre":
            self.pre += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "a":
            href = self.links.pop() if self.links else None
            if href:
                self.out.append(f" ({href})")
            return
        if tag in self.BLOCK_TAGS:
            self.out.append("\n")
        if tag == "pre":
            self.pre = max(0, self.pre - 1)

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.pre:
            self.out.append(data)
        else:
            self.out.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        raw = "".join(self.out)
        raw = raw.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
        lines: list[str] = []
        for line in raw.splitlines():
            line = re.sub(r"[ \t]+", " ", line).strip()
            lines.append(line)
        result: list[str] = []
        prev_blank = False
        for line in lines:
            if not line:
                if result and not prev_blank:
                    result.append("")
                prev_blank = True
            else:
                result.append(line)
                prev_blank = False
        return "\n".join(result).strip()


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    if not value.strip():
        return ""
    try:
        parser = _HTMLTextExtractor()
        parser.feed(value)
        parser.close()
        text = parser.text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value)
        text = re.sub(r"\s+", " ", text).strip()
    return text


def _short(text: str, max_len: int) -> str:
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    space = cut.rfind(" ")
    if space > max_len * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,.;:-") + "..."


def _fmt_ts(value: Any) -> str | None:
    ts = _to_int(value)
    if ts <= 0:
        return None
    try:
        dt = datetime.fromtimestamp(ts, tz=ZoneInfo(KRASNOYARSK_TZ))
    except Exception:
        dt = datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M")


def _grade_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        number = float(text)
        if number.is_integer():
            return str(int(number))
        return f"{number:.4f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return text


def _is_visible(obj: dict[str, Any]) -> bool:
    if obj.get("visible") in (0, False, "0"):
        return False
    if obj.get("uservisible") is False:
        return False
    return True


def _norm(value: Any) -> str:
    text = str(value or "").lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(value: Any) -> list[str]:
    text = _norm(value)
    return text.split() if text else []


def _token_match(qt: str, tt: str) -> bool:
    if qt == tt:
        return True
    if len(qt) >= 3 and tt.startswith(qt):
        return True
    if len(tt) >= 3 and qt.startswith(tt):
        return True
    if len(qt) >= 4 and len(tt) >= 4:
        common = 0
        for a, b in zip(qt, tt):
            if a == b:
                common += 1
            else:
                break
        if common >= 4:
            return True
    return False


def _text_matches(query: str, text: str) -> bool:
    qtokens = _tokens(query)
    if not qtokens:
        return True
    text_tokens = _tokens(text)
    return all(any(_token_match(qt, tt) for tt in text_tokens) for qt in qtokens)


# ---------------------------------------------------------------------------
# Moodle HTTP / token layer
# ---------------------------------------------------------------------------

_client = httpx.Client(
    timeout=httpx.Timeout(40.0, connect=15.0),
    follow_redirects=True,
    headers={"User-Agent": f"sfu-moodle-mcp/{VERSION}"},
)

_token: str | None = None
_site_info: dict[str, Any] | None = None
_available_functions: set[str] | None = None
_token_lock = threading.RLock()
_meta_lock = threading.RLock()
_cache_lock = threading.RLock()
_quiz_lock = threading.RLock()
_quiz_saved_answers: dict[int, dict[str, str]] = {}


def _require_env() -> None:
    missing = []
    if not USERNAME:
        missing.append("SFU_USERNAME")
    if not PASSWORD:
        missing.append("SFU_PASSWORD")
    if missing:
        raise MoodleError(
            "not_configured",
            "Не заданы переменные окружения: "
            + ", ".join(missing)
            + ". Задайте их через setx (например, setx SFU_PASSWORD \"...\") и полностью перезапустите OpenCode.",
        )


def _flatten_params(prefix: str, value: Any, out: list[tuple[str, str]]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten_params(f"{prefix}[{k}]", v, out)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _flatten_params(f"{prefix}[{i}]", v, out)
    else:
        if value is None:
            out.append((prefix, ""))
        elif isinstance(value, bool):
            out.append((prefix, "1" if value else "0"))
        else:
            out.append((prefix, str(value)))


def _fetch_token() -> str:
    _require_env()
    try:
        resp = _client.post(
            f"{SITE_URL}/login/token.php",
            data={"username": USERNAME, "password": PASSWORD, "service": SERVICE},
        )
    except httpx.HTTPError as exc:
        raise MoodleError("network_error", f"Не удалось подключиться к {SITE_URL}: {type(exc).__name__}") from exc
    try:
        data = resp.json()
    except Exception as exc:
        raise MoodleError(
            "bad_response",
            f"login/token.php вернул не JSON (HTTP {resp.status_code}).",
        ) from exc
    error_payload = data if isinstance(data, dict) else {}
    token = error_payload.get("token")
    if token:
        return str(token)
    code = str(error_payload.get("errorcode") or "auth_error")
    raw_message = str(error_payload.get("error") or error_payload.get("message") or "")
    if code == "invalidlogin":
        message = "Неверный логин или пароль. Проверьте переменные окружения SFU_USERNAME и SFU_PASSWORD."
    elif code == "servicenotavailable":
        message = f"Служба веб-сервисов '{SERVICE}' недоступна на сайте."
    else:
        message = raw_message or f"Не удалось получить токен (код {code})."
    raise MoodleError(code, message)


def _get_token() -> str:
    global _token
    with _token_lock:
        if _token is None:
            _token = _fetch_token()
        return _token


def _post_ws(function: str, params: dict[str, Any] | None, token: str) -> Any:
    fields: list[tuple[str, str]] = [
        ("wstoken", token),
        ("wsfunction", function),
        ("moodlewsrestformat", "json"),
    ]
    if params:
        for key, value in params.items():
            _flatten_params(key, value, fields)
    form: dict[str, str] = {}
    for key, value in fields:
        form[key] = value
    try:
        resp = _client.post(f"{SITE_URL}/webservice/rest/server.php", data=form)
    except httpx.HTTPError as exc:
        raise MoodleError("network_error", f"Сетевая ошибка при вызове {function}: {type(exc).__name__}") from exc
    try:
        data = resp.json()
    except Exception as exc:
        snippet = re.sub(r"\s+", " ", resp.text[:200])
        raise MoodleError(
            "bad_response",
            f"{function}: HTTP {resp.status_code}, ответ не JSON: {snippet}",
        ) from exc
    if isinstance(data, dict) and data.get("exception") and data.get("errorcode"):
        raise MoodleError(str(data.get("errorcode")), str(data.get("message") or data.get("exception")))
    if resp.status_code >= 400:
        raise MoodleError("http_error", f"{function}: HTTP {resp.status_code}")
    return data


def _call_api(
    function: str,
    params: dict[str, Any] | None = None,
    *,
    retry: bool = True,
) -> Any:
    global _token, _site_info, _available_functions
    used_token = _get_token()
    try:
        return _post_ws(function, params, used_token)
    except MoodleError as exc:
        if exc.code == "invalidtoken" and retry:
            with _token_lock:
                if _token == used_token:
                    _token = None
            with _meta_lock:
                _site_info = None
                _available_functions = None
            return _call_api(function, params, retry=False)
        raise


def _get_site_info() -> dict[str, Any]:
    global _site_info, _available_functions
    with _meta_lock:
        if _site_info is not None:
            return _site_info
    info = _call_api("core_webservice_get_site_info", {})
    if not isinstance(info, dict):
        raise MoodleError("bad_response", "core_webservice_get_site_info вернул неожиданный ответ.")
    functions: set[str] = set()
    for item in info.get("functions") or []:
        if isinstance(item, dict) and item.get("name"):
            functions.add(str(item["name"]))
    with _meta_lock:
        _site_info = info
        _available_functions = functions or None
    return info


def _has_function(name: str) -> bool:
    try:
        _get_site_info()
    except MoodleError:
        return True
    with _meta_lock:
        return not _available_functions or name in _available_functions


def _user_id() -> int:
    info = _get_site_info()
    uid = _to_int(info.get("userid"))
    if not uid:
        raise MoodleError("auth_error", "Не удалось определить userid текущего пользователя.")
    return uid


# ---------------------------------------------------------------------------
# Index / cache
# ---------------------------------------------------------------------------


def _load_cache() -> dict[str, Any] | None:
    try:
        if not CACHE_FILE.exists():
            return None
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _load_valid_cache() -> dict[str, Any] | None:
    cache = _load_cache()
    if not cache:
        return None
    if cache.get("site_url") != SITE_URL:
        return None
    if str(cache.get("username") or "").strip().lower() != USERNAME.strip().lower():
        return None
    if not isinstance(cache.get("courses"), list):
        return None
    return cache


def _save_cache(cache: dict[str, Any]) -> None:
    cache["version"] = 1
    cache["site_url"] = SITE_URL
    cache["username"] = USERNAME
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, CACHE_FILE)


def _index_summary(cache: dict[str, Any]) -> dict[str, Any]:
    courses = cache.get("courses") or []
    sections = 0
    items = 0
    for course in courses:
        for section in course.get("sections") or []:
            sections += 1
            items += len(section.get("items") or [])
    errors = [
        {"course_id": c.get("id"), "course": c.get("fullname"), "error": c.get("error")}
        for c in courses
        if c.get("error")
    ]
    return {
        "index_built_at": cache.get("built_at"),
        "courses": len(courses),
        "sections": sections,
        "items": items,
        "errors": errors,
    }


def _make_course_entry(meta: dict[str, Any], contents: Any, error: str | None = None) -> dict[str, Any]:
    sections: list[dict[str, Any]] = []
    if isinstance(contents, list):
        for raw_section in contents:
            if not isinstance(raw_section, dict):
                continue
            sec_items: list[dict[str, Any]] = []
            for module in raw_section.get("modules") or []:
                if not isinstance(module, dict):
                    continue
                modname = str(module.get("modname") or "")
                name = str(module.get("name") or "").strip()
                desc = _clean_text(module.get("description") or "")
                if modname == "label" and (not name or name.lower() in ("label", "метка", "текст")):
                    name = _short(desc, 80) or "Метка"
                cmid = _to_int(module.get("id"))
                if not cmid:
                    continue
                item = {
                    "cmid": cmid,
                    "instance": _to_int(module.get("instance")),
                    "modname": modname,
                    "name": name or modname,
                    "url": str(module.get("url") or ""),
                    "visible": 1 if _is_visible({"visible": module.get("visible", 1)}) else 0,
                    "indent": _to_int(module.get("indent")),
                    "description": _short(desc, MAX_INDEX_DESC),
                }
                sec_items.append(item)
            sec_num = _to_int(raw_section.get("section"))
            sections.append(
                {
                    "id": _to_int(raw_section.get("id")),
                    "section": sec_num,
                    "name": str(raw_section.get("name") or "").strip() or f"Раздел {sec_num}",
                    "visible": 1 if raw_section.get("visible", 1) not in (0, False, "0") else 0,
                    "uservisible": bool(raw_section.get("uservisible", True)),
                    "summary": _short(_clean_text(raw_section.get("summary") or ""), MAX_INDEX_DESC),
                    "items": sec_items,
                }
            )
    entry: dict[str, Any] = {
        "id": _to_int(meta.get("id")),
        "shortname": str(meta.get("shortname") or ""),
        "fullname": str(meta.get("fullname") or meta.get("displayname") or ""),
        "displayname": str(meta.get("displayname") or meta.get("fullname") or ""),
        "category": str(meta.get("categoryname") or meta.get("category") or ""),
        "summary": _short(_clean_text(meta.get("summary") or ""), MAX_INDEX_DESC),
        "visible": 1 if meta.get("visible", 1) not in (0, False, "0") else 0,
        "startdate": _to_int(meta.get("startdate")),
        "enddate": _to_int(meta.get("enddate")),
        "sections": sections,
        "fetched_at": _utc_now_iso(),
    }
    if error:
        entry["error"] = error
    return entry


def _build_index() -> dict[str, Any]:
    uid = _user_id()
    raw_courses = _call_api("core_enrol_get_users_courses", {"userid": uid})
    if not isinstance(raw_courses, list):
        raw_courses = []
    course_metas = [c for c in raw_courses if isinstance(c, dict) and _to_int(c.get("id"))]
    entries: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    def fetch(course_id: int) -> Any:
        return _call_api("core_course_get_contents", {"courseid": course_id})

    if course_metas:
        with ThreadPoolExecutor(max_workers=3) as pool:
            future_map = {pool.submit(fetch, _to_int(c.get("id"))): c for c in course_metas}
            for future in as_completed(future_map):
                meta = future_map[future]
                course_id = _to_int(meta.get("id"))
                try:
                    contents = future.result()
                    entries.append(_make_course_entry(meta, contents))
                except Exception as exc:  # noqa: BLE001
                    message = exc.message if isinstance(exc, MoodleError) else f"{type(exc).__name__}: {exc}"
                    failures.append(
                        {
                            "course_id": course_id,
                            "course": meta.get("fullname") or "",
                            "error": message,
                        }
                    )
                    entries.append(_make_course_entry(meta, [], error=message))

    order = {_to_int(c.get("id")): i for i, c in enumerate(course_metas)}
    entries.sort(key=lambda e: order.get(e.get("id"), 10**9))
    cache = {
        "version": 1,
        "site_url": SITE_URL,
        "username": USERNAME,
        "built_at": _utc_now_iso(),
        "userid": uid,
        "courses": entries,
    }
    with _cache_lock:
        _save_cache(cache)
    summary = _index_summary(cache)
    return {"ok": True, **summary, "failures": failures, "cache_file": str(CACHE_FILE)}


def _ensure_cache() -> dict[str, Any]:
    cache = _load_valid_cache()
    if cache is not None:
        return cache
    _build_index()
    cache = _load_valid_cache()
    if cache is None:
        raise MoodleError("index_error", "Не удалось построить индекс курсов.")
    return cache


def _refresh_course_in_cache(course_meta: dict[str, Any]) -> dict[str, Any]:
    course_id = _to_int(course_meta.get("id"))
    contents = _call_api("core_course_get_contents", {"courseid": course_id})
    fresh = _make_course_entry(course_meta, contents)
    with _cache_lock:
        cache = _load_valid_cache()
        if cache is None:
            cache = {
                "version": 1,
                "site_url": SITE_URL,
                "username": USERNAME,
                "built_at": _utc_now_iso(),
                "userid": _user_id(),
                "courses": [fresh],
            }
        else:
            replaced = False
            for i, existing in enumerate(cache["courses"]):
                if _to_int(existing.get("id")) == course_id:
                    merged = dict(existing)
                    merged.update(fresh)
                    cache["courses"][i] = merged
                    replaced = True
                    break
            if not replaced:
                cache["courses"].append(fresh)
        _save_cache(cache)
    return fresh


def _course_brief(course: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": course.get("id"),
        "shortname": course.get("shortname"),
        "fullname": course.get("fullname"),
        "category": course.get("category"),
    }


def _score_course(course: dict[str, Any], ref: str) -> float:
    fullname = str(course.get("fullname") or "")
    shortname = str(course.get("shortname") or "")
    text = f"{fullname} {shortname}"
    ref_norm = _norm(ref)
    if not ref_norm:
        return 0.0
    if ref_norm == _norm(fullname) or ref_norm == _norm(shortname):
        return 500.0
    qtokens = ref_norm.split()
    text_tokens = _tokens(text)
    matched = sum(1 for qt in qtokens if any(_token_match(qt, tt) for tt in text_tokens))
    if matched == 0:
        return 0.0
    score = (matched / max(1, len(qtokens))) * 100.0
    if ref_norm in _norm(text):
        score += 60.0
    if matched == len(qtokens):
        score += 20.0
    return score


def _resolve_course(ref: Any, cache: dict[str, Any]) -> dict[str, Any]:
    ref_str = str(ref or "").strip()
    if not ref_str:
        raise MoodleError("invalid_argument", "Не указан курс (id, shortname или название).")
    courses = [c for c in cache.get("courses") or [] if isinstance(c, dict)]
    if not courses:
        raise MoodleError("no_courses", "Список курсов пуст. Построй индекс командой build_index.")
    if ref_str.isdigit():
        for course in courses:
            if _to_int(course.get("id")) == int(ref_str):
                return course
    scored: list[tuple[float, dict[str, Any]]] = []
    for course in courses:
        score = _score_course(course, ref_str)
        if score > 0:
            scored.append((score, course))
    scored.sort(key=lambda pair: -pair[0])
    if not scored:
        raise MoodleError("course_not_found", f"Курс '{ref_str}' не найден среди ваших курсов.")
    best_score, best = scored[0]
    if best_score >= 500.0:
        exact = [c for s, c in scored if s >= 500.0]
        if len(exact) == 1:
            return exact[0]
        scored = [(s, c) for s, c in scored if s >= 500.0]
    close = [c for s, c in scored if s >= best_score - 8.0][:6]
    if len(close) > 1:
        raise ResolveError(
            f"Запрос '{ref_str}' подходит к нескольким курсам. Уточните shortname или id.",
            [_course_brief(c) for c in close],
        )
    return best


def _iter_course_items(course: dict[str, Any]):
    for section in course.get("sections") or []:
        section_name = section.get("name") or ""
        section_visible = section.get("visible", 1) not in (0, False, "0") and section.get("uservisible", True) is not False
        for item in section.get("items") or []:
            yield section, section_name, section_visible, item


def _score_item(
    qtokens: list[str],
    query_norm: str,
    course: dict[str, Any],
    section_name: str,
    item: dict[str, Any],
) -> float:
    if not qtokens:
        return 0.0
    item_name = str(item.get("name") or "")
    description = str(item.get("description") or "")
    item_tokens = _tokens(item_name)
    section_tokens = _tokens(section_name)
    course_tokens = _tokens(f"{course.get('fullname', '')} {course.get('shortname', '')}")
    desc_tokens = _tokens(description)
    score = 0.0
    matched = 0
    for qt in qtokens:
        weight = 0.0
        if any(_token_match(qt, tt) for tt in item_tokens):
            weight = 12.0
        elif any(_token_match(qt, tt) for tt in section_tokens):
            weight = 5.0
        elif any(_token_match(qt, tt) for tt in course_tokens):
            weight = 4.0
        elif any(_token_match(qt, tt) for tt in desc_tokens):
            weight = 2.0
        if weight:
            matched += 1
            score += weight
    if matched == 0:
        return 0.0
    item_norm = _norm(item_name)
    section_norm = _norm(section_name)
    if query_norm and query_norm in item_norm:
        score += 25.0
    elif query_norm and query_norm in section_norm:
        score += 8.0
    if matched == len(qtokens):
        score += 10.0
    else:
        score *= matched / len(qtokens)
        if matched < max(1, (len(qtokens) + 1) // 2):
            return 0.0
    if item.get("visible") in (0, False, "0"):
        score *= 0.35
    return score


def _search_courses(cache: dict[str, Any], query: str, limit: int = 5) -> list[dict[str, Any]]:
    scored = []
    for course in cache.get("courses") or []:
        score = _score_course(course, query)
        if score > 0:
            scored.append((score, course))
    scored.sort(key=lambda pair: -pair[0])
    return [_course_brief(c) for _, c in scored[:limit]]


# ---------------------------------------------------------------------------
# Module details
# ---------------------------------------------------------------------------

SIMPLE_MODULE_FUNCTIONS: dict[str, tuple[str, str]] = {
    "page": ("mod_page_get_pages_by_courses", "pages"),
    "resource": ("mod_resource_get_resources_by_courses", "resources"),
    "folder": ("mod_folder_get_folders_by_courses", "folders"),
    "url": ("mod_url_get_urls_by_courses", "urls"),
    "quiz": ("mod_quiz_get_quizzes_by_courses", "quizzes"),
    "forum": ("mod_forum_get_forums_by_courses", "forums"),
    "label": ("mod_label_get_labels_by_courses", "labels"),
    "book": ("mod_book_get_books_by_courses", "books"),
}


def _parse_file_entries(files: Any, with_modified: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(files, list):
        return out
    for file_info in files:
        if not isinstance(file_info, dict):
            continue
        name = str(file_info.get("filename") or file_info.get("name") or "")
        url = str(file_info.get("fileurl") or file_info.get("url") or "")
        if not name and not url:
            continue
        entry: dict[str, Any] = {"name": name}
        if file_info.get("filesize") is not None:
            entry["size"] = file_info.get("filesize")
        if file_info.get("mimetype"):
            entry["mimetype"] = file_info.get("mimetype")
        if with_modified and file_info.get("timemodified"):
            entry["modified_at"] = _fmt_ts(file_info.get("timemodified"))
        if url:
            entry["url"] = url
        out.append(entry)
    return out


def _fetch_comments(
    contextlevel: str,
    instanceid: int,
    component: str,
    area: str,
    itemid: int,
) -> list[dict[str, Any]]:
    if not _has_function("core_comment_get_comments"):
        return []
    collected: list[dict[str, Any]] = []
    seen: set[int] = set()
    for page in range(50):
        data = _call_api(
            "core_comment_get_comments",
            {
                "contextlevel": contextlevel,
                "instanceid": instanceid,
                "component": component,
                "area": area,
                "itemid": itemid,
                "page": page,
            },
        )
        raw = data.get("comments") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not raw:
            break
        new_count = 0
        for comment in raw:
            if not isinstance(comment, dict):
                continue
            comment_id = _to_int(comment.get("id"))
            if comment_id and comment_id in seen:
                continue
            if comment_id:
                seen.add(comment_id)
            collected.append(comment)
            new_count += 1
        if new_count == 0:
            break
        total = _to_int(data.get("count")) if isinstance(data, dict) else 0
        if total and len(collected) >= total:
            break
    return collected


def _extract_files(record: dict[str, Any]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(file_info: Any) -> None:
        if not isinstance(file_info, dict):
            return
        name = str(file_info.get("filename") or file_info.get("name") or "")
        url = str(file_info.get("fileurl") or file_info.get("url") or "")
        if not name and not url:
            return
        key = (name, url)
        if key in seen:
            return
        seen.add(key)
        entry: dict[str, Any] = {"name": name}
        if file_info.get("filesize") is not None:
            entry["size"] = file_info.get("filesize")
        if file_info.get("mimetype"):
            entry["mimetype"] = file_info.get("mimetype")
        if url:
            entry["url"] = url
        files.append(entry)

    for key in (
        "contentfiles",
        "introfiles",
        "introattachments",
        "submissionattachments",
        "files",
        "attachments",
        "file",
    ):
        value = record.get(key)
        if isinstance(value, list):
            for file_info in value:
                add(file_info)
        elif isinstance(value, dict):
            add(value)
    return files


def _invalidate_token(used_token: str) -> None:
    global _token, _site_info, _available_functions
    with _token_lock:
        if _token == used_token:
            _token = None
    with _meta_lock:
        _site_info = None
        _available_functions = None


def _download_base_dir() -> Path:
    override = os.environ.get("SFU_MOODLE_DOWNLOAD_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Downloads" / "sfu-moodle"


_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_filename(name: str, fallback: str = "file.bin") -> str:
    cleaned = unquote(str(name or "")).strip()
    cleaned = Path(cleaned).name
    cleaned = _INVALID_FILENAME_CHARS.sub("_", cleaned).strip().rstrip(". ")
    if not cleaned:
        cleaned = fallback
    return cleaned[:200]


def _prepare_moodle_file_url(url: str) -> tuple[str, list[tuple[str, str]]]:
    raw = str(url or "").strip()
    if not raw:
        raise MoodleError("invalid_argument", "Пустой URL файла.")
    parsed = urlparse(raw)
    site = urlparse(SITE_URL)
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != site.netloc.lower():
        raise MoodleError("invalid_url", f"Можно скачивать только файлы с сайта {site.netloc}.")
    path = parsed.path
    if path.startswith("/pluginfile.php/"):
        path = "/webservice" + path
    if not path.startswith("/webservice/pluginfile.php/"):
        raise MoodleError("invalid_url", "Поддерживаются только ссылки pluginfile.php (файлы Moodle).")
    params = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in ("token", "wstoken")
    ]
    return f"{site.scheme}://{site.netloc}{path}", params


def _download_moodle_file(url: str) -> bytes:
    base_url, query_params = _prepare_moodle_file_url(url)
    token = _get_token()
    for attempt in (1, 2):
        params = list(query_params) + [("token", token)]
        try:
            resp = _client.get(base_url, params=params)
        except httpx.HTTPError as exc:
            raise MoodleError(
                "network_error",
                f"Сетевая ошибка при скачивании файла: {type(exc).__name__}",
            ) from exc
        content_type = resp.headers.get("content-type", "").lower()
        if "application/json" in content_type:
            try:
                payload = resp.json()
            except Exception:
                payload = None
            if isinstance(payload, dict) and payload.get("errorcode"):
                code = str(payload.get("errorcode"))
                message = str(payload.get("message") or payload.get("error") or "")
                if code == "invalidtoken" and attempt == 1:
                    _invalidate_token(token)
                    token = _get_token()
                    continue
                raise MoodleError(code, message or f"Ошибка скачивания файла ({code}).")
        if resp.status_code in (401, 403) and attempt == 1:
            _invalidate_token(token)
            token = _get_token()
            continue
        if resp.status_code != 200:
            raise MoodleError("download_failed", f"Не удалось скачать файл: HTTP {resp.status_code}.")
        head = resp.content[:512].lstrip().lower()
        if "text/html" in content_type and (head.startswith(b"<!doctype html") or head.startswith(b"<html")):
            raise MoodleError(
                "download_failed",
                "Сайт вернул HTML-страницу вместо файла (возможно, нет доступа или истекла авторизация).",
            )
        return resp.content
    raise MoodleError("download_failed", "Не удалось скачать файл после повторной авторизации.")


def _upload_draft_file(
    token: str,
    itemid: int,
    filename: str,
    content: bytes,
    mimetype: str = "application/octet-stream",
) -> dict[str, Any]:
    try:
        resp = _client.post(
            f"{SITE_URL}/webservice/upload.php",
            data={"token": token, "itemid": str(itemid), "filepath": "/"},
            files={"file_1": (filename, content, mimetype)},
            timeout=120.0,
        )
    except httpx.HTTPError as exc:
        raise MoodleError(
            "network_error",
            f"Ошибка загрузки файла в Moodle: {type(exc).__name__}",
        ) from exc
    if resp.status_code != 200:
        raise MoodleError(
            "upload_failed",
            f"Не удалось загрузить {filename}: HTTP {resp.status_code}.",
        )
    try:
        payload = resp.json()
    except Exception as exc:
        raise MoodleError(
            "upload_failed",
            f"upload.php вернул не JSON (HTTP {resp.status_code}).",
        ) from exc
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        raise MoodleError("upload_failed", f"Неожиданный ответ upload.php для {filename}.")
    record = payload[0]
    if record.get("error"):
        raise MoodleError("upload_failed", f"{filename}: {record.get('error')}")
    if int(record.get("itemid") or 0) != int(itemid):
        raise MoodleError("upload_failed", f"{filename}: Moodle вернул другой itemid черновика.")
    return record


def _delete_draft_files(draft_id: int, filenames: list[str]) -> None:
    if not draft_id or not filenames:
        return
    try:
        _call_api(
            "core_files_delete_draft_files",
            {
                "draftitemid": draft_id,
                "files": [{"filepath": "/", "filename": name} for name in filenames],
            },
        )
    except MoodleError:
        pass


def _get_draft_itemid() -> int:
    data = _call_api("core_files_get_unused_draft_itemid", {})
    if not isinstance(data, dict) or not data.get("itemid"):
        raise MoodleError("draft_error", "Не удалось получить черновик для загрузки файла.")
    return int(data["itemid"])


def _save_submission_files(assignment_id: int, files: list[dict[str, Any]]) -> list[Any]:
    token = _get_token()
    draft_id = _get_draft_itemid()
    uploaded: list[str] = []
    try:
        for file_info in files:
            filename = str(file_info["filename"])
            mimetype = str(
                file_info.get("mimetype")
                or mimetypes.guess_type(filename)[0]
                or "application/octet-stream"
            )
            record = _upload_draft_file(
                token,
                draft_id,
                filename,
                file_info["content"],
                mimetype,
            )
            uploaded.append(str(record.get("filename") or filename))
        result = _call_api(
            "mod_assign_save_submission",
            {
                "assignmentid": assignment_id,
                "plugindata": {"files_filemanager": draft_id},
            },
        )
    except Exception:
        _delete_draft_files(draft_id, uploaded)
        raise
    warnings: list[Any] = []
    if isinstance(result, list):
        warnings = result
    elif isinstance(result, dict):
        warnings = result.get("warnings") or []
    if warnings:
        _delete_draft_files(draft_id, uploaded)
        messages: list[str] = []
        for warning in warnings:
            if isinstance(warning, dict):
                messages.append(str(warning.get("message") or warning.get("warningcode") or warning))
            else:
                messages.append(str(warning))
        raise MoodleError(
            "save_failed",
            "Moodle вернул предупреждения при сохранении ответа: " + "; ".join(messages),
        )
    return warnings


def _get_assignment_submission_state(cmid: int) -> dict[str, Any]:
    with _cache_lock:
        cache = _ensure_cache()
    course_obj, section, section_name, item = _locate_item(cache, _to_int(cmid), "", "")
    if item.get("modname") != "assign":
        raise MoodleError(
            "not_an_assignment",
            f"Элемент cmid={cmid} имеет тип '{item.get('modname')}', а не assign.",
        )
    assignment_id = _to_int(item.get("instance"))
    if not assignment_id:
        raise MoodleError("assignment_error", "Не удалось определить id задания.")
    uid = _user_id()
    status_data = _call_api(
        "mod_assign_get_submission_status",
        {"assignid": assignment_id, "userid": uid},
    )
    last = status_data.get("lastattempt") if isinstance(status_data, dict) else None
    last = last if isinstance(last, dict) else {}
    submission = last.get("submission") or last.get("teamsubmission") or {}
    submission = submission if isinstance(submission, dict) else {}
    files: list[dict[str, Any]] = []
    for plugin in submission.get("plugins") or []:
        if not isinstance(plugin, dict):
            continue
        for area in plugin.get("fileareas") or []:
            if isinstance(area, dict):
                for file_info in _parse_file_entries(area.get("files"), with_modified=True):
                    if file_info.get("url"):
                        files.append(file_info)
    return {
        "course": course_obj,
        "section": {"number": section.get("section"), "name": section_name},
        "item": item,
        "assignment_id": assignment_id,
        "userid": uid,
        "submission_id": _to_int(submission.get("id")) or None,
        "status": str(submission.get("status") or "new"),
        "canedit": last.get("canedit"),
        "locked": bool(last.get("locked")),
        "graded": bool(last.get("graded")) if last.get("graded") is not None else False,
        "files": files,
    }


def _find_record(data: Any, key: str, instance: int, cmid: int) -> dict[str, Any] | None:
    items: list[dict[str, Any]] = []
    if isinstance(data, dict):
        if key and isinstance(data.get(key), list):
            items = [x for x in data[key] if isinstance(x, dict)]
        elif isinstance(data.get("courses"), list):
            for course_block in data["courses"]:
                if not isinstance(course_block, dict):
                    continue
                for value in course_block.values():
                    if isinstance(value, list):
                        items.extend([x for x in value if isinstance(x, dict)])
        else:
            for value in data.values():
                if isinstance(value, list):
                    items.extend([x for x in value if isinstance(x, dict) and ("coursemodule" in x or "name" in x)])
    elif isinstance(data, list):
        items = [x for x in data if isinstance(x, dict)]
    for record in items:
        rec_cmid = _to_int(record.get("coursemodule") or record.get("cmid"))
        rec_id = _to_int(record.get("id"))
        if cmid and rec_cmid == cmid:
            return record
        if instance and rec_id == instance:
            return record
    if len(items) == 1:
        return items[0]
    return None


def _fetch_forum_discussions(forum_id: int, max_pages: int = 10) -> list[dict[str, Any]]:
    if not _has_function("mod_forum_get_forum_discussions"):
        raise MoodleError("invalidfunction", "Функция mod_forum_get_forum_discussions недоступна для вашего токена.")
    discussions: list[dict[str, Any]] = []
    seen: set[int] = set()
    for page in range(max(1, max_pages)):
        data = _call_api(
            "mod_forum_get_forum_discussions",
            {"forumid": forum_id, "perpage": 50, "page": page},
        )
        if isinstance(data, dict):
            raw = data.get("discussions") or []
        elif isinstance(data, list):
            raw = data
        else:
            raw = []
        if not raw:
            break
        new_count = 0
        for disc in raw:
            if not isinstance(disc, dict):
                continue
            key = _to_int(disc.get("discussion")) or _to_int(disc.get("id"))
            if key and key not in seen:
                seen.add(key)
                discussions.append(disc)
                new_count += 1
        if new_count == 0:
            break
    return discussions


def _parse_forum_discussion(disc: dict[str, Any], include_message: bool = True) -> dict[str, Any]:
    discussion_id = _to_int(disc.get("discussion")) or _to_int(disc.get("id"))
    first_post_id = _to_int(disc.get("id")) if _to_int(disc.get("discussion")) else None
    message = _clean_text(disc.get("message") or "")
    subject = str(disc.get("name") or disc.get("subject") or "").strip()
    parsed: dict[str, Any] = {
        "discussion_id": discussion_id,
        "first_post_id": first_post_id,
        "subject": subject,
        "author": str(disc.get("userfullname") or disc.get("authorfullname") or ""),
        "created": _fmt_ts(disc.get("created")),
        "modified": _fmt_ts(disc.get("timemodified")),
        "replies": _to_int(disc.get("numreplies")),
        "pinned": bool(disc.get("pinned")),
        "locked": bool(disc.get("locked")),
        "url": f"{SITE_URL}/mod/forum/discuss.php?d={discussion_id}",
    }
    if include_message:
        parsed["message"] = _short(message, 6000)
    else:
        parsed["preview"] = _short(message, 300)
        parsed["message_length"] = len(message)
    return parsed


def _parse_forum_post(post: dict[str, Any], discussion_id: int) -> dict[str, Any]:
    author = post.get("author")
    author_name = ""
    if isinstance(author, dict):
        author_name = str(author.get("fullname") or "").strip()
        if not author_name:
            parts = [author.get("firstname"), author.get("lastname")]
            author_name = " ".join(str(p) for p in parts if p).strip()
    if not author_name:
        author_name = str(post.get("authorfullname") or post.get("userfullname") or "")
    message = _clean_text(post.get("message") or post.get("html") or "")
    attachments: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for key in ("attachments", "messageinlinefiles"):
        value = post.get(key)
        if not isinstance(value, list):
            continue
        for file_info in value:
            if not isinstance(file_info, dict):
                continue
            name = str(file_info.get("filename") or file_info.get("name") or "")
            url = str(file_info.get("fileurl") or file_info.get("url") or "")
            if not name and not url:
                continue
            file_key = (name, url)
            if file_key in seen:
                continue
            seen.add(file_key)
            entry: dict[str, Any] = {"name": name}
            if file_info.get("filesize") is not None:
                entry["size"] = file_info.get("filesize")
            if file_info.get("mimetype"):
                entry["mimetype"] = file_info.get("mimetype")
            if url:
                entry["url"] = url
            attachments.append(entry)
    urls = post.get("urls") if isinstance(post.get("urls"), dict) else {}
    post_id = _to_int(post.get("id"))
    post_url = urls.get("view") or f"{SITE_URL}/mod/forum/discuss.php?d={discussion_id}#p{post_id}"
    parsed: dict[str, Any] = {
        "post_id": post_id,
        "parent_id": _to_int(post.get("parentid")) or None,
        "subject": str(post.get("subject") or post.get("replysubject") or "").strip(),
        "author": author_name,
        "created": _fmt_ts(post.get("timecreated")),
        "modified": _fmt_ts(post.get("timemodified")),
        "url": post_url,
        "message": _short(message, 6000),
    }
    if post.get("isdeleted"):
        parsed["deleted"] = True
    if attachments:
        parsed["attachments"] = attachments[:30]
    return parsed


def _resolve_forum_item(
    cache: dict[str, Any],
    cmid: int | None,
    course: str,
    forum: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if cmid:
        course_obj, _section, _section_name, item = _locate_item(cache, cmid, "", "")
        if item.get("modname") != "forum":
            raise MoodleError(
                "not_a_forum",
                f"Элемент cmid={cmid} имеет тип '{item.get('modname')}', а не forum.",
            )
        return course_obj, item
    if not course:
        raise MoodleError("invalid_argument", "Укажите cmid форума или пару course + forum.")
    course_obj = _resolve_course(course, cache)
    forum_items: list[tuple[str, str, dict[str, Any]]] = []
    for section, section_name, _section_visible, item in _iter_course_items(course_obj):
        if item.get("modname") == "forum":
            forum_items.append((section_name, str(section.get("section")), item))
    if not forum_items:
        raise MoodleError("forum_not_found", f"В курсе '{course_obj.get('fullname')}' нет форумов.")
    if not forum:
        if len(forum_items) == 1:
            return course_obj, forum_items[0][2]
        raise ResolveError(
            "В курсе несколько форумов. Укажите название форума параметром forum.",
            [
                {"cmid": it.get("cmid"), "name": it.get("name"), "section": sec_name}
                for sec_name, _num, it in forum_items[:10]
            ],
        )
    query_norm = _norm(forum)
    qtokens = query_norm.split()
    ranked: list[tuple[float, dict[str, Any], str]] = []
    for section_name, _num, item in forum_items:
        score = _score_item(qtokens, query_norm, course_obj, section_name, item)
        if _norm(item.get("name")) == query_norm:
            score += 100.0
        ranked.append((score, item, section_name))
    ranked.sort(key=lambda entry: -entry[0])
    if not ranked or ranked[0][0] <= 0:
        raise MoodleError(
            "forum_not_found",
            f"В курсе '{course_obj.get('fullname')}' не найден форум '{forum}'.",
        )
    if len(ranked) > 1 and ranked[1][0] >= ranked[0][0] * 0.9 and ranked[0][0] - ranked[1][0] < 3.0:
        raise ResolveError(
            f"Запрос '{forum}' подходит к нескольким форумам.",
            [
                {"cmid": it.get("cmid"), "name": it.get("name"), "section": sec_name}
                for _score, it, sec_name in ranked[:5]
            ],
        )
    return course_obj, ranked[0][1]


UPDATE_TYPE_LABELS: dict[str, str] = {
    "contentfiles": "файлы",
    "discussions": "обсуждения",
    "submissions": "ответы",
    "grades": "оценки",
    "gradeitems": "элементы оценивания",
    "configuration": "настройки",
}


def _round_num(value: Any, digits: int = 2) -> Any:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return value


def _course_cmid_map(course: dict[str, Any]) -> dict[int, tuple[str, dict[str, Any]]]:
    mapping: dict[int, tuple[str, dict[str, Any]]] = {}
    for section in course.get("sections") or []:
        section_name = str(section.get("name") or "")
        for item in section.get("items") or []:
            cmid = _to_int(item.get("cmid"))
            if cmid:
                mapping[cmid] = (section_name, item)
    return mapping


def _collect_pending_assignments(
    ahead_days: int = 14,
    course: str = "",
    include_no_due: bool = True,
) -> dict[str, Any]:
    uid = _user_id()
    with _cache_lock:
        cache = _ensure_cache()
    if course:
        selected = [_resolve_course(course, cache)]
    else:
        selected = [c for c in cache.get("courses") or [] if isinstance(c, dict)]
    course_ids = [_to_int(c.get("id")) for c in selected if _to_int(c.get("id"))]
    course_names = {
        _to_int(c.get("id")): str(c.get("fullname") or c.get("shortname") or "")
        for c in selected
    }
    if not course_ids:
        return {
            "ok": True,
            "userid": uid,
            "ahead_days": int(ahead_days),
            "count": 0,
            "counts": {"overdue": 0, "due_soon": 0, "later": 0, "no_due": 0},
            "assignments": [],
        }

    data = _call_api("mod_assign_get_assignments", {"courseids": course_ids})
    pairs: list[tuple[int, dict[str, Any]]] = []
    for course_block in data.get("courses") or []:
        if not isinstance(course_block, dict):
            continue
        cid = _to_int(course_block.get("id"))
        for assignment in course_block.get("assignments") or []:
            if isinstance(assignment, dict):
                pairs.append((cid, assignment))

    def check(pair: tuple[int, dict[str, Any]]):
        cid, assignment = pair
        assign_id = _to_int(assignment.get("id"))
        try:
            status_data = _call_api(
                "mod_assign_get_submission_status",
                {"assignid": assign_id, "userid": uid},
            )
            last = status_data.get("lastattempt") if isinstance(status_data, dict) else None
            last = last if isinstance(last, dict) else {}
            submission = last.get("submission") or last.get("teamsubmission") or {}
            submission = submission if isinstance(submission, dict) else {}
            status = str(submission.get("status") or "new")
            graded_value = last.get("graded")
            if graded_value is not None:
                graded = bool(graded_value)
            else:
                graded = str(last.get("gradingstatus") or "").lower().startswith("graded")
            grade_info = last.get("grade")
            grade_text = _grade_str(grade_info.get("grade")) if isinstance(grade_info, dict) else ""
            if grade_text == "-":
                grade_text = ""
            warning = None
        except MoodleError as exc:
            cid, assignment = pair
            status, graded, grade_text, warning = "unknown", False, "", exc.code
        return cid, assignment, status, graded, grade_text, warning

    now = int(time.time())
    horizon = now + max(0, int(ahead_days or 0)) * 86400
    items: list[dict[str, Any]] = []
    if pairs:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(check, pair) for pair in pairs]
            for future in as_completed(futures):
                cid, assignment, status, graded, grade_text, warning = future.result()
                if status == "submitted":
                    continue
                due = _to_int(assignment.get("duedate"))
                cutoff = _to_int(assignment.get("cutoffdate"))
                if due <= 0:
                    if not include_no_due:
                        continue
                    bucket = "no_due"
                    days_left = None
                elif due < now:
                    bucket = "overdue"
                    days_left = int((due - now) // 86400)
                    if days_left == 0:
                        days_left = -1
                elif due <= horizon:
                    bucket = "due_soon"
                    days_left = max(0, int((due - now) // 86400))
                else:
                    bucket = "later"
                    days_left = int((due - now) // 86400)
                cmid = _to_int(assignment.get("cmid"))
                entry: dict[str, Any] = {
                    "course_id": cid,
                    "course": course_names.get(cid, f"Курс {cid}"),
                    "assign_id": _to_int(assignment.get("id")),
                    "cmid": cmid,
                    "name": assignment.get("name"),
                    "url": f"{SITE_URL}/mod/assign/view.php?id={cmid}" if cmid else None,
                    "status": status,
                    "graded": graded,
                    "bucket": bucket,
                    "due": due or None,
                    "due_text": _fmt_ts(due),
                    "opens_at": _fmt_ts(assignment.get("allowsubmissionsfromdate")),
                    "cutoff_at": _fmt_ts(cutoff),
                    "days_left": days_left,
                }
                if grade_text:
                    entry["grade"] = grade_text
                if warning:
                    entry["warning"] = f"Статус недоступен: {warning}"
                items.append(entry)

    bucket_order = {"overdue": 0, "due_soon": 1, "later": 2, "no_due": 3}
    items.sort(
        key=lambda item: (
            bucket_order.get(item.get("bucket"), 9),
            item.get("due") or 10**18,
            str(item.get("course") or "").lower(),
            str(item.get("name") or "").lower(),
        )
    )
    counts = {
        key: sum(1 for item in items if item.get("bucket") == key)
        for key in ("overdue", "due_soon", "later", "no_due")
    }
    return {
        "ok": True,
        "userid": uid,
        "ahead_days": int(ahead_days or 0),
        "course": _course_brief(selected[0]) if course else None,
        "count": len(items),
        "counts": counts,
        "assignments": items,
    }


def _collect_quiz_status(course: str = "", only_pending: bool = False) -> dict[str, Any]:
    uid = _user_id()
    with _cache_lock:
        cache = _ensure_cache()
    if course:
        selected = [_resolve_course(course, cache)]
    else:
        selected = [c for c in cache.get("courses") or [] if isinstance(c, dict)]
    course_ids = [_to_int(c.get("id")) for c in selected if _to_int(c.get("id"))]
    course_names = {
        _to_int(c.get("id")): str(c.get("fullname") or c.get("shortname") or "")
        for c in selected
    }
    if not course_ids:
        return {"ok": True, "count": 0, "quizzes": []}

    quizzes_data = _call_api("mod_quiz_get_quizzes_by_courses", {"courseids": course_ids})
    quizzes = [q for q in quizzes_data.get("quizzes") or [] if isinstance(q, dict)]
    best_grade_available = _has_function("mod_quiz_get_user_best_grade")

    def check(quiz: dict[str, Any]):
        quiz_id = _to_int(quiz.get("id"))
        attempts: list[dict[str, Any]] = []
        best_grade = None
        warning = None
        try:
            attempts_data = _call_api(
                "mod_quiz_get_user_attempts",
                {"quizid": quiz_id, "userid": uid, "status": "all"},
            )
            raw_attempts = attempts_data.get("attempts") if isinstance(attempts_data, dict) else []
            if isinstance(raw_attempts, list):
                attempts = [a for a in raw_attempts if isinstance(a, dict)]
        except MoodleError as exc:
            warning = f"попытки недоступны: {exc.code}"
        if best_grade_available:
            try:
                grade_data = _call_api(
                    "mod_quiz_get_user_best_grade",
                    {"quizid": quiz_id, "userid": uid},
                )
                if isinstance(grade_data, dict) and grade_data.get("hasgrade") and grade_data.get("grade") is not None:
                    best_grade = _round_num(grade_data.get("grade"), 2)
            except MoodleError as exc:
                if warning is None:
                    warning = f"лучшая оценка недоступна: {exc.code}"
        return quiz, attempts, best_grade, warning

    now = int(time.time())
    rows: list[dict[str, Any]] = []
    if quizzes:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(check, quiz) for quiz in quizzes]
            for future in as_completed(futures):
                quiz, attempts, best_grade, warning = future.result()
                finished = [a for a in attempts if a.get("state") == "finished"]
                running = [a for a in attempts if a.get("state") in ("inprogress", "overdue")]
                if finished:
                    state = "submitted"
                elif running:
                    state = "in_progress"
                elif attempts:
                    state = "attempt_abandoned"
                else:
                    state = "not_attempted"
                if only_pending and state == "submitted":
                    continue
                timeopen = _to_int(quiz.get("timeopen"))
                timeclose = _to_int(quiz.get("timeclose"))
                time_limit = _to_int(quiz.get("timelimit"))
                finish_ts = max([_to_int(a.get("timefinish")) for a in finished] or [0])
                cmid = _to_int(quiz.get("coursemodule"))
                row: dict[str, Any] = {
                    "course_id": _to_int(quiz.get("course")),
                    "course": course_names.get(_to_int(quiz.get("course")), ""),
                    "quiz_id": _to_int(quiz.get("id")),
                    "cmid": cmid,
                    "name": quiz.get("name"),
                    "state": state,
                    "attempts": len(attempts),
                    "attempts_allowed": quiz.get("attempts"),
                    "best_grade": best_grade,
                    "max_grade": quiz.get("grade"),
                    "opens_at": _fmt_ts(timeopen),
                    "closes_at": _fmt_ts(timeclose),
                    "time_limit_min": round(time_limit / 60) if time_limit > 0 else None,
                    "finished_at": _fmt_ts(finish_ts) if finish_ts else None,
                    "expired": bool(timeclose and timeclose < now and state != "submitted"),
                    "url": f"{SITE_URL}/mod/quiz/view.php?id={cmid}" if cmid else None,
                }
                if warning:
                    row["warning"] = warning
                rows.append(row)
    rows.sort(key=lambda row: (str(row.get("course") or "").lower(), str(row.get("name") or "").lower()))
    return {
        "ok": True,
        "course": _course_brief(selected[0]) if course else None,
        "only_pending": bool(only_pending),
        "count": len(rows),
        "quizzes": rows,
    }


def _env_nonneg_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
        return max(0, value)
    except ValueError:
        return default


def _quiz_pacing_config() -> dict[str, int]:
    return {
        "min_attempt": _env_nonneg_int("SFU_MOODLE_QUIZ_MIN_ATTEMPT_SECONDS", 180),
        "per_question": _env_nonneg_int("SFU_MOODLE_QUIZ_SECONDS_PER_QUESTION", 45),
        "jitter": _env_nonneg_int("SFU_MOODLE_QUIZ_JITTER_SECONDS", 60),
        "cooldown": _env_nonneg_int("SFU_MOODLE_QUIZ_COOLDOWN_SECONDS", 600),
        "max_per_day": _env_nonneg_int("SFU_MOODLE_QUIZ_MAX_ATTEMPTS_PER_DAY", 2),
    }


def _local_day_start_ts() -> int:
    try:
        now = datetime.now(tz=ZoneInfo(KRASNOYARSK_TZ))
    except Exception:
        now = datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


def _quiz_min_attempt_seconds(attempt_id: int, questions_count: int, cfg: dict[str, int]) -> int:
    base = max(int(cfg["min_attempt"]), max(0, questions_count) * int(cfg["per_question"]))
    jitter = int(cfg["jitter"])
    if jitter > 0 and attempt_id:
        base += abs(int(attempt_id)) % (jitter + 1)
    return base


def _tag_attributes(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    pattern = r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)')"""
    for match in re.finditer(pattern, tag):
        key = match.group(1).lower()
        value = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[key] = value
    return attrs


def _parse_question_fields(html: str) -> list[dict[str, Any]]:
    labels: dict[str, str] = {}
    for match in re.finditer(
        r'<label[^>]*for="([^"]+)"[^>]*>(.*?)</label>',
        html,
        re.I | re.S,
    ):
        label_text = _clean_text(match.group(2))
        if label_text:
            labels[match.group(1)] = _short(label_text, 300)
    fields: dict[str, dict[str, Any]] = {}
    for match in re.finditer(r"<input[^>]*>", html, re.I):
        attrs = _tag_attributes(match.group(0))
        name = attrs.get("name")
        if not name:
            continue
        if name.endswith("_:flagged") or name.endswith("_:sequencecheck"):
            continue
        input_type = (attrs.get("type") or "text").lower()
        if input_type in ("hidden", "submit", "button", "reset", "file", "image"):
            continue
        if input_type in ("radio", "checkbox"):
            field = fields.get(name)
            if field is None:
                field = {"name": name, "type": input_type, "options": []}
                fields[name] = field
            value = attrs.get("value", "")
            if not any(option.get("value") == value for option in field["options"]):
                option: dict[str, str] = {"value": value}
                label = labels.get(attrs.get("id", ""))
                if label:
                    option["label"] = label
                field["options"].append(option)
        else:
            field = {"name": name, "type": "text"}
            if attrs.get("size"):
                field["size"] = attrs["size"]
            fields.setdefault(name, field)
    for match in re.finditer(r"<textarea[^>]*>", html, re.I):
        attrs = _tag_attributes(match.group(0))
        name = attrs.get("name")
        if name:
            fields.setdefault(name, {"name": name, "type": "textarea"})
    for match in re.finditer(
        r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>',
        html,
        re.I | re.S,
    ):
        name = match.group(1)
        options: list[dict[str, str]] = []
        for opt_match in re.finditer(
            r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>',
            match.group(2),
            re.I | re.S,
        ):
            options.append(
                {
                    "value": opt_match.group(1),
                    "label": _short(_clean_text(opt_match.group(2)), 300),
                }
            )
        fields.setdefault(name, {"name": name, "type": "select", "options": options})
    return list(fields.values())


def _fetch_quiz_attempt_pages(attemptid: int) -> dict[str, Any]:
    page = 0
    attempt: dict[str, Any] | None = None
    raw_questions: list[dict[str, Any]] = []
    hidden: dict[str, str] = {}
    seen_questions: set[tuple[int, str]] = set()
    for _ in range(50):
        data = _call_api(
            "mod_quiz_get_attempt_data",
            {"attemptid": int(attemptid), "page": page},
        )
        if not isinstance(data, dict):
            break
        if isinstance(data.get("attempt"), dict):
            attempt = data["attempt"]
        for question in data.get("questions") or []:
            if not isinstance(question, dict):
                continue
            key = (_to_int(question.get("slot")), str(question.get("page")))
            if key not in seen_questions:
                seen_questions.add(key)
                raw_questions.append(question)
            html = str(question.get("html") or "")
            for input_match in re.finditer(r"<input[^>]*>", html, re.I):
                attrs = _tag_attributes(input_match.group(0))
                if (attrs.get("type") or "").lower() == "hidden" and attrs.get("name"):
                    hidden[attrs["name"]] = attrs.get("value", "")
        nextpage_raw = data.get("nextpage")
        try:
            nextpage = int(nextpage_raw)
        except (TypeError, ValueError):
            nextpage = -1
        if nextpage < 0:
            break
        page = nextpage
    return {
        "attempt": attempt or {},
        "questions": raw_questions,
        "hidden_fields": [{"name": name, "value": value} for name, value in hidden.items()],
    }


def _quiz_question_count(raw_questions: list[dict[str, Any]]) -> int:
    slots = {
        _to_int(question.get("slot"))
        for question in raw_questions
        if str(question.get("type") or "") != "description"
    }
    return len(slots)


def _quiz_questions_view(raw_questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for question in raw_questions:
        html = str(question.get("html") or "")
        question_type = str(question.get("type") or "")
        entry: dict[str, Any] = {
            "slot": _to_int(question.get("slot")),
            "type": question_type,
            "page": _to_int(question.get("page")),
            "maxmark": question.get("maxmark"),
            "number": question.get("number"),
        }
        if question_type == "description":
            entry["text"] = _short(_clean_text(html), 1500)
        else:
            entry["text"] = _short(_clean_text(html), 6000)
            entry["fields"] = _parse_question_fields(html)
        result.append(entry)
    return result


def _attempt_info_payload(
    attemptid: int,
    attempt: dict[str, Any],
    raw_questions: list[dict[str, Any]],
    cfg: dict[str, int] | None = None,
) -> dict[str, Any]:
    cfg = cfg or _quiz_pacing_config()
    timestart = _to_int(attempt.get("timestart"))
    now = int(time.time())
    elapsed = max(0, now - timestart) if timestart else 0
    questions_count = _quiz_question_count(raw_questions)
    min_seconds = _quiz_min_attempt_seconds(int(attemptid), questions_count, cfg)
    remaining = max(0, min_seconds - elapsed)
    state = str(attempt.get("state") or "")
    return {
        "attempt_id": int(attemptid),
        "quiz_id": _to_int(attempt.get("quiz")),
        "attempt_number": _to_int(attempt.get("attempt")),
        "state": state,
        "started_at": _fmt_ts(timestart),
        "elapsed_seconds": elapsed,
        "questions_count": questions_count,
        "min_attempt_seconds": min_seconds,
        "remaining_seconds_before_finish": remaining,
        "earliest_finish_at": _fmt_ts(now + remaining) if remaining else _fmt_ts(now),
        "can_finish_now": remaining == 0 and state in ("inprogress", "overdue"),
    }


def _normalize_quiz_answers(answers: Any, raw_questions: list[dict[str, Any]]) -> list[dict[str, str]]:
    allowed: set[str] = set()
    for question in raw_questions:
        for field in _parse_question_fields(str(question.get("html") or "")):
            allowed.add(str(field["name"]))
    if answers is None:
        answers = {}
    if isinstance(answers, str):
        try:
            answers = json.loads(answers)
        except Exception as exc:
            raise MoodleError(
                "invalid_argument",
                "answers должен быть JSON-объектом вида {\"имя_поля\": \"значение\"}.",
            ) from exc
    if isinstance(answers, list):
        converted: dict[str, Any] = {}
        for item in answers:
            if not isinstance(item, dict) or item.get("name") is None:
                raise MoodleError("invalid_argument", "Элемент answers должен содержать name и value.")
            converted[str(item["name"])] = item.get("value", "")
        answers = converted
    if not isinstance(answers, dict):
        raise MoodleError("invalid_argument", "answers должен быть объектом {имя_поля: значение}.")
    result: list[dict[str, str]] = []
    for name, value in answers.items():
        name = str(name)
        if name not in allowed:
            raise MoodleError(
                "invalid_answer_field",
                f"Поле '{name}' не найдено в этой попытке. Доступные поля: {', '.join(sorted(allowed))}",
            )
        if isinstance(value, bool):
            text_value = "1" if value else "0"
        elif value is None:
            text_value = ""
        else:
            text_value = str(value)
        result.append({"name": name, "value": text_value})
    return result


def _pacing_error(code: str, message: str, extra: dict[str, Any]) -> MoodleError:
    return MoodleError(code, message, extra)


def _collect_recent_updates(days: int = 7, course: str = "", limit: int = 50) -> dict[str, Any]:
    with _cache_lock:
        cache = _ensure_cache()
    if course:
        selected = [_resolve_course(course, cache)]
    else:
        selected = [c for c in cache.get("courses") or [] if isinstance(c, dict)]
    days = max(1, int(days or 7))
    since = int(time.time()) - days * 86400
    rows: list[dict[str, Any]] = []
    warnings_count = 0
    for course_obj in selected:
        course_id = _to_int(course_obj.get("id"))
        if not course_id:
            continue
        cmid_map = _course_cmid_map(course_obj)
        try:
            data = _call_api(
                "core_course_get_updates_since",
                {"courseid": course_id, "since": since},
            )
        except MoodleError as exc:
            rows.append(
                {
                    "course_id": course_id,
                    "course": course_obj.get("fullname"),
                    "error": exc.code,
                    "message": exc.message[:200],
                }
            )
            continue
        if isinstance(data, dict):
            instances = data.get("instances") or []
            warnings_count += len(data.get("warnings") or [])
        elif isinstance(data, list):
            instances = data
        else:
            instances = []
        for instance in instances:
            if not isinstance(instance, dict):
                continue
            cmid = _to_int(instance.get("id"))
            updates = [u for u in instance.get("updates") or [] if isinstance(u, dict)]
            if not updates:
                continue
            section_name, item = cmid_map.get(cmid, (None, None))
            changes: list[str] = []
            times: list[int] = []
            for update in updates:
                name = str(update.get("name") or "")
                if name and name not in changes:
                    changes.append(name)
                if update.get("timeupdated"):
                    times.append(_to_int(update.get("timeupdated")))
            timestamp = max(times) if times else 0
            row: dict[str, Any] = {
                "course_id": course_id,
                "course": course_obj.get("fullname") or course_obj.get("shortname") or "",
                "section": section_name,
                "cmid": cmid,
                "item": item.get("name") if item else f"Элемент cmid={cmid}",
                "modname": item.get("modname") if item else None,
                "url": item.get("url") if item else None,
                "changes": changes,
                "changes_ru": [UPDATE_TYPE_LABELS.get(change, change) for change in changes],
                "changed_at": _fmt_ts(timestamp) if timestamp else None,
                "_ts": timestamp,
            }
            rows.append(row)
    rows.sort(
        key=lambda row: (
            -(row.get("_ts") or 0),
            0 if not row.get("error") else 1,
            str(row.get("course") or "").lower(),
            str(row.get("item") or "").lower(),
        )
    )
    for row in rows:
        row.pop("_ts", None)
    limit = max(1, min(int(limit or 50), 200))
    return {
        "ok": True,
        "days": days,
        "since": _fmt_ts(since),
        "course": _course_brief(selected[0]) if course else None,
        "count": min(len(rows), limit),
        "total": len(rows),
        "warnings_count": warnings_count,
        "updates": rows[:limit],
    }


def _resolve_sections(contents: list[dict[str, Any]], section_ref: str = "") -> list[dict[str, Any]]:
    if not section_ref or not str(section_ref).strip():
        return contents
    ref = str(section_ref).strip()
    if ref.isdigit():
        for section in contents:
            if _to_int(section.get("section")) == int(ref):
                return [section]
    ref_norm = _norm(ref)
    exact = [
        section
        for section in contents
        if _norm(section.get("name") or "") == ref_norm
        or _norm(f"Раздел {_to_int(section.get('section'))}") == ref_norm
    ]
    if len(exact) == 1:
        return exact
    qtokens = ref_norm.split()
    scored: list[tuple[float, dict[str, Any]]] = []
    for section in contents:
        name = str(section.get("name") or "")
        name_tokens = _tokens(name)
        matched = sum(1 for qt in qtokens if any(_token_match(qt, tt) for tt in name_tokens))
        if matched == 0:
            continue
        score = (matched / max(1, len(qtokens))) * 100.0
        if ref_norm in _norm(name):
            score += 60.0
        scored.append((score, section))
    scored.sort(key=lambda pair: -pair[0])
    if not scored:
        available = ", ".join(
            f"{_to_int(s.get('section'))}: {s.get('name')}" for s in contents[:30]
        )
        raise MoodleError(
            "section_not_found",
            f"Раздел '{ref}' не найден. Доступные разделы: {available}",
        )
    best_score, best = scored[0]
    close = [section for score, section in scored if score >= best_score - 8.0][:5]
    if len(close) > 1:
        raise ResolveError(
            f"Запрос раздела '{ref}' подходит к нескольким разделам. Уточните номер или название.",
            [
                {
                    "section": _to_int(s.get("section")),
                    "name": s.get("name"),
                }
                for s in close
            ],
        )
    return [best]


def _collect_section_files(
    course: str,
    section_ref: str = "",
    include_page_files: bool = False,
) -> dict[str, Any]:
    with _cache_lock:
        cache = _ensure_cache()
    course_obj = _resolve_course(course, cache)
    course_id = _to_int(course_obj.get("id"))
    contents_raw = _call_api("core_course_get_contents", {"courseid": course_id})
    contents = [s for s in contents_raw if isinstance(s, dict)] if isinstance(contents_raw, list) else []
    selected_sections = _resolve_sections(contents, section_ref)

    assign_files: dict[int, list[dict[str, Any]]] = {}
    if _has_function("mod_assign_get_assignments"):
        try:
            assignments_data = _call_api("mod_assign_get_assignments", {"courseids": [course_id]})
            for course_block in assignments_data.get("courses") or []:
                if not isinstance(course_block, dict):
                    continue
                for assignment in course_block.get("assignments") or []:
                    if not isinstance(assignment, dict):
                        continue
                    files: list[dict[str, Any]] = []
                    seen_files: set[tuple[str, str]] = set()
                    for key in ("introattachments", "introfiles"):
                        for file_info in _parse_file_entries(assignment.get(key), with_modified=True):
                            file_key = (str(file_info.get("name") or ""), str(file_info.get("url") or ""))
                            if file_key in seen_files:
                                continue
                            seen_files.add(file_key)
                            files.append(file_info)
                    assign_files[_to_int(assignment.get("id"))] = files
        except MoodleError:
            assign_files = {}

    result_sections: list[dict[str, Any]] = []
    total_files = 0
    total_bytes = 0
    for section in selected_sections:
        section_num = _to_int(section.get("section"))
        section_name = str(section.get("name") or f"Раздел {section_num}")
        files_out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def add_file(file_info: dict[str, Any], module: dict[str, Any]) -> None:
            name = str(file_info.get("filename") or file_info.get("name") or "")
            url = str(file_info.get("fileurl") or file_info.get("url") or "")
            if not url and not name:
                return
            file_key = (name, url)
            if file_key in seen:
                return
            seen.add(file_key)
            entry: dict[str, Any] = {
                "filename": name or "unnamed.bin",
                "module": str(module.get("name") or ""),
                "modname": str(module.get("modname") or ""),
                "cmid": _to_int(module.get("id")),
                "url": url,
            }
            size_value = file_info.get("filesize")
            if size_value is None:
                size_value = file_info.get("size")
            if size_value is not None:
                entry["filesize"] = size_value
            if file_info.get("mimetype"):
                entry["mimetype"] = file_info.get("mimetype")
            modified = file_info.get("timemodified") or file_info.get("modified_at")
            if isinstance(modified, (int, float)):
                entry["modified_at"] = _fmt_ts(modified)
            elif modified:
                entry["modified_at"] = str(modified)
            files_out.append(entry)

        for module in section.get("modules") or []:
            if not isinstance(module, dict):
                continue
            modname = str(module.get("modname") or "")
            if modname == "assign":
                for file_info in assign_files.get(_to_int(module.get("instance")), []):
                    add_file(file_info, module)
            if modname == "page" and not include_page_files:
                continue
            for content_file in module.get("contents") or []:
                if not isinstance(content_file, dict):
                    continue
                if content_file.get("type") == "file" and content_file.get("fileurl"):
                    add_file(content_file, module)
        files_count = len(files_out)
        total_files += files_count
        section_bytes = sum(
            _to_int(f.get("filesize")) for f in files_out if _to_int(f.get("filesize")) > 0
        )
        total_bytes += section_bytes
        result_sections.append(
            {
                "section": section_num,
                "name": section_name,
                "files_count": files_count,
                "total_bytes": section_bytes,
                "files": files_out,
            }
        )
    return {
        "ok": True,
        "course": _course_brief(course_obj),
        "include_page_files": bool(include_page_files),
        "sections_count": len(result_sections),
        "files_count": total_files,
        "total_bytes": total_bytes,
        "sections": result_sections,
    }


def _unique_dest_path(folder: Path, filename: str, used: set[str]) -> Path:
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    candidate = filename
    counter = 2
    while candidate.lower() in used or (folder / candidate).exists():
        candidate = f"{stem} ({counter}){suffix}"
        counter += 1
    used.add(candidate.lower())
    return folder / candidate


def _module_details(course_id: int, item: dict[str, Any], uid: int) -> dict[str, Any]:
    modname = str(item.get("modname") or "")
    cmid = _to_int(item.get("cmid"))
    instance = _to_int(item.get("instance"))
    details: dict[str, Any] = {"type": modname}
    if item.get("description"):
        details["description"] = item.get("description")

    record: dict[str, Any] | None = None
    if modname == "assign":
        function, key = "mod_assign_get_assignments", ""
    elif modname in SIMPLE_MODULE_FUNCTIONS:
        function, key = SIMPLE_MODULE_FUNCTIONS[modname]
    else:
        details["note"] = "Для этого типа элемента доступны название, описание и прямая ссылка."
        return details

    if not _has_function(function):
        details["note"] = f"Функция {function} недоступна для вашего токена, возвращены базовые данные и ссылка."
        return details

    try:
        data = _call_api(function, {"courseids": [course_id]})
        record = _find_record(data, key, instance, cmid)
    except MoodleError as exc:
        details["note"] = f"Не удалось получить подробности через {function}: {exc.code} - {exc.message}"
        return details

    if record is None:
        details["note"] = "Элемент не найден в ответе API (возможно, он скрыт или недоступен)."
        return details

    intro = _clean_text(record.get("intro") or "")
    if intro and intro != details.get("description"):
        details["intro"] = intro

    files = _extract_files(record)
    if files:
        details["files"] = files[:60]

    if modname == "page":
        content = _clean_text(record.get("content") or "")
        if content:
            details["content"] = _short(content, MAX_TEXT_CONTENT)
            if len(content) > MAX_TEXT_CONTENT:
                details["content_truncated"] = True
    elif modname == "label":
        content = _clean_text(record.get("intro") or "")
        if content:
            details["content"] = _short(content, MAX_TEXT_CONTENT)
            details.pop("intro", None)
    elif modname == "url":
        details["externalurl"] = record.get("externalurl") or ""
        if record.get("display") is not None:
            details["display"] = record.get("display")
    elif modname == "resource":
        if not details.get("files"):
            details["note"] = "Файлы не перечислены в ответе API."
    elif modname == "folder":
        if not details.get("files"):
            details["note"] = "В папке нет файлов или они недоступны."
    elif modname == "book":
        chapters = record.get("chapters")
        if isinstance(chapters, list) and chapters:
            parsed_chapters = []
            for chapter in chapters[:40]:
                if not isinstance(chapter, dict):
                    continue
                parsed_chapters.append(
                    {
                        "title": _clean_text(chapter.get("title") or chapter.get("name") or ""),
                        "content": _short(_clean_text(chapter.get("content") or ""), 4000),
                    }
                )
            if parsed_chapters:
                details["chapters"] = parsed_chapters
        if not details.get("chapters"):
            details["note"] = "У книги доступны название, описание и ссылка; главы через API не отдаются."
    elif modname == "assign":
        deadlines = {
            "opens_at": _fmt_ts(record.get("allowsubmissionsfromdate")),
            "due_at": _fmt_ts(record.get("duedate")),
            "cutoff_at": _fmt_ts(record.get("cutoffdate")),
            "grading_due_at": _fmt_ts(record.get("gradingduedate")),
        }
        details["dates"] = {k: v for k, v in deadlines.items() if v}
        if record.get("grade") is not None:
            details["grade_max"] = record.get("grade")
        if _has_function("mod_assign_get_submission_status"):
            try:
                status_data = _call_api(
                    "mod_assign_get_submission_status",
                    {"assignid": instance, "userid": uid},
                )
                last = status_data.get("lastattempt") if isinstance(status_data, dict) else None
                if isinstance(last, dict):
                    submission = last.get("submission") or last.get("teamsubmission") or {}
                    submission_info: dict[str, Any] = {}
                    if isinstance(submission, dict):
                        if submission.get("status"):
                            submission_info["status"] = submission.get("status")
                        if submission.get("timecreated"):
                            submission_info["created_at"] = _fmt_ts(submission.get("timecreated"))
                        if submission.get("timemodified"):
                            submission_info["modified_at"] = _fmt_ts(submission.get("timemodified"))
                        if submission.get("attemptnumber") is not None:
                            submission_info["attemptnumber"] = submission.get("attemptnumber")
                        submission_files: list[dict[str, Any]] = []
                        submission_comments: list[dict[str, Any]] = []
                        has_comments_plugin = False
                        for plugin in submission.get("plugins") or []:
                            if not isinstance(plugin, dict):
                                continue
                            if plugin.get("type") == "comments":
                                has_comments_plugin = True
                            for area in plugin.get("fileareas") or []:
                                if isinstance(area, dict):
                                    submission_files.extend(
                                        _parse_file_entries(area.get("files"), with_modified=True)
                                    )
                            for field in plugin.get("editorfields") or []:
                                if isinstance(field, dict):
                                    text_value = _clean_text(field.get("text") or "")
                                    if text_value:
                                        submission_comments.append(
                                            {
                                                "name": str(
                                                    field.get("name")
                                                    or field.get("description")
                                                    or "comment"
                                                ),
                                                "text": text_value,
                                            }
                                        )
                        submission_id = _to_int(submission.get("id"))
                        if (
                            submission_id
                            and has_comments_plugin
                            and _has_function("core_comment_get_comments")
                        ):
                            try:
                                raw_comments = _fetch_comments(
                                    "module",
                                    _to_int(item.get("cmid")),
                                    "assignsubmission_comments",
                                    "submission_comments",
                                    submission_id,
                                )
                                for comment in raw_comments:
                                    text_value = _clean_text(
                                        comment.get("content") or comment.get("text") or ""
                                    )
                                    if not text_value:
                                        continue
                                    submission_comments.append(
                                        {
                                            "id": _to_int(comment.get("id")),
                                            "author": str(comment.get("fullname") or ""),
                                            "author_id": _to_int(comment.get("userid")) or None,
                                            "created": _fmt_ts(comment.get("timecreated")),
                                            "text": text_value,
                                        }
                                    )
                            except MoodleError as exc:
                                details["comments_note"] = (
                                    f"Комментарии к ответу недоступны: {exc.code}"
                                )
                        if submission_files:
                            submission_info["files"] = submission_files
                        if submission_comments:
                            submission_info["comments"] = submission_comments
                    grade_info = last.get("grade")
                    if isinstance(grade_info, dict):
                        grade_value = _grade_str(grade_info.get("grade"))
                        if grade_value not in ("", "-"):
                            submission_info["grade"] = grade_value
                        if grade_info.get("timemodified"):
                            submission_info["graded_at"] = _fmt_ts(grade_info.get("timemodified"))
                    if submission_info:
                        details["submission"] = submission_info
                    if last.get("graded") is not None:
                        details["graded"] = bool(last.get("graded"))
                    if last.get("gradingstatus"):
                        details["gradingstatus"] = last.get("gradingstatus")
                feedback = status_data.get("feedback") if isinstance(status_data, dict) else None
                if isinstance(feedback, dict):
                    feedback_info: dict[str, Any] = {}
                    display_grade = _clean_text(feedback.get("gradefordisplay") or "")
                    if display_grade:
                        feedback_info["grade_display"] = display_grade
                    feedback_grade = feedback.get("grade")
                    if isinstance(feedback_grade, dict):
                        grade_value = _grade_str(feedback_grade.get("grade"))
                        if grade_value not in ("", "-"):
                            feedback_info["grade"] = grade_value
                    if feedback.get("gradeddate"):
                        feedback_info["graded_at"] = _fmt_ts(feedback.get("gradeddate"))
                    feedback_comments: list[dict[str, Any]] = []
                    feedback_files: list[dict[str, Any]] = []
                    for plugin in feedback.get("plugins") or []:
                        if not isinstance(plugin, dict):
                            continue
                        for area in plugin.get("fileareas") or []:
                            if isinstance(area, dict):
                                feedback_files.extend(
                                    _parse_file_entries(area.get("files"), with_modified=True)
                                )
                        for field in plugin.get("editorfields") or []:
                            if isinstance(field, dict):
                                text_value = _clean_text(field.get("text") or "")
                                if text_value:
                                    feedback_comments.append(
                                        {
                                            "name": str(
                                                field.get("name")
                                                or field.get("description")
                                                or "comment"
                                            ),
                                            "text": text_value,
                                        }
                                    )
                    if feedback_comments:
                        feedback_info["comments"] = feedback_comments
                    if feedback_files:
                        feedback_info["files"] = feedback_files
                    if feedback_info:
                        details["feedback"] = feedback_info
            except MoodleError as exc:
                details["submission_note"] = f"Статус сдачи недоступен: {exc.code}"
    elif modname == "quiz":
        details["timing"] = {
            k: v
            for k, v in {
                "opens_at": _fmt_ts(record.get("timeopen")),
                "closes_at": _fmt_ts(record.get("timeclose")),
            }.items()
            if v
        }
        time_limit = _to_int(record.get("timelimit"))
        if time_limit > 0:
            details["time_limit_minutes"] = round(time_limit / 60)
        if record.get("attempts") is not None:
            details["attempts_allowed"] = record.get("attempts")
        if record.get("grade") is not None:
            details["grade_max"] = record.get("grade")
        if _has_function("mod_quiz_get_user_attempts"):
            try:
                attempts_data = _call_api(
                    "mod_quiz_get_user_attempts",
                    {"quizid": instance, "userid": uid, "status": "all"},
                )
                raw_attempts = attempts_data.get("attempts") if isinstance(attempts_data, dict) else attempts_data
                if isinstance(raw_attempts, list):
                    parsed_attempts = []
                    for attempt in raw_attempts[:10]:
                        if not isinstance(attempt, dict):
                            continue
                        parsed_attempts.append(
                            {
                                "attempt": attempt.get("attempt"),
                                "state": attempt.get("state"),
                                "started_at": _fmt_ts(attempt.get("timestart")),
                                "finished_at": _fmt_ts(attempt.get("timefinish")),
                                "sumgrades": attempt.get("sumgrades"),
                            }
                        )
                    if parsed_attempts:
                        details["user_attempts"] = parsed_attempts
            except MoodleError as exc:
                details["attempts_note"] = f"Попытки недоступны: {exc.code}"
    elif modname == "forum":
        if record.get("type"):
            details["forum_type"] = record.get("type")
        if _has_function("mod_forum_get_forum_discussions"):
            try:
                raw_discussions = _fetch_forum_discussions(instance, max_pages=5)
                raw_discussions.sort(
                    key=lambda d: (bool(d.get("pinned")), _to_int(d.get("timemodified"))),
                    reverse=True,
                )
                details["discussions_count"] = len(raw_discussions)
                details["recent_discussions"] = [
                    _parse_forum_discussion(disc, include_message=False)
                    for disc in raw_discussions[:12]
                ]
                details["discussions_hint"] = (
                    "Полный текст темы и ответы: get_forum_discussion(discussion_id=...). "
                    "Поиск по темам и сообщениям: get_forum_discussions(cmid=..., query=...)."
                )
            except MoodleError as exc:
                details["discussions_note"] = f"Не удалось получить обсуждения: {exc.code} - {exc.message}"
        else:
            details["discussions_note"] = "Функция mod_forum_get_forum_discussions недоступна для вашего токена."

    return details


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

mcp = MCPServer(
    "sfu-moodle",
    instructions=(
        "MCP-сервер для сайта еКурсы СФУ (e.sfu-kras.ru, Moodle). "
        "Для обзора учёбы используй get_study_digest, для долгов get_pending_assignments, "
        "для тестов get_quiz_status, для изменений get_recent_updates. "
        "Чтобы найти и открыть курс/элемент: search_index -> get_course -> get_item. "
        "Не анализируй HTML-страницы сайта вручную и не проси у пользователя пароль или токен. "
        "Инструменты чтения и скачивания не изменяют данные Moodle; "
        "add_submission_file, remove_submission_file, start_quiz_attempt, save_quiz_answers и finish_quiz_attempt изменяют данные Moodle и вызываются только по явной просьбе пользователя. "
        "Для тестов сервер принудительно выдерживает паузы: не обходи их через shell/curl и не пытайся завершить попытку раньше earliest_finish_at. "
        "Уведомления и личные сообщения читаются только на чтение через get_notifications, list_conversations, get_conversation_messages."
    ),
    log_level="WARNING",
)


@mcp.tool()
def whoami() -> str:
    """Проверить подключение к e.sfu-kras.ru и состояние локального индекса курсов.

    Возвращает имя пользователя, site info и сводку по индексу. Секреты не возвращает.
    """
    try:
        _require_env()
        info = _get_site_info()
        with _cache_lock:
            cache = _load_valid_cache()
        result: dict[str, Any] = {
            "ok": True,
            "site": info.get("sitename"),
            "site_url": info.get("siteurl") or SITE_URL,
            "username": info.get("username"),
            "fullname": info.get("fullname"),
            "userid": info.get("userid"),
            "moodle_release": info.get("release"),
            "moodle_version": info.get("version"),
            "service": SERVICE,
            "functions_count": len(info.get("functions") or []),
            "index": _index_summary(cache) if cache else {"exists": False},
        }
        return _json_out(result)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def list_courses(query: str = "") -> str:
    """Получить список курсов пользователя (свежий запрос к Moodle).

    query - необязательный фильтр по названию, shortname или id курса.
    """
    try:
        uid = _user_id()
        courses = _call_api("core_enrol_get_users_courses", {"userid": uid})
        if not isinstance(courses, list):
            courses = []
        result: list[dict[str, Any]] = []
        for course in courses:
            if not isinstance(course, dict):
                continue
            title = str(course.get("fullname") or course.get("displayname") or "")
            shortname = str(course.get("shortname") or "")
            if query and not _text_matches(query, f"{title} {shortname} {course.get('id')}"):
                continue
            result.append(
                {
                    "id": course.get("id"),
                    "shortname": shortname,
                    "fullname": title,
                    "category": course.get("categoryname") or course.get("category") or "",
                    "visible": course.get("visible", 1) not in (0, False, "0"),
                    "start": _fmt_ts(course.get("startdate")),
                    "end": _fmt_ts(course.get("enddate")),
                }
            )
        result.sort(key=lambda c: str(c.get("fullname") or "").lower())
        return _json_out({"ok": True, "count": len(result), "courses": result})
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def build_index(refresh: bool = True) -> str:
    """Собрать или обновить локальный индекс: все курсы -> разделы -> элементы с cmid и URL.

    Нужен один раз после настройки и периодически для обновления структуры.
    refresh=False вернёт текущий индекс без запросов к сайту, если он уже есть.
    """
    try:
        if not refresh:
            with _cache_lock:
                cache = _load_valid_cache()
            if cache is not None:
                return _json_out({"ok": True, "cached": True, **_index_summary(cache)})
        return _json_out(_build_index())
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def search_index(
    query: str,
    course: str = "",
    limit: int = 15,
    refresh: bool = False,
    include_hidden: bool = False,
) -> str:
    """Быстро найти элемент (задание, страницу, файл, тест, форум и т.п.) в локальном индексе.

    query - название или фрагмент названия элемента/темы.
    course - необязательное ограничение курсом (id, shortname или название).
    refresh=True пересобирает индекс перед поиском.
    Возвращает совпадения с cmid, URL и курсом; затем вызывай get_item(cmid=...).
    """
    try:
        if refresh:
            _build_index()
        with _cache_lock:
            cache = _ensure_cache()
        query_norm = _norm(query)
        if not query_norm:
            raise MoodleError("invalid_argument", "Пустой поисковый запрос.")
        limit = max(1, min(int(limit or 15), MAX_SEARCH_LIMIT))

        courses_list = [c for c in cache.get("courses") or [] if isinstance(c, dict)]
        course_filter: dict[str, Any] | None = None
        if course:
            course_filter = _resolve_course(course, cache)
            courses_list = [course_filter]

        qtokens = query_norm.split()
        ranked: list[tuple[float, dict[str, Any]]] = []
        for course_obj in courses_list:
            for section, section_name, section_visible, item in _iter_course_items(course_obj):
                if not include_hidden:
                    if not _is_visible(item) or not section_visible:
                        continue
                score = _score_item(qtokens, query_norm, course_obj, section_name, item)
                if score <= 0:
                    continue
                ranked.append(
                    (
                        score,
                        {
                            "course_id": course_obj.get("id"),
                            "course": course_obj.get("fullname"),
                            "course_shortname": course_obj.get("shortname"),
                            "section": section_name,
                            "section_number": section.get("section"),
                            "item": item.get("name"),
                            "modname": item.get("modname"),
                            "cmid": item.get("cmid"),
                            "visible": _is_visible(item) and section_visible,
                            "url": item.get("url"),
                            "description": item.get("description"),
                            "relevance": round(score, 1),
                        },
                    )
                )
        ranked.sort(key=lambda pair: (-pair[0], str(pair[1].get("course") or ""), str(pair[1].get("item") or "")))
        results = [entry for _, entry in ranked[:limit]]
        response: dict[str, Any] = {
            "ok": True,
            "query": query,
            "index_built_at": cache.get("built_at"),
            "matched_courses": _search_courses(cache, query) if not course_filter else ([_course_brief(course_filter)] if course_filter else []),
            "count": len(results),
            "results": results,
        }
        if not results:
            response["hint"] = "Ничего не найдено. Попробуй build_index(refresh=True) и повтори поиск или get_course для просмотра структуры курса."
        return _json_out(response)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_course(course: str, refresh: bool = False) -> str:
    """Показать структуру курса: разделы и элементы (тип, название, cmid, ссылка).

    course - id, shortname или название курса (можно фрагмент).
    refresh=True заново получает структуру курса с сайта и обновляет кеш.
    """
    try:
        with _cache_lock:
            cache = _ensure_cache()
        course_obj = _resolve_course(course, cache)
        if refresh or course_obj.get("error"):
            course_obj = _refresh_course_in_cache(course_obj)
        sections_out = []
        items_total = 0
        for section in course_obj.get("sections") or []:
            section_items = []
            for item in section.get("items") or []:
                items_total += 1
                section_items.append(
                    {
                        "cmid": item.get("cmid"),
                        "modname": item.get("modname"),
                        "name": item.get("name"),
                        "url": item.get("url"),
                        "visible": item.get("visible", 1) not in (0, False, "0"),
                        "description": item.get("description"),
                    }
                )
            sections_out.append(
                {
                    "section": section.get("section"),
                    "name": section.get("name"),
                    "visible": section.get("visible", 1) not in (0, False, "0") and section.get("uservisible", True) is not False,
                    "summary": section.get("summary"),
                    "items": section_items,
                }
            )
        return _json_out(
            {
                "ok": True,
                "course": _course_brief(course_obj),
                "fetched_at": course_obj.get("fetched_at"),
                "sections_count": len(sections_out),
                "items_count": items_total,
                "sections": sections_out,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


def _locate_item(
    cache: dict[str, Any],
    cmid: int | None,
    course: str,
    name: str,
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]]:
    if cmid:
        for course_obj in cache.get("courses") or []:
            for section, section_name, _section_visible, item in _iter_course_items(course_obj):
                if _to_int(item.get("cmid")) == int(cmid):
                    return course_obj, section, section_name, item
        raise MoodleError("item_not_found", f"Элемент с cmid={cmid} не найден в индексе.")

    if not course or not name:
        raise MoodleError("invalid_argument", "Укажите cmid или пару course + name.")
    course_obj = _resolve_course(course, cache)
    query_norm = _norm(name)
    qtokens = query_norm.split()
    ranked: list[tuple[float, dict[str, Any], dict[str, Any], str]] = []
    for section, section_name, _section_visible, item in _iter_course_items(course_obj):
        score = _score_item(qtokens, query_norm, course_obj, section_name, item)
        if score > 0:
            ranked.append((score, section, item, section_name))
    ranked.sort(key=lambda entry: -entry[0])
    if not ranked:
        raise MoodleError(
            "item_not_found",
            f"В курсе '{course_obj.get('fullname')}' не найдено элементов по запросу '{name}'. "
            "Вызови get_course для просмотра списка или search_index для поиска по сайту.",
        )
    best = ranked[0]
    if best[0] < 5.0:
        candidates = [
            {
                "cmid": item.get("cmid"),
                "name": item.get("name"),
                "modname": item.get("modname"),
                "section": section_name,
                "relevance": round(score, 1),
            }
            for score, _sec, item, section_name in ranked[:5]
        ]
        raise ResolveError(
            f"Запрос '{name}' не дал уверенного совпадения в курсе '{course_obj.get('fullname')}'.",
            candidates,
        )
    if len(ranked) > 1:
        second = ranked[1]
        if second[0] >= best[0] * 0.9 and best[0] - second[0] < 3.0:
            candidates = [
                {
                    "cmid": item.get("cmid"),
                    "name": item.get("name"),
                    "modname": item.get("modname"),
                    "section": section_name,
                    "relevance": round(score, 1),
                }
                for score, _sec, item, section_name in ranked[:5]
            ]
            raise ResolveError(
                f"Запрос '{name}' подходит к нескольким элементам курса '{course_obj.get('fullname')}'. Уточните название.",
                candidates,
            )
    return course_obj, best[1], best[3], best[2]


@mcp.tool()
def get_item(
    cmid: int | None = None,
    course: str = "",
    name: str = "",
    include_content: bool = True,
) -> str:
    """Открыть элемент курса по cmid или по курсу + названию и вернуть его содержимое и прямую ссылку.

    Поддерживает page, label, url, resource, folder, assign, quiz, forum, book:
    достаёт текст, файлы, дедлайны, статус сдачи, попытки теста и т.п.
    """
    try:
        with _cache_lock:
            cache = _ensure_cache()
        try:
            course_obj, section, section_name, item = _locate_item(cache, cmid, course, name)
        except MoodleError as exc:
            if exc.code == "item_not_found" and cmid:
                _build_index()
                with _cache_lock:
                    cache = _ensure_cache()
                course_obj, section, section_name, item = _locate_item(cache, cmid, course, name)
            else:
                raise
        uid = _user_id()
        result: dict[str, Any] = {
            "ok": True,
            "course": _course_brief(course_obj),
            "section": {"number": section.get("section"), "name": section_name},
            "item": {
                "cmid": item.get("cmid"),
                "instance": item.get("instance"),
                "modname": item.get("modname"),
                "name": item.get("name"),
                "url": item.get("url"),
                "visible": item.get("visible", 1) not in (0, False, "0"),
            },
        }
        if include_content:
            result["details"] = _module_details(_to_int(course_obj.get("id")), item, uid)
        else:
            result["description"] = item.get("description")
        return _json_out(result)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_forum_discussions(
    cmid: int | None = None,
    course: str = "",
    forum: str = "",
    query: str = "",
    limit: int = 20,
) -> str:
    """Список обсуждений форума или поиск по темам и текстам сообщений.

    Форум можно указать через cmid (например, cmid форума из get_course)
    или через course + forum (название форума, например "Объявления").
    query - поиск по названию темы, автору и тексту первого сообщения.
    Возвращает discussion_id, URL, автора, дату, число ответов и текст (при поиске - полный).
    Для чтения всех сообщений темы и ответов используй get_forum_discussion(discussion_id=...).
    """
    try:
        with _cache_lock:
            cache = _ensure_cache()
        course_obj, item = _resolve_forum_item(cache, cmid, course, forum)
        forum_id = _to_int(item.get("instance"))
        if not forum_id:
            raise MoodleError("forum_not_found", "Не удалось определить forumid для этого форума.")
        raw_discussions = _fetch_forum_discussions(forum_id, max_pages=10)
        raw_discussions.sort(
            key=lambda d: (bool(d.get("pinned")), _to_int(d.get("timemodified"))),
            reverse=True,
        )
        has_query = bool(str(query or "").strip())
        parsed = [_parse_forum_discussion(disc, include_message=has_query) for disc in raw_discussions]
        if has_query:
            if not _norm(query):
                raise MoodleError("invalid_argument", "Пустой поисковый запрос.")
            matched: list[dict[str, Any]] = []
            for src, out in zip(raw_discussions, parsed):
                text = f"{out.get('subject', '')} {out.get('author', '')} {_clean_text(src.get('message') or '')}"
                if _text_matches(query, text):
                    matched.append(out)
            results = matched
        else:
            results = parsed
        limit = max(1, min(int(limit or 20), 50))
        response: dict[str, Any] = {
            "ok": True,
            "forum": {
                "cmid": item.get("cmid"),
                "forum_id": forum_id,
                "name": item.get("name"),
                "url": item.get("url"),
            },
            "course": _course_brief(course_obj),
            "query": query or None,
            "total_discussions": len(raw_discussions),
            "count": min(len(results), limit),
            "discussions": results[:limit],
        }
        if not results:
            response["hint"] = "Ничего не найдено. Попробуй другое слово или get_forum_discussions без query для списка всех тем."
        return _json_out(response)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_forum_discussion(discussion_id: int, max_posts: int = 50) -> str:
    """Прочитать обсуждение форума целиком: все сообщения темы с авторами, датами и вложениями.

    discussion_id берётся из get_forum_discussions или get_item(форум).
    """
    try:
        if not _has_function("mod_forum_get_discussion_posts"):
            raise MoodleError("invalidfunction", "Функция mod_forum_get_discussion_posts недоступна для вашего токена.")
        data = _call_api("mod_forum_get_discussion_posts", {"discussionid": int(discussion_id)})
        raw_posts = data.get("posts") if isinstance(data, dict) else None
        if not isinstance(raw_posts, list):
            raw_posts = []
        posts_raw = [p for p in raw_posts if isinstance(p, dict)]
        posts_raw.sort(key=lambda p: (_to_int(p.get("timecreated")), _to_int(p.get("id"))))
        max_posts = max(1, min(int(max_posts or 50), 200))
        posts = [_parse_forum_post(post, int(discussion_id)) for post in posts_raw[:max_posts]]
        subject = ""
        for post in posts_raw:
            if not _to_int(post.get("parentid")):
                subject = str(post.get("subject") or post.get("replysubject") or "").strip()
                break
        if not subject and posts:
            subject = posts[0].get("subject") or ""
        result: dict[str, Any] = {
            "ok": True,
            "discussion_id": int(discussion_id),
            "subject": subject,
            "url": f"{SITE_URL}/mod/forum/discuss.php?d={int(discussion_id)}",
            "post_count": len(posts),
            "total_posts": len(posts_raw),
            "posts": posts,
        }
        if isinstance(data, dict):
            if data.get("forumid") is not None:
                result["forum_id"] = data.get("forumid")
            if data.get("courseid") is not None:
                result["course_id"] = data.get("courseid")
        if not posts:
            result["hint"] = "В обсуждении нет доступных сообщений."
        return _json_out(result)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def download_file(
    url: str,
    filename: str = "",
    dest_dir: str = "",
    overwrite: bool = True,
) -> str:
    """Скачать файл Moodle (вложение задания, файл ответа, файл отзыва и т.п.) и сохранить на диск.

    url - ссылка fileurl из get_item (webservice/pluginfile.php...).
    filename - необязательное имя файла; по умолчанию берётся из URL.
    dest_dir - папка назначения: абсолютный путь или путь относительно папки загрузок
    (по умолчанию %USERPROFILE%\\Downloads\\sfu-moodle или SFU_MOODLE_DOWNLOAD_DIR).
    """
    try:
        _require_env()
        base_url, _query = _prepare_moodle_file_url(url)
        if not filename:
            filename = Path(urlparse(url).path).name
        safe_name = _safe_filename(filename or "file.bin")
        out_dir = Path(dest_dir).expanduser() if dest_dir else _download_base_dir()
        if not out_dir.is_absolute():
            out_dir = _download_base_dir() / out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / safe_name
        if dest.exists() and not overwrite:
            stem, suffix = dest.stem, dest.suffix
            counter = 2
            while True:
                candidate = out_dir / f"{stem} ({counter}){suffix}"
                if not candidate.exists():
                    dest = candidate
                    break
                counter += 1
        content = _download_moodle_file(url)
        dest.write_bytes(content)
        return _json_out(
            {
                "ok": True,
                "path": str(dest.resolve()),
                "filename": dest.name,
                "bytes": len(content),
                "source_url": base_url,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def add_submission_file(cmid: int, file_path: str) -> str:
    """ДОБАВИТЬ файл к ответу на задание (осторожно: изменяет данные в Moodle!).

    Вызывать только по явной просьбе пользователя. Инструмент сам скачивает текущие
    файлы ответа из Moodle, кладёт их вместе с новым файлом в черновик и сохраняет
    ответ, поэтому существующие файлы не теряются.
    cmid - id элемента задания (из get_course/get_item).
    file_path - абсолютный путь к локальному файлу для загрузки.
    Если у задания включены черновики, ответ сохранится как черновик; иначе станет submitted.
    """
    try:
        _require_env()
        path = Path(file_path).expanduser()
        if not path.is_absolute():
            raise MoodleError("invalid_argument", "Укажите абсолютный путь к файлу.")
        if not path.is_file():
            raise MoodleError("file_not_found", f"Файл не найден: {path}")
        content = path.read_bytes()
        if len(content) > 100 * 1024 * 1024:
            raise MoodleError("file_too_large", "Файл больше 100 МБ, загрузка отклонена.")
        filename = _safe_filename(path.name)
        state = _get_assignment_submission_state(cmid)
        if state.get("locked"):
            raise MoodleError("submission_locked", "Ответ заблокирован, изменение файлов невозможно.")
        if state.get("canedit") is False:
            raise MoodleError("cannot_edit", "Moodle не разрешает редактировать этот ответ.")
        existing_names = {str(f.get("name") or "").lower() for f in state["files"]}
        if filename.lower() in existing_names:
            raise MoodleError(
                "file_exists",
                f"Файл '{filename}' уже есть в ответе. Удалите его или используйте файл с другим именем.",
            )
        specs: list[dict[str, Any]] = []
        for file_info in state["files"]:
            current_bytes = _download_moodle_file(str(file_info.get("url") or ""))
            specs.append(
                {
                    "filename": str(file_info.get("name") or "file.bin"),
                    "content": current_bytes,
                    "mimetype": file_info.get("mimetype"),
                }
            )
        specs.append({"filename": filename, "content": content})
        warnings = _save_submission_files(state["assignment_id"], specs)
        new_state = _get_assignment_submission_state(cmid)
        if not any(str(f.get("name") or "") == filename for f in new_state["files"]):
            raise MoodleError("save_failed", f"Файл '{filename}' не появился в ответе после сохранения.")
        return _json_out(
            {
                "ok": True,
                "action": "add_submission_file",
                "course": _course_brief(state["course"]),
                "item": {
                    "cmid": state["item"].get("cmid"),
                    "name": state["item"].get("name"),
                    "url": state["item"].get("url"),
                },
                "added": {"filename": filename, "size": len(content)},
                "warnings": warnings,
                "submission": {
                    "status": new_state.get("status"),
                    "files": [
                        {
                            "name": f.get("name"),
                            "size": f.get("size"),
                            "modified_at": f.get("modified_at"),
                            "url": f.get("url"),
                        }
                        for f in new_state.get("files") or []
                    ],
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def remove_submission_file(cmid: int, filename: str) -> str:
    """УДАЛИТЬ файл из ответа на задание (осторожно: изменяет данные в Moodle!).

    Вызывать только по явной просьбе пользователя. Инструмент скачивает остальные
    файлы ответа, загружает их в черновик без указанного файла и сохраняет ответ.
    cmid - id элемента задания. filename - имя файла в ответе (как в get_item).
    """
    try:
        _require_env()
        state = _get_assignment_submission_state(cmid)
        if state.get("locked"):
            raise MoodleError("submission_locked", "Ответ заблокирован, изменение файлов невозможно.")
        if state.get("canedit") is False:
            raise MoodleError("cannot_edit", "Moodle не разрешает редактировать этот ответ.")
        files = list(state.get("files") or [])
        if not files:
            raise MoodleError("no_files", "В ответе нет файлов.")
        target = None
        for file_info in files:
            if str(file_info.get("name") or "") == filename:
                target = file_info
                break
        if target is None:
            for file_info in files:
                if str(file_info.get("name") or "").lower() == filename.lower():
                    target = file_info
                    break
        if target is None:
            names = ", ".join(str(f.get("name")) for f in files)
            raise MoodleError("file_not_found", f"Файл '{filename}' не найден в ответе. Есть: {names}")
        remaining = [f for f in files if f is not target]
        if not remaining:
            raise MoodleError(
                "last_file",
                "Нельзя удалить единственный файл ответа: Moodle не сохранит пустой ответ.",
            )
        specs: list[dict[str, Any]] = []
        for file_info in remaining:
            current_bytes = _download_moodle_file(str(file_info.get("url") or ""))
            specs.append(
                {
                    "filename": str(file_info.get("name") or "file.bin"),
                    "content": current_bytes,
                    "mimetype": file_info.get("mimetype"),
                }
            )
        warnings = _save_submission_files(state["assignment_id"], specs)
        new_state = _get_assignment_submission_state(cmid)
        removed_name = str(target.get("name") or "")
        if any(str(f.get("name") or "").lower() == removed_name.lower() for f in new_state["files"]):
            raise MoodleError("remove_failed", f"Файл '{removed_name}' всё ещё присутствует в ответе.")
        return _json_out(
            {
                "ok": True,
                "action": "remove_submission_file",
                "course": _course_brief(state["course"]),
                "item": {
                    "cmid": state["item"].get("cmid"),
                    "name": state["item"].get("name"),
                    "url": state["item"].get("url"),
                },
                "removed": {"filename": removed_name, "size": target.get("size")},
                "warnings": warnings,
                "submission": {
                    "status": new_state.get("status"),
                    "files": [
                        {
                            "name": f.get("name"),
                            "size": f.get("size"),
                            "modified_at": f.get("modified_at"),
                            "url": f.get("url"),
                        }
                        for f in new_state.get("files") or []
                    ],
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_pending_assignments(
    ahead_days: int = 14,
    course: str = "",
    include_no_due: bool = True,
) -> str:
    """Незавершённые задания (долги): просроченные, скоро дедлайн, позже, без срока.

    Проверяет статус сдачи по каждому заданию через Moodle API.
    ahead_days - окно "скоро дедлайн" в днях (по умолчанию 14).
    course - необязательное ограничение одним курсом (id, shortname или название).
    include_no_due=False скрывает задания без срока сдачи.
    Возвращает bucket: overdue / due_soon / later / no_due, due_text, days_left, url.
    """
    try:
        return _json_out(_collect_pending_assignments(ahead_days, course, include_no_due))
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_quiz_status(course: str = "", only_pending: bool = False) -> str:
    """Статус прохождения тестов (quiz): сдан / в процессе / не начат / попытка прервана.

    Использует mod_quiz_get_user_attempts и mod_quiz_get_user_best_grade.
    Возвращает лучшую оценку, максимум, окно открытия-закрытия, лимит времени и ссылку.
    only_pending=True оставляет только тесты без завершённой попытки.
    """
    try:
        return _json_out(_collect_quiz_status(course, only_pending))
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def start_quiz_attempt(cmid: int) -> str:
    """Начать новую попытку теста (изменяет данные Moodle; только по явной просьбе пользователя).

    Встроенные паузы против моментального прохождения:
    - минимальная длительность попытки зависит от числа вопросов (по умолчанию 45 с на вопрос,
      но не менее 180 с, плюс детерминированный разброс до 60 с);
    - пауза между попытками одного теста (по умолчанию 600 с);
    - лимит попыток в день (по умолчанию 2).
    Параметры настраиваются переменными SFU_MOODLE_QUIZ_* (см. README).
    cmid - id элемента теста из get_course/get_item.
    """
    try:
        _require_env()
        with _cache_lock:
            cache = _ensure_cache()
        course_obj, _section, section_name, item = _locate_item(cache, _to_int(cmid), "", "")
        if item.get("modname") != "quiz":
            raise MoodleError(
                "not_a_quiz",
                f"Элемент cmid={cmid} имеет тип '{item.get('modname')}', а не quiz.",
            )
        quiz_id = _to_int(item.get("instance"))
        if not quiz_id:
            raise MoodleError("quiz_error", "Не удалось определить quiz id.")
        uid = _user_id()
        cfg = _quiz_pacing_config()
        attempts_data = _call_api(
            "mod_quiz_get_user_attempts",
            {"quizid": quiz_id, "userid": uid, "status": "all"},
        )
        raw_attempts = attempts_data.get("attempts") if isinstance(attempts_data, dict) else []
        raw_attempts = [a for a in (raw_attempts or []) if isinstance(a, dict)]
        quiz_info = {
            "cmid": item.get("cmid"),
            "quiz_id": quiz_id,
            "name": item.get("name"),
            "url": item.get("url"),
            "course": _course_brief(course_obj),
            "section": section_name,
        }
        active = next(
            (a for a in raw_attempts if str(a.get("state") or "") in ("inprogress", "overdue")),
            None,
        )
        if active:
            attempt_id = _to_int(active.get("id"))
            payload = _fetch_quiz_attempt_pages(attempt_id)
            info = _attempt_info_payload(
                attempt_id,
                payload.get("attempt") or active,
                payload.get("questions") or [],
                cfg,
            )
            return _json_out(
                {
                    "ok": True,
                    "existing_attempt": True,
                    "note": "Незавершённая попытка уже есть. Продолжайте её, новая не создавалась.",
                    "quiz": quiz_info,
                    **info,
                    "hint": "Вопросы: get_quiz_attempt(attemptid).",
                }
            )
        now = int(time.time())
        day_start = _local_day_start_ts()
        started_today = [a for a in raw_attempts if _to_int(a.get("timestart")) >= day_start]
        if cfg["max_per_day"] > 0 and len(started_today) >= cfg["max_per_day"]:
            wait_seconds = max(0, day_start + 86400 - now)
            raise _pacing_error(
                "quiz_daily_limit",
                f"Достигнут дневной лимит попыток для этого теста ({cfg['max_per_day']}). "
                f"Следующая попытка возможна примерно через {wait_seconds} с (после полуночи по Красноярску).",
                {
                    "attempts_today": len(started_today),
                    "max_attempts_per_day": cfg["max_per_day"],
                    "wait_seconds": wait_seconds,
                },
            )
        last_finish = max(
            [_to_int(a.get("timefinish")) for a in raw_attempts if _to_int(a.get("timefinish")) > 0]
            or [0]
        )
        if cfg["cooldown"] > 0 and last_finish:
            remaining = cfg["cooldown"] - (now - last_finish)
            if remaining > 0:
                raise _pacing_error(
                    "quiz_cooldown",
                    f"Слишком рано начинать новую попытку: пауза между попытками {cfg['cooldown']} с. "
                    f"Подождите ещё {remaining} с (примерно {(remaining + 59) // 60} мин).",
                    {
                        "wait_seconds": remaining,
                        "cooldown_seconds": cfg["cooldown"],
                        "last_finished_at": _fmt_ts(last_finish),
                        "retry_after": _fmt_ts(now + remaining),
                    },
                )
        result = _call_api("mod_quiz_start_attempt", {"quizid": quiz_id, "forcenew": False})
        attempt = result.get("attempt") if isinstance(result, dict) else {}
        if not isinstance(attempt, dict) or not attempt.get("id"):
            raise MoodleError("attempt_error", "Moodle не вернул id попытки.")
        attempt_id = _to_int(attempt.get("id"))
        payload = _fetch_quiz_attempt_pages(attempt_id)
        info = _attempt_info_payload(
            attempt_id,
            payload.get("attempt") or attempt,
            payload.get("questions") or [],
            cfg,
        )
        return _json_out(
            {
                "ok": True,
                "existing_attempt": False,
                "quiz": quiz_info,
                "warnings": result.get("warnings") if isinstance(result, dict) else [],
                **info,
                "hint": (
                    "Прочитай вопросы через get_quiz_attempt(attemptid) и отвечай вдумчиво. "
                    "Завершить попытку можно только после earliest_finish_at."
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_quiz_attempt(attemptid: int) -> str:
    """Получить вопросы активной попытки теста и имена полей для ответов (данные не меняет).

    Возвращает текст вопросов, поля (name, type, options), оставшееся время до допустимого
    завершения и уже сохранённые через MCP ответы.
    """
    try:
        _require_env()
        attempt_id = int(attemptid)
        payload = _fetch_quiz_attempt_pages(attempt_id)
        attempt = payload.get("attempt") or {}
        state = str(attempt.get("state") or "")
        if state not in ("inprogress", "overdue"):
            raise MoodleError(
                "attempt_not_active",
                f"Попытка {attempt_id} не активна (state={state or 'unknown'}).",
            )
        info = _attempt_info_payload(
            attempt_id,
            attempt,
            payload.get("questions") or [],
            _quiz_pacing_config(),
        )
        with _quiz_lock:
            saved = dict(_quiz_saved_answers.get(attempt_id, {}))
        return _json_out(
            {
                "ok": True,
                **info,
                "saved_answers": saved,
                "questions": _quiz_questions_view(payload.get("questions") or []),
                "hint": (
                    "Передай ответы в save_quiz_answers(attemptid, answers) или в finish_quiz_attempt(attemptid, answers). "
                    "Имена полей бери из fields[].name, значения вариантов - из options[].value."
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def save_quiz_answers(attemptid: int, answers: dict[str, Any]) -> str:
    """Сохранить ответы в активной попытке теста без завершения (изменяет данные Moodle).

    answers - объект {"имя_поля": "значение"} по полям из get_quiz_attempt.
    Завершить попытку можно только после минимальной длительности и с учётом паузы между попытками.
    """
    try:
        _require_env()
        attempt_id = int(attemptid)
        payload = _fetch_quiz_attempt_pages(attempt_id)
        attempt = payload.get("attempt") or {}
        state = str(attempt.get("state") or "")
        if state not in ("inprogress", "overdue"):
            raise MoodleError(
                "attempt_not_active",
                f"Попытка {attempt_id} не активна (state={state or 'unknown'}).",
            )
        pairs = _normalize_quiz_answers(answers, payload.get("questions") or [])
        data = list(payload.get("hidden_fields") or []) + pairs
        result = _call_api(
            "mod_quiz_save_attempt",
            {"attemptid": attempt_id, "data": data},
        )
        with _quiz_lock:
            storage = _quiz_saved_answers.setdefault(attempt_id, {})
            for pair in pairs:
                storage[pair["name"]] = pair["value"]
        info = _attempt_info_payload(
            attempt_id,
            attempt,
            payload.get("questions") or [],
            _quiz_pacing_config(),
        )
        return _json_out(
            {
                "ok": True,
                "status": result.get("status") if isinstance(result, dict) else result,
                "warnings": result.get("warnings") if isinstance(result, dict) else [],
                "saved_answers": {pair["name"]: pair["value"] for pair in pairs},
                **info,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def finish_quiz_attempt(attemptid: int, answers: dict[str, Any] | None = None) -> str:
    """Завершить попытку теста и получить результат (изменяет данные Moodle).

    answers - необязательные финальные ответы {"имя_поля": "значение"}; сохранённые ранее
    через save_quiz_answers ответы подставляются автоматически.
    Сервер не даст завершить попытку слишком быстро: если не прошла минимальная длительность,
    вернётся ошибка too_fast с wait_seconds и earliest_finish_at. В этом случае подождите
    указанное время и повторите; ответы лучше сохранить через save_quiz_answers.
    """
    try:
        _require_env()
        attempt_id = int(attemptid)
        payload = _fetch_quiz_attempt_pages(attempt_id)
        attempt = payload.get("attempt") or {}
        state = str(attempt.get("state") or "")
        if state not in ("inprogress", "overdue"):
            raise MoodleError(
                "attempt_not_active",
                f"Попытка {attempt_id} не активна (state={state or 'unknown'}).",
            )
        cfg = _quiz_pacing_config()
        info = _attempt_info_payload(
            attempt_id,
            attempt,
            payload.get("questions") or [],
            cfg,
        )
        if info["remaining_seconds_before_finish"] > 0:
            raise _pacing_error(
                "too_fast",
                f"Слишком рано завершать тест: прошло {info['elapsed_seconds']} с из минимум "
                f"{info['min_attempt_seconds']} с. Подождите ещё {info['remaining_seconds_before_finish']} с "
                f"(до {info['earliest_finish_at']}).",
                {
                    "wait_seconds": info["remaining_seconds_before_finish"],
                    "elapsed_seconds": info["elapsed_seconds"],
                    "min_attempt_seconds": info["min_attempt_seconds"],
                    "earliest_finish_at": info["earliest_finish_at"],
                    "hint": "Сохраните ответы через save_quiz_answers и повторите завершение позже.",
                },
            )
        provided = _normalize_quiz_answers(answers, payload.get("questions") or []) if answers is not None else []
        with _quiz_lock:
            saved = dict(_quiz_saved_answers.get(attempt_id, {}))
        merged: dict[str, Any] = dict(saved)
        for pair in provided:
            merged[pair["name"]] = pair["value"]
        merged_pairs = _normalize_quiz_answers(merged, payload.get("questions") or []) if merged else []
        data = list(payload.get("hidden_fields") or []) + merged_pairs
        result = _call_api(
            "mod_quiz_process_attempt",
            {
                "attemptid": attempt_id,
                "data": data,
                "finishattempt": True,
                "timeup": False,
            },
        )
        with _quiz_lock:
            _quiz_saved_answers.pop(attempt_id, None)
        response: dict[str, Any] = {
            "ok": True,
            "attempt_id": attempt_id,
            "state": result.get("state") if isinstance(result, dict) else None,
            "warnings": result.get("warnings") if isinstance(result, dict) else [],
            "elapsed_seconds": info["elapsed_seconds"],
            "questions_count": info["questions_count"],
            "min_attempt_seconds": info["min_attempt_seconds"],
        }
        try:
            review = _call_api("mod_quiz_get_attempt_review", {"attemptid": attempt_id})
            if isinstance(review, dict):
                response["grade"] = review.get("grade")
                response["review"] = [
                    {
                        "slot": q.get("slot"),
                        "type": q.get("type"),
                        "status": q.get("status"),
                        "mark": _grade_str(q.get("mark")),
                        "maxmark": _grade_str(q.get("maxmark")),
                    }
                    for q in review.get("questions") or []
                    if isinstance(q, dict)
                ]
        except MoodleError as exc:
            response["review_note"] = f"Разбор сразу недоступен: {exc.code}"
        return _json_out(response)
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_recent_updates(days: int = 7, course: str = "", limit: int = 50) -> str:
    """Что менялось в курсах за последние N дней (через core_course_get_updates_since).

    Показывает элементы курса, в которых были изменения (файлы, обсуждения, ответы,
    оценки, настройки), с привязкой к разделу и прямой ссылкой, где это возможно.
    course - необязательное ограничение одним курсом.
    """
    try:
        return _json_out(_collect_recent_updates(days, course, limit))
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_study_digest(days: int = 7, ahead_days: int = 14, course: str = "") -> str:
    """Сводка по учёбе одним вызовом: долги и дедлайны, незавершённые тесты, недавние изменения.

    Лучший стартовый инструмент для вопросов "что у меня по учёбе / что сдать / что нового".
    days - окно недавних изменений, ahead_days - окно ближайших дедлайнов.
    """
    try:
        errors: list[dict[str, Any]] = []
        pending = None
        quizzes = None
        updates = None
        try:
            pending = _collect_pending_assignments(ahead_days, course, True)
        except Exception as exc:  # noqa: BLE001
            errors.append({"section": "assignments", **json.loads(_error_json(exc))})
        try:
            quizzes = _collect_quiz_status(course, True)
        except Exception as exc:  # noqa: BLE001
            errors.append({"section": "quizzes", **json.loads(_error_json(exc))})
        try:
            updates = _collect_recent_updates(days, course, 20)
        except Exception as exc:  # noqa: BLE001
            errors.append({"section": "updates", **json.loads(_error_json(exc))})
        totals: dict[str, Any] = {}
        if pending:
            totals["pending_assignments"] = pending.get("count")
            totals["overdue"] = (pending.get("counts") or {}).get("overdue")
            totals["due_soon"] = (pending.get("counts") or {}).get("due_soon")
            totals["no_due"] = (pending.get("counts") or {}).get("no_due")
        if quizzes:
            totals["pending_quizzes"] = quizzes.get("count")
        if updates:
            totals["recent_updates"] = updates.get("total")
        return _json_out(
            {
                "ok": True,
                "generated_at": _fmt_ts(time.time()),
                "days": days,
                "ahead_days": ahead_days,
                "course": course or None,
                "totals": totals,
                "pending_assignments": pending,
                "pending_quizzes": quizzes,
                "recent_updates": updates,
                "errors": errors,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def download_course_files(
    course: str,
    section: str = "",
    dest_dir: str = "",
    include_page_files: bool = False,
    overwrite: bool = False,
) -> str:
    """Список или скачивание файлов курса по разделам (аналог download_week, но для разделов СФУ).

    course - id, shortname или название курса.
    section - номер или название раздела (фрагмент). Пусто = все разделы.
    dest_dir пусто - только показать манифест файлов (ничего не скачивается).
    dest_dir задан - скачать файлы: вложения ресурсов/папок и задания (intro attachments).
    По умолчанию служебные index.html страниц (page) пропускаются; include_page_files=True включит их.
    При скачивании одного раздела файлы кладутся прямо в dest_dir, всех разделов - в подпапки по разделам.
    Существующие файлы того же размера пропускаются; overwrite=True перезаписывает.
    """
    try:
        _require_env()
        manifest = _collect_section_files(course, section, include_page_files)
        if not dest_dir:
            manifest["dry_run"] = True
            manifest["hint"] = "Укажите dest_dir, чтобы скачать перечисленные файлы."
            return _json_out(manifest)
        out_root = Path(dest_dir).expanduser()
        if not out_root.is_absolute():
            out_root = _download_base_dir() / out_root
        out_root.mkdir(parents=True, exist_ok=True)
        sections = manifest.get("sections") or []
        single_section_mode = bool(str(section or "").strip()) or len(sections) == 1
        saved: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        used_by_dir: dict[Path, set[str]] = {}
        total_downloaded_bytes = 0
        for sec in sections:
            if single_section_mode:
                target_dir = out_root
            else:
                label = _safe_filename(
                    f"{sec.get('section')}. {sec.get('name')}",
                    fallback=f"section_{sec.get('section')}",
                )
                target_dir = out_root / label
            target_dir.mkdir(parents=True, exist_ok=True)
            used = used_by_dir.setdefault(target_dir, set())
            for file_info in sec.get("files") or []:
                filename = _safe_filename(file_info.get("filename") or "file.bin")
                expected = _to_int(file_info.get("filesize")) if file_info.get("filesize") is not None else 0
                if filename.lower() in used:
                    dest = _unique_dest_path(target_dir, filename, used)
                else:
                    used.add(filename.lower())
                    existing = target_dir / filename
                    if existing.exists():
                        existing_size = existing.stat().st_size
                        if expected and existing_size == expected:
                            skipped.append(
                                {
                                    "section": sec.get("name"),
                                    "filename": filename,
                                    "path": str(existing.resolve()),
                                    "reason": "already_exists_same_size",
                                }
                            )
                            continue
                        if overwrite:
                            dest = existing
                        else:
                            dest = _unique_dest_path(target_dir, filename, used)
                    else:
                        dest = existing
                try:
                    content = _download_moodle_file(str(file_info.get("url") or ""))
                    dest.write_bytes(content)
                    total_downloaded_bytes += len(content)
                    saved_entry: dict[str, Any] = {
                        "section": sec.get("name"),
                        "module": file_info.get("module"),
                        "filename": file_info.get("filename"),
                        "path": str(dest.resolve()),
                        "bytes": len(content),
                    }
                    if expected and len(content) != expected:
                        saved_entry["size_mismatch"] = True
                        saved_entry["expected_size"] = expected
                    saved.append(saved_entry)
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, MoodleError):
                        error_info = {"code": exc.code, "message": exc.message}
                    else:
                        error_info = {"code": "internal_error", "message": str(exc)}
                    failed.append(
                        {
                            "section": sec.get("name"),
                            "filename": filename,
                            "error": error_info,
                        }
                    )
        return _json_out(
            {
                "ok": True,
                "dry_run": False,
                "course": manifest.get("course"),
                "dest_dir": str(out_root.resolve()),
                "downloaded_count": len(saved),
                "downloaded_bytes": total_downloaded_bytes,
                "skipped_count": len(skipped),
                "failed_count": len(failed),
                "downloaded": saved,
                "skipped": skipped,
                "failed": failed,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_grades(course: str = "") -> str:
    """Получить оценки: без course - обзор итоговых оценок по всем курсам, с course - детализацию по курсу.

    course - id, shortname или название курса.
    """
    try:
        uid = _user_id()
        if not course:
            try:
                data = _call_api("gradereport_overview_get_course_grades", {"userid": uid})
            except MoodleError as exc:
                if exc.code == "invalidparameter":
                    data = _call_api("gradereport_overview_get_course_grades", {})
                else:
                    raise
            raw_grades = data.get("grades") if isinstance(data, dict) else data
            if not isinstance(raw_grades, list):
                raw_grades = []
            name_map: dict[int, dict[str, Any]] = {}
            with _cache_lock:
                cache = _load_valid_cache()
            if cache:
                for c in cache.get("courses") or []:
                    name_map[_to_int(c.get("id"))] = c
            else:
                courses = _call_api("core_enrol_get_users_courses", {"userid": uid})
                if isinstance(courses, list):
                    for c in courses:
                        if isinstance(c, dict):
                            name_map[_to_int(c.get("id"))] = {
                                "id": c.get("id"),
                                "fullname": c.get("fullname"),
                                "shortname": c.get("shortname"),
                            }
            grades = []
            for grade in raw_grades:
                if not isinstance(grade, dict):
                    continue
                course_id = _to_int(grade.get("courseid"))
                meta = name_map.get(course_id, {})
                grades.append(
                    {
                        "course_id": course_id,
                        "course": meta.get("fullname") or "",
                        "shortname": meta.get("shortname") or "",
                        "grade": _clean_text(grade.get("grade") or ""),
                        "rawgrade": grade.get("rawgrade"),
                    }
                )
            grades.sort(key=lambda g: (str(g.get("course") or "").lower(), g.get("course_id") or 0))
            return _json_out({"ok": True, "userid": uid, "count": len(grades), "grades": grades})

        with _cache_lock:
            cache = _ensure_cache()
        course_obj = _resolve_course(course, cache)
        course_id = _to_int(course_obj.get("id"))
        data = _call_api("gradereport_user_get_grade_items", {"courseid": course_id, "userid": uid})
        usergrades = data.get("usergrades") if isinstance(data, dict) else None
        grade_items_out: list[dict[str, Any]] = []
        if isinstance(usergrades, list) and usergrades:
            first = usergrades[0]
            items = first.get("gradeitems") if isinstance(first, dict) else []
            if isinstance(items, list):
                for g in items[:300]:
                    if not isinstance(g, dict):
                        continue
                    grade_text = g.get("gradeformatted")
                    if grade_text in (None, ""):
                        grade_text = g.get("grade")
                    grade_items_out.append(
                        {
                            "item": _clean_text(g.get("itemname") or ""),
                            "type": g.get("itemtype"),
                            "module": g.get("itemmodule"),
                            "grade": _clean_text(grade_text if grade_text is not None else ""),
                            "max": g.get("grademax"),
                            "min": g.get("grademin"),
                            "percentage": _clean_text(g.get("percentageformatted") or ""),
                            "weight": _clean_text(g.get("weightformatted") or ""),
                            "feedback": _short(_clean_text(g.get("feedback") or ""), 300),
                        }
                    )
        return _json_out(
            {
                "ok": True,
                "course": _course_brief(course_obj),
                "userid": uid,
                "count": len(grade_items_out),
                "items": grade_items_out,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_notifications(limit: int = 20, unread_only: bool = False) -> str:
    """Прочитать уведомления Moodle (только чтение, статус прочтения не меняется).

    limit - сколько последних уведомлений вернуть (1-100, по умолчанию 20).
    unread_only=True вернёт только непрочитанные.
    Возвращает тему, отправителя, компонент, дату, текст, ссылку и счётчик непрочитанных.
    """
    try:
        _require_env()
        uid = _user_id()
        limit = max(1, min(int(limit or 20), 100))
        unread_count: Any = None
        if _has_function("core_message_get_unread_notification_count"):
            try:
                raw_count = _call_api(
                    "core_message_get_unread_notification_count",
                    {"useridto": uid},
                )
                if isinstance(raw_count, int):
                    unread_count = raw_count
                elif isinstance(raw_count, dict):
                    for key in ("count", "unreadcount", "value"):
                        if raw_count.get(key) is not None:
                            unread_count = raw_count.get(key)
                            break
            except MoodleError:
                unread_count = None
        data = _call_api(
            "core_message_get_messages",
            {
                "useridto": uid,
                "useridfrom": 0,
                "type": "notifications",
                "read": 0 if unread_only else 2,
                "newestfirst": True,
                "limitfrom": 0,
                "limitnum": limit,
            },
        )
        raw_messages = data.get("messages") if isinstance(data, dict) else []
        notifications: list[dict[str, Any]] = []
        for message in raw_messages or []:
            if not isinstance(message, dict):
                continue
            text_value = _clean_text(
                message.get("fullmessage")
                or message.get("text")
                or message.get("smallmessage")
                or ""
            )
            notifications.append(
                {
                    "id": _to_int(message.get("id")),
                    "subject": _clean_text(message.get("subject") or ""),
                    "from": message.get("userfromfullname") or "",
                    "component": message.get("component") or "",
                    "eventtype": message.get("eventtype") or "",
                    "created_at": _fmt_ts(message.get("timecreated")),
                    "read": bool(message.get("timeread")),
                    "read_at": _fmt_ts(message.get("timeread")),
                    "message": _short(text_value, 2500),
                    "context_url": message.get("contexturl") or None,
                    "context_name": message.get("contexturlname") or None,
                }
            )
        return _json_out(
            {
                "ok": True,
                "userid": uid,
                "unread_count": unread_count,
                "unread_only": bool(unread_only),
                "count": len(notifications),
                "notifications": notifications,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def list_conversations(limit: int = 20) -> str:
    """Список личных и групповых диалогов Moodle (только чтение, не отмечает прочитанным).

    limit - сколько диалогов вернуть (1-100, по умолчанию 20).
    Возвращает id диалога, участников, последнее сообщение, флаги и счётчики непрочитанных.
    Для чтения переписки используй get_conversation_messages(conversation_id=...).
    """
    try:
        _require_env()
        uid = _user_id()
        limit = max(1, min(int(limit or 20), 100))
        data = _call_api(
            "core_message_get_conversations",
            {"userid": uid, "limitfrom": 0, "limitnum": limit},
        )
        raw_conversations = data.get("conversations") if isinstance(data, dict) else []
        unread_counts: Any = None
        if _has_function("core_message_get_unread_conversation_counts"):
            try:
                unread_counts = _call_api(
                    "core_message_get_unread_conversation_counts",
                    {"userid": uid},
                )
            except MoodleError:
                unread_counts = None
        conversations: list[dict[str, Any]] = []
        for conversation in raw_conversations or []:
            if not isinstance(conversation, dict):
                continue
            members = [
                {
                    "id": _to_int(member.get("id")),
                    "fullname": member.get("fullname") or "",
                }
                for member in conversation.get("members") or []
                if isinstance(member, dict)
            ]
            member_names = {member["id"]: member["fullname"] for member in members}
            messages = [m for m in conversation.get("messages") or [] if isinstance(m, dict)]
            last_message = max(
                messages,
                key=lambda m: _to_int(m.get("timecreated")),
                default=None,
            )
            title = str(conversation.get("name") or "").strip()
            if not title:
                other_names = [
                    member["fullname"]
                    for member in members
                    if member["id"] != uid and member.get("fullname")
                ]
                title = ", ".join(other_names) if other_names else (
                    "Избранное (заметки себе)" if _to_int(conversation.get("type")) == 3 else ""
                )
            entry: dict[str, Any] = {
                "conversation_id": _to_int(conversation.get("id")),
                "type": _to_int(conversation.get("type")),
                "name": title,
                "members": members,
                "member_count": _to_int(conversation.get("membercount")) or len(members),
                "is_favourite": bool(conversation.get("isfavourite")),
                "is_muted": bool(conversation.get("ismuted")),
                "is_read": conversation.get("isread"),
                "unread_count": conversation.get("unreadcount"),
            }
            if last_message:
                author_id = _to_int(last_message.get("useridfrom"))
                entry["last_message"] = {
                    "id": _to_int(last_message.get("id")),
                    "author_id": author_id,
                    "author": member_names.get(author_id, ""),
                    "created_at": _fmt_ts(last_message.get("timecreated")),
                    "text": _short(_clean_text(last_message.get("text") or ""), 500),
                }
            conversations.append(entry)
        return _json_out(
            {
                "ok": True,
                "userid": uid,
                "unread_conversation_counts": unread_counts,
                "count": len(conversations),
                "conversations": conversations,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


@mcp.tool()
def get_conversation_messages(
    conversation_id: int,
    limit: int = 50,
    newest_first: bool = False,
) -> str:
    """Прочитать сообщения диалога Moodle по conversation_id (только чтение).

    conversation_id берётся из list_conversations.
    limit - сколько сообщений вернуть (1-100, по умолчанию 50).
    newest_first=False - сначала старые, True - сначала новые.
    Статус прочтения сообщений не меняется.
    """
    try:
        _require_env()
        uid = _user_id()
        limit = max(1, min(int(limit or 50), 100))
        data = _call_api(
            "core_message_get_conversation_messages",
            {
                "currentuserid": uid,
                "convid": int(conversation_id),
                "limitfrom": 0,
                "limitnum": limit,
                "newest": bool(newest_first),
            },
        )
        raw_members = data.get("members") if isinstance(data, dict) else []
        members = [
            {
                "id": _to_int(member.get("id")),
                "fullname": member.get("fullname") or "",
            }
            for member in raw_members or []
            if isinstance(member, dict)
        ]
        member_names = {member["id"]: member["fullname"] for member in members}
        raw_messages = data.get("messages") if isinstance(data, dict) else []
        messages: list[dict[str, Any]] = []
        for message in raw_messages or []:
            if not isinstance(message, dict):
                continue
            author_id = _to_int(message.get("useridfrom"))
            messages.append(
                {
                    "id": _to_int(message.get("id")),
                    "author_id": author_id,
                    "author": member_names.get(author_id, ""),
                    "created_at": _fmt_ts(message.get("timecreated")),
                    "text": _short(_clean_text(message.get("text") or ""), 4000),
                }
            )
        return _json_out(
            {
                "ok": True,
                "conversation_id": _to_int(data.get("id") if isinstance(data, dict) else 0) or int(conversation_id),
                "members": members,
                "count": len(messages),
                "newest_first": bool(newest_first),
                "messages": messages,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _error_json(exc)


def _cli() -> None:
    if "--check" in sys.argv or "--whoami" in sys.argv:
        try:
            _require_env()
            info = _get_site_info()
            print(
                _json_out(
                    {
                        "ok": True,
                        "site": info.get("sitename"),
                        "username": info.get("username"),
                        "fullname": info.get("fullname"),
                        "userid": info.get("userid"),
                        "release": info.get("release"),
                        "functions_count": len(info.get("functions") or []),
                    }
                )
            )
        except Exception as exc:  # noqa: BLE001
            print(_error_json(exc))
            sys.exit(1)
        return
    if "--build-index" in sys.argv:
        try:
            started = time.time()
            result = _build_index()
            result["elapsed_seconds"] = round(time.time() - started, 1)
            print(_json_out(result))
        except Exception as exc:  # noqa: BLE001
            print(_error_json(exc))
            sys.exit(1)
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    _cli()
