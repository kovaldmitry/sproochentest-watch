#!/usr/bin/env python3
"""
One-off, read-only reconnaissance of the MyINL registration flow.

Logs in, fetches a few account pages with GET only (never submits a form,
never follows "register"/"enroll" links), and writes the raw HTML plus a
summary of every form and every registration-like link into recon/out/.
The workflow then encrypts that folder so only the holder of the private
key can read it (the repo is public).
"""

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checker import BASE_URL, login, make_session  # noqa: E402

from bs4 import BeautifulSoup  # noqa: E402

OUT = Path(__file__).resolve().parent / "out"
OUT.mkdir(exist_ok=True)

PAGES = [
    "/exam/offer/sproochentest-8",
    "/exam/offer",
    "/my",
    "/my/exam",
    "/my/exam/selection",
    "/my/exam/registrations",
]
SAFE_FOLLOW = re.compile(r"^/my/exam/registrations?/[\w-]+/?$")
ACTION_WORDS = re.compile(r"regist|enrol|inscri|select|cart|confirm|submit|pay", re.I)


def summarize(url: str, html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    forms = []
    for f in soup.find_all("form"):
        fields = []
        for el in f.find_all(["input", "select", "textarea", "button"]):
            item = {
                "tag": el.name,
                "type": el.get("type"),
                "name": el.get("name"),
                "id": el.get("id"),
                "required": el.has_attr("required"),
            }
            if el.name == "input" and el.get("type") not in ("hidden", "password"):
                item["value"] = el.get("value")
            if el.name == "select":
                opts = el.find_all("option")
                item["options_count"] = len(opts)
                item["options_sample"] = [
                    (o.get("value"), o.get_text(strip=True)) for o in opts[:5]
                ]
            if el.name == "button":
                item["text"] = el.get_text(" ", strip=True)
            label = soup.find("label", {"for": el.get("id")}) if el.get("id") else None
            if label:
                item["label"] = label.get_text(" ", strip=True)
            fields.append(item)
        forms.append(
            {"action": f.get("action"), "method": f.get("method"), "fields": fields}
        )
    links = sorted(
        {
            a["href"]
            for a in soup.find_all("a", href=True)
            if ACTION_WORDS.search(a["href"]) or ACTION_WORDS.search(a.get_text(" "))
        }
    )
    scripts = sorted({s["src"] for s in soup.find_all("script", src=True)})
    return {"url": url, "forms": forms, "action_links": links, "scripts": scripts}


def main() -> None:
    s = make_session()
    ok = login(s, os.environ["INL_LOGIN"], os.environ["INL_PASSWORD"])
    report = {"logged_in": ok, "pages": []}
    queue = list(PAGES)
    seen = set()
    while queue and len(seen) < 20:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        r = s.get(urljoin(BASE_URL, path), timeout=30)
        name = re.sub(r"[^\w]+", "_", path).strip("_") or "root"
        (OUT / f"{name}.html").write_text(r.text, encoding="utf-8")
        summary = summarize(path, r.text)
        summary["status"] = r.status_code
        summary["final_url"] = r.url
        report["pages"].append(summary)
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.find_all("a", href=True):
            p = urlparse(urljoin(BASE_URL, a["href"]))
            if p.netloc == urlparse(BASE_URL).netloc and SAFE_FOLLOW.match(p.path):
                queue.append(p.path)
    (OUT / "summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"logged_in={ok}, pages={len(report['pages'])}")


if __name__ == "__main__":
    main()
