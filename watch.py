#!/usr/bin/env python3
"""Surveille les visites du Musée Atelier Audemars Piguet et alerte via ntfy.

  python3 watch.py            vérifie et envoie une notification si besoin
  python3 watch.py --dry-run  affiche le message sans rien envoyer ni mémoriser
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ---------- Filtres à adapter ----------
MIN_PLACES = 1     # nombre de places minimum sur un même créneau
DATE_MIN = None    # ex. "2027-02-15" ; None = pas de limite
DATE_MAX = None    # ex. "2027-03-31"
LANGUES = []       # ex. ["Français", "Anglais"] ; [] = toutes
# ---------------------------------------

PRODUCT = "10228249505686"
BASE = "https://maap.shop.secutix.com"
PAGE = f"{BASE}/selection/timeslotpass?productId={PRODUCT}&lang=fr"
STATE = Path(__file__).with_name("state.json")
STATUS = Path(__file__).with_name("status.json")
ALERTE_BLOCAGE = timedelta(hours=2)  # au-delà, on prévient que le bot est aveugle
JOURS = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
MOIS_A_SURVEILLER = 5  # la vente ouvre 90 jours à l'avance


def get(path):
    request = urllib.request.Request(BASE + path, headers={
        "User-Agent": "Mozilla/5.0 (compatible; availability-watcher/1.0)",
        "X-Requested-With": "XMLHttpRequest",
    })
    for attempt in range(3):
        time.sleep(1)  # en rafale, le site renvoie des pages incomplètes
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.read().decode("utf-8")
        except OSError as error:
            # Un refus du site (403, 429...) ne se règle pas en réessayant tout de suite.
            if attempt == 2 or (isinstance(error, urllib.error.HTTPError) and error.code < 500):
                raise
            time.sleep(3)


def open_days(today):
    """Jours qui ont au moins une place, d'après le calendrier."""
    days, seen = [], 0
    for offset in range(MOIS_A_SURVEILLER):
        years, month = divmod(today.month - 1 + offset, 12)
        for item in json.loads(get(
            f"/ajax/selection/timeslotpass/range?productId={PRODUCT}&month={month + 1}"
            f"&year={today.year + years}&requirePerformances=false&visitExtendedInfo=false"
        )):
            seen += 1
            if item["availability"] != "NONE":
                days.append(datetime.strptime(item["performanceDate"], "%d.%m.%Y").date())
    if not seen:
        raise RuntimeError("Calendrier entièrement vide : le site a peut-être changé.")
    return days


def parse_slots(html):
    """Créneaux non complets d'une journée : [(id, heure, langue)]."""
    slots = []
    for block in re.split(r'<li class="(?=timeslot_pass )', html)[1:]:
        if "sold_out" in block.split('"', 1)[0]:
            continue
        slot_id = re.search(r'data-id="(\d+)"', block)
        hour = re.search(r'class="timeslot_time[^>]*>\s*([\d:]+)', block)
        language = re.search(r'class="timeslot_language[^>]*>\s*([^<]+?)\s*<', block)
        if slot_id:
            slots.append((slot_id[1], hour[1] if hour else "?", language[1] if language else "?"))
    return slots


def count_places(slot_id):
    """Nombre maximum de billets réservables, ou None si illisible."""
    for attempt in range(2):
        if attempt:
            time.sleep(5)
        html = get(f"/selection/timeslotpass/rate?productId={PRODUCT}&timeslotId={slot_id}&lang=fr")
        values = []
        for select in re.findall(r'<select id="passFormDatas.*?</select>', html, re.S):
            values += [int(v) for v in re.findall(r'<option value="(\d+)"', select)]
        if values:
            return max(values)
    return None


def find_slots():
    today = date.today()
    found = {}
    for day in open_days(today):
        iso = day.isoformat()
        if (DATE_MIN and iso < DATE_MIN) or (DATE_MAX and iso > DATE_MAX):
            continue
        slots = parse_slots(get(
            f"/ajax/selection/timeslots?year={day.year}&month={day.month}&day={day.day}"
            f"&productId={PRODUCT}&rateInsteadOfTimeslotsTable=false&minQuantity=&lang=fr"
        ))
        for slot_id, hour, language in slots:
            if LANGUES and language != "?" and language not in LANGUES:
                continue
            places = count_places(slot_id)
            # Dans le doute (nombre illisible), on préfère alerter.
            if places is not None and places < MIN_PLACES:
                continue
            found[slot_id] = {"date": iso, "heure": hour, "langue": language, "places": places}
    return found


def describe(slot):
    day = date.fromisoformat(slot["date"])
    n = slot["places"]
    places = "places dispo" if n is None else f"{n} place{'s' if n > 1 else ''}"
    return f"{JOURS[day.weekday()]} {day:%d/%m/%Y} {slot['heure']} - {places} ({slot['langue']})"


def notify(title, message):
    # Publication en JSON : accepte les accents dans le titre.
    request = urllib.request.Request("https://ntfy.sh", data=json.dumps({
        "topic": os.environ["NTFY_TOPIC"], "title": title, "message": message,
        "priority": 5, "tags": ["watch"], "click": PAGE,
    }).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        response.read()


def site_unreachable(error):
    """Blocage temporaire du site (refus, surcharge, coupure réseau)."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (403, 429) or error.code >= 500
    return isinstance(error, OSError)


def save_status(status):
    STATUS.write_text(json.dumps(status, indent=1) + "\n")


def main():
    dry_run = "--dry-run" in sys.argv
    known = json.loads(STATE.read_text()) if STATE.exists() else {}
    status = json.loads(STATUS.read_text()) if STATUS.exists() else {}
    now = datetime.now(timezone.utc)
    try:
        slots = find_slots()
    except Exception as error:
        if dry_run or not site_unreachable(error):
            raise  # vraie panne (site modifié...) : le passage échoue et GitHub prévient par e-mail
        since = datetime.fromisoformat(status.setdefault("bloque_depuis", now.isoformat()))
        print(f"Site inaccessible ({error}), bloqué depuis {since:%d/%m %H:%M} UTC")
        if now - since >= ALERTE_BLOCAGE and not status.get("alerte_envoyee"):
            notify("Bot Audemars Piguet bloqué",
                   f"Le site refuse les vérifications depuis {since:%d/%m %H:%M} UTC ({error}). "
                   "Pas d'alerte de places tant que ça dure ; je te préviens au retour.")
            status["alerte_envoyee"] = True
        save_status(status)
        return
    if status.get("alerte_envoyee") and not dry_run:
        notify("Bot Audemars Piguet rétabli", "Les vérifications ont repris normalement.")
    if not dry_run:
        save_status({})

    new = [slot for slot_id, slot in slots.items() if slot_id not in known]
    print(f"{len(slots)} créneau(x) disponible(s), dont {len(new)} nouveau(x)")
    if new:
        new.sort(key=lambda s: (s["date"], s["heure"]))
        message = "\n".join(map(describe, new[:40]))
        print(message)
        if not dry_run:
            notify(f"Audemars Piguet : {len(new)} créneau(x) libre(s)", message)
    # Mémorisé après l'envoi : si l'envoi échoue, le prochain passage réessaie.
    if not dry_run:
        STATE.write_text(json.dumps(slots, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
