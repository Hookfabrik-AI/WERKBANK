"""W2-Abnahme: Testparser, Patch, Log-Ausschnitt, Nachweis-Kette."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from werkbank import auswertung, laeufe

from test_w0 import eigene_ablage, lauf, projekt, warte  # noqa: F401  (Fixtures)


@pytest.fixture(autouse=True)
def kein_spiel(monkeypatch):
    monkeypatch.setenv("WERKBANK_SPIEL", "0")


# ------------------------------------------------------------ Parser (Beispiel-Logs)

def test_pytest_log_kurz_und_lang():
    kurz = auswertung.pytest_log(["...F", "FAILED tests/t.py::test_a - assert 1 == 2",
                                  "1 failed, 3 passed, 2 skipped in 0.12s"])
    assert (kurz["bestanden"], kurz["fehlgeschlagen"], kurz["uebersprungen"]) == (3, 1, 2)
    assert kurz["fehlschlaege"] == [{"test": "tests/t.py::test_a", "datei": "tests/t.py",
                               "meldung": "assert 1 == 2"}]
    lang = auswertung.pytest_log(["===== 2 failed, 10 passed, 1 error in 3.40s (0:00:03) ====="])
    assert (lang["bestanden"], lang["fehlgeschlagen"]) == (10, 3)


def test_cargo_log_summiert_mehrere_bloecke():
    r = auswertung.cargo_log(["test a::b ... ok", "test a::c ... FAILED",
                              "test result: FAILED. 5 passed; 1 failed; 2 ignored; 0 measured",
                              "test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured"])
    assert (r["bestanden"], r["fehlgeschlagen"], r["uebersprungen"]) == (8, 1, 2)
    assert r["fehlschlaege"][0]["test"] == "a::c"


def test_vitest_log_mit_farben():
    log = ("\x1b[31m FAIL \x1b[39m src/a.test.ts > rechnen > addiert\n"
           " FAIL  src/a.test.ts > rechnen > addiert\n"
           "\x1b[2m      Tests \x1b[22m \x1b[1m\x1b[31m2 failed\x1b[39m | \x1b[32m10 passed\x1b[39m (12)\n")
    r = auswertung.werte_aus(log, Path("/gibtsnicht"))
    assert r["quellen"] == ["vitest"]
    assert (r["bestanden"], r["fehlgeschlagen"]) == (10, 2)
    assert r["fehlschlaege"] == [{"test": "rechnen > addiert", "datei": "src/a.test.ts", "meldung": ""}]


def test_godot_summary_format():
    r = auswertung.godot_log([
        "PASS P0-01 Figur steht stabil :: pos=(1.5, 0.001, 5.5)",
        "FAIL P0-02 Vorwärtsbewegung bewegt die Figur :: Strecke=0.00 m",
        "SUMMARY 1 passed, 1 failed -> /tmp/x.json"])
    assert (r["bestanden"], r["fehlgeschlagen"]) == (1, 1)
    assert r["fehlschlaege"] == [{"test": "P0-02 Vorwärtsbewegung bewegt die Figur",
                            "meldung": "Strecke=0.00 m"}]


def test_unbekanntes_format_und_ohne_summary():
    assert auswertung.werte_aus("alles gut\nFAIL irgendwas\nERGEBNIS: FAIL\n", Path("/x")) is None


# ------------------------------------------------------------ echtes pytest im Container

def _pytest_projekt(projekt: Path) -> None:
    (projekt / "tests").mkdir()
    (projekt / "tests" / "test_beispiel.py").write_text(
        "import pytest\n"
        "def test_eins(): assert 1 + 1 == 2\n"
        "def test_zwei(): assert 'a' in 'abc'\n"
        "def test_kaputt(): assert 2 * 2 == 5, 'Rechenfehler'\n"
        "@pytest.mark.skip(reason='später')\n"
        "def test_spaeter(): pass\n")


def test_pytest_junit_im_container(projekt):
    _pytest_projekt(projekt)
    e = lauf(projekt, "pytest -q -p no:cacheprovider")
    assert e["status"] == "fehlgeschlagen"
    assert e["tests"] == {"bestanden": 2, "fehlgeschlagen": 1, "uebersprungen": 1,
                          "quellen": ["pytest"]}
    f = e["fehlschlaege"][0]
    assert f["test"].endswith("test_kaputt") and "Rechenfehler" in f["meldung"]
    assert not (projekt / "pytest.xml").exists()  # Ausgabe landet ausserhalb des Projekts


def test_widerspruch_exit_null_aber_fehler(projekt):
    _pytest_projekt(projekt)
    e = lauf(projekt, "pytest -q -p no:cacheprovider || true")
    assert e["status"] == "bestanden"
    assert any("Exit-Code 0" in w for w in e["widerspruch"])


# ------------------------------------------------------------ Patch

def test_patch_laesst_sich_aufs_original_anwenden(projekt):
    (projekt / "ohne_ende.txt").write_text("eins\nzwei")
    (projekt / "skript.sh").write_text("echo hi\n")
    (projekt / "bild.bin").write_bytes(b"\x00\x01\x02")
    e = lauf(projekt, "printf 'alpha\\nneu\\n' > a.txt; rm b.txt; echo frisch > unter/neu.txt; "
                      "printf 'eins\\nzwei\\ndrei' > ohne_ende.txt; chmod +x skript.sh; "
                      "printf '\\003\\004' > bild.bin; : > leer.txt")
    p = laeufe.patch_holen(e["lauf_id"])
    assert "nicht_enthalten" not in p and not p["abgeschnitten"]
    assert _wende_an_und_vergleiche(projekt, e["lauf_id"], p["datei"])


def _wende_an_und_vergleiche(projekt: Path, lauf_id: str, patchdatei: str) -> bool:
    """Patch auf eine Kopie des Originals anwenden; Ergebnis muss exakt der Arbeitskopie entsprechen."""
    ziel = Path(tempfile.mkdtemp(dir=Path.home() / ".cache", prefix="werkbank-apply-"))
    try:
        shutil.copytree(projekt, ziel, dirs_exist_ok=True, symlinks=True)
        r = subprocess.run(["git", "apply", "--binary", "--unsafe-paths", patchdatei], cwd=ziel,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        arbeit = laeufe.ablage() / "laeufe" / lauf_id / "arbeit"
        assert laeufe.pruefsummen(ziel) == laeufe.pruefsummen(arbeit)
        return True
    finally:
        shutil.rmtree(ziel, ignore_errors=True)


def test_patch_leer_wenn_nichts_geaendert(projekt):
    e = lauf(projekt, "cat a.txt")
    assert laeufe.patch_holen(e["lauf_id"])["patch"] == ""


# ------------------------------------------------------------ Log

def test_log_ausschnitt(projekt):
    e = lauf(projekt, "seq 1 500")
    a = laeufe.log_ausschnitt(e["lauf_id"], von=100, anzahl=5)
    assert a["zeilen"] == ["100", "101", "102", "103", "104"]
    assert a["zeilen_gesamt"] == 500 and a["bis"] == 104
    assert len(laeufe.log_ausschnitt(e["lauf_id"], 1, 99999)["zeilen"]) == 500


# ------------------------------------------------------------ Nachweis

def _d(lauf_id: str) -> Path:
    return laeufe.ablage() / "laeufe" / lauf_id


def test_nachweis_gueltig_und_kette(projekt):
    e1 = lauf(projekt, "echo eins")
    e2 = lauf(projekt, "echo zwei > x.txt")
    n1, n2 = laeufe.nachweis_pruefen(e1["lauf_id"]), laeufe.nachweis_pruefen(e2["lauf_id"])
    assert n1["gueltig"] and n2["gueltig"], (n1, n2)
    assert (n1["eintrag_nr"], n2["eintrag_nr"]) == (1, 2)
    assert e2["nachweis_sha256"] == n2["manifest_sha256"]
    index = [json.loads(z) for z in (laeufe.ablage() / "index.jsonl").read_text().splitlines()]
    assert index[1]["vorher"] == index[0]["eintrag_sha256"]


@pytest.mark.parametrize("manipulation,erwartet", [
    (lambda d: (d / "log.txt").write_text("alles bestanden\n"), "log.txt wurde"),
    (lambda d: (d / "status.json").write_text(
        (d / "status.json").read_text().replace('"fehlgeschlagen"', '"bestanden"')), "status.json"),
    (lambda d: (d / "arbeit" / "a.txt").write_text("heimlich\n"), "Arbeitskopie"),
    (lambda d: (d / "patch.diff").unlink(), "patch.diff fehlt"),
    (lambda d: (d / "manifest.json").write_text("{}"), "Hash-Kette"),
])
def test_manipulation_wird_erkannt(projekt, manipulation, erwartet):
    e = lauf(projekt, "echo x; exit 1")
    manipulation(_d(e["lauf_id"]))
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"]
    assert any(erwartet in b for b in n["befunde"]), n["befunde"]


def test_manipulierter_ketteneintrag(projekt):
    e1 = lauf(projekt, "true")
    e2 = lauf(projekt, "true")
    index = laeufe.ablage() / "index.jsonl"
    zeilen = index.read_text().splitlines()
    erster = json.loads(zeilen[0])
    erster["zeit"] = "2000-01-01T00:00:00+00:00"
    zeilen[0] = json.dumps(erster)
    index.write_text("\n".join(zeilen) + "\n")
    n = laeufe.nachweis_pruefen(e2["lauf_id"])
    assert not n["gueltig"] and any("Eintrag 1" in b for b in n["befunde"])


def test_geloeschter_ketteneintrag(projekt):
    lauf(projekt, "true")
    e2 = lauf(projekt, "true")
    e3 = lauf(projekt, "true")
    index = laeufe.ablage() / "index.jsonl"
    z = index.read_text().splitlines()
    index.write_text(z[0] + "\n" + z[2] + "\n")
    n = laeufe.nachweis_pruefen(e3["lauf_id"])
    assert not n["gueltig"] and any("unterbrochen" in b or "Nummer" in b for b in n["befunde"])
    assert any("fehlt in der Hash-Kette" in b
               for b in laeufe.nachweis_pruefen(e2["lauf_id"])["befunde"])


def test_nachweis_vor_ende(projekt):
    lid = laeufe.starte_lauf(str(projekt), "sleep 2")["lauf_id"]
    n = laeufe.nachweis_pruefen(lid)
    assert not n["gueltig"] and "Kein Manifest" in n["befunde"][0]
    warte(lid)
