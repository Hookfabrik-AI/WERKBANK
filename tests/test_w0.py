"""W0-Abnahme: echte Läufe mit podman. Original bleibt unverändert."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from werkbank import laeufe
from werkbank.laeufe import WerkbankFehler


@pytest.fixture(autouse=True)
def eigene_ablage(monkeypatch):
    # Auf der echten Platte (nicht tmpfs), damit die IO-Drosselung greift wie im Betrieb.
    basis = Path.home() / ".cache"
    basis.mkdir(exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="werkbank-ablage-", dir=basis))
    geheim = Path(tempfile.mkdtemp(prefix="werkbank-geheim-", dir=basis))
    monkeypatch.setenv("WERKBANK_ABLAGE", str(d))
    monkeypatch.setenv("WERKBANK_GEHEIM", str(geheim))
    yield d
    shutil.rmtree(d, ignore_errors=True)
    shutil.rmtree(geheim, ignore_errors=True)


@pytest.fixture
def projekt():
    # Projekte müssen unter ~ liegen.
    basis = Path.home() / ".cache"
    basis.mkdir(exist_ok=True)
    p = Path(tempfile.mkdtemp(prefix="werkbank-test-", dir=basis))
    (p / "a.txt").write_text("alpha\n")
    (p / "b.txt").write_text("beta\n")
    (p / "unter").mkdir()
    (p / "unter" / "c.txt").write_text("gamma\n")
    yield p
    shutil.rmtree(p, ignore_errors=True)


def warte(lauf_id: str, grenze: float = 90) -> dict:
    ende = time.monotonic() + grenze
    while time.monotonic() < ende:
        st = laeufe.status(lauf_id)
        if st["status"] not in ("wartet", "laeuft"):
            return laeufe.ergebnis(lauf_id)
        time.sleep(0.3)
    raise AssertionError(f"Lauf {lauf_id} nicht fertig geworden")


def lauf(projekt: Path, befehl: str, **kw) -> dict:
    return warte(laeufe.starte_lauf(str(projekt), befehl, **kw)["lauf_id"])


# ------------------------------------------------------------ Grundablauf

def test_bestanden_mit_log_und_neuer_datei(projekt):
    e = lauf(projekt, "cat a.txt; echo hallo > neu.txt")
    assert e["status"] == "bestanden" and e["exit"] == 0
    assert "alpha" in e["log_ende"]
    assert e["geaendert"]["neu"] == ["neu.txt"]
    assert not (projekt / "neu.txt").exists()
    assert e["image_digest"].startswith("sha256:")


def test_fehlgeschlagen_liefert_exit_code(projekt):
    e = lauf(projekt, "echo kaputt >&2; exit 3")
    assert e["status"] == "fehlgeschlagen" and e["exit"] == 3
    assert "kaputt" in e["log_ende"]


def test_original_bleibt_unveraendert(projekt):
    vorher = laeufe.pruefsummen(projekt)
    e = lauf(projekt, "echo neu > a.txt; rm b.txt; rm -r unter")
    assert e["status"] == "bestanden"
    assert laeufe.pruefsummen(projekt) == vorher
    assert e["geaendert"]["geaendert"] == ["a.txt"]
    assert e["geaendert"]["geloescht"] == ["b.txt", "unter/c.txt"]


def test_status_waehrend_des_laufs(projekt):
    lid = laeufe.starte_lauf(str(projekt), "sleep 3")["lauf_id"]
    zwischen = laeufe.ergebnis(lid)
    assert zwischen["status"] in ("wartet", "laeuft") and "hinweis" in zwischen
    assert warte(lid)["status"] == "bestanden"


# ------------------------------------------------------------ Isolation

def test_kein_netz(projekt):
    e = lauf(projekt, "ls /sys/class/net")
    assert e["log_ende"] == ["lo"]


def test_home_und_geheimnisse_nicht_sichtbar(projekt):
    home = Path.home()
    e = lauf(projekt, f"test ! -e {home}/.ssh && test ! -e {home}/.config && echo dicht")
    assert e["status"] == "bestanden" and "dicht" in e["log_ende"]


def test_wurzel_nur_lesbar(projekt):
    e = lauf(projekt, "touch /usr/x")
    assert e["status"] == "fehlgeschlagen"


def test_grenzen_im_cgroup(projekt):
    e = lauf(projekt, "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max")
    assert e["status"] == "bestanden"
    assert e["log_ende"][0].split() == ["200000", "100000"]  # 2 Kerne
    assert e["log_ende"][1] == str(4 * 1024**3)
    assert e["log_ende"][2] == "512"


def test_keine_root_rechte(projekt):
    e = lauf(projekt, "id -u; grep CapEff /proc/self/status")
    assert e["log_ende"][0] != "0"
    assert e["log_ende"][1].split()[1] == "0000000000000000"


# ------------------------------------------------------------ Abbruch

def test_zeitueberschreitung(projekt):
    e = lauf(projekt, "sleep 60", timeout=2)
    assert e["status"] == "zeitueberschreitung"
    assert e["dauer_s"] < 30


def test_abbrechen(projekt):
    lid = laeufe.starte_lauf(str(projekt), "sleep 60")["lauf_id"]
    for _ in range(100):
        if laeufe.status(lid)["status"] == "laeuft":
            break
        time.sleep(0.1)
    time.sleep(1)
    assert laeufe.abbrechen(lid)["status"] == "abbruch_angefordert"
    assert warte(lid)["status"] == "abgebrochen"


# ------------------------------------------------------------ Git-Kopie

def test_git_kopie_mit_aenderungen_ohne_ignoriertes(projekt):
    g = ["git", "-C", str(projekt)]
    subprocess.run([*g, "init", "-q"], check=True)
    (projekt / ".gitignore").write_text("geheim.txt\n")
    (projekt / "geheim.txt").write_text("nicht kopieren\n")
    subprocess.run([*g, "add", "."], check=True)
    subprocess.run([*g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                   check=True)
    (projekt / "a.txt").write_text("ungespeichert\n")
    (projekt / "frisch.txt").write_text("neu, unverfolgt\n")

    e = lauf(projekt, "cat a.txt; ls -a")
    zeilen = e["log_ende"]
    assert "ungespeichert" in zeilen
    assert "frisch.txt" in zeilen
    assert "geheim.txt" not in zeilen and ".git" not in zeilen
    assert len(e["projekt_commit"]) == 40 and e["projekt_unsauber"] is True


# ------------------------------------------------------------ Eingaben

@pytest.mark.parametrize("pfad", ["~", "~/.ssh", "~/.config/irgendwas", "/etc", "/tmp",
                                  "~/gibt-es-nicht-4711"])
def test_gesperrte_oder_falsche_projekte(pfad):
    with pytest.raises(WerkbankFehler):
        laeufe.starte_lauf(pfad, "true")


def test_falsche_eingaben(projekt):
    for kw in ({"befehl": " "}, {"befehl": "true", "timeout": 0},
               {"befehl": "true", "profil": "turbo"},
               {"befehl": "true", "image": "gibtsnicht/xyz:0"}):
        with pytest.raises(WerkbankFehler):
            laeufe.starte_lauf(str(projekt), **kw)
    for lid in ("../x", "", ".versteckt", "wb-00000000-9999"):
        with pytest.raises(WerkbankFehler):
            laeufe.status(lid)


# ------------------------------------------------------------ MCP-Schicht

def test_mcp_werkzeuge():
    from werkbank.server import mcp
    namen = {t.name for t in asyncio.run(mcp.list_tools())}
    assert namen == {"werkbank_lauf", "werkbank_status", "werkbank_ergebnis",
                     "werkbank_abbrechen", "werkbank_profile", "werkbank_log",
                     "werkbank_patch", "werkbank_nachweis"}


def test_mcp_fehler_als_antwort():
    from werkbank import server
    assert "fehler" in server.werkbank_lauf("~/.ssh", "true")
    assert "fehler" in server.werkbank_status("../x")
