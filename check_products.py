#!/usr/bin/env python3
"""
Houdt https://www.yggdrasilmaterias.com in de gaten en stuurt een pushmelding
(via ntfy) bij:
  - een nieuw product
  - een product dat weer op voorraad is (sold-out/coming-soon -> active)
  - een variant van een product die weer beschikbaar is

Gebruikt alleen de standaardbibliotheek van Python; niets te installeren.

Instellingen via omgevingsvariabelen:
  NTFY_TOPIC    je ntfy-topicnaam (verplicht voor meldingen; zonder wordt
                alleen in de console geprint)
  NTFY_SERVER   standaard https://ntfy.sh
  STATE_FILE    standaard state.json
  PRODUCTS_URL  standaard https://www.yggdrasilmaterias.com/products.json
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

STORE_URL = "https://www.yggdrasilmaterias.com"
PRODUCTS_URL = os.environ.get("PRODUCTS_URL", f"{STORE_URL}/products.json")
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()

FAIL_ALERT_AFTER = 8      # na zoveel mislukte checks op rij een waarschuwing (~2 uur bij elk kwartier)
MAX_SEPARATE_MESSAGES = 5  # meer gebeurtenissen dan dit -> één gebundelde melding
HEARTBEAT_DAYS = 7         # houdt een publieke GitHub-repo "actief" zodat de planning niet uitgezet wordt
USER_AGENT = "Mozilla/5.0 (compatible; yggdrasil-product-watcher/1.0)"

STATUS_LABELS = {
    "active": "beschikbaar",
    "sold-out": "uitverkocht",
    "coming-soon": "binnenkort",
}


# ---------------------------------------------------------------- ophalen

def fetch_products():
    req = urllib.request.Request(
        PRODUCTS_URL,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    last_err = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            if not isinstance(data, list):
                raise ValueError(f"verwachtte een lijst, kreeg {type(data).__name__}")
            return data
        except (urllib.error.URLError, ValueError, OSError) as e:
            last_err = e
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Ophalen mislukt na 3 pogingen: {last_err}")


def snapshot(p):
    """Bewaar alleen wat we nodig hebben om veranderingen te zien."""
    images = p.get("images") or []
    image = images[0].get("url") if images and isinstance(images[0], dict) else None
    url = p.get("url") or f"/product/{p.get('permalink', '')}"
    return {
        "name": p.get("name") or "(naamloos product)",
        "status": p.get("status") or "",
        "price": p.get("price"),
        "url": urljoin(STORE_URL + "/", url),
        "image": image,
        "options": {
            str(o["id"]): {"name": o.get("name") or "", "sold_out": bool(o.get("sold_out"))}
            for o in (p.get("options") or [])
            if isinstance(o, dict) and "id" in o
        },
    }


# ---------------------------------------------------------------- vergelijken

def find_events(old, new):
    events = []
    for pid, p in new.items():
        before = old.get(pid)
        if before is None:
            events.append({"kind": "new", "product": p})
        elif p["status"] == "active" and before.get("status") != "active":
            events.append({"kind": "restock", "product": p})
        elif p["status"] == "active":
            old_opts = before.get("options", {})
            back = [
                o["name"] for oid, o in p["options"].items()
                if not o["sold_out"] and old_opts.get(oid, {}).get("sold_out")
            ]
            if back:
                events.append({"kind": "variant", "product": p, "options": back})
    return events


# ---------------------------------------------------------------- melden

def fmt_price(price):
    if isinstance(price, (int, float)):
        return f"${price:,.2f}"
    return ""


def status_label(p):
    return STATUS_LABELS.get(p["status"], p["status"] or "onbekend")


def notify(title, message, click=None, image=None, tags=None, priority=3):
    """Stuur een melding via ntfy (JSON, zodat ook speciale tekens goed gaan)."""
    if not NTFY_TOPIC:
        print(f"[geen NTFY_TOPIC, alleen printen] {title}\n  {message.replace(chr(10), chr(10) + '  ')}")
        return True
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": priority}
    if click:
        payload["click"] = click
    if image:
        payload["attach"] = image
    if tags:
        payload["tags"] = tags
    req = urllib.request.Request(
        NTFY_SERVER,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20):
            pass
        print(f"Melding verstuurd: {title}")
        return True
    except (urllib.error.URLError, OSError) as e:
        print(f"Melding versturen mislukt ({title}): {e}", file=sys.stderr)
        return False


def send_events(events):
    if not events:
        return True

    if len(events) > MAX_SEPARATE_MESSAGES:
        lines = []
        for ev in events:
            p = ev["product"]
            if ev["kind"] == "new":
                lines.append(f"• Nieuw: {p['name']} ({status_label(p)})")
            elif ev["kind"] == "restock":
                lines.append(f"• Weer op voorraad: {p['name']}")
            else:
                lines.append(f"• Variant terug: {p['name']} – {', '.join(ev['options'])}")
        return notify(
            f"{len(events)} wijzigingen in de winkel",
            "\n".join(lines),
            click=f"{STORE_URL}/products",
            tags=["shopping_cart"],
            priority=4,
        )

    ok = True
    for ev in events:
        p = ev["product"]
        price = fmt_price(p["price"])
        if ev["kind"] == "new":
            title = f"Nieuw product: {p['name']}"
            message = " · ".join(x for x in (price, status_label(p)) if x)
            tags, prio = ["new"], (4 if p["status"] == "active" else 3)
        elif ev["kind"] == "restock":
            title = f"Weer op voorraad: {p['name']}"
            message = price or "Nu weer te bestellen"
            tags, prio = ["tada"], 4
        else:
            title = f"Variant terug: {p['name']}"
            message = f"Weer beschikbaar: {', '.join(ev['options'])}" + (f"\n{price}" if price else "")
            tags, prio = ["tada"], 4
        ok &= notify(title, message, click=p["url"], image=p.get("image"), tags=tags, priority=prio)
    return ok


# ---------------------------------------------------------------- status

def load_state():
    if not STATE_FILE.exists():
        return None
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        print(f"state-bestand onleesbaar, begin opnieuw: {e}", file=sys.stderr)
        return None


def save_if_changed(state, before):
    after = json.dumps(state, sort_keys=True, ensure_ascii=False, indent=2)
    if after != before:
        STATE_FILE.write_text(after + "\n", encoding="utf-8")
        print("Status bijgewerkt.")


# ---------------------------------------------------------------- hoofdprogramma

def main():
    state = load_state() or {}
    before = json.dumps(state, sort_keys=True, ensure_ascii=False, indent=2) if state else ""
    first_run = "products" not in state

    try:
        raw = fetch_products()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        state["fail_count"] = state.get("fail_count", 0) + 1
        if state["fail_count"] == FAIL_ALERT_AFTER:
            notify(
                "Productcheck werkt niet",
                f"De winkel was {FAIL_ALERT_AFTER} keer op rij niet bereikbaar.\nLaatste fout: {e}",
                tags=["warning"],
            )
        save_if_changed(state, before)
        return 0  # geen foutstatus: anders mailt GitHub bij elke storing

    current = {str(p["id"]): snapshot(p) for p in raw if isinstance(p, dict) and "id" in p}

    if not current and not first_run and state["products"]:
        # Lege lijst terwijl er eerder producten waren: waarschijnlijk onderhoud.
        # Niets overschrijven, anders lijkt straks alles "nieuw".
        print("Lege productlijst ontvangen; overgeslagen.", file=sys.stderr)
        return 0

    if state.get("fail_count", 0) >= FAIL_ALERT_AFTER:
        notify("Productcheck werkt weer", "De winkel is weer bereikbaar.", tags=["white_check_mark"])
    state["fail_count"] = 0

    if first_run:
        available = sum(1 for p in current.values() if p["status"] == "active")
        notify(
            "Monitoring gestart",
            f"{len(current)} producten gevonden, waarvan {available} beschikbaar. "
            "Je krijgt voortaan een melding bij nieuwe producten en restocks.",
            click=f"{STORE_URL}/products",
            tags=["eyes"],
        )
        state["products"] = current
    else:
        events = find_events(state["products"], current)
        print(f"{len(current)} producten gecontroleerd, {len(events)} wijziging(en).")
        if not send_events(events):
            # Status niet bijwerken, zodat de melding bij de volgende run opnieuw geprobeerd wordt.
            print("Niet alle meldingen zijn verstuurd; volgende keer opnieuw.", file=sys.stderr)
            return 1
        state["products"] = current

    now = datetime.now(timezone.utc)
    last = state.get("last_heartbeat")
    try:
        stale = not last or now - datetime.fromisoformat(last) > timedelta(days=HEARTBEAT_DAYS)
    except ValueError:
        stale = True
    if stale:
        state["last_heartbeat"] = now.isoformat(timespec="seconds")

    save_if_changed(state, before)
    return 0


if __name__ == "__main__":
    sys.exit(main())
