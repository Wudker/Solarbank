"""Build with the existing Cube tools and expose the board's RTT channel."""
import os
from pathlib import Path
import shutil
import socket
import string
import subprocess
import time
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]


def latest(paths):
    candidates = [p for p in paths if p.is_file()]
    return max(candidates, key=lambda p: p.stat().st_mtime, default=None)


def build():
    env = os.environ.copy()
    bundles = []
    if env.get("CUBE_BUNDLE_PATH"):
        bundles.append(Path(env["CUBE_BUNDLE_PATH"]))
    if env.get("LOCALAPPDATA"):
        bundles.append(Path(env["LOCALAPPDATA"]) / "stm32cube/bundles")
    names = [("cmake", "cmake"), ("ninja", "ninja"), ("gnu-tools-for-stm32", "arm-none-eabi-gcc")]
    for bundle, name in names:
        if shutil.which(name, path=env.get("PATH")):
            continue
        binary = latest(p for root in bundles for p in root.glob(f"{bundle}/*/bin/{name}.exe"))
        if binary is None and name == "ninja":
            binary = latest(p for root in bundles for p in root.glob("ninja/*/ninja.exe"))
        if binary is None:
            raise RuntimeError(f"Brakuje {name}. Uruchom skrypt w terminalu STM32Cube w VS Code "
                               "albo dodaj katalog bin tego narzędzia do PATH.")
        env["PATH"] = str(binary.parent) + os.pathsep + env.get("PATH", "")
    cmake = shutil.which("cmake", path=env["PATH"])
    for args in (["--preset", "Debug", "-B", "build/MPPT"], ["--build", "build/MPPT"]):
        subprocess.run([cmake, *args], cwd=ROOT, env=env, check=True)
    elf = "build/MPPT/Solar_bank.elf"
    if not (ROOT / elf).is_file():
        raise RuntimeError("Brak Solar_bank.elf po kompilacji.")
    return elf


def openocd_path(explicit):
    if explicit:
        path = Path(explicit)
        if path.is_file():
            return path.resolve()
        raise RuntimeError(f"Brak OpenOCD pod ścieżką {path}")
    local = shutil.which("openocd")
    if local:
        return Path(local).resolve()
    roots = []
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            drive = Path(f"{letter}:/")
            for base in ("ST", "STM", "Program Files/STMicroelectronics", "STMicroelectronics"):
                parent = drive / base
                if parent.is_dir():
                    roots.append(parent)
        for root in roots:
            matches = root.rglob("openocd.exe")
            binary = latest(matches)
            if binary:
                return binary
    raise RuntimeError('Nie znaleziono OpenOCD. Dodaj parametr --openocd "pełna ścieżka do openocd.exe".')


def connect(port, timeout=0.4):
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.settimeout(0.4)
    return sock


@contextmanager
def connection(args, folder):
    if args.rtt_only:
        with connect(args.port, 3) as sock:
            yield sock
        return
    try:
        existing = connect(args.port)
    except OSError:
        existing = None
    if existing is not None:
        print("Połączenie z już otwartym RTT. Firmware pozostaje w wersji wgranej na płytkę.")
        with existing:
            yield existing
        return

    exe = openocd_path(args.openocd)
    scripts = args.scripts

    if not scripts and os.environ.get("OPENOCD_SCRIPTS"):
        scripts = Path(os.environ["OPENOCD_SCRIPTS"])

    if not scripts:
        for parent in exe.parents:
            if parent.name == "plugins":
                cfg = latest(parent.rglob("stm32u0x.cfg"))
                if cfg:
                    scripts = cfg.parent.parent
                    break

    if not scripts:
        for base in (exe.parent.parent, exe.parent.parent.parent):
            for suffix in ("st_scripts", "share/openocd/scripts", "scripts"):
                candidate = base / suffix
                if (candidate / "target/stm32u0x.cfg").is_file():
                    scripts = candidate
                    break
            if scripts:
                break

    if not scripts or not (scripts / "target/stm32u0x.cfg").is_file():
        raise RuntimeError("Nie znaleziono konfiguracji STM32U0.")

    print(f"OpenOCD: {exe}")
    print(f"Konfiguracja: {scripts}")

    elf = build()
    cmd = [str(exe)]
    if scripts:
        cmd += ["-s", str(scripts)]
    cmd += ["-c", "bindto 127.0.0.1", "-c", "gdb_port disabled", "-c", "tcl_port disabled",
            "-c", "telnet_port disabled",
            "-c", "if {[catch {find interface/stlink-dap.cfg} f]} "
                  "{adapter driver st-link; st-link vid_pid 0x0483 0x3748 0x0483 0x374b "
                  "0x0483 0x374d 0x0483 0x374e 0x0483 0x374f 0x0483 0x3752 "
                  "0x0483 0x3753 0x0483 0x3754} else {source $f}"]
    try:
        with connect(7184):
            cmd += ["-c", "st-link backend tcp 7184"]
    except OSError:
        pass
    cmd += ["-c", "transport select dapdirect_swd", "-f", "target/stm32u0x.cfg",
            "-c", "adapter speed 1000", "-c", "init", "-c", "reset halt",
            "-c", f"if {{[catch {{verify_image {elf}}}]}} {{program {elf} verify}}",
            "-c", "reset run", "-c", "sleep 1000", "-c", 'rtt setup 0x20000000 0x2000 "SEGGER RTT"',
            "-c", "rtt start", "-c", f"rtt server start {args.port} 0"]
    log = folder / "openocd.log"
    print("ST-Link sprawdza firmware i w razie potrzeby programuje STM32.")
    with log.open("wb") as output:
        process = subprocess.Popen(cmd, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
        try:
            until = time.monotonic() + 60
            while time.monotonic() < until and process.poll() is None:
                try:
                    sock = connect(args.port)
                except OSError:
                    time.sleep(0.2)
                    continue
                with sock:
                    yield sock
                return
            raise RuntimeError(f"OpenOCD nie otworzył RTT. Zamknij sesję F5. Szczegóły w {log}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
