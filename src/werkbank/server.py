"""MCP-Server der Werkbank (stdio)."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from . import laeufe
from .laeufe import WerkbankFehler

mcp = MCPServer(
    "werkbank",
    instructions=(
        "Werkbank: führt Befehle isoliert in einer Kopie des Projekts aus "
        "(Podman, standardmäßig offline, gedrosselt). Änderungen bleiben in der Kopie. "
        "Ablauf: werkbank_lauf -> werkbank_status bis beendet -> werkbank_ergebnis; "
        "bei Bedarf werkbank_log, werkbank_patch, werkbank_nachweis."
    ),
)


def _sicher(fn, *args, **kwargs) -> dict:
    try:
        return fn(*args, **kwargs)
    except WerkbankFehler as e:
        return {"fehler": str(e)}


@mcp.tool()
def werkbank_lauf(projekt: str, befehl: str, timeout: int = laeufe.STANDARD_TIMEOUT,
                  profil: str = "leise", image: str = laeufe.STANDARD_IMAGE, netz: bool = False) -> dict:
    """Startet einen Lauf: kopiert das Projekt und führt `befehl` (sh -c) darin aus.

    projekt: Ordner unter ~ (absolut oder mit ~). befehl: Shell-Befehl im Projektordner.
    profil: leise (Standard), normal oder voll. Läuft ein Spiel, wird auf leise herabgestuft.
    netz: Standard false (kein Netz). true nur bei Betreiberfreigabe und tatsächlichem Bedarf; wird vermerkt.
    Gibt sofort eine lauf_id zurück; der Lauf geht im Hintergrund weiter.
    """
    return _sicher(laeufe.starte_lauf, projekt, befehl, timeout=timeout, image=image,
                   profil=profil, netz=netz)


@mcp.tool()
def werkbank_status(lauf_id: str) -> dict:
    """Stand eines Laufs: wartet, laeuft, bestanden, fehlgeschlagen, zeitueberschreitung,
    abgebrochen oder fehler (Werkbank-intern)."""
    return _sicher(laeufe.status, lauf_id)


@mcp.tool()
def werkbank_ergebnis(lauf_id: str) -> dict:
    """Ergebnis eines beendeten Laufs: Exit-Code, Dauer, erkannte Tests (pytest, cargo, vitest,
    Godot) mit fehlschlaege-Liste, letzte Logzeilen, geänderte Dateien, Commit, Image-Digest, Nachweis-Hash."""
    return _sicher(laeufe.ergebnis, lauf_id)


@mcp.tool()
def werkbank_log(lauf_id: str, von: int = 1, anzahl: int = 200) -> dict:
    """Logausschnitt eines Laufs: Zeilen ab `von` (1-basiert), höchstens 1000 auf einmal."""
    return _sicher(laeufe.log_ausschnitt, lauf_id, von, anzahl)


@mcp.tool()
def werkbank_patch(lauf_id: str) -> dict:
    """Änderungen der Projektkopie als git-Patch. Wird nie automatisch angewendet."""
    return _sicher(laeufe.patch_holen, lauf_id)


@mcp.tool()
def werkbank_nachweis(lauf_id: str, anker: str | None = None) -> dict:
    """Prüft den Nachweis eines Laufs: Prüfsummen aller Dateien, Arbeitskopie und Hash-Kette.
    Gibt kette_kopf zurück. Wer ihn ausserhalb des Rechners notiert und später als `anker` übergibt,
    erkennt auch ein vollständiges Neuschreiben der Kette."""
    return _sicher(laeufe.nachweis_pruefen, lauf_id, anker)


@mcp.tool()
def werkbank_profile() -> dict:
    """Verfügbare Profile (leise/normal/voll) mit Grenzen, und ob gerade ein Spiel erkannt wird."""
    return _sicher(laeufe.profile_uebersicht)


@mcp.tool()
def werkbank_abbrechen(lauf_id: str) -> dict:
    """Bricht einen laufenden Lauf hart ab."""
    return _sicher(laeufe.abbrechen, lauf_id)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
