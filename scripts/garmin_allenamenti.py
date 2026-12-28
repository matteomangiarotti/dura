#!/usr/bin/env python3
"""
garmin_allenamenti.py — mette su Garmin le sedute con variazioni di ritmo
─────────────────────────────────────────────────────────────────────────
Legge il "Dettaglio" delle prossime sedute del piano, lo trasforma in un
allenamento guidato (riscaldamento, ripetute, recuperi, ritmi) e lo mette nel
calendario di Garmin Connect: l'orologio lo riceve alla sincronizzazione.

Tocca solo gli allenamenti creati da qui: hanno una firma nella descrizione,
[dura:<data>:<impronta>]. Se la seduta cambia nel calendario viene rifatta; le
settimane passate vengono cancellate da sole (le corse fatte restano).

Una seduta che non si legge con certezza non viene mandata: la durata calcolata
deve tornare con quella scritta nel piano.
"""

import hashlib
import json
import logging
import re
from datetime import date, timedelta

log = logging.getLogger(__name__)

GIORNI = 1  # quanti giorni avanti preparare, oltre a oggi
# Il nome comincia con la data (2026/12/28 5 x 1,2 km): in elenco restano in ordine.
NOME = re.compile(r"\d{4}/\d{2}/\d{2} |Dura ")
FIRMA = re.compile(r"\[dura:(\d{4}-\d{2}-\d{2}):([0-9a-f]{10})\]")

_DIST = r"\d+(?:,\d+)?\s*(?:km|m)\b"
_TEMPO = r"\d+'(?:\d{2}\")?|\d+\""
_PASSO = r"(\d):(\d\d)–(\d):(\d\d)"


class NonLetto(Exception):
    """Il testo della seduta non si interpreta con certezza."""


# ── LETTURA DEL PIANO ────────────────────────────────────────────────────────

def _misura(testo):
    """'1,2 km' -> ('m', 1200); 1'15" -> ('s', 75)"""
    testo = testo.strip()
    m = re.fullmatch(r"(\d+(?:,\d+)?)\s*(km|m)", testo)
    if m:
        v = float(m.group(1).replace(",", "."))
        return "m", round(v * 1000) if m.group(2) == "km" else round(v)
    m = re.fullmatch(r"(\d+)'(?:(\d{2})\")?", testo)
    if m:
        return "s", int(m.group(1)) * 60 + int(m.group(2) or 0)
    m = re.fullmatch(r"(\d+)\"", testo)
    if m:
        return "s", int(m.group(1))
    raise NonLetto(f"misura {testo!r}")


def _passo(g):
    a, b = int(g[0]) * 60 + int(g[1]), int(g[2]) * 60 + int(g[3])
    return min(a, b), max(a, b)


def _passaggio(tipo, misura, passo=None):
    return {"tipo": tipo, "fine": _misura(misura), "passo": passo}


def _recuperi(testo, tratti):
    """Recuperi fra i tratti di un fartlek: uno in meno dei tratti."""
    n = len(tratti) - 1
    m = re.search(r"Recuperi ([^.]*)", testo)
    if not m:
        return [None] * n
    r = m.group(1).strip()
    T = rf"({_TEMPO})"
    if re.fullmatch(rf"{T} jog", r):
        return [re.match(T, r).group(1)] * n
    m = re.fullmatch(rf"{T} jog, {T} tra i due giri", r)
    if m and len(tratti) % 2 == 0:
        return [m.group(2) if i == len(tratti) // 2 - 1 else m.group(1) for i in range(n)]
    m = re.fullmatch(rf"{T} fino al (\d+'), poi {T}", r)
    if m:
        fine = _misura(m.group(2))
        dove = [i for i, t in enumerate(tratti) if t["fine"] == fine]
        if len(dove) == 1:
            return [m.group(1) if i <= dove[0] else m.group(3) for i in range(n)]
    lista = re.findall(T, r)
    if len(lista) == n and re.fullmatch(rf"{T}(?:, {T})*(?: jog)?", r):
        return lista
    raise NonLetto(f"recuperi {r!r}")


def leggi_dettaglio(testo):
    """Testo del Dettaglio -> passaggi. I gruppi sono {'volte': n, 'passi': [...]}."""
    passi, pos = [], 0
    qualunque = re.compile(
        rf"(?P<wu>{_DIST}) risc\."
        rf"|(?P<cd>{_DIST}) defat\."
        rf"|(?P<volte>\d+) x \((?P<d>{_DIST}|{_TEMPO})(?P<eti>[^+()]*?(?:\([^()]*\))?[^+()]*?)"
        rf"(?: a (?P<p>\d:\d\d–\d:\d\d)/km)? \+ (?P<rec>{_DIST}|{_TEMPO}) jog\)\."
        rf"|(?P<seq>(?:{_DIST}|{_TEMPO}) a \d:\d\d–\d:\d\d(?: → (?:{_DIST}|{_TEMPO}) a \d:\d\d–\d:\d\d)+) \(/km\)\."
        rf"|(?P<uno>{_DIST})(?P<eti1>(?: [a-zA-Z]+)?) a (?P<p1>\d:\d\d–\d:\d\d)/km\.")
    resto = ""
    for m in qualunque.finditer(testo):
        resto += testo[pos:m.start()] + " "
        pos = m.end()
        P = lambda s: _passo(re.match(_PASSO, s).groups()) if s else None
        if m["wu"]:
            passi.append(_passaggio("warmup", m["wu"]))
        elif m["cd"]:
            passi.append(_passaggio("cooldown", m["cd"]))
        elif m["volte"]:
            if not m["p"] and "salita" not in m["eti"]:
                raise NonLetto("ripetute senza ritmo")
            passi.append({"volte": int(m["volte"]), "passi": [
                _passaggio("interval", m["d"], P(m["p"])), _passaggio("recovery", m["rec"])]})
        elif m["seq"]:
            tratti = []
            for pezzo in m["seq"].split(" → "):
                d, p = pezzo.split(" a ")
                tratti.append(_passaggio("interval", d, P(p)))
            for i, r in enumerate(_recuperi(testo, tratti) + [None]):
                passi.append(tratti[i])
                if r:
                    passi.append(_passaggio("recovery", r))
        else:
            passi.append(_passaggio("recovery" if "lento" in m["eti1"] else "interval", m["uno"], P(m["p1"])))
    resto += testo[pos:]
    if not passi:
        raise NonLetto("nessun passaggio")
    # Se avanza un pezzo che sembra un passaggio (es. un ritmo), meglio non mandare nulla.
    if re.search(r"/km|\bx \(|risc\.|defat\.", resto):
        raise NonLetto("testo avanzato")
    return passi


def _tutti(passi):
    for p in passi:
        if "volte" in p:
            for _ in range(p["volte"]):
                yield from _tutti(p["passi"])
        else:
            yield p


def durata(passi):
    """Secondi previsti: corsa facile a 5:15/km dove il ritmo non e' scritto."""
    tot = 0
    for p in _tutti(passi):
        tipo, v = p["fine"]
        tot += v if tipo == "s" else v / 1000 * (sum(p["passo"]) / 2 if p["passo"] else 360 if p["tipo"] == "recovery" else 315)
    return tot


def _durata_scritta(testo):
    """'56'–58'' o '1h43'–1h48'' -> (min, max) in secondi"""
    v = [int(h or 0) * 3600 + int(m) * 60 for h, m in re.findall(r"(?:(\d+)h)?(\d+)'", testo.split("+")[0])]
    return (min(v), max(v)) if v else None


def _campo(desc, nome):
    m = re.search(rf"^{nome}:\s*(.+)$", desc, re.M)
    return m.group(1).strip() if m else ""


def leggi_piano(testo_ics):
    """Sedute del piano: [{data, titolo, dettaglio, durata}]"""
    testo = re.sub(r"\r?\n[ \t]", "", testo_ics)
    sedute = []
    for blocco in testo.split("BEGIN:VEVENT")[1:]:
        def riga(k):
            m = re.search(rf"^{k}[^:\r\n]*:([^\r\n]*)", blocco, re.M)
            return re.sub(r"\\([,;\\])", r"\1", m.group(1).replace("\\n", "\n")).strip() if m else ""
        g = riga("DTSTART")[:8]
        if not re.fullmatch(r"\d{8}", g):
            continue
        desc = riga("DESCRIPTION")
        sedute.append({"data": f"{g[:4]}-{g[4:6]}-{g[6:]}", "titolo": riga("SUMMARY"),
                       "dettaglio": _campo(desc, "Dettaglio"), "durata": _campo(desc, "Durata")})
    return sedute


def prepara(seduta):
    """Passaggi di una seduta, None se non ha variazioni di ritmo. NonLetto se non e' chiara."""
    det = seduta["dettaglio"]
    ritmi = set(re.findall(r"\d:\d\d–\d:\d\d", det))
    if len(ritmi) < 2 and not re.search(r"risc\.|\d x \(", det):
        return None  # riposo, facile, recovery, lungo lento
    passi = leggi_dettaglio(det)
    scritta = _durata_scritta(seduta["durata"])
    if not scritta:
        raise NonLetto("durata mancante")
    if not scritta[0] * .93 <= durata(passi) <= scritta[1] * 1.07:
        raise NonLetto(f"durata {durata(passi) / 60:.0f}' contro {seduta['durata']}")
    return passi


# ── FORMATO GARMIN ───────────────────────────────────────────────────────────

_TIPI = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4, "repeat": 6}
_CORSA = {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}


def _tipo(k):
    return {"stepTypeId": _TIPI[k], "stepTypeKey": k, "displayOrder": _TIPI[k]}


def per_garmin(seduta, passi, firma):
    ordine = 0

    def passo(p, figlio=None):
        nonlocal ordine
        ordine += 1
        if "volte" in p:
            mio, gruppo = ordine, figlio_id()
            return {"type": "RepeatGroupDTO", "stepOrder": mio, "stepType": _tipo("repeat"), "childStepId": gruppo,
                    "numberOfIterations": p["volte"], "smartRepeat": False,
                    "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False},
                    "endConditionValue": float(p["volte"]),
                    "workoutSteps": [passo(q, gruppo) for q in p["passi"]]}
        misura, v = p["fine"]
        out = {"type": "ExecutableStepDTO", "stepOrder": ordine, "stepType": _tipo(p["tipo"]), "childStepId": figlio,
               "endCondition": {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True} if misura == "m"
               else {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True},
               "endConditionValue": float(v)}
        if misura == "m":
            out["preferredEndConditionUnit"] = {"unitId": 2, "unitKey": "kilometer", "factor": 100000.0}
        if p["passo"]:
            veloce, lento = p["passo"]  # secondi al km -> metri al secondo
            out |= {"targetType": {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone", "displayOrder": 6},
                    "targetValueOne": round(1000 / lento, 7), "targetValueTwo": round(1000 / veloce, 7)}
        else:
            out["targetType"] = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}
        return out

    gruppi = 0

    def figlio_id():
        nonlocal gruppi
        gruppi += 1
        return gruppi

    return {"workoutName": f"{seduta['data'].replace('-', '/')} {seduta['titolo']}"[:80], "description": f"{seduta['dettaglio'][:900]}\n{firma}",
            "sportType": _CORSA, "estimatedDurationInSecs": round(durata(passi)),
            "workoutSegments": [{"segmentOrder": 1, "sportType": _CORSA, "workoutSteps": [passo(p) for p in passi]}]}


# ── SINCRONIZZAZIONE ─────────────────────────────────────────────────────────

def _miei(client):
    """Allenamenti creati da qui: {data: [(id, impronta)]}"""
    trovati, start = {}, 0
    while True:
        blocco = client.get_workouts(start, 100) or []
        for w in blocco:
            if not NOME.match(w.get("workoutName") or ""):
                continue
            desc = w.get("description") or client.get_workout_by_id(w["workoutId"]).get("description")
            m = FIRMA.search(desc or "")
            if m:
                trovati.setdefault(m[1], []).append((w["workoutId"], m[2]))
        if len(blocco) < 100:
            return trovati
        start += 100


def elimina_vecchi(client, attesi):
    """Pulizia una tantum: toglie gli allenamenti fatti a mano, solo se sono quanti previsto."""
    tutti, start = [], 0
    while blocco := client.get_workouts(start, 100) or []:
        tutti += blocco
        start += 100
        if len(blocco) < 100:
            break
    vecchi = [w["workoutId"] for w in tutti if not NOME.match(w.get("workoutName") or "")]
    if len(vecchi) != attesi:
        print(f"Pulizia fermata: {len(vecchi)} allenamenti a mano, attesi {attesi}. Non cancello nulla.")
        return
    for wid in vecchi:
        client.delete_workout(wid)
    print(f"Pulizia: {len(vecchi)} allenamenti a mano eliminati.")


def sincronizza(client, testo_ics, oggi=None, giorni=GIORNI):
    """Allinea Garmin al piano. Nei log (pubblici) finiscono solo i numeri."""
    oggi = oggi or date.today()
    fine = (oggi + timedelta(days=giorni)).isoformat()
    lunedi = (oggi - timedelta(days=oggi.weekday())).isoformat()
    voluti, saltate = {}, 0
    for s in leggi_piano(testo_ics):
        if not oggi.isoformat() <= s["data"] <= fine:
            continue
        try:
            passi = prepara(s)
        except NonLetto:
            saltate += 1
            print(f"Allenamento del {s['data']} non letto con certezza: non mandato a Garmin.")
            continue
        if passi:
            impronta = hashlib.sha256(json.dumps(["v2", s["titolo"], s["dettaglio"], passi]).encode()).hexdigest()[:10]
            voluti[s["data"]] = (s, passi, impronta)

    creati = tolti = 0
    miei = _miei(client)
    for giorno, lista in miei.items():
        tieni = voluti.get(giorno, (0, 0, None))[2]
        for wid, impronta in lista:
            if giorno < lunedi or (oggi.isoformat() <= giorno <= fine and impronta != tieni):
                client.delete_workout(wid)
                tolti += 1
    for giorno, (s, passi, impronta) in sorted(voluti.items()):
        if any(i == impronta for _, i in miei.get(giorno, [])):
            continue
        nuovo = client.upload_workout(per_garmin(s, passi, f"[dura:{giorno}:{impronta}]"))
        try:
            client.schedule_workout(nuovo["workoutId"], giorno)
        except Exception:
            client.delete_workout(nuovo["workoutId"])  # senza data non serve: si riprova domani
            raise
        creati += 1
    print(f"Allenamenti Garmin: {creati} creati, {tolti} tolti, {saltate} non letti.")
