"""Kern der Werkbank: Laeufe anlegen, starten, abfragen.

Jeder Lauf liegt unter <ablage>/laeufe/<lauf_id>/:
  lauf.json     – Auftrag (Befehl, Projekt, Commit, Image, Profil)
  status.json   – vom Runner fortgeschrieben (laeuft/fertig/...)
  ausgang.json  – Prüfsummen der Projektkopie vor dem Lauf
  vorher/       – unveränderte Projektkopie (Grundlage für den Patch)
  arbeit/       – Projektkopie, die im Container unter /arbeit liegt
  ausgabe/      – im Container /werkbank-ausgabe (z. B. pytest-JUnit-XML)
  log.txt       – stdout+stderr des Containers
  endstand.json – Prüfsummen von arbeit/ nach dem Lauf
  patch.diff    – Änderungen als git-kompatibler Patch
  manifest.json – Prüfsummen aller Nachweisdateien (siehe nachweis.py)

Der Lauf selbst wird von einem abgetrennten Runner-Prozess ausgeführt
(siehe runner.py), damit er einen Neustart des MCP-Servers übersteht und
andere Agenten denselben Status lesen können.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import nachweis

STANDARD_IMAGE = "localhost/werkbank-basis:f44"  # bauen: images/bauen.sh
STANDARD_TIMEOUT = 600
MAX_TIMEOUT = 3600

_KERNE = os.cpu_count() or 4
MB = 1024 * 1024

# cpu_idle: Container bekommt nur Rechenzeit, die sonst niemand braucht.
# cpu_gewicht: cgroup cpu.weight (1..10000, Standard 100), nur ohne cpu_idle.
# io_lesen/io_schreiben: Bytes/s auf der Platte der Ablage, None = unbegrenzt.
PROFILE: dict[str, dict] = {
    "leise": {"cpus": "2", "memory": "4g", "pids": "512", "cpu_idle": True,
              "cpu_gewicht": None, "io_lesen": 200 * MB, "io_schreiben": 50 * MB},
    "normal": {"cpus": str(min(6, _KERNE)), "memory": "12g", "pids": "2048",
               "cpu_idle": False, "cpu_gewicht": 20,
               "io_lesen": 500 * MB, "io_schreiben": 200 * MB},
    "voll": {"cpus": str(max(1, _KERNE - 2)), "memory": "24g", "pids": "4096",
             "cpu_idle": False, "cpu_gewicht": 100, "io_lesen": None, "io_schreiben": None},
}

# Prozessnamen, an denen ein laufendes Spiel erkannt wird.
SPIEL_PROZESSE = {"gamescope", "gamescope-wl", "gamescopereaper", "wineserver",
                  "wow.exe", "wow-64.exe", "wowclassic.exe", "battle.net.exe"}
# Steam startet jedes Spiel über seinen "reaper" mit dem Argument SteamLaunch.
# Nur dieser Prozess zählt, sonst schlägt z. B. eine Shell an, die das Wort enthält.
STEAM_REAPER = ("reaper", b"SteamLaunch")

# Bei Ordnern ohne Git nicht mitkopieren: Ballast und typische Geheimnisse.
_OHNE_GIT_ORDNER = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
                    ".mypy_cache", ".ruff_cache", ".tox", ".cache"}
_OHNE_GIT_DATEIEN = {".env"}
MAX_KOPIE_BYTES = 2 * 1024**3

_GESPERRT = (".ssh", ".gnupg", ".config", ".local/share/keyrings", ".password-store")


class WerkbankFehler(Exception):
    """Fehler, den der Aufrufer verständlich zurückbekommen soll."""


def ablage() -> Path:
    basis = os.environ.get("WERKBANK_ABLAGE")
    p = Path(basis) if basis else Path.home() / ".local/share/werkbank"
    (p / "laeufe").mkdir(parents=True, exist_ok=True)
    return p


def container_name(lauf_id: str) -> str:
    """Gleiche Tagesnummern in unabhängigen Ablagen dürfen sich nicht stören."""
    bereich = hashlib.sha256(os.fsencode(ablage().resolve())).hexdigest()[:20]
    return f"werkbank-{bereich}-{lauf_id}"


def _jetzt() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _schreibe_json(pfad: Path, daten: dict) -> None:
    tmp = pfad.with_suffix(".tmp")
    tmp.write_text(json.dumps(daten, ensure_ascii=False, indent=2))
    os.replace(tmp, pfad)


def lies_json(pfad: Path) -> dict:
    return json.loads(pfad.read_text())


# ---------------------------------------------------------------- Prüfungen

def pruefe_projekt(projekt: str) -> Path:
    p = Path(projekt).expanduser().resolve()
    home = Path.home().resolve()
    if not p.is_dir():
        raise WerkbankFehler(f"Projekt nicht gefunden oder kein Ordner: {p}")
    if p == home or home not in p.parents:
        raise WerkbankFehler("Projekt muss ein Unterordner von ~ sein (nicht ~ selbst).")
    rel = p.relative_to(home).as_posix()
    for g in _GESPERRT:
        if rel == g or rel.startswith(g + "/"):
            raise WerkbankFehler(f"Gesperrter Bereich: ~/{g}")
    geheim = nachweis.geheim_ordner().resolve()
    if geheim == p or geheim in p.parents or p in geheim.parents:
        raise WerkbankFehler("Schlüsselverzeichnis und Projekt müssen getrennt sein.")
    if ablage().resolve() in (p, *p.parents) or p in ablage().resolve().parents:
        raise WerkbankFehler("Die Werkbank-Ablage selbst kann kein Projekt sein.")
    return p


def pruefe_lauf_id(lauf_id: str) -> Path:
    if not lauf_id or "/" in lauf_id or lauf_id.startswith("."):
        raise WerkbankFehler(f"Ungültige lauf_id: {lauf_id!r}")
    d = ablage() / "laeufe" / lauf_id
    if not (d / "lauf.json").is_file():
        raise WerkbankFehler(f"Unbekannter Lauf: {lauf_id}")
    return d


# ---------------------------------------------------------------- Kopie

def _git(projekt: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(projekt), *args],
                          capture_output=True, text=False, timeout=60)


def _dateiliste(projekt: Path) -> tuple[list[str], dict]:
    """Liefert die zu kopierenden Dateien und Git-Infos.

    Git-Projekt: alle verfolgten + neue, nicht ignorierten Dateien
    (also inkl. ungespeicherter Änderungen, ohne .git und ohne Ignoriertes).
    Sonst: alles ausser .git.
    """
    r = _git(projekt, "rev-parse", "--show-toplevel")
    if r.returncode == 0 and Path(r.stdout.decode().strip()).resolve() == projekt:
        ls = _git(projekt, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        dateien = [d for d in ls.stdout.decode().split("\0") if d]
        commit = _git(projekt, "rev-parse", "HEAD")
        status = _git(projekt, "status", "--porcelain")
        info = {
            "git": True,
            "commit": commit.stdout.decode().strip() if commit.returncode == 0 else None,
            "unsauber": bool(status.stdout.strip()),
        }
        # gelöschte, aber noch verfolgte Dateien überspringen
        dateien = [d for d in dateien if (projekt / d).is_file() or (projekt / d).is_symlink()]
        return sorted(set(dateien)), info
    dateien = []
    for wurzel, ordner, namen in os.walk(projekt):
        ordner[:] = [o for o in ordner if o not in _OHNE_GIT_ORDNER]
        for o in list(ordner):  # Symlinks auf Ordner als Symlink übernehmen, nicht verfolgen
            if os.path.islink(os.path.join(wurzel, o)):
                dateien.append(os.path.relpath(os.path.join(wurzel, o), projekt))
                ordner.remove(o)
        for n in namen:
            if n in _OHNE_GIT_DATEIEN or n.startswith(".env."):
                continue
            dateien.append(os.path.relpath(os.path.join(wurzel, n), projekt))
    return sorted(dateien), {"git": False, "commit": None, "unsauber": None}


def _sha256(pfad: Path) -> str:
    h = hashlib.sha256()
    with open(pfad, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def pruefsummen(wurzel: Path) -> dict[str, str]:
    """Prüfsummen unter wurzel – dieselbe Routine wie für Manifest und Patch-Abgleich
    (Symlinks auch auf Ordner, Sonderdateien, Ausführungsrecht)."""
    return nachweis.baum_pruefsummen(wurzel)


def kopiere_projekt(projekt: Path, ziel: Path) -> dict:
    dateien, info = _dateiliste(projekt)
    gesamt = sum((projekt / d).lstat().st_size for d in dateien)
    if gesamt > MAX_KOPIE_BYTES:
        raise WerkbankFehler(
            f"Projekt zu gross für die Kopie ({gesamt // MB} MB > {MAX_KOPIE_BYTES // MB} MB). "
            "Grosse Daten in .gitignore aufnehmen.")
    ziel.mkdir(parents=True)
    for rel in dateien:
        q = projekt / rel
        z = ziel / rel
        z.parent.mkdir(parents=True, exist_ok=True)
        if q.is_symlink():
            os.symlink(os.readlink(q), z)
        else:
            shutil.copy2(q, z)
    info["dateien"] = len(dateien)
    info["bytes"] = gesamt
    return info


# ---------------------------------------------------------------- Spielerkennung

def laufendes_spiel() -> str | None:
    """Name eines laufenden Spiels/Spielstarters oder None.

    WERKBANK_SPIEL=0 schaltet die Erkennung aus, WERKBANK_SPIEL=<name> erzwingt sie (Tests).
    """
    zwang = os.environ.get("WERKBANK_SPIEL")
    if zwang == "0":
        return None
    if zwang:
        return zwang
    for eintrag in os.scandir("/proc"):
        if not eintrag.name.isdigit():
            continue
        try:
            comm = Path(eintrag.path, "comm").read_text().strip().lower()
            if comm in SPIEL_PROZESSE:
                return comm
            cmd = Path(eintrag.path, "cmdline").read_bytes()
        except OSError:
            continue
        name = cmd.split(b"\0", 1)[0].rsplit(b"/", 1)[-1].rsplit(b"\\", 1)[-1].decode(
            "utf-8", "replace").lower()
        if name in SPIEL_PROZESSE:
            return name
        if comm == STEAM_REAPER[0] and STEAM_REAPER[1] in cmd.split(b"\0"):
            return "steam-spiel"
    return None


def waehle_profil(angefordert: str) -> dict:
    if angefordert not in PROFILE:
        raise WerkbankFehler(f"Unbekanntes Profil {angefordert!r}. Verfügbar: {', '.join(PROFILE)}")
    spiel = laufendes_spiel()
    profil = "leise" if spiel and angefordert != "leise" else angefordert
    return {"angefordert": angefordert, "profil": profil, "spiel": spiel,
            "herabgestuft": profil != angefordert}


# ---------------------------------------------------------------- Platte

_KEINE_PLATTE = ("loop", "zram", "ram", "sr", "fd", "nbd")


def platten() -> list[str]:
    """Alle echten Platten (/dev/...) für die IO-Drossel – unabhängig davon, wo die Ablage liegt."""
    try:
        zeilen = subprocess.run(["lsblk", "-dno", "NAME,TYPE"], capture_output=True, text=True,
                                timeout=10).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for z in zeilen:
        teile = z.split()
        if len(teile) == 2 and teile[1] == "disk" and not teile[0].startswith(_KEINE_PLATTE):
            if os.path.exists(f"/dev/{teile[0]}"):
                out.append(f"/dev/{teile[0]}")
    return sorted(out)


def profile_uebersicht() -> dict:
    return {
        "profile": PROFILE,
        "standard": "leise",
        "spiel_erkannt": laufendes_spiel(),
        "regel": "Läuft ein Spiel, werden normal/voll automatisch auf leise herabgestuft.",
        "io_platten": platten(),
        **({"io_drossel": "nicht wirksam: keine Platte erkannt"} if not platten() else {}),
        "standard_image": STANDARD_IMAGE,
    }


# ---------------------------------------------------------------- Lauf

def _neue_id() -> str:
    tag = _dt.datetime.now().strftime("%Y%m%d")
    laeufe = ablage() / "laeufe"
    n = 1
    while True:
        kandidat = f"wb-{tag}-{n:04d}"
        try:
            (laeufe / kandidat).mkdir()
            return kandidat
        except FileExistsError:
            n += 1


def image_kennung(image: str) -> tuple[str, str] | None:
    """(Digest, Image-ID) eines lokal vorhandenen Images, sonst None."""
    r = subprocess.run(["podman", "image", "inspect", image, "--format", "{{.Digest}} {{.Id}}"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    digest, image_id = r.stdout.split()[:2]
    return digest, image_id


def starte_lauf(projekt: str, befehl: str, timeout: int = STANDARD_TIMEOUT,
                image: str = STANDARD_IMAGE, profil: str = "leise", netz: bool = False) -> dict:
    if not befehl or not befehl.strip():
        raise WerkbankFehler("Befehl fehlt.")
    if not isinstance(netz, bool):
        raise WerkbankFehler("netz muss true oder false sein.")
    if netz and os.environ.get("WERKBANK_NETZ_ERLAUBT") != "1":
        raise WerkbankFehler("Netz gesperrt. Betreiber kann WERKBANK_NETZ_ERLAUBT=1 setzen.")
    wahl = waehle_profil(profil)
    timeout = int(timeout)
    if not 1 <= timeout <= MAX_TIMEOUT:
        raise WerkbankFehler(f"timeout muss zwischen 1 und {MAX_TIMEOUT} Sekunden liegen.")
    p = pruefe_projekt(projekt)
    kennung = image_kennung(image)
    if kennung is None:
        hinweis = " – bauen mit images/bauen.sh" if image == STANDARD_IMAGE else ""
        raise WerkbankFehler(f"Image nicht lokal vorhanden: {image}{hinweis}. "
                             "Die Werkbank lädt nichts nach.")

    lauf_id = _neue_id()
    d = ablage() / "laeufe" / lauf_id
    try:
        kopie = kopiere_projekt(p, d / "vorher")
        # btrfs: Reflink-Kopie kostet fast keinen Platz.
        subprocess.run(["cp", "-a", "--reflink=auto", str(d / "vorher"), str(d / "arbeit")],
                       check=True, capture_output=True, timeout=600)
        _schreibe_json(d / "ausgang.json", pruefsummen(d / "arbeit"))
        auftrag = {
            "lauf_id": lauf_id,
            "projekt": str(p),
            "befehl": befehl,
            "image": image,
            "image_digest": kennung[0],
            "image_id": kennung[1],
            "profil": wahl["profil"],
            "profil_angefordert": wahl["angefordert"],
            "herabgestuft": wahl["herabgestuft"],
            "spiel": wahl["spiel"],
            "grenzen": PROFILE[wahl["profil"]],
            "io_platten": platten(),
            "netz": netz,
            "timeout_s": timeout,
            "kopie": kopie,
            "angelegt": _jetzt(),
        }
        _schreibe_json(d / "lauf.json", auftrag)
        _schreibe_json(d / "status.json", {"status": "wartet", "aktualisiert": _jetzt()})
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise

    # Runner abgetrennt starten, mit niedrigster Priorität.
    with open(d / "runner.log", "ab") as rl:
        subprocess.Popen(
            ["nice", "-n", "19", sys.executable, "-m", "werkbank.runner", str(d)],
            stdin=subprocess.DEVNULL, stdout=rl, stderr=rl,
            start_new_session=True, close_fds=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
        )
    antwort = {"lauf_id": lauf_id, "status": "wartet", "profil": wahl["profil"],
               "kopie": kopie, "image_digest": kennung[0]}
    if wahl["herabgestuft"]:
        antwort["hinweis"] = (f"Spiel erkannt ({wahl['spiel']}): Profil {wahl['angefordert']} "
                              "auf leise herabgestuft.")
    if not auftrag["io_platten"] and PROFILE[wahl["profil"]].get("io_schreiben"):
        antwort["io_drossel"] = "nicht wirksam: keine Platte erkannt (z. B. nur Netz-Dateisystem)"
    if netz:
        antwort["netz"] = "an (auf Antrag) – im Nachweis vermerkt"
    return antwort


def status(lauf_id: str) -> dict:
    d = pruefe_lauf_id(lauf_id)
    st = lies_json(d / "status.json")
    return {"lauf_id": lauf_id, **st}


def _log_ende(log: Path, zeilen: int = 30) -> list[str]:
    if not log.exists():
        return []
    with open(log, "rb") as f:
        f.seek(0, 2)
        groesse = f.tell()
        f.seek(max(0, groesse - 64 * 1024))
        text = f.read().decode("utf-8", "replace")
    return text.splitlines()[-zeilen:]


def ergebnis(lauf_id: str) -> dict:
    d = pruefe_lauf_id(lauf_id)
    auftrag = lies_json(d / "lauf.json")
    st = lies_json(d / "status.json")
    out = {
        "lauf_id": lauf_id,
        "status": st["status"],
        "exit": st.get("exit"),
        "dauer_s": st.get("dauer_s"),
        "profil": auftrag["profil"],
        "herabgestuft": auftrag.get("herabgestuft", False),
        "netz": auftrag.get("netz", False),
        "befehl": auftrag["befehl"],
        "projekt_commit": auftrag["kopie"].get("commit"),
        "projekt_unsauber": auftrag["kopie"].get("unsauber"),
        "image_digest": auftrag["image_digest"],
    }
    if st["status"] in ("wartet", "laeuft"):
        out["hinweis"] = "Lauf noch nicht beendet – später erneut abfragen."
        return out
    if auftrag.get("herabgestuft"):
        out["spiel"] = auftrag.get("spiel")
    if not auftrag.get("io_platten", [auftrag.get("io_platte")] if auftrag.get("io_platte") else [])\
            and auftrag["grenzen"].get("io_schreiben"):
        out["io_drossel"] = "nicht wirksam (keine Platte erkannt)"
    for k in ("tests", "tests_herkunft", "fehlschlaege", "widerspruch", "patch_nicht_enthalten"):
        if k in st:
            out[k] = st[k]
    out["log_ende"] = _log_ende(d / "log.txt")
    out["geaendert"] = st.get("geaendert", {})
    if st.get("meldung"):
        out["meldung"] = st["meldung"]
    if (d / "manifest.json").exists():
        out["nachweis_sha256"] = nachweis._sha_datei(d / "manifest.json")
    return out


MAX_LOG_ZEILEN = 1000
MAX_PATCH_ZEICHEN = 200_000


def log_ausschnitt(lauf_id: str, von: int = 1, anzahl: int = 200) -> dict:
    """Zeilen von..von+anzahl-1 des Logs (1-basiert), höchstens MAX_LOG_ZEILEN."""
    d = pruefe_lauf_id(lauf_id)
    von, anzahl = max(1, int(von)), max(1, min(int(anzahl), MAX_LOG_ZEILEN))
    log = d / "log.txt"
    zeilen: list[str] = []
    gesamt = 0
    if log.exists():
        with open(log, "rb") as f:
            for gesamt, roh in enumerate(f, 1):
                if von <= gesamt < von + anzahl:
                    z = roh.decode("utf-8", "replace").rstrip("\n")
                    zeilen.append(z[:2000])
    return {"lauf_id": lauf_id, "von": von, "bis": von + len(zeilen) - 1,
            "zeilen_gesamt": gesamt, "zeilen": zeilen}


def patch_holen(lauf_id: str) -> dict:
    d = pruefe_lauf_id(lauf_id)
    st = lies_json(d / "status.json")
    if st["status"] in ("wartet", "laeuft"):
        return {"lauf_id": lauf_id, "hinweis": "Lauf noch nicht beendet."}
    p = d / "patch.diff"
    roh = p.read_bytes() if p.exists() else b""
    out = {"lauf_id": lauf_id, "datei": str(p), "bytes": len(roh),
           "sha256": hashlib.sha256(roh).hexdigest(),
           "anwenden": f"git -C <projekt> apply --binary {p}",
           "hinweis": "Nur zum Anschauen. Die Werkbank schreibt nie ins Original zurück."}
    try:
        text = roh.decode("utf-8")
        out.update(kodierung="utf-8", patch=text[:MAX_PATCH_ZEICHEN],
                   abgeschnitten=len(text) > MAX_PATCH_ZEICHEN)
    except UnicodeDecodeError:
        # Kein Ersetzen von Bytes: lieber base64, damit Anzeige und Datei identisch bleiben.
        b64 = base64.b64encode(roh).decode()
        out.update(kodierung="base64", patch=None, patch_base64=b64[:MAX_PATCH_ZEICHEN],
                   abgeschnitten=len(b64) > MAX_PATCH_ZEICHEN)
        out["hinweis"] += " Patch enthält Bytes, die kein UTF-8 sind – daher base64."
    if st.get("patch_nicht_enthalten"):
        out["nicht_enthalten"] = st["patch_nicht_enthalten"]
        out["hinweis"] += " Einige Einträge kann git nicht abbilden, siehe nicht_enthalten."
    return out


def nachweis_pruefen(lauf_id: str, anker: str | None = None) -> dict:
    d = pruefe_lauf_id(lauf_id)
    if anker is not None and (len(anker) != 64 or any(c not in "0123456789abcdef" for c in anker)):
        raise WerkbankFehler("anker muss ein kette_kopf sein (64 Hex-Zeichen).")
    return nachweis.pruefe_lauf(ablage(), d, lauf_id, pruefsummen(d / "arbeit"), anker)


def abbrechen(lauf_id: str) -> dict:
    d = pruefe_lauf_id(lauf_id)
    st = lies_json(d / "status.json")
    if st["status"] not in ("wartet", "laeuft"):
        return {"lauf_id": lauf_id, "status": st["status"], "hinweis": "Lauf war schon beendet."}
    (d / "abbrechen").touch()
    subprocess.run(["podman", "kill", container_name(lauf_id)],
                   capture_output=True, timeout=60)
    return {"lauf_id": lauf_id, "status": "abbruch_angefordert"}
