# Nodvard Dock 0.16.2

2026-12-23

## Behoben

- Zeitangaben mit einer anderen Zeitzone rechnet Deck vor dem Speichern und Vergleichen in UTC um. Zeitfilter mit solchen Angaben treffen dadurch den richtigen Zeitraum.

## Sicherheit

- Die Anmeldung im Browser besteht jetzt aus zwei Teilen: dem Anmelde-Cookie und einem zweiten Wert, den nur die Seite selbst kennt. Verlängert wird sie nur noch mit beiden. Deshalb meldest du dich nach dem Update in jedem Browser und in Nodvard Link einmal neu an. Kommt die Anmeldeseite in einem offenen Tab immer wieder, lade die Seite einmal neu. Eigene Skripte bleiben angemeldet, wenn sie sich als Kommandozeilen-Programm oder App anmelden (client_type cli oder android). Skripte, die sich wie ein Browser anmelden, müssen sich neu anmelden und den zweiten Wert (refresh_key) beim Verlängern und Abmelden mitschicken. Wie das geht, steht in der API-Anleitung unter „Zweiter Wert der Web-Anmeldung“. Laufen auf demselben Rechner weitere Webdienste, empfehlen die Anleitungen zur Einrichtung und zum Reverse-Proxy für Nodvard jetzt einen eigenen Namen oder eine eigene Adresse.
