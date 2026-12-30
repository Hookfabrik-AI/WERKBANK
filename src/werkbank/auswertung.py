"""Testergebnisse aus einem Lauf herauslesen.

Quellen, in dieser Reihenfolge:
  pytest  – JUnit-XML (über PYTEST_ADDOPTS), sonst die Abschlusszeile im Log
  cargo   – "test result: ..."-Zeilen
  vitest  – "Tests  2 failed | 10 passed (12)"
  godot   – Testformat: PASS/FAIL-Zeilen und "SUMMARY n passed, m failed"

Unbekanntes Format -> None (dann zählen nur Exit-Code und Logende).

WICHTIG: Alle Zahlen sind Selbstauskunft des ausgeführten Befehls. Er kann jede Logzeile und jede
Datei in /werkbank-ausgabe selbst schreiben. Belastbar ist nur der Exit-Code eines Befehls, den
nicht derjenige festlegt, dessen Arbeit geprüft wird. Widersprüche werden deshalb gemeldet.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_FEHLER = 20
MAX_MELDUNG = 300
MAX_XML_BYTES = 20 * 1024 * 1024

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def ohne_farben(text: str) -> str:
    return _ANSI.sub("", text)


def _kurz(s: str | None) -> str:
    s = (s or "").strip()
    return s if len(s) <= MAX_MELDUNG else s[: MAX_MELDUNG - 1] + "…"


def _leer() -> dict:
    return {"bestanden": 0, "fehlgeschlagen": 0, "uebersprungen": 0, "fehlschlaege": []}


# ------------------------------------------------------------ pytest

def pytest_junit(pfad: Path) -> dict | None:
    if not pfad.is_file() or pfad.stat().st_size > MAX_XML_BYTES:
        return None
    try:
        wurzel = ET.parse(pfad).getroot()
    except ET.ParseError:
        return None
    r = _leer()
    for fall in wurzel.iter("testcase"):
        kaputt = fall.find("failure")
        if kaputt is None:
            kaputt = fall.find("error")
        if kaputt is not None:
            r["fehlgeschlagen"] += 1
            name = "::".join(x for x in (fall.get("classname"), fall.get("name")) if x)
            eintrag = {"test": name, "meldung": _kurz(kaputt.get("message") or kaputt.text)}
            if fall.get("file"):
                eintrag["datei"] = fall.get("file") + (f":{fall.get('line')}" if fall.get("line") else "")
            if len(r["fehlschlaege"]) < MAX_FEHLER:
                r["fehlschlaege"].append(eintrag)
        elif fall.find("skipped") is not None:
            r["uebersprungen"] += 1
        else:
            r["bestanden"] += 1
    return r if any(r[k] for k in ("bestanden", "fehlgeschlagen", "uebersprungen")) else None


_PYTEST_ENDE = re.compile(r"^=*\s*((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s\b.*$")
_PYTEST_TEIL = re.compile(r"(\d+) ([a-z]+)")
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)(?: - (.*))?$")


def pytest_log(zeilen: list[str]) -> dict | None:
    ende = None
    for z in zeilen:
        m = _PYTEST_ENDE.match(z.strip())
        if m:
            ende = m.group(1)
    if ende is None:
        return None
    r = _leer()
    for zahl, art in _PYTEST_TEIL.findall(ende):
        n = int(zahl)
        if art in ("passed", "xpassed"):
            r["bestanden"] += n
        elif art in ("failed", "error", "errors"):
            r["fehlgeschlagen"] += n
        elif art in ("skipped", "xfailed"):
            r["uebersprungen"] += n
    for z in zeilen:
        m = _PYTEST_FAILED.match(z.strip())
        if m and len(r["fehlschlaege"]) < MAX_FEHLER:
            test = m.group(1)
            eintrag = {"test": test, "meldung": _kurz(m.group(2))}
            if "::" in test:
                eintrag["datei"] = test.split("::", 1)[0]
            r["fehlschlaege"].append(eintrag)
    return r


# ------------------------------------------------------------ cargo

_CARGO_ENDE = re.compile(r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored")
_CARGO_FAILED = re.compile(r"^test (\S+) \.\.\. FAILED$")


def cargo_log(zeilen: list[str]) -> dict | None:
    r, gefunden = _leer(), False
    for z in zeilen:
        z = z.strip()
        m = _CARGO_ENDE.match(z)
        if m:
            gefunden = True
            r["bestanden"] += int(m.group(1))
            r["fehlgeschlagen"] += int(m.group(2))
            r["uebersprungen"] += int(m.group(3))
            continue
        m = _CARGO_FAILED.match(z)
        if m and len(r["fehlschlaege"]) < MAX_FEHLER:
            r["fehlschlaege"].append({"test": m.group(1), "meldung": ""})
    return r if gefunden else None


# ------------------------------------------------------------ vitest

_VITEST_ENDE = re.compile(r"^Tests\s+(.+?)\s*\((\d+)\)$")
_VITEST_TEIL = re.compile(r"(\d+) (passed|failed|skipped|todo)")
_VITEST_FAIL = re.compile(r"^(?:FAIL|×|✗)\s+(.+?)(?:\s+\d+ms)?$")


def vitest_log(zeilen: list[str]) -> dict | None:
    ende = None
    for z in zeilen:
        m = _VITEST_ENDE.match(z.strip())
        if m:
            ende = m.group(1)
    if ende is None:
        return None
    r = _leer()
    for zahl, art in _VITEST_TEIL.findall(ende):
        n = int(zahl)
        key = {"passed": "bestanden", "failed": "fehlgeschlagen"}.get(art, "uebersprungen")
        r[key] += n
    gesehen = set()
    for z in zeilen:
        m = _VITEST_FAIL.match(z.strip())
        if m and ">" in m.group(1) and m.group(1) not in gesehen and len(r["fehlschlaege"]) < MAX_FEHLER:
            gesehen.add(m.group(1))
            datei, _, name = m.group(1).partition(" > ")
            r["fehlschlaege"].append({"test": name or datei, "datei": datei.strip(), "meldung": ""})
    return r


# ------------------------------------------------------------ godot

_GODOT_ENDE = re.compile(r"^SUMMARY (\d+) passed, (\d+) failed")
_GODOT_FAIL = re.compile(r"^FAIL (\S+)\s*(.*?)(?:\s+::\s+(.*))?$")


def godot_log(zeilen: list[str]) -> dict | None:
    r, gefunden = _leer(), False
    for z in zeilen:
        z = z.strip()
        m = _GODOT_ENDE.match(z)
        if m:
            gefunden = True
            r["bestanden"] += int(m.group(1))
            r["fehlgeschlagen"] += int(m.group(2))
            continue
        m = _GODOT_FAIL.match(z)
        if m and len(r["fehlschlaege"]) < MAX_FEHLER:
            r["fehlschlaege"].append({"test": f"{m.group(1)} {m.group(2)}".strip(),
                                "meldung": _kurz(m.group(3))})
    return r if gefunden else None


# ------------------------------------------------------------ gesamt

def werte_aus(log_text: str, ausgabe: Path) -> dict | None:
    """Fasst alle erkannten Testquellen zusammen."""
    zeilen = ohne_farben(log_text).splitlines()
    teile: list[tuple[str, dict]] = []
    junit = pytest_junit(ausgabe / "pytest.xml")
    log = pytest_log(zeilen)
    abweichungen: list[str] = []
    if junit:
        teile.append(("pytest", junit))
        if log and any(junit[k] != log[k] for k in ("bestanden", "fehlgeschlagen")):
            abweichungen.append(
                f"pytest: JUnit-Datei ({junit['bestanden']} bestanden/{junit['fehlgeschlagen']} fehlgeschlagen) "
                f"und Log ({log['bestanden']}/{log['fehlgeschlagen']}) stimmen nicht überein")
    elif log:
        teile.append(("pytest", log))
    for name, fn in (("cargo", cargo_log), ("vitest", vitest_log), ("godot", godot_log)):
        t = fn(zeilen)
        if t:
            teile.append((name, t))
    if not teile:
        return None
    gesamt = _leer()
    for _, t in teile:
        for k in ("bestanden", "fehlgeschlagen", "uebersprungen"):
            gesamt[k] += t[k]
        gesamt["fehlschlaege"].extend(t["fehlschlaege"])
    gesamt["fehlschlaege"] = gesamt["fehlschlaege"][:MAX_FEHLER]
    gesamt["quellen"] = [n for n, _ in teile]
    gesamt["herkunft"] = {n: ("junit" if n == "pytest" and junit else "log") for n, _ in teile}
    gesamt["abweichungen"] = abweichungen
    return gesamt
