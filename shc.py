#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SHC - System Health Checker

On-site inspection of used PCs and notebooks from a Linux live system.
Single file, Python 3.7+, standard library only. Internal drives are only
ever read, never written to.
"""

import argparse
import array
import collections
import datetime
import errno
import getpass
import glob
import hashlib
import html
import json
import math
import mmap
import multiprocessing
import os
import platform
import re
import select
import shutil
import signal
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import wave
import zlib

try:
    import fcntl
    import termios
    import tty
except ImportError:  # not on Linux: only the parsers are usable (unit tests)
    fcntl = termios = tty = None

VERSION = "0.2.0"
BUILD_YEAR = 2026

# Prefix for /sys, /proc and /dev lookups, so tests can point at fixtures.
ROOT = os.environ.get("SHC_ROOT", "")

OK, INFO, WARN, CRIT, SKIP = "OK", "INFO", "WARN", "CRIT", "SKIP"
NOT_REPORTED = "Not reported"
MIB = 1024 * 1024
GIB = 1024 * MIB


class StopAll(Exception):
    """User asked to end the current step."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def read(path, default=None):
    try:
        with open(ROOT + path, "rb") as f:
            return f.read().decode("utf-8", "replace").strip("\0\n\r\t ")
    except OSError:
        return default


def read_bytes(path):
    try:
        with open(ROOT + path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def read_int(path, default=None):
    try:
        return int(read(path, ""), 0)
    except ValueError:
        return default


def exists(path):
    return os.path.exists(ROOT + path)


def find(pattern):
    """Sorted glob below ROOT; returned paths do not include ROOT."""
    hits = glob.glob(glob.escape(ROOT) + pattern)
    return sorted(h[len(ROOT):].replace("\\", "/") for h in hits)


def base(path):
    return path.rstrip("/").rsplit("/", 1)[-1]


def have(cmd):
    return shutil.which(cmd) is not None


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def tool_env():
    env = dict(os.environ)
    env.update(LC_ALL="C", LANG="C", DEBIAN_FRONTEND="noninteractive")
    return env


def run(cmd, timeout=30, stderr=True, daemon=False):
    """Run a command and return (exit code, output). Never raises on failure.

    daemon=True discards output: a child that forks into the background would
    otherwise keep the pipe open and block us.
    """
    out = subprocess.DEVNULL if daemon else subprocess.PIPE
    err = subprocess.STDOUT if stderr and not daemon else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=err, env=tool_env(),
                                start_new_session=True)
    except OSError as e:
        return 127, str(e)
    try:
        data, _ = proc.communicate(timeout=timeout)
        return proc.returncode, (data or b"").decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        kill_group(proc)
        return 124, "timeout"
    except BaseException:
        kill_group(proc)
        raise


def run_json(cmd, timeout=60):
    _, out = run(cmd, timeout, stderr=False)
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def dig(data, *keys, **kw):
    for k in keys:
        try:
            data = data[k]
        except (KeyError, IndexError, TypeError):
            return kw.get("default")
    return data


PLACEHOLDERS = re.compile(
    r"^(to be filled.*|default string|system (serial|product|manufacturer|"
    r"version|sku).*|chassis serial.*|base ?board serial.*|not (specified|"
    r"applicable|available|provided)|none|n/?a|null|unknown|undefined|empty|"
    r"o\.?e\.?m\.?|sku|serial|asset.*|no asset.*|invalid|0+|x+|\.+|-+|"
    r"0?123456789\w*|(ff)+|no dimm|<.*>)$", re.I)


def clean(value):
    """Return None for empty values and vendor placeholders."""
    if value is None:
        return None
    value = re.sub(r"\s+", " ", str(value)).strip()
    return None if not value or PLACEHOLDERS.match(value) else value


def human(num, binary=False):
    if num is None:
        return NOT_REPORTED
    step = 1024.0 if binary else 1000.0
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB") if binary else \
            ("B", "kB", "MB", "GB", "TB", "PB")
    num = float(num)
    for unit in units:
        if abs(num) < step or unit == units[-1]:
            digits = 0 if unit in units[:2] or num >= 100 else 1
            return "%.*f %s" % (digits, num, unit)
        num /= step


def duration(sec):
    sec = int(max(0, sec))
    if sec >= 3600:
        return "%dh %02dm" % (sec // 3600, sec % 3600 // 60)
    return "%d:%02d" % (sec // 60, sec % 60)


# ---------------------------------------------------------------------------
# Terminal UI
# ---------------------------------------------------------------------------

BANNER = [
    " ███████╗██╗  ██╗ ██████╗ ",
    " ██╔════╝██║  ██║██╔════╝ ",
    " ███████╗███████║██║      ",
    " ╚════██║██╔══██║██║      ",
    " ███████║██║  ██║╚██████╗ ",
    " ╚══════╝╚═╝  ╚═╝ ╚═════╝ ",
]
BANNER_ASCII = [
    r"  ____  _   _  ____ ",
    r" / ___|| | | |/ ___|",
    r" \___ \| |_| | |    ",
    r"  ___) |  _  | |___ ",
    r" |____/|_| |_|\____|",
]
PULSE = "___/\\_____/\\  ____/\\_____/\\  ____/\\____"

ANSI_RE = re.compile(r"\033\[[0-9;?]*[A-Za-z]")


class UI:
    COLORS = {"red": "91", "green": "92", "yellow": "93", "blue": "94",
              "magenta": "95", "cyan": "96", "white": "97", "grey": "37",
              "bold": "1", "dim": "90"}
    LEVEL = {OK: ("green", "  OK  "), INFO: ("cyan", " INFO "),
             WARN: ("yellow", " WARN "), CRIT: ("red", " CRIT "),
             SKIP: ("dim", " SKIP ")}
    GRADIENT = (51, 45, 39, 33, 63, 99)

    def __init__(self):
        self.tty = sys.stdout.isatty()
        self.color = self.tty
        self.anim = self.tty
        self.interactive = self.tty and sys.stdin.isatty()
        self.term = os.environ.get("TERM", "")
        self.unicode = "utf" in (sys.stdout.encoding or "").lower()
        self.live = False

    @property
    def width(self):
        return max(60, min(shutil.get_terminal_size((80, 25)).columns, 110))

    def c(self, text, *names):
        if not self.color:
            return text
        codes = ";".join(self.COLORS[n] for n in names)
        return "\033[%sm%s\033[0m" % (codes, text)

    def write(self, text):
        sys.stdout.write(text)
        sys.stdout.flush()

    def line(self, text=""):
        self.clear_live()
        if not self.unicode:
            text = text.encode("ascii", "replace").decode()
        self.write(text + "\n")

    def clear_live(self):
        if self.live:
            self.write("\r\033[K")
            self.live = False

    def status(self, text):
        """Transient line that is overwritten by the next output."""
        if not self.tty:
            return
        plain = ANSI_RE.sub("", text)
        if len(plain) >= self.width:
            text = plain[:self.width - 1]
        self.write("\r\033[K" + text)
        self.live = True

    def pause(self, sec):
        if self.anim:
            time.sleep(sec)

    def banner(self):
        art = BANNER if self.unicode else BANNER_ASCII
        rich = self.color and "256" in self.term
        self.line()
        for i, row in enumerate(art):
            code = "38;5;%d" % self.GRADIENT[i % 6] if rich else \
                ("96" if i < 3 else "94")
            if self.anim:
                for x in range(0, len(row), 3):
                    self.write("\033[%sm%s" % (code, row[x:x + 3]))
                    time.sleep(0.006)
                self.write("\033[0m\n")
            else:
                self.line("\033[%sm%s\033[0m" % (code, row) if self.color
                          else row)
        if self.anim:
            for x in range(1, len(PULSE) + 1):
                self.write("\r " + self.c(PULSE[:x], "green"))
                time.sleep(0.012)
            self.write("\n")
        self.typed(" System Health Checker v%s - used PC inspection" % VERSION)

    def typed(self, text, *colors):
        colors = colors or ("bold", "white")
        if not self.anim:
            self.line(self.c(text, *colors))
            return
        for ch in text:
            self.write(self.c(ch, *colors))
            time.sleep(0.008)
        self.write("\n")

    def section(self, title):
        ch = "═" if self.unicode else "="
        fill = ch * max(3, self.width - len(title) - 6)
        self.line()
        self.line(self.c(ch * 3 + " ", "blue") +
                  self.c(title, "bold", "white") + self.c(" " + fill, "blue"))
        self.pause(0.1)

    def badge(self, level):
        color, text = self.LEVEL[level]
        return self.c("[" + text + "]", color)

    def bar(self, frac, width=24):
        frac = max(0.0, min(1.0, frac))
        full, empty = ("█", "░") if self.unicode else ("#", "-")
        n = int(frac * width)
        return self.c(full * n, "cyan") + self.c(empty * (width - n), "dim")

    def progress(self, label, elapsed, total, extra=""):
        spin = "|/-\\"[int(time.time() * 4) % 4]
        frac = elapsed / float(total) if total else 0
        self.status(" %s %s %s %3d%% %s left %s" % (
            self.c(spin, "cyan"), label, self.bar(frac), min(100, frac * 100),
            duration(total - elapsed), self.c(extra, "dim")))

    def ask(self, prompt, default=""):
        self.clear_live()
        if not self.interactive:
            return default
        try:
            answer = input(self.c(" ? ", "magenta") + prompt + " ").strip()
        except EOFError:
            return default
        return answer or default

    def choose(self, prompt, valid, default):
        while True:
            a = self.ask(prompt, default).lower()
            if a in valid:
                return a
            self.line(self.c("   Please enter one of: " + ", ".join(valid),
                             "yellow"))

    def yes(self, prompt, default=False):
        hint = "[Y/n]" if default else "[y/N]"
        return self.choose(prompt + " " + hint, ("y", "n"),
                           "y" if default else "n") == "y"


ui = UI()


class RawInput:
    """Unbuffered, silent keyboard input on the terminal."""

    def __init__(self, signals=True):
        self.signals = signals

    def __enter__(self):
        self.fd = sys.stdin.fileno()
        self.saved = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        if not self.signals:
            mode = termios.tcgetattr(self.fd)
            mode[3] &= ~termios.ISIG
            termios.tcsetattr(self.fd, termios.TCSANOW, mode)
        return self

    def __exit__(self, *exc):
        termios.tcflush(self.fd, termios.TCIFLUSH)
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def key(self, timeout=None):
        ready, _, _ = select.select([self.fd], [], [], timeout)
        return os.read(self.fd, 32).decode("utf-8", "replace") if ready else ""


# ---------------------------------------------------------------------------
# Collected data
# ---------------------------------------------------------------------------

class Result:
    def __init__(self, stage, area, name, level, text, details=None):
        self.stage = stage
        self.area, self.name, self.level = area, name, level
        self.text, self.details = text, list(details or [])


class Context:
    def __init__(self, hours=8.0):
        self.mode = None
        self.hours = hours
        self.stage = "hardware"
        self.redact = False
        self.cpu_stats = None
        self.system_vendor = self.system_model = self.system_serial = ""
        self.specs = collections.OrderedDict()
        self.results = []
        self.secrets = set()
        self.disks = []
        self.pci = []
        self.usb = []
        self.displays = []
        self.batteries = []
        self.log_seen = set()
        self.smart_jobs = {}

    def spec(self, section, key, value, secret=False):
        value = clean(value)
        if secret and value and len(value) >= 4:
            self.secrets.add(value)
        self.specs.setdefault(section, []).append((key, value or NOT_REPORTED))

    def add(self, area, name, level, text, details=None):
        self.results.append(Result(self.stage, area, name, level, text,
                                   details))
        ui.line(" %s %s %s" % (ui.badge(level), ui.c(name + ":", "bold"), text))
        for d in details or []:
            ui.line("          " + ui.c("- " + d, "dim"))

    def level(self):
        for lvl in (CRIT, WARN, INFO):
            if any(r.level == lvl for r in self.results):
                return lvl
        return OK


# ---------------------------------------------------------------------------
# Tool check, network and package installation
# ---------------------------------------------------------------------------

# command, package, purpose
TOOLS = [
    ("lsblk", "util-linux", "Drive and partition list"),
    ("dmidecode", "dmidecode", "RAM modules and slots"),
    ("lspci", "pciutils", "GPU, network and controller names"),
    ("lsusb", "usbutils", "USB device names"),
    ("smartctl", "smartmontools", "Drive health and self-tests"),
    ("nvme", "nvme-cli", "NVMe health (if smartctl is missing)"),
    ("hdparm", "hdparm", "SATA drive password check"),
    ("memtester", "memtester", "RAM test (else: basic built-in test)"),
    ("stress-ng", "stress-ng", "CPU load (else: built-in load test)"),
    ("speaker-test", "alsa-utils", "Speaker test"),
    ("arecord", "alsa-utils", "Microphone test"),
    ("v4l2-ctl", "v4l-utils", "Webcam test"),
    ("iw", "iw", "Wi-Fi standards and scan"),
]

PACKAGE_MANAGERS = [
    ("apt-get", ["apt-get", "update"],
     ["apt-get", "install", "-y", "--no-install-recommends"]),
    ("dnf", None, ["dnf", "install", "-y"]),
    ("pacman", ["pacman", "-Sy"], ["pacman", "-S", "--noconfirm", "--needed"]),
    ("zypper", None, ["zypper", "--non-interactive", "install"]),
    ("apk", ["apk", "update"], ["apk", "add"]),
]


def tool_check():
    ui.section("Tool check")
    missing = []
    for cmd, pkg, purpose in TOOLS:
        found = have(cmd)
        if not found:
            missing.append((cmd, pkg, purpose))
        mark = ui.c("[ installed ]", "green") if found else \
            ui.c("[  missing  ]", "yellow")
        ui.line(" %s %-13s %s" % (mark, cmd, ui.c(purpose, "dim")))
        ui.pause(0.03)
    ui.line()
    ui.line(" %d of %d tools available. Missing tools only disable the tests "
            "shown." % (len(TOOLS) - len(missing), len(TOOLS)))
    return missing


def online():
    """True only with real internet access (a login page does not count)."""
    try:
        r = urllib.request.urlopen(
            "http://detectportal.firefox.com/success.txt", timeout=6)
        return r.read(64).strip() == b"success"
    except (OSError, ValueError):
        return False


def install_packages(pkgs):
    """Install packages with whatever package manager is around."""
    pm = next((p for p in PACKAGE_MANAGERS if have(p[0])), None)
    if not pm:
        ui.line(ui.c(" No supported package manager found.", "yellow"))
        return
    ui.status(" Checking internet connection ...")
    if not online():
        ui.line(ui.c(" No internet connection.", "yellow"))
        return
    if not ROOT and not is_live_system() and not ui.yes(
            "This is not a live system: packages will be installed on this "
            "computer's own drive. Continue?"):
        return
    if pm[1]:
        ui.status(" Updating package lists ...")
        rc, out = run(pm[1], 300)
        if rc:
            ui.line(ui.c(" Package list update reported a problem: " +
                         last_line(out), "yellow"))
    for pkg in sorted(set(pkgs)):
        ui.status(" Installing %s ..." % pkg)
        rc, out = run(pm[2] + [pkg], 600)
        if rc:
            ui.line(" %s %s: %s" % (ui.badge(WARN), pkg, last_line(out)))
        else:
            ui.line(" %s %s" % (ui.badge(OK), pkg))


def install_tools(missing):
    install_packages(m[1] for m in missing)


def last_line(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return lines[-1][:120] if lines else "no output"


def wifi_interfaces():
    return [base(p) for p in find("/sys/class/net/*")
            if exists(p + "/wireless") or exists(p + "/phy80211")]


# PCI vendor id -> driver modules to try, firmware package to install
WIFI_HINTS = {
    "0x8086": (["iwlwifi"], "firmware-iwlwifi"),            # Intel
    "0x168c": (["ath11k_pci", "ath10k_pci", "ath9k"],
               "firmware-atheros"),                         # Qualcomm Atheros
    "0x17cb": (["ath11k_pci", "ath10k_pci"], "firmware-atheros"),
    "0x14e4": (["brcmfmac", "b43"], "firmware-brcm80211"),  # Broadcom
    "0x10ec": (["rtw89_8852be", "rtw88_8822be", "rtw88_8821ce",
                "rtl8xxxu"], "firmware-realtek"),           # Realtek
    "0x14c3": (["mt7921e", "mt7921u"], "firmware-misc-nonfree"),  # MediaTek
}


def wifi_chips():
    """Wireless controllers on the buses, even with no driver loaded."""
    chips = []
    names = {}
    if have("lspci"):
        for d in parse_lspci(run(["lspci", "-Dvmmnn"])[1]):
            names[d["slot"]] = d["name"]
    for p in find("/sys/bus/pci/devices/*"):
        if read(p + "/class", "") != "0x028000":
            continue
        chips.append({
            "name": names.get(base(p)) or "%s %s" % (read(p + "/vendor", "?"),
                                                     read(p + "/device", "?")),
            "vendor": read(p + "/vendor", "").lower(),
            "driver": base(os.path.realpath(ROOT + p + "/driver"))
            if exists(p + "/driver") else None,
            "path": p})
    for dev in usb_devices().values():
        if re.search(r"wireless|wlan|802\.11|wi-?fi", dev["name"] or "",
                     re.I):
            chips.append({"name": dev["name"] or dev["id"], "vendor": "",
                          "driver": None, "path": None})
    return chips


def wifi_firmware_log():
    """Kernel lines that show a firmware load failure."""
    lines = kernel_log()
    if not lines:
        return []
    hits = [l for l in lines if re.search(r"firmware", l, re.I) and
            re.search(r"failed|error|missing|timeout", l, re.I)]
    return hits[-3:]


def wifi_diagnose():
    """Explain a missing Wi-Fi interface. True if one appeared meanwhile."""
    ui.line(ui.c(" No working Wi-Fi interface - looking for the reason ...",
                 "yellow"))
    chips = wifi_chips()
    if not chips:
        ui.line(ui.c(" No Wi-Fi hardware visible: disabled in the BIOS/UEFI,"
                     " removed, or defective.", "yellow"))
        return False
    for chip in chips:
        ui.line(" Found: %s" % chip["name"])
        modules, package = WIFI_HINTS.get(chip["vendor"], (None, None))
        if chip["driver"]:
            ui.line("  Driver loaded (%s)." % chip["driver"])
            failures = wifi_firmware_log()
            if not failures:
                ui.line(ui.c("  No firmware error logged. Check the hardware"
                             " switch, the Fn key and the BIOS settings.",
                             "yellow"))
                continue
            ui.line(ui.c("  The driver is waiting for firmware that this live"
                         " system does not carry:", "yellow"))
            for line in failures:
                ui.line(ui.c("    " + line[:105], "dim"))
            package = package or "linux-firmware"
            if not ui.yes("  Install '%s' now? (needs internet, e.g. an "
                          "Ethernet cable)" % package, default=True):
                ui.line("  Alternative: boot a live image with the non-free "
                        "firmware included.")
                continue
            install_packages([package])
            if chip["path"]:
                for module in modules or []:
                    run(["modprobe", "-r", module], 10)
                for module in modules or []:
                    run(["modprobe", module], 10)
        else:
            if not modules:
                ui.line(ui.c("  No driver loaded, and none known for this "
                             "chip - this live system is probably too "
                             "minimal.", "yellow"))
                continue
            ui.status("  Trying to load the driver ...")
            for module in modules:
                run(["modprobe", module], 10)
            if chip["path"] and exists(chip["path"] + "/driver"):
                chip["driver"] = base(os.path.realpath(
                    ROOT + chip["path"] + "/driver"))
                ui.line("  Driver loaded (%s)." % chip["driver"])
                failures = wifi_firmware_log()
                if failures:
                    ui.line(ui.c("  But the firmware is missing on this "
                                 "live system:", "yellow"))
                    for line in failures:
                        ui.line(ui.c("    " + line[:105], "dim"))
                    if package:
                        ui.line("  The '%s' package would fix this." % package)
                elif wifi_interfaces():
                    ui.line("  %s Adapter is up now." % ui.badge(OK))
                else:
                    ui.line(ui.c("  Still no interface - check the hardware "
                                 "switch and the BIOS settings.", "yellow"))
            else:
                ui.line(ui.c("  No driver for this chip in this live system.",
                             "yellow"))
                if package:
                    ui.line("  A live image with the '%s' package, or a "
                            "less minimal image, would fix this." % package)
    return bool(wifi_interfaces())


def rfkill_unblock():
    """Lift software blocks; return True if a hardware switch blocks Wi-Fi."""
    hard = False
    for p in find("/sys/class/rfkill/*"):
        if read(p + "/type") != "wlan":
            continue
        if read(p + "/hard") == "1":
            hard = True
        if read(p + "/soft") == "1":
            try:
                with open(ROOT + p + "/soft", "w") as f:
                    f.write("0")
            except OSError:
                pass
    return hard


def split_escaped(line):
    """Split nmcli terse output, where ':' inside values is escaped."""
    parts = re.split(r"(?<!\\)((?:\\\\)*):", line)
    fields = [parts[0]]
    for i in range(1, len(parts), 2):
        fields[-1] += parts[i]
        fields.append(parts[i + 1])
    return [re.sub(r"\\(.)", r"\1", f) for f in fields]


def parse_nmcli(out):
    nets = []
    for line in out.splitlines():
        f = split_escaped(line)
        if len(f) < 3 or not f[0]:
            continue
        sec = f[2].upper()
        kind = "802.1X" if "802.1X" in sec else \
            "WPA3" if "WPA3" in sec and "WPA2" not in sec else \
            "WPA" if "WPA" in sec else \
            "WEP" if "WEP" in sec else "Open"
        nets.append({"ssid": f[0], "signal": int(f[1] or 0), "sec": kind})
    return best_networks(nets)


def parse_iw_scan(out):
    nets = []
    cur = None
    for line in out.splitlines():
        if line.startswith("BSS "):
            cur = {"ssid": "", "signal": 0, "sec": "Open"}
            suites = ""
            nets.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("signal:"):
            m = re.search(r"-?\d+(\.\d+)?", s)
            if m:
                dbm = float(m.group())
                cur["signal"] = int(max(0, min(100, 2 * (dbm + 100))))
        elif s.startswith("SSID:"):
            raw = re.sub(r"\\x([0-9a-fA-F]{2})",
                         lambda m: chr(int(m.group(1), 16)),
                         s[5:].strip().encode("utf-8").decode("latin-1"))
            cur["ssid"] = raw.encode("latin-1").decode("utf-8", "replace") \
                .strip("\0")
        elif s.startswith("capability:") and "Privacy" in s:
            if cur["sec"] == "Open":
                cur["sec"] = "WEP"
        elif s.startswith("RSN:") or s.startswith("WPA:"):
            cur["sec"] = "WPA"
        elif "Authentication suites:" in s:
            suites += " " + s.split(":", 1)[1]
            if "802.1X" in suites:
                cur["sec"] = "802.1X"
            elif "SAE" in suites and "PSK" not in suites:
                cur["sec"] = "WPA3"
            else:
                cur["sec"] = "WPA"
    return best_networks([n for n in nets if n["ssid"]])


def best_networks(nets):
    best = {}
    for n in nets:
        if n["ssid"] not in best or n["signal"] > best[n["ssid"]]["signal"]:
            best[n["ssid"]] = n
    return sorted(best.values(), key=lambda n: -n["signal"])


def wifi_backend():
    if have("nmcli"):
        _, out = run(["nmcli", "-t", "-f", "RUNNING", "general"], 10)
        if out.strip() == "running":
            return "nmcli"
    if have("iwctl"):
        rc, _ = run(["systemctl", "is-active", "--quiet", "iwd"], 10)
        if rc == 0:
            return "iwd"
    if have("wpa_supplicant"):
        return "wpa"
    return None


def wifi_scan(backend, iface):
    if backend == "nmcli":
        run(["nmcli", "radio", "wifi", "on"], 10)
        _, out = run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device",
                      "wifi", "list", "ifname", iface, "--rescan", "yes"], 40)
        return parse_nmcli(out)
    if not have("iw"):
        return []
    run(["ip", "link", "set", iface, "up"], 10)
    for _ in range(4):
        rc, out = run(["iw", "dev", iface, "scan"], 30)
        if rc == 0:
            return parse_iw_scan(out)
        time.sleep(2)  # radio is busy right after being enabled
    return []


def wpa_config(ssid, sec, password, hidden):
    lines = ["network={", "  ssid=" + ssid.encode("utf-8").hex()]
    if hidden:
        lines.append("  scan_ssid=1")
    if sec == "Open":
        lines.append("  key_mgmt=NONE")
    elif sec == "WPA3":
        lines += ["  key_mgmt=SAE", "  ieee80211w=2",
                  '  sae_password="%s"' % password]
    else:
        psk = hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"),
                                  ssid.encode("utf-8"), 4096, 32)
        lines += ["  key_mgmt=WPA-PSK", "  psk=" + psk.hex()]
    return "\n".join(lines + ["}", ""])


def ipv4_address(iface):
    _, out = run(["ip", "-4", "addr", "show", "dev", iface, "scope",
                  "global"], 10)
    m = re.search(r"inet ([\d.]+)", out)
    return m.group(1) if m else None


def request_dhcp(iface):
    for _ in range(6):
        if ipv4_address(iface):
            return True
        time.sleep(1)
    for cmd in (["dhcpcd", "-4", "-w", "-t", "25", iface],
                ["dhclient", "-1", iface],
                ["udhcpc", "-i", iface, "-n", "-q"]):
        if have(cmd[0]):
            run(cmd, 40, daemon=True)
            if ipv4_address(iface):
                return True
    return False


def wifi_connect(backend, iface, ssid, sec, password, hidden):
    """Connect and return an error message, or None on success."""
    if backend == "nmcli":
        cmd = ["nmcli", "-w", "45", "device", "wifi", "connect", ssid,
               "ifname", iface]
        if password:
            cmd += ["password", password]
        if hidden:
            cmd += ["hidden", "yes"]
        rc, out = run(cmd, 60)
        return None if rc == 0 else last_line(out)

    if backend == "iwd":
        cmd = ["iwctl"]
        if password:
            cmd += ["--passphrase", password]
        cmd += ["station", iface, "connect-hidden" if hidden else "connect",
                ssid]
        rc, out = run(cmd, 45)
        if rc:
            return last_line(ANSI_RE.sub("", out))
    else:
        pidfile = "/run/shc-wpa.pid"
        old = read_int(pidfile)
        if old:
            try:
                os.kill(old, signal.SIGTERM)
                time.sleep(1)
            except OSError:
                pass
        fd, conf = tempfile.mkstemp(prefix="shc-", suffix=".conf")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(wpa_config(ssid, sec, password, hidden))
            run(["ip", "link", "set", iface, "up"], 10)
            rc, _ = run(["wpa_supplicant", "-B", "-i", iface, "-c", conf,
                         "-P", pidfile, "-D", "nl80211,wext"], 20, daemon=True)
            if rc:
                return "wpa_supplicant could not be started"
            for _ in range(30):
                if read("/sys/class/net/%s/operstate" % iface) == "up":
                    break
                time.sleep(1)
            else:
                pid = read_int(pidfile)
                if pid:
                    os.kill(pid, signal.SIGTERM)
                return "no connection - wrong password or weak signal?"
        finally:
            os.unlink(conf)
    return None if request_dhcp(iface) else "connected, but got no IP address"


def wifi_wizard():
    ifaces = wifi_interfaces()
    if not ifaces:
        if not wifi_diagnose():
            return
        ifaces = wifi_interfaces()
        if not ifaces:
            return
        ui.line(" %s Wi-Fi adapter is up." % ui.badge(OK))
    if rfkill_unblock():
        ui.line(ui.c(" Wi-Fi is blocked by a hardware switch or Fn key.",
                     "yellow"))
        return
    backend = wifi_backend()
    if not backend:
        ui.line(ui.c(" Needs NetworkManager, iwd or wpa_supplicant.",
                     "yellow"))
        return
    iface = ifaces[0]
    while True:
        ui.status(" Scanning for networks on %s ..." % iface)
        nets = wifi_scan(backend, iface)[:20]
        ui.line(" Networks found: %d" % len(nets))
        for i, n in enumerate(nets, 1):
            ui.line("  %2d) %s %3d%%  %-7s %s" % (
                i, ui.bar(n["signal"] / 100.0, 10), n["signal"], n["sec"],
                ui.c(n["ssid"], "bold")))
        a = ui.ask("Number, [h]idden network, [r]escan or [b]ack:", "b").lower()
        if a == "r":
            continue
        if a == "h":
            ssid = ui.ask("Network name (SSID):")
            if not ssid:
                continue
            sec = {"o": "Open", "2": "WPA", "3": "WPA3"}[ui.choose(
                "Security: WPA[2], WPA[3] only or [o]pen? [2]",
                ("2", "3", "o"), "2")]
            hidden = True
        elif a.isdigit() and 1 <= int(a) <= len(nets):
            net = nets[int(a) - 1]
            ssid, sec, hidden = net["ssid"], net["sec"], False
        else:
            return
        if sec in ("802.1X", "WEP"):
            ui.line(ui.c(" %s networks are not supported." % sec, "yellow"))
            continue
        password = ""
        if sec != "Open":
            password = getpass.getpass("   Password (hidden): ")
            if sec == "WPA" and not 8 <= len(password.encode("utf-8")) <= 63:
                ui.line(ui.c(" WPA passwords have 8 to 63 characters.",
                             "yellow"))
                continue
        ui.status(" Connecting ...")
        error = wifi_connect(backend, iface, ssid, sec, password, hidden)
        if error:
            ui.line(" %s %s" % (ui.badge(WARN), error))
            continue
        ui.line(" %s Connected, IP address %s" % (
            ui.badge(OK), ipv4_address(iface) or "unknown"))
        return


def ethernet_setup():
    """Bring up the first wired port with a cable and get an address."""
    wifi = wifi_interfaces()
    ports = [base(p) for p in find("/sys/class/net/*")
             if exists(p + "/device") and read(p + "/type") == "1" and
             base(p) not in wifi]
    if not ports:
        ui.line(ui.c(" No Ethernet port found.", "yellow"))
        return
    ui.status(" Looking for a network cable ...")
    for port in ports:
        run(["ip", "link", "set", port, "up"], 10)
    iface = None
    for _ in range(8):  # link negotiation takes a few seconds
        iface = next((p for p in ports if
                      read("/sys/class/net/%s/carrier" % p) == "1"), None)
        if iface:
            break
        time.sleep(1)
    if not iface:
        ui.line(ui.c(" No cable detected on: " + ", ".join(ports), "yellow"))
        return
    ui.status(" Requesting an IP address on %s (DHCP) ..." % iface)
    if not ipv4_address(iface) and wifi_backend() == "nmcli":
        run(["nmcli", "-w", "30", "device", "connect", iface], 40)
    if request_dhcp(iface):
        ui.line(" %s %s connected, IP address %s" % (
            ui.badge(OK), iface, ipv4_address(iface)))
    else:
        ui.line(" %s %s got no IP address (DHCP)." % (ui.badge(WARN), iface))


def network_setup(missing):
    """Connect to a network and offer to install the missing tools."""
    ui.section("Network setup")
    ui.line(" Needed for the warranty check, and to install missing tools.")
    while True:
        ui.status(" Checking internet connection ...")
        connected = online()
        ui.line()
        ui.line(" Internet: " + (ui.c("connected", "green") if connected
                                 else ui.c("not connected", "yellow")))
        ui.line("  %s Wi-Fi" % ui.c("[w]", "cyan"))
        ui.line("  %s Ethernet (DHCP)" % ui.c("[e]", "cyan"))
        ui.line("  %s Done" % ui.c("[d]", "cyan"))
        a = ui.choose("Your choice [d]:", ("w", "e", "d"), "d")
        if a == "d":
            break
        try:
            if a == "w":
                wifi_wizard()
            else:
                ethernet_setup()
        except KeyboardInterrupt:
            ui.line(ui.c(" Cancelled.", "yellow"))
    if missing and connected and ui.yes(
            "Install the %d missing tools now?" % len(missing), default=True):
        try:
            install_tools(missing)
        except KeyboardInterrupt:
            ui.line(ui.c(" Cancelled.", "yellow"))
        tool_check()


# ---------------------------------------------------------------------------
# Hardware inventory
# ---------------------------------------------------------------------------

CHASSIS = {3: "Desktop", 4: "Low-profile desktop", 5: "Pizza box",
           6: "Mini tower", 7: "Tower", 8: "Portable", 9: "Laptop",
           10: "Notebook", 11: "Handheld", 13: "All-in-one",
           14: "Sub-notebook", 15: "Space-saving", 16: "Lunch box",
           17: "Server", 23: "Rack server", 30: "Tablet", 31: "Convertible",
           32: "Detachable", 35: "Mini PC", 36: "Stick PC"}
SECURE_BOOT = "/sys/firmware/efi/efivars/SecureBoot-" \
              "8be4df61-93ca-11d2-aa0d-00e098032b8c"


def dmi(name):
    return clean(read("/sys/class/dmi/id/" + name))


def collect_system(ctx):
    s = "System"
    ctx.system_vendor = dmi("sys_vendor") or ""
    ctx.system_model = dmi("product_name") or ""
    ctx.system_serial = dmi("product_serial") or ""
    ctx.spec(s, "Manufacturer", dmi("sys_vendor"))
    ctx.spec(s, "Model", dmi("product_name"))
    ctx.spec(s, "Version", dmi("product_version"))
    ctx.spec(s, "SKU", dmi("product_sku"))
    ctx.spec(s, "Serial number", dmi("product_serial"), secret=True)
    ctx.spec(s, "UUID", dmi("product_uuid"), secret=True)
    ctx.spec(s, "Chassis", CHASSIS.get(
        read_int("/sys/class/dmi/id/chassis_type", 0)))

    s = "Mainboard / Firmware"
    ctx.spec(s, "Board", " ".join(filter(None, (
        dmi("board_vendor"), dmi("board_name"), dmi("board_version")))))
    ctx.spec(s, "Board serial", dmi("board_serial"), secret=True)
    ctx.spec(s, "BIOS", " ".join(filter(None, (
        dmi("bios_vendor"), dmi("bios_version")))))
    ctx.spec(s, "BIOS date", dmi("bios_date"))
    uefi = exists("/sys/firmware/efi")
    ctx.spec(s, "Boot mode", "UEFI" if uefi else "Legacy BIOS")
    sb = read_bytes(SECURE_BOOT)
    ctx.spec(s, "Secure Boot", ("Enabled" if sb[4] else "Disabled")
             if len(sb) >= 5 else None)
    tpm = read("/sys/class/tpm/tpm0/tpm_version_major")
    ctx.spec(s, "TPM", ("Version %s" % tpm if tpm else "Present")
             if exists("/sys/class/tpm/tpm0") else
             "Not found (missing or disabled in BIOS)")
    msdm = read_bytes("/sys/firmware/acpi/tables/MSDM")
    if exists("/sys/firmware/acpi/tables/MSDM"):
        key = re.search(rb"[A-Z0-9]{5}(-[A-Z0-9]{5}){4}", msdm)
        ctx.spec(s, "Windows key in BIOS", "Present" +
                 (" (ends in %s)" % key.group()[-5:].decode() if key else ""))
    else:
        ctx.spec(s, "Windows key in BIOS", "Not present")

    if not dmi("product_serial"):
        ctx.add("System", "Serial number", INFO,
                "No valid serial in the firmware (common for self-built PCs, "
                "or the mainboard was replaced)")
    if exists("/sys/firmware/acpi/tables/WPBT"):
        ctx.add("System", "Firmware agent", INFO,
                "BIOS installs vendor software into Windows (WPBT) - can be "
                "an anti-theft agent, check the BIOS settings")
    rtc = read("/sys/class/rtc/rtc0/date")
    if rtc and rtc[:4].isdigit():
        if int(rtc[:4]) < BUILD_YEAR:
            ctx.add("System", "Hardware clock", WARN, "Clock shows %s - the "
                    "CMOS battery is probably empty" % rtc)
        else:
            ctx.add("System", "Hardware clock", OK, rtc)


def parse_cpuinfo(text):
    cpus = []
    for block in re.split(r"\n\s*\n", text or ""):
        d = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                d[k.strip()] = v.strip()
        if "processor" in d:
            cpus.append(d)
    return cpus


def collect_cpu(ctx):
    s = "CPU"
    cpus = parse_cpuinfo(read("/proc/cpuinfo", ""))
    first = cpus[0] if cpus else {}
    ctx.spec(s, "Model", first.get("model name") or platform.processor())
    if "cpu family" in first:
        ctx.spec(s, "CPU ID", "%s family %s, model %s, stepping %s" % (
            first.get("vendor_id", "?"), first["cpu family"],
            first.get("model", "?"), first.get("stepping", "?")))
    ctx.spec(s, "Microcode", first.get("microcode"))
    cores = set((c.get("physical id", "0"), c["core id"])
                for c in cpus if "core id" in c)
    ctx.spec(s, "Cores / threads", "%s / %d" % (
        len(cores) or "?", len(cpus) or os.cpu_count() or 0))
    freqs = [read_int(p) for p in
             find("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq")]
    freqs = [f for f in freqs if f]
    ctx.spec(s, "Max. clock", "%.2f GHz" % (max(freqs) / 1e6)
             if freqs else None)
    caches = []
    for p in find("/sys/devices/system/cpu/cpu0/cache/index*"):
        kind = {"Data": "d", "Instruction": "i"}.get(read(p + "/type"), "")
        caches.append("L%s%s %s" % (read(p + "/level"), kind,
                                    read(p + "/size")))
    ctx.spec(s, "Cache (as seen by core 0)", ", ".join(caches))
    flags = set((first.get("flags") or first.get("Features") or "").split())
    known = [("sse4_2", "SSE4.2"), ("avx", "AVX"), ("avx2", "AVX2"),
             ("avx512f", "AVX-512"), ("aes", "AES"), ("sha_ni", "SHA")]
    ctx.spec(s, "Instruction sets",
             ", ".join(n for f, n in known if f in flags))
    ctx.spec(s, "Virtualization", "VT-x" if "vmx" in flags else
             "AMD-V" if "svm" in flags else "Not available or disabled")
    vulnerable = [base(p) for p in
                  find("/sys/devices/system/cpu/vulnerabilities/*")
                  if (read(p) or "").startswith("Vulnerable")]
    ctx.spec(s, "Unmitigated vulnerabilities",
             ", ".join(vulnerable) or "No known ones reported by the kernel")
    if "hypervisor" in flags:
        ctx.add("System", "Virtual machine", INFO,
                "Running inside a VM: hardware data is not from a real PC")


def parse_dmidecode(text):
    blocks = []
    for chunk in re.split(r"\n\s*\n", text):
        lines = chunk.strip("\n").splitlines()
        if len(lines) < 2 or not lines[0].startswith("Handle "):
            continue
        d = {"_title": lines[1].strip()}
        for line in lines[2:]:
            m = re.match(r"\t([^\t:][^:]*):\s*(.*)$", line)
            if m:
                d[m.group(1).strip()] = m.group(2).strip()
        blocks.append(d)
    return blocks


def meminfo():
    info = {}
    for line in (read("/proc/meminfo") or "").splitlines():
        m = re.match(r"(\w+):\s+(\d+) kB", line)
        if m:
            info[m.group(1)] = int(m.group(2)) * 1024
    return info


def collect_ram(ctx):
    s = "RAM"
    ctx.spec(s, "Usable by the system",
             human(meminfo().get("MemTotal"), binary=True))
    if have("dmidecode"):
        _, out = run(["dmidecode", "-t", "16", "-t", "17"])
        blocks = parse_dmidecode(out)
        arrays = [b for b in blocks if b["_title"] == "Physical Memory Array"]
        slots = [b for b in blocks if b["_title"] == "Memory Device"]
        used = [b for b in slots if re.match(r"\d", b.get("Size", ""))]
        if slots:
            ctx.spec(s, "Slots used", "%d of %d (soldered RAM counts as slots)"
                     % (len(used), len(slots)))
        if arrays:
            ctx.spec(s, "Max. capacity (per BIOS)",
                     arrays[0].get("Maximum Capacity"))
            ctx.spec(s, "ECC", arrays[0].get("Error Correction Type"))
        for i, b in enumerate(used, 1):
            speed = b.get("Configured Memory Speed") or \
                b.get("Configured Clock Speed")
            rated = clean(b.get("Speed"))
            parts = [b["Size"], b.get("Type"), b.get("Form Factor"),
                     clean(speed),
                     "rated %s" % rated if rated and rated != speed else None,
                     clean(b.get("Manufacturer")), clean(b.get("Part Number"))]
            ctx.spec(s, "Module %d (%s)" % (i, b.get("Locator", "?")),
                     ", ".join(p for p in parts if p))
            ctx.spec(s, "Module %d serial" % i, b.get("Serial Number"),
                     secret=True)
        if len(used) == 1 and len(slots) > 1:
            ctx.add("RAM", "Memory channels", INFO,
                    "Only one module installed: probably single-channel, "
                    "but there is room to upgrade")
    check_edac(ctx)


def edac_counts():
    return tuple(sum(read_int(p, 0) for p in
                     find("/sys/devices/system/edac/mc/mc*/%s_count" % k))
                 for k in ("ce", "ue"))


def check_edac(ctx):
    if not find("/sys/devices/system/edac/mc/mc*/ce_count"):
        return
    ce, ue = edac_counts()
    if ue or ce:
        ctx.add("RAM", "ECC errors", CRIT if ue else WARN,
                "%d corrected, %d uncorrected" % (ce, ue))


def mounts():
    result = []
    for line in (read("/proc/self/mounts") or "").splitlines():
        f = [re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1), 8)), x)
             for x in line.split(" ")]
        if len(f) >= 4:
            result.append((f[0], f[1], f[2], f[3]))
    return result


def mount_for(path):
    """(source, mountpoint, fstype) of the filesystem holding path."""
    path = os.path.realpath(path)
    best = ("", "", "")
    for src, mp, fs, _ in mounts():
        if (path == mp or path.startswith(mp.rstrip("/") + "/")) and \
                len(mp) >= len(best[1]):
            best = (src, mp, fs)
    return best


def parent_disks(dev, depth=0):
    """Physical disks behind a block device (partition, dm, loop)."""
    if depth > 6 or not dev.startswith("/dev/"):
        return set()
    name = base(os.path.realpath(dev))
    sysfs = "/sys/class/block/" + name
    slaves = find(sysfs + "/slaves/*")
    if slaves:
        return set().union(*(parent_disks("/dev/" + base(p), depth + 1)
                             for p in slaves))
    backing = read(sysfs + "/loop/backing_file")
    if backing:
        return parent_disks(mount_for(backing)[0], depth + 1)
    if exists(sysfs + "/partition"):
        return {base(os.path.dirname(os.path.realpath(ROOT + sysfs)))}
    return {name}


LIVE_MOUNTS = ("/run/live/medium", "/lib/live/mount/medium", "/cdrom",
               "/run/live/persistence", "/run/live/findiso", "/isodevice",
               "/run/initramfs/live", "/run/initramfs/isoscan",
               "/run/archiso/bootmnt", "/run/archiso/copytoram",
               "/run/miso/bootmnt", "/live/image", "/")


def boot_disks():
    disks = set()
    for src, mp, _, _ in mounts():
        if mp in LIVE_MOUNTS or mp.startswith("/run/live/persistence/"):
            disks |= parent_disks(src)
    return disks


def is_live_system():
    root = [m for m in mounts() if m[1] == "/"]
    return bool(root) and root[-1][2] in ("overlay", "aufs", "tmpfs",
                                          "ramfs", "rootfs", "squashfs")


def truthy(v):
    return v in (True, 1, "1")


def list_disks():
    data = run_json(["lsblk", "-J", "-b", "-o", "NAME,KNAME,TYPE,SIZE,MODEL,"
                     "SERIAL,REV,ROTA,TRAN,FSTYPE,LABEL,MOUNTPOINT"])
    boot = boot_disks()
    disks = []
    for d in data.get("blockdevices", []):
        name = d.get("kname") or d.get("name") or ""
        size = int(d.get("size") or 0)
        if d.get("type") != "disk" or not size or re.match(
                r"(loop|zram|ram|sr|fd|nbd|md|dm-)|mmcblk\d+(boot|rpmb)", name):
            continue
        tran = (d.get("tran") or "").lower()
        sdcard = read("/sys/block/%s/device/type" % name) == "SD"
        parts = []

        def walk(node):
            for c in node.get("children") or []:
                parts.append({"name": c.get("kname") or c.get("name"),
                              "size": int(c.get("size") or 0),
                              "fs": c.get("fstype"), "label": c.get("label"),
                              "mount": c.get("mountpoint"),
                              "type": c.get("type")})
                walk(c)
        walk(d)
        disks.append({
            "name": name, "dev": "/dev/" + name, "size": size,
            "model": clean(d.get("model")), "serial": clean(d.get("serial")),
            "rev": clean(d.get("rev")), "hdd": truthy(d.get("rota")),
            "tran": tran or ("mmc" if name.startswith("mmc") else ""),
            "fs": d.get("fstype"), "parts": parts, "boot": name in boot,
            "external": tran in ("usb", "ieee1394") or sdcard, "smart": {}})
    return disks


def disk_title(d):
    return "%s %s" % (d["name"], d["model"] or "unknown model")


def internal(ctx):
    return [d for d in ctx.disks if not d["external"]]


def smart_facts(j):
    """Normalise smartctl JSON (ATA and NVMe) into one flat dict."""
    nv = j.get("nvme_smart_health_information_log") or {}
    attrs = {}
    for a in dig(j, "ata_smart_attributes", "table", default=[]) or []:
        attrs[a.get("id")] = a

    def raw(i):
        return dig(attrs, i, "raw", "value")

    f = {
        "passed": dig(j, "smart_status", "passed"),
        "hours": dig(j, "power_on_time", "hours",
                     default=nv.get("power_on_hours")),
        "cycles": j.get("power_cycle_count", nv.get("power_cycles")),
        "temp": dig(j, "temperature", "current"),
        "rpm": j.get("rotation_rate"),
        "firmware": j.get("firmware_version"),
        "serial": j.get("serial_number"),
        "reallocated": raw(5), "pending": raw(197), "offline": raw(198),
        "uncorrectable": raw(187), "crc": raw(199),
        "failing": [a.get("name") for a in attrs.values()
                    if a.get("when_failed") == "now"],
        "critical_warning": nv.get("critical_warning"),
        "media_errors": nv.get("media_errors"),
        "unsafe_shutdowns": nv.get("unsafe_shutdowns"),
        "spare": nv.get("available_spare"),
        "spare_min": nv.get("available_spare_threshold"),
        "used": nv.get("percentage_used"),
        "written": None,
    }
    if f["used"] is None:
        f["used"] = dig(j, "endurance_used", "current_percent")
    if f["used"] is None:
        for a in attrs.values():
            if re.search(r"SSD_Life_Left|Wearout|Wear_Leveling|"
                         r"Percent_Lifetime_Remain|Remaining_Life",
                         a.get("name") or "", re.I):
                value = a.get("value")
                if value is not None and 0 < value <= 100:
                    f["used"] = 100 - value
                    break
    if nv.get("data_units_written") is not None:
        f["written"] = nv["data_units_written"] * 512000
    else:
        name = dig(attrs, 241, "name", default="") or ""
        unit = 32 * MIB if "32MiB" in name else GIB if "GiB" in name else \
            512 if "LBA" in name else None
        if unit and raw(241):
            f["written"] = raw(241) * unit
    return f


def nvme_cli_facts(log):
    """Same dict, built from 'nvme smart-log -o json'."""
    f = smart_facts({"nvme_smart_health_information_log": {
        "critical_warning": log.get("critical_warning")
        if not isinstance(log.get("critical_warning"), dict)
        else log["critical_warning"].get("value"),
        "available_spare": log.get("avail_spare"),
        "available_spare_threshold": log.get("spare_thresh"),
        "percentage_used": log.get("percent_used", log.get("percentage_used")),
        "data_units_written": int(log.get("data_units_written", 0)),
        "media_errors": int(log.get("media_errors", 0)),
        "unsafe_shutdowns": int(log.get("unsafe_shutdowns", 0)),
        "power_on_hours": int(log.get("power_on_hours", 0)),
        "power_cycles": int(log.get("power_cycles", 0))}})
    if f["critical_warning"] is not None:
        f["passed"] = f["critical_warning"] == 0
    kelvin = log.get("temperature")
    if isinstance(kelvin, int) and kelvin > 200:
        f["temp"] = kelvin - 273
    return f


def judge_smart(f, hdd):
    """Return (level, reasons) for a drive."""
    problems = []

    def hit(level, text):
        problems.append((level, text))

    if f["passed"] is False:
        hit(CRIT, "Drive reports its own failure (SMART status FAILED)")
    if f["failing"]:
        hit(CRIT, "Below threshold: " + ", ".join(f["failing"]))
    if f["critical_warning"]:
        hit(CRIT, "NVMe critical warning 0x%02x" % f["critical_warning"])
    if f["pending"]:
        hit(CRIT, "%d unreadable sectors pending" % f["pending"])
    if f["offline"]:
        hit(CRIT, "%d uncorrectable sectors" % f["offline"])
    if f["media_errors"]:
        hit(CRIT, "%d media errors" % f["media_errors"])
    if f["reallocated"]:
        hit(CRIT if f["reallocated"] > 50 else WARN,
            "%d reallocated sectors" % f["reallocated"])
    if f["uncorrectable"]:
        hit(WARN, "%d uncorrectable errors reported" % f["uncorrectable"])
    if f["spare"] is not None and f["spare_min"] is not None and \
            f["spare"] < f["spare_min"]:
        hit(CRIT, "Spare blocks used up (%d%% left)" % f["spare"])
    if f["used"] is not None:
        if f["used"] >= 100:
            hit(CRIT, "Rated SSD lifetime used up (%d%%)" % f["used"])
        elif f["used"] >= 80:
            hit(WARN, "SSD lifetime %d%% used" % f["used"])
        elif f["used"] >= 50:
            hit(INFO, "SSD lifetime %d%% used" % f["used"])
    if f["crc"]:
        hit(INFO, "%d transfer errors (usually cable or contacts)" % f["crc"])
    if hdd and f["hours"]:
        if f["hours"] > 50000:
            hit(WARN, "Very high runtime for a hard disk")
        elif f["hours"] > 30000:
            hit(INFO, "High runtime for a hard disk")
    if f["temp"] is not None and f["temp"] >= (60 if hdd else 75):
        hit(WARN, "Drive is hot: %d C" % f["temp"])
    order = (OK, INFO, WARN, CRIT)
    level = max([p[0] for p in problems] or [OK], key=order.index)
    return level, [p[1] for p in problems]


def disk_locked(text):
    """Parse 'hdparm -I': (password enabled, locked)."""
    section = text.split("Security:", 1)
    if len(section) < 2:
        return False, False
    state = {}
    for line in section[1].splitlines():
        m = re.match(r"\s+(not\s+)?(enabled|locked)\s*$", line)
        if m:
            state.setdefault(m.group(2), not m.group(1))
    return state.get("enabled", False), state.get("locked", False)


def collect_storage(ctx):
    s = "Storage"
    if not have("lsblk"):
        ctx.add("Storage", "Drives", SKIP, "lsblk is missing")
        return
    ctx.disks = list_disks()
    for d in ctx.disks:
        if not d["external"]:
            if have("smartctl"):
                d["smart_json"] = run_json(["smartctl", "-a", "-j", d["dev"]])
                if "smart_status" in d["smart_json"] or \
                        "nvme_smart_health_information_log" in d["smart_json"]:
                    d["smart"] = smart_facts(d["smart_json"])
            if not d["smart"] and d["tran"] == "nvme" and have("nvme"):
                log = run_json(["nvme", "smart-log", "-o", "json", d["dev"]])
                if log:
                    d["smart"] = nvme_cli_facts(log)
        f = d["smart"]
        n = d["name"]
        kind = "HDD" if d["hdd"] else "eMMC/SD" if d["tran"] == "mmc" else "SSD"
        role = " - boot stick" if d["boot"] and d["external"] else \
            " - external, not assessed" if d["external"] else ""
        rpm = " %d rpm" % f["rpm"] if f.get("rpm") else ""
        ctx.spec(s, n, "%s, %s%s (%s)%s" % (
            d["model"] or "unknown model", human(d["size"]),
            " " + kind + rpm, d["tran"] or "unknown bus", role))
        serial = clean(f.get("serial")) or d["serial"]
        ctx.spec(s, n + " serial", serial, secret=True)
        if d["external"]:
            continue
        ctx.spec(s, n + " firmware", clean(f.get("firmware")) or d["rev"])
        if f:
            if f["hours"] is not None:
                ctx.spec(s, n + " runtime", "%d h (%.1f years), %s power "
                         "cycles" % (f["hours"], f["hours"] / 8766.0,
                                     f["cycles"] if f["cycles"] is not None
                                     else "?"))
            if f["written"]:
                ctx.spec(s, n + " data written", human(f["written"]))
            if f["used"] is not None:
                ctx.spec(s, n + " lifetime used", "%d%%" % f["used"])
        for p in d["parts"]:
            ctx.spec(s, n + " / " + (p["name"] or "?"), ", ".join(filter(None, (
                human(p["size"]), p["fs"] or "no known filesystem",
                p["label"]))))
        systems = set((p["fs"] or "").lower() for p in d["parts"])
        if "bitlocker" in systems or "crypto_luks" in systems:
            ctx.add("Storage", n + " encryption", INFO,
                    "Encrypted partition present - have the seller wipe or "
                    "unlock the device")
    if not internal(ctx):
        ctx.add("Storage", "Drives", WARN, "No internal drive found (removed, "
                "defective, or hidden by RAID/VMD mode in the BIOS)")
    for d in internal(ctx):
        assess_disk(ctx, d)


def assess_disk(ctx, d):
    title = disk_title(d)
    f = d["smart"]
    life = [read_int("/sys/block/%s/device/%s" % (d["name"], "pre_eol_info"))]
    raw = (read("/sys/block/%s/device/life_time" % d["name"]) or "").split()
    if f:
        level, reasons = judge_smart(f, d["hdd"])
        text = "no problems reported" if level == OK else reasons[0]
        if f["hours"] is not None:
            text += " (%d h)" % f["hours"]
        ctx.add("Storage", title + " health", level, text, reasons[1:])
    elif raw:
        worst = max(int(x, 16) for x in raw)
        used = min(100, worst * 10)
        level = CRIT if worst >= 11 or (life[0] or 0) >= 3 else \
            WARN if worst >= 8 or life[0] == 2 else OK
        ctx.add("Storage", title + " health", level,
                "eMMC lifetime up to %d%% used" % used)
    else:
        ctx.add("Storage", title + " health", SKIP, "No SMART data available"
                if have("smartctl") else "smartctl is missing")
    if have("hdparm") and d["name"].startswith("sd"):
        enabled, locked = disk_locked(run(["hdparm", "-I", d["dev"]])[1])
        if locked or enabled:
            ctx.add("Storage", title + " password", CRIT if locked else WARN,
                    "Drive is locked with a password" if locked
                    else "A drive password is set")
    if d["hdd"] and f and f["hours"] is not None and \
            re.match(r"(seagate|st\d)", d["model"] or "", re.I):
        _, out = run(["smartctl", "-l", "farm", d["dev"]], 60)
        m = re.search(r"Power on Hours:\s+(\d+)", out, re.I)
        if m and int(m.group(1)) > f["hours"] * 1.1 + 100:
            ctx.add("Storage", title + " runtime", CRIT,
                    "SMART hours were probably reset: internal log says %s h, "
                    "SMART says %d h" % (m.group(1), f["hours"]))


def parse_lspci(out):
    devices = []
    for block in re.split(r"\n\s*\n", out):
        d = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                d.setdefault(k.strip(), v.strip())
        if "Slot" in d:
            m = re.search(r"\[([0-9a-f]{4})\]$", d.get("Class", ""))
            devices.append({
                "slot": d["Slot"], "class": m.group(1) if m else "",
                "name": "%s %s" % (d.get("Vendor", ""), d.get("Device", "")),
                "driver": d.get("Driver")})
    return devices


def collect_gpu(ctx):
    s = "Graphics"
    if have("lspci"):
        ctx.pci = parse_lspci(run(["lspci", "-Dvmmnnk"])[1])
    gpus = [p for p in ctx.pci if p["class"].startswith("03")]
    if not gpus:
        ctx.spec(s, "GPU", None)
        return
    for i, g in enumerate(gpus, 1):
        p = "/sys/bus/pci/devices/" + g["slot"]
        ctx.spec(s, "GPU %d" % i, g["name"])
        ctx.spec(s, "GPU %d driver" % i, g["driver"] or "none loaded")
        vram = read_int(p + "/mem_info_vram_total")
        if vram:
            ctx.spec(s, "GPU %d VRAM" % i, human(vram, binary=True))
        width = read(p + "/max_link_width")
        if width and width not in ("0", "255"):
            ctx.spec(s, "GPU %d PCIe" % i, "x%s of x%s, up to %s" % (
                read(p + "/current_link_width"), width,
                read(p + "/max_link_speed")))


PANEL_VENDORS = {
    "AUO": "AU Optronics", "BOE": "BOE", "LGD": "LG Display", "SHP": "Sharp",
    "CMN": "Innolux", "CMO": "Chi Mei", "SDC": "Samsung Display",
    "SEC": "Samsung", "IVO": "InfoVision", "SAM": "Samsung", "DEL": "Dell",
    "LEN": "Lenovo", "HWP": "HP", "HPN": "HP", "GSM": "LG", "ACR": "Acer",
    "AUS": "Asus", "BNQ": "BenQ", "PHL": "Philips", "APP": "Apple",
    "CSO": "CSOT", "AOC": "AOC", "EIZ": "Eizo", "IVM": "iiyama",
    "MSI": "MSI", "FUS": "Fujitsu"}


def parse_edid(b):
    if len(b) < 128 or b[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return None
    code = b[8] << 8 | b[9]
    vendor = "".join(chr(64 + (code >> s & 31)) for s in (10, 5, 0))
    d = {"vendor": PANEL_VENDORS.get(vendor, vendor),
         "product": "%s%04X" % (vendor, b[10] | b[11] << 8),
         "year": b[17] + 1990 if b[17] else None,
         "week": b[16] if 1 <= b[16] <= 53 else None,
         "model_year": b[16] == 255,
         "serial": struct.unpack_from("<I", b, 12)[0] or None,
         "name": None, "text": [], "mode": None, "inches": None}
    mm = (b[21] * 10, b[22] * 10)
    for off in (54, 72, 90, 108):
        t = b[off:off + 18]
        clock = t[0] | t[1] << 8
        if clock:
            if d["mode"]:
                continue
            ha, hb = t[2] | (t[4] & 0xf0) << 4, t[3] | (t[4] & 15) << 8
            va, vb = t[5] | (t[7] & 0xf0) << 4, t[6] | (t[7] & 15) << 8
            total = (ha + hb) * (va + vb)
            d["mode"] = (ha, va, clock * 10000.0 / total if total else 0)
            size = (t[12] | (t[14] & 0xf0) << 4, t[13] | (t[14] & 15) << 8)
            if all(size):
                mm = size
        else:
            text = t[5:18].decode("cp437").split("\n")[0].strip()
            if t[3] == 0xfc:
                d["name"] = text
            elif t[3] == 0xff:
                d["serial"] = text or d["serial"]
            elif t[3] == 0xfe and text.isprintable():
                d["text"].append(text)
    if all(mm):
        d["inches"] = math.hypot(*mm) / 25.4
    return d


def collect_display(ctx):
    s = "Display"
    for p in find("/sys/class/drm/card*-*"):
        if read(p + "/status") != "connected":
            continue
        port = base(p).split("-", 1)[1]
        built_in = port.startswith(("eDP", "LVDS", "DSI"))
        e = parse_edid(read_bytes(p + "/edid"))
        ctx.spec(s, port, "Built-in panel" if built_in else "External monitor")
        if not e:
            ctx.spec(s, port + " details", None)
            continue
        e["built_in"] = built_in
        ctx.displays.append(e)
        ctx.spec(s, port + " panel", " ".join(filter(None, [
            e["vendor"], e["name"] or " ".join(e["text"]),
            "(%s)" % e["product"]])))
        if e["mode"]:
            ctx.spec(s, port + " resolution", "%d x %d @ %.0f Hz" % e["mode"])
        if e["inches"]:
            ctx.spec(s, port + " size", '%.1f"' % e["inches"])
        if e["year"]:
            ctx.spec(s, port + " made", "%s%d" % (
                "model year " if e["model_year"] else
                "week %d/" % e["week"] if e["week"] else "", e["year"]))
        if e["serial"]:
            ctx.spec(s, port + " serial", e["serial"], secret=True)
    if s not in ctx.specs:
        ctx.spec(s, "Display", "No display data (basic graphics driver?)")


def read_battery(p):
    b = {"path": p, "name": base(p)}
    for unit in ("energy", "charge"):
        full = read_int(p + "/%s_full" % unit)
        if full:
            b.update(unit="Wh" if unit == "energy" else "Ah", full=full / 1e6,
                     design=(read_int(p + "/%s_full_design" % unit) or 0) / 1e6,
                     now=(read_int(p + "/%s_now" % unit) or 0) / 1e6)
            break
    b["health"] = 100.0 * b["full"] / b["design"] if b.get("design") else None
    b["cycles"] = read_int(p + "/cycle_count") or None
    b["status"] = read(p + "/status")
    b["percent"] = read_int(p + "/capacity")
    b["volt"] = read_int(p + "/voltage_now")
    return b


def battery_paths():
    return [p for p in find("/sys/class/power_supply/*")
            if read(p + "/type") == "Battery" and
            read(p + "/scope") != "Device" and read(p + "/present") != "0"]


def is_laptop():
    return read_int("/sys/class/dmi/id/chassis_type", 0) in (8, 9, 10, 14, 30,
                                                             31, 32)


def judge_battery(health):
    return OK if health >= 80 else INFO if health >= 70 else \
        WARN if health >= 40 else CRIT


def collect_battery(ctx):
    s = "Battery"
    ctx.batteries = [read_battery(p) for p in battery_paths()]
    for b in ctx.batteries:
        p, n = b["path"], b["name"]
        ctx.spec(s, n, " ".join(filter(None, (
            clean(read(p + "/manufacturer")), clean(read(p + "/model_name")),
            clean(read(p + "/technology"))))))
        ctx.spec(s, n + " serial", read(p + "/serial_number"), secret=True)
        if "full" in b:
            ctx.spec(s, n + " capacity", "%.1f of %.1f %s (as designed)" % (
                b["full"], b["design"], b["unit"]))
        ctx.spec(s, n + " cycles", b["cycles"])
        ctx.spec(s, n + " charge", "%s%%, %s, %s" % (
            b["percent"], b["status"],
            "%.1f V" % (b["volt"] / 1e6) if b["volt"] else "voltage unknown"))
        if b["health"]:
            ctx.add("Battery", n + " health", judge_battery(b["health"]),
                    "%.0f%% of original capacity%s" % (
                        b["health"], ", %d cycles" % b["cycles"]
                        if b["cycles"] else ""))
        else:
            ctx.add("Battery", n + " health", SKIP, "Capacity not reported")
    if not ctx.batteries:
        ctx.spec(s, "Battery", "None found")
        if is_laptop():
            ctx.add("Battery", "Battery", WARN,
                    "Notebook without a detected battery")


WIFI_GENERATIONS = (("EHT", "Wi-Fi 7 (802.11be)"), ("HE", "Wi-Fi 6 (802.11ax)"),
                    ("VHT", "Wi-Fi 5 (802.11ac)"), ("HT", "Wi-Fi 4 (802.11n)"))


def wifi_standard(text):
    for key, name in WIFI_GENERATIONS:
        if re.search(r"(?<![A-Z])%s(20|40| Iftypes| Capab| MAC| PHY)" % key,
                     text):
            if key == "HE" and re.search(r"\* (59[5-9]\d|6\d{3})(\.\d)? MHz",
                                         text):
                return "Wi-Fi 6E (802.11ax)"
            return name
    return None


def device_name(ctx, sysfs):
    """Readable name of the PCI or USB device behind a sysfs class entry."""
    real = os.path.realpath(ROOT + sysfs + "/device").replace("\\", "/")
    for p in ctx.pci:
        if base(real) == p["slot"]:
            return p["name"]
    parent = os.path.dirname(real)[len(ROOT):]
    return " ".join(filter(None, (read(parent + "/manufacturer"),
                                  read(parent + "/product")))) or None


def collect_network(ctx):
    s = "Network"
    phy = run(["iw", "phy"])[1] if have("iw") else ""
    for p in find("/sys/class/net/*"):
        if not exists(p + "/device"):
            continue
        n = base(p)
        wifi = n in wifi_interfaces()
        ctx.spec(s, n, "%s: %s" % ("Wi-Fi" if wifi else "Ethernet",
                                   device_name(ctx, p) or "unknown chip"))
        ctx.spec(s, n + " MAC", read(p + "/address"), secret=True)
        if wifi:
            ctx.spec(s, n + " standard", wifi_standard(phy))
        elif read(p + "/carrier") == "1":
            ctx.spec(s, n + " link", "%s Mbit/s" % read(p + "/speed"))
    bt = find("/sys/class/bluetooth/hci?")
    ctx.spec(s, "Bluetooth", ", ".join(
        "%s (%s)" % (base(p), device_name(ctx, p) or "unknown chip")
        for p in bt) or "Not found")
    if is_laptop() and not wifi_interfaces():
        ctx.add("Network", "Wi-Fi", WARN, "No Wi-Fi adapter found (disabled, "
                "defective, or its driver is missing in this live system)")


def usb_devices():
    devs = {}
    for p in find("/sys/bus/usb/devices/*"):
        if exists(p + "/idVendor") and not base(p).startswith("usb"):
            devs[base(p)] = {
                "id": "%s:%s" % (read(p + "/idVendor"), read(p + "/idProduct")),
                "name": " ".join(filter(None, (
                    read(p + "/manufacturer"), read(p + "/product")))),
                "speed": read(p + "/speed")}
    return devs


def input_devices():
    devs = []
    for block in re.split(r"\n\s*\n", read("/proc/bus/input/devices") or ""):
        name = re.search(r'N: Name="(.*)"', block)
        event = re.search(r"H: Handlers=.*?\b(event\d+)", block)
        ev = re.search(r"B: EV=([0-9a-f]+)", block)
        if name and event:
            devs.append({"name": name.group(1), "event": event.group(1),
                         "ev": int(ev.group(1), 16) if ev else 0,
                         "handlers": block.split("Handlers=")[1].split("\n")[0]})
    return devs


def collect_peripherals(ctx):
    s = "Peripherals"
    names = {}
    if have("lsusb"):
        for m in re.finditer(r"ID ([0-9a-f]{4}:[0-9a-f]{4}) (.+)",
                             run(["lsusb"])[1]):
            names[m.group(1)] = m.group(2)
    ctx.usb = [(d["id"], names.get(d["id"]) or d["name"] or "unknown")
               for d in usb_devices().values()]
    cards = re.findall(r"^\s*\d+ \[.*?\]: (.+)$",
                       read("/proc/asound/cards") or "", re.M)
    ctx.spec(s, "Audio", ", ".join(cards) or "Not found")
    cams = sorted(set(read(p + "/name") or "?" for p in
                      find("/sys/class/video4linux/video*")))
    ctx.spec(s, "Webcam", ", ".join(cams) or "Not found")
    inputs = input_devices()
    pads = sorted(set(d["name"] for d in inputs if re.search(
        r"touchpad|trackpad|trackpoint|glidepoint", d["name"], re.I)))
    ctx.spec(s, "Touchpad", ", ".join(pads) or "Not found")
    touch = sorted(set(d["name"] for d in inputs if re.search(
        r"touch ?screen|wacom|stylus", d["name"], re.I)))
    if touch:
        ctx.spec(s, "Touchscreen / pen", ", ".join(touch))
    everything = [n for _, n in ctx.usb] + [p["name"] for p in ctx.pci]
    for label, pattern in (
            ("Fingerprint reader", r"fingerprint|validity|goodix|prometheus"),
            ("Card reader", r"card ?reader|sd host|sdxc|rts5\d\d"),
            ("Thunderbolt / USB4", r"thunderbolt|usb4")):
        hits = [n for n in everything if re.search(pattern, n, re.I)]
        ctx.spec(s, label, ", ".join(sorted(set(hits))) or "Not detected")
    for p in ctx.pci:
        if p["class"] == "0c03":
            ctx.spec(s, "USB controller", p["name"])
    for ident, name in ctx.usb:
        ctx.spec(s, "USB device", "%s (%s)" % (name, ident))


def temperatures():
    temps = []
    for h in find("/sys/class/hwmon/hwmon*"):
        chip = read(h + "/name") or "?"
        for p in find(h + "/temp*_input"):
            v = read_int(p)
            if v is not None and -20000 < v < 150000:
                stem = p[:-len("_input")]
                temps.append({"chip": chip, "c": v / 1000.0,
                              "label": read(stem + "_label") or "",
                              "crit": (read_int(stem + "_crit") or 0) / 1000.0})
    return temps


def cpu_temp():
    """(temperature, critical limit) of the hottest CPU sensor, or None."""
    cpu = [t for t in temperatures()
           if t["chip"] in ("coretemp", "k10temp", "zenpower", "cpu_thermal")]
    if cpu:
        hot = max(cpu, key=lambda t: t["c"])
        return hot["c"], hot["crit"]
    zones = {read(p + "/type"): read_int(p + "/temp") for p in
             find("/sys/class/thermal/thermal_zone*")}
    for kind in ("x86_pkg_temp", "cpu-thermal", "acpitz"):
        if zones.get(kind):
            return zones[kind] / 1000.0, 0
    return None


def fan_speeds():
    return [read_int(p, 0) for p in
            find("/sys/class/hwmon/hwmon*/fan*_input")]


def collect_sensors(ctx):
    s = "Sensors (idle)"
    for t in temperatures():
        ctx.spec(s, ("%s %s" % (t["chip"], t["label"])).strip(),
                 "%.0f C" % t["c"])
    fans = fan_speeds()
    ctx.spec(s, "Fans", ", ".join("%d rpm" % f for f in fans))


LOG_RULES = [
    (CRIT, "Hardware errors (machine check)",
     r"\[Hardware Error\]|Machine check events logged|mce:.*\bBank\b"),
    (CRIT, "Drive read/write errors", r"I/O error, dev (\w+)|"
     r"critical medium error, dev (\w+)|Unrecovered read error"),
    (WARN, "SATA link problems", r"ata\d+(\.\d+)?: .*(failed command|exception "
     r"Emask|hard resetting link)"),
    (WARN, "NVMe timeouts or resets", r"nvme\d*.*(timeout, |controller is down|"
     r"resetting controller)"),
    (WARN, "Severe PCIe errors", r"AER:.*(Uncorrect|Fatal)|"
     r"PCIe Bus Error: severity=Uncorrect"),
    (INFO, "Corrected PCIe errors", r"PCIe Bus Error: severity=Correct"),
    (WARN, "Graphics errors", r"GPU HANG|ring \S+ timeout|GPU reset begin|"
     r"NVRM: Xid"),
    (WARN, "Memory errors (EDAC)", r"EDAC .*\b\d+ (CE|UE)\b"),
    (INFO, "CPU ran into its temperature limit",
     r"temperature above threshold"),
    (INFO, "USB device problems", r"usb .*(device descriptor read.*error|"
     r"unable to enumerate)"),
]


def kernel_log():
    rc, out = run(["dmesg"], 20)
    if rc or not out.strip():
        rc, out = run(["journalctl", "-k", "-b", "--no-pager"], 30)
    return out.splitlines() if rc == 0 else None


def scan_log(lines, ignore=()):
    found = []
    for level, title, pattern in LOG_RULES:
        rx = re.compile(pattern)
        hits = []
        for line in lines:
            m = rx.search(line)
            if not m:
                continue
            dev = next((g for g in m.groups() if g), "") or ""
            if title.startswith("Drive") and any(
                    dev.startswith(i) for i in ignore):
                continue
            hits.append(line.strip())
        if hits:
            found.append((level, title, hits))
    return found


def check_kernel_log(ctx, name):
    lines = kernel_log()
    if lines is None:
        ctx.add("Kernel log", name, SKIP, "Kernel log is not readable")
        return
    new = [l for l in lines if l not in ctx.log_seen]
    ctx.log_seen.update(lines)
    ignore = ["sr", "fd", "loop"] + [d["name"] for d in ctx.disks
                                     if d["external"]]
    found = scan_log(new, ignore)
    for level, title, hits in found:
        ctx.add("Kernel log", "%s: %s" % (name, title), level,
                "%d entries" % len(hits), [h[:150] for h in hits[-2:]])
    if not found:
        ctx.add("Kernel log", name, OK, "No hardware errors logged")


def check_plausibility(ctx):
    years = [e["year"] for e in ctx.displays if e.get("built_in") and e["year"]]
    if not years:
        return
    made = min(years)
    now = datetime.date.today().year
    if now < BUILD_YEAR:
        return
    for d in internal(ctx):
        hours = d["smart"].get("hours")
        if hours is None:
            continue
        if hours > (now - made + 1) * 8766:
            ctx.add("Plausibility", disk_title(d), INFO, "Drive has run longer "
                    "than the device exists (panel from %d): used replacement "
                    "drive" % made)
        elif hours < 100 and now - made >= 3:
            ctx.add("Plausibility", disk_title(d), INFO, "Only %d h on a device "
                    "from about %d: drive was replaced, or the counter is not "
                    "reliable" % (hours, made))


INVENTORY = [
    ("System and firmware", collect_system), ("CPU", collect_cpu),
    ("RAM", collect_ram), ("Storage", collect_storage),
    ("Graphics", collect_gpu), ("Display", collect_display),
    ("Battery", collect_battery), ("Network", collect_network),
    ("Peripherals", collect_peripherals), ("Sensors", collect_sensors),
    ("Kernel log", lambda c: check_kernel_log(c, "Since boot")),
    ("Plausibility", check_plausibility),
]


# ---------------------------------------------------------------------------
# Online serial and warranty check (Lenovo)
# ---------------------------------------------------------------------------

WARRANTY_VENDORS = {"lenovo": "Lenovo"}
LENOVO_API = "https://pcsupport.lenovo.com/us/en/api/v4"
LENOVO_CHINA = "https://newthink.lenovo.com.cn/api/ThinkHome/Machine/"


UNVERIFIED_HOSTS = set()


def http_json(url, payload=None, headers=None, timeout=20):
    """GET or POST a small JSON document. Returns (data, error message)."""
    hdr = {"user-agent": "Mozilla/5.0 (X11; Linux x86_64) SHC/" + VERSION,
           "accept": "application/json"}
    hdr.update(headers or {})
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        hdr["content-type"] = "application/json"

    def send(context=None):
        req = urllib.request.Request(url, data=body, headers=hdr)
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=context) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    error = None
    for attempt in (0, 1):  # one retry, for shaky Wi-Fi at the seller's
        if attempt:
            time.sleep(1)
        try:
            return send(), None
        except OSError as e:
            code = getattr(e, "code", None)
            reason = getattr(e, "reason", e)
            error = "HTTP %s" % code if code else str(reason)[:100]
            if not code and "CERTIFICATE_VERIFY_FAILED" in str(e):
                # Minimal systems sometimes lack the root certificates.
                try:
                    UNVERIFIED_HOSTS.add(
                        urllib.parse.urlsplit(url).hostname)
                    context = ssl.create_default_context()
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                    return send(context), None
                except OSError:
                    pass
            if not code or code not in (408, 429, 500, 502, 503, 504):
                return None, error
    return None, error


def strip_html(fragment):
    text = re.sub(r"(?i)<br\s*/?>", " / ", fragment or "")
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(text)).split())


def spec_rows(table_html):
    """Parse the specification table from Lenovo's support site."""
    rows = {}
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table_html or "",
                          re.I | re.S):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.I | re.S)
        if len(cells) < 2:
            continue
        label = strip_html(cells[0]).lower()
        values = " | ".join(dict.fromkeys(
            v for v in (strip_html(c) for c in cells[1:]) if v))
        if label and values:
            rows[label] = values
    return rows


def spec_value(rows, *labels):
    for label in labels:
        if rows.get(label):
            return rows[label]
    return None


def any_date(value):
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", value or "")
    if not m:
        return None
    try:
        return datetime.date(*(int(g) for g in m.groups()))
    except ValueError:
        return None


def short_cpu(text):
    """Lenovo often puts the short model in parentheses at the end."""
    m = re.search(r"\(([^()]+)\)\s*$", text or "")
    return m.group(1).strip() if m else (text or "").strip() or None


def normalize_serial(text):
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper()) or None


def fill(info, values, source):
    """Fill missing fields of the lookup result, remembering the source."""
    for key, value in values.items():
        if value and not info[key]:
            info[key] = value
            if source not in info["sources"]:
                info["sources"].append(source)


def warranty_dates(entries, info, source):
    """Widest warranty window from a list of {start,end} records."""
    entries = [e for e in entries if isinstance(e, dict)]
    starts = [d for d in (any_date(e.get("startDate") or e.get("start_date"))
                          for e in entries) if d]
    ends = [d for d in (any_date(e.get("endDate") or e.get("end_date"))
                        for e in entries) if d]
    fill(info, {"start": min(starts) if starts else None,
                "end": max(ends) if ends else None}, source)


def lenovo_support_site(sn, info):
    """Lenovo's own warranty lookup: product, dates, shipped configuration."""
    headers = {"referer": "https://pcsupport.lenovo.com/us/en/"
                          "warranty-lookup",
               "x-requested-with": "XMLHttpRequest"}
    products, err = http_json(LENOVO_API + "/mse/getproducts?" +
                              urllib.parse.urlencode({"productId": sn}),
                              headers=headers)
    if err:
        return err
    if not isinstance(products, list) or not products:
        info["absent"] = True
        return None
    product = next((p for p in products if isinstance(p, dict)), None)
    if not product:
        info["absent"] = True
        return None
    path = product.get("Id", "").split("/")
    machine_type = path[-3] if len(path) >= 3 else None
    fill(info, {"product": clean(product.get("Name"))},
         "Lenovo support site")
    if not machine_type:
        return "no machine type in the product list"
    reply, err = http_json(LENOVO_API + "/upsell/redport/getIbaseInfo",
                           payload={"serialNumber": sn,
                                    "machineType": machine_type,
                                    "country": "us", "language": "en"},
                           headers=dict(headers,
                                        origin="https://pcsupport.lenovo.com"))
    if err:
        return err
    data = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(data, dict):
        data = None
    if not data:
        desc = dig(reply, "msg", "desc") or "no record"
        if re.search(r"not found|no record", desc, re.I):
            return None  # known product, but no warranty record
        return "support site: " + last_line(desc)
    machine = data.get("machineInfo")
    if not isinstance(machine, dict):
        machine = {}
    rows = spec_rows(machine.get("specification"))
    info["specs"] = rows
    fill(info, {"model": clean(machine.get("productName")),
                "mtm": clean(machine.get("product")) or
                       (path[-2] if len(path) >= 2 else None),
                "made": any_date(machine.get("buildDate")),
                "shipped": any_date(machine.get("shipDate")),
                "ship_to": clean(machine.get("shipToCountry")),
                "eos": any_date(machine.get("eosDate")),
                "cpu": short_cpu(spec_value(rows, "processor", "cpu")),
                "ram": spec_value(rows, "memory", "ram"),
                "disk": spec_value(rows, "hard drive", "storage", "disk")},
         "Lenovo support site")
    warranties = data.get("baseWarranties")
    if not isinstance(warranties, list):
        warranties = []
    if not warranties and isinstance(data.get("currentWarranty"), dict):
        warranties = [data["currentWarranty"]]
    warranty_dates(warranties, info, "Lenovo support site")
    names = " | ".join(dict.fromkeys(
        w.get("name") for w in warranties
        if isinstance(w, dict) and w.get("name")))
    fill(info, {"warranty_type": names,
                "contract": "yes" if data.get("hasActiveContract")
                else None}, "Lenovo support site")
    return None


def lenovo_parts_db(sn, info):
    """Lenovo's Chinese parts database: MTM, production date, factory parts."""
    source = "Lenovo parts database"
    reply, err = http_json(LENOVO_CHINA + "MachineListInfo?" +
                           urllib.parse.urlencode({"sn": sn}))
    if err:
        return err
    machine = dig(reply, "data", "data") if isinstance(reply, dict) else None
    if isinstance(machine, dict):
        fill(info, {"mtm": clean(machine.get("machine_mtm")),
                    "model": clean(machine.get("product_model")),
                    "made": any_date(machine.get("product_date"))}, source)
    reply, err = http_json(LENOVO_CHINA + "WarrantyListInfo?" +
                           urllib.parse.urlencode({"sn": sn}))
    if err:
        return err
    detail = dig(reply, "data", "detail_data")
    entries = (detail.get("onsite_data") or detail.get("warranty_data")
               if isinstance(detail, dict) else None)
    if isinstance(entries, list) and entries:
        warranty_dates(entries, info, source)
    reply, err = http_json(LENOVO_CHINA + "ConfigListInfo?" +
                           urllib.parse.urlencode({"sn": sn}))
    if err:
        return err
    parts = {}
    sections = reply.get("data") if isinstance(reply, dict) else None
    for section in sections if isinstance(sections, list) else []:
        items = section.get("data") if isinstance(section, dict) else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            name = (item.get("material_name") or "").split(".", 1)[-1]
            note = clean(item.get("material_notes"))
            key = ("cpu" if "cpu" in name.lower() else
                   "ram" if "\u5185\u5b58" in name else
                   "disk" if any(w in name for w in
                                 ("\u786c\u76d8", "\u56fa\u6001",
                                  "\u78c1\u76d8")) else None)
            if note and key:
                parts.setdefault(key, []).append(
                    note + (" (upgrade)" if "\u5347\u7ea7" in note else ""))
    fill(info, {k: " + ".join(dict.fromkeys(v)) for k, v in parts.items()},
         source)
    return None


def warranty_lookup(sn):
    """Ask Lenovo what this serial number is registered as."""
    info = {"model": None, "mtm": None, "product": None, "start": None,
            "end": None, "made": None, "shipped": None, "ship_to": None,
            "eos": None, "warranty_type": None, "contract": None,
            "cpu": None, "ram": None, "disk": None, "specs": [],
            "sources": [], "errors": []}
    for source in (lenovo_support_site, lenovo_parts_db):
        err = source(sn, info)
        if err:
            info["errors"].append(err)
    return info


def check_warranty(ctx):
    """One online lookup, using vendor and serial already in ctx."""
    s = "Warranty (online)"
    vendor = (ctx.system_vendor or "").lower()
    if "lenovo" not in vendor and "ibm" not in vendor:
        ctx.add("Warranty", "Online lookup", SKIP,
                "Supported for Lenovo devices so far; this one reports as "
                + (ctx.system_vendor or "an unknown manufacturer"))
        return
    if not online():
        ctx.add("Warranty", "Online lookup", SKIP,
                "No internet connection - set one up in the main menu "
                "first")
        return
    sn = normalize_serial(ctx.system_serial)
    if not sn or not 4 <= len(sn) <= 12:
        ctx.add("Warranty", "Online lookup", SKIP,
                "No usable serial number")
        return
    ui.status(" Asking Lenovo about serial %s ..." % sn)
    info = warranty_lookup(sn)
    ui.clear_live()
    ctx.secrets.add(sn)
    known = ("model", "mtm", "product", "start", "end", "made", "cpu",
             "ram", "disk", "specs")
    if not any(info[k] for k in known):
        if info["errors"]:
            ctx.add("Warranty", "Online lookup", SKIP,
                    "Lookup failed: " + "; ".join(info["errors"][:2]))
        else:
            ctx.add("Warranty", "Online lookup", WARN,
                    "Lenovo has no record of this serial number - mistyped, "
                    "or the mainboard comes from another device")
        return
    if UNVERIFIED_HOSTS:
        ctx.add("Warranty", "Certificate check", INFO,
                "Could not verify the connection to " + ", ".join(
                    sorted(UNVERIFIED_HOSTS)) + " - the data comes over an "
                "unverified connection (missing root certificates)")
    today = datetime.date.today()
    ctx.spec(s, "Serial checked", sn, secret=True)
    if info["product"]:
        ctx.spec(s, "Listed as", info["product"])
    if info["model"]:
        ctx.spec(s, "Model", info["model"])
    if info["mtm"]:
        ctx.spec(s, "Machine type (MTM)", info["mtm"])
    if info["made"]:
        ctx.spec(s, "Produced on", info["made"].isoformat())
    if info["shipped"]:
        ctx.spec(s, "Shipped on", info["shipped"].isoformat())
    if info["ship_to"]:
        ctx.spec(s, "Shipped to", info["ship_to"])
    if info["eos"]:
        ctx.spec(s, "Lenovo support %s" %
                 ("ended on" if info["eos"] < today else "until"),
                 info["eos"].isoformat())
    if info["warranty_type"]:
        ctx.spec(s, "Warranty type", info["warranty_type"])
    if info["start"]:
        ctx.spec(s, "Warranty from", info["start"].isoformat())
    if info["end"]:
        ctx.spec(s, "Warranty until", info["end"].isoformat())
    if info["specs"]:
        for label, value in info["specs"].items():
            ctx.spec(s, "Shipped " + label.title(), value)
    else:
        for label, key in (("Shipped CPU", "cpu"), ("Shipped RAM", "ram"),
                           ("Shipped storage", "disk")):
            if info[key]:
                ctx.spec(s, label, info[key])
    ctx.spec(s, "Data sources", ", ".join(info["sources"]))
    if info["end"]:
        if info["end"] >= today:
            ctx.add("Warranty", "Warranty status", OK,
                    "Active until " + info["end"].isoformat())
        else:
            ctx.add("Warranty", "Warranty status", INFO,
                    "Expired on " + info["end"].isoformat())
    elif info["start"]:
        ctx.add("Warranty", "Warranty status", INFO,
                "Started on " + info["start"].isoformat() +
                ", no end date on record")
    else:
        ctx.add("Warranty", "Warranty status", INFO,
                "No warranty dates on record")
    if info["contract"]:
        ctx.add("Warranty", "Service contract", OK,
                "An active service contract is registered")
    online_name = info["model"] or info["product"]
    if online_name and ctx.system_model:
        words = lambda t: set(w for w in re.findall(r"[a-z0-9]+", t.lower())
                             if len(w) >= 3)
        local = " ".join((ctx.system_model, dmi("product_version") or ""))
        if words(online_name) & words(ctx.system_model) or \
                (info["mtm"] and info["mtm"][:4].lower() in local.lower()):
            ctx.add("Warranty", "Model match", OK,
                    "Online record matches the hardware")
        else:
            ctx.add("Warranty", "Model match", WARN,
                    "Serial is registered as a different model",
                    ["Registered as: " + online_name,
                     "Hardware reports: " + ctx.system_model])
    if info["made"]:
        age_hours = (today - info["made"]).total_seconds() / 3600
        for d in internal(ctx):
            hours = (d["smart"] or {}).get("hours")
            if hours and hours > age_hours:
                ctx.add("Warranty", "Age of " + d["name"], WARN,
                        "Drive runtime %d h is longer than the device has "
                        "existed (produced %s): drive from another device, "
                        "or the counter was reset"
                        % (hours, info["made"].isoformat()))
    ui.line()
    ui.line(ui.c(" " + s, "bold", "cyan"))
    for key, value in ctx.specs.get(s, []):
        ui.line("   %s %s" % (ui.c("%-28s" % key, "dim"), value))


# ---------------------------------------------------------------------------
# Interactive tests
# ---------------------------------------------------------------------------

def need_console():
    return ui.interactive and termios is not None


def verdict_question(ctx, area, name, question, bad_text):
    """Ask for a visual/audible result; Enter means 'could not check'."""
    a = ui.choose(question + " [y/n, Enter = skip]", ("y", "n", "s"), "s")
    if a == "y":
        ctx.add(area, name, OK, "Confirmed by user")
    elif a == "n":
        ctx.add(area, name, WARN, bad_text)
    else:
        ctx.add(area, name, SKIP, "Not judged")


def fill_screen(rgb, slot):
    if ui.term == "linux":
        # The bare console has 16 colors, so redefine one palette entry.
        ui.write("\033]P%x%02x%02x%02x\033[4%dm\033[2J\033[H"
                 % ((slot,) + rgb + (slot,)))
    else:
        ui.write("\033[48;2;%d;%d;%dm\033[2J\033[H" % rgb)


def test_display(ctx):
    ui.line(" Solid colors fill the screen. Look for dead pixels, stains, "
            "stripes and backlight bleeding.")
    ui.line(" Any key = next color, q = stop. Tip: use a full-screen window.")
    ui.ask("Press Enter to start.")
    colors = [("black", (0, 0, 0), 0), ("white", (255, 255, 255), 7),
              ("red", (255, 0, 0), 1), ("green", (0, 255, 0), 2),
              ("blue", (0, 0, 255), 4), ("grey", (128, 128, 128), 7)]
    try:
        with RawInput() as raw:
            ui.write("\033[?25l")
            for _, rgb, slot in colors:
                fill_screen(rgb, slot)
                if raw.key() in ("q", "Q"):
                    break
            gradient_screen()
            raw.key()
    finally:
        if ui.term == "linux":
            ui.write("\033]R")
        ui.write("\033[0m\033[?25h\033[2J\033[H")
    verdict_question(ctx, "Display", "Display panel",
                     "Was the picture flawless?", "Visible display defects")
    test_brightness(ctx)


def gradient_screen():
    size = shutil.get_terminal_size((80, 25))
    ui.write("\033]R\033[0m\033[2J\033[H" if ui.term == "linux"
             else "\033[0m\033[2J\033[H")
    if ui.term == "linux":
        row = "".join(ch * (size.columns // 5) for ch in " ░▒▓█")
        rows = [row] * (size.lines - 1)
    else:
        rows = []
        for y in range(size.lines - 1):
            mask = ((1, 1, 1), (1, 0, 0), (0, 1, 0), (0, 0, 1))[
                y * 4 // size.lines]
            rows.append("".join("\033[48;2;%d;%d;%dm " % tuple(
                m * x * 255 // size.columns for m in mask)
                for x in range(size.columns)))
    ui.write("\r\n".join(rows))


def test_brightness(ctx):
    lights = find("/sys/class/backlight/*")
    if not lights:
        return
    p = lights[0]
    old, top = read_int(p + "/brightness"), read_int(p + "/max_brightness")
    if not old or not top:
        return
    ui.line(" The brightness now changes from dark to bright.")

    def put(v):
        with open(ROOT + p + "/brightness", "w") as f:
            f.write(str(int(v)))
    try:
        for pct in list(range(5, 101, 5)):
            put(max(1, top * pct // 100))
            time.sleep(0.12)
    except OSError:
        ctx.add("Display", "Brightness", SKIP, "Brightness is not adjustable")
        return
    finally:
        try:
            put(old)
        except OSError:
            pass
    verdict_question(ctx, "Display", "Brightness",
                     "Did it change evenly and without flicker?",
                     "Backlight problem")


KEY_ROWS = [
    [(1, "Esc")] + [(59 + i, "F%d" % (i + 1)) for i in range(10)] +
    [(87, "F11"), (88, "F12"), (111, "Del")],
    [(41, "`")] + [(2 + i, c) for i, c in enumerate("1234567890-=")] +
    [(14, "Bksp")],
    [(15, "Tab")] + [(16 + i, c) for i, c in enumerate("QWERTYUIOP[]")],
    [(58, "Caps")] + [(30 + i, c) for i, c in enumerate("ASDFGHJKL;'")] +
    [(43, "\\"), (28, "Enter")],
    [(42, "Shift")] + [(44 + i, c) for i, c in enumerate("ZXCVBNM,./")] +
    [(54, "Shift")],
    [(29, "Ctrl"), (56, "Alt"), (57, "Space"), (100, "AltGr"), (105, "Left"),
     (103, "Up"), (108, "Down"), (106, "Right")],
]
INPUT_EVENT = struct.Struct("@llHHi")
EVIOCGRAB = 0x40044590


def open_events(devices, grab):
    fds = []
    for d in devices:
        try:
            fd = os.open("/dev/input/" + d["event"], os.O_RDONLY |
                         os.O_NONBLOCK)
        except OSError:
            continue
        if grab:
            try:
                fcntl.ioctl(fd, EVIOCGRAB, 1)
            except OSError:
                pass
        fds.append(fd)
    return fds


def read_events(fds, timeout, extra=()):
    """Return ([(type, code, value)], ready extra fds)."""
    ready, _, _ = select.select(list(fds) + list(extra), [], [], timeout)
    events = []
    for fd in ready:
        if fd in extra:
            continue
        try:
            data = os.read(fd, INPUT_EVENT.size * 64)
        except OSError:
            continue
        for off in range(0, len(data) - INPUT_EVENT.size + 1,
                         INPUT_EVENT.size):
            events.append(INPUT_EVENT.unpack_from(data, off)[2:])
    return events, [f for f in ready if f in extra]


def draw_keys(pressed, others, first):
    if not first:
        ui.write("\033[%dA" % (len(KEY_ROWS) + 1))
    for row in KEY_ROWS:
        ui.write("\r\033[K  " + " ".join(
            ui.c("[%s]" % label, "green" if code in pressed else "dim")
            for code, label in row) + "\n")
    ui.write("\r\033[K  Other keys seen: %d\n" % others)


def test_keyboard(ctx):
    boards = [d for d in input_devices()
              if "kbd" in d["handlers"] and d["ev"] & 0x100000]
    if not boards:
        ctx.add("Input", "Keyboard", SKIP, "No readable keyboard device")
        return
    ui.line(" Press every key once. Labels show the US layout by position "
            "(Y/Z are swapped on German keyboards).")
    ui.line(" Finish: press Esc 3 times in a row, or wait 20 seconds.")
    ui.ask("Press Enter to start.")
    time.sleep(0.5)  # let go of Enter before the keyboard is captured
    expected = {code: label for row in KEY_ROWS for code, label in row}
    pressed, others, escapes = set(), set(), 0
    fds = open_events(boards, grab=True)
    if not fds:
        ctx.add("Input", "Keyboard", SKIP, "Keyboard device not accessible")
        return
    try:
        with RawInput(signals=False):
            draw_keys(pressed, 0, True)
            last = time.time()
            while escapes < 3 and time.time() - last < 20 and \
                    len(pressed) < len(expected):
                for kind, code, value in read_events(fds, 0.5)[0]:
                    if kind != 1 or value != 1:
                        continue
                    last = time.time()
                    escapes = escapes + 1 if code == 1 else 0
                    (pressed if code in expected else others).add(code)
                    draw_keys(pressed, len(others), False)
            time.sleep(0.3)
    finally:
        for fd in fds:
            os.close(fd)
    missing = [label for code, label in expected.items()
               if code not in pressed]
    if not missing:
        ctx.add("Input", "Keyboard", OK, "All %d checked keys work"
                % len(expected))
        return
    seen = "%d of %d keys seen" % (len(pressed), len(expected))
    if not pressed:
        ctx.add("Input", "Keyboard", SKIP, "No key presses received")
        return
    ui.line(" Not seen: " + " ".join(missing))
    if ui.yes("Is one of these keys defective (pressed, but no reaction)?"):
        ctx.add("Input", "Keyboard", WARN, "Defective keys, " + seen,
                ["Not seen: " + " ".join(missing)])
    else:
        ctx.add("Input", "Keyboard", OK if len(missing) <= 5 else INFO, seen,
                ["Not tested: " + " ".join(missing)])


def test_touchpad(ctx):
    pads = [d for d in input_devices() if "mouse" in d["handlers"]]
    if not pads:
        ctx.add("Input", "Touchpad / mouse", WARN if is_laptop() else SKIP,
                "No pointing device found")
        return
    ui.line(" Touchpad: move with one finger, then two, and click left and "
            "right. Press Enter when done.")
    seen = collections.OrderedDict((k, False) for k in (
        "move", "two fingers", "left click", "right click"))
    fds = open_events(pads, grab=False)
    try:
        with RawInput() as raw:
            while True:
                events, keys = read_events(fds, 1, extra=(raw.fd,))
                for kind, code, value in events:
                    if kind == 2 or (kind == 3 and code in (0, 1, 53, 54)):
                        seen["move"] = True
                    elif kind == 1 and value == 1:
                        name = {0x14d: "two fingers", 0x110: "left click",
                                0x111: "right click"}.get(code)
                        if name:
                            seen[name] = True
                ui.status("  " + "  ".join(
                    ui.c("[%s]" % k, "green" if v else "dim")
                    for k, v in seen.items()))
                if keys and raw.key(0) in ("\n", "\r"):
                    break
    finally:
        for fd in fds:
            os.close(fd)
    missing = [k for k, v in seen.items() if not v]
    if seen["move"] and seen["left click"]:
        note = "Works" + (" (not seen: %s)" % ", ".join(missing)
                          if missing else "")
        ctx.add("Input", "Touchpad / mouse", OK, note)
    elif ui.yes("Movement or left click was not detected. Is it defective?"):
        ctx.add("Input", "Touchpad / mouse", WARN, "Not working: " +
                ", ".join(missing))
    else:
        ctx.add("Input", "Touchpad / mouse", SKIP, "Not fully tested")


def test_usb(ctx):
    ui.line(" Plug a USB device into each free port, one after the other. "
            "Leave the boot stick in!")
    ui.line(" Press Enter when done.")
    known = usb_devices()
    ports = {}
    with RawInput() as raw:
        while True:
            now = usb_devices()
            for port, dev in now.items():
                if port not in known and "." not in port:
                    # USB2 and USB3 lanes of one socket show up as two ports
                    ports[port] = "%s: %s, %s Mbit/s" % (
                        port, dev["name"] or dev["id"], dev["speed"])
                    ui.line(" %s Port %s" % (ui.badge(OK), ports[port]))
            known = now
            ui.status(" Waiting for devices ... %d detected" % len(ports))
            if raw.key(0.5) in ("\n", "\r"):
                break
    if not ports:
        ctx.add("USB", "USB ports", SKIP, "No device was plugged in")
    elif ui.yes("Did a port fail to react?"):
        ctx.add("USB", "USB ports", WARN, "At least one port is defective",
                sorted(ports.values()))
    else:
        ctx.add("USB", "USB ports", OK, "%d connections detected" % len(ports),
                sorted(ports.values()))


def alsa_devices(tool):
    _, out = run([tool, "-l"])
    devs = re.findall(r"^card (\d+): (.*?), device (\d+): (.*)$", out, re.M)
    devs = [("plughw:%s,%s" % (c, d), n + " " + t) for c, n, d, t in devs
            if not re.search(r"hdmi|displayport", n + t, re.I)]
    return devs


def wav_peak(path):
    """Peak level of a 16-bit WAV file in percent, first 0.5 s ignored."""
    with wave.open(path, "rb") as w:
        rate, channels = w.getframerate(), w.getnchannels()
        data = array.array("h", w.readframes(w.getnframes()))
    data = data[rate * channels // 2:]
    if not data:
        return 0.0
    mean = sum(data) / len(data)
    return max(abs(x - mean) for x in data) / 327.68


def test_audio(ctx):
    if not have("speaker-test") or not have("aplay"):
        ctx.add("Audio", "Speakers", SKIP, "alsa-utils is missing")
        return
    outs = alsa_devices("aplay")
    if not outs:
        ctx.add("Audio", "Speakers", SKIP, "No sound output found (driver or "
                "firmware may be missing in this live system)")
    else:
        dev, _ = outs[0]
        card = dev.split(":")[1].split(",")[0]
        for control in ("Master", "Speaker", "Headphone", "PCM"):
            run(["amixer", "-q", "-c", card, "sset", control, "70%",
                 "unmute"], 5)
        ui.line(" A tone plays on the left, then on the right.")
        ui.ask("Press Enter to play.")
        ui.status(" Playing ...")
        rc, out = run(["speaker-test", "-D", dev, "-c", "2", "-t", "sine",
                       "-f", "440", "-l", "1"], 20)
        if rc not in (0, 124):
            ctx.add("Audio", "Speakers", SKIP, "Playback failed: " +
                    last_line(out))
        else:
            verdict_question(ctx, "Audio", "Speakers",
                             "Heard both sides clearly, without rattling?",
                             "Speaker problem")
    mics = alsa_devices("arecord") if have("arecord") else []
    if not mics:
        ctx.add("Audio", "Microphone", SKIP, "No microphone found")
        return
    folder = tempfile.mkdtemp(prefix="shc-")
    try:
        ui.ask("Press Enter, then speak for 4 seconds.")
        path = os.path.join(folder, "mic.wav")
        best, name = 0.0, ""
        for dev, title in mics[:3]:
            ui.status(" Recording from %s ..." % title)
            rc, _ = run(["arecord", "-q", "-D", dev, "-d", "4", "-f", "S16_LE",
                         "-r", "44100", "-c", "2", path], 10)
            if rc == 0:
                peak = wav_peak(path)
                if peak >= best:
                    best, name = peak, title
            if best > 3:
                break
        if best > 3:
            ctx.add("Audio", "Microphone", OK, "Signal received, peak %.0f%% "
                    "(%s)" % (best, name))
        else:
            ctx.add("Audio", "Microphone", INFO, "Hardly any signal (%.1f%%) - "
                    "muted, disabled or defective" % best)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_camera(ctx):
    cams = find("/dev/video*")
    if not cams:
        ctx.add("Camera", "Webcam", INFO if is_laptop() else SKIP,
                "No webcam found")
        return
    if not have("v4l2-ctl"):
        ctx.add("Camera", "Webcam", SKIP, "v4l2-ctl is missing")
        return
    for cam in cams:
        ui.status(" Reading frames from %s ..." % cam)
        rc, out = run(["v4l2-ctl", "-d", cam, "--stream-mmap",
                       "--stream-count=15", "--stream-to=/dev/null"], 12)
        if rc == 0 and "<" in out:
            ctx.add("Camera", "Webcam", OK, "%s delivers images" % cam)
            return
    ctx.add("Camera", "Webcam", WARN, "Camera found, but no images received "
            "(privacy shutter/switch or defect)")


def test_wireless(ctx):
    ifaces = wifi_interfaces()
    if ifaces:
        if rfkill_unblock():
            ctx.add("Network", "Wi-Fi reception", SKIP,
                    "Blocked by a hardware switch")
        else:
            ui.status(" Scanning for Wi-Fi networks ...")
            backend = wifi_backend()
            if backend != "nmcli" and not have("iw"):
                ctx.add("Network", "Wi-Fi reception", SKIP, "iw is missing")
            else:
                nets = wifi_scan(backend, ifaces[0])
                if nets:
                    ctx.add("Network", "Wi-Fi reception", OK, "%d networks, "
                            "best signal %d%%" % (len(nets), nets[0]["signal"]))
                else:
                    ctx.add("Network", "Wi-Fi reception", INFO, "No networks "
                            "found - no coverage here, or a defective antenna")
    if find("/sys/class/bluetooth/hci?"):
        ctx.add("Network", "Bluetooth", OK, "Adapter detected by the system")
    elif is_laptop():
        ctx.add("Network", "Bluetooth", INFO, "No adapter found")


def test_battery_load(ctx):
    if not ctx.batteries:
        return
    minutes = 3
    ui.line(" Battery test: %d minutes under full load." % minutes)
    a = ui.choose("Unplug the charger, then press Enter (s = skip):",
                  ("", "s"), "")
    if a == "s":
        ctx.add("Battery", "Battery under load", SKIP, "Skipped by user")
        return
    time.sleep(3)
    before = [read_battery(p) for p in battery_paths()]
    if not any(b["status"] == "Discharging" for b in before):
        ctx.add("Battery", "Battery under load", SKIP,
                "Charger still connected")
        return
    if min(b["percent"] or 0 for b in before) < 25:
        ctx.add("Battery", "Battery under load", SKIP,
                "Charge is below 25%, too low for this test")
        return
    stats = cpu_load(minutes * 60, "Battery under load")
    after = [read_battery(p) for p in battery_paths()]
    used = sum(b.get("now", 0) for b in before) - \
        sum(b.get("now", 0) for b in after)
    drop = sum((b["percent"] or 0) for b in before) - \
        sum((b["percent"] or 0) for b in after)
    full = sum(b.get("full", 0) for b in after)
    if used > 0 and full:
        runtime = full / used * stats["elapsed"] / 60
        ctx.add("Battery", "Battery under load", WARN if drop > 15 else OK,
                "%d%% charge used in %.0f min, about %.0f min runtime at full "
                "load" % (drop, stats["elapsed"] / 60, runtime))
    else:
        ctx.add("Battery", "Battery under load", INFO,
                "Discharge too small to measure")
    ui.ask("Plug the charger back in, then press Enter.")
    time.sleep(5)
    states = [read(p + "/status") for p in battery_paths()]
    if any(s in ("Charging", "Full", "Not charging") for s in states):
        ctx.add("Battery", "Charging", OK, "Charger detected (%s)"
                % ", ".join(filter(None, states)))
    else:
        ctx.add("Battery", "Charging", WARN,
                "Battery does not react to the charger")


# ---------------------------------------------------------------------------
# Load and long-running tests
# ---------------------------------------------------------------------------

def mp_context():
    methods = multiprocessing.get_all_start_methods()
    return multiprocessing.get_context("fork" if "fork" in methods else None)


def cpu_kernel(seed):
    """Deterministic integer, floating point, hash and compression work."""
    data = hashlib.sha512(b"shc%d" % seed).digest() * 1024
    for _ in range(12):
        data = hashlib.sha512(data).digest() * 1024
    x = 0.4 + seed / 100.0
    for _ in range(20000):  # chaotic: one wrong bit changes the result
        x = 3.99 * x * (1.0 - x)
    a = int.from_bytes(data[:256], "big")
    n = pow(a, a >> 1024, (1 << 2048) - 1)
    z = zlib.crc32(zlib.decompress(zlib.compress(data + repr(x).encode())))
    return hashlib.sha256(repr((x, n, z)).encode()).hexdigest()


def cpu_worker(index, refs, counts, errors, stop):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    seed = index
    while not stop.value:
        seed = (seed + 1) % len(refs)
        if cpu_kernel(seed) != refs[seed]:
            errors[index] += 1
        counts[index] += 1


def throttle_count():
    return sum(read_int(p, 0) for p in find(
        "/sys/devices/system/cpu/cpu*/thermal_throttle/*_throttle_count"))


def cpu_clock():
    f = [read_int(p, 0) for p in
         find("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
    return sum(f) / len(f) / 1e6 if f else None


def cpu_load(seconds, label):
    """Load all CPU threads, watch sensors and return the measurements."""
    st = {"errors": 0, "temps": [], "clocks": [], "fan": 0, "aborted": False,
          "elapsed": 0, "failed": "", "engine": "built-in"}
    throttled = throttle_count()
    n = os.cpu_count() or 1
    proc, workers, log = None, [], None
    stop = None
    if have("stress-ng"):
        st["engine"] = "stress-ng"
        log = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            ["stress-ng", "--cpu", "0", "--cpu-method", "all", "--verify",
             "--timeout", "%ds" % seconds], stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, env=tool_env(), start_new_session=True)
    else:
        mp = mp_context()
        refs = [cpu_kernel(i) for i in range(8)]
        counts = mp.Array("Q", n, lock=False)
        errors = mp.Array("Q", n, lock=False)
        stop = mp.Value("b", 0, lock=False)
        workers = [mp.Process(target=cpu_worker, daemon=True,
                              args=(i, refs, counts, errors, stop))
                   for i in range(n)]
        for w in workers:
            w.start()
    start = time.time()
    too_hot = 0
    try:
        while time.time() - start < seconds:
            time.sleep(1)
            el = time.time() - start
            t = cpu_temp()
            clock = cpu_clock()
            if t:
                st["temps"].append(t[0])
                limit = max(103, (t[1] or 0) + 3)
                too_hot = too_hot + 1 if t[0] >= limit else 0
            if clock:
                st["clocks"].append(clock)
            st["fan"] = max([st["fan"]] + fan_speeds())
            ui.progress(label, el, seconds, "%s %s" % (
                "%.0fC" % t[0] if t else "", "%.1fGHz" % clock if clock
                else ""))
            if too_hot >= 3:
                st["aborted"] = True
                break
            if proc and proc.poll() is not None:
                break
            if workers and not any(w.is_alive() for w in workers):
                st["failed"] = "load processes ended unexpectedly"
                break
        st["elapsed"] = time.time() - start
        if proc and not st["aborted"]:
            try:
                rc = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                rc = None
            log.seek(0)
            out = log.read().decode("utf-8", "replace")
            if rc == 2 and re.search(r"fail", out):
                st["errors"] = max(1, len(re.findall(r"fail:", out)))
            elif rc:
                st["failed"] = last_line(out)
    finally:
        if proc:
            kill_group(proc)
            log.close()
        if stop is not None:
            stop.value = 1
            for w in workers:
                w.join(3)
                if w.is_alive():
                    w.terminate()
            st["errors"] = sum(errors)
        ui.clear_live()
    st["throttled"] = throttle_count() - throttled
    return st


def judge_cpu(st):
    details = []
    level = OK
    top = max(st["temps"]) if st["temps"] else None
    text = "%s at full load, no calculation errors" % duration(st["elapsed"])
    if top is not None:
        text += ", max. %.0f C" % top
        details.append("Average temperature %.0f C"
                       % (sum(st["temps"]) / len(st["temps"])))
    else:
        details.append("No CPU temperature sensor found")
    third = len(st["clocks"]) // 3
    if third:
        first = sum(st["clocks"][:third]) / third
        last = sum(st["clocks"][-third:]) / third
        details.append("Clock %.1f GHz at the start, %.1f GHz at the end"
                       % (first, last))
    if st["fan"]:
        details.append("Fan up to %d rpm" % st["fan"])
    if top is not None and top >= 95:
        level = WARN
        details.append("Very hot: cooler dusty, or thermal paste dried out?")
    elif st["throttled"] > 0:
        level = INFO
        details.append("CPU slowed itself down because of heat (common in "
                       "thin notebooks)")
    if st["aborted"]:
        level, text = CRIT, "Stopped for safety: overheating (%.0f C)" % top
    if st["errors"]:
        level = CRIT
        text = "%d calculation errors - CPU, RAM or power is faulty" \
            % st["errors"]
    return level, text, details


def test_cpu(ctx, seconds):
    st = cpu_load(seconds, "CPU load")
    ctx.cpu_stats = st
    if st["failed"] and not st["errors"]:
        ctx.add("CPU", "CPU load test", SKIP, "Load test failed: "
                + st["failed"])
        return
    level, text, details = judge_cpu(st)
    ctx.add("CPU", "CPU load test", level, text, details)


def ram_worker(size, passes, errors, touched, stop):
    """Basic pattern test for systems without memtester."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    prefer_oom()
    blocks = [mmap.mmap(-1, 16 * MIB) for _ in range(max(1, size // (16 * MIB)))]
    while not stop.value:
        for seed in (b"\x00", b"\xff", b"\x55", b"\xaa", None):
            pattern = (seed or os.urandom(4096)) * (MIB // len(seed or b"x" *
                                                              4096))
            for b in blocks:
                for off in range(0, len(b), MIB):
                    b[off:off + MIB] = pattern
                if stop.value:
                    return
                touched.value += 1
            for b in blocks:
                for off in range(0, len(b), MIB):
                    if b[off:off + MIB] != pattern:
                        errors.value += 1
                if stop.value:
                    return
        passes.value += 1


def prefer_oom():
    """Let the kernel kill the memory test first if RAM runs out."""
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass


def test_ram(ctx, seconds, share):
    info = meminfo()
    avail = info.get("MemAvailable", 0)
    # In a live system the root filesystem lives in RAM too: keep a reserve.
    size = int(min(avail * share, avail - max(600 * MIB, avail * 0.15)))
    if ctx.mode == "minimal":
        size = min(size, 512 * MIB)
    if size < 64 * MIB:
        ctx.add("RAM", "RAM test", SKIP, "Not enough free memory")
        return
    cover = "%s of %s" % (human(size, True), human(info.get("MemTotal"), True))
    start = time.time()
    edac = edac_counts()
    failures, passes, note = [], 0, ""
    if have("memtester"):
        count = max(1, min(4, (os.cpu_count() or 1), size // (256 * MIB)))
        each = max(16, size // count // MIB)
        jobs = []
        try:
            for _ in range(count):
                log = tempfile.TemporaryFile()
                p = subprocess.Popen(
                    ["memtester", "%dM" % each], stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log, env=tool_env(),
                    start_new_session=True, preexec_fn=prefer_oom)
                jobs.append((p, log))
            while time.time() - start < seconds and \
                    any(p.poll() is None for p, _ in jobs):
                time.sleep(1)
                ui.progress("RAM test", time.time() - start, seconds, cover)
        finally:
            ended = [p.poll() for p, _ in jobs]
            for p, _ in jobs:
                kill_group(p)
            ui.clear_live()
        done = []
        for _, log in jobs:
            log.seek(0)
            out = log.read().decode("latin-1").replace("\b", "")
            log.close()
            failures += re.findall(r"FAILURE[^\n]*", out)
            done.append(max(0, len(re.findall(r"^Loop \d+", out, re.M)) - 1))
        passes = min(done)
        if any(rc is not None for rc in ended) and not failures:
            ctx.add("RAM", "RAM test", SKIP, "memtester stopped early "
                    "(exit codes %s)" % ended)
            return
    else:
        note = " (basic built-in test)"
        mp = mp_context()
        n_pass, errs, touched = (mp.Value("Q", 0, lock=False)
                                 for _ in range(3))
        stop = mp.Value("b", 0, lock=False)
        w = mp.Process(target=ram_worker, daemon=True,
                       args=(size, n_pass, errs, touched, stop))
        w.start()
        try:
            while time.time() - start < seconds and w.is_alive():
                time.sleep(1)
                ui.progress("RAM test", time.time() - start, seconds, cover)
            died = not w.is_alive()
        finally:
            stop.value = 1
            w.join(5)
            if w.is_alive():
                w.terminate()
            ui.clear_live()
        if died:
            ctx.add("RAM", "RAM test", SKIP, "Memory test ended unexpectedly")
            return
        passes = n_pass.value
        if errs.value:
            failures = ["%d blocks with wrong content" % errs.value]
    after = edac_counts()
    if after != edac:
        failures.append("ECC errors during the test: %d corrected, %d "
                        "uncorrected" % (after[0] - edac[0],
                                         after[1] - edac[1]))
    if failures:
        ctx.add("RAM", "RAM test", CRIT, "Memory errors found" + note,
                failures[:5])
    else:
        ctx.add("RAM", "RAM test", OK, "No errors in %s, %s tested, %s%s" % (
            duration(time.time() - start), cover,
            "%d full passes" % passes if passes else "first pass not finished",
            note), ["For a complete check, boot Memtest86+"])


def selftest_state(j):
    """(running, percent done, result) with result True, False or None."""
    nv = j.get("nvme_self_test_log")
    if nv is not None:
        if dig(nv, "current_self_test_operation", "value", default=0):
            return True, nv.get("current_self_test_completion_percent", 0), None
        value = dig(nv, "table", 0, "self_test_result", "value")
        # 0 passed, 5-7 failed; everything else means aborted
        return False, 100, True if value == 0 else \
            False if value in (5, 6, 7) else None
    st = dig(j, "ata_smart_data", "self_test", "status", default={}) or {}
    value = st.get("value", 0)
    if value >> 4 == 15:
        return True, 100 - st.get("remaining_percent", (value & 15) * 10), None
    if value >> 4 in (1, 2):
        return False, 100, None
    return False, 100, value >> 4 == 0


def start_selftests(ctx, kind):
    if not have("smartctl"):
        ctx.add("Storage", "Drive self-test", SKIP, "smartctl is missing")
        return
    for d in internal(ctx):
        if not d["smart"]:
            continue
        _, out = run(["smartctl", "-t", kind, d["dev"]])
        if "has begun" in out:
            minutes = dig(d.get("smart_json"), "ata_smart_data", "self_test",
                          "polling_minutes",
                          "extended" if kind == "long" else "short")
            ctx.smart_jobs[d["name"]] = d
            ui.line(" Drive self-test (%s) started on %s%s" % (
                kind, d["name"], ", about %d min" % minutes if minutes else ""))
        else:
            ctx.add("Storage", disk_title(d) + " self-test", SKIP,
                    "Not supported by this drive or smartctl version")


def finish_selftests(ctx, max_wait):
    start = time.time()
    try:
        while ctx.smart_jobs:
            progress = []
            for name, d in list(ctx.smart_jobs.items()):
                j = run_json(["smartctl", "-j", "-c", "-l", "selftest",
                              d["dev"]])
                running, pct, result = selftest_state(j)
                if running:
                    progress.append("%s %d%%" % (name, pct))
                    continue
                del ctx.smart_jobs[name]
                title = disk_title(d) + " self-test"
                if result is None:
                    ctx.add("Storage", title, SKIP, "Test was aborted")
                else:
                    ctx.add("Storage", title, OK if result else CRIT,
                            "Passed" if result else "Drive self-test FAILED")
            if ctx.smart_jobs:
                left = max_wait - (time.time() - start)
                if left <= 0:
                    break
                for _ in range(10):
                    ui.status(" Drive self-test: %s (waiting max. %s)" % (
                        ", ".join(progress), duration(left)))
                    time.sleep(1)
    finally:
        for d in ctx.smart_jobs.values():
            run(["smartctl", "-X", d["dev"]])
            ctx.add("Storage", disk_title(d) + " self-test", SKIP,
                    "Not finished in time or skipped")
        ctx.smart_jobs = {}


CHUNK = 4 * MIB


def read_test(d, seconds, full):
    """Read samples or the whole drive. Opens the device read-only."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECT", 0)
    try:
        fd = os.open(d["dev"], flags)
    except OSError:
        fd = os.open(d["dev"], os.O_RDONLY)
    buf = mmap.mmap(-1, CHUNK)
    size = d["size"]
    if full:
        offsets = range(0, size, CHUNK)
    else:
        count = min(1500, max(1, size // CHUNK))
        step = max(CHUNK, size // count)
        offsets = range(0, step * count, step)
    st = {"bytes": 0, "errors": [], "slow": 0, "finished": False, "speed": []}
    start = last_ui = time.time()
    try:
        for i, off in enumerate(offsets):
            off -= off % 4096
            t0 = time.time()
            try:
                got = os.preadv(fd, [buf], off)
                dt = max(time.time() - t0, 1e-6)
                st["bytes"] += got
                if got == CHUNK:
                    st["speed"].append(got / dt)
                if dt > 1.0:
                    st["slow"] += 1
                if len(st["speed"]) > 20000:
                    st["speed"] = st["speed"][::2]
            except OSError as e:
                if e.errno == errno.EINVAL and flags != os.O_RDONLY:
                    os.close(fd)
                    flags = os.O_RDONLY
                    fd = os.open(d["dev"], flags)
                    continue
                st["errors"].append(off)
                if len(st["errors"]) >= 25:
                    break
            now = time.time()
            if now - last_ui > 0.5:
                last_ui = now
                frac = (i + 1.0) / len(offsets)
                left = min((now - start) / frac * (1 - frac),
                           seconds - (now - start))
                ui.status(" Reading %s %s %3d%% %s left, %s/s" % (
                    d["name"], ui.bar(frac), frac * 100, duration(left),
                    human(st["bytes"] / (now - start))))
            if now - start > seconds:
                st["covered"] = (i + 1.0) / len(offsets)
                break
        else:
            st["finished"] = True
    finally:
        os.close(fd)
        ui.clear_live()
    return st


def test_read(ctx, seconds, full):
    disks = internal(ctx)
    end = time.time() + seconds
    for i, d in enumerate(disks):
        title = disk_title(d) + (" full read" if full else " read samples")
        try:
            st = read_test(d, max(60, (end - time.time()) / (len(disks) - i)),
                           full)
        except OSError as e:
            ctx.add("Storage", title, SKIP, "Not readable: %s" % e.strerror)
            continue
        speed = sorted(st["speed"])
        median = human(speed[len(speed) // 2]) + "/s" if speed else "?"
        text = "%s read without errors, typically %s" % (human(st["bytes"]),
                                                         median)
        if not st["finished"] and not st["errors"]:
            text += " (time limit, %d%% done)" % (st.get("covered", 0) * 100)
        if st["errors"]:
            ctx.add("Storage", title, CRIT, "%d%s read errors" % (
                len(st["errors"]), "" if st["finished"] else "+"),
                ["First error at %s" % human(st["errors"][0])])
        elif st["slow"] > 5:
            ctx.add("Storage", title, WARN, "%d very slow spots (over 1 s), "
                    "early sign of a failing drive" % st["slow"], [text])
        else:
            ctx.add("Storage", title, OK, text)


# ---------------------------------------------------------------------------
# Test plan
# ---------------------------------------------------------------------------

def guarded(ctx, name, func, *args):
    """Run one test. Ctrl+C skips it, a second Ctrl+C ends the step."""
    try:
        func(ctx, *args)
    except KeyboardInterrupt:
        ctx.add("Session", name, SKIP, "Skipped by user")
        try:
            ui.line(ui.c(" Press Ctrl+C again now to end this step.",
                         "yellow"))
            time.sleep(2)
        except KeyboardInterrupt:
            raise StopAll()
    except StopAll:
        raise
    except Exception as e:  # one broken test must not end the inspection
        ctx.add("Session", name, SKIP, "Internal error: %s: %s"
                % (type(e).__name__, e))


def choose_mode(preset):
    """Return the test mode, or None to skip the automatic tests."""
    if preset:
        return preset
    for key, name, text in (
            ("1", "Minimal", "up to 10 min  - CPU, RAM, drive self-test"),
            ("2", "Standard", "up to 45 min  - longer load, drive samples, "
                              "webcam, Wi-Fi"),
            ("3", "Extended", "overnight     - hours of load, full drive "
                              "read"),
            ("s", "Skip", "no automatic tests")):
        ui.line("  %s %s %s" % (ui.c("[%s]" % key, "cyan"),
                                ui.c("%-9s" % name, "bold"), text))
    a = ui.choose("Your choice [1]:", ("1", "2", "3", "s"), "1")
    return {"1": "minimal", "2": "standard", "3": "extended"}.get(a)


def manual_tests(ctx):
    for name, func in (
            ("Display", test_display), ("Keyboard", test_keyboard),
            ("Touchpad", test_touchpad), ("USB ports", test_usb),
            ("Audio", test_audio), ("Battery under load", test_battery_load)):
        if name.startswith("Battery") and not ctx.batteries:
            continue
        ui.line()
        ui.line(ui.c(" " + name, "bold", "cyan"))
        if ui.yes("Run this test?", default=True):
            guarded(ctx, name, func)
        else:
            ctx.add("Session", name, SKIP, "Skipped by user")


def automatic_tests(ctx):
    """Run all tests of the chosen mode without asking anything."""
    total = ctx.hours * 3600
    cpu, ram, share, wait = {
        "minimal": (120, 120, 0.25, 90),
        "standard": (900, 900, 0.7, 180),
        "extended": (total * 0.25, total * 0.3, 0.85, total * 0.3),
    }[ctx.mode]

    def group(title):
        ui.line()
        ui.line(ui.c(" " + title, "bold", "cyan"))

    ui.line()
    ui.line(ui.c(" Runs without questions, you can leave now. Ctrl+C skips "
                 "the current test.", "dim"))
    if ctx.mode == "extended":
        ui.line(ui.c(" Keep the charger connected and the lid open.",
                     "yellow"))
    began = time.time()
    try:
        # Self-tests run inside the drive, so they can overlap with CPU/RAM.
        guarded(ctx, "Drive self-test", start_selftests,
                "long" if ctx.mode == "extended" else "short")
        group("CPU")
        guarded(ctx, "CPU load test", test_cpu, int(cpu))
        group("RAM")
        guarded(ctx, "RAM test", test_ram, int(ram), share)
        group("Storage")
        # Skipped CPU/RAM tests leave their time to the self-test.
        guarded(ctx, "Drive self-test", finish_selftests,
                cpu + ram + wait - (time.time() - began))
        if ctx.mode == "standard":
            guarded(ctx, "Drive read samples", test_read, 480, False)
        elif ctx.mode == "extended":
            left = max(1800, total - (time.time() - began))
            guarded(ctx, "Full drive read", test_read, left, True)
    finally:
        for d in ctx.smart_jobs.values():
            run(["smartctl", "-X", d["dev"]])
        ctx.smart_jobs = {}
    if ctx.mode != "minimal":
        group("Camera")
        guarded(ctx, "Webcam", test_camera)
        group("Network")
        guarded(ctx, "Wireless", test_wireless)
    group("Kernel log")
    guarded(ctx, "Kernel log", check_kernel_log, "During the tests")


def keep_awake():
    """Block suspend for the duration of the run, if systemd is there."""
    if ui.term == "linux":
        ui.write("\033[9;0]")  # no console blanking
    if not have("systemd-inhibit"):
        return None
    try:
        return subprocess.Popen(
            ["systemd-inhibit", "--what=idle:sleep:handle-lid-switch",
             "--who=SHC", "--why=Hardware test", "sleep", "infinity"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Summary and report
# ---------------------------------------------------------------------------

def verdict(ctx):
    """(level, headline, explanation)"""
    essential = {"CPU load test": "CPU", "RAM test": "RAM"}
    done = set(essential.get(r.name) for r in ctx.results if r.level != SKIP)
    gaps = [v for v in ("CPU", "RAM") if v not in done]
    for d in internal(ctx):
        if not any(r.name == disk_title(d) + " health" and r.level != SKIP
                   for r in ctx.results):
            gaps.append("drive " + d["name"])
    level = ctx.level()
    if level == CRIT:
        head, text = "NOT RECOMMENDED", "Critical problems found."
    elif level == WARN:
        head, text = "NEGOTIATE THE PRICE", "Problems found that cost money " \
            "or reduce the value."
    elif gaps:
        level, head = INFO, "INCOMPLETE"
        text = "No problems found so far, but key tests are missing."
    else:
        level, head = OK, "LOOKS GOOD"
        text = "No significant problems found in the tests performed."
    if gaps:
        text += " Not tested: " + ", ".join(gaps) + "."
    return level, head, text


def heading(title):
    return ["", ui.c("--- %s " % title, "bold", "cyan") +
            ui.c("-" * max(3, 70 - len(title)), "cyan")]


def key_data_lines(ctx):
    lines = heading("Key data")
    spec = {(s, k): v for s, rows in ctx.specs.items() for k, v in rows}

    def row(label, value):
        lines.append("  %-10s %s" % (label, value))

    row("Device", "%s %s" % (spec.get(("System", "Manufacturer"), ""),
                             spec.get(("System", "Model"), "")))
    row("Serial", spec.get(("System", "Serial number"), NOT_REPORTED))
    row("CPU", spec.get(("CPU", "Model"), "?"))
    row("RAM", spec.get(("RAM", "Usable by the system"), "?"))
    for d in internal(ctx):
        row("Drive", spec.get(("Storage", d["name"]), "?"))
    for k, v in ctx.specs.get("Graphics", []):
        if re.match(r"GPU \d+$", k):
            row("GPU", v)
    for b in ctx.batteries:
        if b["health"]:
            row("Battery", "%.0f%% of original capacity" % b["health"])
    return lines


def health_lines(ctx):
    """Key health figures at one glance, normally scattered over the specs."""
    rows = []

    def row(label, value):
        rows.append("  %-30s %s" % (label, value))

    for d in internal(ctx):
        f = d["smart"]
        n = d["name"]
        if not f:
            row(n, "no SMART data")
            continue
        if f.get("used") is not None:
            row(n + " lifetime used", "%d%%" % f["used"])
        if f.get("written"):
            row(n + " data written", human(f["written"]))
        row(n + " reallocated sectors", "%d" % (f.get("reallocated") or 0))
        for key, label in (("pending", "pending sectors"),
                           ("uncorrectable", "uncorrectable errors"),
                           ("media_errors", "media errors")):
            if f.get(key):
                row(n + " " + label, "%d" % f[key])
        if f.get("hours") is not None:
            row(n + " runtime", "%d h" % f["hours"])
        if f.get("temp") is not None:
            row(n + " temperature", "%d C" % f["temp"])
    for b in ctx.batteries:
        if b["health"]:
            row(b["name"] + " health",
                "%.0f%% of original capacity" % b["health"])
        if b["cycles"]:
            row(b["name"] + " cycles", "%d" % b["cycles"])
    if ctx.cpu_stats and ctx.cpu_stats["temps"]:
        row("CPU max. temperature", "%.0f C under load"
            % max(ctx.cpu_stats["temps"]))
    ram = next((r for r in ctx.results if r.name == "RAM test"), None)
    if ram:
        row("RAM test", "no errors" if ram.level != CRIT else ram.text)
    if not rows:
        return []
    return heading("Health indicators") + rows


def result_lines(title, results, all_details=False):
    lines = heading(title)
    for lvl in (CRIT, WARN, INFO, SKIP, OK):
        for r in results:
            if r.level != lvl:
                continue
            lines.append("  %s %s: %s" % (ui.badge(lvl), r.name, r.text))
            if all_details or lvl in (CRIT, WARN):
                lines.extend("           - " + d for d in r.details)
    if not results:
        lines.append("  None")
    return lines


def verdict_lines(ctx):
    level, title, text = verdict(ctx)
    count = collections.Counter(r.level for r in ctx.results)
    return heading("Overall verdict") + [
        "  " + "   ".join("%s %d" % (ui.badge(l), count[l])
                          for l in (OK, INFO, WARN, CRIT, SKIP)), "",
        "  " + ui.c(">>> %s <<<" % title, "bold", UI.LEVEL[level][0]),
        "  " + text]


STAGES = {"hardware": "Hardware information", "warranty": "Serial and warranty",
          "manual": "Manual tests", "automatic": "Automatic tests"}


def stage_results(ctx, stage):
    return [r for r in ctx.results if r.stage == stage]


def report_text(ctx, stage):
    color, ui.color = ui.color, False
    try:
        lines = ["SHC - System Health Checker v%s" % VERSION,
                 "Report: " + STAGES[stage],
                 "Date: " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M")]
        if stage == "automatic":
            lines.append("Mode: %s" % ctx.mode)
        if stage in ("hardware", "warranty"):
            for section, rows in ctx.specs.items():
                lines += heading(section)
                lines.extend("  %-30s %s" % (k, v) for k, v in rows)
        else:
            lines += key_data_lines(ctx) + health_lines(ctx)
        lines += result_lines("Results", stage_results(ctx, stage), True)
        if stage == "automatic":
            lines += result_lines(
                "Problems from the earlier steps",
                [r for r in ctx.results if r.stage != stage and
                 r.level in (CRIT, WARN)])
            lines += verdict_lines(ctx)
    finally:
        ui.color = color
    return "\n".join(lines) + "\n"


def report_json(ctx, stage):
    data = collections.OrderedDict([
        ("version", VERSION), ("report", stage),
        ("date", datetime.datetime.now().isoformat(timespec="seconds"))])
    if stage == "hardware":
        data["specs"] = {s: [{"name": k, "value": v} for k, v in rows]
                         for s, rows in ctx.specs.items()}
    else:
        data["device"] = {k: v for k, v in ctx.specs.get("System", [])}
    data["results"] = [vars(r) for r in stage_results(ctx, stage)]
    if stage == "automatic":
        level, title, text = verdict(ctx)
        data["mode"] = ctx.mode
        data["verdict"] = {"level": level, "title": title, "text": text}
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def redact(text, secrets):
    for s in sorted(secrets, key=len, reverse=True):
        text = text.replace(json.dumps(s, ensure_ascii=False)[1:-1],
                            "[REDACTED]").replace(s, "[REDACTED]")
    return text


VOLATILE = ("overlay", "aufs", "tmpfs", "ramfs", "rootfs", "devtmpfs")


def report_targets(ctx):
    """[(label, directory, partition to mount or None)] on external media."""
    targets = []
    ext = [d for d in ctx.disks if d["external"]]
    for d in ext:
        for p in d["parts"] or [{"name": d["name"], "fs": d["fs"],
                                 "size": d["size"], "label": None}]:
            dev = "/dev/%s" % p["name"]
            title = "%s %s %s %s" % (dev, human(p["size"]), p["fs"] or "",
                                     p["label"] or "")
            where = [m for m in mounts() if m[0] == dev]
            if where:
                if any("rw" in m[3].split(",") for m in where):
                    mp = next(m[1] for m in where if "rw" in m[3].split(","))
                    targets.append((title + " (%s)" % mp, mp, None))
            elif p["fs"] in ("vfat", "exfat", "ntfs", "ext4", "ext3", "ext2",
                             "btrfs", "xfs"):
                targets.append((title + " (will be mounted)", None, dev))
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (here, os.path.expanduser("~")):
        src, _, fs = mount_for(path)
        if any(t[1] == path for t in targets):
            continue
        if fs in VOLATILE:
            targets.append((path + " (RAM only - lost after reboot!)", path,
                            None))
        elif parent_disks(src) & set(d["name"] for d in ext):
            targets.append((path, path, None))
    return targets


def write_report(ctx, stage, folder, hide):
    stem = "shc-%s-" % stage + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    paths = []
    for ext, text in ((".txt", report_text(ctx, stage)),
                      (".json", report_json(ctx, stage))):
        path = os.path.join(folder, stem + ext)
        with open(path, "w", encoding="utf-8") as f:
            f.write(redact(text, ctx.secrets) if hide else text)
            f.flush()
            os.fsync(f.fileno())
        paths.append(path)
    return paths


def save_dialog(ctx, stage):
    ui.line()
    if not ui.yes('Save a report for "%s"?' % STAGES[stage]):
        return
    hide = ctx.redact = ui.yes(
        "Black out serial numbers, MAC addresses and UUIDs?", ctx.redact)
    cwd = os.getcwd()
    cwd_label = cwd + (" (RAM only - lost after reboot!)"
                       if mount_for(cwd)[2] in VOLATILE else "")
    while True:
        # The current directory is the default; do not list it twice.
        targets = [t for t in report_targets(ctx) if t[1] != cwd]
        ui.line(" Where to?")
        ui.line("  %s %s" % (ui.c("[1]", "cyan"), cwd_label))
        for i, (label, _, _) in enumerate(targets, 2):
            ui.line("  %s %s" % (ui.c("[%d]" % i, "cyan"), label))
        ui.line("  %s Other folder" % ui.c("[o]", "cyan"))
        ui.line("  %s Cancel" % ui.c("[c]", "cyan"))
        a = ui.choose("Your choice [1]:", ("1",) + tuple(
            str(i) for i in range(2, len(targets) + 2)) + ("o", "c"), "1")
        if a == "c":
            return
        folder, dev, mounted = None, None, None
        if a in ("1", "o"):
            folder = cwd if a == "1" else os.path.expanduser(
                ui.ask("Folder:"))
            if a == "o" and not os.path.isdir(folder):
                ui.line(ui.c(" Folder does not exist.", "yellow"))
                continue
            owners = parent_disks(mount_for(folder)[0])
            if owners & set(d["name"] for d in internal(ctx)) and not ui.yes(
                    "This folder is on an INTERNAL drive of the tested PC. "
                    "Really write there?"):
                continue
        else:
            _, folder, dev = targets[int(a) - 2]
        try:
            if dev:
                mounted = tempfile.mkdtemp(prefix="shc-mnt-")
                rc, out = run(["mount", dev, mounted], 30)
                if rc:
                    os.rmdir(mounted)
                    mounted = None
                    ui.line(ui.c(" Mount failed: " + last_line(out), "yellow"))
                    continue
                folder = mounted
            paths = write_report(ctx, stage, folder, hide)
            for p in paths:
                ui.line(" %s %s" % (ui.badge(OK), os.path.basename(p)
                                    + " on " + dev if dev else p))
            return
        except OSError as e:
            ui.line(ui.c(" Not writable: %s. Please choose another target."
                         % e.strerror, "yellow"))
        finally:
            if mounted:
                rc, out = run(["umount", mounted], 60)
                if rc:
                    ui.line(ui.c(" Unmount failed, do not unplug the stick "
                                 "yet: " + last_line(out), "yellow"))
                else:
                    os.rmdir(mounted)


# Main program
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(description="SHC - System Health Checker")
    p.add_argument("--mode", choices=("minimal", "standard", "extended"))
    p.add_argument("--hours", type=float, default=8.0,
                   help="time budget for extended mode (default: 8)")
    p.add_argument("--specs-only", action="store_true",
                   help="stop after the hardware information")
    p.add_argument("--warranty", action="store_true",
                   help="only check the serial number online")
    p.add_argument("--unattended", action="store_true",
                   help="ask nothing, skip network setup and manual tests")
    p.add_argument("--output", metavar="DIR",
                   help="write all reports to DIR without asking")
    p.add_argument("--redact", action="store_true",
                   help="with --output: black out serial numbers")
    p.add_argument("--no-anim", action="store_true")
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--ascii", action="store_true")
    p.add_argument("--no-root", action="store_true",
                   help="continue without root (many checks will be missing)")
    p.add_argument("--version", action="version", version=VERSION)
    args = p.parse_args()
    if not 1 <= args.hours <= 72:
        p.error("--hours must be between 1 and 72")
    return args


def ensure_root(args):
    if os.geteuid() == 0:
        return
    if args.no_root:
        ui.line(ui.c(" Running without root: many checks will be missing.",
                     "yellow"))
        return
    if not have("sudo"):
        sys.exit("SHC needs root. Run it as root, or use --no-root.")
    print("SHC needs root rights, restarting with sudo ...")
    os.execvp("sudo", ["sudo", sys.executable, os.path.abspath(__file__)]
              + sys.argv[1:])


def inventory(ctx, show=True):
    for name, func in INVENTORY:
        ui.status(" Reading %s ..." % name)
        guarded(ctx, name, func)
    ui.clear_live()
    if not show:
        return
    lines = []
    for section, rows in ctx.specs.items():
        lines.append("")
        lines.append(ui.c(" " + section, "bold", "cyan"))
        lines.extend("   %s %s" % (ui.c("%-28s" % k, "dim"), v)
                     for k, v in rows)
    for text in lines:
        ui.line(text)


def offer_report(ctx, stage, args):
    """Save the report of one step; problems here never end the program."""
    if args.output:
        try:
            for p in write_report(ctx, stage, args.output, args.redact):
                ui.line(" Report: " + p)
            return
        except OSError as e:
            ui.line(ui.c(" Report could not be written: %s" % e, "red"))
    try:
        save_dialog(ctx, stage)
    except KeyboardInterrupt:
        ui.line(ui.c(" Report not saved.", "yellow"))


def run_stage(ctx, stage, func):
    ctx.stage = stage
    try:
        func(ctx)
    except (StopAll, KeyboardInterrupt):
        ui.line(ui.c(" Step ended early.", "yellow"))


def hardware_check(ctx, args):
    """Read out and judge the hardware: specs and drive health."""
    ui.section("Hardware information")
    run_stage(ctx, "hardware", inventory)
    offer_report(ctx, "hardware", args)


def health_check(ctx, args):
    """Full run: manual and automatic tests."""
    if not ctx.specs:  # the tests need the collected drives and batteries
        run_stage(ctx, "hardware", lambda c: inventory(c, show=False))
    if need_console():
        ui.section("Step 1/2: Manual tests")
        run_stage(ctx, "manual", manual_tests)
        for text in result_lines("Manual test results",
                                 stage_results(ctx, "manual")):
            ui.line(text)
        offer_report(ctx, "manual", args)

    ui.section("Step 2/2: Automatic tests")
    ctx.mode = choose_mode(args.mode)
    if ctx.mode:
        run_stage(ctx, "automatic", automatic_tests)
    ui.section("Summary")
    for text in key_data_lines(ctx) + health_lines(ctx) + \
            result_lines("All results", ctx.results) + verdict_lines(ctx):
        ui.line(text)
    if ctx.mode:
        offer_report(ctx, "automatic", args)
    ui.line()


def choose_vendor():
    """Let the user pick a supported manufacturer. None means back."""
    keys = list(WARRANTY_VENDORS)
    ui.line()
    for i, key in enumerate(keys, 1):
        ui.line("  %s %s" % (ui.c("[%d]" % i, "cyan"),
                             WARRANTY_VENDORS[key]))
    ui.line("  %s Back" % ui.c("[b]", "cyan"))
    a = ui.choose("Manufacturer [%s]:" % WARRANTY_VENDORS[keys[0]],
                  tuple(str(i) for i in range(1, len(keys) + 1)) + ("b",),
                  "1")
    return keys[int(a) - 1] if a != "b" else None


def warranty_menu(ctx):
    """Ask how to identify the device, then run the online lookup."""
    if not ctx.system_vendor:  # standalone run, without the inventory
        ctx.system_vendor = dmi("sys_vendor") or ""
        ctx.system_serial = dmi("product_serial") or ""
        ctx.system_model = dmi("product_name") or ""
    if not ui.interactive:
        check_warranty(ctx)  # unattended: firmware data only
        return
    while True:
        hint = ("serial %s, %s" % (ctx.system_serial, ctx.system_vendor)
                if ctx.system_serial else "no serial in the firmware")
        ui.line()
        ui.line("  %s Auto detection (%s)" % (ui.c("[1]", "cyan"), hint))
        ui.line("  %s Manual entry" % ui.c("[2]", "cyan"))
        a = ui.choose("Your choice [1]:", ("1", "2"), "1")
        if a == "1":
            if ctx.system_serial:
                check_warranty(ctx)
                return
            ui.line(ui.c(" The firmware has no usable serial number.",
                         "yellow"))
        else:
            vendor = choose_vendor()
            if not vendor:
                continue
            sn = normalize_serial(ui.ask("Serial number:"))
            if not sn or not 4 <= len(sn) <= 12:
                ui.line(ui.c(" That is not a usable serial number.",
                             "yellow"))
                continue
            ctx.system_vendor = WARRANTY_VENDORS[vendor]
            ctx.system_serial = sn
            check_warranty(ctx)
            return


def warranty_check(ctx, args):
    """Standalone serial and warranty lookup."""
    run_stage(ctx, "warranty", warranty_menu)
    offer_report(ctx, "warranty", args)
    ui.line()


def main_menu(ctx, missing, args):
    while True:
        ui.section("Main menu")
        ui.line("  %s Network setup" % ui.c("[n]", "cyan"))
        ui.line("  %s Hardware information" % ui.c("[h]", "cyan"))
        ui.line("  %s System health check" % ui.c("[s]", "cyan"))
        ui.line("  %s Check serial and warranty" % ui.c("[w]", "cyan"))
        ui.line("  %s Quit" % ui.c("[q]", "cyan"))
        a = ui.choose("Your choice [s]:", ("n", "h", "s", "w", "q"), "s")
        if a == "q":
            return
        if a == "n":
            try:
                network_setup(missing)
            except KeyboardInterrupt:
                ui.line(ui.c(" Cancelled.", "yellow"))
        elif a == "h":
            hardware_check(ctx, args)
        elif a == "s":
            health_check(ctx, args)
        else:
            warranty_check(ctx, args)


def main():
    args = parse_args()
    if not sys.platform.startswith("linux"):
        sys.exit("SHC runs on Linux only.")
    os.environ["PATH"] = os.environ.get("PATH", "") + \
        ":/usr/local/sbin:/usr/sbin:/sbin:/usr/bin:/bin"
    ui.color = ui.color and not args.no_color
    ui.anim = ui.anim and not args.no_anim and ui.color
    ui.unicode = ui.unicode and not args.ascii
    ui.interactive = ui.interactive and not args.unattended
    ensure_root(args)

    awake = None
    try:
        ui.banner()
        missing = tool_check()
        ctx = Context(args.hours)
        awake = keep_awake()

        if args.warranty:
            warranty_check(ctx, args)
        elif not ui.interactive:
            hardware_check(ctx, args)
            if not args.specs_only:
                health_check(ctx, args)
        else:
            main_menu(ctx, missing, args)
        return {CRIT: 2, WARN: 1}.get(ctx.level(), 0)
    except KeyboardInterrupt:
        ui.line("\n Bye.")
        return 130
    except OSError as e:
        ui.line(ui.c(" Error: %s" % e, "red"))
        return 3
    finally:
        if awake:
            kill_group(awake)
        if ui.color:
            ui.write("\033[0m\033[?25h")


if __name__ == "__main__":
    sys.exit(main())
