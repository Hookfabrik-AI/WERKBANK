"""Abgetrennter Runner: führt genau einen Lauf im Container aus.

Aufruf: python -m werkbank.runner <laufordner>
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from . import auswertung, nachweis, patch
from .laeufe import container_name, _jetzt, _schreibe_json, ablage, lies_json, pruefsummen

MAX_LOG_AUSWERTUNG = 20 * 1024 * 1024


def drossel_optionen(auftrag: dict) -> list[str]:
    g = auftrag["grenzen"]
    opt: list[str] = []
    if g.get("cpu_idle"):
        opt += ["--cgroup-conf", "cpu.idle=1"]
    elif g.get("cpu_gewicht"):
        opt += ["--cgroup-conf", f"cpu.weight={g['cpu_gewicht']}"]
    # Für jede echte Platte, unabhängig davon, wo die Ablage liegt.
    for platte in auftrag.get("io_platten", []):
        if g.get("io_lesen"):
            opt += ["--device-read-bps", f"{platte}:{g['io_lesen']}"]
        if g.get("io_schreiben"):
            opt += ["--device-write-bps", f"{platte}:{g['io_schreiben']}"]
    return opt


def podman_befehl(auftrag: dict, arbeit: Path, ausgabe: Path | None = None) -> list[str]:
    ausgabe = ausgabe or arbeit.parent / "ausgabe"
    g = auftrag["grenzen"]
    return [
        "podman", "run", "--rm", "--init",
        "--name", container_name(auftrag['lauf_id']),
        "--network=pasta" if auftrag.get("netz") else "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--userns=keep-id",
        "--read-only",
        "--tmpfs", "/tmp:rw,size=512m",
        "--cpus", g["cpus"],
        *drossel_optionen(auftrag),
        "--memory", g["memory"],
        "--memory-swap", g["memory"],
        "--pids-limit", g["pids"],
        "--env", "HOME=/tmp",
        "--env", "WERKBANK=1",
        "--env", f"WERKBANK_PROFIL={auftrag['profil']}",
        "--env", "PYTEST_ADDOPTS=--junitxml=/werkbank-ausgabe/pytest.xml",
        "--env", "PYTHONDONTWRITEBYTECODE=1",  # kein __pycache__-Rauschen in Änderungen/Patch
        "-v", f"{arbeit}:/arbeit:Z",
        "-v", f"{ausgabe}:/werkbank-ausgabe:Z",
        "--workdir", "/arbeit",
        auftrag["image_id"],           # fest über die ID, nicht über den Tag
        "sh", "-c", auftrag["befehl"],
    ]


def vergleiche(vorher: dict[str, str], nachher: dict[str, str]) -> dict[str, list[str]]:
    return {
        "neu": sorted(set(nachher) - set(vorher)),
        "geaendert": sorted(k for k in set(vorher) & set(nachher) if vorher[k] != nachher[k]),
        "geloescht": sorted(set(vorher) - set(nachher)),
    }


def fuehre_aus(d: Path) -> None:
    auftrag = lies_json(d / "lauf.json")
    arbeit = d / "arbeit"
    (d / "ausgabe").mkdir(exist_ok=True)
    start = time.monotonic()
    _schreibe_json(d / "status.json", {"status": "laeuft", "gestartet": _jetzt(),
                                       "aktualisiert": _jetzt()})
    status, exit_code, meldung = "fehler", None, None
    try:
        with open(d / "log.txt", "wb") as log:
            proc = subprocess.Popen(podman_befehl(auftrag, arbeit), stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT)
            try:
                exit_code = proc.wait(timeout=auftrag["timeout_s"])
            except subprocess.TimeoutExpired:
                subprocess.run(["podman", "kill", container_name(auftrag['lauf_id'])],
                               capture_output=True, timeout=60)
                try:
                    exit_code = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    exit_code = proc.wait()
                status = "zeitueberschreitung"
                meldung = f"Nach {auftrag['timeout_s']} s abgebrochen."
        if status != "zeitueberschreitung":
            if (d / "abbrechen").exists():
                status, meldung = "abgebrochen", "Auf Anforderung abgebrochen."
            else:
                status = "bestanden" if exit_code == 0 else "fehlgeschlagen"
    except Exception as e:  # Werkbank-interner Fehler, nicht der des Befehls
        status, meldung = "fehler", f"{type(e).__name__}: {e}"

    zusatz: dict = {}
    try:
        endstand = pruefsummen(arbeit)
        geaendert = vergleiche(lies_json(d / "ausgang.json"), endstand)
    except Exception as e:
        endstand, geaendert = {}, {}
        meldung = (meldung + "; " if meldung else "") + f"Vergleich fehlgeschlagen: {e}"

    try:
        text, nur_benannt = patch.erstelle(d / "vorher", arbeit, geaendert)
        (d / "patch.diff").write_bytes(text.encode("utf-8", "surrogateescape"))
        if nur_benannt:
            zusatz["patch_nicht_enthalten"] = nur_benannt
    except Exception as e:
        meldung = (meldung + "; " if meldung else "") + f"Patch fehlgeschlagen: {e}"

    try:
        log = d / "log.txt"
        with open(log, "rb") as f:
            f.seek(max(0, log.stat().st_size - MAX_LOG_AUSWERTUNG))
            tests = auswertung.werte_aus(f.read().decode("utf-8", "replace"), d / "ausgabe")
        if tests:
            zusatz["tests"] = {k: tests[k] for k in
                               ("bestanden", "fehlgeschlagen", "uebersprungen", "quellen")}
            zusatz["tests_herkunft"] = {
                **tests["herkunft"],
                "hinweis": "Selbstauskunft des Befehls (Log bzw. von ihm geschriebene Datei), kein "
                           "unabhängiger Beleg; belastbar ist der Exit-Code eines fremd festgelegten Befehls.",
            }
            zusatz["fehlschlaege"] = tests["fehlschlaege"]
            widerspruch = list(tests["abweichungen"])
            if status == "bestanden" and tests["fehlgeschlagen"]:
                widerspruch.append("Exit-Code 0, aber fehlgeschlagene Tests im Log.")
            if status == "fehlgeschlagen" and not tests["fehlgeschlagen"]:
                widerspruch.append(f"Exit-Code {exit_code}, aber keine fehlgeschlagenen Tests erkannt – "
                                   "Testzahlen nicht belastbar.")
            if widerspruch:
                zusatz["widerspruch"] = widerspruch
    except Exception as e:
        meldung = (meldung + "; " if meldung else "") + f"Testauswertung fehlgeschlagen: {e}"

    _schreibe_json(d / "status.json", {
        "status": status,
        "exit": exit_code,
        "dauer_s": round(time.monotonic() - start, 2),
        "beendet": _jetzt(),
        "aktualisiert": _jetzt(),
        "geaendert": geaendert,
        **zusatz,
        **({"meldung": meldung} if meldung else {}),
    })
    _schreibe_json(d / "endstand.json", endstand)
    zeit = _jetzt()
    sha = nachweis.schreibe_manifest(d, auftrag["lauf_id"], zeit)
    try:
        nachweis.haenge_an(ablage(), auftrag["lauf_id"], sha, zeit)
    except Exception as e:  # z. B. Kette passt nicht zum Anker: nicht weiterschreiben, sichtbar melden
        (d / "nachweis_fehler.txt").write_text(f"{type(e).__name__}: {e}\n")


if __name__ == "__main__":
    fuehre_aus(Path(sys.argv[1]))
