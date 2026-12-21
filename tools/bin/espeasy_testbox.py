#!/usr/bin/env python3
"""Testablauf fuer Sensorboxen (Plan Abschnitt 6 und 8.2).

  aufsetzen  Sicherung, Flashen, WLAN, Basis-config.dat, Name/Unit,
             Sensoren erkennen, Dashboard, Werte- und Dashboard-Pruefung,
             Syslog an -> 24h-Test laeuft
  pruefen    Werte und Dashboard pruefen (jederzeit waehrend des Tests)
  dashboard  Dashboard aus den aktiven Tasks erzeugen und hochladen
  beenden    Werte pruefen, Syslog aus, optional WLAN zuruecksetzen (wie esp_resetap)

Grundkonfiguration laeuft ueber USB; nur Syslog, config.dat-Upload, Device-
Einstellungen und Dashboard gehen ueber HTTP (dafuer gibt es keine Kommandos).
Protokolle: ~/openandhome-testprotokolle/<Name>_<Start>.txt

Beispiele:
  tools/bin/espeasy_testbox.py aufsetzen
  tools/bin/espeasy_testbox.py pruefen
  tools/bin/espeasy_testbox.py beenden --wlan-reset
"""

import argparse
import datetime
import getpass
import glob
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import serial

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from espeasy_autoconfig import (PLUGIN_DS18B20, PLUGIN_SYSINFO, PLUGINS_OLED, autokonfiguration,  # noqa: E402
                                frage_verbaut, oeffne)
from espeasy_configcheck import lese_settings  # noqa: E402
from espeasy_syslog import ADMIN_PASSWORT, Box, FormParser, lies_formular, setze_syslog  # noqa: E402
from oh_klassen import DASHBOARD_DATEIEN, KLASSEN, manifest_schreiben  # noqa: E402
from oh_klassen import RESSOURCEN as _RESSOURCEN  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
RESSOURCEN = os.path.join(ROOT, _RESSOURCEN)
ESPTOOL_PFAD = os.path.join(ROOT, "tools/ohtoolbox/bin/pythonportable/Lib/site-packages")
PROTOKOLLE = os.path.expanduser("~/openandhome-testprotokolle")
# Erlaubter Web-Zugriff (Config -> Client IP filtering: Allow IP range)
ZUGRIFF_VON, ZUGRIFF_BIS = "192.168.0.0", "192.168.255.255"
# Name bei Auslieferung (wie bisher); im Test heisst die Box Sensorbox<Unit> (Vorgabe)
AUSLIEFERUNG_NAME, AUSLIEFERUNG_UNIT = "Sensorbox1", "0"
AP_IP, AP_PASSWORT = "192.168.4.1", "configesp"    # ESPEasy-Standard fuer den Access Point
# Admin-Passwort der Weboberflaeche: ab Werk ADMIN_PASSWORT (= AP-Schluessel). Hat der Kunde es
# geaendert, fragt erreichbar() danach und merkt es sich hier fuer die laufende Sitzung.
_passwort = [ADMIN_PASSWORT]
DASHBOARD_DATEI = "openandhome.esp"
BACKUPS = os.path.expanduser("~/openandhome-backups")
# Werkstatt-WLAN: Zeile 1 SSID, Zeile 2 Passwort (chmod 600, nie ins Repo); fehlt sie, wird gefragt
# Ab Werk kein Zeitserver (kein Internet); rules1.txt schaltet NTP ueber Gateway/192.168.178.1 ein
NTP_AUS = ("UseNTP,0", "Save")
WLAN_DATEI = os.path.expanduser("~/.config/openandhome/wlan.txt")

# Plausibilitaet je Messwertname: (min, max, verdaechtige Werte)
GRENZEN = {
    "temperatur": (-40.0, 85.0, {85.0, -127.0, 0.0}),
    "luftfeuchtigkeit": (1.0, 100.0, {0.0}),
    "distance": (0.1, 500.0, set()),
}
EINHEITEN = {"temperatur": "°C", "luftfeuchtigkeit": "%", "distance": "cm"}
ICONS = {"temperatur": "temperature.png", "luftfeuchtigkeit": "humidity.png", "distance": "distance.png"}


# --- Ein-/Ausgabe ---
# Ohne Rueckfragen (Werkstatt-Menue 1): jede Frage nimmt die Vorgabe wie bei Enter
OHNE_FRAGEN = [False]


def frage(text, standard=""):
    if OHNE_FRAGEN[0]:
        print(f"{text}: {standard or '(leer)'}  [automatisch]")
        return standard
    antwort = input(f"{text}{f' [{standard}]' if standard else ''}: ").strip()
    return antwort or standard


def ohne_fragen_abbruch(grund):
    """Ohne Rueckfragen gibt es keine sinnvolle Vorgabe: mit Hinweis auf Menue 1a abbrechen."""
    if OHNE_FRAGEN[0]:
        sys.exit(f"\033[31mAbbruch: {grund}\033[0m Mit Rueckfragen weiter: Werkstatt-Menue 1a.")


def freie_unit(max_alter_tage=7):
    """Kleinste Unit ab 1, die keinem laufenden Test gehoert (Protokoll ohne 'Ende:', juenger als max_alter_tage)."""
    belegt, grenze = set(), time.time() - max_alter_tage * 86400
    for pfad in glob.glob(os.path.join(PROTOKOLLE, "Sensorbox*_*.txt")):
        m = re.match(r"Sensorbox(\d+)_", os.path.basename(pfad))
        if m and os.path.getmtime(pfad) > grenze and "\nEnde:" not in open(pfad, encoding="utf-8").read():
            belegt.add(int(m.group(1)))
    unit = 1
    while unit in belegt:
        unit += 1
    return str(unit)


def ja(text, standard=True):
    antwort = frage(f"{text} (j/n)", "j" if standard else "n").lower()
    return antwort.startswith(("j", "y"))


def schritt(text):
    print(f"\n\033[36m=== {text}\033[0m")


class Protokoll:
    def __init__(self, pfad):
        self.pfad = pfad

    def schreibe(self, text):
        os.makedirs(os.path.dirname(self.pfad), exist_ok=True)
        with open(self.pfad, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")

    @staticmethod
    def neuestes(name):
        dateien = sorted(glob.glob(os.path.join(PROTOKOLLE, f"{name}_*.txt")))
        return Protokoll(dateien[-1]) if dateien else None


# --- USB ---
def sende(port, *kommandos, wartezeit=1.5):
    """Sendet Kommandos (Leerzeile vorweg gegen Datenmuell) und liefert die Antwortzeilen."""
    with oeffne(port) as s:
        s.write(b"\n")
        time.sleep(0.3)
        s.reset_input_buffer()
        for k in kommandos:
            s.write(k.encode() + b"\n")
            time.sleep(0.4)
        ende, daten = time.time() + wartezeit, b""
        while time.time() < ende:
            daten += s.read(4096)
    return [re.sub(r"^[\d:.]+\s*:\s*>?\s*", "", z).strip()
            for z in re.sub(r"\x1b\[[0-9;]*m", "", daten.decode("latin-1")).replace("\r", "").split("\n") if z.strip()]


def usb_da(port):
    return bool(port) and os.path.exists(port)


def kommando(port, box, *kommandos):
    """Sendet Kommandos per USB, sonst per HTTP (/control?cmd=), z. B. Typ 2026 am PoE."""
    if usb_da(port):
        return sende(port, *kommandos)
    for k in kommandos:
        try:
            box.get("/control?cmd=" + urllib.parse.quote(k))
        except OSError:
            pass     # Reboot/WLAN-Wechsel trennt die Verbindung
    return []


def usb_ip(port):
    for z in sende(port, "Settings", wartezeit=2):
        m = re.match(r"IP Address\s*:\s*([\d.]+)", z)
        if m and m.group(1) != "0.0.0.0":
            return m.group(1)
    return None


def warte_ip(port, sekunden=90, abbrechen=True):
    print(f"Warte auf Netzwerk (max. {sekunden} s) ...", end="", flush=True)
    ende = time.time() + sekunden
    while time.time() < ende:
        try:
            ip = usb_ip(port)
        except serial.SerialException:
            ip = None
        if ip:
            print(f" {ip}")
            return ip
        print(".", end="", flush=True)
        time.sleep(3)
    if not abbrechen:
        print(" keine IP")
        return None
    sys.exit("\nFEHLER: Box bekommt keine IP (WLAN-Daten / Kabel pruefen).")


def wlan_scan(port):
    """WLANs aus 'WifiScan' (USB): [(ssid, dBm, Kanal)], je SSID das staerkste, sortiert nach Signal."""
    netze = {}
    for z in sende(port, "WifiScan", wartezeit=8):
        m = re.search(r"WIFI : \d+: (.+?) [0-9A-Fa-f:]{17} Ch:(\d+) \((-?\d+)dBm\)", z)
        if m and m.group(1) != "#Hidden#":
            ssid, kanal, dbm = m.group(1), int(m.group(2)), int(m.group(3))
            if ssid not in netze or dbm > netze[ssid][1]:
                netze[ssid] = (ssid, dbm, kanal)
    return sorted(netze.values(), key=lambda n: -n[1])


def wlan_verbinden(port, ssid, key):
    """Setzt WLAN per USB und prueft die Verbindung. Klappt sie nicht, werden die
    sichtbaren WLANs angezeigt und SSID/Passwort neu abgefragt. Liefert die IP."""
    while True:
        print(f"Verbinde mit WLAN '{ssid}' ...")
        sende(port, f'WifiSSID,"{ssid}"', f'WifiKey,"{key}"', "Save", "Reboot")
        time.sleep(10)
        ip = warte_ip(port, 60, abbrechen=False)
        if ip:
            return ip
        print(f"\033[31mWLAN '{ssid}' nicht erreichbar oder Passwort falsch.\033[0m Sichtbare WLANs:")
        netze = wlan_scan(port)
        for i, (name, dbm, kanal) in enumerate(netze, 1):
            print(f"  {i:2}) {name:<32} {dbm} dBm  Kanal {kanal}")
        if any(n[0] == ssid for n in netze):
            print(f"  ('{ssid}' ist sichtbar - vermutlich falsches Passwort)")
        ohne_fragen_abbruch(f"WLAN '{ssid}' nicht erreichbar.")
        wahl = frage("Nummer oder SSID (Enter = gleiche SSID, q = Abbruch)", "")
        if wahl.lower() == "q":
            sys.exit("Abgebrochen: kein WLAN.")
        if wahl.isdigit() and 1 <= int(wahl) <= len(netze):
            ssid = netze[int(wahl) - 1][0]
        elif wahl:
            ssid = wahl
        key = getpass.getpass(f"Passwort fuer '{ssid}' (unsichtbar): ")


def erreichbar(port, ip):
    """Box-Objekt, wenn die geschuetzten Seiten erreichbar sind, sonst None.

    /json antwortet auch bei Subnetz-Sperre, daher wird /advanced geprueft; eine
    Sperre hebt ClearAccessBlock per USB auf (nur bis zum naechsten Reboot). Lehnt die Box das
    Admin-Passwort ab (vom Kunden geaendert), wird es abgefragt."""
    box = neue_box(ip)
    for versuch in range(3):
        try:
            box.get("/advanced")
            return box
        except urllib.error.HTTPError as e:
            if e.code == 403 and port:
                print("Web-Zugriff gesperrt (anderes Subnetz) -> ClearAccessBlock per USB")
                sende(port, "ClearAccessBlock")
            elif e.code == 401:
                print("Die Box lehnt das Admin-Passwort ab (wurde es geaendert?). "
                      "Ohne Eingabe: abbrechen; zuruecksetzen geht per Toolbox Menue 7.")
                ohne_fragen_abbruch("Admin-Passwort abgelehnt.")
                eingabe = getpass.getpass("Admin-Passwort der Weboberflaeche (Benutzer admin, unsichtbar): ")
                if not eingabe:
                    return None
                _passwort[0] = eingabe
                box = neue_box(ip)
        except OSError:
            time.sleep(2)
    return None


def neue_box(ip):
    """Box-Zugriff mit dem aktuell gueltigen Admin-Passwort."""
    return Box(ip, _passwort[0])


def setze_passwort(box, passwort=ADMIN_PASSWORT):
    """Setzt das Admin-Passwort ueber die Config-Seite (geht per USB und per Netz) und prueft,
    dass die Box ohne Passwort ablehnt und mit Passwort zulaesst. Liefert (Box, Berichtszeile)."""
    felder = dict(lies_formular_config(box))
    felder["password"] = passwort
    box.post("/config", felder)
    _passwort[0] = passwort
    box = neue_box(box.basis.removeprefix("http://"))
    try:
        Box(box.basis.removeprefix("http://"), None).get("/config")
        return box, "FEHLER  Admin-Passwort: Box laesst Konfiguration ohne Passwort zu"
    except urllib.error.HTTPError as e:
        if e.code != 401:
            return box, f"FEHLER  Admin-Passwort: unerwartete Antwort HTTP {e.code}"
    try:
        box.get("/config")
    except urllib.error.HTTPError as e:
        return box, f"FEHLER  Admin-Passwort: Anmeldung mit neuem Passwort scheitert (HTTP {e.code})"
    return box, (f"OK      Admin-Passwort gesetzt (Benutzer admin, Werksvorgabe {passwort})"
                 if passwort == ADMIN_PASSWORT else "OK      Admin-Passwort gesetzt (Benutzer admin)")


def http_bereit(port, ip, neustarts=3):
    """Wartet, bis die Weboberflaeche erreichbar ist.

    Die Box kann in einem anderen WLAN/Netz landen (z. B. gleiche SSID in zwei
    Netzen, nach frischem Flash beobachtet). Dann per USB neu starten und neu
    verbinden; hilft das nicht, kann eine andere IP eingegeben werden."""
    for runde in range(neustarts + 1):
        box = erreichbar(port, ip)
        if box:
            return box
        if not port or runde == neustarts:
            break
        print(f"{ip} nicht erreichbar (anderes WLAN/Netz?) -> Reboot per USB ({runde + 1}/{neustarts})")
        sende(port, "Reboot")
        time.sleep(10)
        ip = warte_ip(port)
    print(f"\033[31mWeboberflaeche nicht erreichbar.\033[0m Box meldet per USB:")
    if port:
        for z in sende(port, "Settings", wartezeit=2):
            if re.match(r"(IP Address|WifiSSID)\s*:", z):
                print(f"  {z}")
    ohne_fragen_abbruch("Weboberflaeche nicht erreichbar.")
    anders = frage("Andere IP eingeben (leer = abbrechen)")
    if anders:
        return http_bereit(port, anders, neustarts=0)
    sys.exit("Abgebrochen: Box im Netz nicht erreichbar.")


def setze_zugriff(box, von=ZUGRIFF_VON, bis=ZUGRIFF_BIS):
    """Erlaubt Web-Zugriffe dauerhaft aus dem IP-Bereich (Config-Seite, liegt in security.dat).

    Noetig, weil ein 'Save' nach ClearAccessBlock sonst 'Allow All' festschreibt
    und eine frisch geflashte Box nur das eigene Subnetz erlaubt. Schaltet ausserdem
    'Append Unit Number to hostname' aus: Hostname/AP heissen wie der Name (Sensorbox1,
    nicht Sensorbox1_1)."""
    felder = dict(lies_formular_config(box))
    felder.update({"ipblocklevel": "2", "iprangelow": von, "iprangehigh": bis})
    felder.pop("appendunittohostname", None)     # Checkbox aus = Feld fehlt
    box.post("/config", felder)
    neu = lies_formular_config(box)
    if neu.get("ipblocklevel") != "2" or neu.get("iprangelow") != von or neu.get("iprangehigh") != bis:
        sys.exit(f"FEHLER: IP-Zugriff nicht gesetzt ({neu.get('ipblocklevel')}, {neu.get('iprangelow')}-{neu.get('iprangehigh')})")
    if "appendunittohostname" in neu:
        print("\033[33mWARNUNG: 'Append Unit Number to hostname' noch an\033[0m")
    print(f"Web-Zugriff erlaubt fuer {von} - {bis}, Hostname ohne Unit-Nummer")
    setze_ap_setup(box)


AP_SEITE = "/network?index=2"          # Netzwerk-Interface 2 = WiFi-AP
AP_SETUP_FELD = "force_/setup_in_ap-mode"


def setze_ap_setup(box):
    """'Force /setup in AP-Mode' einschalten: wer sich mit dem AP verbindet, landet auf /setup.
    Die Basis-configs haben es aus. Images ohne diese Seite werden uebersprungen."""
    try:
        seite = box.get(AP_SEITE)
    except urllib.error.HTTPError:
        return
    if AP_SETUP_FELD not in seite:
        return
    parser = FormParser()
    parser.feed(seite)
    if AP_SETUP_FELD in parser.felder:
        return
    felder = dict(parser.felder, **{AP_SETUP_FELD: "on"})
    try:
        box.post(AP_SEITE, felder)
    except OSError:
        pass        # Speichern startet das Netzwerk neu, die Antwort reisst ab
    neu = FormParser()
    for _ in range(30):
        try:
            neu.feed(box.get(AP_SEITE))
            break
        except OSError:
            time.sleep(3)
    if AP_SETUP_FELD in neu.felder:
        print("Force /setup in AP-Mode eingeschaltet")
    else:
        print("\033[33mWARNUNG: 'Force /setup in AP-Mode' nicht uebernommen\033[0m")


def lies_formular_config(box):
    parser = FormParser()
    parser.feed(box.get("/config"))
    return parser.felder


def am2320_erkannt(port):
    """Der AM2320 schlaeft und antwortet oft erst beim zweiten Zugriff - daher zweimal scannen."""
    from espeasy_autoconfig import i2c_scan
    return any(0x5C in i2c_scan(port) for _ in range(2))


def waehle_variante(port, klasse, image_aktuell, erzwingen=False):
    """Prueft auf AM2320; flasht bei Bedarf das passende Image nach (Einstellungen bleiben).

    Liefert den Pfad der zu verwendenden Basis-config.dat."""
    variante = klasse.get("am2320")
    if not variante or not (erzwingen or am2320_erkannt(port)):
        return os.path.join(ROOT, klasse["basis"])
    print("AM2320 erkannt (I2C 0x5C) -> Image mit AM2320-Plugin und AM2320-Basis-config.dat")
    bild = sorted(glob.glob(os.path.join(ROOT, variante["image"])))[-1]
    # Auch bei --ohne-flash: ohne passendes Image fehlt das AM2320-Plugin und der Task verschwindet
    if os.path.basename(bild).removesuffix(".bin") != image_aktuell:
        print(f"Flashe {os.path.basename(bild)} (nur Firmware, Einstellungen bleiben) ...")
        esptool(port, "write_flash", *klasse["flash"], bild)
        time.sleep(20)
    return os.path.join(ROOT, variante["basis"])


def flash_leer(port):
    """True, wenn Bootloader und App-Bereich nur 0xFF enthalten (neues Board)."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        for adresse in ("0x1000", "0x10000"):
            pfad = os.path.join(tmp, "probe.bin")
            esptool(port, "read_flash", adresse, "0x40", pfad)
            with open(pfad, "rb") as f:
                if f.read() != b"\xff" * 0x40:
                    return False
    return True


def setze_name(port, box, name, unit):
    """Setzt Name/Unit und prueft per JSON nach; einmal wiederholen (bei ESP32 einmal verloren gegangen)."""
    for versuch in range(2):
        kommando(port, box, f"Name,{name}", f"Unit,{unit}", "Save")
        time.sleep(1)
        system = json.loads(box.get("/json"))["System"]
        if system.get("Unit Name") == name and str(system.get("Unit Number")) == str(unit):
            print(f"Name {name}, Unit {unit} gesetzt")
            return
    print(f"\033[31mWARNUNG: Name/Unit nicht uebernommen (Box meldet {system.get('Unit Name')}/{system.get('Unit Number')})\033[0m")


def setze_zabbix(box, nr, server):
    """Zabbix-Controller (Sonderanfertigung) ein- oder ausschalten; Standard: aus."""
    p = f"/controllers?index={nr}"
    f = FormParser()
    f.feed(box.get(p))
    felder = dict(f.felder, edit="1")
    if felder.get("protocol") != "17":
        print(f"WARNUNG: Controller {nr} ist kein Zabbix-Controller - nichts geaendert.")
        return
    if server:
        felder.update(controllerenabled="on", controllerhostname=server)
    else:
        felder.pop("controllerenabled", None)
    box.post(p, felder)
    print(f"Zabbix-Controller: {'an, Server ' + server if server else 'aus'}")


# --- esptool ---
def esptool(port, *argumente):
    umgebung = dict(os.environ, PYTHONPATH=ESPTOOL_PFAD)
    ergebnis = subprocess.run([sys.executable, "-m", "esptool", "--port", port, "-b", "460800", *argumente],
                              capture_output=True, text=True, env=umgebung)
    if ergebnis.returncode != 0:
        sys.exit(f"FEHLER esptool {argumente[0]}:\n{ergebnis.stdout[-800:]}{ergebnis.stderr[-800:]}")
    return ergebnis.stdout


def chip_info(port):
    ausgabe = esptool(port, "chip_id")
    chip = "ESP32" if "ESP32" in re.search(r"Chip is (\S+)", ausgabe).group(1) else "ESP8266"
    mac = re.search(r"MAC: ([0-9a-f:]+)", ausgabe).group(1)
    return chip, mac


# --- HTTP ---
def lade_hoch(box, pfad, name=None):
    with open(pfad, "rb") as f:
        daten = f.read()
    status = box.post_datei("/upload", name or os.path.basename(pfad), daten)
    if status != 200:
        sys.exit(f"FEHLER: Upload {pfad} -> HTTP {status}")


def aktive_messwerte(box, alle=False):
    """[(Taskname, Wertname, Wert, Plugin-Typ)] der aktiven (bzw. aller) Sensor-Tasks."""
    werte = []
    for t in json.loads(box.get("/json"))["Sensors"]:
        if (t["TaskEnabled"] != "true" and not alle) or "System Info" in t["Type"] or "Display" in t["Type"]:
            continue
        for v in t.get("TaskValues", []):
            werte.append((t["TaskName"], v["Name"], v["Value"], t["Type"]))
    return werte


# --- Alte Testlog-Regel ---
# Bis 24.11.2026 lud Menue 1 eine Regel rules2.txt, die per SendToUDP Lebenszeichen schickte, weil
# Syslog in mega-20260720 nichts sendete. Ab mega-20261119 sendet ESPEasy Syslog selbst (geprueft an
# ESP8266 und ESP32), die Regel entfaellt. Testende loescht sie weiter bei Boxen, die vorher aufgesetzt wurden.
TESTLOG_DATEI = "rules2.txt"


def testlog_aus(port, box):
    """Alte Testlog-Regel stoppen und loeschen (falls vorhanden); True, wenn keine Datei (mehr) da ist."""
    kommando(port, box, "TimerSet,8,0")
    try:
        box.get(f"/filelist?delete={TESTLOG_DATEI}")
    except urllib.error.HTTPError:
        pass
    try:
        box.get("/" + TESTLOG_DATEI)
    except urllib.error.HTTPError:
        return True
    return False


# --- Dashboard ---
def box_typ_name(box):
    """'Typ 2026' (ESP32) bzw. 'Typ 2025' (ESP8266) laut Firmware-Name, sonst ''."""
    try:
        datei = json.loads(box.get("/json"))["System"].get("Binary Filename", "")
    except (OSError, ValueError, KeyError):
        return ""
    return "Typ 2026" if "ESP32" in datei else "Typ 2025" if "ESP8266" in datei else ""


def erzeuge_dashboard(box, ressourcen=RESSOURCEN, alle=False):
    """alle=True: Zeilen fuer alle Sensor-Tasks (Kundenpaket ohne Netzwerk)."""
    zeilen, fuehler_nr = [], 0
    for task, wert, _, typ in aktive_messwerte(box, alle):
        art = wert.lower()
        if "1-Wire" in typ:
            fuehler_nr += 1
            # Eigene Namen (z. B. "Heizungsvorlauf") uebernehmen, Standardnamen FuehlerN -> "Fühler N"
            label = f"Fühler {fuehler_nr}" if re.fullmatch(r"Fuehler\d+", task) else task
            icon = "temperature.png" if fuehler_nr % 2 else "temperature1.png"
        else:
            label = f"{wert} ({task})"
            icon = ICONS.get(art, "humidity.png")
        zeilen.append(f" <tr>\n  <td><img src=\"{icon}\" alt=\"\"></td>\n  <td>{html.escape(label)}</td>\n"
                      f"  <td>[{task}#{wert}] {EINHEITEN.get(art, '')}</td>\n </tr>")
    tabelle = "<table id=\"sensordata\">\n" + "\n".join(zeilen) + "\n</table>\n"
    with open(os.path.join(ressourcen, "header.txt"), encoding="utf-8") as f:
        kopf = f.read()
    typ = box_typ_name(box)
    if typ:
        # Im Code statt in header.txt: aeltere Toolboxen laden header.txt von GitHub master
        kopf = kopf.replace("<p>openandhome Dashboard</p>", f"<p>Sensorbox {typ} &middot; openandhome Dashboard</p>")
    with open(os.path.join(ressourcen, "footer.txt"), encoding="utf-8") as f:
        fuss = f.read()
    return kopf + tabelle + fuss, len(zeilen)


def dashboard_hochladen(box, ablage=None, ressourcen=RESSOURCEN, alle=False):
    inhalt, anzahl = erzeuge_dashboard(box, ressourcen, alle)
    ablage = ablage or os.path.join(os.path.expanduser("~"), ".cache", "openandhome")
    os.makedirs(ablage, exist_ok=True)
    pfad = os.path.join(ablage, "openandhome.esp")
    with open(pfad, "w", encoding="utf-8") as f:
        f.write(inhalt)
    for datei in DASHBOARD_DATEIEN:
        lade_hoch(box, os.path.join(ressourcen, datei))
    lade_hoch(box, pfad)
    print(f"Dashboard mit {anzahl} Messwert(en) hochgeladen ({pfad}).")


# --- Pruefung ---
def pruefe(box, port=None):
    """Prueft Messwerte und Dashboard. Liefert (ok, Berichtszeilen)."""
    # Aktive Tasks sofort messen lassen statt auf das Intervall zu warten
    nummern = [t["TaskNumber"] for t in json.loads(box.get("/json"))["Sensors"] if t["TaskEnabled"] == "true"]
    kommando(port, box, *[f"TaskRun,{n}" for n in nummern])
    time.sleep(4)
    bericht, ok = [], True
    werte = aktive_messwerte(box)
    if not werte:
        bericht.append("FEHLER  keine aktiven Sensoren")
        ok = False
    for task, wert, zahl, _ in werte:
        unten, oben, verdaechtig = GRENZEN.get(wert.lower(), (None, None, set()))
        status = "OK"
        if unten is not None and not unten <= float(zahl) <= oben:
            status, ok = "FEHLER", False
        elif float(zahl) in verdaechtig:
            status = "WARNUNG"
        bericht.append(f"{status:<8}{task}#{wert} = {zahl} {EINHEITEN.get(wert.lower(), '')}")

    # Dashboard: von der Box gerendert, alle Platzhalter muessen ersetzt sein
    try:
        seite = box.get("/openandhome.esp")
        offen = re.findall(r"\[[^\]<>]+#[^\]<>]+\]", seite)
        if offen:
            bericht.append(f"FEHLER  Dashboard: nicht ersetzte Platzhalter {offen}")
            ok = False
        else:
            bericht.append(f"OK      Dashboard: {seite.count('<tr>')} Zeilen, alle Werte ersetzt")
        for task, wert, zahl, _ in werte:
            if f"{task}#{wert}" in seite:
                continue
            # Zahl mit Punkt oder Komma, nicht Teil einer laengeren Zahl
            zahlen = {float(z.replace(",", ".")) for z in re.findall(r"-?\d+(?:[.,]\d+)?", seite)}
            if float(zahl) not in zahlen:
                bericht.append(f"WARNUNG Dashboard: Wert {task}#{wert}={zahl} nicht gefunden")
        for datei in ("openandhome.css", "temperature.png"):
            box.get("/" + datei)
    except urllib.error.HTTPError as e:
        bericht.append(f"FEHLER  Dashboard: {e.url} -> HTTP {e.code}")
        ok = False
    for zeile in bericht:
        melde(zeile)
    return ok, bericht


def melde(zeile):
    farbe = "\033[32m" if zeile.startswith("OK") else "\033[33m" if zeile.startswith("WARN") else "\033[31m"
    print(f"  {farbe}{zeile}\033[0m")


# --- Ablaeufe ---
def sicherung(args):
    """Kompletten Flash und (falls im Netz) config.dat/TAR sichern - optional, eigener Menuepunkt."""
    port = args.port
    chip, mac = chip_info(port)
    print(f"{chip}, MAC {mac}")
    if flash_leer(port):
        print("Flash ist leer (neues Board) - nichts zu sichern.")
        return
    ip = args.host or usb_ip(port)
    ziel = os.path.join(BACKUPS, f"{datetime.datetime.now():%Y%m%d-%H%M}_{mac.replace(':', '')}")
    os.makedirs(ziel, exist_ok=True)
    print("Lese Flash (ca. 2 Minuten) ...")
    esptool(port, "read_flash", "0", "0x400000", os.path.join(ziel, "flash_full_4MB.bin"))
    if ip:
        try:
            # ESP32 liefert unter /download ein TAR mit allen Dateien
            with open(os.path.join(ziel, "config_download.dat_oder_tar"), "wb") as f:
                with neue_box(ip).oeffner.open(f"http://{ip}/download", timeout=20) as antwort:
                    f.write(antwort.read())
        except OSError as e:
            print(f"config.dat nicht per HTTP ladbar ({e}) - Flash-Sicherung reicht zur Wiederherstellung.")
    print(f"Sicherung: {ziel} (enthaelt WLAN-Daten, nicht ins Repo!)")


def aufsetzen(args):
    port = args.port
    OHNE_FRAGEN[0] = args.ohne_fragen
    wlan_funk(True)     # WLAN des PCs fuer die AP-Pruefung beim Testende
    schritt("1/9 Chip erkennen")
    chip, mac = chip_info(port)
    klasse = KLASSEN[chip]
    print(f"{chip} ({klasse['name']}), MAC {mac}")

    if not args.ohne_flash:
        bilder = sorted(glob.glob(os.path.join(ROOT, klasse["image"])))
        if not bilder:
            sys.exit(f"FEHLER: kein Image {klasse['image']} - erst Images laden (Menue i).")
        schritt(f"2/9 Flashen: {os.path.basename(bilder[-1])}")
        if not ja("Flash wird geloescht und neu beschrieben. Weiter?"):
            sys.exit("Abgebrochen.")
        esptool(port, "erase_flash")
        esptool(port, "write_flash", *klasse["flash"], bilder[-1])
        print("Geflasht, warte auf Start ...")
        time.sleep(20)

    schritt("3/9 Netzwerk")
    if "ethernet" in klasse:
        print("Ethernet (Olimex ESP32-POE) per USB einrichten ...")
        sende(port, f"NetworkImportConfig,3,{klasse['ethernet']}", "Save")
    if ja("WLAN-Zugangsdaten setzen?", klasse["wlan"]):
        datei = args.wlan_datei or (WLAN_DATEI if os.path.isfile(WLAN_DATEI) else None)
        if datei:
            with open(datei, encoding="utf-8") as f:
                ssid, key = ([z.rstrip("\r\n") for z in f.readlines()[:2]] + ["", ""])[:2]
            print(f"WLAN aus {datei}: {ssid}")
        else:
            ohne_fragen_abbruch(f"WLAN-Datei {WLAN_DATEI} fehlt.")
            ssid = frage("WLAN-SSID")
            key = getpass.getpass("WPA-Key (unsichtbar): ")
        ip = wlan_verbinden(port, ssid, key)
    else:
        ip = warte_ip(port)
    box = http_bereit(port, ip)
    ip = box.basis.removeprefix("http://")

    schritt("4/9 Basis-config.dat")
    image_aktuell = json.loads(box.get("/json"))["System"].get("Binary Filename", "")
    vorschlag = waehle_variante(port, klasse, image_aktuell, args.am2320)
    box = http_bereit(port, warte_ip(port))
    basis = frage("config.dat", os.path.relpath(vorschlag, os.getcwd()))
    with open(basis, "rb") as f:
        einstellungen = lese_settings(f.read())
    if einstellungen["Syslog_IP"] != "0.0.0.0" or einstellungen["SyslogLevel"]:
        print("WARNUNG: In der Basis-config.dat ist Syslog aktiv - fuer Stable neu sichern.")
    # Zugriff dauerhaft erlauben: ClearAccessBlock gilt nur bis zum Neuladen der Einstellungen
    setze_zugriff(box)
    lade_hoch(box, basis, "config.dat")
    regeln = os.path.join(os.path.dirname(basis), "rules1.txt")
    if os.path.exists(regeln):
        # Zeit nur lokal: Regeln schalten NTP mit Gateway / 192.168.178.1 ein
        lade_hoch(box, regeln, "rules1.txt")
    sende(port, "Reboot")
    time.sleep(10)
    box = http_bereit(port, warte_ip(port))
    sende(port, *NTP_AUS)
    ip = box.basis.removeprefix("http://")

    schritt("5/9 Testname, Unit und Web-Zugriff")
    unit = frage("Unit-Nummer (eindeutig je Testbox)", freie_unit() if args.ohne_fragen else "1")
    name = frage("Name im Test", f"Sensorbox{unit}")
    setze_name(port, box, name, unit)
    setze_zugriff(box)
    box, passwort_zeile = setze_passwort(box)
    melde(passwort_zeile)

    schritt("6/9 Sensoren erkennen")
    ow = klasse.get("ow_gpios")
    nicht_erkennbar = autokonfiguration(box, port, ow_gpios=ow)
    an, aus = frage_verbaut(nicht_erkennbar, automatisch=args.ohne_fragen)   # z. B. Wasser-/Kontaktsensor, Standard n
    autokonfiguration(box, port, an, aus, anwenden=True, ow_gpios=ow)
    if "zabbix_controller" in klasse:
        server = args.zabbix or (frage("Zabbix-Server (Sonderanfertigung, leer = kein Zabbix)") or None)
        setze_zabbix(box, klasse["zabbix_controller"], server)

    schritt("7/9 Dashboard")
    dashboard_hochladen(box)

    schritt("8/9 Werte und Dashboard pruefen")
    ok, bericht = pruefe(box, port)
    if not ok and not ja("Pruefung mit Fehlern. Test trotzdem starten?", False):
        sys.exit("Abgebrochen - Box laeuft ohne Syslog.")

    schritt("9/9 Syslog an, Test laeuft")
    setze_syslog(box, "an", args.syslog_ip)
    start = datetime.datetime.now()
    protokoll = Protokoll(os.path.join(PROTOKOLLE, f"{name}_{start:%Y%m%d-%H%M}.txt"))
    info = json.loads(box.get("/json"))["System"]
    protokoll.schreibe(f"# Testprotokoll {name}\nStart:    {start:%Y-%m-%d %H:%M}\n"
                       f"Box:      {chip} MAC {mac}, IP {ip}, Unit {unit}\n"
                       f"Firmware: {info.get('Binary Filename')} (Build {info.get('Build')})\n"
                       f"Config:   {basis}\nSyslog:   {args.syslog_ip}\n\nPruefung Start:")
    for zeile in [passwort_zeile, *bericht]:
        protokoll.schreibe(f"  {zeile}")
    ende = start + datetime.timedelta(hours=24)
    print(f"\n24h-Test gestartet. Ende fruehestens {ende:%a %d.%m. %H:%M} -> Menue 'Test beenden'.")
    print(f"Protokoll: {protokoll.pfad}")


def beenden(args):
    port = args.port
    if not usb_da(port):
        port = None
    ip = args.host or (usb_ip(port) if port else None) or frage("IP der Box (z. B. aus dem Router)")
    if not ip:
        sys.exit("FEHLER: IP nicht per USB lesbar - --host angeben.")
    box = http_bereit(port, ip) if port else neue_box(ip)
    name = json.loads(box.get("/json"))["System"].get("Unit Name", "")
    protokoll = Protokoll.neuestes(name)

    schritt(f"Abschlusspruefung {name}")
    ok, bericht = pruefe(box, port)
    vorzeitig = False
    if protokoll:
        start = re.search(r"Start:\s+(.+)", open(protokoll.pfad, encoding="utf-8").read())
        if start:
            dauer = datetime.datetime.now() - datetime.datetime.strptime(start.group(1).strip(), "%Y-%m-%d %H:%M")
            print(f"Testdauer: {dauer.total_seconds() / 3600:.1f} h")
            if dauer < datetime.timedelta(hours=24):
                vorzeitig = True
                print("\033[33mWARNUNG: weniger als 24 h - Test zaehlt nicht als bestanden.\033[0m")

    schritt("Syslog aus, alte Testlog-Regel entfernen")
    setze_syslog(box, "aus")
    zeile = (f"OK      keine alte Testlog-Regel ({TESTLOG_DATEI}) auf der Box" if testlog_aus(port, box)
             else f"FEHLER  alte Testlog-Regel ({TESTLOG_DATEI}) noch auf der Box")
    ok = ok and zeile.startswith("OK")
    bericht.append(zeile)
    melde(zeile)

    schritt(f"Auslieferungsname {AUSLIEFERUNG_NAME}, Web-Zugriff")
    kommando(port, box, NTP_AUS[0])     # Auslieferung: NTP aus, die Regeln nutzen den Router
    setze_name(port, box, AUSLIEFERUNG_NAME, AUSLIEFERUNG_UNIT)
    setze_zugriff(box)
    box, zeile = setze_passwort(box)     # Auslieferung immer mit Werksvorgabe
    ok = ok and zeile.startswith("OK")
    bericht.append(zeile)
    melde(zeile)

    schritt("Neustart, Syslog aus pruefen")
    box, zeile = syslog_nach_neustart(port, box, ip)
    ok = ok and zeile.startswith("OK")
    bericht.append(zeile)
    melde(zeile)

    chip = "ESP32" if "ESP32" in json.loads(box.get("/json"))["System"].get("Binary Filename", "") else "ESP8266"
    vorgabe = KLASSEN[chip].get("wlan_reset", False)
    frage_text = ("WLAN-Daten der Werkstatt loeschen (Typ 2026 laeuft beim Kunden ueber LAN)?" if vorgabe
                  else "WLAN-Daten loeschen wie esp_resetap (nur WLAN-Boxen)?")
    wlan = args.wlan_reset or (not args.ohne_wlan_reset and ja(frage_text, vorgabe))
    if wlan:
        wlan_funk(True)     # falls seit dem Teststart ausgeschaltet
        schritt("WLAN zuruecksetzen")
        kommando(port, box, "WifiSSID ssid", "WifiKey wpakey", "WifiSSID2 ssid", "WifiKey2 wpakey", "Save")
        schritt("Neustart, AP pruefen")
        ap_ok, ap_info, ssid = ap_pruefen(port, box, AUSLIEFERUNG_NAME)
        if ap_ok:
            zeile = f"OK      AP nach Neustart offen ({ap_info})"
        elif chip == "ESP32":
            zeile = f"WARNUNG AP nach Neustart nicht erkannt ({ap_info}) - bei aktivem Ethernet moeglich"
        else:
            zeile, ok = f"FEHLER  AP nach Neustart nicht erkannt ({ap_info})", False
        bericht.append(zeile)
        melde(zeile)
        if ap_ok:
            schritt("AP wie ein Handy pruefen: WLAN-Auswahl und Dashboard")
            for zeile in (ap_seiten_automatisch(ssid) if ssid and wlan_adapter() else ap_seiten_handy(ssid)):
                ok = ok and not zeile.startswith("FEHLER")
                bericht.append(zeile)
                melde(zeile)

    ergebnis = "NICHT BESTANDEN" if not ok else "VORZEITIG BEENDET" if vorzeitig else "BESTANDEN"
    if protokoll:
        protokoll.schreibe(f"\nEnde:     {datetime.datetime.now():%Y-%m-%d %H:%M}\nPruefung Ende:")
        for zeile in bericht:
            protokoll.schreibe(f"  {zeile}")
        protokoll.schreibe(f"Syslog aus, Name {AUSLIEFERUNG_NAME}/Unit {AUSLIEFERUNG_UNIT}, "
                           f"Zugriff {ZUGRIFF_VON}-{ZUGRIFF_BIS}, Admin-Passwort {ADMIN_PASSWORT}, WLAN {'zurueckgesetzt' if wlan else 'unveraendert'}\n"
                           f"Ergebnis: {ergebnis}")
        print(f"Protokoll: {protokoll.pfad}")
    wlan_funk(False)
    print(f"\nErgebnis: {ergebnis}")


def syslog_nach_neustart(port, box, ip, sekunden=90):
    """Startet die Box neu und prueft, dass Syslog danach wirklich aus ist
    (Einstellung gespeichert, nicht nur im RAM). Liefert (Box, Berichtszeile)."""
    kommando(port, box, "Reboot")
    time.sleep(10)
    if usb_da(port):
        ip = warte_ip(port, sekunden, abbrechen=False) or ip
    ende = time.time() + sekunden
    while True:
        try:
            box = neue_box(ip)
            felder, level_feld = lies_formular(box.get("/advanced"))
            break
        except (OSError, SystemExit):
            if time.time() > ende:
                return box, f"FEHLER  Syslog: Box nach Neustart unter {ip} nicht erreichbar"
            time.sleep(3)
    syslog_ip, level = felder.get("syslogip", ""), felder.get(level_feld, "")
    if syslog_ip in ("", "0.0.0.0") and level == "0":
        return box, "OK      Syslog nach Neustart aus (IP leer, Level 0)"
    return box, f"FEHLER  Syslog nach Neustart noch aktiv (IP {syslog_ip or '-'}, Level {level})"


def ap_pruefen(port, box, name, sekunden=60):
    """Startet die Box neu und prueft, ob der Access Point aufgeht.

    Per USB wird das Boot-Log nach 'AP Mode' durchsucht; zusaetzlich (und ohne USB)
    sucht der Werkstatt-PC per nmcli nach einem WLAN, das mit dem Box-Namen beginnt.
    Liefert (ok, Hinweis, SSID oder None)."""
    treffer = []
    if usb_da(port):
        # ESP32 mega-20261119: 'AP Mode enabled' erst ~25-30 s nach dem Neustart
        zeilen = sende(port, "Reboot", wartezeit=sekunden)
        treffer = [z for z in zeilen if re.search(r"AP Mode.*(enabled|ssid)", z, re.I)]
        if treffer and not wlan_adapter():
            return True, f"Boot-Log: {treffer[-1]}", None
    else:
        kommando(port, box, "Reboot")
        time.sleep(15)
    log = "kein 'AP Mode' im Boot-Log, " if usb_da(port) and not treffer else ""
    if not wlan_adapter():
        return False, log + "kein WLAN-Adapter am PC (nmcli) fuer WLAN-Scan", None
    ende = time.time() + sekunden
    while time.time() < ende:
        try:
            ausgabe = subprocess.run(["nmcli", "-t", "-f", "SSID", "dev", "wifi", "list", "--rescan", "yes"],
                                     capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            ausgabe = ""
        for ssid in ausgabe.splitlines():
            if ssid.lower().startswith(name.lower()):
                return True, f"WLAN '{ssid}' sichtbar", ssid
        time.sleep(5)
    return False, log + f"kein WLAN '{name}*' sichtbar", None


def wlan_adapter():
    """Name des ersten nutzbaren WLAN-Adapters am Werkstatt-PC (nmcli) oder None.
    Ein Adapter mit ausgeschaltetem Funk ('unavailable') zaehlt nicht."""
    if not shutil.which("nmcli"):
        return None
    ausgabe = subprocess.run(["nmcli", "-t", "-f", "TYPE,STATE,DEVICE", "dev"], capture_output=True, text=True,
                             env={**os.environ, "LC_ALL": "C"}).stdout
    for zeile in ausgabe.splitlines():
        typ, zustand, geraet = (zeile.split(":", 2) + ["", ""])[:3]
        if typ == "wifi" and zustand not in ("unavailable", "unmanaged"):
            return geraet
    return None


def wlan_funk(an):
    """Schaltet den WLAN-Funk des Werkstatt-PCs ein (Teststart, fuer die AP-Pruefung beim
    Testende) bzw. aus (nach dem Testende). Ohne nmcli passiert nichts."""
    if not shutil.which("nmcli"):
        return
    erg = subprocess.run(["nmcli", "radio", "wifi", "on" if an else "off"], capture_output=True, text=True)
    if erg.returncode != 0:
        print(f"WARNUNG: WLAN des PCs nicht {'ein' if an else 'aus'}geschaltet "
              f"({(erg.stderr or erg.stdout).strip()[:80]})")
        return
    if an:
        ende = time.time() + 15      # Adapter braucht nach 'radio on' einige Sekunden
        while not wlan_adapter() and time.time() < ende:
            time.sleep(1)
    print(f"WLAN des Werkstatt-PCs {'an' if an else 'aus'}"
          + ("" if not an or wlan_adapter() else " (kein Adapter bereit)"))


def http_ap(pfad, host=AP_IP, sekunden=10):
    """GET an die Box im AP (192.168.4.1) mit frei waehlbarem Host-Header; (Status, Location, Text)."""
    import http.client
    verbindung = http.client.HTTPConnection(AP_IP, 80, timeout=sekunden)
    try:
        verbindung.request("GET", pfad, headers={"Host": host})
        antwort = verbindung.getresponse()
        text = antwort.read(20000).decode("utf-8", "replace")
        return antwort.status, antwort.getheader("Location", ""), text
    finally:
        verbindung.close()


def ist_wlan_auswahl(text):
    """True, wenn die Seite die WLAN-Auswahl (/setup, 'Wifi Setup wizard') ist."""
    text = text.lower()
    return "wifi setup" in text or re.search(r"name=['\"]ssid['\"]", text) is not None


def ap_seiten_automatisch(ssid):
    """Werkstatt-PC verbindet sich per nmcli mit dem AP der Box und prueft wie ein Handy:
    1. Captive-Portal: Anfrage an eine Pruef-Adresse der Handys (Host-Name statt IP)
       muss auf die WLAN-Auswahl (/setup) fuehren.
    2. http://192.168.4.1/openandhome.esp muss das Dashboard liefern.
    Danach wird die Verbindung wieder entfernt. Liefert Liste von Berichtszeilen."""
    geraet = wlan_adapter()
    verbindung = "oh-ap-test"
    subprocess.run(["nmcli", "con", "delete", verbindung], capture_output=True)
    erg = subprocess.run(["nmcli", "dev", "wifi", "connect", ssid, "password", AP_PASSWORT,
                          "ifname", geraet, "name", verbindung], capture_output=True, text=True, timeout=60)
    if erg.returncode != 0:
        return [f"FEHLER  AP '{ssid}': PC kann sich nicht verbinden ({(erg.stderr or erg.stdout).strip()[:80]})"]
    zeilen = []
    try:
        time.sleep(3)
        # 1. Captive-Portal wie Android/iOS
        try:
            status, ziel, text = http_ap("/generate_204", host="connectivitycheck.gstatic.com")
            if status in (301, 302, 303, 307) and "/setup" in ziel:
                zeilen.append(f"OK      AP: Handy-Pruefadresse fuehrt zur WLAN-Auswahl ({ziel})")
            elif status in (301, 302, 303, 307):
                zeilen.append(f"FEHLER  AP: Umleitung, aber nicht zur WLAN-Auswahl ({ziel})")
            elif status == 200 and ist_wlan_auswahl(text):
                zeilen.append("OK      AP: WLAN-Auswahl kommt direkt")
            else:
                # Upstream-Fehler ESPEasy mega-20261119: captivePortal() leitet nur um, wenn die Box
                # schon im Netz ist - ohne WLAN-Daten nie. Das Handy bekommt die Hauptseite, mit
                # Admin-Passwort eine Anmeldemaske (401). Die Anleitung verweist auf /setup.
                zeilen.append(f"WARNUNG AP: Handy-Pruefadresse fuehrt nicht zur WLAN-Auswahl (HTTP {status}, "
                              "bekannter Firmware-Fehler - Kunde nutzt /setup laut Anleitung)")
        except OSError as e:
            zeilen.append(f"FEHLER  AP: Captive-Portal-Pruefung ohne Antwort ({e})")
        # 1b. WLAN-Auswahl direkt, ohne Admin-Passwort (Ausweg aus der Anleitung)
        try:
            status, ziel, text = http_ap("/setup")
            if status == 200 and ist_wlan_auswahl(text):
                zeilen.append(f"OK      AP: http://{AP_IP}/setup zeigt die WLAN-Auswahl ohne Passwort")
            else:
                zeilen.append(f"FEHLER  AP: http://{AP_IP}/setup liefert keine WLAN-Auswahl (HTTP {status} {ziel})")
        except OSError as e:
            zeilen.append(f"FEHLER  AP: http://{AP_IP}/setup nicht erreichbar ({e})")
        # 2. Dashboard direkt
        try:
            status, ziel, text = http_ap("/" + DASHBOARD_DATEI)
            if status == 200 and "openandhome" in text.lower():
                zeilen.append(f"OK      AP: http://{AP_IP}/{DASHBOARD_DATEI} erreichbar")
            else:
                zeilen.append(f"FEHLER  AP: http://{AP_IP}/{DASHBOARD_DATEI} liefert HTTP {status} {ziel}")
        except OSError as e:
            zeilen.append(f"FEHLER  AP: http://{AP_IP}/{DASHBOARD_DATEI} nicht erreichbar ({e})")
    finally:
        subprocess.run(["nmcli", "con", "delete", verbindung], capture_output=True)
    return zeilen


def ap_seiten_handy(ssid):
    """Ohne WLAN-Adapter am PC: Pruefung mit dem Handy, Ergebnis abfragen."""
    print(f"\n  Bitte mit dem Handy pruefen: WLAN '{ssid or AUSLIEFERUNG_NAME + '...'}' verbinden "
          f"(Passwort {AP_PASSWORT}).")
    zeilen = []
    if ja("  Oeffnet sich die WLAN-Auswahl der Box von selbst?", False):
        zeilen.append("OK      AP: WLAN-Auswahl oeffnet sich am Handy (manuell bestaetigt)")
    else:
        # bekannter Firmware-Fehler mega-20261119 (Anmeldemaske statt WLAN-Auswahl)
        zeilen.append("WARNUNG AP: WLAN-Auswahl oeffnet sich am Handy nicht von selbst (manuell)")
    if ja(f"  Zeigt http://{AP_IP}/setup am Handy die WLAN-Auswahl (ohne Passwort)?"):
        zeilen.append(f"OK      AP: http://{AP_IP}/setup zeigt die WLAN-Auswahl (manuell bestaetigt)")
    else:
        zeilen.append(f"FEHLER  AP: http://{AP_IP}/setup zeigt keine WLAN-Auswahl (manuell)")
    if ja(f"  Zeigt http://{AP_IP}/{DASHBOARD_DATEI} am Handy die Messwerte?"):
        zeilen.append(f"OK      AP: http://{AP_IP}/{DASHBOARD_DATEI} erreichbar (manuell bestaetigt)")
    else:
        zeilen.append(f"FEHLER  AP: http://{AP_IP}/{DASHBOARD_DATEI} nicht erreichbar (manuell)")
    return zeilen


def kundenpaket(args):
    """Manifest fuer Toolbox/Flasher aus den Box-Klassen erzeugen (keine Box noetig)."""
    print("geschrieben:", os.path.relpath(manifest_schreiben(), ROOT))


def sha256(pfad):
    import hashlib
    h = hashlib.sha256()
    with open(pfad, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description="Testablauf fuer openandhome-Sensorboxen.")
    parser.add_argument("aktion", choices=["aufsetzen", "sicherung", "pruefen", "dashboard", "beenden", "kundenpaket"])
    parser.add_argument("--port", default="/dev/ttyUSB0")
    parser.add_argument("--host", help="IP der Box (Standard: per USB gelesen)")
    parser.add_argument("--ohne-flash", action="store_true", help="aufsetzen ohne Sicherung/Flashen")
    parser.add_argument("--ohne-fragen", action="store_true",
                        help="aufsetzen ohne Rueckfragen: Vorgaben wie bei Enter, freie Unit, nicht erkennbare Sensoren aus")
    parser.add_argument("--zabbix", metavar="SERVER", help="aufsetzen (Typ 2026): Zabbix-Controller mit diesem Server einschalten")
    parser.add_argument("--am2320", action="store_true",
                        help="aufsetzen: AM2320-Variante erzwingen; kundenpaket: AM2320-Teil des Manifests erzeugen")
    parser.add_argument("--wlan-datei", help="Datei mit SSID (Zeile 1) und Key (Zeile 2), Standard ~/.config/openandhome/wlan.txt falls vorhanden")
    parser.add_argument("--syslog-ip", default="192.168.9.4")
    parser.add_argument("--wlan-reset", action="store_true", help="beenden: WLAN ohne Rueckfrage zuruecksetzen")
    parser.add_argument("--ohne-wlan-reset", action="store_true", help="beenden: WLAN nicht zuruecksetzen")
    args = parser.parse_args()

    if args.aktion == "aufsetzen":
        aufsetzen(args)
        return
    if args.aktion == "beenden":
        beenden(args)
        return
    if args.aktion == "sicherung":
        sicherung(args)
        return
    if args.aktion == "kundenpaket":
        kundenpaket(args)
        return
    ip = args.host or usb_ip(args.port)
    if not ip:
        sys.exit("FEHLER: IP nicht per USB lesbar - --host angeben.")
    box = http_bereit(args.port, ip)
    if args.aktion == "dashboard":
        dashboard_hochladen(box)
    else:
        ok, _ = pruefe(box, args.port)
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
