"""Nachweis: Manifest je Lauf + signierte Hash-Kette über alle Läufe.

manifest.json          – Prüfsummen ALLER Dateien im Laufordner (ausser arbeit/, die über
                         endstand.json geprüft wird, und dem Manifest selbst)
<ablage>/index.jsonl   – ein Eintrag je Lauf; enthält den Hash des vorigen Eintrags und eine
                         HMAC-Signatur mit einem Schlüssel AUSSERHALB der Ablage
<geheim>/schluessel    – HMAC-Schlüssel (0600), Standard ~/.config/werkbank/
<geheim>/kette_kopf-<ablage>.json – zuletzt geschriebener Eintrag je Ablage (automatischer Anker)

Schutzumfang:
* Wer nur die Ablage verändern kann (Container sehen weder Ablage noch ~/.config; abgeschottete
  Agenten meist nur ihren Workspace), kann keine gültigen Einträge erzeugen: die Signatur fehlt,
  und der automatische Anker passt nicht mehr.
* Wer als derselbe Benutzer auch ~/.config/werkbank lesen und schreiben kann, kann alles neu
  rechnen. Dagegen hilft nur ein Anker ausserhalb des Rechners oder in einem Ort mit eigener
  Historie (z. B. kette_kopf in eine Commit-Nachricht/den Projektstand notieren und später als
  `anker` an werkbank_nachweis übergeben).
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

NULL = "0" * 64
OHNE = {"manifest.json"}
OHNE_ORDNER = {"arbeit"}


class NachweisFehler(Exception):
    pass


# ------------------------------------------------------------ Schlüssel & Anker

def geheim_ordner() -> Path:
    basis = os.environ.get("WERKBANK_GEHEIM")
    return Path(basis) if basis else Path.home() / ".config/werkbank"


def schluessel(erzeugen: bool = False) -> bytes | None:
    pfad = geheim_ordner() / "schluessel"
    if not pfad.exists():
        if not erzeugen:
            return None
        pfad.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(pfad, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32) + "\n")
        except FileExistsError:
            pass
    if pfad.is_symlink() or not pfad.is_file():
        raise NachweisFehler(f"Schlüssel ist keine normale Datei: {pfad}")
    if pfad.stat().st_mode & 0o077:
        raise NachweisFehler(f"Schlüssel ist für andere lesbar (Rechte müssen 0600 sein): {pfad}")
    return bytes.fromhex(pfad.read_text().strip())


def _signatur(key: bytes, eintrag_sha: str) -> str:
    return hmac.new(key, eintrag_sha.encode(), hashlib.sha256).hexdigest()


def kopf_pfad(ablage: Path) -> Path:
    """Automatischer Anker – eine Datei je Ablage, damit sich Ablagen nicht gegenseitig überschreiben."""
    kennung = hashlib.sha256(str(Path(ablage).resolve()).encode()).hexdigest()[:16]
    return geheim_ordner() / f"kette_kopf-{kennung}.json"


def _schreibe_kopf(ablage: Path, eintrag: dict) -> None:
    ziel = kopf_pfad(ablage)
    tmp = ziel.with_suffix(".tmp")
    # erster_signierter wird nie überschrieben: ab dort MUSS jeder Eintrag signiert sein
    # (verhindert, dass jemand alle Signaturen entfernt und die Kette als Altbestand ausgibt).
    erster = (_lies_kopf(ablage) or {}).get("erster_signierter", eintrag["nr"])
    tmp.write_text(json.dumps({"ablage": str(Path(ablage).resolve()), "nr": eintrag["nr"],
                               "eintrag_sha256": eintrag["eintrag_sha256"],
                               "erster_signierter": erster}) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ziel)


def _lies_kopf(ablage: Path) -> dict | None:
    p = kopf_pfad(ablage)
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------ Prüfsummen

def _sha_datei(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _sha_obj(obj: dict) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def baum_pruefsummen(wurzel: Path, ohne_ordner: set[str] = frozenset(),
                     ohne: set[str] = frozenset()) -> dict[str, str]:
    """Prüfsummen aller Einträge unter wurzel – die EINE Routine für Kopie, Endstand und Manifest.

    Dateien: sha256 (+ ':x' wenn ausführbar). Symlinks, auch auf Ordner: 'link:<ziel>' (nicht
    verfolgt). Sonderdateien (FIFO, Socket, Gerät): 'sonderdatei'. ohne_ordner/ohne gelten nur
    direkt unter wurzel bzw. als relativer Pfad."""
    out: dict[str, str] = {}
    for w_str, ordner, namen in os.walk(wurzel):
        w = Path(w_str)
        if w == wurzel and ohne_ordner:
            ordner[:] = [o for o in ordner if o not in ohne_ordner]
        for o in list(ordner):
            if (w / o).is_symlink():
                out[(w / o).relative_to(wurzel).as_posix()] = "link:" + os.readlink(w / o)
                ordner.remove(o)
        for n in namen:
            p = w / n
            rel = p.relative_to(wurzel).as_posix()
            if rel in ohne:
                continue
            if p.is_symlink():
                out[rel] = "link:" + os.readlink(p)
            elif p.is_file():
                out[rel] = _sha_datei(p) + (":x" if p.stat().st_mode & 0o100 else "")
            else:
                out[rel] = "sonderdatei"
    return out


def laufdateien(d: Path) -> dict[str, str]:
    """Prüfsummen aller Einträge im Laufordner ausser manifest.json und arbeit/."""
    return baum_pruefsummen(d, ohne_ordner=OHNE_ORDNER, ohne=OHNE)


# ------------------------------------------------------------ Schreiben

def schreibe_manifest(d: Path, lauf_id: str, zeit: str) -> str:
    manifest = {"lauf_id": lauf_id, "erstellt": zeit, "version": 2, "dateien": laufdateien(d)}
    roh = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=1).encode()
    (d / "manifest.json").write_bytes(roh)
    return hashlib.sha256(roh).hexdigest()


def _eintraege(index: Path) -> list[dict]:
    if not index.exists():
        return []
    return [json.loads(z) for z in index.read_text().splitlines() if z.strip()]


def haenge_an(ablage: Path, lauf_id: str, manifest_sha: str, zeit: str) -> dict:
    key = schluessel(erzeugen=True)
    index = ablage / "index.jsonl"
    with open(ablage / "index.lock", "w") as sperre:
        fcntl.flock(sperre, fcntl.LOCK_EX)
        alt = _eintraege(index)
        _pruefe_vor_anhaengen(ablage, alt, key)
        eintrag = {"nr": len(alt) + 1, "lauf_id": lauf_id, "manifest_sha256": manifest_sha,
                   "zeit": zeit, "vorher": alt[-1]["eintrag_sha256"] if alt else NULL}
        eintrag["eintrag_sha256"] = _sha_obj(eintrag)
        eintrag["signatur"] = _signatur(key, eintrag["eintrag_sha256"])
        with open(index, "a") as f:
            f.write(json.dumps(eintrag, ensure_ascii=False) + "\n")
        _schreibe_kopf(ablage, eintrag)
    return eintrag


def _pruefe_vor_anhaengen(ablage: Path, alt: list[dict], key: bytes) -> None:
    """Nur auf eine unversehrte Kette weiterschreiben (sonst würde der Anker die Lücke überdecken)."""
    kopf = _lies_kopf(ablage)
    if kopf is not None:
        if not alt or alt[-1].get("eintrag_sha256") != kopf.get("eintrag_sha256") \
                or alt[-1].get("nr") != kopf.get("nr") or len(alt) != kopf.get("nr"):
            raise NachweisFehler("Kette passt nicht zum Anker (Einträge entfernt oder verändert) – "
                                 "es wird nichts angehängt. Ablage prüfen.")
    elif any("signatur" in e for e in alt):
        raise NachweisFehler("Kette enthält Signaturen, aber der Anker fehlt – es wird nichts angehängt.")
    vorher = NULL
    for i, e in enumerate(alt, 1):
        ohne = {k: v for k, v in e.items() if k not in ("eintrag_sha256", "signatur")}
        sig = e.get("signatur")
        if e.get("nr") != i or e.get("vorher") != vorher or _sha_obj(ohne) != e.get("eintrag_sha256") \
                or (sig is not None and not hmac.compare_digest(sig, _signatur(key, e["eintrag_sha256"]))):
            raise NachweisFehler(f"Kette bei Eintrag {i} beschädigt – es wird nichts angehängt.")
        vorher = e["eintrag_sha256"]


# ------------------------------------------------------------ Prüfen

def pruefe_kette(ablage: Path, anker: str | None = None) -> tuple[list[dict], list[str], list[str]]:
    """(Einträge, Befunde, Hinweise) für die ganze Kette."""
    befunde: list[str] = []
    hinweise: list[str] = []
    try:
        eintraege = _eintraege(ablage / "index.jsonl")
    except json.JSONDecodeError as e:
        return [], [f"index.jsonl nicht lesbar: {e}"], []
    kopf = _lies_kopf(ablage)
    erster = kopf.get("erster_signierter") if kopf else None
    try:
        key = schluessel()
    except NachweisFehler as e:
        key = None
        befunde.append(str(e))
    braucht_schluessel = kopf is not None or any("signatur" in e for e in eintraege)
    if key is None and braucht_schluessel and not befunde:
        befunde.append(f"Schlüssel fehlt ({geheim_ordner() / 'schluessel'}) – Signaturen nicht prüfbar")

    vorher, signiert_gesehen, altbestand = NULL, False, 0
    for i, e in enumerate(eintraege, 1):
        ohne = {k: v for k, v in e.items() if k not in ("eintrag_sha256", "signatur")}
        if e.get("nr") != i:
            befunde.append(f"Eintrag {i}: falsche Nummer {e.get('nr')}")
        if _sha_obj(ohne) != e.get("eintrag_sha256"):
            befunde.append(f"Eintrag {i} ({e.get('lauf_id')}): Inhalt passt nicht zu seinem Hash")
        if e.get("vorher") != vorher:
            befunde.append(f"Eintrag {i} ({e.get('lauf_id')}): Kette unterbrochen")
        sig = e.get("signatur")
        if sig is None:
            if signiert_gesehen or (erster is not None and e.get("nr", 0) >= erster):
                befunde.append(f"Eintrag {i} ({e.get('lauf_id')}): Signatur fehlt")
            else:
                altbestand += 1
        else:
            signiert_gesehen = True
            if key is not None and not hmac.compare_digest(sig, _signatur(key, e.get("eintrag_sha256", ""))):
                befunde.append(f"Eintrag {i} ({e.get('lauf_id')}): Signatur ungültig")
        vorher = e.get("eintrag_sha256", "")
    if altbestand:
        hinweise.append(f"{altbestand} ältere Einträge ohne Signatur (vor Einführung der Signatur)")

    nach_hash = {e.get("eintrag_sha256"): e for e in eintraege}
    if kopf is not None:
        e = nach_hash.get(kopf.get("eintrag_sha256"))
        if e is None or e.get("nr") != kopf.get("nr"):
            befunde.append("Automatischer Anker (kette_kopf) nicht in der Kette – Kette wurde neu geschrieben "
                           "oder gekürzt")
    elif signiert_gesehen:
        befunde.append(f"Automatischer Anker fehlt ({kopf_pfad(ablage)})")
    if anker is not None and anker not in nach_hash:
        befunde.append("Übergebener Anker nicht in der Kette – Kette wurde ab einer früheren Stelle neu "
                       "geschrieben")
    return eintraege, befunde, hinweise


def pruefe_lauf(ablage: Path, d: Path, lauf_id: str, endstand_jetzt: dict[str, str],
                anker: str | None = None) -> dict:
    befunde: list[str] = []
    m_pfad = d / "manifest.json"
    if (d / "nachweis_fehler.txt").exists():
        befunde.append("Nachweis konnte nicht angehängt werden: " +
                       (d / "nachweis_fehler.txt").read_text().strip()[:300])
    if not m_pfad.exists():
        return {"lauf_id": lauf_id, "gueltig": False,
                "befunde": ["Kein Manifest – Lauf nicht beendet oder Nachweis fehlt."]}
    manifest_sha = _sha_datei(m_pfad)
    try:
        manifest = json.loads(m_pfad.read_text())
    except ValueError:
        manifest = {}
        befunde.append("manifest.json nicht lesbar")
    hinweise_lauf: list[str] = []
    soll = manifest.get("dateien", {})
    ist = laufdateien(d)
    if manifest.get("version", 1) == 1:
        # Altbestand: Manifest v1 erfasste nur einzelne Dateien; nur diese können geprüft werden.
        ist = {k: v.removesuffix(":x") for k, v in ist.items() if k in soll}
        hinweise_lauf.append("Altes Manifest (v1): deckt nur " + ", ".join(sorted(soll)) + " ab")
    for name in sorted(set(soll) | set(ist)):
        if name not in ist:
            befunde.append(f"{name} fehlt")
        elif name not in soll:
            befunde.append(f"{name} ist nachträglich hinzugekommen")
        elif soll[name] != ist[name]:
            befunde.append(f"{name} wurde nach dem Lauf verändert")
    if (d / "endstand.json").exists():
        es = json.loads((d / "endstand.json").read_text())
        if es != endstand_jetzt:
            abw = sorted(set(es) ^ set(endstand_jetzt) |
                         {k for k in set(es) & set(endstand_jetzt) if es[k] != endstand_jetzt[k]})
            befunde.append(f"Arbeitskopie nach dem Lauf verändert: {', '.join(abw[:10])}")

    eintraege, ketten_befunde, hinweise = pruefe_kette(ablage, anker)
    hinweise = hinweise_lauf + hinweise
    befunde += ketten_befunde
    eigener = [e for e in eintraege if e.get("lauf_id") == lauf_id]
    if not eigener:
        befunde.append("Lauf fehlt in der Hash-Kette")
    else:
        if eigener[-1].get("manifest_sha256") != manifest_sha:
            befunde.append("Manifest passt nicht zum Eintrag in der Hash-Kette")
        if "signatur" not in eigener[-1]:
            kopf = _lies_kopf(ablage)
            erster_signierter = (kopf or {}).get("erster_signierter") or next(
                (e["nr"] for e in eintraege if "signatur" in e), None)
            if erster_signierter is None or eigener[-1]["nr"] < erster_signierter:
                hinweise.append("Altbestand: Eintrag dieses Laufs ist nicht signiert (schwächerer Schutz)")
            else:
                befunde.append("Eintrag dieses Laufs ist nicht signiert")
    return {
        "lauf_id": lauf_id,
        "gueltig": not befunde,
        "befunde": befunde,
        "hinweise": hinweise,
        "manifest_sha256": manifest_sha,
        "eintrag_nr": eigener[-1]["nr"] if eigener else None,
        "kette_laenge": len(eintraege),
        "kette_kopf": eintraege[-1]["eintrag_sha256"] if eintraege else None,
        "anker_geprueft": anker is not None,
        "schutz": ("Signatur mit Schlüssel ausserhalb der Ablage + automatischer Anker. Gegen jemanden mit "
                   "Zugriff auf ~/.config/werkbank hilft nur ein selbst notierter kette_kopf als anker."),
    }
