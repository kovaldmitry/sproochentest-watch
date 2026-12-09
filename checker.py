#!/usr/bin/env python3
"""
Sproochentest slot watcher.

Fetches the public MyINL exam page for the Sproochentest, extracts every
session row, compares it with the previous run (state.json) and sends a
Telegram message when something changes:

  * a session becomes open for registration  -> loud alert
  * a new session is published               -> loud alert
  * any other change in a session row        -> silent message
  * the site is unreachable for a while      -> one warning + one "back" message
  * once a day                               -> silent "I'm alive" summary

Environment variables:
  TELEGRAM_BOT_TOKEN   token from @BotFather (if empty, messages are printed)
  TELEGRAM_CHAT_ID     your chat id
  INL_LOGIN            optional: MyINL e-mail, to see the page as a logged-in user
  INL_PASSWORD         optional: MyINL password
  PAGE_URL             optional: override the page to watch
  STATE_FILE           optional: path of the state file (default state.json)
  HTML_FILE            testing only: read HTML from this file instead of the web
  NOW                  testing only: ISO datetime to use as "now"
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, NavigableString

BASE_URL = "https://myinl.inll.lu"
PAGE_URL = os.environ.get("PAGE_URL") or f"{BASE_URL}/exam/offer/sproochentest-8"
STATE_FILE = Path(os.environ.get("STATE_FILE") or "state.json")
TZ = ZoneInfo("Europe/Luxembourg")
HEARTBEAT_HOUR = int(os.environ.get("HEARTBEAT_HOUR") or 9)  # local time
FAILS_BEFORE_WARNING = 3  # consecutive failed checks before we complain

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# Session codes look like "2027-02-23-De2" or "2027-01-12-De (Belval)".
CODE_RE = re.compile(
    r"\b(20\d{2}-\d{2}-\d{2}-[A-Za-zÀ-ÿ]+\d*)(\s*\([^)]{1,20}\))?"
)

CLOSED_RE = re.compile(
    r"registration closed|\bclosed\b|clôtur|\bfermée?s?\b|\bcomplete?\b|\bfull\b|"
    r"sold out|ausgebucht|geschlossen|zougemaach|keng plaz|already registered|"
    r"déjà inscrit|no (more )?(seats|places)|\b0 (places?|seats?)\b|waiting list|"
    r"liste d'attente",
    re.IGNORECASE,
)
OPEN_RE = re.compile(
    r"\bregister\b|s['’]inscrire|\binscrire\b|aschreiwen|umellen|anmelden|"
    r"\bsign in\b|\bse connecter\b|\bselect\b|sélectionner|\bchoose\b|choisir|"
    r"places? (disponibles?|libres?)|seats? available|\bbook\b|réserver",
    re.IGNORECASE,
)

SKIP_TAGS = {"script", "style", "option", "select", "noscript", "head", "title"}


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en,fr;q=0.8"})
    return s


def login(s: requests.Session, user: str, password: str) -> bool:
    """Standard Odoo login form. Returns True if we end up logged in."""
    r = s.get(f"{BASE_URL}/web/login", timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    token = soup.find("input", {"name": "csrf_token"})
    data = {
        "login": user,
        "password": password,
        "redirect": "/exam/offer/sproochentest-8",
    }
    if token and token.get("value"):
        data["csrf_token"] = token["value"]
    r = s.post(f"{BASE_URL}/web/login", data=data, timeout=30)
    r.raise_for_status()
    logged_in = "/web/session/logout" in r.text and "/web/login" not in r.url
    return logged_in


def fetch_page() -> tuple[str, str, requests.Session]:
    """Returns (html, mode, session) where mode is 'login' or 'anon'."""
    if os.environ.get("HTML_FILE"):
        return Path(os.environ["HTML_FILE"]).read_text(encoding="utf-8"), os.environ.get(
            "TEST_MODE", "anon"
        ), make_session()

    s = make_session()
    mode = "anon"
    user, pwd = os.environ.get("INL_LOGIN"), os.environ.get("INL_PASSWORD")
    if user and pwd:
        try:
            if login(s, user, pwd):
                mode = "login"
            else:
                print("Login failed, falling back to anonymous view")
                s = make_session()
        except requests.RequestException as e:
            print(f"Login error ({e}), falling back to anonymous view")
            s = make_session()

    r = s.get(PAGE_URL, timeout=30)
    r.raise_for_status()
    return r.text, mode, s


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def codes_in(text: str) -> set[str]:
    return {m.group(1) + (m.group(2) or "").replace(" ", "") for m in CODE_RE.finditer(text)}


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def classify(row) -> str:
    row_text = clean(row.get_text(" "))
    if CLOSED_RE.search(row_text):
        return "closed"
    actions = clean(
        " ".join(
            el.get_text(" ")
            for el in row.select("a, button, .btn, .badge, input[type=submit]")
        )
        + " "
        + " ".join(
            el.get("value", "") for el in row.select("input[type=submit], input[type=button]")
        )
    )
    if actions and OPEN_RE.search(actions):
        return "open"
    if not actions and OPEN_RE.search(row_text):
        return "open"
    return "unknown"


def parse_sessions(page_html: str) -> dict[str, dict]:
    soup = BeautifulSoup(page_html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    sessions: dict[str, dict] = {}
    for node in soup.find_all(string=CODE_RE):
        if not isinstance(node, NavigableString):
            continue
        if any(p.name in SKIP_TAGS for p in node.parents if p.name):
            continue
        node_codes = codes_in(str(node))
        if len(node_codes) != 1:
            continue
        key = next(iter(node_codes))
        if key in sessions:
            continue

        # Climb to the biggest element that still contains only this session:
        # that is the table row / card of this session.
        row = node.parent
        while (
            row.parent is not None
            and row.parent.name not in ("body", "html", "[document]")
            and len(codes_in(row.parent.get_text(" "))) <= 1
        ):
            row = row.parent

        text = clean(row.get_text(" "))
        sessions[key] = {"text": text[:400], "status": classify(row)}
    return sessions


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def send(text: str, silent: bool = False) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(("[silent] " if silent else "[LOUD] ") + text + "\n")
        return
    for chunk in split_message(text):
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_notification": silent,
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        if r.status_code != 200:
            print(f"Telegram error {r.status_code}: {r.text}")


def split_message(text: str, limit: int = 3900) -> list[str]:
    parts, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            parts.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        parts.append(current)
    return parts


def esc(s: str) -> str:
    return html.escape(s, quote=False)


ICON = {"open": "🟢", "closed": "🔴", "unknown": "⚪️"}
LABEL = {"open": "открыта запись", "closed": "закрыто", "unknown": "статус неясен"}


def line(key: str, info: dict) -> str:
    return f"{ICON[info['status']]} <b>{esc(key)}</b> — {LABEL[info['status']]}"


def open_list(sessions: dict) -> str:
    opened = [k for k, v in sorted(sessions.items()) if v["status"] == "open"]
    if not opened:
        return "Открытых сессий нет."
    return "Открыта запись:\n" + "\n".join(f"🟢 {esc(k)}" for k in opened)


LINK = f'\n\n👉 <a href="{PAGE_URL}">Открыть страницу записи</a>'
SELECTION_LINK = f'\n\n👉 <a href="{BASE_URL}/my/exam/selection">Открыть My exam selection</a>'


# --------------------------------------------------------------------------- #
# Main logic
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def save_state(state: dict) -> None:
    new = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if not STATE_FILE.exists() or STATE_FILE.read_text(encoding="utf-8") != new:
        STATE_FILE.write_text(new, encoding="utf-8")


def now_local() -> datetime:
    if os.environ.get("NOW"):
        return datetime.fromisoformat(os.environ["NOW"]).replace(tzinfo=TZ)
    return datetime.now(TZ)


def diff_and_notify(old: dict, new: dict) -> None:
    loud, quiet = [], []

    for key in sorted(new):
        n = new[key]
        o = old.get(key)
        if o is None:
            msg = f"🆕 Новая сессия: {line(key, n)}\n<i>{esc(n['text'])}</i>"
            (loud if n["status"] != "closed" else quiet).append(msg)
        elif o["status"] != n["status"]:
            msg = (
                f"{line(key, n)}\nбыло: {LABEL[o['status']]}\n<i>{esc(n['text'])}</i>"
            )
            (loud if n["status"] == "open" else quiet).append(msg)
        elif o["text"] != n["text"]:
            quiet.append(
                f"✏️ Изменилась строка {esc(key)}:\nбыло: <i>{esc(o['text'])}</i>\n"
                f"стало: <i>{esc(n['text'])}</i>"
            )

    for key in sorted(set(old) - set(new)):
        quiet.append(f"➖ Сессия исчезла со страницы: {esc(key)}")

    if loud:
        send("🔔 <b>Sproochentest: есть изменения!</b>\n\n" + "\n\n".join(loud) + LINK)
    if quiet:
        send("ℹ️ Sproochentest, мелкие изменения:\n\n" + "\n\n".join(quiet) + LINK, silent=True)


def auto_enroll(state: dict, old: dict, new: dict, page_html: str, http) -> None:
    """Enroll automatically in the first session that has just become open."""
    if os.environ.get("AUTO_ENROLL", "1") != "1" or state.get("enrolled"):
        return
    attempted = state.setdefault("enroll_attempts", [])
    for key in sorted(new):
        if new[key]["status"] != "open" or old.get(key, {}).get("status") == "open":
            continue
        if key in attempted:
            continue
        attempted.append(key)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from enroll import try_enroll  # local import: only needed here

        ok, report = try_enroll(http, page_html, key)
        if ok:
            state["enrolled"] = key
            send(
                f"✅ <b>Записал на {esc(key)}!</b>\n\n<i>{esc(report)}</i>\n\n"
                "Теперь оплатите взнос в «My exam selection» до указанного срока, "
                "иначе запись аннулируют." + SELECTION_LINK
            )
        else:
            send(
                f"❌ <b>Не смог записать на {esc(key)} автоматически.</b> Записывайтесь вручную, быстро!"
                f"\n\n<i>{esc(report)}</i>" + LINK
            )
        return  # one attempt per run


def main() -> int:
    state = load_state()
    now = now_local()

    try:
        page_html, mode, http = fetch_page()
        sessions = parse_sessions(page_html)
        if not sessions:
            raise RuntimeError("на странице не найдено ни одной сессии (изменилась вёрстка?)")
    except Exception as e:  # noqa: BLE001 - we want to survive anything
        fails = state.get("fails", 0) + 1
        state["fails"] = fails
        print(f"Check failed ({fails} in a row): {e}")
        if fails == FAILS_BEFORE_WARNING:
            send(f"⚠️ Бот не может проверить страницу уже {fails} раза подряд.\nОшибка: {esc(str(e))}")
        save_state(state)
        return 0

    if state.get("fails", 0) >= FAILS_BEFORE_WARNING:
        send("✅ Страница снова доступна, проверки идут.", silent=True)
    state["fails"] = 0

    old = state.get("sessions")
    if old is None:
        send(
            "🤖 Бот запущен. Проверяю страницу Sproochentest каждые ~15 минут.\n"
            f"Режим: {'с логином' if mode == 'login' else 'без логина'}. "
            f"Сессий на странице: {len(sessions)}.\n\n" + open_list(sessions) + LINK
        )
    elif state.get("mode") != mode:
        send(
            f"ℹ️ Режим просмотра сменился ({state.get('mode')} → {mode}), "
            "запомнил страницу заново.\n\n" + open_list(sessions) + LINK,
            silent=True,
        )
    else:
        diff_and_notify(old, sessions)
        if mode == "login":
            try:
                auto_enroll(state, old, sessions, page_html, http)
            except Exception as e:  # noqa: BLE001
                send(f"❌ Сбой автозаписи: {esc(str(e))}" + LINK)

    state["sessions"] = sessions
    state["mode"] = mode

    today = now.date().isoformat()
    if now.hour >= HEARTBEAT_HOUR and state.get("last_heartbeat") != today:
        if old is not None:
            send("☀️ Бот работает.\n\n" + open_list(sessions), silent=True)
        state["last_heartbeat"] = today

    save_state(state)
    print(f"OK: {len(sessions)} sessions, mode={mode}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
