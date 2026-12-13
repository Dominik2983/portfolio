#!/usr/bin/env python3
"""Hlída YouTube kanály a nová videa přidává do public/auto-videos.json.

Spouští se automaticky na GitHubu (viz .github/workflows/update.yml).
Nepotřebuje žádná hesla ani API klíče, používá veřejné RSS kanály YouTube.
"""
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "channels.json"
AUTO = ROOT / "public" / "auto-videos.json"
INDEX = ROOT / "public" / "index.html"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
NS = {
    "a": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}
ID_RE = re.compile(r"(?:youtu\.be/|[?&]v=|shorts/|embed/)([\w-]{11})")


def get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": "CONSENT=YES+1; SOCS=CAI",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def status_no_redirect(url):
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cookie": "CONSENT=YES+1; SOCS=CAI"})
    try:
        with opener.open(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def is_short(video_id):
    """Shorts mají na adrese /shorts/ID kód 200, obyčejná videa se přesměrují."""
    code = status_no_redirect(f"https://www.youtube.com/shorts/{video_id}")
    if code == 200:
        return True
    if code not in (301, 302, 303, 307, 308):
        print(f"  upozornění: neznámý stav {code} u {video_id}, beru jako dlouhé video")
    return False


def resolve_channel_id(url):
    html = get(url).decode("utf-8", "replace")
    patterns = (
        r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"',
        r'"externalId":"(UC[\w-]{22})"',
        r'feeds/videos\.xml\?channel_id=(UC[\w-]{22})',
        r'"channelId":"(UC[\w-]{22})"',
    )
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            return m.group(1)
    raise RuntimeError("nepodařilo se zjistit ID kanálu")


def read_feed(channel_id):
    xml = get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}")
    root = ET.fromstring(xml)
    out = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", namespaces=NS)
        if not vid:
            continue
        out.append({
            "id": vid,
            "title": (e.findtext("a:title", namespaces=NS) or "").strip(),
            "published": e.findtext("a:published", namespaces=NS) or "",
        })
    return out


def ids_from_index():
    """ID videí, která už na webu ručně máte (aby se nepřidala dvakrát)."""
    ids = set()
    if not INDEX.exists():
        return ids
    txt = INDEX.read_text(encoding="utf-8")
    m = re.search(r'<script id="data"[^>]*>(.*?)</script>', txt, re.S)
    if not m:
        return ids
    for v in json.loads(m.group(1)).get("videos", []):
        mm = ID_RE.search(v.get("url", ""))
        if mm:
            ids.add(mm.group(1))
    return ids


def main():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    state = json.loads(AUTO.read_text(encoding="utf-8")) if AUTO.exists() else {}
    state.setdefault("done", [])      # kanály, u kterých už proběhlo první doplnění
    state.setdefault("seen", [])      # videa, která už skript viděl (nikdy je nepřidá znovu)
    state.setdefault("videos", [])    # videa přidaná automaticky
    state.pop("initialized", None)
    before = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)

    seen = set(state["seen"])
    done = set(state["done"])
    on_site = ids_from_index()
    in_list = {v["id"][3:] for v in state["videos"] if v.get("id", "").startswith("yt_")}
    known = seen | in_list | on_site
    hidden = set(cfg.get("skryta_videa", []))

    channels = cfg["kanaly"]
    errors = 0
    new = []
    for ch in channels:
        name = ch.get("tvurce", ch["url"])
        print(f"Kanál {name} ({ch['url']})")
        try:
            cid = ch.get("channel_id") or resolve_channel_id(ch["url"])
            entries = read_feed(cid)
        except Exception as exc:  # noqa: BLE001
            print(f"  CHYBA: {exc}")
            errors += 1
            continue
        print(f"  ve feedu je {len(entries)} videí")

        first_run = ch["url"] not in done
        boundary = None
        if first_run:
            # nejnovější video z tohoto kanálu, které už na webu je
            dates = [e["published"] for e in entries if e["id"] in on_site or e["id"] in in_list]
            boundary = max(dates) if dates else None
            if boundary:
                print(f"  první doplnění: přidám videa novější než {boundary}")
            else:
                print("  UPOZORNĚNÍ: žádné z posledních videí kanálu není na webu, "
                      "nelze určit, odkud doplňovat. Nic nepřidávám, jen si je zapamatuji.")

        for en in sorted(entries, key=lambda x: x["published"]):
            vid = en["id"]
            if vid in hidden or vid in known:
                continue
            seen.add(vid)
            known.add(vid)
            if first_run and (boundary is None or en["published"] <= boundary):
                continue   # starší než nejnovější video na webu: jen zapamatovat
            short = is_short(vid)
            url = (f"https://www.youtube.com/shorts/{vid}" if short
                   else f"https://www.youtube.com/watch?v={vid}")
            print(f"  NOVÉ: {en['title']} ({'short' if short else 'dlouhé'})")
            new.append({
                "id": f"yt_{vid}",
                "cid": ch["tvurce_id"],
                "type": "short" if short else "long",
                "title": en["title"],
                "url": url,
                "thumb": "",
                "published": en["published"],
            })
        done.add(ch["url"])


    if errors == len(channels):
        print("Všechny kanály selhaly, končím s chybou.")
        sys.exit(1)

    state["videos"] = sorted(new + state["videos"], key=lambda v: v.get("published", ""), reverse=True)
    state["seen"] = sorted(seen)
    state["done"] = sorted(done)

    after = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
    if after != before or not AUTO.exists():
        AUTO.write_text(after + "\n", encoding="utf-8")
        print(f"Uloženo. Nových videí: {len(new)}.")
    else:
        print("Nic nového, soubor se nemění.")


if __name__ == "__main__":
    main()
