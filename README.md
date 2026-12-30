# WERKBANK

**Lass deinen Coding-Agenten einen Fix ausprobieren, bevor du ihn übernimmst.** WERKBANK führt Shell-Befehle in einer Projektkopie mit Podman aus. Du bekommst Testergebnisse, Log, einen Patch und einen prüfbaren Nachweis. Die Änderungen werden nicht automatisch übernommen.

> **English** · Local stdio MCP server for resource-limited test runs in a project copy.
> On Linux with rootless Podman, cgroup v2, Python 3.12+, Git and uv, run the commands below.
> Add [the MCP entry](examples/mcp.json) to your client. Start with `werkbank_lauf`,
> poll `werkbank_status`, then review `werkbank_ergebnis` and `werkbank_patch`.
> Networking is disabled by default. Tool descriptions are in German.

## Installation aus dem Quellordner

Vorausgesetzt sind Linux, Python ab 3.12, uv, Git, lsblk, nice und rootless Podman mit cgroup v2. CPU-, Speicher-, Prozess- und I/O-Controller müssen dem Benutzer zur Verfügung stehen. Zum Bau des Fedora-44-Images wird Internet benötigt. Der Build setzt den lokalen Tag `localhost/werkbank-basis:f44`.

```bash
podman info --format '{{.Host.CgroupsVersion}} {{.Host.Security.Rootless}}'
sh images/bauen.sh
uv tool install .
command -v werkbank-mcp
```

Die erste Zeile sollte `v2 true` liefern. Wenn du das Wheel verwendest, brauchst du für den Imagebau zusätzlich den Ordner images aus dem Quellarchiv. Übernimm den Eintrag aus [examples/mcp.json](examples/mcp.json) in deinen Client. Falls nötig, trage den absoluten Programmpfad ein. [Sicherheitsgrenzen](SECURITY.md) vor dem ersten Lauf lesen.

## Erster Test

```bash
mkdir -p "$HOME/werkbank-demo"
printf 'def test_summe():\n    assert 2 + 3 == 5\n' > "$HOME/werkbank-demo/test_demo.py"
```

Gib deinem Agenten diesen Auftrag.

> Starte mit werkbank_lauf im Projekt ~/werkbank-demo den Befehl
> `echo fertig > ergebnis.txt && python3 -m pytest -q -p no:cacheprovider`.
> Warte mit werkbank_status bis zum Ende. Zeige mir Testergebnis, Patch und Nachweis. Übernimm keine Änderungen.

Erwartet sind ein bestandener Test und eine neue Datei im Patch. Im Originalordner bleibt nur die Testdatei. Prüfe mit `test ! -e "$HOME/werkbank-demo/ergebnis.txt"`.

| Werkzeug | Ergebnis |
| --- | --- |
| werkbank_lauf | lauf_id für den Hintergrundprozess |
| werkbank_status, werkbank_abbrechen | Fortschritt abfragen oder Abbruch anfordern |
| werkbank_ergebnis, werkbank_log | Exit-Code, Tests, Änderungen und Logausschnitte |
| werkbank_patch | Git-Patch zur manuellen Prüfung |
| werkbank_nachweis | Dateien und Nachweiskette prüfen |
| werkbank_profile | Ressourcenlimits und Spielerkennung |

Bei Fehlern das Antwortfeld `fehler` prüfen. Standardlaufzeit 600 Sekunden, maximal 3600. Das Standardprofil `leise` begrenzt auf zwei CPUs, 4 GiB RAM und 512 Prozesse. Bei erkannten Spielen schaltet WERKBANK auch `normal` und `voll` auf `leise`. Prüfe den tatsächlich gewählten Modus im Ergebnis.

## Entwicklung

Nach dem Imagebau führt `uv run pytest -q` die Tests mit echten Containern aus. Ein Netztest prüft die verfügbaren Schnittstellen mit pasta. Die GitHub-CI prüft Paketbau, MCP-Registrierung und ausgewählte Tests ohne Container. Mit `uv build` erstellst du Wheel und Quellarchiv.

## Lizenz

[Apache License 2.0](LICENSE) · SPDX `Apache-2.0`
