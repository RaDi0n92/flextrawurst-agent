"""Gesamtatlas Weg 2 (2026-11-21, FlexiAIndividual): GENI im Beziehungsregister NACHZIEHEN statt neu bauen.

Doku: /root/werkraum/docs/systemdoku/86_gesamtatlas_beziehungsregister_weg2_geni_nachziehen.md

Grundidee
---------
Ein GENI-Eintrag (eine Zeile in knoten.db) wird im Register zu genau EINEM Knoten und EINER Kante.
Das haengt nur von dieser einen Zeile ab. Deshalb muss nicht jedes Mal alles neu gebaut werden:
es reicht, die Zeilen nachzuziehen, die sich seit dem letzten Lauf geaendert haben.

Daniels Bedingung: Nach jedem Nachziehen muss das Register EXAKT so aussehen wie ein Komplettneubau
aus demselben Datenstand, inklusive der internen Zeilennummern (rowid) in allen Tabellen.

Wie die rowid-Gleichheit garantiert wird ("feste Zeilennummern")
-----------------------------------------------------------------
Bisher (alt und Weg 1) bekamen die GENI-Zeilen fortlaufende Nummern HINTER dem Teil ohne GENI.
Waechst der Teil ohne GENI um eine Zeile, rutschen alle 9,94 Mio. GENI-Nummern um eins weiter
(belegt am 21.11.: Register von 07:21 begann GENI bei rowid 244.342, das von 09:01 bei 244.616).
So kann man prinzipiell nicht nachziehen, ohne jedes Mal alle 10 Mio. Zeilen umzuschreiben.

Weg 2 vergibt deshalb feste Nummern, die sich allein aus den Daten ergeben:
  - Teil ohne GENI:   rowid 1, 2, 3, ... in derselben Reihenfolge wie bisher (unveraendert).
  - GENI-Knoten:      rowid = GENI_ROWID_BASIS + knoten.id
  - GENI-Kante:       rowid = GENI_ROWID_BASIS + knoten.id   (in der Tabelle edges)
Der Neubau schreibt genau diese Nummern, das Nachziehen auch. Damit sind beide Wege Zeile fuer
Zeile gleich - egal ob eine GENI-Zeile neu ist, geaendert, per REPLACE ueberschrieben oder geloescht.
Die Reihenfolge beim Lesen nach rowid bleibt wie bisher: erst alles ohne GENI, dann GENI nach id.

Was neben dem Register liegt
----------------------------
BEZIEHUNGSREGISTER_WEG2_STAND.sqlite (klein): Lesezeichen (mtime), Codeversion, Zaehler fuer die
Zusammenfassung. Wird beim Nachziehen per ATTACH in DERSELBEN Transaktion geschrieben wie das
Register (SQLite schreibt beide Dateien atomar: alles oder nichts). Im Register selbst aendert sich
am Schema nichts.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import signal
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

import mcp_atlas_entities as E

# Feste Basis fuer GENI-rowids. knoten.id liegt heute bei 1 .. 59.414.175; der Teil ohne GENI hat ~245.000
# Zeilen. 10^12 laesst beiden Teilen sehr viel Luft und passt muehelos in SQLites 64-Bit-rowid.
GENI_ROWID_BASIS = E.GENI_ROWID_BASIS

FORMAT = "weg2-1"                       # Format der Standdatei
# Lesezeichen 10 min zurueck: spaet festgeschriebene Zeilen nicht verpassen.
# (WEG2_TEST_UEBERLAPPUNG_S nur fuer die Gegenprobe im Test, live nie setzen.)
UEBERLAPPUNG_S = float(os.environ.get("WEG2_TEST_UEBERLAPPUNG_S", "600"))
NACHZIEH_MAX_ZEILEN = 2_000_000         # mehr geaenderte GENI-Zeilen -> lieber Neubau (Journal waere sonst riesig)
NACHZIEH_PLATZ_PUFFER = 3 * 1024**3     # so viel muss fuer das Rollback-Journal frei sein
PORTION = 5000

NACHZIEHEN_AN = os.environ.get("ATLAS_GENI_NACHZIEHEN", "1") != "0"   # 0 = immer Neubau (Rueckfall)

STAND_SCHEMA = """
CREATE TABLE IF NOT EXISTS stand (schluessel TEXT PRIMARY KEY, wert TEXT);
CREATE TABLE IF NOT EXISTS typ_zaehler (typ TEXT PRIMARY KEY, anzahl INTEGER NOT NULL);
"""

# Spalten in der Reihenfolge des Register-Schemas
KNOTEN_SPALTEN = "node_id,node_type,identity,label,path,datenstand,metadata_json"
KANTEN_SPALTEN = "edge_id,source_node_id,target_node_id,relation,datenstand,evidence_json,first_utc,last_utc"


class NachziehenNichtMoeglich(Exception):
    """Kein Fehler: Nachziehen geht gerade nicht (z. B. kein Stand, neue Codeversion) -> Neubau."""


def stand_pfad(relation_db: Path) -> Path:
    return relation_db.with_name(relation_db.stem + "_WEG2_STAND.sqlite")


# --- Codeversion -------------------------------------------------------------------------------
def versions_stempel(*, node_id_fn: Callable, edge_id_fn: Callable, geni_node: str, schema_sql: str) -> str:
    """Fingerabdruck von allem, was den Inhalt einer GENI-Zeile im Register bestimmt.

    Aendert sich etwas davon (z. B. ein neues Geheimnis-Muster in _clean_text), passen die schon
    geschriebenen GENI-Zeilen nicht mehr zum Code -> naechster Lauf macht einen Komplettneubau.
    """
    teile = [
        FORMAT,
        str(GENI_ROWID_BASIS),
        E.GENI_SELECT,
        inspect.getsource(E._geni_zeile),
        inspect.getsource(E._clean_text),
        inspect.getsource(E.geni_register_zeilen),
        repr([(p.pattern, p.flags, r) for p, r in E._SECRET_TEXT_PATTERNS]),
        inspect.getsource(node_id_fn),
        inspect.getsource(edge_id_fn),
        geni_node,
        schema_sql,
    ]
    test = os.environ.get("WEG2_TEST_VERSION_ZUSATZ")  # nur fuer den Test "Codewechsel"
    if test:
        teile.append(test)
    return hashlib.sha256("\x1e".join(teile).encode("utf-8")).hexdigest()


# --- GENI-Schnappschuss ------------------------------------------------------------------------
def oeffne_geni_schnappschuss(geni_pfad: Path) -> tuple[sqlite3.Connection, dict[str, Any]]:
    """Oeffnet knoten.db nur lesend und haelt EINE Lesetransaktion offen.

    knoten.db laeuft im WAL-Modus: alles, was in dieser Transaktion gelesen wird, stammt aus genau
    einem Zeitpunkt, auch wenn GENI parallel weiterschreibt. GENI wird dabei nicht blockiert.
    """
    con = sqlite3.connect(f"file:{geni_pfad}?mode=ro", uri=True, timeout=30, isolation_level=None)
    con.execute("BEGIN")
    # Zaehlung ueber den kleinen mtime-Index statt ueber die 4,5-GB-Tabelle
    anzahl, summe = con.execute("SELECT count(*), coalesce(sum(id),0) FROM knoten INDEXED BY idx_knoten_mtime").fetchone()
    max_mtime = con.execute("SELECT max(mtime) FROM knoten").fetchone()[0]
    return con, {"anzahl": int(anzahl), "id_summe": int(summe), "max_mtime": max_mtime}


def neues_lesezeichen(max_mtime: float | None) -> float:
    """Lesezeichen = juengster mtime im Schnappschuss, aber nie in der Zukunft (Uhr-Spruenge)."""
    jetzt = time.time()
    if max_mtime is None:
        return jetzt
    return min(float(max_mtime), jetzt)


# --- Standdatei --------------------------------------------------------------------------------
def stand_lesen(pfad: Path) -> dict[str, Any] | None:
    if not pfad.exists():
        return None
    con = sqlite3.connect(f"file:{pfad}?mode=ro", uri=True, timeout=30)
    try:
        stand = {k: v for k, v in con.execute("SELECT schluessel, wert FROM stand")}
        stand["typ_zaehler"] = {t: int(n) for t, n in con.execute("SELECT typ, anzahl FROM typ_zaehler")}
    except sqlite3.DatabaseError:
        return None
    finally:
        con.close()
    return stand


def _stand_eintragen(con: sqlite3.Connection, schema: str, werte: dict[str, Any], typ_zaehler: dict[str, int]) -> None:
    for k, v in werte.items():
        con.execute(f"INSERT OR REPLACE INTO {schema}.stand VALUES (?,?)", (k, None if v is None else str(v)))
    con.execute(f"DELETE FROM {schema}.typ_zaehler")
    con.executemany(f"INSERT INTO {schema}.typ_zaehler VALUES (?,?)", sorted(typ_zaehler.items()))


def stand_nach_neubau_schreiben(
    *, relation_db: Path, version: str, schnappschuss: dict[str, Any], geni_summary: dict[str, Any],
    typ_zaehler: dict[str, int], nicht_geni_knoten: int, nicht_geni_kanten: int,
) -> None:
    """Nach einem Komplettneubau: Standdatei frisch anlegen (tmp + os.replace).

    Reihenfolge: erst Register ersetzt, dann Stand. Stirbt der Prozess dazwischen, passt die
    gespeicherte inode nicht zum Register -> naechster Lauf baut sicherheitshalber neu.
    """
    ziel = stand_pfad(relation_db)
    tmp = ziel.with_name(f".{ziel.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    try:
        con.executescript(STAND_SCHEMA)
        _stand_eintragen(con, "main", {
            "format": FORMAT,
            "version": version,
            "register_inode": os.stat(relation_db).st_ino,
            "lesezeichen_mtime": repr(neues_lesezeichen(schnappschuss["max_mtime"])),
            "geni_anzahl": geni_summary["geni_nodes"],
            "geni_id_summe": schnappschuss["id_summe"],
            "geni_gekuerzt": geni_summary["truncated_nodes"],
            "nicht_geni_knoten": nicht_geni_knoten,
            "nicht_geni_kanten": nicht_geni_kanten,
            "letzter_modus": "neubau",
            "letzter_lauf": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }, typ_zaehler)
        con.commit()
        con.close()
        os.replace(tmp, ziel)
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise


# --- Nachziehen --------------------------------------------------------------------------------
def _hash(t: tuple) -> bytes:
    return hashlib.blake2b(repr(t).encode("utf-8", "surrogatepass"), digest_size=16).digest()


def _alte_geni_werte(metadata_json: str) -> tuple[str, bool]:
    """Typ und 'abgeschnitten' einer schon gespeicherten GENI-Zeile (fuer die Zaehler)."""
    m = json.loads(metadata_json)
    return str(m.get("typ") or "unbekannt"), bool((m.get("erfasst") or {}).get("abgeschnitten"))


def _schreibe_nicht_geni(reg: sqlite3.Connection, tabelle: str, spalten: str, neue: list[tuple]) -> dict[str, int]:
    """Teil ohne GENI auf rowid 1..N bringen, genau wie ein Neubau.

    Nur Zeilen, die sich wirklich unterscheiden, werden geschrieben (spart Journal und Zeit).
    INSERT OR REPLACE mit fester rowid: steht derselbe Schluessel (node_id/edge_id) noch an einer
    anderen Stelle, loescht SQLite ihn dort. Diese Stelle bekommt ihre neue Zeile spaeter selbst,
    weil sich dort der Inhalt geaendert hat (oder sie liegt hinter N und wird am Ende geloescht).
    """
    alt = {rid: _hash(tuple(rest)) for rid, *rest in reg.execute(
        f"SELECT rowid,{spalten} FROM {tabelle} WHERE rowid < ? ORDER BY rowid", (GENI_ROWID_BASIS,))}
    platzhalter = ",".join("?" * (len(spalten.split(",")) + 1))
    geschrieben = 0
    for rid, zeile in enumerate(neue, start=1):
        if alt.get(rid) != _hash(zeile):
            reg.execute(f"INSERT OR REPLACE INTO {tabelle}(rowid,{spalten}) VALUES ({platzhalter})", (rid, *zeile))
            geschrieben += 1
    geloescht = reg.execute(f"DELETE FROM {tabelle} WHERE rowid > ? AND rowid < ?", (len(neue), GENI_ROWID_BASIS)).rowcount
    # Sicherheitsnetz: REPLACE darf nie eine GENI-Zeile getroffen haben und 1..N muss lueckenlos sein
    n, mx = reg.execute(f"SELECT count(*), max(rowid) FROM {tabelle} WHERE rowid < ?", (GENI_ROWID_BASIS,)).fetchone()
    if n != len(neue) or (neue and mx != len(neue)):
        raise RuntimeError(f"Weg 2: {tabelle} ohne GENI nicht lueckenlos (n={n}, max={mx}, soll={len(neue)})")
    return {"geschrieben": geschrieben, "geloescht": geloescht, "gesamt": len(neue)}


def _geni_upsert(reg, zeile_knoten, rid, knoten, kante, zaehler) -> str:
    """Eine GENI-Zeile einfuegen oder ersetzen. Gibt 'neu', 'geaendert' oder 'gleich' zurueck."""
    alt_k = reg.execute(f"SELECT {KNOTEN_SPALTEN} FROM nodes WHERE rowid=?", (rid,)).fetchone()
    alt_e = reg.execute(f"SELECT {KANTEN_SPALTEN} FROM edges WHERE rowid=?", (rid,)).fetchone()
    if alt_k == knoten and alt_e == kante:
        return "gleich"
    if alt_k is not None:
        typ, cut = _alte_geni_werte(alt_k[6])
        zaehler["typen"][typ] -= 1
        zaehler["gekuerzt"] -= int(cut)
        art = "geaendert"
    else:
        zaehler["anzahl"] += 1
        zaehler["id_summe"] += rid - GENI_ROWID_BASIS
        art = "neu"
    _, _, _, typ_neu, cut_neu = zeile_knoten
    zaehler["typen"][typ_neu] += 1
    zaehler["gekuerzt"] += int(cut_neu)
    reg.execute(f"INSERT OR REPLACE INTO nodes(rowid,{KNOTEN_SPALTEN}) VALUES (?,?,?,?,?,?,?,?)", (rid, *knoten))
    reg.execute(f"INSERT OR REPLACE INTO edges(rowid,{KANTEN_SPALTEN}) VALUES (?,?,?,?,?,?,?,?,?)", (rid, *kante))
    if alt_e is None and alt_k is not None or alt_e is not None and alt_k is None:
        raise RuntimeError(f"Weg 2: Knoten/Kante zu rowid {rid} nur halb vorhanden")
    return art


def _geni_loeschen(reg, rid, zaehler) -> None:
    alt_k = reg.execute("SELECT metadata_json FROM nodes WHERE rowid=?", (rid,)).fetchone()
    if alt_k is None:
        return
    typ, cut = _alte_geni_werte(alt_k[0])
    zaehler["typen"][typ] -= 1
    zaehler["gekuerzt"] -= int(cut)
    zaehler["anzahl"] -= 1
    zaehler["id_summe"] -= rid - GENI_ROWID_BASIS
    reg.execute("DELETE FROM nodes WHERE rowid=?", (rid,))
    reg.execute("DELETE FROM edges WHERE rowid=?", (rid,))


def _id_abgleich(reg, quelle) -> tuple[list[int], list[int]]:
    """Voller Mengenabgleich der GENI-ids (nur wenn Zaehlung nicht passt, z. B. nach einer Loeschung).

    Liest nur Indizes (knoten: mtime-Index sortiert, Register: node_type-Index), haelt nichts im RAM.
    Ergebnis: (fehlt_im_register, zu_viel_im_register)
    """
    k_iter = (r[0] for r in quelle.execute("SELECT id FROM knoten INDEXED BY idx_knoten_mtime ORDER BY id"))
    r_iter = (r[0] - GENI_ROWID_BASIS for r in reg.execute(
        "SELECT rowid FROM nodes INDEXED BY idx_nodes_type WHERE node_type='geni_knoten' ORDER BY rowid"))
    fehlt, zu_viel = [], []
    k = next(k_iter, None)
    r = next(r_iter, None)
    while k is not None or r is not None:
        if r is None or (k is not None and k < r):
            fehlt.append(k)
            k = next(k_iter, None)
        elif k is None or r < k:
            zu_viel.append(r)
            r = next(r_iter, None)
        else:
            k = next(k_iter, None)
            r = next(r_iter, None)
    return fehlt, zu_viel


def nachziehen(
    *, relation_db: Path, geni_pfad: Path, knoten_zeilen: list[tuple], kanten_zeilen: list[tuple],
    geni_node: str, node_id_fn: Callable, edge_id_fn: Callable, schema_sql: str,
) -> dict[str, Any]:
    """Ein leichter Lauf nach Weg 2. Wirft NachziehenNichtMoeglich, wenn ein Neubau noetig ist.

    knoten_zeilen/kanten_zeilen: der frisch gebaute Teil ohne GENI als fertige Tupel (Register-Spalten).
    Rueckgabe: GENI-Zusammenfassung (wie beim Neubau) + Messwerte des Laufs unter "weg2".
    """
    t0 = time.time()
    version = versions_stempel(node_id_fn=node_id_fn, edge_id_fn=edge_id_fn, geni_node=geni_node, schema_sql=schema_sql)
    sp = stand_pfad(relation_db)
    stand = stand_lesen(sp)
    # 1. Darf ueberhaupt nachgezogen werden?
    if not NACHZIEHEN_AN:
        raise NachziehenNichtMoeglich("ATLAS_GENI_NACHZIEHEN=0")
    if not relation_db.exists():
        raise NachziehenNichtMoeglich("kein Register vorhanden")
    if stand is None or stand.get("format") != FORMAT:
        raise NachziehenNichtMoeglich("keine gueltige Standdatei")
    if stand.get("version") != version:
        raise NachziehenNichtMoeglich("Codeversion der GENI-Umrechnung hat sich geaendert")
    if str(os.stat(relation_db).st_ino) != stand.get("register_inode"):
        raise NachziehenNichtMoeglich("Standdatei gehoert nicht zu diesem Register (inode)")
    frei = shutil.disk_usage(relation_db.parent).free
    if frei < NACHZIEH_PLATZ_PUFFER:
        raise NachziehenNichtMoeglich(f"zu wenig Platz fuer das Journal ({frei / 1024**3:.1f} GB frei)")

    quelle, snap = oeffne_geni_schnappschuss(geni_pfad)
    lesezeichen = float(stand["lesezeichen_mtime"])
    ab = lesezeichen - UEBERLAPPUNG_S
    geaendert_anzahl = quelle.execute(
        "SELECT count(*) FROM knoten WHERE mtime >= ? OR mtime IS NULL", (ab,)).fetchone()[0]
    if geaendert_anzahl > NACHZIEH_MAX_ZEILEN:
        quelle.close()
        raise NachziehenNichtMoeglich(f"{geaendert_anzahl} geaenderte GENI-Zeilen, Neubau ist guenstiger")

    # 2. Register oeffnen: Rollback-Journal (kein WAL), Standdatei in DERSELBEN Transaktion
    reg = sqlite3.connect(relation_db, timeout=120, isolation_level=None)
    sigterm = threading.Event()
    alter_handler = None
    if threading.current_thread() is threading.main_thread():
        def _merken(signum, frame):
            sigterm.set()
            raise SystemExit(128 + signum)
        alter_handler = signal.signal(signal.SIGTERM, _merken)
    reg.set_progress_handler(lambda: 1 if sigterm.is_set() else 0, 100000)
    try:
        modus = reg.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if modus != "delete":
            raise RuntimeError(f"Weg 2: Register nicht im Journal-Modus DELETE ({modus})")
        reg.execute("PRAGMA synchronous=FULL")
        reg.execute("PRAGMA cache_size=-262144")  # 256 MB: kleine Laeufe schreiben erst beim COMMIT
        reg.execute("ATTACH DATABASE ? AS stand", (str(sp),))
        reg.execute("BEGIN IMMEDIATE")
        # Gegenprobe Register <-> Stand (nur Index, billig)
        reg_geni = reg.execute("SELECT count(*) FROM nodes INDEXED BY idx_nodes_type WHERE node_type='geni_knoten'").fetchone()[0]
        if reg_geni != int(stand["geni_anzahl"]):
            raise NachziehenNichtMoeglich(f"Register hat {reg_geni} GENI-Knoten, Stand sagt {stand['geni_anzahl']}")
        kleinste = reg.execute("SELECT min(rowid) FROM nodes INDEXED BY idx_nodes_type WHERE node_type='geni_knoten'").fetchone()[0]
        if kleinste is not None and kleinste < GENI_ROWID_BASIS:
            raise NachziehenNichtMoeglich("Register hat noch fortlaufende GENI-rowids (altes Format)")

        # 3. Teil ohne GENI
        info_k = _schreibe_nicht_geni(reg, "nodes", KNOTEN_SPALTEN, knoten_zeilen)
        info_e = _schreibe_nicht_geni(reg, "edges", KANTEN_SPALTEN, kanten_zeilen)

        # 4. GENI: alles mit mtime >= Lesezeichen - 10 min (oder ohne mtime) nachziehen
        zaehler = {"anzahl": int(stand["geni_anzahl"]), "id_summe": int(stand["geni_id_summe"]),
                   "gekuerzt": int(stand["geni_gekuerzt"]), "typen": defaultdict(int, stand["typ_zaehler"])}
        arten = {"neu": 0, "geaendert": 0, "gleich": 0, "geloescht": 0, "nachgeholt": 0}
        abbruch_nach = int(os.environ.get("WEG2_TEST_ABBRUCH_NACH", "0") or 0)  # nur Test: SIGTERM mittendrin
        cur = quelle.execute(E.GENI_SELECT.replace("FROM knoten ORDER BY id",
                             "FROM knoten WHERE mtime >= ? OR mtime IS NULL ORDER BY id"), (ab,))
        verarbeitet = 0
        while True:
            rows = cur.fetchmany(PORTION)
            if not rows:
                break
            for row in rows:
                z = E.geni_register_zeilen(row, geni_node=geni_node, node_id_fn=node_id_fn, edge_id_fn=edge_id_fn)
                arten[_geni_upsert(reg, z, z[0], z[1], z[2], zaehler)] += 1
                verarbeitet += 1
                if abbruch_nach and verarbeitet == abbruch_nach:
                    os.kill(os.getpid(), signal.SIGTERM)

        # 5. Zaehlung pruefen. Passt sie nicht, wurde etwas geloescht oder ohne neuen mtime eingefuegt.
        abgleich = None
        if (zaehler["anzahl"], zaehler["id_summe"]) != (snap["anzahl"], snap["id_summe"]):
            fehlt, zu_viel = _id_abgleich(reg, quelle)
            for gid in zu_viel:
                _geni_loeschen(reg, GENI_ROWID_BASIS + gid, zaehler)
                arten["geloescht"] += 1
            for i in range(0, len(fehlt), 500):
                teil = fehlt[i:i + 500]
                sql = E.GENI_SELECT.replace("FROM knoten ORDER BY id",
                                            f"FROM knoten WHERE id IN ({','.join('?' * len(teil))}) ORDER BY id")
                for row in quelle.execute(sql, teil):
                    z = E.geni_register_zeilen(row, geni_node=geni_node, node_id_fn=node_id_fn, edge_id_fn=edge_id_fn)
                    _geni_upsert(reg, z, z[0], z[1], z[2], zaehler)
                    arten["nachgeholt"] += 1
            abgleich = {"fehlte": len(fehlt), "zu_viel": len(zu_viel)}
            if (zaehler["anzahl"], zaehler["id_summe"]) != (snap["anzahl"], snap["id_summe"]):
                raise RuntimeError("Weg 2: GENI-Zaehlung passt auch nach dem Abgleich nicht")
        zaehler["typen"] = {t: n for t, n in zaehler["typen"].items() if n}
        if any(n < 0 for n in zaehler["typen"].values()) or zaehler["gekuerzt"] < 0:
            raise RuntimeError("Weg 2: negative Zaehler - Stand passt nicht zum Register")

        # 6. Stand fortschreiben (gleiche Transaktion) und festschreiben
        _stand_eintragen(reg, "stand", {
            "format": FORMAT, "version": version, "register_inode": os.stat(relation_db).st_ino,
            "lesezeichen_mtime": repr(neues_lesezeichen(snap["max_mtime"])),
            "geni_anzahl": zaehler["anzahl"], "geni_id_summe": zaehler["id_summe"],
            "geni_gekuerzt": zaehler["gekuerzt"],
            "nicht_geni_knoten": len(knoten_zeilen), "nicht_geni_kanten": len(kanten_zeilen),
            "letzter_modus": "nachziehen", "letzter_lauf": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }, zaehler["typen"])
        if sigterm.is_set():
            raise SystemExit(128 + signal.SIGTERM)
        reg.execute("COMMIT")
    except BaseException:
        # Alles oder nichts: ohne COMMIT bleibt Register UND Stand auf dem alten Stand.
        try:
            if reg.in_transaction:
                reg.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        reg.close()
        quelle.close()
        if sigterm.is_set():
            raise SystemExit(128 + signal.SIGTERM)
        raise
    finally:
        if alter_handler is not None:
            signal.signal(signal.SIGTERM, alter_handler)
    reg.close()
    quelle.close()
    summary = E._geni_summary(zaehler["anzahl"], zaehler["gekuerzt"], zaehler["typen"])
    summary["weg2"] = {
        "modus": "nachziehen", "dauer_s": round(time.time() - t0, 2), "lesezeichen_alt": lesezeichen,
        "geni_kandidaten": geaendert_anzahl, **{f"geni_{k}": v for k, v in arten.items()},
        "nicht_geni_knoten": info_k, "nicht_geni_kanten": info_e, "abgleich": abgleich,
    }
    return summary


# --- Taeglicher Prueflauf ---------------------------------------------------------------------
def pruefen(*, relation_db: Path, geni_pfad: Path, geni_node: str, node_id_fn: Callable, edge_id_fn: Callable,
            schema_sql: str, reparieren: bool = False, integritaet: bool = False, max_meldungen: int = 50) -> dict[str, Any]:
    """Vergleicht JEDE GENI-Zeile im Register mit dem, was ein Neubau aus knoten.db schreiben wuerde.

    Nur lesend (ausser reparieren=True). Liest knoten.db und das Register je einmal der Reihe nach,
    braucht kaum RAM. Findet auch Aenderungen, die ohne neuen mtime passiert sind.
    Den Teil ohne GENI prueft er nicht: der wird ohnehin bei jedem Lauf komplett neu geschrieben.
    Muss unter derselben Sperre laufen wie die Atlas-Laeufe (flock .scheduled-refresh.lock).
    """
    t0 = time.time()
    stand = stand_lesen(stand_pfad(relation_db)) or {}
    version = versions_stempel(node_id_fn=node_id_fn, edge_id_fn=edge_id_fn, geni_node=geni_node, schema_sql=schema_sql)
    quelle, snap = oeffne_geni_schnappschuss(geni_pfad)
    reg = sqlite3.connect(f"file:{relation_db}?mode=ro", uri=True, timeout=60)
    abw: list[dict] = []
    zahlen = {"geprueft": 0, "abweichend": 0, "fehlt_im_register": 0, "zu_viel_im_register": 0, "kante_ohne_knoten": 0}
    typen: dict[str, int] = {}
    gekuerzt = 0
    zu_reparieren: list[int] = []
    zu_loeschen: list[int] = []
    k_cur = quelle.execute(E.GENI_SELECT)
    r_cur = reg.execute(f"SELECT rowid,{KNOTEN_SPALTEN} FROM nodes WHERE rowid >= ? ORDER BY rowid", (GENI_ROWID_BASIS,))
    e_cur = reg.execute(f"SELECT rowid,{KANTEN_SPALTEN} FROM edges WHERE rowid >= ? ORDER BY rowid", (GENI_ROWID_BASIS,))
    k = k_cur.fetchone(); r = r_cur.fetchone(); e = e_cur.fetchone()
    # 29.11.2026: Knoten mit mtime nach dem Lesezeichen kennt das Register noch nicht; der naechste Nachzieh-Lauf
    # holt sie sicher (er liest ab Lesezeichen minus Ueberlappung). Sie zaehlen als "neuer_als_stand", nicht als Fehler.
    lesezeichen = float(stand["lesezeichen_mtime"]) if stand.get("lesezeichen_mtime") else None
    neuer_als_stand = 0
    MTIME = 11  # Position von mtime in E.GENI_SELECT

    def melde(art, gid):
        zahlen[art] += 1
        if len(abw) < max_meldungen:
            abw.append({"art": art, "knoten_id": gid})

    while k is not None or r is not None:
        kid = None if k is None else GENI_ROWID_BASIS + k[0]
        rid = None if r is None else r[0]
        if (lesezeichen is not None and k is not None and k[MTIME] is not None and float(k[MTIME]) > lesezeichen
                and (rid is None or kid <= rid)):
            neuer_als_stand += 1
            if rid == kid:  # schon vorhandene Zeile, die sich nach dem Lesezeichen geaendert hat
                if e is not None and e[0] == rid:
                    e = e_cur.fetchone()
                r = r_cur.fetchone()
            k = k_cur.fetchone()
            continue
        if rid is None or (kid is not None and kid < rid):
            z = E.geni_register_zeilen(k, geni_node=geni_node, node_id_fn=node_id_fn, edge_id_fn=edge_id_fn)
            typen[z[3]] = typen.get(z[3], 0) + 1; gekuerzt += int(z[4])
            melde("fehlt_im_register", k[0]); zu_reparieren.append(k[0])
            k = k_cur.fetchone()
            continue
        # Kante zur selben rowid holen
        while e is not None and e[0] < rid:
            melde("kante_ohne_knoten", e[0] - GENI_ROWID_BASIS)
            e = e_cur.fetchone()
        if kid is None or rid < kid:
            melde("zu_viel_im_register", rid - GENI_ROWID_BASIS); zu_loeschen.append(rid - GENI_ROWID_BASIS)
            if e is not None and e[0] == rid:
                e = e_cur.fetchone()
            r = r_cur.fetchone()
            continue
        z = E.geni_register_zeilen(k, geni_node=geni_node, node_id_fn=node_id_fn, edge_id_fn=edge_id_fn)
        typen[z[3]] = typen.get(z[3], 0) + 1; gekuerzt += int(z[4])
        zahlen["geprueft"] += 1
        kante = tuple(e[1:]) if e is not None and e[0] == rid else None
        if tuple(r[1:]) != z[1] or kante != z[2]:
            melde("abweichend", k[0]); zu_reparieren.append(k[0])
        if kante is not None:
            e = e_cur.fetchone()
        k = k_cur.fetchone(); r = r_cur.fetchone()
    while e is not None:  # Kanten hinter dem letzten Knoten
        melde("kante_ohne_knoten", e[0] - GENI_ROWID_BASIS); e = e_cur.fetchone()
    reg.close()
    ergebnis = {
        "dauer_s": None, "schnappschuss": snap, "version_passt": stand.get("version") == version,
        **zahlen, "erste_abweichungen": abw, "neuer_als_stand": neuer_als_stand, "lesezeichen": lesezeichen,
        # Die Zaehler im Stand gelten fuer den Stand des Lesezeichens; mit neueren Knoten sind sie nicht vergleichbar.
        "stand_zaehler_passen": None if neuer_als_stand else (
            str(snap["anzahl"]) == stand.get("geni_anzahl") and str(gekuerzt) == stand.get("geni_gekuerzt")
            and typen == stand.get("typ_zaehler")),
    }
    ergebnis["ALLES_GLEICH"] = bool(ergebnis["version_passt"] and ergebnis["stand_zaehler_passen"] is not False
                                     and not any(zahlen[k] for k in ("abweichend", "fehlt_im_register", "zu_viel_im_register", "kante_ohne_knoten")))
    if integritaet:
        c = sqlite3.connect(f"file:{relation_db}?mode=ro", uri=True, timeout=60)
        ergebnis["integrity_check"] = c.execute("PRAGMA integrity_check").fetchone()[0]
        c.close()
        ergebnis["ALLES_GLEICH"] = ergebnis["ALLES_GLEICH"] and ergebnis["integrity_check"] == "ok"
    if reparieren and (zu_reparieren or zu_loeschen or ergebnis["stand_zaehler_passen"] is False):
        ergebnis["reparatur"] = _reparieren(relation_db, quelle, zu_reparieren, zu_loeschen, geni_node, node_id_fn,
                                            edge_id_fn, version, snap, typen, gekuerzt)
    quelle.close()
    ergebnis["dauer_s"] = round(time.time() - t0, 1)
    return ergebnis


def _reparieren(relation_db, quelle, ids, loeschen, geni_node, node_id_fn, edge_id_fn, version, snap, typen, gekuerzt):
    """Schreibt die vom Prueflauf gefundenen Zeilen so, wie ein Neubau sie schreiben wuerde (eine Transaktion)."""
    reg = sqlite3.connect(relation_db, timeout=120, isolation_level=None)
    try:
        reg.execute("PRAGMA journal_mode=DELETE")
        reg.execute("ATTACH DATABASE ? AS stand", (str(stand_pfad(relation_db)),))
        reg.executescript("BEGIN IMMEDIATE;" + STAND_SCHEMA.replace("TABLE IF NOT EXISTS ", "TABLE IF NOT EXISTS stand."))
        # Wegwerf-Zaehler: die richtigen Zaehler kommen unten aus dem vollstaendigen Pruefdurchlauf
        egal = {"anzahl": 0, "id_summe": 0, "gekuerzt": 0, "typen": defaultdict(int)}
        for gid in loeschen:
            reg.execute("DELETE FROM nodes WHERE rowid=?", (GENI_ROWID_BASIS + gid,))
            reg.execute("DELETE FROM edges WHERE rowid=?", (GENI_ROWID_BASIS + gid,))
        for i in range(0, len(ids), 500):
            teil = ids[i:i + 500]
            sql = E.GENI_SELECT.replace("FROM knoten ORDER BY id", f"FROM knoten WHERE id IN ({','.join('?' * len(teil))}) ORDER BY id")
            for row in quelle.execute(sql, teil):
                z = E.geni_register_zeilen(row, geni_node=geni_node, node_id_fn=node_id_fn, edge_id_fn=edge_id_fn)
                _geni_upsert(reg, z, z[0], z[1], z[2], egal)
        # Zaehler stammen aus dem vollstaendigen Durchlauf -> exakt richtig
        _stand_eintragen(reg, "stand", {
            "format": FORMAT, "version": version, "register_inode": os.stat(relation_db).st_ino,
            "geni_anzahl": snap["anzahl"], "geni_id_summe": snap["id_summe"], "geni_gekuerzt": gekuerzt,
            "letzter_modus": "pruefen_repariert", "letzter_lauf": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }, {t: n for t, n in typen.items() if n})
        reg.execute("COMMIT")
    except BaseException:
        if reg.in_transaction:
            reg.execute("ROLLBACK")
        raise
    finally:
        reg.close()
    return {"geschrieben": len(ids), "geloescht": len(loeschen)}
