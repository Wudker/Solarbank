"""Solarbank Rev.A / STM32U031F8. Uruchom z terminala: python MPPT_Demo_start.py"""
import argparse
from datetime import datetime
from pathlib import Path
import socket
import subprocess
import time

from tools.report import parse_row, report
from tools.stlink import ROOT, connection
from xlsxwriter.exceptions import XlsxWriterException

HINTS = {
    "TIME_LIMIT": "Minęło 20 minut. Arkusz zawiera wszystkie dotychczasowe próbki.",
    "USB_DETECTED": "PC14 wykrył wejście USB płytki. Pozostaw podłączony ST-Link, odłącz USB Solarbanku.",
    "BAT_RANGE": "Napięcie ogniwa odczytane przez PA0 poza zakresem 3,20–4,15 V.",
    "PV_LIMIT": "INA219 zarejestrował napięcie co najmniej 18 V.",
    "INA_RANGE": "Przekroczony zakres pomiarowy INA219. Sprawdź bocznik i prąd.",
    "REVERSE_CURRENT": "Ujemny prąd po dołączeniu toru. Sprawdź kierunek IN+ → IN−.",
    "INA_CONFIG": "Sprawdź zasilanie, adres 0x40 oraz SDA i SCL INA219.",
    "MCP_WRITE_READBACK": "Pozycja MCP4018 nie została potwierdzona. Sprawdź układ na I²C.",
    "HOST_LOST": "STM32 utracił kontakt z rejestratorem.",
}


def lines(sock):
    """Yield complete RTT lines, or None on socket timeout."""
    pending = b""
    while True:
        try:
            block = sock.recv(4096)
        except socket.timeout:
            yield None
            continue
        if not block:
            raise ConnectionError("Połączenie RTT zostało zamknięte.")
        pending += block
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            yield line.rstrip(b"\r").decode("ascii", errors="replace")
        if len(pending) > 8192:
            raise ValueError("Nierozpoznany strumień na porcie RTT.")


def capture(sock, out):
    stream = lines(sock)
    start_sent = False
    active = False
    until = time.monotonic() + 10
    next_cmd = 0
    last_data = time.monotonic()
    previous = None
    last_wait = -15000
    try:
        for line in stream:
            now = time.monotonic()
            if now >= until:
                if active:
                    raise TimeoutError("Upłynął limit sesji. Zapisano część pomiaru.")
                raise TimeoutError("Brak odpowiedzi MPPT2. Wznów procesor po F5 lub zamknij "
                                   "stary OpenOCD i uruchom skrypt ponownie.")
            if active and now - last_data > 12:
                raise TimeoutError("Brak danych z pracującego STM32 przez 12 s. Sprawdź zasilanie i RTT.")
            if now >= next_cmd:
                sock.sendall(b"K" if active or start_sent else b"?")
                next_cmd = now + (2 if active else 1)
            if line is None:
                continue
            if not active:
                if line == "#MPPT2,BUSY":
                    raise RuntimeError("Na płytce trwa inna sesja pomiarowa.")
                if line.startswith("#MPPT2,FAULT,"):
                    code = line.rsplit(",", 1)[1]
                    raise RuntimeError(code + " " + HINTS.get(code, "Sprawdź tor pomiarowy."))
                if line == "#MPPT2,IDLE" and not start_sent:
                    sock.sendall(b"S")
                    start_sent = True
                    continue
                if not (start_sent and line == "#BEGIN,MPPT2"):
                    continue
                active = True
                until = now + 1202   # allow delivery of STM32's END at 1200 s
                print("STM32 rozpoczął sesję. Ctrl+C kończy ją z zapisem.")
            last_data = now
            out.write(line + "\n")
            out.flush()
            if line.startswith("#END,"):
                start_sent = False
                return
            if line.startswith("#TRIAL_OK,"):
                print(f"Zapisano serię {line.split(',')[1]} z 8.")
            elif line.startswith("#RETRY,"):
                print("Za mały sygnał pod obciążeniem. STM32 odłączył panel i ponowi próbę.")
            row = parse_row(line)
            if row:
                state = row["phase"], row["trial"], row["attempt"]
                if state != previous or (state[0] == "WAIT" and row["time_ms"] - last_wait >= 15000):
                    print(f'{row["time_ms"]/1000:6.0f} s | {state[0]:6} | seria {state[1]}/8, '
                          f'krok {row["step"]} | {row["pv_mv"]/1000:.3f} V, '
                          f'{row["current_ua"]/1000:.2f} mA, {row["power_uw"]/1000:.2f} mW')
                    if state[0] == "WAIT":
                        last_wait = row["time_ms"]
                previous = state
    finally:
        if start_sent:
            try:
                sock.sendall(b"X")
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    line = next(stream)
                    if line and active:
                        out.write(line + "\n")
                        out.flush()
                        if line.startswith("#END,"):
                            break
            except (OSError, StopIteration, ValueError):
                pass


def main():
    parser = argparse.ArgumentParser(description="Porównanie wielkości kroku P&O przez ST-Link.")
    parser.add_argument("--openocd", help="ścieżka do openocd.exe")
    parser.add_argument("--scripts", type=Path, help="folder st_scripts z target/stm32u0x.cfg")
    parser.add_argument("--port", type=int, default=9090, help="lokalny port RTT (9090)")
    parser.add_argument("--rtt-only", action="store_true", help="połącz tylko z uruchomionym RTT")
    parser.add_argument("--raport", type=Path, metavar="FOLDER", help="odtwórz Excel i CSV z rtt.log")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port musi być w zakresie 1–65535.")
    if args.raport:
        folder = args.raport
    else:
        folder = ROOT / "wyniki" / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        folder.mkdir(parents=True)
        print(f"Folder sesji: {folder}")
        with (folder / "rtt.log").open("w", encoding="utf-8", newline="\n") as out:
            try:
                with connection(args, folder) as sock:
                    capture(sock, out)
            except KeyboardInterrupt:
                out.write("#HOST,PRZERWANO PRZEZ UŻYTKOWNIKA\n")
            except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
                msg = str(exc).replace("\n", " ")
                out.write(f"#HOST,{msg}\n")
                print(msg)
    try:
        ending, complete, valid = report(folder)
    except (OSError, ValueError, XlsxWriterException) as exc:
        print(f"Nie udało się zapisać raportu: {exc}. Zamknij otwarty arkusz i użyj --raport.")
        return 1
    print(f"Zakończenie: {ending}. Serie kompletne: {complete}/8, serie OK: {valid}.")
    if ending in HINTS:
        print(HINTS[ending])
    print(f"Excel: {folder / 'wyniki.xlsx'}")
    return 0 if ending == "DONE" and complete == 8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
