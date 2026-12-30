# SHC - System Health Checker

```
 ███████╗██╗  ██╗ ██████╗
 ██╔════╝██║  ██║██╔════╝
 ███████╗███████║██║
 ╚════██║██╔══██║██║
 ███████╗██║  ██║╚██████╗
 ╚══════╝╚═╝  ╚═╝ ╚═════╝
```

SHC inspects a used PC or notebook before you buy it. You boot a Linux live
system from a USB stick on the seller's machine, run the script, and get the
hardware read out, tested and judged in plain words.

**Internal drives are only read, never written to.**

## Requirements

- A Linux live system (Debian, Ubuntu, Grml, SystemRescue, ...) booted from USB
- Python 3.7 or newer - nothing else. The script needs no third-party
  packages and works offline.

## Quick start

```bash
wget -O shc.py https://raw.githubusercontent.com/MaKra/SHC-System-Health-Checker/main/shc.py
sudo python3 shc.py
```

Or just copy `shc.py` onto the stick beforehand - it is a single file.

## How a run looks

After the tool check, the main menu offers:

| Choice | What happens |
|--------|--------------|
| `[n]` Network setup | Connect via Wi-Fi or Ethernet (DHCP), install missing tools |
| `[h]` Hardware information | Model, serials, CPU, RAM modules, drives with SMART, battery, display, sensors |
| `[s]` System health check | The two-step run below |
| `[w]` Check serial and warranty | Online lookup at the manufacturer (Lenovo so far): registered model, production and ship date, warranty status, full shipped configuration. The serial comes from auto detection or manual entry |
| `[q]` Quit | Leave the program |

The health check runs in two steps:

| Step | What happens |
|------|--------------|
| 1. Manual tests | Display colors, keyboard, touchpad, USB ports, audio, battery under load - each one can be skipped |
| 2. Automatic tests | Runs without questions: CPU load, RAM, drive self-test, read test, webcam, Wi-Fi |

After the hardware, manual, automatic and warranty steps you can save a report.

## Serial and warranty check

For Lenovo devices, SHC asks the manufacturer's websites what a serial
number is registered as: model and machine type, build and ship date, the
country it was shipped to, warranty dates and type, an active service
contract and the complete shipped configuration. The serial comes from the
firmware, or you type it in - handy for checking the sticker on the case.
SHC flags a serial unknown to Lenovo, a model that does not match the
hardware, and drives that have apparently run longer than the device has
existed.

## Test modes (step 2)

| Mode | Duration | What it does |
|------|----------|--------------|
| Minimal | up to 10 min | 2 min CPU load, short RAM test, short drive self-test |
| Standard | up to 45 min | 15 min CPU load, longer RAM test, drive read samples, webcam, Wi-Fi |
| Extended | overnight | Hours of CPU/RAM load, long drive self-test, full drive read |

## Reports

Every report is written as text and JSON, named like this:

```
shc-hardware-20260712-142233.txt
shc-manual-20260712-143001.txt
shc-warranty-20260712-144512.txt
shc-automatic-20260712-150845.txt
```

The last one also contains the overall verdict - LOOKS GOOD, INCOMPLETE,
NEGOTIATE THE PRICE or NOT RECOMMENDED - with the reasons behind it.
Serial numbers, MAC addresses and UUIDs can be blacked out on request.

## Safety

- Internal drives are opened read-only. The only writes are the reports,
  and only where you tell SHC to put them.
- Load tests stop on their own if the machine gets dangerously hot.

## Command line options

| Option | Effect |
|--------|--------|
| `--mode minimal/standard/extended` | Skip the mode question |
| `--specs-only` | Stop after the hardware information |
| `--warranty` | Only check the serial number online |
| `--unattended` | Ask nothing, skip network setup and manual tests |
| `--output DIR` | Write all reports to DIR without asking |
| `--redact` | Black out serial numbers (with `--output`) |
| `--hours N` | Time budget for extended mode (default 8) |
| `--no-color`, `--no-anim`, `--ascii` | Plainer output for odd terminals |
| `--no-root` | Run without root (many checks will be missing) |

Ctrl+C skips the current test. Pressing it twice ends the current step.

## Optional tools

SHC uses these if installed and offers to install them while online:
`smartmontools`, `dmidecode`, `memtester`, `stress-ng`, `alsa-utils`,
`v4l-utils`, `hdparm`, `nvme-cli`, `pciutils`, `usbutils`. A missing tool
only disables its own test - everything else still runs. Debian live
"standard" images already ship most of them.

## Limits worth knowing

- A RAM test from inside a running system cannot cover all memory. For a
  full check, boot Memtest86+.
- Reading a large hard disk completely takes hours - that is what extended
  mode is for.
- BIOS passwords, company locks (MDM/Autopilot) and theft locks cannot be
  reliably detected. Check those by hand.
- Minimal live systems may lack Wi-Fi drivers or firmware. The network
  setup then names the chip, the kernel error and the missing package;
  official Debian live images carry the firmware already.

MIT license - see [LICENSE](LICENSE).
