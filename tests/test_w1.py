"""W1-Abnahme: Profile, Drosselung (gemessen), Spielerkennung, Kopierfilter."""

from __future__ import annotations

import os
import sys
import subprocess
import time
from pathlib import Path

import pytest

from werkbank import laeufe
from werkbank.laeufe import WerkbankFehler

from test_w0 import eigene_ablage, lauf, projekt, warte  # noqa: F401  (Fixtures)

CGROUP = ("cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.weight /sys/fs/cgroup/cpu.idle "
          "/sys/fs/cgroup/memory.max; echo io=$(cat /sys/fs/cgroup/io.max)")


@pytest.fixture
def kein_spiel(monkeypatch):
    monkeypatch.setenv("WERKBANK_SPIEL", "0")


# ------------------------------------------------------------ Profile im cgroup

def test_leise_grenzen(projekt, kein_spiel):
    z = lauf(projekt, CGROUP)["log_ende"]
    assert z[0] == "200000 100000"
    assert z[2] == "1"                      # cpu.idle
    assert z[3] == str(4 * 1024**3)
    assert "rbps=209715200" in z[4] and "wbps=52428800" in z[4]


def test_normal_grenzen(projekt, kein_spiel):
    e = lauf(projekt, CGROUP, profil="normal")
    z = e["log_ende"]
    assert e["profil"] == "normal" and not e["herabgestuft"]
    assert z[0] == f"{min(6, os.cpu_count()) * 100000} 100000"
    assert z[1] == "20" and z[2] == "0"
    assert z[3] == str(12 * 1024**3)
    assert "wbps=209715200" in z[4]


def test_voll_grenzen(projekt, kein_spiel):
    z = lauf(projekt, CGROUP, profil="voll")["log_ende"]
    assert z[0] == f"{(os.cpu_count() - 2) * 100000} 100000"
    assert z[1] == "100"
    assert "wbps" not in z[4]               # Platte unbegrenzt


# ------------------------------------------------------------ Spielerkennung

def test_herabstufung_bei_spiel(projekt, monkeypatch):
    monkeypatch.setenv("WERKBANK_SPIEL", "testspiel")
    start = laeufe.starte_lauf(str(projekt), CGROUP, profil="voll")
    assert start["profil"] == "leise" and "herabgestuft" in start["hinweis"]
    e = warte(start["lauf_id"])
    assert e["herabgestuft"] is True and e["spiel"] == "testspiel"
    assert e["log_ende"][0] == "200000 100000"


def test_leise_bleibt_leise_bei_spiel(projekt, monkeypatch):
    monkeypatch.setenv("WERKBANK_SPIEL", "testspiel")
    e = lauf(projekt, "true")
    assert e["profil"] == "leise" and e["herabgestuft"] is False


_UMBENENNEN = (
    "import ctypes, sys, time\n"
    "ctypes.CDLL(None).prctl(15, sys.argv[1].encode(), 0, 0, 0)\n"  # PR_SET_NAME
    "print('bereit', flush=True)\n"
    "time.sleep(30)\n"
)


def _als(name: str, tmp_path: Path, *args: str) -> subprocess.Popen:
    """Startet einen Prozess mit comm = name und den gegebenen Argumenten."""
    p = subprocess.Popen([sys.executable, "-c", _UMBENENNEN, name, *args],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "bereit"
    return p


@pytest.mark.parametrize("name,args", [("wineserver", ()), ("gamescope", ()),
                                       ("reaper", ("SteamLaunch",))])
def test_erkennt_echte_prozesse(tmp_path, monkeypatch, name, args):
    monkeypatch.delenv("WERKBANK_SPIEL", raising=False)
    p = _als(name, tmp_path, *args)
    try:
        assert laeufe.laufendes_spiel() is not None
    finally:
        p.kill()
        p.wait()


def test_kein_fehlalarm_durch_wort_in_befehlszeile(tmp_path, monkeypatch):
    monkeypatch.delenv("WERKBANK_SPIEL", raising=False)
    if laeufe.laufendes_spiel() is not None:
        pytest.skip("Es läuft gerade wirklich ein Spiel.")
    p = _als("harmlos", tmp_path, "SteamLaunch", "wow.exe", "gamescope")
    try:
        assert laeufe.laufendes_spiel() is None
    finally:
        p.kill()
        p.wait()


# ------------------------------------------------------------ Messungen

def test_cpu_gemessen_hoechstens_zwei_kerne(projekt, kein_spiel):
    # 6 Dauerschleifen 3 s lang; der Container darf trotzdem nur ~2 Kerne nutzen.
    befehl = ("a=$(awk '/usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat); "
              "for i in 1 2 3 4 5 6; do (while :; do :; done) & done; sleep 3; "
              "b=$(awk '/usage_usec/{print $2}' /sys/fs/cgroup/cpu.stat); "
              "kill $(jobs -p); echo $((b-a))")
    e = lauf(projekt, befehl)
    kerne = int(e["log_ende"][-1]) / 3_000_000
    assert 0 < kerne <= 2.2, kerne


def test_platte_gemessen_gedrosselt(projekt, kein_spiel):
    e = lauf(projekt, "dd if=/dev/zero of=gross.bin bs=1M count=80 oflag=direct 2>&1 | tail -1")
    zeile = e["log_ende"][-1]
    sekunden = float(zeile.split(",")[2].split()[0])
    rate_mb = 80 / sekunden
    assert rate_mb <= 60, zeile             # Grenze 50 MB/s plus Messspiel


# ------------------------------------------------------------ Kopierfilter

def test_ohne_git_kein_ballast_und_keine_env(projekt, kein_spiel):
    for o in (".venv/lib", "node_modules/x", "src/__pycache__"):
        (projekt / o).mkdir(parents=True)
        (projekt / o / "f").write_text("x")
    (projekt / ".env").write_text("GEHEIM=1\n")
    (projekt / ".env.local").write_text("GEHEIM=2\n")
    e = lauf(projekt, "find . -type f | sort")
    dateien = set(e["log_ende"])
    assert dateien == {"./a.txt", "./b.txt", "./unter/c.txt"}


def test_zu_grosses_projekt(projekt, monkeypatch, kein_spiel):
    monkeypatch.setattr(laeufe, "MAX_KOPIE_BYTES", 5)
    with pytest.raises(WerkbankFehler, match="zu gross"):
        laeufe.starte_lauf(str(projekt), "true")


def test_profile_uebersicht(kein_spiel):
    u = laeufe.profile_uebersicht()
    assert set(u["profile"]) == {"leise", "normal", "voll"} and u["standard"] == "leise"
    assert u["spiel_erkannt"] is None
