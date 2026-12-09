"""
Automatic enrollment for a Sproochentest session that has just opened.

Called by checker.py with the already logged-in requests session. The MyINL
registration page is a plain server-rendered Odoo form, so we:

  1. follow the "Register" control of the session row,
  2. upload the identity document through any file-upload form on the page
     (the site submits those forms as soon as a file is chosen),
  3. fill place of birth, country of birth and citizenship, tick the
     consent checkbox(es) and press the submit button ("Enroll"),
  4. confirm that the registration appears in "My exam selection".

Paid options are never ticked. If the form contains a required field we do
not recognise, we stop before submitting and report it instead of guessing,
because the site says submitted data cannot be changed afterwards.

Every page we see is saved, encrypted to recon/claude_pub.pem, so failures
can be debugged without exposing personal data in this public repo.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
BASE_URL = os.environ.get("INL_BASE_URL") or "https://myinl.inll.lu"

BIRTH_CITY = os.environ.get("BIRTH_CITY") or "Moscow"
BIRTH_COUNTRY_RE = re.compile(r"russian federation|russie|russland|^russia", re.I)
CITIZENSHIP_RE = re.compile(r"^isra[eë]l", re.I)

DOCS = {
    "passport": ROOT / "docs" / "passport.pdf.enc",
    "residence": ROOT / "docs" / "residence_permit.pdf.enc",
}

F_CITY = re.compile(
    r"(birth|naissance|gebuert|geburt)\W*(city|place|town|lieu|ville|uert|ort)|"
    r"(city|place|town|lieu|ville)\W*(of\W*)?(birth|de naissance)|birthplace|place_of_birth|birth_city",
    re.I,
)
F_COUNTRY = re.compile(
    r"(country|pays|land)\W*(of\W*)?(birth|de naissance|naissance)|"
    r"(birth|naissance)\W*(country|pays)|birth_country|country_of_birth",
    re.I,
)
F_CITIZEN = re.compile(r"citizenship|nationalit|staatsangeh|nationality", re.I)
F_CONSENT = re.compile(
    r"agree|accept|consent|certif|confirm|declare|terms|conditions|j['’]accepte|"
    r"d[ée]clare|conform|gdpr|rgpd|privacy|données",
    re.I,
)
SUBMIT_RE = re.compile(r"enrol|register|inscri|s['’]inscrire|valider|confirm|submit|aschreiwen", re.I)
REGISTER_RE = re.compile(r"\bregister\b|enrol|inscri|aschreiwen|s['’]inscrire|\bselect\b", re.I)
DOC_PASSPORT_RE = re.compile(r"passport|passeport|identit|pi[eè]ce|\bid\b|document", re.I)
DOC_RESIDENCE_RE = re.compile(r"residen|s[ée]jour|titre|permit", re.I)


class EnrollError(Exception):
    pass


@dataclass
class Trace:
    pages: list[tuple[str, str]] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    def page(self, name: str, html: str) -> None:
        self.pages.append((f"{len(self.pages):02d}_{name}.html", html))

    def step(self, text: str) -> None:
        print("[enroll]", text)
        self.steps.append(text)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def decrypt_doc(kind: str) -> tuple[str, bytes] | None:
    path = DOCS.get(kind)
    key = os.environ.get("DOC_KEY")
    if not path or not path.exists() or not key:
        return None
    out = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-in", str(path), "-pass", "env:DOC_KEY"],
        capture_output=True,
        check=True,
    ).stdout
    name = "Koval_Dmitry_passport.pdf" if kind == "passport" else "Koval_Dmitry_titre_de_sejour.pdf"
    return name, out


def describe(el, soup) -> tuple[str, str]:
    """(strong, weak) text identifying a control: label/name/id/placeholder, then nearby text."""
    bits = [el.get("name") or "", el.get("id") or "", el.get("placeholder") or "", el.get("aria-label") or ""]
    if el.get("id"):
        lab = soup.find("label", {"for": el["id"]})
        if lab:
            bits.append(lab.get_text(" ", strip=True))
    parent_label = el.find_parent("label")
    if parent_label:
        bits.append(parent_label.get_text(" ", strip=True))
    strong = " | ".join(b for b in bits if b)
    box = el.find_parent(["div", "td", "li", "p"])
    weak = box.get_text(" ", strip=True)[:200] if box else ""
    return strong, weak


def kind_of(el, soup) -> tuple[str | None, str]:
    """Which of our fields this control is: 'city', 'country', 'citizen', 'consent' or None."""
    strong, weak = describe(el, soup)
    for text in (strong, weak):
        if not text:
            continue
        if F_CITY.search(text):
            return "city", text
        if F_COUNTRY.search(text):
            return "country", text
        if F_CITIZEN.search(text):
            return "citizen", text
        if F_CONSENT.search(text):
            return "consent", text
    return None, strong or weak


def form_payload(form) -> list[tuple[str, str]]:
    """Current values of all successful controls of a form (like a browser would send)."""
    data: list[tuple[str, str]] = []
    for el in form.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        if not name or el.has_attr("disabled"):
            continue
        if el.name == "input":
            t = (el.get("type") or "text").lower()
            if t in ("submit", "button", "image", "reset", "file"):
                continue
            if t in ("checkbox", "radio"):
                if el.has_attr("checked"):
                    data.append((name, el.get("value", "on")))
                continue
            data.append((name, el.get("value", "")))
        elif el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            if opt is not None:
                data.append((name, opt.get("value", opt.get_text(strip=True))))
        else:
            data.append((name, el.get_text()))
    return data


def set_value(data: list[tuple[str, str]], name: str, value: str) -> None:
    for i, (k, _) in enumerate(data):
        if k == name:
            data[i] = (k, value)
            return
    data.append((name, value))


def pick_option(select, pattern: re.Pattern) -> str | None:
    for opt in select.find_all("option"):
        text = opt.get_text(" ", strip=True)
        if pattern.search(text):
            return opt.get("value", text)
    return None


def submit_control(form):
    for el in form.find_all(["button", "input"]):
        t = (el.get("type") or ("submit" if el.name == "button" else "")).lower()
        if t != "submit":
            continue
        text = el.get_text(" ", strip=True) if el.name == "button" else el.get("value", "")
        if SUBMIT_RE.search(text) or SUBMIT_RE.search(el.get("name", "")):
            return el
    return None


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
def open_registration(s, page_html: str, code: str, trace: Trace):
    soup = BeautifulSoup(page_html, "html.parser")
    node = soup.find(string=lambda t: t and code.split("(")[0] in t)
    if node is None:
        raise EnrollError(f"не нашёл строку сессии {code}")
    row = node.find_parent("tr") or node.parent
    # a link?
    for a in row.find_all("a", href=True):
        if REGISTER_RE.search(a.get_text(" ")) or REGISTER_RE.search(a["href"]):
            url = urljoin(BASE_URL, a["href"])
            trace.step(f"переход по ссылке записи {a['href']}")
            return s.get(url, timeout=30)
    # a form with a button?
    for f in row.find_all("form"):
        btn = submit_control(f) or f.find(["button", "input"], attrs={"type": "submit"})
        data = form_payload(f)
        if btn is not None and btn.get("name"):
            data.append((btn["name"], btn.get("value", "")))
        url = urljoin(BASE_URL, f.get("action") or "")
        trace.step(f"отправка формы выбора сессии {f.get('action')}")
        if (f.get("method") or "get").lower() == "post":
            return s.post(url, data=data, timeout=30)
        return s.get(url, params=data, timeout=30)
    # a button carrying a data-url / data-href?
    for el in row.find_all(attrs={"data-url": True}) + row.find_all(attrs={"data-href": True}):
        url = urljoin(BASE_URL, el.get("data-url") or el.get("data-href"))
        trace.step(f"переход по data-url {url}")
        return s.get(url, timeout=30)
    raise EnrollError("в строке сессии нет ссылки/кнопки записи")


def upload_documents(s, resp, trace: Trace):
    for _ in range(3):  # at most 3 upload forms
        soup = BeautifulSoup(resp.text, "html.parser")
        target = None
        for f in soup.find_all("form"):
            fi = f.find("input", attrs={"type": "file"})
            if fi is None:
                continue
            # already uploaded? (a link/filename shown next to the input)
            strong, weak = describe(fi, soup)
            target = (f, fi, strong + " | " + weak)
            break
        if target is None:
            return resp
        f, fi, ctx = target
        kind = "residence" if DOC_RESIDENCE_RE.search(ctx) and not re.search(r"passport|passeport", ctx, re.I) else "passport"
        doc = decrypt_doc(kind) or decrypt_doc("passport")
        if doc is None:
            raise EnrollError("нужен документ, но он не загружен в бота (нет DOC_KEY или файла)")
        data = form_payload(f)
        btn = submit_control(f)
        if btn is not None and btn.get("name"):
            data.append((btn["name"], btn.get("value", "")))
        url = urljoin(resp.url, f.get("action") or resp.url)
        trace.step(f"загружаю документ ({kind}) в поле '{fi.get('name')}' → {f.get('action')}")
        resp = s.post(
            url,
            data=data,
            files={fi.get("name") or "file": (doc[0], io.BytesIO(doc[1]), "application/pdf")},
            timeout=60,
        )
        trace.page("after_upload", resp.text)
        # stop if the same upload form is still asking (avoid loops)
        new_soup = BeautifulSoup(resp.text, "html.parser")
        if not any(ff.find("input", attrs={"type": "file"}) for ff in new_soup.find_all("form")):
            return resp
        if re.search(re.escape(doc[0]), resp.text) or re.search(r"\.pdf", resp.text, re.I):
            return resp
    return resp


def fill_and_submit(s, resp, trace: Trace):
    soup = BeautifulSoup(resp.text, "html.parser")
    forms = [f for f in soup.find_all("form") if submit_control(f) is not None and not f.find("input", attrs={"type": "file"})]
    if not forms:
        if re.search(r"already registered|déjà inscrit", resp.text, re.I):
            raise EnrollError("сайт пишет, что вы уже записаны на этот экзамен")
        raise EnrollError("не нашёл форму с кнопкой Enroll")
    form = max(forms, key=lambda f: len(f.find_all(["input", "select"])))
    data = form_payload(form)
    filled, problems = [], []

    for el in form.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        if not name or el.has_attr("disabled"):
            continue
        t = (el.get("type") or "").lower()
        if el.name == "input" and t in ("hidden", "submit", "button", "file"):
            continue
        kind, desc = kind_of(el, soup)
        classes = " ".join(el.get("class", []))

        if el.name == "select":
            if kind == "country":
                v = pick_option(el, BIRTH_COUNTRY_RE)
                if v:
                    set_value(data, name, v)
                    filled.append("страна рождения")
                else:
                    problems.append("нет 'Russian Federation' в списке стран")
            elif kind == "citizen":
                v = pick_option(el, CITIZENSHIP_RE)
                if v:
                    set_value(data, name, v)
                    filled.append("гражданство")
                else:
                    problems.append("нет 'Israel' в списке гражданств")
            elif el.has_attr("required") and not dict(data).get(name):
                problems.append(f"обязательный список без значения: {desc[:80]}")
        elif el.name == "input" and t == "checkbox":
            if "price" in classes:
                continue  # paid options: never tick
            if kind == "consent" or el.has_attr("required"):
                set_value(data, name, el.get("value", "on"))
                filled.append("галочка согласия")
        elif el.name == "input" and t == "radio":
            if el.has_attr("required") and not any(k == name for k, _ in data):
                problems.append(f"обязательный выбор (radio) без значения: {desc[:80]}")
        else:  # text-like inputs and textarea
            current = dict(data).get(name, "")
            if kind == "city":
                set_value(data, name, BIRTH_CITY)
                filled.append("город рождения")
            elif kind == "country":
                set_value(data, name, "Russian Federation")
                filled.append("страна рождения (текст)")
            elif kind == "citizen":
                set_value(data, name, "Israel")
                filled.append("гражданство (текст)")
            elif el.has_attr("required") and not current:
                problems.append(f"обязательное поле без значения: {desc[:80]}")

    trace.step("заполнено: " + (", ".join(filled) or "ничего"))
    if problems:
        raise EnrollError("остановился до отправки — " + "; ".join(problems))

    btn = submit_control(form)
    if btn is not None and btn.get("name"):
        data.append((btn["name"], btn.get("value", "")))
    url = urljoin(resp.url, form.get("action") or resp.url)
    trace.step(f"нажимаю '{btn.get_text(' ', strip=True) if btn.name == 'button' else btn.get('value')}' → {form.get('action')}")
    method = (form.get("method") or "post").lower()
    if (form.get("enctype") or "").lower() == "multipart/form-data":
        out = s.post(url, files=[(k, (None, v)) for k, v in data], timeout=60)
    elif method == "post":
        out = s.post(url, data=data, timeout=60)
    else:
        out = s.get(url, params=data, timeout=60)
    trace.page("after_submit", out.text)
    return out


def verify(s, code: str, trace: Trace) -> bool:
    r = s.get(f"{BASE_URL}/my/exam/selection", timeout=30)
    trace.page("selection", r.text)
    return code.split("(")[0] in r.text


def save_trace(trace: Trace, code: str) -> None:
    pub = ROOT / "recon" / "claude_pub.pem"
    if not pub.exists():
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "recon" / "enroll"
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tgz = Path(tmp) / "t.tgz"
        with tarfile.open(tgz, "w:gz") as tar:
            for name, html in trace.pages + [("steps.txt", "\n".join(trace.steps))]:
                b = html.encode("utf-8")
                info = tarfile.TarInfo(name)
                info.size = len(b)
                tar.addfile(info, io.BytesIO(b))
        key = Path(tmp) / "k"
        key.write_bytes(os.urandom(32))
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-in", str(tgz),
                        "-out", str(out_dir / f"{stamp}.tgz.enc"), "-pass", f"file:{key}"], check=True)
        subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", str(pub), "-in", str(key),
                        "-out", str(out_dir / f"{stamp}.key.enc")], check=True)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def try_enroll(s, page_html: str, code: str) -> tuple[bool, str]:
    """Returns (success, human-readable report in Russian)."""
    trace = Trace()
    trace.page("offer", page_html)
    try:
        resp = open_registration(s, page_html, code, trace)
        trace.page("registration", resp.text)
        resp = upload_documents(s, resp, trace)
        fill_and_submit(s, resp, trace)
        ok = verify(s, code, trace)
        report = "\n".join(trace.steps)
        if not ok:
            report += "\nПосле отправки сессии нет в «My exam selection» — проверьте вручную."
        return ok, report
    except EnrollError as e:
        trace.step(f"ОШИБКА: {e}")
        return False, "\n".join(trace.steps)
    except Exception as e:  # noqa: BLE001
        trace.step(f"СБОЙ: {type(e).__name__}: {e}")
        return False, "\n".join(trace.steps)
    finally:
        try:
            save_trace(trace, code)
        except Exception as e:  # noqa: BLE001
            print("could not save trace:", e)
