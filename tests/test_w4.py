"""W4: Befunde der Blindprüfung (Codex, 26.11.) als Regressionstests WB-01 … WB-06."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from werkbank import auswertung, laeufe, nachweis
from werkbank.laeufe import WerkbankFehler

from test_w0 import eigene_ablage, lauf, projekt, warte  # noqa: F401  (Fixtures)
from test_w2 import _wende_an_und_vergleiche


@pytest.fixture(autouse=True)
def kein_spiel(monkeypatch):
    monkeypatch.setenv("WERKBANK_SPIEL", "0")


def _d(lauf_id: str) -> Path:
    return laeufe.ablage() / "laeufe" / lauf_id


def _faelsche_lauf(d: Path) -> None:
    """Wie in WB-01: Log, Status und Arbeitskopie ändern, Endstand und Manifest neu rechnen."""
    (d / "log.txt").write_text("alles bestanden\n")
    st = json.loads((d / "status.json").read_text())
    st.update(status="bestanden", exit=0)
    (d / "status.json").write_text(json.dumps(st))
    (d / "arbeit" / "a.txt").write_text("gefälscht\n")
    (d / "endstand.json").write_text(json.dumps(laeufe.pruefsummen(d / "arbeit")))
    nachweis.schreibe_manifest(d, d.name, "2026-11-26T00:00:00+01:00")


def _kette_neu(signieren_mit: bytes | None, kopf_schreiben: bool) -> None:
    """Ganze Kette neu schreiben (Angreifer mit Schreibzugriff auf die Ablage)."""
    index = laeufe.ablage() / "index.jsonl"
    alt = [json.loads(z) for z in index.read_text().splitlines()]
    neu, vorher = [], nachweis.NULL
    for e in alt:
        m = _d(e["lauf_id"]) / "manifest.json"
        eintrag = {"nr": e["nr"], "lauf_id": e["lauf_id"], "zeit": e["zeit"], "vorher": vorher,
                   "manifest_sha256": hashlib.sha256(m.read_bytes()).hexdigest()}
        eintrag["eintrag_sha256"] = nachweis._sha_obj(eintrag)
        if signieren_mit is not None:
            eintrag["signatur"] = nachweis._signatur(signieren_mit, eintrag["eintrag_sha256"])
        elif "signatur" in e:
            eintrag["signatur"] = e["signatur"]  # alte Signatur weiterverwenden
        neu.append(eintrag)
        vorher = eintrag["eintrag_sha256"]
    index.write_text("".join(json.dumps(e) + "\n" for e in neu))
    if kopf_schreiben:
        nachweis._schreibe_kopf(laeufe.ablage(), neu[-1])


# ------------------------------------------------------------ WB-01 Nachweis

def test_wb01_neu_gerechnete_kette_ohne_schluessel(projekt):
    e = lauf(projekt, "echo echt; exit 1")
    assert laeufe.nachweis_pruefen(e["lauf_id"])["gueltig"]
    _faelsche_lauf(_d(e["lauf_id"]))
    _kette_neu(signieren_mit=None, kopf_schreiben=False)
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"]
    assert any("Signatur ungültig" in b for b in n["befunde"]), n["befunde"]
    assert any("Anker" in b for b in n["befunde"]), n["befunde"]


def test_wb01_signaturen_entfernt(projekt):
    e = lauf(projekt, "true")
    index = laeufe.ablage() / "index.jsonl"
    zeilen = [json.loads(z) for z in index.read_text().splitlines()]
    for z in zeilen:
        z.pop("signatur")
    index.write_text("".join(json.dumps(z) + "\n" for z in zeilen))
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"] and any("nicht signiert" in b for b in n["befunde"])


def test_wb01_mit_schluessel_aber_ohne_anker_zugriff(projekt):
    e = lauf(projekt, "true")
    _faelsche_lauf(_d(e["lauf_id"]))
    _kette_neu(signieren_mit=nachweis.schluessel(), kopf_schreiben=False)
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"] and any("Automatischer Anker" in b for b in n["befunde"])


def test_wb01_vollzugriff_nur_mit_eigenem_anker_erkennbar(projekt):
    e = lauf(projekt, "true")
    notiert = laeufe.nachweis_pruefen(e["lauf_id"])["kette_kopf"]  # z. B. in Commit-Nachricht
    _faelsche_lauf(_d(e["lauf_id"]))
    _kette_neu(signieren_mit=nachweis.schluessel(), kopf_schreiben=True)
    ohne = laeufe.nachweis_pruefen(e["lauf_id"])
    assert ohne["gueltig"]  # dokumentierte Grenze: Vollzugriff auf ~/.config/werkbank
    mit = laeufe.nachweis_pruefen(e["lauf_id"], anker=notiert)
    assert not mit["gueltig"] and any("Übergebener Anker" in b for b in mit["befunde"])


def test_wb01_anker_bleibt_gueltig_bei_weiteren_laeufen(projekt):
    e1 = lauf(projekt, "true")
    kopf = laeufe.nachweis_pruefen(e1["lauf_id"])["kette_kopf"]
    e2 = lauf(projekt, "true")
    n = laeufe.nachweis_pruefen(e2["lauf_id"], anker=kopf)
    assert n["gueltig"] and n["anker_geprueft"], n["befunde"]


def test_wb01_schluessel_mit_falschen_rechten(projekt):
    e = lauf(projekt, "true")
    os.chmod(nachweis.geheim_ordner() / "schluessel", 0o644)
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"] and any("0600" in b for b in n["befunde"])


def test_wb01_schluessel_fehlt(projekt):
    e = lauf(projekt, "true")
    (nachweis.geheim_ordner() / "schluessel").unlink()
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"] and any("Schlüssel fehlt" in b for b in n["befunde"])


def test_wb01_altbestand_ohne_signatur_ist_nur_hinweis(projekt):
    index = laeufe.ablage() / "index.jsonl"
    alt = {"nr": 1, "lauf_id": "wb-alt", "manifest_sha256": "0" * 64, "zeit": "x", "vorher": nachweis.NULL}
    alt["eintrag_sha256"] = nachweis._sha_obj(alt)
    index.write_text(json.dumps(alt) + "\n")
    e = lauf(projekt, "true")
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert n["gueltig"], n["befunde"]
    assert any("ohne Signatur" in h for h in n["hinweise"])


def test_wb01_anker_format(projekt):
    e = lauf(projekt, "true")
    with pytest.raises(WerkbankFehler):
        laeufe.nachweis_pruefen(e["lauf_id"], anker="kaputt")


def test_wb01_container_sieht_schluessel_nicht(projekt):
    geheim = nachweis.geheim_ordner()
    e = lauf(projekt, f"test ! -e {geheim}/schluessel && test ! -e {laeufe.ablage()}/index.jsonl && echo dicht")
    assert "dicht" in e["log_ende"]


def test_wb01_anker_je_ablage_getrennt(projekt, monkeypatch):
    e = lauf(projekt, "true")
    eigene = laeufe.ablage()
    andere = Path(tempfile.mkdtemp(prefix="werkbank-ablage-", dir=Path.home() / ".cache"))
    try:
        monkeypatch.setenv("WERKBANK_ABLAGE", str(andere))
        warte(laeufe.starte_lauf(str(projekt), "true")["lauf_id"])
    finally:
        monkeypatch.setenv("WERKBANK_ABLAGE", str(eigene))
        shutil.rmtree(andere, ignore_errors=True)
    assert laeufe.nachweis_pruefen(e["lauf_id"])["gueltig"]


def test_wb01_altbestand_v1_mit_hinweis_und_schutz_gegen_einschieben(projekt):
    e_alt = lauf(projekt, "true")
    d = _d(e_alt["lauf_id"])
    # Altbestand nachbilden: Manifest v1 (nur einzelne Dateien), Eintrag ohne Signatur
    v1 = {"lauf_id": d.name, "erstellt": "x", "dateien": {
        n: nachweis._sha_datei(d / n) for n in ("lauf.json", "status.json", "log.txt")}}
    (d / "manifest.json").write_bytes(json.dumps(v1, sort_keys=True, indent=1).encode())
    _kette_neu(signieren_mit=None, kopf_schreiben=False)
    index = laeufe.ablage() / "index.jsonl"
    z = [json.loads(x) for x in index.read_text().splitlines()]
    z[0].pop("signatur", None)
    index.write_text("".join(json.dumps(x) + "\n" for x in z))
    nachweis.kopf_pfad(laeufe.ablage()).unlink()
    alt = laeufe.nachweis_pruefen(e_alt["lauf_id"])
    assert alt["gueltig"], alt["befunde"]
    assert any("Altes Manifest" in h for h in alt["hinweise"])
    assert any("Altbestand" in h for h in alt["hinweise"])
    (d / "log.txt").write_text("gefälscht\n")
    assert not laeufe.nachweis_pruefen(e_alt["lauf_id"])["gueltig"]  # v1-Dateien bleiben geschützt


def test_wb01_unsignierter_eintrag_nach_signierten_faellt_auf(projekt):
    lauf(projekt, "true")
    e2 = lauf(projekt, "true")
    index = laeufe.ablage() / "index.jsonl"
    z = [json.loads(x) for x in index.read_text().splitlines()]
    z[1].pop("signatur")
    index.write_text("".join(json.dumps(x) + "\n" for x in z))
    n = laeufe.nachweis_pruefen(e2["lauf_id"])
    assert not n["gueltig"] and any("nicht signiert" in b or "Signatur fehlt" in b for b in n["befunde"])


# ------------------------------------------------------------ WB-02 Manifest vollständig

@pytest.mark.parametrize("aenderung,erwartet", [
    (lambda d: (d / "vorher" / "a.txt").write_text("andere Grundlage\n"), "vorher/a.txt wurde"),
    (lambda d: (d / "runner.log").write_text("x"), "runner.log wurde"),
    (lambda d: (d / "ausgabe" / "pytest.xml").write_text("<x/>"), "ausgabe/pytest.xml ist nachträglich"),
    (lambda d: (d / "untergeschoben.txt").write_text("x"), "untergeschoben.txt ist nachträglich"),
    (lambda d: os.symlink("/etc/passwd", d / "vorher" / "link"), "vorher/link ist nachträglich"),
])
def test_wb02_alle_laufdateien_geschuetzt(projekt, aenderung, erwartet):
    e = lauf(projekt, "echo x")
    aenderung(_d(e["lauf_id"]))
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"] and any(erwartet in b for b in n["befunde"]), n["befunde"]


# ------------------------------------------------------------ WB-03 Testzahlen

def test_wb03_erfundene_logzeile_wird_als_widerspruch_gemeldet(projekt):
    e = lauf(projekt, "echo '999 passed in 0.1s'; exit 1")
    assert e["tests"]["bestanden"] == 999  # die Zahl bleibt Selbstauskunft …
    assert e["tests_herkunft"]["pytest"] == "log"
    assert "Selbstauskunft" in e["tests_herkunft"]["hinweis"]
    assert any("nicht belastbar" in w for w in e["widerspruch"])  # … aber nicht unkommentiert


def test_wb03_junit_und_log_widersprechen_sich(projekt):
    (projekt / "test_x.py").write_text("def test_a(): assert True\n")
    e = lauf(projekt, "pytest -q -p no:cacheprovider; echo '999 passed in 0.1s'")
    assert e["tests"]["bestanden"] == 1 and e["tests_herkunft"]["pytest"] == "junit"
    assert any("stimmen nicht überein" in w for w in e["widerspruch"])


def test_wb03_ehrliche_laeufe_ohne_widerspruch(projekt):
    (projekt / "test_x.py").write_text("def test_a(): assert True\n")
    e = lauf(projekt, "pytest -q -p no:cacheprovider")
    assert e["status"] == "bestanden" and "widerspruch" not in e


def test_wb03_parser_meldet_herkunft():
    r = auswertung.werte_aus("3 passed in 0.2s\n", Path("/gibtsnicht"))
    assert r["herkunft"] == {"pytest": "log"} and r["abweichungen"] == []


# ------------------------------------------------------------ WB-04 Patch vollständig

def test_wb04_patch_vollstaendig_fuer_alle_arten(projekt):
    (projekt / "bin.dat").write_bytes(b"\x00alt")
    (projekt / "gross.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    (projekt / "alt link").symlink_to("a.txt")
    (projekt / "latin1.txt").write_bytes("Gr\xfc\xdfe\n".encode("latin-1"))
    befehl = ("printf '\\000neu' > bin.dat; head -c 1500000 /dev/urandom > gross.bin; "
              "ln -sfn b.txt 'alt link'; ln -s unter 'neuer ordnerlink'; "
              "printf 'Gr\\374\\337e!\\n' > latin1.txt; echo hallo > 'Ä ö ü.txt'; "
              "chmod +x a.txt; rm b.txt; mkdir -p tief/tiefer; echo x > tief/tiefer/d.txt; : > leer.txt")
    e = lauf(projekt, befehl)
    assert e["status"] == "bestanden", e["log_ende"]
    p = laeufe.patch_holen(e["lauf_id"])
    assert p["kodierung"] == "base64"  # Latin-1-Inhalt: kein gültiges UTF-8 (WB-10)
    assert p["abgeschnitten"]  # 1,5 MB Zufallsdaten: Anzeige gekürzt, Datei vollständig
    roh = Path(p["datei"]).read_bytes()
    assert b"GIT binary patch" in roh and hashlib.sha256(roh).hexdigest() == p["sha256"]
    assert _wende_an_und_vergleiche(projekt, e["lauf_id"], p["datei"])


def test_wb04_eigene_gitignore_gilt_nicht(projekt):
    (projekt / ".gitignore").write_text("*.log\n")
    e = lauf(projekt, "echo wichtig > ergebnis.log")
    p = laeufe.patch_holen(e["lauf_id"])
    assert "ergebnis.log" in p["patch"]
    assert _wende_an_und_vergleiche(projekt, e["lauf_id"], p["datei"])


# ------------------------------------------------------------ WB-05 Netz auf Antrag

def test_wb05_netz_nur_auf_antrag(projekt, monkeypatch):
    monkeypatch.delenv("WERKBANK_NETZ_ERLAUBT", raising=False)
    with pytest.raises(WerkbankFehler, match="Netz gesperrt"):
        laeufe.starte_lauf(str(projekt), "true", netz=True)
    monkeypatch.setenv("WERKBANK_NETZ_ERLAUBT", "1")
    ohne = lauf(projekt, "ls /sys/class/net")
    assert ohne["log_ende"] == ["lo"] and ohne["netz"] is False
    start = laeufe.starte_lauf(str(projekt), "ls /sys/class/net", netz=True)
    assert "auf Antrag" in start["netz"]
    mit = warte(start["lauf_id"])
    assert mit["netz"] is True and len(mit["log_ende"]) >= 2  # mehr als nur lo
    auftrag = json.loads((_d(start["lauf_id"]) / "lauf.json").read_text())
    assert auftrag["netz"] is True  # im Nachweis vermerkt


def test_wb05_netz_muss_bool_sein(projekt):
    with pytest.raises(WerkbankFehler):
        laeufe.starte_lauf(str(projekt), "true", netz="ja")


# ------------------------------------------------------------ WB-06 IO-Drossel sichtbar

def test_wb06_drossel_greift_auch_auf_tmpfs_ablage(projekt, monkeypatch):
    tmpfs = Path(tempfile.mkdtemp(prefix="werkbank-tmpfs-"))  # /tmp ist tmpfs
    try:
        monkeypatch.setenv("WERKBANK_ABLAGE", str(tmpfs))
        assert "io_drossel" not in laeufe.profile_uebersicht()
        start = laeufe.starte_lauf(str(projekt), "cat /sys/fs/cgroup/io.max")
        assert "io_drossel" not in start
        e = warte(start["lauf_id"])
        assert e["log_ende"] and all("wbps=52428800" in z for z in e["log_ende"])
        assert len(e["log_ende"]) == len(laeufe.platten())
    finally:
        shutil.rmtree(tmpfs, ignore_errors=True)


def test_wb06_hinweis_ohne_erkannte_platte(projekt, monkeypatch):
    monkeypatch.setattr(laeufe, "platten", lambda: [])
    assert "io_drossel" in laeufe.profile_uebersicht()
    start = laeufe.starte_lauf(str(projekt), "true")
    assert "nicht wirksam" in start["io_drossel"]
    assert "nicht wirksam" in warte(start["lauf_id"])["io_drossel"]


def test_wb06_platten_ohne_ram_und_loop():
    p = laeufe.platten()
    assert p and not any(x.startswith(("/dev/loop", "/dev/zram", "/dev/ram")) for x in p)


# ------------------------------------------------------------ Runde 2: WB-07 … WB-10

def test_wb07_verlorener_juengster_eintrag_wird_nicht_ueberschrieben(projekt):
    lauf(projekt, "true")
    e2 = lauf(projekt, "true")
    index = laeufe.ablage() / "index.jsonl"
    z = index.read_text().splitlines()
    index.write_text(z[0] + "\n")  # jüngsten Eintrag entfernen
    e3 = lauf(projekt, "true")      # nächster regulärer Lauf
    assert len(index.read_text().splitlines()) == 1  # nichts angehängt
    n3 = laeufe.nachweis_pruefen(e3["lauf_id"])
    assert not n3["gueltig"]
    assert any("nicht angehängt" in b for b in n3["befunde"]), n3["befunde"]
    assert any("Anker" in b for b in n3["befunde"])
    assert not laeufe.nachweis_pruefen(e2["lauf_id"])["gueltig"]


def test_wb07_beschaedigte_kette_wird_nicht_fortgeschrieben(projekt):
    lauf(projekt, "true")
    index = laeufe.ablage() / "index.jsonl"
    e = json.loads(index.read_text())
    e["zeit"] = "geändert"
    index.write_text(json.dumps(e) + "\n")
    nachweis._schreibe_kopf(laeufe.ablage(), e | {"eintrag_sha256": e["eintrag_sha256"]})
    e2 = lauf(projekt, "true")
    assert len(index.read_text().splitlines()) == 1
    assert any("nicht angehängt" in b for b in laeufe.nachweis_pruefen(e2["lauf_id"])["befunde"])


def test_wb08_ordner_symlink_in_arbeit_ist_geschuetzt(projekt):
    e = lauf(projekt, "ln -s unter ordnerlink")
    assert "ordnerlink" in e["geaendert"]["neu"]
    d = _d(e["lauf_id"])
    assert laeufe.nachweis_pruefen(e["lauf_id"])["gueltig"]
    (d / "arbeit" / "ordnerlink").unlink()
    (d / "arbeit" / "ordnerlink").symlink_to("/etc")
    n = laeufe.nachweis_pruefen(e["lauf_id"])
    assert not n["gueltig"] and any("ordnerlink" in b for b in n["befunde"])


def test_wb08_ordner_symlink_im_projekt_ohne_git_wird_kopiert(projekt):
    (projekt / "verweis").symlink_to("unter")
    e = lauf(projekt, "readlink verweis")
    assert e["log_ende"] == ["unter"]


def test_wb08_sonderdatei_wird_erfasst_und_benannt(projekt):
    e = lauf(projekt, "mkfifo rohr")
    assert "rohr" in e["geaendert"]["neu"]
    assert any("rohr" in x and "Sonderdatei" in x for x in laeufe.patch_holen(e["lauf_id"])["nicht_enthalten"])


def test_wb09_gitattributes_veraendern_den_patch_nicht(projekt):
    (projekt / ".gitattributes").write_text("datei text\n* text=auto eol=lf\n")
    (projekt / "datei").write_bytes(b"a\r\n")
    e = lauf(projekt, "printf 'a\\n' > datei")
    p = laeufe.patch_holen(e["lauf_id"])
    assert p["patch"], "leerer Patch trotz geänderter Bytes"
    assert _wende_an_und_vergleiche(projekt, e["lauf_id"], p["datei"])


def test_wb09_filter_im_projekt_wird_nicht_ausgefuehrt(projekt):
    (projekt / ".gitattributes").write_text("* filter=boese\n")
    e = lauf(projekt, "echo neu > a.txt")
    p = laeufe.patch_holen(e["lauf_id"])
    assert "+neu" in p["patch"]
    assert _wende_an_und_vergleiche(projekt, e["lauf_id"], p["datei"])


def test_wb10_anzeige_und_datei_identisch(projekt):
    (projekt / "latin1.txt").write_bytes("Gr\xfc\xdfe\n".encode("latin-1"))
    e = lauf(projekt, "printf 'Gr\\374\\337e!\\n' > latin1.txt")
    p = laeufe.patch_holen(e["lauf_id"])
    assert p["kodierung"] == "base64" and p["patch"] is None and not p["abgeschnitten"]
    assert base64.b64decode(p["patch_base64"]) == Path(p["datei"]).read_bytes()
    utf = lauf(projekt, "echo ä > neu.txt")
    q = laeufe.patch_holen(utf["lauf_id"])
    assert q["kodierung"] == "utf-8" and q["patch"].encode() == Path(q["datei"]).read_bytes()


def test_schluessel_getrennt(projekt, monkeypatch):
    for pfad in (projekt, projekt.parent, projekt / "keys"):
        monkeypatch.setenv("WERKBANK_GEHEIM", str(pfad))
        with pytest.raises(WerkbankFehler, match="Schlüsselverzeichnis"):
            laeufe.pruefe_projekt(str(projekt))


def test_container_name_getrennte_ablagen(monkeypatch, tmp_path):
    lid = "wb-20260101-0001"
    monkeypatch.setenv("WERKBANK_ABLAGE", str(tmp_path / "a"))
    erster = laeufe.container_name(lid)
    monkeypatch.setenv("WERKBANK_ABLAGE", str(tmp_path / "b"))
    assert laeufe.container_name(lid) != erster
    monkeypatch.setenv("WERKBANK_ABLAGE", str(tmp_path / "a"))
    assert laeufe.container_name(lid) == erster
