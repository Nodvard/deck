# Nodvard Dock 0.15.4

2026-12-17

Bauwerkzeuge und Anmeldebremse

## Sicherheit

- Die Oberfläche wird mit Vite 7.3.8 gebaut. Die geschlossene Lücke betrifft nur den Entwicklungsserver von Vite, der im fertigen Programm nicht läuft. Dazu kommt semver 6.3.2 in den Bauwerkzeugen.
- Falsche Codes der Zwei-Faktor-Anmeldung zählt die Anmeldebremse über die Kennung des Zwischentokens. Das Token selbst behält sie nicht mehr im Speicher.
