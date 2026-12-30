"""Änderungen eines Laufs als vollständiger, byte-genauer git-Patch (vorher/ -> arbeit/).

Der Index wird SELBST gebaut (`hash-object --no-filters` + `update-index --index-info`), damit
weder Projekt-.gitattributes (text/eol/filter) noch .gitignore noch irgendeine git-Konfiguration
die Bytes verändern. `diff-tree --binary` im leeren Bare-Repo ohne Attribut-Quelle erzeugt dann
den Patch. Was git grundsätzlich nicht abbilden kann (Ordner namens .git, Sonderdateien), wird
in `nicht_enthalten` benannt.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

LEERER_BAUM = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_UMGEBUNG = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ATTR_NOSYSTEM": "1",
    "LC_ALL": "C",
}
_OPTIONEN = ["-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.hooksPath=/dev/null",
             "-c", "core.attributesFile=/dev/null", "-c", "core.quotePath=true",
             "-c", "diff.noprefix=false", "-c", "core.bigFileThreshold=2047m"]


def _git(git_dir: Path, *args: str, eingabe: bytes | None = None, index: Path | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(_UMGEBUNG, GIT_DIR=str(git_dir))
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    r = subprocess.run(["git", *_OPTIONEN, *args], env=env, input=eingabe, capture_output=True,
                       timeout=600, cwd=str(git_dir))
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:500]}")
    return r.stdout


def _eintraege(wurzel: Path) -> tuple[list[tuple[str, str, bytes]], list[str]]:
    """(Modus, Pfad, Inhalt-Quelle) aller abbildbaren Einträge + nicht abbildbare Pfade.

    Inhalt-Quelle: Dateipfad (bytes) für Dateien, Linkziel (bytes) für Symlinks."""
    liste: list[tuple[str, str, bytes]] = []
    nicht: list[str] = []
    for w_str, ordner, namen in os.walk(wurzel):
        w = Path(w_str)
        for o in list(ordner):
            p = w / o
            rel = p.relative_to(wurzel).as_posix()
            if o == ".git":
                nicht.append(rel + "/ (Ordner namens .git kann git nicht abbilden)")
                ordner.remove(o)
            elif p.is_symlink():
                liste.append(("120000", rel, os.fsencode(os.readlink(p))))
                ordner.remove(o)
        for n in namen:
            p = w / n
            rel = p.relative_to(wurzel).as_posix()
            if n == ".git":
                nicht.append(rel + " (Eintrag namens .git kann git nicht abbilden)")
            elif p.is_symlink():
                liste.append(("120000", rel, os.fsencode(os.readlink(p))))
            elif p.is_file():
                modus = "100755" if p.stat().st_mode & 0o100 else "100644"
                liste.append((modus, rel, os.fsencode(str(p))))
            else:
                nicht.append(rel + " (Sonderdatei)")
    return liste, nicht


def _baum(git_dir: Path, wurzel: Path, index: Path) -> tuple[str, list[str]]:
    liste, nicht = _eintraege(wurzel)
    dateien = [e for e in liste if e[0] != "120000"]
    links = [e for e in liste if e[0] == "120000"]
    shas: dict[str, str] = {}
    if dateien:
        # Rohbytes speichern: keine Filter, keine Zeilenend-Umwandlung, keine Attribute.
        aus = _git(git_dir, "hash-object", "-w", "--no-filters", "--stdin-paths",
                   eingabe=b"\n".join(q for _, _, q in dateien) + b"\n")
        for (_, rel, _), sha in zip(dateien, aus.decode().split()):
            shas[rel] = sha
    for _, rel, ziel in links:
        shas[rel] = _git(git_dir, "hash-object", "-w", "--no-filters", "--stdin",
                         eingabe=ziel).decode().strip()
    zeilen = b"".join(f"{modus} {shas[rel]}\t".encode() + os.fsencode(rel) + b"\0"
                      for modus, rel, _ in liste)
    if zeilen:
        _git(git_dir, "update-index", "--add", "-z", "--index-info", eingabe=zeilen, index=index)
        return _git(git_dir, "write-tree", index=index).decode().strip(), nicht
    return LEERER_BAUM, nicht


def erstelle(vorher: Path, arbeit: Path, geaendert: dict[str, list[str]] | None = None) -> tuple[str, list[str]]:
    """Liefert (Patchtext, nicht enthaltene Einträge der Arbeitskopie)."""
    tmp = Path(tempfile.mkdtemp(prefix="werkbank-patch-"))
    try:
        git_dir = tmp / "repo.git"
        git_dir.mkdir()
        _git(git_dir, "init", "-q", "--bare")
        _git(git_dir, "mktree", eingabe=b"")  # leerer Baum existiert, auch für die Attribut-Quelle
        alt, _ = _baum(git_dir, vorher, tmp / "index-vorher")
        neu, nicht = _baum(git_dir, arbeit, tmp / "index-arbeit")
        text = _git(git_dir, "--attr-source", LEERER_BAUM, "diff-tree", "-p", "--binary", "--full-index",
                    "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "-r", alt, neu)
        return text.decode("utf-8", "surrogateescape"), sorted(nicht)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
