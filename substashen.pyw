"""Substashen: an always-on-top instrument panel for two RTX 5080s and the MSI PSU's 12V-2x6 pin currents.
Data comes from MSI Afterburner's shared memory (GPU graphs + PSU plugin enabled in Settings > Monitoring).

Protection
  * any 12V-2x6 pin over 8 A (twice in a row, or once over 10 A), or the PSU's own Safeguard+ alarm:
    closes every program on the NVIDIA GPUs (again every 3 s while the fault lasts), sounds a warning
    and covers every monitor with a flashing alert until acknowledged
  * PSU +12V output outside 11.6-12.6 V for 3 fresh samples: warning and cover, nothing closed
  * no fresh pin data for 30 s (Afterburner closed or hung, PSU plugin off or frozen): warning and cover once

Run:  pythonw substashen.pyw
      python substashen.pyw --selftest     check the rules and the Afterburner name mapping
      python substashen.pyw --demo         fake data (--demo-fault adds an 8.4 A pin; demo never closes programs)
Drag to move (remembered). TEST rings the alarm, DATA lists every reading, X closes (asks first).
"""
import array, collections, ctypes, datetime, gc, json, math, os, re, struct, subprocess, sys, tempfile, threading, time
import traceback, wave, winsound
from bisect import bisect_left
import tkinter as tk
import tkinter.font as tkfont

APP = "Substashen"
PIN_MAX_A, PIN_WARN_A, PIN_HARD_A, PIN_SANE_A = 8.0, 6.0, 10.0, 30.0  # limit / amber / alert on one sample / implausible
PIN_GARBAGE_A = 1000.0  # at or above this a pin reading is a broken sensor value; 30-1000 A still counts as a fault
V_MIN, V_MAX = 11.6, 12.6  # checked on the PSU's +12V output (Afterburner has no GPU-side 12 V input reading)
GPU_TDP_W = 360            # RTX 5080 default power limit (colour thresholds, tooltip)
# Afterburner updates once a second, but slips to 6-9 s while the CPU is at 100 %: slower than 15 s means it stopped
SLOW_S, STALE_S, FROZEN_S, OFFLINE_ALERT_S, STARTUP_GRACE_S = 5, 15, 8, 30, 120
FROZEN_SAMPLES = 4  # frozen: this many updates in a row repeat every pin exactly; real pins jitter under load
SNOOZE_S, KILL_EVERY_S, TRACE_EVERY_S = 60, 3, 3
PIN_RE = re.compile(r"\bpin", re.I)
CONNECTOR_PIN_RE = re.compile(r"\+?12V-2x6_([12])\s+Pin\s*([1-6])(?:\s+Current)?", re.I)
def usable(val): return math.isfinite(val) and abs(val) <= 1e30  # NaN/inf, or FLT_MAX = Afterburner's "no data"
GPU_RE = re.compile(r"GPU \[#(\d+)\]: NVIDIA")
ALARM_TEXT = {1: "pin over its limit", 2: "pins out of balance", 3: "over 18 A"}  # PSU GPU Safeguard+ status codes
SAFE_DIRS = (os.environ.get("SystemRoot", r"C:\Windows").lower().rstrip("\\") + "\\",)  # not C:\Windows.old
SAFE_EXE = {"msiafterburner.exe", "rtss.exe"}
HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE, LOG_FILE, ICON_FILE = (os.path.join(HERE, n) for n in ("settings.json", "substashen.log", "substashen.ico"))
ZOOM_MIN, ZOOM_MAX = 0.8, 2.0  # below 0.8 the smallest text drops under 10 px
NOWIN = 0x08000000  # CREATE_NO_WINDOW for child processes
DEMO = DEMO_FAULT = False

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # crisp text on scaled displays
except Exception:
    pass
for _f in os.listdir(os.path.join(HERE, "fonts")) if os.path.isdir(os.path.join(HERE, "fonts")) else []:
    if _f.endswith(".ttf"):  # IBM Plex (Google Fonts, OFL), registered for this process only
        ctypes.windll.gdi32.AddFontResourceExW(os.path.join(HERE, "fonts", _f), 0x10, 0)


def log(msg):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1 << 20:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except OSError:
        pass


# ---------- MSI Afterburner shared memory (MAHM v2) ----------
k32 = ctypes.windll.kernel32
k32.OpenFileMappingW.restype = ctypes.c_void_p
k32.MapViewOfFile.restype = ctypes.c_void_p
k32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_size_t]
k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
k32.VirtualQuery.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
k32.OpenProcess.restype = ctypes.c_void_p
k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
k32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p,
                                         ctypes.POINTER(ctypes.c_ulong)]
k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p), ("AllocationProtect", ctypes.c_ulong),
                ("PartitionId", ctypes.c_ushort), ("RegionSize", ctypes.c_size_t), ("State", ctypes.c_ulong),
                ("Protect", ctypes.c_ulong), ("Type", ctypes.c_ulong)]


_map = None  # (handle, view, size)
MAHM_NAME = "MAHMSharedMemory"

PSU_MAP = {"PSU 12V current": "+12V Current", "PSU 5V current": "+5V Current", "PSU 3.3V current": "+3.3V Current",
           "PSU power": "PSU Power Out", "PSU efficiency": "PSU Efficiency", "PSU temperature": "PSU Temperature",
           "PSU fan speed": "PSU Fan", "PSU 12V voltage": "+12V", "PSU 5V voltage": "+5V", "PSU 3.3V voltage": "+3.3V"}
GPU_MAP = {"temperature": "GPU Temperature", "usage": "GPU Core Load", "fb usage": "GPU Memory Controller Load",
           "memory usage": "GPU Memory Allocated", "core clock": "GPU Clock", "memory clock": "GPU Memory Clock",
           "voltage": "GPU Voltage",
           "power": "GPU Power", "power percent": "GPU Power %", "fan speed": "GPU Fan %", "fan tachometer": "GPU Fan1",
           "fan tachometer 2": "GPU Fan2", "bus usage": "GPU Bus Load"}
BRANDS = {"1028": "Dell", "1462": "MSI", "1043": "ASUS", "3842": "EVGA", "1458": "Gigabyte", "19da": "Zotac",
          "10de": "NVIDIA", "1569": "Palit", "196e": "PNY"}


def _s(b):
    return b.split(b"\0")[0].decode("latin1")


def _unmap():
    global _map, _layout
    _layout = None
    if _map:
        k32.UnmapViewOfFile(_map[1])
        k32.CloseHandle(_map[0])
    _map = None


def read_afterburner():
    """Returns (normalised readings, seconds since Afterburner last updated), or None if Afterburner isn't there."""
    global _map
    if _map is None:
        h = k32.OpenFileMappingW(4, False, MAHM_NAME)
        if not h:
            return None
        view = k32.MapViewOfFile(h, 4, 0, 0, 0)
        mbi = _MBI()
        if not view or not k32.VirtualQuery(view, ctypes.byref(mbi), ctypes.sizeof(mbi)):
            if view:
                k32.UnmapViewOfFile(view)
            k32.CloseHandle(h)
            return None
        _map = (h, view, mbi.RegionSize)
    h, view, size = _map
    sig, _ver, hs, n, es, t, ng, gs = struct.unpack("<IIIIIiII", ctypes.string_at(view, 32))
    total = hs + n * es + ng * gs
    if sig != 0x4D41484D or es < 1320 or gs < 1304 or n > 4096 or ng > 64 or total > size:
        _unmap()  # 'MAHM' gone (Afterburner wrote 0xDEAD on exit) or header mid-rewrite: never read past the view
        return None
    global _layout, _names_logged
    key = (hs, n, es, ng, gs)
    # rebuild on a new header, a renamed/moved sensor, or while incomplete (Afterburner may still be filling names in)
    if _layout is None or _layout[0] != key or not _layout[2] or any(ctypes.string_at(view + b, len(raw)) != raw
                                                                     for b, raw, *_ in _layout[1]):
        # map the sensors we use once; every read re-checks their names, so a reordered list is re-mapped
        m = ctypes.string_at(view, total)
        if not _names_logged:  # once per process: the raw names, so a reading the panel misses can be tracked down
            _names_logged = True
            log("MAHM sensors: " + ", ".join(_s(m[b:b + 260]) for b in (hs + i * es for i in range(n))))
        nv = nvidia_cards([(_s(m[b:b + 260]), _s(m[b + 520:b + 780])) for b in (hs + n * es + j * gs for j in range(ng))])
        rows = []
        for i in range(n):
            b = hs + i * es
            raw = m[b:b + 260].split(b"\0")[0] + b"\0"
            meta = classify(raw[:-1].decode("latin1"), _s(m[b + 260:b + 520]), struct.unpack_from("<I", m, b + 1316)[0], nv)
            if meta:
                rows.append((b, raw, *meta))
        complete = sum(1 for r in rows if "Pin" in r[3]) >= 12 and len({r[2] for r in rows if r[2] != "MSI PSU"}) >= 2
        _layout = (key, rows, complete)
    out = []
    for b, _raw, sensor, label, unit in _layout[1]:
        val = ctypes.c_float.from_address(view + b + 1300).value  # read just the value, in place
        if usable(val):
            out.append((sensor, label, val, unit))
    age = time.time() - t
    if age > STALE_S:  # hung, or crashed without writing 0xDEAD: let go, so this app never keeps a dead copy of the
        _unmap()       # memory alive (a restarted Afterburner gets a fresh one); it is opened again on the next read
    return out, age, t


_layout = None  # (header key, [(entry offset, name bytes, sensor, label, unit)], complete)
_names_logged = False  # one dump of Afterburner's raw sensor names per process, for tracking down readings


def nvidia_cards(gpus):
    """Afterburner GPU index -> panel sensor name. Renumbered #0, #1 over NVIDIA cards only (skips the iGPU)."""
    nv = {}
    for j, (gid, dev) in enumerate(gpus):
        if "VEN_10DE" in gid.upper():
            sub = re.search(r"SUBSYS_[0-9A-F]{4}([0-9A-F]{4})", gid.upper())
            nv[j] = f"GPU [#{len(nv)}]: {dev}: {BRANDS.get(sub.group(1).lower(), '') if sub else ''}"
    return nv


_kept_volt_logged = set()  # voltage sensors kept under their own name: logged once, not per re-classify


def classify(name, unit, gpu, nv):
    """Afterburner name -> (sensor, label, unit) the panel uses, or None for sensors it ignores."""
    if name.startswith("PSU "):
        pin = re.fullmatch(r"PSU 12VHPWR(\d)_(\d) current", name)
        alarm = re.fullmatch(r"PSU 12VHPWR(\d) alarm", name)
        label = (f"+12V-2x6_{pin.group(1)} Pin{pin.group(2)} Current" if pin
                 else f"12V-2x6_{alarm.group(1)} Alarm" if alarm else PSU_MAP.get(name, name))
        return "MSI PSU", label, "A" if pin else unit
    if gpu in nv:
        stripped = re.sub(r"^GPU\d*\s+", "", name)
        if name.startswith("GPU") or stripped.lower() == "voltage":  # Afterburner calls it "GPU Voltage" or plain "Voltage"
            return nv[gpu], GPU_MAP.get(stripped.lower(), name), unit
        if "volt" in name.lower():  # a voltage sensor under some other name: keep it so the panel can show it
            if name not in _kept_volt_logged:  # an incomplete layout re-classifies every second: log each name once
                _kept_volt_logged.add(name)
                log(f"voltage sensor kept under its own name: {name!r}")
            return nv[gpu], name, unit
    return None


def read_oc():
    """Afterburner's applied settings per NVIDIA card, {"0": {"power": %, "core": MHz, "mem": MHz, "temp": C}}.
    Read-only view of its control memory (MACMSharedMemory, SDK v2.0); a field is None if the card doesn't expose it."""
    if DEMO:
        return {g: {"power": 75, "core": -502, "mem": 0, "temp": None, "bus": b} for g, b in (("0", 1), ("1", 3))}
    h = k32.OpenFileMappingW(4, False, "MACMSharedMemory")  # FILE_MAP_READ: this view can never write a setting
    if not h:
        return {}
    view = k32.MapViewOfFile(h, 4, 0, 0, 0)
    try:
        mbi = _MBI()
        if not view or not k32.VirtualQuery(view, ctypes.byref(mbi), ctypes.sizeof(mbi)):
            return {}
        sig, _ver, hs, n, es = struct.unpack("<5I", ctypes.string_at(view, 20))
        if sig != 0x4D41434D or es < 600 or n > 64 or hs + n * es > mbi.RegionSize:
            return {}
        m = ctypes.string_at(view + hs, n * es)
    finally:
        if view:
            k32.UnmapViewOfFile(view)
        k32.CloseHandle(h)
    return parse_oc(m, n, es)


def parse_oc(m, n, es):
    out, nv = {}, 0
    for j in range(n):
        b = j * es
        if "VEN_10DE" not in _s(m[b + es - 260:b + es]).upper():
            continue  # numbered over NVIDIA cards only, the same way nvidia_cards() does
        d = struct.unpack_from("<69i", m, b)  # DWORD/LONG fields of MACM_SHARED_MEMORY_GPU_ENTRY
        fl = d[0] & 0xFFFFFFFF
        bus = re.search(r"BUS_(\d+)", _s(m[b + es - 260:b + es]).upper())
        out[str(nv)] = {"power": d[43] if fl & 0x400 else None, "core": round(d[47] / 1000) if fl & 0x800 else None,
                        "mem": round(d[51] / 1000) if fl & 0x1000 else None, "temp": d[55] if fl & 0x2000 else None,
                       "bus": int(bus.group(1)) if bus else None}
        nv += 1
    return out


class _TS(ctypes.Structure):  # NV_GPU_THERMAL_SENSORS v2 (undocumented NVAPI query, values in 1/256 degC)
    _fields_ = [("version", ctypes.c_uint32), ("mask", ctypes.c_uint32), ("res", ctypes.c_int32 * 8),
                ("t", ctypes.c_int32 * 32)]


_nvapi, _nvapi_empty = None, 0
_nv_volt_fn, _nv_by_bus = None, {}  # client-rails query fn and PCI-bus handles, shared with mem_temps()


def mem_temps():
    """{PCI bus: GDDR7 temperature} per NVIDIA card from NVAPI's thermal sensors. A read-only query; nothing here
    can change a setting. shortcut: sensor 2 is memory on RTX 50 (NVIDIA dropped hotspot there); older cards differ."""
    global _nvapi, _nvapi_empty, _nv_by_bus
    if DEMO:
        return {1: 52.0, 3: 55.0}
    try:
        if _nvapi is None:
            _nvapi = False  # one attempt: no driver API means no memory temperature, never a retry loop
            qi = ctypes.WinDLL("nvapi64.dll").nvapi_QueryInterface
            qi.restype, qi.argtypes = ctypes.c_void_p, [ctypes.c_uint32]

            def fn(i, *args):
                p = qi(i)
                if not p:
                    raise OSError(f"nvapi {i:#x} missing")
                return ctypes.CFUNCTYPE(ctypes.c_int, *args)(p)
            if fn(0x0150E828)() != 0:  # NvAPI_Initialize
                return {}
            hs, n = (ctypes.c_void_p * 64)(), ctypes.c_uint32()
            if fn(0xE5AC921F, ctypes.c_void_p, ctypes.c_void_p)(ctypes.byref(hs), ctypes.byref(n)) != 0:
                return {}
            get_bus = fn(0x1BE0B8E5, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
            by_bus = {}
            for k in range(min(n.value, 64)):
                b = ctypes.c_uint32()
                if get_bus(hs[k], ctypes.byref(b)) == 0:
                    by_bus[b.value] = hs[k]
            _nv_by_bus = dict(by_bus)  # core_voltages() matches its readings to cards by the same buses
            _nvapi = (fn(0x65FE3AAD, ctypes.c_void_p, ctypes.POINTER(_TS)), by_bus)
        if not _nvapi:
            return {}
        get, by_bus = _nvapi
        out = {}
        for bus, h in by_bus.items():
            s = _TS(version=ctypes.sizeof(_TS) | 2 << 16, mask=0b111)
            if get(h, ctypes.byref(s)) == 0 and 0 < s.t[2] / 256 < 150:  # 255 = no sensor
                out[bus] = s.t[2] / 256
        # every read failing for ~60 s (12 polls) means the handles went stale in a driver reset: enumerate again
        _nvapi_empty = 0 if out or not by_bus else _nvapi_empty + 1
        if _nvapi_empty and _nvapi_empty % 12 == 0:
            if _nvapi_empty == 12:  # logged once per outage, not once a minute
                log("NVAPI handles stale; re-enumerating")
            _nvapi = None
        return out
    except Exception:
        log("memory temperature unavailable:\n" + traceback.format_exc())
        _nvapi = False
        return {}


def core_voltages():
    """{PCI bus: core voltage in mV} per NVIDIA card from NVAPI's client-rails status (undocumented query,
    read-only). Afterburner's monitoring memory carries no voltage sensor for these cards, so this is the source."""
    global _nv_volt_fn
    try:
        if not _nv_by_bus:  # mem_temps() on the same tick enumerates the handles; nothing to match against yet
            return {}
        if _nv_volt_fn is None:
            _nv_volt_fn = False
            qi = ctypes.WinDLL("nvapi64.dll").nvapi_QueryInterface
            qi.restype, qi.argtypes = ctypes.c_void_p, [ctypes.c_uint32]
            p = qi(0x465F9BCF)  # ClientVoltRailsGetStatus: versioned struct, current voltage in µV at +0x28
            if not p:
                raise OSError("nvapi 0x465f9bcf missing")
            _nv_volt_fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p)(p)
        if _nv_volt_fn is False:  # query missing on this driver: stay quiet instead of failing every tick
            return {}
        out = {}
        buf = ctypes.create_string_buffer(0x4C)
        struct.pack_into("<I", buf, 0, 1 << 16 | 0x4C)
        for bus, h in _nv_by_bus.items():
            if _nv_volt_fn(h, buf) == 0:
                mv = struct.unpack_from("<I", buf, 0x28)[0] / 1000
                if 300 < mv < 2000:  # outside this window the query is dead, not a reading
                    out[bus] = mv
        return out
    except Exception:
        log("core voltage unavailable:\n" + traceback.format_exc())
        _nv_volt_fn = False
        return {}


def demo_readings():
    t, r = time.time(), []
    for g, brand, base in ((0, "Dell", 62), (1, "MSI", 38)):
        s = f"GPU [#{g}]: NVIDIA GeForce RTX 5080: {brand}"
        ld = max(0.0, base + 25 * math.sin(t / 9 + g) + 8 * math.sin(t / 2.3))
        r += [(s, "GPU Temperature", 38 + ld / 3, "\xb0C"), (s, "GPU Core Load", ld, "%"),
              (s, "GPU Memory Controller Load", ld / 2, "%"), (s, "GPU Memory Allocated", 6200, "MB"),
              (s, "GPU Clock", 2600 + ld, "MHz"), (s, "GPU Memory Clock", 15001, "MHz"), (s, "GPU Voltage", 760 + ld / 5, "mV"),
              (s, "GPU Power", ld * 3.2, "W"),
              (s, "GPU Power %", ld * 0.9, "%"), (s, "GPU Fan %", 30 + ld / 3, "%"), (s, "GPU Fan1", 900 + ld * 10, "RPM"),
              (s, "GPU Fan2", 860 + ld * 10, "RPM"), (s, "GPU1 power limit", 1.0 if ld > 80 else 0.0, ""),
              (s, "GPU1 voltage limit", 0.0, "")]
    psu = "MSI PSU"
    r += [(psu, "PSU Temperature", 39, "\xb0C"), (psu, "PSU Fan", 620, "RPM"),
          (psu, "+12V", 12.09, "V"), (psu, "+5V", 5.05, "V"), (psu, "+3.3V", 3.33, "V"),
          (psu, "+12V Current", 41, "A"), (psu, "+5V Current", 2.9, "A"), (psu, "+3.3V Current", 2.6, "A"),
          (psu, "PSU Power Out", 520, "W"), (psu, "PSU Efficiency", 91.5, "%"),
          (psu, "12V-2x6_1 Alarm", 0, ""), (psu, "12V-2x6_2 Alarm", 0, "")]
    for c in (1, 2):
        for p in range(1, 7):
            v = 8.4 if DEMO_FAULT and (c, p) == (1, 4) else 4.6 + 1.6 * math.sin(t / 3 + p * 1.7 + c)
            r.append((psu, f"+12V-2x6_{c} Pin{p} Current", v, "A"))
    return r, 0.0, time.time()


# ---------- rules ----------
def pin_name(label):
    m = re.search(r"_(\d+)\s*pin\s*(\d+)", label, re.I)
    return f"Cable {m.group(1)}, pin {m.group(2)}" if m else label


def check(readings):
    """One sample -> list of fault dicts (pin faults first). Debouncing happens in App.evaluate."""
    faults = []
    for sensor, label, val, unit in readings:
        if not math.isfinite(val):  # defence in depth: one bad float must never stop the rules running
            continue
        if sensor == "MSI PSU" and label == "+12V" and unit == "V" and usable(val) and not (V_MIN <= val <= V_MAX):
            faults.append({"kind": "volt", "title": "12 V rail out of range", "where": "PSU +12V output",
                           "val": val, "unit": "V", "limit": f"{V_MIN}-{V_MAX} V"})
        if sensor == "MSI PSU" and unit == "A" and CONNECTOR_PIN_RE.fullmatch(label) and PIN_MAX_A < val < PIN_GARBAGE_A:
            faults.append({"kind": "pin", "title": "12V-2x6 overcurrent", "where": pin_name(label),
                           "hard": PIN_HARD_A < val < PIN_SANE_A,
                           "val": val, "unit": "A", "limit": f"{PIN_MAX_A:.1f} A per pin"})
        alarm = re.fullmatch(r"12V-2x6_([12]) Alarm", label) if sensor == "MSI PSU" else None
        if alarm and val:
            faults.append({"kind": "pin", "title": "PSU Safeguard+ alarm", "where": f"Cable {alarm.group(1)}",
                           "hard": True, "show": "ALARM", "val": val, "unit": "",
                           "limit": f"PSU reports {ALARM_TEXT.get(int(val), f'status {int(val)}')}"})
    faults.sort(key=lambda f: f["kind"] != "pin")
    return faults


def valid_pin_count(readings):
    return len({pin.groups() for sensor, label, val, unit in readings
                if sensor == "MSI PSU" and unit == "A" and 0 <= val < PIN_GARBAGE_A
                and (pin := CONNECTOR_PIN_RE.fullmatch(label))})


def has_rail_reading(readings):
    return any(s == "MSI PSU" and l == "+12V" and u == "V" and usable(v) for s, l, v, u in readings)


def coverage(readings, age):
    """None when the pin protection has what it needs, else a short reason."""
    if age > STALE_S:
        return f"Afterburner stopped updating {age:.0f} s ago"
    if age < -STALE_S:
        return "Afterburner timestamp is ahead of the system clock"
    pins = valid_pin_count(readings)
    if pins < 12:
        return f"only {pins} of 12 pin readings" if pins else "no PSU pin readings"
    if not has_rail_reading(readings):
        return "no PSU 12 V reading"
    return None


def fault_value(f):
    return f.get("show") or f"{f['val']:.2f} {f['unit']}"


VIEWS = ("full", "standard")
SEVERITY = {"test": 0, "offline": 1, "volt": 2, "pin": 3}  # a test never outranks or snoozes a real fault

# Warn-only rules: amber WARNING + incident log, never close anything. Thresholds are starting points to tune
# against incidents.log; the 8 A pin rule above stays the only one that closes programs.
IMB_SPREAD_A, IMB_MIN_TOTAL_A, IMB_HOLD_S = 4.0, 15.0, 5  # one cable's pins far apart under real load
CAP_MARGIN_W, CAP_HOLD_S = 20, 30                          # card above its power cap (settings "power_cap_w")
LIMIT_SLACK_PCT, LIMIT_HOLD_S = 3, 60  # Afterburner's applied limit above that cap: profile not applied (e.g. after boot)
HEAT_RMS_A, HEAT_TAU_S = 7.0, 120                          # a pin carrying a lot for minutes, not just a spike
INCIDENT_FILE = os.path.join(HERE, "incidents.log")
DAY_FILE = os.path.join(HERE, "day.json")  # today's peaks and counts, kept across a relaunch
DAY_SAVE_S = 300  # also written this often while running, so a shutdown loses a few minutes, not the day


def parse_cap(v):
    """settings "power_cap_w" is hand-edited: text, NaN, Infinity, 0 or a negative value falls back to 270 W."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 270.0
    return v if math.isfinite(v) and v > 0 else 270.0


def advisory_checks(pins, gpu_power, cap_w, mem, now, dt, limits=None):
    """Warn-only rules. `mem` keeps timers and running averages between calls. Returns {key: short message}."""
    active = {}
    for n, vals in pins.items():
        vals = [(pin, a) for pin, a in vals if 0 <= a < PIN_SANE_A]  # garbage readings are the 8 A rule's business
        amps = [a for _, a in vals]
        k = f"imb{n}"
        if len(amps) >= 2 and sum(amps) >= IMB_MIN_TOTAL_A and max(amps) - min(amps) >= IMB_SPREAD_A:
            mem.setdefault(k, now)
            if now - mem[k] >= IMB_HOLD_S:
                active[k] = f"Cable {n} uneven: pins differ by {max(amps) - min(amps):.1f} A"
        else:
            mem.pop(k, None)
        for pin, a in vals:  # exponential average of I^2: heat in a contact goes with current squared
            k = f"heat{n}_{pin}"
            mem[k] = mem.get(k, 0.0) + (a * a - mem.get(k, 0.0)) * min(1.0, dt / HEAT_TAU_S)  # builds up from 0
            rms, on = mem[k] ** 0.5, f"on{k}"
            if rms >= HEAT_RMS_A or (mem.get(on) and rms >= HEAT_RMS_A - 0.5):  # 0.5 A exit band: no flapping
                mem[on] = True
                active[k] = f"Cable {n} pin {pin} hot: {rms:.1f} A sustained"
            else:
                mem.pop(on, None)
    for g, w in gpu_power.items():
        k = f"cap{g}"
        if w is not None and w > cap_w + CAP_MARGIN_W:
            mem.setdefault(k, now)
            if now - mem[k] >= CAP_HOLD_S:
                active[k] = f"GPU{g} {w:.0f} W, over your {cap_w:.0f} W cap"
        else:
            mem.pop(k, None)
    want = cap_w / GPU_TDP_W * 100  # 270 W of 360 W = 75 %
    for g, pct in (limits or {}).items():  # warns before any load, unlike the cap rule above
        k = f"lim{g}"
        if pct is not None and pct > want + LIMIT_SLACK_PCT:
            mem.setdefault(k, now)
            if now - mem[k] >= LIMIT_HOLD_S:
                active[k] = f"GPU{g} power limit {pct}%, expected {want:.0f}%: re-apply your Afterburner profile"
        else:
            mem.pop(k, None)
    return active


def incident(kind, text, snap=""):
    """One line per event in incidents.log, so what happened while you were away can be read later."""
    if DEMO:
        return
    try:
        if os.path.exists(INCIDENT_FILE) and os.path.getsize(INCIDENT_FILE) > 1 << 20:
            os.replace(INCIDENT_FILE, INCIDENT_FILE + ".old")
        with open(INCIDENT_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {kind:<8} {text}" + (f"  |  {snap}" if snap else "") + "\n")
    except OSError:
        pass


# ---------- closing GPU programs ----------
def close_gpu_process(pid, authorized):
    """Verify and terminate through one handle. Returns (name, status)."""
    h = k32.OpenProcess(0x1000 | 0x0001, False, pid)  # QUERY_LIMITED_INFORMATION | TERMINATE
    if not h:
        return f"PID {pid}", "unverified"
    try:
        buf, n = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) or not buf.value:
            return f"PID {pid}", "unverified"
        path = os.path.normcase(os.path.normpath(buf.value))
        name = os.path.basename(buf.value)
        if not os.path.isabs(path):
            return f"PID {pid}", "unverified"
        if path.startswith(SAFE_DIRS) or name.lower() in SAFE_EXE:
            return name, "spared"
        if not authorized():
            return name, "cancelled"
        return name, "closed" if k32.TerminateProcess(h, 1) else "failed"
    finally:
        k32.CloseHandle(h)


def run_bounded(args, timeout):
    """subprocess.run waits for a killed child on Windows; a driver-hung nvidia-smi would block forever."""
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
                         creationflags=NOWIN)  # replace: a program name outside the code page must not fail the listing
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        p.kill()
        try:  # reap it and close the pipe; a driver-hung child may never die, so only briefly
            p.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise


def gpu_pids():
    """(PIDs, ok). Compute query plus the full table, which also lists pure-graphics (G) games.
    ok is False when nvidia-smi failed, so the alert never claims 'nothing to close' on a failed lookup."""
    pids, ok = set(), True
    for args, rx in ((["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"], r"^\s*(\d+)\s*$"),
                     (["nvidia-smi"], r"^\|\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(?:C\+G|C|G)\s")):
        try:
            code, out = run_bounded(args, 8)
        except Exception as e:
            log(f"nvidia-smi failed: {e}")
            ok = False
            continue
        if code != 0 or (len(args) == 1 and "Processes:" not in out):
            log(f"nvidia-smi {' '.join(args[1:]) or 'table'} returned {code}")
            ok = False
        found = re.findall(rx, out, re.M)
        if len(args) == 1 and code == 0 and not found and "No running processes found" not in out:
            log("nvidia-smi process table in an unrecognised format")  # never report "nothing to close" on that
            ok = False
        pids.update(int(p) for p in found)
    return pids, ok


def kill_gpu_tasks(authorized):
    """Returns (closed names, names that couldn't be closed). Spares Windows, Afterburner/RTSS and this monitor."""
    if DEMO:
        return ["nothing (demo mode)"], []
    closed, failed = set(), set()
    pids, ok = gpu_pids()
    if not ok:
        failed.add("(couldn't list GPU programs: nvidia-smi failed)")
    for pid in pids - {os.getpid()}:
        if not authorized():
            break
        name, status = close_gpu_process(pid, authorized)
        if status == "closed":
            closed.add(name)
        elif status == "unverified":
            failed.add(f"{name} (couldn't verify executable)")
        elif status == "failed":
            failed.add(name)
    if closed or failed:
        log(f"closed {sorted(closed)}; could not close {sorted(failed)}")
    return sorted(closed - failed), sorted(failed)  # a name with any failed PID is still running


# ---------- warning tones ----------
# Square-ish tones (odd harmonics) at ~90 % of full scale with 4 ms ramps: loud and unmistakably a warning,
# without the clicks of a raw square wave. Each pattern loops until acknowledged.
TONES = {
    "pin": [(1450, .11), (0, .04), (950, .11), (0, .04)] * 3 + [(0, .30)],  # fast hi-lo: master warning
    "volt": [(880, .22), (0, .12), (880, .22), (0, .60)],                    # urgent double beep
    "offline": [(660, .35), (0, .90)],                                       # single caution tone
}


def tone_file(kind):
    path = os.path.join(tempfile.gettempdir(), f"substashen_{kind}_v3.wav")
    if not os.path.exists(path) or os.path.getsize(path) < 20000:
        sr, buf = 44100, []
        for freq, dur in TONES[kind]:
            n = int(sr * dur)
            for i in range(n):
                if not freq:
                    buf.append(0.0)
                    continue
                w = 2 * math.pi * freq * i / sr
                ramp = min(1.0, i / (0.004 * sr), (n - i) / (0.004 * sr))
                buf.append((math.sin(w) + math.sin(3 * w) / 3 + math.sin(5 * w) / 5 + math.sin(7 * w) / 7) * ramp)
        gain = 0.92 * 32767 / max(abs(v) for v in buf)  # normalise: loud, but never clipping
        out = array.array("h", (int(v * gain) for v in buf))
        tmp = path + f".{os.getpid()}.tmp"
        with wave.open(tmp, "wb") as wf:
            wf.setnchannels(1), wf.setsampwidth(2), wf.setframerate(sr)
            wf.writeframes(out.tobytes())
        os.replace(tmp, path)  # a half-written file would mean a silent alarm
    return path


def alarm(kind):
    try:
        winsound.PlaySound(tone_file(kind), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
    except Exception as e:  # no audio device, unwritable temp: fall back to the system sound
        log(f"alarm sound failed: {e}")
        winsound.MessageBeep(0x10)


def alarm_stop():
    try:
        winsound.PlaySound(None, 0)
    except Exception:
        pass


# ---------- small JSON stores ----------
def load_json(path):
    try:
        with open(path, encoding="utf-8-sig") as f:  # tolerates a Notepad BOM
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)  # never leave a half-written file behind
    except OSError as e:  # OneDrive / antivirus holding the file must never stop monitoring
        log(f"save {os.path.basename(path)} failed: {e}")


# ---------- PSU energy data: runtime counters from the PSU over USB, kWh from MSI Center's PSU record ----------
# The PSU itself stores only two counters (seconds since power-up, lifetime seconds). kWh and the weekly chart are
# computed by MSI Center from the PSU's readings and kept in its profile file; Substashen reads both, logs nothing.
PSU_VID_PID = "vid_0db0&pid_aa6f"
PSU_READ_ONLY = {0xD0: "runtime since power-up", 0xD1: "lifetime runtime"}  # the only commands this app can send
PSU_MUTEX = "Global\\MSI_PSU_Mutex"  # MSI Center holds this around every PSU transaction
PSU_POLL_S = 60
MSI_RECORD = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "MSI", "MSI Center", "Power Supply Unit",
                          "Profile", "Profile.cfg")
_k = ctypes.WinDLL("kernel32", use_last_error=True)
_k.CreateFileW.restype = _k.CreateEventW.restype = _k.OpenMutexW.restype = ctypes.c_void_p
_k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                           ctypes.c_ulong, ctypes.c_void_p]
for _fn in ("CloseHandle", "ReleaseMutex", "CancelIo"):
    getattr(_k, _fn).argtypes = [ctypes.c_void_p]
_k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
_k.ReadFile.argtypes = _k.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                                ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
_k.GetOverlappedResult.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_int]


class _GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]


class _OVL(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p), ("Offset", ctypes.c_ulong),
                ("OffsetHigh", ctypes.c_ulong), ("hEvent", ctypes.c_void_p)]


def psu_path():
    """HID interface path of the PSU, found by VID/PID (so another USB port is fine)."""
    guid, size = _GUID(), ctypes.c_ulong()
    ctypes.windll.hid.HidD_GetHidGuid(ctypes.byref(guid))
    cfg = ctypes.windll.cfgmgr32
    if cfg.CM_Get_Device_Interface_List_SizeW(ctypes.byref(size), ctypes.byref(guid), None, 0) or not size.value:
        return None
    buf = ctypes.create_unicode_buffer(size.value)
    if cfg.CM_Get_Device_Interface_ListW(ctypes.byref(guid), None, buf, size, 0):
        return None
    return next((x for x in ctypes.wstring_at(ctypes.addressof(buf), size.value).split("\0") if PSU_VID_PID in x.lower()),
                None)


def _hid_io(h, fn, buf, ms):
    """One overlapped 65-byte ReadFile/WriteFile with a timeout; bytes moved or None."""
    ov, n = _OVL(), ctypes.c_ulong()
    ov.hEvent = _k.CreateEventW(None, True, False, None)
    try:
        if not fn(h, buf, 65, ctypes.byref(n), ctypes.byref(ov)):
            if ctypes.get_last_error() != 997:  # ERROR_IO_PENDING
                return None
            if _k.WaitForSingleObject(ov.hEvent, ms) != 0:
                _k.CancelIo(h)
                _k.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), True)  # let the cancel finish
                return None
            if not _k.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), False):
                return None
        return n.value
    finally:
        _k.CloseHandle(ov.hEvent)


def _psu_transact(cmd, ms):
    if cmd not in PSU_READ_ONLY:
        raise ValueError(f"refusing to send PSU command 0x{cmd:02X}: not on the read-only allowlist")
    path = psu_path()
    if not path:
        return None
    # MSI's service creates this lock with rights normal programs don't get. Use it when allowed; otherwise a
    # collision only makes a read fail or come back busy, and the caller retries. Nothing here can change settings.
    mutex = _k.OpenMutexW(0x00100000, False, PSU_MUTEX)  # SYNCHRONIZE
    if mutex and _k.WaitForSingleObject(mutex, 2000) not in (0, 0x80):
        _k.CloseHandle(mutex)
        return None
    try:
        h = _k.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000000, None)  # read|write, shared, overlapped
        if not h or h == ctypes.c_void_p(-1).value:
            return None
        try:
            if _hid_io(h, _k.WriteFile, (ctypes.c_ubyte * 65)(0, 0x51, cmd), ms) != 65:  # report 0, READ, command
                return None
            end, buf = time.monotonic() + ms / 1000, (ctypes.c_ubyte * 65)()
            while time.monotonic() < end:
                if not _hid_io(h, _k.ReadFile, buf, max(1, int((end - time.monotonic()) * 1000))):
                    return None
                b = bytes(buf)
                if b[1] == 0x51 and b[2] == cmd:  # other programs' replies share the pipe: match the echo
                    return None if b[3] == 0xFE and not any(b[4:]) else b[3:]
            return None
        finally:
            _k.CloseHandle(h)
    finally:
        if mutex:
            _k.ReleaseMutex(mutex)
            _k.CloseHandle(mutex)


def psu_read(cmd, ms=500, tries=3):
    """Sends `00 51 <cmd>` (READ) and returns the reply bytes after the echo, or None. Only PSU_READ_ONLY commands."""
    for attempt in range(tries):
        r = _psu_transact(cmd, ms)
        if r is not None:
            return r
        time.sleep(0.1 + 0.1 * attempt)
    return None


def psu_runtimes():
    """(seconds since PSU power-up, lifetime seconds) straight from the PSU, or None."""
    if DEMO:
        return 6706, 6894646
    out = []
    for cmd in (0xD0, 0xD1):
        r = psu_read(cmd)
        if r is None:
            return None
        out.append(int.from_bytes(r[0:4], "little"))
    return tuple(out)


def read_msi_record():
    """MSI Center's PSU record: lifetime kWh and kWh per day. {} if MSI Center isn't installed."""
    if DEMO:
        today = datetime.date.today()
        return {"kwh_total": 271.2,
                "daily": {today - datetime.timedelta(d): v for d, v in
                          ((6, 1.21), (5, 2.14), (4, 0.98), (3, 0.64), (2, 1.87), (1, 1.32), (0, 0.35))}}
    import configparser
    ini = configparser.ConfigParser()
    try:
        if not ini.read(MSI_RECORD, encoding="utf-8-sig"):
            return {}
        daily = {}
        for k, v in (ini["WeeklyChart"].items() if ini.has_section("WeeklyChart") else []):
            try:
                day, kwh = datetime.datetime.strptime(k, "%m-%d-%Y").date(), float(v)
            except ValueError:
                continue
            if math.isfinite(kwh) and kwh >= 0:  # a NaN here would reach the bar chart's coordinates
                daily[day] = kwh
        return {"kwh_total": float(ini["Data"].get("kWh_Total", "nan")), "daily": daily}
    except (configparser.Error, KeyError, ValueError, OSError) as e:
        log(f"MSI Center record unreadable: {e}")
        return {}


# ---------- dashboard palette ----------
BG, PANEL, LINE, GRID = "#111110", "#111110", "#353533", "#242423"
HEADER, SURFACE, CONTROL = "#1d1d1c", "#171716", "#262624"
TXT, TXT2, SUB, DIM = "#f3f1ed", "#dbd9d3", "#b3b1ab", "#93918b"
OK, WARN, BAD = "#74d6a0", "#ffc46b", "#ff6f66"
ALERT_STYLE = {
    "pin": ("Pin fault", BAD),
    "volt": ("Voltage fault", BAD),
    "offline": ("Protection offline", WARN),
    "test": ("Alarm test", TXT2),
}
LIMIT_MARK = SUB
GOLD = "#72634d"
SAFE_BAND, IDLE_BAND = "#3e3e3a", "#666660"
LOGO_EDGE = TXT2
BTN_ON = "#303e48"
FONT = {"mono": "Consolas", "mono_m": "Consolas", "mono_b": "Consolas", "cond": "Segoe UI", "cond_b": "Segoe UI"}
SCALE = 1.0  # Windows display scaling (1.25 at 125 %). Layout is written at 100 %, then canvas.scale()d.
_fonts = {}


def F(size, kind="mono"):
    return (FONT[kind], -round(max(size, 11) * SCALE))  # negative = pixels; 11 px floor keeps every label legible


def font(size, kind="mono"):
    key = F(size, kind)
    if key not in _fonts:
        # cached: creating Tk fonts every frame would be the slowest thing here. Font(font=key) would round the pixel
        # size to whole points and measure up to 15 % too narrow
        _fonts[key] = tkfont.Font(family=key[0], size=key[1])
    return _fonts[key]


def setup_fonts():
    fams = set(tkfont.families())
    for k, name in (("mono", "IBM Plex Mono"), ("mono_m", "IBM Plex Mono Medium"), ("mono_b", "IBM Plex Mono SemiBold"),
                    ("cond", "IBM Plex Sans Condensed"), ("cond_b", "IBM Plex Sans Condensed SemiBol")):  # GDI truncates
        if name in fams:
            FONT[k] = name


def mix(a, b, t):
    pa, pb = (int(a[i:i + 2], 16) for i in (1, 3, 5)), (int(b[i:i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(pa, pb))


def level(a, warn, limit):
    """Colour for a value against its thresholds."""
    return BAD if a > limit else WARN if a >= warn else TXT2


def num(v, nd=0):
    return "-" if v is None else f"{v:,.{nd}f}"


def section(c, x0, y0, title):
    c.create_text(x0 + 14, y0 + 16, text=title, fill=TXT, font=F(14, "cond_b"), anchor="w")


HOT = set()  # buttons under the pointer: drives the hand cursor without fighting the grip/header cursors


def button(c, x1, y, text, cmd, fg=TXT2, fill=CONTROL, edge=LINE, size=10, hover=None, store=None):
    """Right-aligned rectangular text button; returns its left edge."""
    w = font(size, "mono_m").measure(text) / SCALE + 16
    r = c.create_rectangle(x1 - w, y - 11, x1, y + 11, fill=fill, outline=edge)
    t = c.create_text(x1 - w / 2, y, text=text, fill=fg, font=F(size, "mono_m"))

    def enter(e):
        HOT.add(r)
        c.itemconfig(r, outline=SUB)
        c.config(cursor="hand2")

    def leave(e):
        HOT.discard(r)
        c.itemconfig(r, outline=edge)
        if not HOT:
            c.config(cursor="")

    for item in (r, t):
        c.tag_bind(item, "<Button-1>", lambda e: cmd())
        c.tag_bind(item, "<Enter>", enter)
        c.tag_bind(item, "<Leave>", leave)
        if hover:
            hover(item)
    if store is not None:
        store["rect"], store["text"] = r, t
    return x1 - w


def draw_rail(c, x0, x1, y, val, h=4):
    """Value on an 11.3-12.9 V scale; the allowed band is the lighter segment, limits ticked."""
    lo, hi = 11.3, 12.9
    sx = lambda v: x0 + (min(max(v, lo), hi) - lo) / (hi - lo) * (x1 - x0)
    c.create_rectangle(x0, y, x1, y + h, fill=GRID, outline="")
    c.create_rectangle(sx(V_MIN), y, sx(V_MAX), y + h, fill=SAFE_BAND, outline="")
    for v in (V_MIN, V_MAX):
        c.create_line(sx(v), y - 2, sx(v), y + h + 2, fill=SUB)
    if val is not None:
        col = TXT if V_MIN <= val <= V_MAX else BAD
        c.create_polygon(sx(val) - 4, y - 5, sx(val) + 4, y - 5, sx(val), y + 1, fill=col, outline="")


def draw_pins(c, x0, x1, bt, bb, pins, size=10, volts=None, alarms=None):
    """Pin-current chart: 0-10 A axis with gridlines, six bars per cable, every value printed, the 8 A limit drawn."""
    top_a = 10.0
    ay = lambda a: bb - min(max(a, 0), top_a) / top_a * (bb - bt)
    px0 = x0 + size * 3.2  # room for the axis labels
    for a in range(0, 11, 2):
        c.create_line(px0, ay(a), x1, ay(a), fill=GRID)
        c.create_text(px0 - 6, ay(a), text=f"{a}", fill=DIM, font=F(size - 1), anchor="e")
    c.create_text(px0 - 6, bt - size * 1.4, text="A", fill=DIM, font=F(size - 1), anchor="e")
    groups = sorted(pins.items())
    gap = size * 2.4
    gw = (x1 - px0 - gap * (len(groups) - 1)) / len(groups)
    for gi, (name, vals) in enumerate(groups):
        gx = px0 + gi * (gw + gap)
        vals = sorted(vals)
        bw = gw / len(vals)
        for k, (pin, a) in enumerate(vals):
            bx0, bx1 = gx + k * bw + bw * 0.18, gx + (k + 1) * bw - bw * 0.18
            col = level(a, PIN_WARN_A, PIN_MAX_A)
            if a > 0.02:
                c.create_rectangle(bx0, ay(a), bx1, bb, fill=col if col != TXT2 else IDLE_BAND, outline="")
            c.create_text((bx0 + bx1) / 2, ay(a) - size * 0.9, text=f"{a:.2f}", fill=col, font=F(size - 1))
            c.create_text((bx0 + bx1) / 2, bb + size * 1.1, text=f"P{pin}", fill=SUB, font=F(size - 1))
        cable = re.search(r"(\d+)$", name)  # pins are keyed by cable number
        n = cable.group(1) if cable else ""
        parts = [f"CABLE {n}" if n else name.upper()]
        if volts:
            parts.append(f"{sum(a for _, a in vals) * volts:,.0f} W")
        status = (alarms or {}).get(n, 0)
        if alarms is not None:
            parts.append(f"PSU {ALARM_TEXT.get(int(status), 'ALARM').upper()}" if status else "PSU OK")
        c.create_line(gx, bb + size * 2.2, gx + gw, bb + size * 2.2, fill=LINE)
        c.create_text(gx + gw / 2, bb + size * 3.3, text="  \u00b7  ".join(parts), fill=BAD if status else SUB,
                      font=F(size, "cond_b"))
    ly = ay(PIN_MAX_A)
    c.create_line(px0, ly, x1, ly, fill=BAD, dash=(4, 3))
    c.create_text(x1, ly - size * 0.9, text=f"LIMIT {PIN_MAX_A:.1f} A", fill=BAD, font=F(size - 1), anchor="e")


# ---------- the two cards, as line drawings ----------
def fan_path(cx, cy, rh, r, a, style, blades, scale=1.0):
    """Every blade's curved leading edge as ONE polyline (out to the rim and back; the joins sit under the hub),
    so turning a fan is a single coords() call instead of one per blade."""
    shape = _fan_shape.get((rh, r, style, blades))
    if shape is None:  # the outline at angle 0 around (0, 0), worked out once per fan size
        sweep = 48 if style == "dell" else 56
        shape = []
        for b in range(blades):
            edge = []
            for t in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
                rr = rh + (r - rh) * t
                ang = math.radians(360 * b / blades + sweep * t * (1.2 - 0.2 * t))
                edge.append((rr * math.cos(ang), rr * math.sin(ang)))
            shape += edge + edge[-2::-1]
        _fan_shape[(rh, r, style, blades)] = shape
    angle = math.radians(a)
    co, si = scale * math.cos(angle), scale * math.sin(angle)
    cx, cy = cx * scale, cy * scale
    return [v for x, y in shape for v in (cx + x * co - y * si, cy + x * si + y * co)]


_fan_shape = {}


GPU_LOOK = {  # front views of the two cards in this PC, simplified to outlines
    "dell": {"body": SURFACE, "edge": IDLE_BAND, "rib": GRID, "ring": SAFE_BAND, "blade": DIM, "hub": IDLE_BAND,
             "blades": 11},
    "msi": {"body": HEADER, "edge": SUB, "rib": None, "ring": SUB, "blade": DIM, "hub": SUB,
            "blades": 9},
}


def draw_gpu_art(c, x0, y0, w, h, style, angles):
    """Returns fan specs (cx, cy, hub r, r, blade items, style) so the blades can be turned between redraws."""
    L = GPU_LOOK[style]
    steel = IDLE_BAND
    # both cards in the same view: fans towards you, I/O bracket (a thin plate) left, PCIe fingers along the bottom
    bx0, bx1 = x0 + 6, x0 + w
    c.create_line(x0 + w * 0.14, y0 + h + 2, x0 + w * 0.42, y0 + h + 2, fill=GOLD, width=3 * SCALE)
    c.create_rectangle(x0 + 1, y0 - 6, x0 + 3, y0 + h + 5, fill=steel, outline="")
    c.create_rectangle(bx0, y0, bx1, y0 + h, fill=L["body"], outline=L["edge"])
    if L["rib"]:
        for yy in range(int(y0 + 4), int(y0 + h - 1), 4):
            c.create_line(bx0 + 2, yy, bx1 - 2, yy, fill=L["rib"])
    fw = (bx1 - bx0) / 3
    r = min(h - 10, fw - 6) / 2
    cy = y0 + h / 2
    if style == "msi":
        mx0, mx1 = bx0 + fw * 0.8, bx0 + fw * 2.2
        c.create_rectangle(mx0, cy + r * 0.2, mx1, y0 + h, fill=BG, outline="")
        for xx in range(int(mx0), int(mx1), 5):  # hatching marks the dark section, CAD-style
            c.create_line(xx, y0 + h, min(xx + (h / 2 - r * 0.2), mx1), cy + r * 0.2, fill=LINE)
    specs = []
    for i in range(3):
        cx = bx0 + fw * (i + 0.5)
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=BG, outline=L["ring"])
        if style == "msi":
            c.create_oval(cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2, outline=L["ring"])
        rh = r * 0.28
        item = c.create_line(fan_path(cx, cy, rh, r - 2, angles[i], style, L["blades"]), fill=L["blade"],
                             width=1.2 * SCALE, joinstyle="round")
        c.create_oval(cx - rh, cy - rh, cx + rh, cy + rh, fill=L["body"], outline=L["hub"])  # drawn on top: hides joins
        specs.append((cx, cy, rh, r - 2, item, style))
    return specs


def monitors(work=False):
    """(x, y, w, h, scale) of every monitor, in physical pixels; work=True leaves out the taskbar."""
    rects = []

    def add(h, dc, r, d):
        info = (ctypes.c_long * 10)(40)  # MONITORINFO: size, monitor rect, work rect, flags
        if work and ctypes.windll.user32.GetMonitorInfoW(ctypes.c_void_p(h), info):
            r = [info[5:9]]
        dpi = ctypes.c_uint(96)
        ctypes.windll.shcore.GetDpiForMonitor(ctypes.c_void_p(h), 0, ctypes.byref(dpi), ctypes.byref(ctypes.c_uint()))
        rects.append((r[0][0], r[0][1], r[0][2] - r[0][0], r[0][3] - r[0][1], dpi.value / 96))
        return 1
    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_long * 4), ctypes.c_void_p)
    ctypes.windll.user32.EnumDisplayMonitors(None, None, proc(add), None)
    return rects or [(0, 0, ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1), SCALE)]


def home_monitor(mons):
    """Portrait monitor if there is one (the panel's intended home), else the primary one."""
    return next((m for m in mons if m[3] > m[2]), next((m for m in mons if m[:2] == (0, 0)), mons[0]))


def fit_panel(mons, pos, dpi, zoom, height, extra=0):
    """(x, y, zoom, monitor height) that shows the whole panel on one monitor: the one it is mostly on, else the home monitor.
    pos None = centred at the top. `extra` = pixels below the panel (the DATA table)."""
    home = home_monitor(mons)
    w, h = W * dpi * zoom, height * dpi * zoom
    x, y = pos or (home[0] + (home[2] - w) / 2, home[1] + 16 * dpi * zoom)
    shown = lambda m: max(0, min(x + w, m[0] + m[2]) - max(x, m[0])) * max(0, min(y + h, m[1] + m[3]) - max(y, m[1]))
    best = max(mons, key=shown)
    mx, my, mw, mh, _ = best if shown(best) else home
    zoom = min(zoom, mw / (W * dpi), mh / (height * dpi))
    w, h = math.ceil(W * dpi * zoom), math.ceil(height * dpi * zoom) + extra
    return round(max(mx, min(x, mx + mw - w))), round(max(my, min(y, my + mh - h))), zoom, mh


# ---------- layout: a landscape band for the top of the portrait monitor ----------
W, HEAD_H, LINK_H = 1200, 40, 26
DIAG_Y, DIAG_H = HEAD_H + LINK_H, 400      # one-line diagram
LOW_Y, LOW_H = DIAG_Y + DIAG_H, 196        # rails / trends / energy
H = LOW_Y + LOW_H
FEEDER_Y = {"1": DIAG_Y + 116, "2": DIAG_Y + 292}
MEM_WARN_C, MEM_MAX_C = 90, 100  # GDDR7: amber from 90 degC, red from 100 (it throttles around 105)
PSU_KEYS = ("PSU Power Out", "PSU Efficiency", "PSU Temperature", "PSU Fan")
TUNE_COLS = (664, 812, 926, 1070)  # clocks and applied settings share these columns: the MEM pair, for one, lines up
GPU_COLS = (0, 122, 244)  # x offsets of the three GPU readout columns; fits "1,622 rpm" and "POWER ↑280"
AB_EXE = os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "MSI Afterburner", "MSIAfterburner.exe")
LINK_HELP = ("Afterburner monitoring data.",
             "GPUs reporting to Afterburner.",
             "Protection requires current readings from all 12 pins.",
             "PSU +12 V output.",
             "PSU uptime counters over USB.")
S_BUS, S_ID, S_NAME, S_LBL, S_VAL, S_EQ = DIM, TXT2, SUB, SUB, TXT, IDLE_BAND
FLOW, FLOW_GAP, FLOW_MIN_A = DIM, 34, 3.0
FLOW_STRAND_MIN_A = 0.4  # a single pin conductor starts showing pulses below this, so sharing is visible
# blade animation: deg/s proportional to rpm, full tilt at FAN_FULL_RPM runs at the aliasing ceiling —
# half the blade gap per frame (Dell 11 blades = 16.4 deg) at the 12 fps frame rate, so fans never strobe backwards
FAN_FULL_RPM, FAN_MAX_DPS, FAN_MIN_DPS = 3000, 190, 10
BAR_OK = "#82817a"
MAP_VOTES = 30


class App:
    def __init__(self):
        global SCALE
        try:  # its own taskbar button and icon instead of Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Substashen.Panel")
        except Exception:
            pass
        self.dpi = home_monitor(monitors())[4]
        self.settings = load_json(SETTINGS_FILE)
        try:
            self.zoom = min(ZOOM_MAX, max(ZOOM_MIN, float(self.settings.get("zoom", 1.0))))
        except (TypeError, ValueError):
            self.zoom = 1.0
        SCALE = self.dpi * self.zoom
        self.root = r = tk.Tk()
        r.report_callback_exception = lambda *exc: log("Tk callback error:\n" + "".join(traceback.format_exception(*exc)))
        r.title(APP)
        if os.path.exists(ICON_FILE):
            r.iconbitmap(default=ICON_FILE)
        setup_fonts()
        r.overrideredirect(True)  # borderless; the panel draws its own header, minimize and resize grip
        r.attributes("-topmost", True)
        r.configure(bg=BG)
        r.bind("<Map>", self.on_map)
        r.after(50, self.taskbar_button)
        # two sizes: full (everything) and standard (no trend/energy row); anything else saved becomes standard
        self.view = self.settings.get("view") or "standard"
        self.view = self.view if self.view in VIEWS else "standard"
        self.night = False  # night dimming: N key toggles by hand, never by the clock
        try:  # hand-edited settings must never stop protection starting
            self.idle_alpha = min(1.0, max(0.3, float(self.settings.get("idle_opacity", 1.0))))  # 1.0 = off; O: 0.8
        except (TypeError, ValueError):
            self.idle_alpha = 1.0
        self.power_cap = parse_cap(self.settings.get("power_cap_w", 270))
        self.c = c = tk.Canvas(r, width=W * SCALE, height=self.ph() * SCALE, bg=BG, highlightthickness=0)
        c.pack()
        c.bind("<ButtonPress-1>", self.press)
        c.bind("<B1-Motion>", self.drag)
        c.bind("<ButtonRelease-1>", self.release)
        c.bind("<Motion>", lambda e: c.config(cursor="size_nw_se" if self.in_grip(e) else
                                              "hand2" if HOT else "fleur" if e.y < HEAD_H * SCALE else ""))
        c.bind("<Double-Button-1>", lambda e: self.toggle_view() if e.y < HEAD_H * SCALE else None)
        c.bind("<Enter>", lambda e: r.attributes("-alpha", 1.0))
        c.bind("<Leave>", lambda e: r.attributes("-alpha", self.idle_alpha))
        r.bind("<Key>", self.on_key)  # keys work once the panel has been clicked (it takes focus on click)
        r.attributes("-alpha", self.idle_alpha)
        self.resizing, self.moving, self.zoom_job, self.started = False, False, None, time.monotonic()
        self.warnings, self.adv_mem, self.last_collect, self.last_tick = {}, {}, None, time.monotonic()
        self.recent = collections.deque(maxlen=8)  # recent incidents, shown in the DATA view
        self.day_stats, self.day_saved = self.load_day(), time.monotonic()
        self.table = tk.Text(r, bg=SURFACE, fg=TXT2, font=(FONT["mono"], -round(11 * SCALE)), bd=0, width=120, height=34,
                             highlightthickness=1, highlightbackground=LINE, padx=14, pady=10,
                             selectbackground=BTN_ON, selectforeground=TXT, insertbackground=TXT)
        self.table.tag_config("h", foreground=TXT, background=HEADER, spacing1=6, spacing3=4)
        self.table.tag_config("bad", foreground=BAD)
        self.show_table = False
        self.hist = collections.defaultdict(lambda: collections.deque(maxlen=90))
        self.runtime, self.record, self.usb_ok, self.usb_thread, self.last_usb = None, {}, None, None, 0.0
        self.oc, self.oc_at = {}, 0.0  # Afterburner's applied clocks/limits, re-read every 5 s
        self.gpu_poll_thread, self.gpu_poll_result = None, None
        self.memt, self.volt = {}, {}  # PCI bus -> GDDR7 temperature / core mV, re-read with them
        self.pins, self.psu, self.gpus, self.popup, self.popup_sev, self.popup_items = {}, {}, {}, None, 0, []
        self.snooze_until, self.snooze_sev = 0, 0
        self.streak, self.arrivals = collections.Counter(), collections.deque(maxlen=11)
        self.unprotected_since, self.offline_alerted, self.reason, self.resumed = None, False, None, 0.0
        self.resume_logged = False  # one RESUME event per stall episode, not one per stalled tick
        self.frozen = (None, time.monotonic())
        self.last_kill, self.kill_thread, self.closed, self.failed, self.kill_gen = 0, None, set(), set(), 0
        self.protect_until = 0.0
        self.confirm_until, self.error, self.last_frame, self.last_ok = 0, None, None, time.monotonic()
        self.fan_specs, self.fan_speed, self.fan_vis, self.fan_angle = [], {}, {}, collections.defaultdict(float)
        self.flow_specs, self.flow_amps, self.flow_phase, self.flow_shown = [], {}, {}, set()
        self.anim_t, self.flash_items, self.flash_on = time.monotonic(), [], True
        try:
            self.cable_map = dict(self.settings.get("cable_map") or {})
            if set(self.cable_map) != {"1", "2"} or set(self.cable_map.values()) != {"0", "1"}:
                raise ValueError
        except (TypeError, ValueError):
            self.cable_map = {"1": "0", "2": "1"}
        self.map_score, self.map_sample, self.adv_sample = 0, None, None
        self.items, self.cache, self.sig = {}, {}, None
        self.help_text, self.link_now, self.link_idle = None, (None, None), ""
        r.protocol("WM_DELETE_WINDOW", self.ask_quit)
        self.place()
        self.tick()
        self.root.after(4000, self.lean_memory)  # once start-up has settled: freeze GC, page out unused RAM
        self.animate()

    def lean_memory(self):
        """Once, after start-up has settled: drop dead generational objects and freeze the rest out of future
        scans, then let the OS page out unused working-set pages. Nothing drawn or watched changes."""
        gc.collect()
        gc.freeze()
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetProcessWorkingSetSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
        k32.SetProcessWorkingSetSize(k32.GetCurrentProcess(), ctypes.c_size_t(-1), ctypes.c_size_t(-1))

    # --- window: move, resize, minimize; position and size are remembered ---
    def in_grip(self, e):
        grip = max(18, round(16 * SCALE))  # matches the drawn grip at every size
        return e.x > self.c.winfo_width() - grip and e.y > self.c.winfo_height() - grip

    def ph(self):
        """Panel height: the standard view stops above the trend/energy row."""
        return LOW_Y if self.view == "standard" else H

    def on_key(self, e):
        action = {"t": self.test_alert, "d": self.toggle_table, "m": self.minimize, "c": self.toggle_view,
                  "n": self.toggle_night, "o": self.toggle_opacity}.get(e.keysym.lower())
        if action:
            action()

    def toggle_view(self):  # C key / double-click header: full <-> standard
        self.view = VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)]
        self.settings["view"] = self.view
        self.save_settings()
        self.c.config(height=self.ph() * SCALE)
        self.sig = None
        self.place()
        self.render(self.last_frame)

    def toggle_night(self):
        self.night = not self.night
        self.render(self.last_frame)

    def toggle_opacity(self):
        self.idle_alpha = 0.8 if self.idle_alpha >= 1.0 else 1.0
        self.settings["idle_opacity"] = self.idle_alpha
        self.save_settings()

    def save_settings(self):
        if not DEMO:  # a demo beside the real panel must not move or re-wire it
            save_json(SETTINGS_FILE, self.settings)

    def press(self, e):
        self.c.focus_set()
        self.resizing, self.moving = self.in_grip(e), False
        self._drag = (e.x, e.y)

    def drag(self, e):
        if self.resizing:  # aspect ratio is fixed; width decides the zoom
            rx = self.root.winfo_rootx()
            mon = next((m for m in monitors(work=True) if m[0] <= rx < m[0] + m[2]), None)
            cap = min(ZOOM_MAX, (mon[0] + mon[2] - rx) / (W * self.dpi)) if mon else ZOOM_MAX  # stay on this monitor
            want = max(ZOOM_MIN, min(cap, (e.x_root - rx) / (W * self.dpi)))
            self._want_zoom = want
            if not self.zoom_job:  # throttle rebuilds while dragging
                self.zoom_job = self.root.after(120, self.apply_zoom)
        else:
            self.moving = True
            self.root.geometry(f"+{e.x_root - self._drag[0]}+{e.y_root - self._drag[1]}")

    def release(self, e):
        if not (self.moving or self.resizing):
            return  # a plain click: nothing moved, don't rewrite settings.json
        self.settings["pos"] = [self.root.winfo_x(), self.root.winfo_y()]
        if self.resizing:
            self.apply_zoom()
        self.moving = self.resizing = False
        self.settings["zoom"] = round(self.zoom, 3)
        self.save_settings()
        self.place()

    def apply_zoom(self):
        self.zoom_job = None
        z = getattr(self, "_want_zoom", self.zoom)
        if abs(z - self.zoom) >= 0.005:
            self.zoom = z
            self.place()

    def place(self):
        """Keep the whole panel on a screen. The saved position and zoom stay the user's wish, so when a monitor
        drops out or changes resolution the panel moves or shrinks to fit, then goes back once it returns."""
        global SCALE
        if self.moving or not self.visible():
            return
        pos = self.settings.get("pos")
        pos = pos if isinstance(pos, list) and len(pos) == 2 and all(type(v) is int for v in pos) else None
        mons = monitors(work=True)
        x, y, zoom, room = fit_panel(mons, pos, self.dpi, self.zoom, self.ph())
        if abs(self.dpi * zoom - SCALE) > 1e-6:
            SCALE = self.dpi * zoom
            self.c.config(width=W * SCALE, height=self.ph() * SCALE)
            self.table.config(font=(FONT["mono"], -round(11 * SCALE)))
            self.sig = None  # full rebuild at the new size
            self.render(self.last_frame)
        if self.show_table:  # as many rows as fit under the panel; the wheel scrolls to the rest
            line = tkfont.Font(font=self.table["font"]).metrics("linespace") + 1
            self.table.config(height=max(1, min(34, int((room - self.ph() * SCALE) / line) - 3)))
            y = fit_panel(mons, pos, self.dpi, self.zoom, self.ph(), self.table.winfo_reqheight())[1]
        if (self.root.winfo_x(), self.root.winfo_y()) != (x, y):
            self.root.geometry(f"+{x}+{y}")

    def minimize(self):
        """Borderless windows can't be minimized; give it a frame for the trip to the taskbar."""
        self.root.overrideredirect(False)
        self.root.iconify()

    def on_map(self, e):
        if e.widget is self.root and not self.root.overrideredirect() and self.root.state() == "normal":
            self.root.overrideredirect(True)  # back from the taskbar: borderless and on top again
            self.root.attributes("-topmost", True)
            self.root.after(10, self.taskbar_button)

    def taskbar_button(self):
        """Borderless Tk windows get no taskbar button; WS_EX_APPWINDOW gives it one (shown after a hide/show)."""
        u32 = ctypes.windll.user32
        hwnd = u32.GetParent(self.root.winfo_id())
        style = u32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        want = (style & ~0x80) | 0x40000      # drop WS_EX_TOOLWINDOW, add WS_EX_APPWINDOW
        if want != style:
            u32.SetWindowLongW(hwnd, -20, want)
            self.root.withdraw()
            self.root.after(10, lambda: self.popup or self.root.deiconify())  # never over an alert cover

    def visible(self):
        return not self.popup and self.root.state() == "normal"

    def ask_quit(self):
        if not self.popup:
            self.root.deiconify()  # closed from the taskbar while minimized: the question has to be visible
        self.confirm_until = time.monotonic() + 6  # the header turns into a "stop protection?" prompt for 6 s
        self.root.after(6100, lambda: self.render(self.last_frame))
        self.render(self.last_frame)

    def cancel_quit(self):
        self.confirm_until = 0
        self.render(self.last_frame)

    def relaunch(self):
        """Start a fresh copy, then exit. The new copy waits for this process to end before it takes over."""
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        args = [a for a in sys.argv[1:] if a.startswith("--demo")]
        try:
            subprocess.Popen([exe if os.path.exists(exe) else sys.executable, os.path.abspath(__file__),
                              "--after", str(os.getpid())] + args, cwd=os.path.dirname(os.path.abspath(__file__)),
                             creationflags=0x00000008, close_fds=True)  # DETACHED_PROCESS
        except OSError as e:  # couldn't start the new copy: keep this one running rather than leave nothing
            log(f"relaunch failed: {e}")
            return
        self.quit("relaunch")

    def quit(self, why="closed by the user"):
        if not DEMO:
            self.save_day()
        self.write_day("DAY-SO-FAR")
        self.event("STOP", why)
        alarm_stop()
        # Logs and settings are written (synchronously) above. Tearing Tk down then let Tcl 9 hit an
        # "alloc: invalid block" panic on exit, so end the process here; Windows reclaims the windows and handles.
        os._exit(0)

    def open_afterburner(self):
        try:
            os.startfile(AB_EXE)  # starts it, or brings the running one forward (Windows may ask for admin)
        except OSError as e:
            log(f"open Afterburner failed: {e}")

    # --- loop: nothing in here may stop the next tick from being scheduled ---
    def tick(self):
        now = time.monotonic()
        gap, self.last_tick = now - self.last_tick, now
        if gap > STALE_S:  # the PC slept or the app stalled: nothing was checked meanwhile; restart the timers cleanly
            self.resumed = now
            self.protect_until = 0.0
            self.kill_gen += 1
            if not self.resume_logged:  # one event per stall episode, not one per stalled tick
                self.resume_logged = True
                self.event("RESUME", f"no checks for {gap:.0f} s (sleep or stall)")
            self.frozen, self.last_sample = (None, now), None
            self.arrivals.clear()
            self.streak.clear()
        else:
            self.resume_logged = False
        try:
            self.step()
            self.error = None
        except Exception:
            self.protect_until = 0.0
            self.kill_gen += 1
            self.error = traceback.format_exc().strip().splitlines()[-1]
            log("tick failed:\n" + traceback.format_exc())
            try:  # a tick that keeps failing checks nothing, so it counts as unprotected too
                now = time.monotonic()
                self.unprotected_since = self.unprotected_since or now
                if not self.offline_alerted and now - self.unprotected_since >= OFFLINE_ALERT_S:
                    self.offline_alerted = self.raise_alert([self.offline_fault(f"internal error: {self.error}")], now)
                r, f, a = self.last_frame or (None, [], 0)
                self.render((r, f, a + now - self.last_ok))  # the real age, so the old values show as stale
            except Exception:
                pass
        finally:
            self.root.after(1000, self.tick)

    def snapshot(self):
        pins = "  ".join(f"C{n} " + " ".join(f"{a:.2f}" for _, a in v) for n, v in sorted(self.pins.items()))
        gpus = " ".join(f"GPU{g} {d['v'].get('GPU Power', 0):.0f}W" for g, d in sorted(self.gpus.items()))
        return f"{pins}  |  {gpus}  |  12V {self.psu.get('+12V', 0):.3f}"

    def event(self, kind, text, snap=""):
        self.recent.appendleft(f"{time.strftime('%H:%M:%S')}  {kind:<8} {text}")
        incident(kind, text, snap)

    @staticmethod
    def new_day():
        return {"date": datetime.date.today(), "peak": {}, "pin_peak": {}, "above_warn_s": 0.0, "max_spread": 0.0, "alarms": 0,
                "warnings": 0}

    def load_day(self):
        """Today's stats from the last run; a day that ended while the app was closed still gets its DAILY line."""
        d, today = ({} if DEMO else load_json(DAY_FILE)), datetime.date.today()
        try:  # hand-editable file: coerce every field, or start the day fresh
            day = self.new_day()
            day.update(date=datetime.date.fromisoformat(d["date"]), above_warn_s=float(d["above_warn_s"]),
                       max_spread=float(d["max_spread"]), alarms=int(d["alarms"]), warnings=int(d["warnings"]),
                       peak={str(n): float(a) for n, a in d["peak"].items()},
                       pin_peak={(n, int(p)): float(a) for k, a in d["pin_peak"].items() for n, p in [k.split(",")]},
                       psu={k: [float(a[0]), max(1, int(a[1])), float(a[2]), float(a[3])]
                            for k, a in d.get("psu", {}).items()},
                       gpu_tmax={str(k): float(v) for k, v in d.get("gpu_tmax", {}).items()})
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            return self.new_day()
        if day["date"] < today:
            self.day_stats = day
            self.write_day()
            save_json(DAY_FILE, {})  # written once: a crash before the next quit must not repeat it
        return day if day["date"] == today else self.new_day()

    def save_day(self):
        d = self.day_stats
        save_json(DAY_FILE, {**d, "date": d["date"].isoformat(),
                             "pin_peak": {f"{n},{p}": a for (n, p), a in d["pin_peak"].items()}})

    def write_day(self, label="DAILY"):
        d = self.day_stats
        if not d["peak"]:
            return
        peaks = ", ".join(f"cable {n} {a:.2f} A" for n, a in sorted(d["peak"].items()))
        self.event(label, f"{d['date']}: peak {peaks}; {d['above_warn_s'] / 60:.0f} min at or over {PIN_WARN_A:.0f} A; "
                          f"widest pin spread {d['max_spread']:.1f} A; {d['alarms']} alarms, {d['warnings']} warnings")

    def step(self):
        got = demo_readings() if DEMO else read_afterburner()
        readings, age, sample = got if got is not None else (None, 0, None)
        now = time.monotonic()
        reason = "Afterburner isn't running" if readings is None else coverage(readings, age)
        fresh = readings is not None and -STALE_S <= age <= STALE_S
        frozen = self.frozen_reason(readings, now, sample) if fresh and reason is None else None
        if not fresh:
            self.frozen = (None, now)
        reason = reason or frozen
        self.reason = reason
        if reason:  # counted from the last good data, but never from before a sleep
            self.unprotected_since = self.unprotected_since or max(self.resumed, now - min(max(age, 0), STALE_S))
        else:
            self.unprotected_since, self.offline_alerted = None, False
        faults = self.evaluate(check(readings), sample) if fresh and not frozen else self.evaluate([])
        if reason and not self.offline_alerted and now - self.unprotected_since >= OFFLINE_ALERT_S \
                and now - self.started >= STARTUP_GRACE_S:  # at sign-in Afterburner may still be loading
            faults.append(self.offline_fault(reason))
        if any(f["kind"] == "pin" for f in faults):
            self.protect_until = now + STALE_S - max(age, 0.0)
            self.protect(now)
        else:
            if self.protect_until:
                self.kill_gen += 1
            self.protect_until = 0.0
        if faults and self.raise_alert(faults, now) and any(f["kind"] == "offline" for f in faults):
            self.offline_alerted = True
        if readings is not None:  # stale or frozen values must not feed the warn rules or the day's peaks
            self.poll_gpu_details(now)
            self.collect(readings, fresh=fresh and not frozen)
        self.last_frame, self.last_ok = (readings, faults, age), now
        if self.visible():  # hidden behind an alert or minimized: skip the drawing work
            self.render(self.last_frame)
            if int(now) % 5 == 0:
                self.root.attributes("-topmost", True)  # re-assert: some full-screen apps push topmost windows down
                self.place()
        if self.show_table and readings and self.visible():
            self.fill_table(readings)

    def poll_gpu_details(self, now):
        """Refresh optional GPU details outside the protection loop."""
        if self.gpu_poll_result is not None:
            self.oc, self.memt, self.volt = self.gpu_poll_result
            self.gpu_poll_result = None
        if now - self.oc_at < 5 or (self.gpu_poll_thread and self.gpu_poll_thread.is_alive()):
            return
        self.oc_at = now

        def read():
            try:
                self.gpu_poll_result = read_oc(), mem_temps(), core_voltages()
            except Exception:
                log("GPU details unavailable:\n" + traceback.format_exc())

        self.gpu_poll_thread = threading.Thread(target=read, daemon=True)
        self.gpu_poll_thread.start()

    @staticmethod
    def offline_fault(reason):
        return {"kind": "offline", "title": "Protection offline", "where": reason, "show": "NO DATA",
                "val": 0, "unit": "", "limit": "pin currents can't be checked"}

    def frozen_reason(self, readings, now, sample):
        """Afterburner can keep running while its PSU plugin stops updating. Real pins under load always jitter,
        so identical values for FROZEN_S and FROZEN_SAMPLES updates while the GPUs draw real power means the plugin
        froze. Updates are counted because one late update also repeats its values on every tick."""
        pins = tuple(v for s, l, v, u in readings
                     if s == "MSI PSU" and u == "A" and CONNECTOR_PIN_RE.fullmatch(l))
        if pins != self.frozen[0]:
            self.frozen, self.frozen_seen = (pins, now), [sample, 0]
            return None
        if sample != self.frozen_seen[0]:
            self.frozen_seen = [sample, self.frozen_seen[1] + 1]
        load = sum(v for s, l, v, u in readings if l == "GPU Power")
        if load >= 150 and now - self.frozen[1] > FROZEN_S and self.frozen_seen[1] >= FROZEN_SAMPLES:
            return f"PSU readings frozen for {now - self.frozen[1]:.0f} s"
        return None

    def evaluate(self, faults, sample=None):
        """Debounce: pin faults need 2 samples in a row (or 1 hard one); volt faults need 3.
        Counts new Afterburner samples, so one reading seen on two ticks is still one sample."""
        keys = {(f["kind"], f["where"]) for f in faults}
        new = sample is None or sample != getattr(self, "last_sample", None)
        if new and sample is not None:  # arrival times of fresh Afterburner samples -> measured polling period
            self.arrivals.append(time.monotonic())
        self.last_sample = sample
        for key in self.streak.keys() - keys:
            del self.streak[key]
        if new:
            for key in keys:
                self.streak[key] += 1
        return [f for f in faults if f.get("hard") or
                self.streak[f["kind"], f["where"]] >= (2 if f["kind"] == "pin" else 3)]

    def protect(self, now):
        """Close GPU programs now and every few seconds while the pin fault lasts, even with the alert snoozed."""
        busy = self.kill_thread and self.kill_thread.is_alive()
        if busy and now - self.last_kill > 60:
            self.failed.add("(closing is stuck: GPU process lookup or termination is not responding)")
        if now - self.last_kill < KILL_EVERY_S or busy:
            return
        self.last_kill = now
        self.kill_gen = gen = self.kill_gen + 1

        def run():
            try:
                closed, failed = kill_gpu_tasks(lambda: gen == self.kill_gen and time.monotonic() < self.protect_until)
            except Exception:
                log("closing GPU processes failed:\n" + traceback.format_exc())
                closed, failed = [], ["(couldn't close GPU programs; see substashen.log)"]
            if gen == self.kill_gen:  # a cleared fault invalidates the in-flight attempt
                self.closed = self.closed | set(closed)  # rebind, not update(): the UI thread may be iterating it
                self.failed = set(failed)  # the latest run is the truth; also clears a stale "stuck" note

        self.kill_thread = threading.Thread(target=run, daemon=True)
        self.kill_thread.start()

    def collect(self, readings, fresh=True):
        pins, psu, gpus = collections.defaultdict(list), {}, {}
        for sensor, label, val, unit in readings:
            if sensor == "MSI PSU":
                psu[label] = val
                if unit == "A" and PIN_RE.search(label):
                    m = re.search(r"_(\d+)\s*pin\s*(\d+)", label, re.I)
                    if m:
                        pins[m.group(1)].append((int(m.group(2)), val))
            g = GPU_RE.search(sensor)
            if g:
                gpus.setdefault(g.group(1), {"name": sensor, "v": {}})["v"].setdefault(label, val)
                if label == "GPU Power":
                    self.hist[g.group(1)].append(val)
        for vals in pins.values():
            vals.sort()
        self.pins, self.psu, self.gpus = dict(pins), psu, gpus
        st = self.day_stats.setdefault("psu", {})  # today's sum, count, min, max per PSU reading
        for key in PSU_KEYS:
            v = psu.get(key)
            if v is not None and fresh:
                a = st.setdefault(key, [0.0, 0, v, v])
                a[0], a[1], a[2], a[3] = a[0] + v, a[1] + 1, min(a[2], v), max(a[3], v)
        now = time.monotonic()
        if self.day_stats["date"] != datetime.date.today():  # daily summary: written when the date changes
            self.write_day()
            self.day_stats, self.day_saved = self.new_day(), 0  # saved below: yesterday's DAILY line is never repeated
        if not DEMO and now - self.day_saved >= DAY_SAVE_S:  # a shutdown or crash never reaches quit()
            self.day_saved = now
            self.save_day()
        if fresh:
            every = [a for v in self.pins.values() for _, a in v]
            if every:
                self.hist["worst"].append(max(every))
        if fresh and self.last_sample != self.adv_sample:  # a late sample is re-read every tick: it counts once
            self.adv_sample = self.last_sample
            dt = min(now - self.last_collect, STALE_S) if self.last_collect else 1.0
            self.last_collect = now
            self.day_pins(dt)
            active = advisory_checks(self.pins, {g: d["v"].get("GPU Power") for g, d in gpus.items()}, self.power_cap,
                                     self.adv_mem, now, dt, {g: o.get("power") for g, o in self.oc.items()})
            for k in active.keys() - self.warnings.keys():
                self.event("WARNING", active[k], self.snapshot())
                self.day_stats["warnings"] += 1
            for k in self.warnings.keys() - active.keys():
                self.event("CLEARED", self.warnings[k])
            self.warnings = active
        self.infer_cable_map()
        self.poll_psu_usb()

    def day_pins(self, dt):
        """Today's pin peaks, widest spread and time at or over 6 A; garbage readings are the 8 A rule's business."""
        d, every = self.day_stats, []
        for n, v in self.pins.items():
            v = [(pin, a) for pin, a in v if 0 <= a < PIN_SANE_A]
            if not v:
                continue
            amps = [a for _, a in v]
            every += amps
            d["peak"][n] = max(d["peak"].get(n, 0.0), max(amps))
            for pin, a in v:
                d["pin_peak"][n, pin] = max(d["pin_peak"].get((n, pin), 0.0), a)
            d["max_spread"] = max(d["max_spread"], max(amps) - min(amps))
        if every and max(every) >= PIN_WARN_A:
            d["above_warn_s"] += dt

    def infer_cable_map(self):
        """Afterburner doesn't say which cable feeds which card: match cable watts to card watts while under load.
        Card and PSU readings lag each other when load jumps, so it takes MAP_VOTES samples more for one wiring than the other."""
        if self.last_sample in (None, self.map_sample):  # stale data, or a sample that already voted
            return
        self.map_sample = self.last_sample
        v12, g = self.psu.get("+12V"), self.gpus
        if not v12 or set(self.pins) != {"1", "2"} or set(g) != {"0", "1"}:
            return
        cw = {n: sum(a for _, a in p) * v12 for n, p in self.pins.items()}
        gw = {k: g[k]["v"].get("GPU Power") or 0 for k in g}
        if max(gw.values()) < 80 or abs(gw["0"] - gw["1"]) < 40:
            return  # idle or equal load: no evidence either way
        straight = abs(cw["1"] - gw["0"]) + abs(cw["2"] - gw["1"])
        crossed = abs(cw["1"] - gw["1"]) + abs(cw["2"] - gw["0"])
        self.map_score = max(-MAP_VOTES, min(MAP_VOTES, self.map_score + (1 if straight > crossed else -1)))
        want = {"1": "1", "2": "0"} if self.map_score == MAP_VOTES else {"1": "0", "2": "1"} if self.map_score == -MAP_VOTES else None
        if want and want != self.cable_map:
            self.cable_map = want
            self.settings["cable_map"] = want
            self.save_settings()
            log(f"cable map now {want}")

    def toggle_table(self):
        self.show_table = not self.show_table
        self.table.pack(fill="x") if self.show_table else self.table.pack_forget()
        self.place()
        self.style_data_btn()

    def style_data_btn(self):
        """Light the DATA button while the table is open."""
        r = (self.data_btn or {}).get("rect")
        if r:
            self.c.itemconfig(r, fill=BTN_ON if self.show_table else CONTROL,
                              outline=SUB if self.show_table else LINE)

    def poll_psu_usb(self):
        """Once a minute, off the UI thread: the PSU's runtime counters over USB and MSI Center's kWh record."""
        now = time.monotonic()
        if now - self.last_usb < PSU_POLL_S or (self.usb_thread and self.usb_thread.is_alive()):
            return
        self.last_usb = now

        def run():
            try:
                rt = psu_runtimes()
            except Exception as e:
                log(f"PSU USB read failed: {e}")
                rt = None
            self.runtime = (*rt, time.monotonic()) if rt else None  # never keep counting on a failed read
            self.usb_ok = rt is not None
            self.record = read_msi_record() or self.record

        self.usb_thread = threading.Thread(target=run, daemon=True)
        self.usb_thread.start()

    # --- retained drawing: build the static panel once, then only touch what changed ---
    def tip(self, items, text):
        """Explain an element in plain words in the LINK row while the pointer is on it."""
        for it in items if isinstance(items, (list, tuple)) else [items]:
            self.c.tag_bind(it, "<Enter>", lambda e, t=text: self.set_help(t), add="+")
            self.c.tag_bind(it, "<Leave>", lambda e: self.set_help(None), add="+")
        return items

    def set_help(self, text):
        self.help_text = text
        self.show_issue()

    def show_issue(self):
        issue, fix = self.link_now
        self.set("issue", text=issue or self.link_idle, fill=WARN if issue else SUB,
                 font=F(12, "cond_b") if issue else F(11, "cond"))
        self.move("issue", (self.issue_x if fix else W - 14, HEAD_H + LINK_H / 2))  # no button: use the free edge
        self.set("fix_btn", state="normal" if fix else "hidden")
        self.set("fix_btn_t", text=fix or "", state="normal" if fix else "hidden")
        # hover help covers the whole LINK row while the pointer is on something, then the row comes back
        shown = "normal" if self.help_text else "hidden"
        self.set("help_bg", state=shown)
        self.set("help_t", text=self.help_text or "", state=shown)

    def put(self, name, item):
        self.items[name] = item
        return item

    def dimmed(self, col):
        """Night mode: everything normal fades toward the background; warnings and alarms stay full strength."""
        if self.night and isinstance(col, str) and col.startswith("#") and col not in (BAD, WARN, BG, PANEL):
            return mix(col, BG, 0.45)
        return col

    def set(self, name, **kw):
        for k in ("fill", "outline"):
            if k in kw:
                kw[k] = self.dimmed(kw[k])
        key = tuple(sorted(kw.items()))
        if self.cache.get(name) != key:
            self.cache[name] = key
            self.c.itemconfig(self.items[name], **kw)

    def move(self, name, pts):
        key = tuple(round(p, 1) for p in pts)
        if self.cache.get("@" + name) != key:
            self.cache["@" + name] = key
            self.c.coords(self.items[name], *[p * SCALE for p in pts])

    def text(self, name, x, y, value="", color=S_VAL, size=11, kind="mono", anchor="w"):
        return self.put(name, self.c.create_text(x, y, text=value, fill=color, font=F(size, kind), anchor=anchor))

    def link_state(self, readings, age):
        """(issue text or None, button label or None, [(segment, status colour, text)])."""
        if readings is None:
            return ("Afterburner is offline.", "START AFTERBURNER",
                    [("AFTERBURNER", BAD, "DOWN"), ("GPUS", DIM, "-"), ("PIN SENSORS", DIM, "-"), ("12V READING", DIM, "-"),
                     ("PSU USB", DIM, "-")])
        ngpu = len(self.gpus)  # collect() has already grouped these readings
        npin, has12 = valid_pin_count(readings), has_rail_reading(readings)
        stale = not -STALE_S <= age <= STALE_S
        frozen = (self.reason or "").startswith("PSU readings frozen")
        segs = [("AFTERBURNER", WARN if stale else OK, "STALE" if stale else "LIVE"),
                ("GPUS", OK if ngpu >= 2 else WARN, f"{ngpu}/2"),
                ("PIN SENSORS", BAD if npin == 0 else WARN if frozen or npin < 12 else OK, f"{npin}/12"),
                ("12V READING", OK if has12 else WARN, "OK" if has12 else "MISSING"),
                ("PSU USB", DIM if self.usb_ok is None else OK if self.usb_ok else WARN,
                 "..." if self.usb_ok is None else "OK" if self.usb_ok else "NO REPLY")]
        if stale:
            return self.reason or "Afterburner readings are stale", "OPEN AFTERBURNER", segs
        if npin < 12:
            return "Enable all 12 PSU pin graphs in Afterburner.", "OPEN AFTERBURNER", segs
        if not has12:
            return "No 12 V reading: enable the PSU 12V graph", "OPEN AFTERBURNER", segs
        if self.reason:
            return (f"{self.reason}: restart Afterburner" if self.reason.startswith("PSU readings frozen")
                    else self.reason), "OPEN AFTERBURNER", segs
        if ngpu < 2:
            return "GPU readings missing: enable GPU graphs in Afterburner", "OPEN AFTERBURNER", segs
        return None, None, segs

    def render(self, frame):
        readings, faults, age = frame or (None, [], 0)
        gpu_sig = tuple((k, self.gpus[k]["name"]) for k in sorted(self.gpus)) if readings else ()
        sig = (readings is None, gpu_sig, tuple((k, len(v)) for k, v in sorted(self.pins.items())),
               tuple(sorted(self.cable_map.items())),
               time.monotonic() < self.confirm_until, datetime.date.today(), round(SCALE, 3), self.view, self.night)
        if sig != self.sig:
            self.build(readings is not None)
            self.sig = sig
        self.update(readings, faults, age)

    def build(self, live):
        c = self.c
        c.delete("all")
        HOT.clear()  # a rebuild destroys the buttons the set remembers
        self.items, self.cache, self.fan_specs, self.flow_specs, self.flow_shown = {}, {}, [], [], set()  # new dots start hidden
        c.create_rectangle(0, 0, W - 1, self.ph() - 1, fill=PANEL, outline=LINE)
        # header
        c.create_rectangle(1, 1, W - 2, HEAD_H - 1, fill=HEADER, outline="")
        c.create_line(1, HEAD_H, W - 1, HEAD_H, fill=LINE)
        # the logo (same drawing as substashen.ico, see launcher\make_icon.py): bus, two breakers, cyan loads
        u, gy = 1.4, HEAD_H / 2 - 8 * 1.4  # 16-unit design grid at 22 layout units, centred; content spans grid x 3-13
        G = lambda x, y: (14 + (x - 3) * u, gy + y * u)
        c.create_rectangle(*G(3, 2.6), *G(4.9, 13.4), fill=LOGO_EDGE, outline="")
        for y in (5.6, 10.4):
            c.create_rectangle(*G(4.9, y - 0.55), *G(11.6, y + 0.55), fill=S_BUS, outline="")
            c.create_rectangle(*G(6.4, y - 1.5), *G(9.4, y + 1.5), fill=BG, outline=LOGO_EDGE, width=1.2 * SCALE)
            c.create_rectangle(*G(11.6, y - 1.35), *G(13, y + 1.35), fill=S_ID, outline="")
        self.tip(c.create_text(36, HEAD_H / 2, text=APP.upper(), fill=TXT, font=F(14, "mono_b"), anchor="w"),
                 "Keys: T test  D data  M minimize  C size (full/standard)  N night  O see-through.  Double-click header: size.")
        pin_label = c.create_text(150, HEAD_H / 2, text="HIGHEST PIN", fill=S_LBL, font=F(11, "cond"), anchor="w")
        pin_value = self.text("worst", 236, HEAD_H / 2, "", S_VAL, 19, "mono_b")
        self.tip([pin_label, pin_value], "Highest pin current. Limit: 8 A.")
        self.text("worst_sub", 466, HEAD_H / 2, "", SUB, 12)
        c.create_line(136, HEAD_H / 2 - 10, 136, HEAD_H / 2 + 10, fill=LINE)
        # highest-pin gauge inline between the value and its caption: 0-10 A, caution zone shaded, 8 A limit ticked
        hx0, hx1, hy = 318, 450, HEAD_H / 2
        hx = lambda a: hx0 + (hx1 - hx0) * a / 10
        c.create_rectangle(hx0, hy - 3, hx1, hy + 3, fill=GRID, outline="")
        c.create_rectangle(hx(PIN_WARN_A), hy - 3, hx(PIN_MAX_A), hy + 3, fill=mix(WARN, BG, 0.8), outline="")
        self.put("hbar", c.create_rectangle(hx0, hy - 3, hx0, hy + 3, fill=S_VAL, outline=""))
        c.create_line(hx(PIN_MAX_A), hy - 7, hx(PIN_MAX_A), hy + 7, fill=LIMIT_MARK, width=1.5 * SCALE)
        self.tip(self.items["hbar"], "Highest pin now, on a 0-10 A scale. Amber zone 6-8 A, tick = 8 A limit.")
        self.hbar_x = (hx0, hx1, hy)
        x = W - 14
        self.data_btn = {}
        if time.monotonic() < self.confirm_until:  # in-panel confirmation instead of a system dialog
            x = button(c, x, HEAD_H / 2, "KEEP RUNNING", self.cancel_quit, fg=TXT)
            x = button(c, x - 8, HEAD_H / 2, "CLOSE", self.quit, fg=BG, fill=BAD, edge=BAD)
            c.create_text(x - 12, HEAD_H / 2, text="STOP PROTECTION AND CLOSE?", fill=WARN, font=F(11, "cond_b"), anchor="e")
            x = x - 12 - font(11, "cond_b").measure("STOP PROTECTION AND CLOSE?") / SCALE - 20
        else:
            x = button(c, x, HEAD_H / 2, "X", self.ask_quit,
                       hover=lambda i: self.tip(i, "Close Substashen (asks first). Protection stops while it's closed."))
            x = button(c, x - 6, HEAD_H / 2, "\u2013", self.minimize,
                       hover=lambda i: self.tip(i, "Minimize to the taskbar. Protection keeps running."))
            x = button(c, x - 6, HEAD_H / 2, "DATA", self.toggle_table, store=self.data_btn,
                       hover=lambda i: self.tip(i, "Show or hide every raw reading as a table."))
            x = button(c, x - 6, HEAD_H / 2, "TEST", self.test_alert, fg=SUB, fill=HEADER, edge=HEADER,
                       hover=lambda i: self.tip(i, "Ring the alarm and show the alert screen. Nothing is closed."))
            x = button(c, x - 6, HEAD_H / 2, "RELAUNCH", self.relaunch, fg=SUB, fill=HEADER, edge=HEADER,
                       hover=lambda i: self.tip(i, "Close and reopen Substashen (e.g. after an update). "
                                                   "Protection pauses for a few seconds.")) - 18
        sq = x - font(12, "mono_b").measure("NOT PROTECTED") / SCALE - 30  # reserve padding at small zooms
        self.put("status_bg", c.create_rectangle(sq - 10, HEAD_H / 2 - 12, x + 10, HEAD_H / 2 + 12,
                                                 fill=HEADER, outline=LINE))
        self.put("status_sq", c.create_rectangle(sq, HEAD_H / 2 - 5, sq + 10, HEAD_H / 2 + 5, fill=OK, outline=""))
        self.tip(self.text("status", sq + 18, HEAD_H / 2, "", OK, 12, "mono_b", "w"),
                 "Check Link for sensor issues and warnings. Internal errors are logged in substashen.log.")
        # link row: is the data path healthy, and what to do if not
        ly = HEAD_H + LINK_H / 2
        c.create_rectangle(1, HEAD_H + 1, W - 2, HEAD_H + LINK_H - 1, fill=SURFACE, outline="")
        c.create_line(0, HEAD_H + LINK_H, W, HEAD_H + LINK_H, fill=LINE)
        self.tip(c.create_text(14, ly, text="LINK", fill=TXT2, font=F(11, "cond_b"), anchor="w"),
                 "Data links: Afterburner freshness, GPUs seen, pin sensors, PSU 12 V reading, PSU USB.")
        x = 52
        for i, (label, widest) in enumerate((("AFTERBURNER", "STALE"), ("GPUS", "2/2"), ("PIN SENSORS", "12/12"),
                                             ("12V READING", "MISSING"), ("PSU USB", "NO REPLY"))):
            self.put(f"seg{i}_sq", c.create_rectangle(x, ly - 4, x + 8, ly + 4, fill=DIM, outline=""))
            label_item = self.text(f"segl{i}", x + 13, ly, label, SUB, 11, "cond_b")
            vx = x + 13 + font(11, "cond_b").measure(label) / SCALE + 8
            value_item = self.text(f"seg{i}", vx, ly, "", TXT2, 11)
            self.tip([self.items[f"seg{i}_sq"], label_item, value_item], LINK_HELP[i])
            x = vx + font(11).measure(widest) / SCALE + 16
        bx = W - 14
        bw = font(10, "mono_m").measure("START AFTERBURNER") / SCALE + 16
        self.put("fix_btn", c.create_rectangle(bx - bw, ly - 9, bx, ly + 9, fill=WARN, outline=""))
        self.text("fix_btn_t", bx - bw / 2, ly, "", BG, 10, "mono_m", "center")
        for n in ("fix_btn", "fix_btn_t"):
            c.tag_bind(self.items[n], "<Button-1>", lambda e: self.open_afterburner())
        self.issue_x = bx - bw - 12
        self.text("issue", self.issue_x, ly, "", WARN, 12, "cond_b", "e")
        self.put("help_bg", c.create_rectangle(1, HEAD_H + 1, W - 2, HEAD_H + LINK_H - 1, fill=HEADER, outline="",
                                               state="hidden"))
        self.text("help_t", 14, ly, "", TXT, 12, "cond_b", "w")
        c.itemconfig(self.items["help_t"], state="hidden")
        if not live:
            my = (DIAG_Y + self.ph()) / 2
            c.create_text(W / 2, my - 50, text="Pin currents can't be read", fill=WARN, font=F(24, "cond_b"))
            c.create_text(W / 2, my + 20, fill=TXT2, font=F(15, "cond"), justify="center",
                          text="MSI Afterburner isn't running, so GPU programs won't be closed if a pin overheats.\n"
                               "Press Start Afterburner above. This panel reconnects by itself.\n\n"
                               "Still nothing? Enable the PSU plugin and its graphs in Afterburner: Settings > Monitoring.")
        else:
            self.build_diagram()
            if self.view == "full":
                self.build_lower()
        self.style_data_btn()  # a rebuild must re-light DATA while the table is open
        hh = self.ph()
        for d in (4, 8, 12):  # resize grip
            c.create_line(W - 3 - d, hh - 3, W - 3, hh - 3 - d, fill=SUB)
        if self.night:  # one pass over the static drawing; dynamic values are dimmed in set()
            for it in c.find_all():
                for opt in ("fill", "outline"):
                    try:
                        v = c.itemcget(it, opt)
                    except tk.TclError:
                        continue
                    if v and v != self.dimmed(v):
                        c.itemconfig(it, **{opt: self.dimmed(v)})
        c.scale("all", 0, 0, SCALE, SCALE)

    def build_diagram(self):
        c = self.c
        section(c, 0, DIAG_Y, "Power path")
        x = W - 14  # colour legend, right-aligned: what the pin colours mean
        for label, col in ((f"> {PIN_MAX_A:.0f} A LIMIT", BAD), (f"\u2265 {PIN_WARN_A:.0f} A CAUTION", WARN)):
            c.create_text(x, DIAG_Y + 16, text=label, fill=S_LBL, font=F(11, "cond"), anchor="e")
            x -= font(11, "cond").measure(label) / SCALE + 6
            c.create_rectangle(x - 9, DIAG_Y + 12, x, DIAG_Y + 21, fill=col, outline="")
            x -= 22
        # source: the PSU
        px0, py0, px1, py1 = 14, DIAG_Y + 40, 196, DIAG_Y + 344
        self.tip(c.create_rectangle(px0, py0, px1, py1, outline=S_EQ, fill=SURFACE),
                 "The power supply's own live readings (Afterburner's MSI PSU plugin).")
        c.create_text(px0 + 10, py0 + 16, text="PSU1", fill=S_ID, font=F(14, "mono_b"), anchor="w")
        c.create_text(px0 + 10, py0 + 34, text="MPG AI1300TS", fill=S_NAME, font=F(11, "mono_m"), anchor="w")
        for k, lab in enumerate(("OUTPUT", "EFFICIENCY", "TEMPERATURE", "FAN")):
            y = py0 + 84 + k * 60
            c.create_line(px0 + 10, y - 30, px1 - 10, y - 30, fill=GRID)
            c.create_text(px0 + 10, y - 4, text=lab, fill=S_LBL, font=F(11, "cond"), anchor="w")
            self.text(f"psu{k}", px1 - 10, y - 4, "", S_VAL, 16, "mono_m", "e")
            self.text(f"psus{k}", px1 - 10, y + 17, "", DIM, 11, "mono", "e")  # today: avg and max (min for efficiency)
        bus_x, bus_y0, bus_y1 = 232, DIAG_Y + 52, DIAG_Y + 312
        c.create_line(px1, DIAG_Y + 194, bus_x, DIAG_Y + 194, fill=S_BUS, width=2 * SCALE)
        self.tip(c.create_line(bus_x, bus_y0, bus_x, bus_y1, fill=S_BUS, width=5 * SCALE),
                 "PSU +12V output. Must stay 11.6-12.6 V; outside that for 3 fresh samples (about 3 s) raises a warning.")
        by = bus_y0 - 10
        c.create_text(bus_x + 12, by, text="+12V BUS", fill=S_ID, font=F(12, "mono_b"), anchor="w")
        self.text("bus_u", bus_x + 96, by, "", S_VAL, 16, "mono_m")
        # the allowed range, styled like the header gauge: 11.3-12.9 V track, safe band, limit ticks, live needle
        rx0, rx1, ry = 420, 650, by  # ends on the cable output lines below
        sx = lambda v: rx0 + (min(max(v, 11.3), 12.9) - 11.3) / 1.6 * (rx1 - rx0)
        self.rail_y = ry
        rail = c.create_rectangle(rx0, ry - 3, rx1, ry + 3, fill=GRID, outline="")
        c.create_rectangle(sx(V_MIN), ry - 3, sx(V_MAX), ry + 3, fill=SAFE_BAND, outline="")
        for v in (V_MIN, V_MAX):
            c.create_line(sx(v), ry - 7, sx(v), ry + 7, fill=LIMIT_MARK, width=1.5 * SCALE)
            c.create_text(sx(v), ry + 15, text=f"{v:.1f}", fill=LIMIT_MARK, font=F(11))
        self.put("u_mark", c.create_rectangle(0, 0, 0, 0, fill=TXT, outline=""))
        self.tip([rail, self.items["u_mark"]], f"+12 V on a 11.3-12.9 V scale. Safe band {V_MIN}-{V_MAX} V "
                 "between the ticks; the white needle is now.")
        for jy in [DIAG_Y + 194] + list(FEEDER_Y.values()):  # junction dots where the PSU feed and each cable join
            c.create_oval(bus_x - 4.5, jy - 4.5, bus_x + 4.5, jy + 4.5, fill=S_BUS, outline="")
        self.rail_sx = sx
        for n, yf in FEEDER_Y.items():
            self.build_feeder(n, yf, bus_x)

    def flow_path(self, key, skey, pts, gate, base, slope):
        """Dots travelling a polyline (moved by animate) so a loaded cable visibly carries current.
        skey names the strand's current in flow_amps; gate/base/slope are its motion envelope."""
        ends, segments, total = [], [], 0.0
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            dx, dy = x1 - x0, y1 - y0
            length = math.hypot(dx, dy)
            inv = 1 / max(length, 1e-9)
            segments.append((total, x0 * SCALE, y0 * SCALE, dx * SCALE * inv, dy * SCALE * inv))
            total += length
            ends.append(total)
        dots = [self.c.create_oval(0, 0, 0, 0, fill=FLOW, outline="", state="hidden", stipple="gray50")
                for _ in range(int(total // FLOW_GAP) + 1)]
        self.flow_specs.append((key, skey, ends, segments, total, dots, gate, base, slope))

    def build_feeder(self, n, yf, bus_x):
        c = self.c
        c.create_line(bus_x, yf, 256, yf, fill=S_BUS, width=2 * SCALE)
        self.put(f"brk{n}", c.create_rectangle(256, yf - 8, 272, yf + 8, fill=BAD, outline=S_BUS))
        self.tip(self.items[f"brk{n}"], f"Cable {n}. Flashes red if the PSU's own Safeguard+ flags this cable.")
        c.create_text(264, yf - 24, text=f"CABLE {n}", fill=S_ID, font=F(11, "mono_b"))
        c.create_line(272, yf, 292, yf, fill=S_BUS, width=2 * SCALE)
        vals = self.pins.get(n, [])
        for k, (pin, _a) in enumerate(vals):
            yk = yf + (k - (len(vals) - 1) / 2) * 17
            self.put(f"cond{n}_{k}", c.create_line(292, yf, 308, yk, 556, yk, 572, yf, fill=S_BUS, width=1.4 * SCALE))
            row = c.create_rectangle(312, yk - 8, 554, yk + 8, fill=BG, outline="")
            help_txt = (f"Cable {n} pin {pin}: current in this wire. Amber from {PIN_WARN_A:.0f} A. Over {PIN_MAX_A:.0f} A "
                        f"twice (or once over {PIN_HARD_A:.0f} A) closes GPU programs. Notch above the bar = today's peak.")
            c.create_text(314, yk, text=f"P{pin}", fill=S_ID, font=F(11, "mono_m"), anchor="w")
            c.create_rectangle(348, yk - 1.5, 486, yk + 1.5, fill=GRID, outline="")
            self.put(f"bar{n}_{k}", c.create_rectangle(348, yk - 4, 348, yk + 4, fill=BAR_OK, outline=""))
            # today's peak: a notch above the bar (max-hold), so a short spike stays visible after it passes
            self.put(f"pk{n}_{k}", c.create_line(348, yk - 7, 348, yk - 3, fill=TXT2, width=2 * SCALE, state="hidden"))
            lim = 348 + 138 * PIN_MAX_A / 10
            c.create_line(lim, yk - 6, lim, yk + 6, fill=LIMIT_MARK, width=1.5 * SCALE)
            self.text(f"val{n}_{k}", 550, yk, "", S_VAL, 13, "mono_m", "e")
            self.tip([row, self.items[f"bar{n}_{k}"], self.items[f"val{n}_{k}"]], help_txt)
            # one strand per conductor: pulses at this pin's own rate, so uneven sharing is visible as motion
            # only along the bar: a dot crossing the printed value reads as a decimal point or a colon
            self.flow_path(f"p{n}_{pin}", (n, pin), [(348, yk), (486, yk)],
                           FLOW_STRAND_MIN_A, 2, 1.6)
        # balance: a band from this cable's lowest to highest pin. Narrow = pins share evenly; wide = one pin
        # carries more than its share, the pattern that comes before a connector overheats.
        sy = yf + (len(vals) - 1) / 2 * 17 + 18
        self.spread_y = getattr(self, "spread_y", {})
        self.spread_y[n] = sy
        c.create_text(296, sy, text="SPREAD", fill=S_LBL, font=F(11, "cond"), anchor="w")
        c.create_rectangle(348, sy - 1.5, 486, sy + 1.5, fill=GRID, outline="")
        self.put(f"spr{n}", c.create_rectangle(348, sy - 4, 348, sy + 4, fill=IDLE_BAND, outline=""))
        self.put(f"sprm{n}", c.create_line(348, sy - 7, 348, sy + 7, fill=TXT, width=1.5 * SCALE))
        self.text(f"sprv{n}", 550, sy, "", S_VAL, 12, "mono_m", "e")
        self.tip([self.items[f"spr{n}"], self.items[f"sprv{n}"]],
                 f"Cable {n} balance: band = lowest to highest pin, tick = average. Narrow is good; "
                 f"wide means uneven sharing. Caution at {IMB_SPREAD_A:.0f} A apart with the cable at {IMB_MIN_TOTAL_A:.0f} A or more.")
        if n == "1":  # one amp scale under cable 1 serves the bars and the balance strip of both cables
            for amps in (0, 4, 8, 10):
                c.create_text(348 + 138 * amps / 10, sy + 16, text=f"{amps} A" if amps == 10 else str(amps),
                              fill=LIMIT_MARK if amps == 8 else DIM, font=F(11))
        c.create_line(572, yf, 650, yf, fill=S_BUS, width=2 * SCALE)
        # the whole trail in motion: in from the bus, through the six bars above, out to the card
        self.flow_path(f"i{n}", (n, "tr"), [(bus_x, yf), (292, yf)], FLOW_MIN_A, 3, 0.5)
        self.flow_path(f"o{n}", (n, "out"), [(572, yf), (650, yf)], FLOW_MIN_A, 3, 0.5)
        self.text(f"fi{n}", 588, yf - 15, "", S_VAL, 13, "mono_m")  # cable total current, above the line
        self.text(f"fp{n}", 588, yf + 15, "", S_VAL, 13, "mono_m")  # and the watts it carries, below
        self.tip([self.items[f"fi{n}"], self.items[f"fp{n}"]], f"Cable {n} total: current and watts delivered to the card.")
        # the load: the card this cable feeds
        g = self.cable_map.get(n)
        gpu = self.gpus.get(g)
        if not gpu:
            c.create_text(660, yf, text="NO GPU DATA", fill=WARN, font=F(11, "cond_b"), anchor="w")
            return
        parts = gpu["name"].split(":")
        brand = parts[2].strip() if len(parts) > 2 else ""
        specs = draw_gpu_art(c, 664, yf - 34, 176, 68, "msi" if brand == "MSI" else "dell",
                             [self.fan_angle[(g, i)] for i in range(3)])
        self.fan_specs += [((g, i), *spec) for i, spec in enumerate(specs)]
        gx = 858
        self.tip(c.create_text(gx, yf - 60, text=f"GPU{g}", fill=S_ID, font=F(14, "mono_b"), anchor="w"),
                 f"GPU{g}: MEMORY = its GDDR7 memory temperature, amber from {MEM_WARN_C} °C. RTX 50 cards have no hotspot "
                 f"sensor. ↑ = today's highest. Core clock, memory clock and voltage are shown below the readouts; everything else is in DATA.")
        # card model above its drawing; the cards don't report a model name, so settings.json "gpu_models" can set it
        gm = self.settings.get("gpu_models")
        model = gm.get(brand) if isinstance(gm, dict) else None  # hand-edited: anything but text is ignored
        model = model.strip() if isinstance(model, str) and model.strip() else f"{brand} {parts[1].replace('NVIDIA', '').strip() if len(parts) > 1 else ''}"
        c.create_text(664, yf - 46, text=model.upper(), fill=S_NAME, font=F(11, "mono_m"), anchor="w")
        for r, labs in enumerate((("TEMP", "MEMORY", "POWER"), ("FANS", "VRAM", "LOAD"))):
            y = yf - 22 + r * 46
            for col, (lab, dx) in enumerate(zip(labs, GPU_COLS)):
                lab_i = c.create_text(gx + dx, y - 12, text=lab, fill=S_LBL, font=F(11, "cond"), anchor="w")
                self.text(f"g{g}_{r}{'abc'[col]}", gx + dx, y + 9, "", S_VAL, 16, "mono_m")
                if r == 0:  # today's highest, right after the TEMP / MEMORY / POWER label ("↑" = max today)
                    lx = gx + dx + (c.bbox(lab_i)[2] - c.bbox(lab_i)[0]) / SCALE + 5  # text is in pixels already
                    self.text(f"g{g}_max{col}", lx, y - 12, "", DIM, 11)
        # live core / memory clock and voltage: what the card runs right now, between the readouts and the settings row
        for x, k, lab, tip in ((TUNE_COLS[0], 0, "CORE CLK", f"GPU{g}: live core clock, as MSI Afterburner reports it. The row below shows the offsets Afterburner has applied on top of the stock clocks."),
                               (TUNE_COLS[2], 1, "MEM CLK", f"GPU{g}: live memory clock, as MSI Afterburner reports it. The row below shows the offsets Afterburner has applied on top of the stock clocks."),
                               (TUNE_COLS[1], 2, "VOLTAGE", f"GPU{g}: live core voltage in millivolts. From MSI Afterburner when it publishes one; otherwise read straight from the card via NVAPI.")):
            cy = yf + 58
            self.tip(c.create_text(x, cy, text=lab, fill=S_LBL, font=F(11, "cond"), anchor="w"), tip)
            self.text(f"g{g}_clk{k}", x + font(11, "cond").measure(lab) / SCALE + 8, cy, "", S_VAL, 12, "mono")
        # what Afterburner has applied: one quiet line under the drawing and the readouts
        for k, x, lab in ((0, TUNE_COLS[1], "POWER LIMIT"), (1, TUNE_COLS[0], "CORE OFFSET"), (2, TUNE_COLS[2], "MEM OFFSET"),
                          (3, TUNE_COLS[3], "TEMP LIMIT")):
            c.create_text(x, yf + 86, text=lab, fill=S_LBL, font=F(11, "cond"), anchor="w")
            self.tip(self.text(f"g{g}_oc{k}", x + font(11, "cond").measure(lab) / SCALE + 8, yf + 86, "", S_VAL, 12, "mono"),
                     f"GPU{g}: settings MSI Afterburner has applied (read only). Power limit is % of the card's "
                     f"{GPU_TDP_W} W default (75% = {GPU_TDP_W * 75 // 100} W); offsets are added to stock clocks; "
                     f"n/a = this card doesn't expose it.")

    def build_lower(self):
        c = self.c
        self.trace_box = {}
        y0 = LOW_Y
        c.create_rectangle(1, y0 + 1, W - 2, H - 2, fill=SURFACE, outline="")
        c.create_line(0, y0, W, y0, fill=LINE)
        c.create_line(746, y0, 746, H, fill=LINE)
        # trends, 90 s, each auto-scaled to a round full-scale so idle and load are both readable
        section(c, 0, y0, "Last 90 seconds")
        rows = [("worst", "HIGHEST PIN", "A")] + [(g, f"GPU{g} POWER", "W") for g in sorted(self.gpus)[:2]]
        for i, (key, label, unit) in enumerate(rows):
            ty0, ty1 = y0 + 48 + i * 52, y0 + 78 + i * 52  # label row sits clear above the plot and its limit line
            tx0, tx1 = 14, 746 - 56
            c.create_text(tx0, ty0 - 11, text=label, fill=S_LBL, font=F(11, "cond"), anchor="w")
            self.text(f"peak{key}", tx1, ty0 - 11, "", TXT2, 11, "mono", "e")
            c.create_line(tx0, ty1, tx1, ty1, fill=GRID)
            self.text(f"top{key}", 746 - 14, ty0, "", SUB, 10, "mono", "e")
            if key == "worst":  # the 8 A limit, drawn whenever it falls inside the current scale
                self.put("limworst", c.create_line(tx0, ty0, tx1, ty0, fill=LIMIT_MARK, dash=(4, 3), state="hidden"))
            self.put(f"trace{key}", c.create_line(0, 0, 0, 0, fill=TXT2, width=1.4 * SCALE, state="hidden"))
            self.put(f"tip{key}", c.create_rectangle(0, 0, 0, 0, fill=TXT, outline="", state="hidden"))
            self.trace_box[key] = (tx0, tx1, ty0, ty1, unit)
        # energy
        section(c, 746, y0, "Energy")
        for k, lab in enumerate(("PSU ON FOR", "PSU LIFETIME", "TOTAL ENERGY")):
            c.create_text(760, y0 + 37 + k * 52, text=lab, fill=S_LBL, font=F(11, "cond"), anchor="w")
            self.text(f"en{k}", 760, y0 + 58 + k * 52, "", S_VAL, 16, "mono_m")
        today = datetime.date.today()
        self.days = [today - datetime.timedelta(d) for d in range(6, -1, -1)]
        bx0, bx1 = 900, W - 14
        c.create_text(bx0, y0 + 37, text="ENERGY PER DAY (kWh)", fill=S_LBL, font=F(11, "cond"), anchor="w")
        bw = (bx1 - bx0) / 7
        self.ebox = (bx0, bw, y0 + 60, H - 26)  # headroom: the tallest bar's value clears the caption
        c.create_line(bx0, H - 26, bx1, H - 26, fill=LINE)
        for k, d in enumerate(self.days):
            cx = bx0 + (k + 0.5) * bw
            self.put(f"ebar{k}", c.create_rectangle(0, 0, 0, 0, fill=TXT2 if k == 6 else BAR_OK, outline=""))
            self.text(f"eval{k}", cx, H - 40, "", TXT2 if k == 6 else SUB, 10, "mono", "s")
            c.create_text(cx, H - 14, text=d.strftime("%a").upper(), fill=TXT if k == 6 else SUB, font=F(10, "mono_m"))
        self.text("enote", (bx0 + bx1) / 2 - bw / 2, (y0 + 60 + H - 26) / 2, "", DIM, 11, "cond", "center")

    def update(self, readings, faults, age):
        if self.error:
            state, color = "ERROR", BAD
        elif any(f["kind"] in ("pin", "volt") for f in faults):
            state, color = "FAULT", BAD
        elif self.reason:
            state, color = "NOT PROTECTED", WARN
        elif self.warnings:
            state, color = "WARNING", WARN
        else:
            state, color = "PROTECTED", OK
        self.set("status", text=state, fill=color)
        self.set("status_sq", fill=color)
        self.set("status_bg", fill=mix(HEADER, color, 0.12), outline=mix(HEADER, color, 0.46))
        a = self.arrivals
        gaps = sorted(y - x for x, y in zip(a, list(a)[1:]))
        interval = f"Sensor interval {gaps[len(gaps) // 2]:.1f} s" if gaps else ""
        if age > SLOW_S:  # late but not stopped: say so instead of raising a false "not protected"
            interval = f"Afterburner is slow: readings are {age:.0f} s old"
        self.link_idle = "  ·  ".join(part for part in ("DEMO" if DEMO else "", interval) if part)
        issue, fix, segs = self.link_state(readings, age)
        if self.error:
            issue, fix = f"Internal error: {self.error[:70]}. Details in substashen.log.", None
        elif not issue and self.warnings:  # warn-only rules: say what, nothing to click
            issue = next(iter(self.warnings.values()))
        calm = not issue and all(col == OK for _l, col, _v in segs)  # all fine: one line, no indicator clutter
        for i, (label, col, val) in enumerate(segs):
            shown = "hidden" if self.error else "normal" if not calm or i == 0 else "hidden"
            self.set(f"seg{i}_sq", fill=col, state=shown)
            self.set(f"segl{i}", text="ALL LINKS LIVE" if calm else label, fill=SUB, state=shown)
            self.set(f"seg{i}", text=val, fill=col if col != OK else TXT2, state="hidden" if calm or self.error else "normal")
        self.link_now = (issue, fix)
        self.show_issue()
        self.c.update_idletasks()  # repaint each region on its own: Tk merges all changes into one box
        self.flow_amps.clear()  # pulses mean live current: none while data is gone, stale or frozen
        psu, v12 = self.psu, self.psu.get("+12V")
        stale = not -STALE_S <= age <= STALE_S or (self.reason or "").startswith("PSU readings frozen")
        self.vcol = V = DIM if stale else S_VAL  # stale values dim instead of looking live, even over a limit
        every = [(a, n, p) for n, v in self.pins.items() for p, a in v] if readings is not None else []
        if every:
            a, n, p = max(every)
            col = level(a, PIN_WARN_A, PIN_MAX_A)
            self.set("worst", text=f"{a:.2f} A", fill=V if (col == TXT2 or stale) else col)
            hx0, hx1, hy = self.hbar_x
            self.move("hbar", (hx0, hy - 3, hx0 + (hx1 - hx0) * min(a, 10) / 10, hy + 3))
            self.set("hbar", fill=V if (col == TXT2 or stale) else col)
            self.set("worst_sub", text=f"{a / PIN_MAX_A * 100:.0f}% of limit  ·  cable {n} pin {p}")
        else:
            self.set("worst", text="-", fill=DIM)
            self.set("worst_sub", text="no pin data")
            hx0, _hx1, hy = self.hbar_x
            self.move("hbar", (hx0, hy - 3, hx0, hy + 3))  # no data: empty, never a stale reading
        if readings is None:
            return
        vals = (f"{num(psu.get('PSU Power Out'))} W", f"{num(psu.get('PSU Efficiency'), 1)} %",
                f"{num(psu.get('PSU Temperature'))} \u00b0C", f"{num(psu.get('PSU Fan'))} rpm")
        st = self.day_stats.get("psu", {})
        for k, v in enumerate(vals):
            col = level(psu.get("PSU Temperature") or 0, 60, 75) if k == 2 else V
            self.set(f"psu{k}", text=v, fill=V if (col == TXT2 or stale) else col)
            if int(time.time()) % 10 and f"psus{k}" in self.cache:  # day stats drift slowly: redraw every 10 s
                continue
            a = st.get(PSU_KEYS[k])
            nd, unit = (1, "%") if k == 1 else (0, ("W", "", "°C", "rpm")[k])
            self.set(f"psus{k}", text="" if not a else
                     f"avg {a[0] / a[1]:,.{nd}f} · {'min' if k == 1 else 'max'} {a[2] if k == 1 else a[3]:,.{nd}f} {unit}".rstrip())
        ok12 = v12 is None or V_MIN <= v12 <= V_MAX
        self.set("bus_u", text=f"{num(v12, 3)} V", fill=V if ok12 else BAD)
        if v12 is not None:
            mx = self.rail_sx(v12)
            ry = self.rail_y
            self.move("u_mark", (mx - 1.5, ry - 8, mx + 1.5, ry + 8))
            self.set("u_mark", fill=TXT if ok12 else BAD)
        self.c.update_idletasks()
        blink = int(time.time()) % 2 == 0
        for n in FEEDER_Y:
            vals = self.pins.get(n, [])
            status = psu.get(f"12V-2x6_{n} Alarm") or 0
            self.set(f"brk{n}", fill=(BAD if blink else BG) if status else BG)  # red only on a real alarm
            total = sum(a for _, a in vals)
            self.set(f"fi{n}", text=f"{total:.1f} A" if vals else "-", fill=V if vals else DIM)
            if not (stale or (self.reason or "").startswith("PSU readings frozen")):
                self.flow_amps[(n, "tr")] = self.flow_amps[(n, "out")] = total
                for _pin, a in vals:
                    self.flow_amps[(n, _pin)] = a
            self.set(f"fp{n}", text=f"{total * v12:,.0f} W" if vals and v12 else "-", fill=V if vals else DIM)
            for k, (_pin, a) in enumerate(vals):
                col = level(a, PIN_WARN_A, PIN_MAX_A)
                live = V if (col == TXT2 or stale) else col
                self.set(f"cond{n}_{k}", fill=S_BUS if col == TXT2 else col)
                yk = FEEDER_Y[n] + (k - (len(vals) - 1) / 2) * 17
                self.move(f"bar{n}_{k}", (348, yk - 4, 348 + 138 * min(a, 10) / 10, yk + 4))
                self.set(f"bar{n}_{k}", fill=BAR_OK if (col == TXT2 or stale) else col)
                self.set(f"val{n}_{k}", text=f"{a:.2f}", fill=live)
                pk = self.day_stats["pin_peak"].get((n, _pin))
                if pk is not None:
                    px = 348 + 138 * min(pk, 10) / 10
                    self.move(f"pk{n}_{k}", (px, yk - 7, px, yk - 3))
                    pcol = level(pk, PIN_WARN_A, PIN_MAX_A)
                    # only when it says something: a peak well above now, not a speck at the end of every idle bar
                    self.set(f"pk{n}_{k}", fill=TXT2 if pcol == TXT2 else pcol,
                             state="normal" if pk - a >= 0.3 else "hidden")
            if vals and n in getattr(self, "spread_y", {}):
                amps = [a for _, a in vals]
                lo, hi, avg, sy = min(amps), max(amps), sum(amps) / len(amps), self.spread_y[n]
                spread = hi - lo
                loaded = sum(amps) >= IMB_MIN_TOTAL_A
                col = WARN if loaded and spread >= IMB_SPREAD_A else IDLE_BAND
                x = lambda a: 348 + 138 * min(a, 10) / 10
                self.move(f"spr{n}", (x(lo), sy - 4, max(x(hi), x(lo) + 2), sy + 4))
                self.set(f"spr{n}", fill=col)
                self.move(f"sprm{n}", (x(avg), sy - 7, x(avg), sy + 7))
                self.set(f"sprv{n}", text=f"{spread:.2f}", fill=V if col == IDLE_BAND else WARN)
            self.c.update_idletasks()
            g = self.cable_map.get(n)
            gpu = self.gpus.get(g)
            if gpu:
                self.update_gpu(g, gpu["v"])
                self.c.update_idletasks()
        if any(a >= FLOW_STRAND_MIN_A for a in self.flow_amps.values()) and not getattr(self, "anim_job", None):
            self.anim_t = time.monotonic()
            self.animate()
        if self.view != "full":  # trend and energy rows aren't drawn
            return
        # trends
        for g, (tx0, tx1, ty0, ty1, unit) in getattr(self, "trace_box", {}).items():
            h = self.hist[g]
            fmt = "{:>4.1f}" if unit == "A" else "{:>3.0f}"  # fixed width: the text doesn't shift
            pad = lambda w: fmt.format(w) if w is not None else "  -"
            self.set(f"peak{g}", text=f"NOW {pad(h[-1] if h else None)} {unit}   PEAK {pad(max(h) if h else None)} {unit}")
            steps = (1, 2, 4, 8, 10) if unit == "A" else (60, 120, 240, 360)
            top = next((st for st in steps if (max(h) if h else 0) <= st * 0.9), steps[-1])  # round full scale
            self.set(f"top{g}", text=f"{top:g} {unit}")
            if g == "worst":
                ly = ty1 - PIN_MAX_A / top * (ty1 - ty0)
                self.move("limworst", (tx0, ly, tx1, ly))
                self.set("limworst", state="normal" if PIN_MAX_A <= top else "hidden")
            # redrawing the traces was ~60% of the app's CPU; on a 90 s graph a 3 s step looks the same
            rescaled = self.cache.get("top" + g) != top
            self.cache["top" + g] = top
            if len(h) < 2 or (not rescaled and int(time.time()) % TRACE_EVERY_S and self.cache.get("@trace" + g)):
                continue
            step = (tx1 - tx0) / (h.maxlen - 1)
            pts = [p for k, w in enumerate(h) for p in (tx1 - (len(h) - 1 - k) * step,
                                                       ty1 - min(max(w, 0), top) / top * (ty1 - ty0))]
            self.move(f"trace{g}", pts)
            self.move(f"tip{g}", (pts[-2] - 2, pts[-1] - 2, pts[-2] + 2, pts[-1] + 2))
            for part in ("trace", "tip"):
                self.set(f"{part}{g}", state="normal")
        self.c.update_idletasks()
        # energy: PSU runtime counters (USB) + MSI Center's kWh record; nothing logged by Substashen
        if self.runtime:
            on, total, at = self.runtime
            on += time.monotonic() - at  # count on between the once-a-minute reads
            self.set("en0", text=f"{int(on // 3600)}h {int(on % 3600 // 60):02d}m", fill=S_VAL)
            self.set("en1", text=f"{(total + time.monotonic() - at) / 3600:,.0f} h", fill=S_VAL)
        else:
            self.set("en0", text="reading..." if self.usb_ok is None else "no USB reply", fill=SUB)
            self.set("en1", text="-", fill=SUB)
        kwh = self.record.get("kwh_total")
        self.set("en2", text=f"{kwh:,.1f} kWh" if kwh is not None and math.isfinite(kwh) else "no MSI record")
        daily = self.record.get("daily", {})
        kw = [daily.get(d, 0.0) for d in self.days]
        bx0, bw, bt, bb = self.ebox
        top = max(max(kw), 0.1)
        for k, v in enumerate(kw):
            yv = bb - v / top * (bb - bt - 14)
            self.move(f"ebar{k}", (bx0 + k * bw + bw * 0.22, yv, bx0 + (k + 1) * bw - bw * 0.22, bb))
            self.move(f"eval{k}", (bx0 + (k + 0.5) * bw, yv - 3))
            self.set(f"eval{k}", text=f"{v:.2f}" if v > 0 else "")
        recorded = sum(1 for v in kw if v > 0)
        self.set("enote", text="" if recorded > 1 else "MSI Center has recorded\nonly today so far" if recorded and kw[6] > 0
                 else "MSI Center has recorded\n1 day of the last 7" if recorded else "no daily record yet")

    def update_gpu(self, g, v):
        rpm = (v.get("GPU Fan1") or 0, v.get("GPU Fan2", v.get("GPU Fan1")) or 0)
        for i in range(3):
            r = rpm[i == 1]
            # deg/s on screen, in proportion to the real rpm: a fast fan visibly outruns a slow one, up to the
            # aliasing ceiling where half the blade gap per frame would make them appear to turn backwards
            self.fan_speed[(g, i)] = 0.0 if r <= 0 else min(FAN_MAX_DPS, max(FAN_MIN_DPS, r * FAN_MAX_DPS / FAN_FULL_RPM))
        if any(self.fan_speed.values()) and not getattr(self, "anim_job", None):
            self.anim_t = time.monotonic()
            self.animate()
        temp, power = v.get("GPU Temperature"), v.get("GPU Power")
        V = getattr(self, "vcol", S_VAL)
        tcol, pcol = level(temp or 0, 75, 85), level(power or 0, GPU_TDP_W * 0.9, GPU_TDP_W)
        self.set(f"g{g}_0a", text=f"{num(temp)} \u00b0C", fill=V if tcol == TXT2 else tcol)
        self.set(f"g{g}_0c", text=f"{num(power)} W", fill=V if pcol == TXT2 else pcol)
        self.set(f"g{g}_1a", text=f"{num(max(rpm))} rpm" if any(rpm) else "stopped", fill=V)
        mt = self.memt.get((self.oc.get(g) or {}).get("bus"))  # GDDR7 temperature, matched to this card by PCI bus
        mcol = level(mt or 0, MEM_WARN_C, MEM_MAX_C)
        self.set(f"g{g}_0b", text=f"{mt:.0f} °C" if mt is not None else "-",
                 fill=DIM if mt is None else V if mcol == TXT2 else mcol)
        load, vram = v.get("GPU Core Load"), v.get("GPU Memory Allocated")
        self.set(f"g{g}_1c", text=f"{num(load)}%" if load is not None else "-", fill=V if load is not None else DIM)
        self.set(f"g{g}_1b", text=f"{vram / 1024:.1f} GB" if vram is not None else "-", fill=V if vram is not None else DIM)
        cc, mc = v.get("GPU Clock"), v.get("GPU Memory Clock")
        self.set(f"g{g}_clk0", text=f"{num(cc)} MHz" if cc is not None else "-", fill=V if cc is not None else DIM)
        self.set(f"g{g}_clk1", text=f"{num(mc)} MHz" if mc is not None else "-", fill=V if mc is not None else DIM)
        # Afterburner names this sensor a little differently across versions; take any non-limit voltage reading,
        # else the NVAPI client-rails query (this Afterburner build publishes no voltage sensor at all)
        volt = next((x for k, x in v.items() if "voltage" in k.lower() and "limit" not in k.lower()), None)
        if volt is None:
            volt = self.volt.get((self.oc.get(g) or {}).get("bus"))
        self.set(f"g{g}_clk2", text=f"{volt:.0f} mV" if volt is not None else "-", fill=V if volt is not None else DIM)
        tmax = self.day_stats.setdefault("gpu_tmax", {})
        if temp is not None:
            tmax[g] = max(tmax.get(g, temp), temp)
        self.set(f"g{g}_max0", text=f"↑{tmax[g]:.0f}" if g in tmax else "")
        if power is not None:
            tmax["p" + g] = max(tmax.get("p" + g, power), power)
        self.set(f"g{g}_max2", text=f"↑{tmax['p' + g]:.0f}" if "p" + g in tmax else "")
        if mt is not None:
            tmax["m" + g] = max(tmax.get("m" + g, mt), mt)
        self.set(f"g{g}_max1", text=f"↑{tmax['m' + g]:.0f}" if "m" + g in tmax else "")
        oc = self.oc.get(g)
        sign = lambda x: f"{x:+d}".replace("-", "−")
        cells = (("-" if not oc else "n/a" if oc["power"] is None else f"{oc['power']}%"),
                 ("-" if not oc else "n/a" if oc["core"] is None else f"{sign(oc['core'])} MHz"),
                 ("-" if not oc else "n/a" if oc["mem"] is None else f"{sign(oc['mem'])} MHz"),
                 ("-" if not oc else "n/a" if oc["temp"] is None else f"{oc['temp']} °C"))
        for k, txt in enumerate(cells):
            self.set(f"g{g}_oc{k}", text=txt, fill=V if txt not in ("-", "n/a") else DIM)

    def fill_table(self, readings):
        t = self.table
        top = t.yview()[0]  # refilled every second: keep the place the user scrolled to
        t.delete("1.0", "end")
        t.insert("end", "KEYS  T test · D data · M minimize · C size · N night · O see-through\n\n", "h")
        t.insert("end", "RECENT EVENTS (full history in incidents.log)\n", "h")
        for line in self.recent or ["none yet"]:
            t.insert("end", line + "\n", "bad" if "ALARM" in line else "")
        t.insert("end", "\n")
        rows, gpus, other = {}, set(), []
        for sensor, label, val, unit in readings:
            g = GPU_RE.search(sensor)
            if g:
                gpus.add(g.group(1))
                rows.setdefault((label, unit), {})[g.group(1)] = val
            elif sensor == "MSI PSU":
                other.append((label, val, unit))
        gpus = sorted(gpus)
        t.insert("end", f"{'GPU READING':44}" + "".join(f"{'GPU ' + g:>16}" for g in gpus) + "\n", "h")
        for (label, unit), per in rows.items():
            cells = "".join(f"{per[g]:>11.3f} {unit[:4]:<4}" if g in per else " " * 16 for g in gpus)
            t.insert("end", f"{label[:44]:44}{cells}\n")
        t.insert("end", "\nMSI PSU\n", "h")
        for label, val, unit in other:
            bad = (unit == "A" and PIN_RE.search(label) and val > PIN_MAX_A) or (label.endswith("Alarm") and val) or \
                  (label == "+12V" and not V_MIN <= val <= V_MAX)
            t.insert("end", f"{label[:44]:44}{val:>11.3f} {unit}\n", "bad" if bad else "")
        t.yview_moveto(top)

    def animate(self):
        """Turns the fan blades between full redraws; idles while the fans are stopped."""
        now = time.monotonic()
        dt, self.anim_t = min(now - self.anim_t, 0.2), now
        moving = False
        if self.visible():
            coords = self.c.coords
            dot_radius = 1.2 * SCALE
            try:
                for key, cx, cy, rh, r, item, style in self.fan_specs:
                    target = self.fan_speed.get(key, 0.0)
                    v = self.fan_vis.get(key, 0.0)
                    v += (target - v) * min(1.0, dt * 1.5)  # spin up / wind down over ~2 s, like real fans
                    v = 0.0 if target == 0 and v < 2 else v
                    self.fan_vis[key] = v
                    if not v:
                        continue
                    moving = True
                    self.fan_angle[key] = a = (self.fan_angle[key] + v * dt) % 360
                    coords(item, *fan_path(cx, cy, rh, r, a, style, GPU_LOOK[style]["blades"], SCALE))
            except tk.TclError:  # items were replaced by a redraw mid-loop
                pass
            try:
                for key, skey, ends, segments, total, dots, gate, base, slope in self.flow_specs:
                    amps = self.flow_amps.get(skey, 0.0)
                    if amps < gate:  # idle strand: still, and no redraw at all
                        if self.flow_phase.pop(key, None) is not None:
                            self.flow_shown.discard(key)
                            for item in dots:
                                self.c.itemconfig(item, state="hidden")
                        continue
                    moving = True
                    # calm: units/s from light to full load on this strand, well under half the gap per frame
                    ph = self.flow_phase[key] = (self.flow_phase.get(key, 0.0) + (base + min(amps, 48) * slope) * dt) % total
                    for i, item in enumerate(dots):
                        d = (ph + i * FLOW_GAP) % total
                        start, x, y, dx, dy = segments[bisect_left(ends, d)]
                        offset = d - start
                        x += dx * offset
                        y += dy * offset
                        s = min(1.0, min(d, total - d) / 10)  # taper both ends: pulses fade in and out, never pop
                        r = dot_radius * s
                        coords(item, x - r, y - r, x + r, y + r)
                    if key not in self.flow_shown:  # first frame after idle
                        self.flow_shown.add(key)
                        for item in dots:
                            self.c.itemconfig(item, state="normal")
            except tk.TclError:
                pass
        # stops completely when nothing moves; update restarts it when current or a fan starts.
        # 12 fps for everything that moves: at most 16 deg a frame (FAN_MAX_DPS), under half the blade gap
        # (Dell 11 blades = 16.4 deg), so they never appear to turn backwards; dt keeps the speed right.
        self.anim_job = self.root.after(83, self.animate) if moving else None

    # --- alerts ---
    def test_alert(self):
        """Rings the real alarm and covers every screen, without closing anything, so the user knows it works."""
        self.raise_alert([{"kind": "test", "title": "Alarm test", "where": "no fault, this is a test", "show": "TEST",
                           "val": 0, "unit": "", "limit": "sound, flash and screen cover"}], time.monotonic(), force=True)

    def raise_alert(self, faults, now, force=False):
        sev = max(SEVERITY[f["kind"]] for f in faults)
        if not force:
            if self.popup and sev <= self.popup_sev:
                return False
            if not self.popup and now < self.snooze_until and sev <= self.snooze_sev:
                return False
        kind = faults[0]["kind"]
        alarm("pin" if kind in ("pin", "test") else kind)  # sound first: it must get through even if drawing fails
        f0 = faults[0]
        self.event("TEST" if kind == "test" else "ALARM", f"{f0['title']}: {f0['where']} {fault_value(f0)}",
                   "" if kind == "test" else self.snapshot())
        if kind != "test":
            self.day_stats["alarms"] += 1
        self.close_covers()
        self.root.withdraw()  # the alert replaces the panel until acknowledged
        self.popup_sev, self.popup_items, self.flash_items = sev, [], []
        self.popup = []
        try:
            for rect in monitors():
                self.popup.append(self.cover(rect, faults))  # one by one: a failure can't orphan a cover
            self.popup[0].focus_force()
        except Exception:
            log("cover failed:\n" + traceback.format_exc())
            self.close_covers()
            self.popup = self.fallback_cover(faults)
            if not self.popup:  # nothing could be drawn: keep the panel up rather than show nothing at all
                self.root.deiconify()
        if getattr(self, "flash_job", None):
            self.root.after_cancel(self.flash_job)
        self.flash()
        return True

    def close_covers(self):
        for p in self.popup or []:
            try:
                p.destroy()
            except tk.TclError:
                pass
        self.popup = None

    def fallback_cover(self, faults):
        """Show the alert with native widgets if the canvas cannot be drawn."""
        try:
            rects = monitors()
        except Exception:
            rects = [None]
        kind = faults[0]["kind"]
        accent = ALERT_STYLE[kind][1]
        out = []
        for rect in rects:
            try:
                p = tk.Toplevel(self.root, bg=BG)
                p.overrideredirect(True)
                p.attributes("-topmost", True)
                if rect:
                    x, y, w, h, _scale = rect
                    p.geometry(f"{w}x{h}+{x}+{y}")
                p.protocol("WM_DELETE_WINDOW", self.ack)
                p.bind("<Return>", lambda e: self.ack())
                tk.Label(p, text=APP, bg=HEADER, fg=TXT, font=F(18, "cond_b"), padx=24, pady=14,
                         anchor="w").pack(fill="x")
                tk.Button(p, text="Acknowledge", command=self.ack, bg=accent, fg=BG,
                          activebackground=TXT, activeforeground=BG, font=F(16, "cond_b")).pack(side="bottom", pady=20)
                message = "\n\n".join(f"{f['title']}\n{f['where']}  {fault_value(f)}" for f in faults)
                tk.Label(p, text=message, bg=BG, fg=TXT, justify="left", font=F(20, "cond"),
                         wraplength=max(200, (rect[2] if rect else 640) - 80), padx=24, pady=20).pack(expand=True)
                p.deiconify()
                out.append(p)
            except Exception:
                log("fallback cover failed:\n" + traceback.format_exc())
        return out

    def closed_text(self):
        if self.kill_thread and self.kill_thread.is_alive() and not self.closed:
            text = "closing GPU programs..."
        else:
            text = "closed " + (", ".join(sorted(self.closed)) or "nothing (no programs on the GPUs)")
        if self.failed:
            text += "   COULD NOT CLOSE " + ", ".join(sorted(self.failed)) + ": close it yourself or shut down now"
        return text

    def cover(self, rect, faults):
        global SCALE
        keep, SCALE = SCALE, rect[4]
        try:
            return self._cover(rect, faults)
        finally:
            SCALE = keep

    def _cover(self, rect, faults):
        mx, my, pw, ph, k = rect
        sw, sh = pw / k, ph / k
        fault = faults[0]
        kind = fault["kind"]
        label, accent = ALERT_STYLE[kind]
        p = tk.Toplevel(self.root, bg=BG)
        p.overrideredirect(True)
        p.attributes("-topmost", True)
        p.geometry(f"{pw}x{ph}+{mx}+{my}")
        p.protocol("WM_DELETE_WINDOW", self.ack)
        p.bind("<Return>", lambda e: self.ack())

        margin = min(64, max(18, sw * 0.05))
        header_h, footer_h = 52, 72
        header = tk.Canvas(p, bg=HEADER, height=round(header_h * k), highlightthickness=0)
        header.pack(fill="x")
        marker = header.create_rectangle(margin, 19, margin + 12, 33, fill=accent, outline="")
        header.create_text(margin + 22, 26, text=label, fill=accent, font=F(16, "cond_b"), anchor="w")
        header.create_text(sw - margin, 26, text=APP, fill=TXT2, font=F(14, "mono_b"), anchor="e")
        header.create_line(0, header_h - 1, sw, header_h - 1, fill=LINE)
        header.scale("all", 0, 0, k, k)
        self.flash_items.append((header, marker, accent))

        footer = tk.Canvas(p, bg=HEADER, height=round(footer_h * k), highlightthickness=0)
        footer.pack(side="bottom", fill="x")
        footer.create_line(0, 0, sw, 0, fill=LINE)
        bx = sw - margin - 164
        button_bg = footer.create_rectangle(bx, 15, sw - margin, 57, fill=accent, outline="")
        button_text = footer.create_text(bx + 82, 36, text="Acknowledge", fill=BG, font=F(16, "cond_b"))
        if bx - margin >= 110:
            note = f"Enter to acknowledge. This alert pauses for {SNOOZE_S} s."
            if kind == "pin":
                note += " Process closure continues while the fault persists."
            footer.create_text(margin, 36, text=note, fill=SUB,
                               font=F(12, "cond"), anchor="w", width=(bx - margin - 10) * k)
        for item in (button_bg, button_text):
            footer.tag_bind(item, "<Button-1>", lambda e: self.ack())
            footer.tag_bind(item, "<Enter>", lambda e: footer.itemconfig(button_bg, fill=TXT))
            footer.tag_bind(item, "<Leave>", lambda e: footer.itemconfig(button_bg, fill=accent))
        footer.scale("all", 0, 0, k, k)

        c = tk.Canvas(p, bg=BG, highlightthickness=0)
        c.pack(fill="both", expand=True)
        top = min(64, max(22, sh * 0.064))
        has_chart = kind == "pin" and bool(self.pins)
        side_by_side = has_chart and sw >= 1050
        content_width = sw - 2 * margin
        width = min(830, content_width * 0.45 if side_by_side else content_width)
        x, y = margin, top

        def line(text, size, colour, face="cond", gap=12):
            nonlocal y
            item = c.create_text(x, y, text=text, fill=colour, font=F(size, face), anchor="nw", width=width * k)
            bounds = c.bbox(item)
            y += (bounds[3] - bounds[1]) / k + gap
            return item

        line(fault["title"], 30, TXT, "cond_b")
        if kind in ("pin", "volt"):
            reading = fault_value(fault)
            size = min(104, max(22, int(width / (len(reading) * 0.66))))
            line(reading, size, accent, "mono_b", 20)
            line(f"{fault['where']}  /  Limit {fault['limit']}", 18, TXT2, "cond_b", 18)
        elif kind == "offline":
            line(fault["where"], 20, WARN, "cond_b")
            line("The pins aren't being watched, so GPU programs won't be closed if one overheats. Restart MSI Afterburner. "
                 "If that doesn't help, check its PSU plugin (Settings > Monitoring) and the PSU USB cable.", 17, TXT2)
        else:
            line("This test plays the alarm and shows the alert. No programs were closed.", 17, TXT2)

        if kind == "volt":
            draw_rail(c, x, x + width, y + 10, fault["val"], 8)
            y += 36
            line("Save your work and check the PSU. No programs were closed.", 17, TXT2)
        if kind == "pin":
            line("Check the cable at both ends for a loose connection or damaged pins before resuming GPU work.",
                 17, TXT2)
        for other in faults[1:4]:
            line(f"{other['where']}  /  {fault_value(other)}", 15, SUB, "mono")

        if has_chart:
            chart_x = x + width + 24 if side_by_side else x
            chart_y = top if side_by_side else y + 10
            chart_right = sw - margin if side_by_side else x + width
            chart_bottom = chart_y + min(290, max(138, sh * 0.34))
            c.create_rectangle(chart_x, chart_y, chart_right, chart_bottom + 64, fill=SURFACE, outline=LINE)
            c.create_text(chart_x + 16, chart_y + 17, text="Pin current", fill=TXT, font=F(16, "cond_b"), anchor="w")
            alarms = {str(n): self.psu.get(f"12V-2x6_{n} Alarm", 0) for n in (1, 2)}
            chart_font_size = max(8, min(14, int((chart_right - chart_x) / 38)))
            draw_pins(c, chart_x + 8, chart_right - 16, chart_y + 63, chart_bottom,
                      self.pins, chart_font_size, self.psu.get("+12V"), alarms)
            if not side_by_side:
                y = chart_bottom + 82
        if kind == "pin":
            line("Process closure", 15, SUB, "cond_b", 5)
            result = line(self.closed_text(), 16, BAD if self.failed else TXT, "cond")
            self.popup_items.append((c, result))

        c.scale("all", 0, 0, k, k)
        bar = tk.Scrollbar(p, orient="vertical", command=c.yview)
        c.configure(yscrollcommand=bar.set)

        def fit(_event=None):
            bounds = c.bbox("all")
            bottom = max(c.winfo_height(), bounds[3] + round(24 * k))
            c.configure(scrollregion=(0, 0, pw, bottom))
            if bottom > c.winfo_height():
                bar.place(relx=1, x=-2, y=round(header_h * k), rely=0, height=c.winfo_height(), anchor="ne")
            else:
                bar.place_forget()

        c.bind("<Configure>", fit)
        p.bind("<MouseWheel>", lambda e: c.yview_scroll(-int(e.delta / 120), "units"))
        p.bind("<Next>", lambda e: c.yview_scroll(1, "pages"))
        p.bind("<Prior>", lambda e: c.yview_scroll(-1, "pages"))
        return p

    def flash(self):
        """Pulse the alert marker and refresh process closure results."""
        self.flash_job = None
        if not self.popup:
            return
        self.flash_on = not self.flash_on
        for c, marker, accent in self.flash_items:
            try:
                c.itemconfig(marker, fill=accent if self.flash_on else mix(HEADER, accent, 0.24))
            except tk.TclError:
                pass
        for c, item in self.popup_items:
            try:
                message = self.closed_text()
                fill = BAD if self.failed else TXT
                if c.itemcget(item, "text") != message or c.itemcget(item, "fill") != fill:
                    c.itemconfig(item, text=message, fill=fill)
                    c.event_generate("<Configure>")
            except (tk.TclError, RuntimeError):  # RuntimeError: the kill thread may rebind closed mid-sort
                pass
        self.flash_job = self.root.after(450, self.flash)

    def ack(self):
        self.event("ACK", "alert acknowledged" + (f"; closed {', '.join(sorted(self.closed))}" if self.closed else ""))
        alarm_stop()
        self.snooze_until, self.snooze_sev = time.monotonic() + SNOOZE_S, self.popup_sev
        self.close_covers()
        self.popup_sev, self.popup_items, self.flash_items = 0, [], []
        self.closed, self.failed = set(), set()
        self.root.deiconify()
        self.render(self.last_frame)


def single_instance(name="Local\\SubstashenSingleInstance"):
    """Two copies would both close programs and both sound alarms. Returns False if one is already running."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW(None, False, name)
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def selftest():
    # Afterburner -> panel names, using the real names seen on this PC
    gpus = [("VEN_10DE&DEV_2C02&SUBSYS_53111028&REV_A1", "NVIDIA GeForce RTX 5080"),
            ("VEN_10DE&DEV_2C02&SUBSYS_53101462&REV_A1", "NVIDIA GeForce RTX 5080"),
            ("VEN_1002&DEV_164E&SUBSYS_88771043&REV_C1", "AMD Radeon(TM) Graphics")]
    raw = [("GPU1 temperature", "\xb0C", 38.0, 0), ("GPU2 power", "W", 12.7, 1), ("GPU3 usage", "%", 0.0, 2),
           ("GPU1 memory usage \\ process", "MB", 3.4e38, 0), ("CPU1 temperature", "\xb0C", 50.0, 0),
           ("GPU1 usage", "%", float("nan"), 0), ("GPU2 fan tachometer 2", "RPM", 900.0, 1),
           ("PSU 12VHPWR2_6 current", "A", 0.125, 0), ("PSU 12V voltage", "V", 12.094, 0), ("PSU 12VHPWR1 alarm", "", 0.0, 0)]
    # Afterburner control memory: an AMD entry is skipped, unsupported fields read as None, kHz -> MHz
    es = 3760
    def entry(gid, flags, power, core_khz, mem_khz):
        d = [0] * 69
        d[0], d[43], d[47], d[51], d[55] = flags, power, core_khz, mem_khz, 83
        return struct.pack("<69i", *d).ljust(es - 260, b"\0") + gid.encode().ljust(260, b"\0")
    m = entry("VEN_1002&DEV_164E", 0, 0, 0, 0) + entry("VEN_10DE&DEV_2C02", 0x400 | 0x800 | 0x1000, 75, -502000, 1000000)
    assert parse_oc(m, 2, es) == {"0": {"power": 75, "core": -502, "mem": 1000, "temp": None, "bus": None}}
    def normalise(entries, gpus):  # what read_afterburner() does per entry: classify, then drop "no data" values
        nv = nvidia_cards(gpus)
        out = []
        for name, unit, val, gpu in entries:
            meta = classify(name, unit, gpu, nv)
            if meta and usable(val):
                out.append((meta[0], meta[1], val, meta[2]))
        return out
    norm = normalise(raw, gpus)
    assert ("GPU [#0]: NVIDIA GeForce RTX 5080: Dell", "GPU Temperature", 38.0, "\xb0C") in norm
    assert ("GPU [#1]: NVIDIA GeForce RTX 5080: MSI", "GPU Power", 12.7, "W") in norm
    assert ("GPU [#1]: NVIDIA GeForce RTX 5080: MSI", "GPU Fan2", 900.0, "RPM") in norm
    assert ("MSI PSU", "+12V-2x6_2 Pin6 Current", 0.125, "A") in norm
    assert ("MSI PSU", "+12V", 12.094, "V") in norm
    assert ("MSI PSU", "12V-2x6_1 Alarm", 0.0, "") in norm
    assert len(norm) == 6, norm  # AMD iGPU, CPU, NaN and FLT_MAX "no data" entries dropped
    psu = "MSI PSU"
    pins = [(psu, f"+12V-2x6_{c} Pin{p} Current", 4.0, "A") for c in (1, 2) for p in range(1, 7)]
    ok = pins + [(psu, "+12V", 12.09, "V"), (psu, "+12V Current", 40.0, "A")]
    assert check(ok) == [] and coverage(ok, 0) is None
    assert coverage(ok, 9.3) is None  # Afterburner at 100 % CPU: late, not stopped
    assert coverage(ok, STALE_S + 1).startswith("Afterburner stopped") and coverage(ok[1:], 0) == "only 11 of 12 pin readings"
    assert coverage(ok[1:] + [ok[1]], 0) == "only 11 of 12 pin readings"
    assert coverage(ok, -STALE_S - 1) == "Afterburner timestamp is ahead of the system clock"
    f = check(ok + [(psu, "+12V", 11.5, "V")])
    assert len(f) == 1 and f[0]["kind"] == "volt"
    f = check(ok + [(psu, "+12V", 12.7, "V"), (psu, "+12V-2x6_2 Pin4 Current", 8.3, "A")])
    assert [x["kind"] for x in f] == ["pin", "volt"] and f[0]["where"] == "Cable 2, pin 4" and not f[0]["hard"]
    assert check(ok + [(psu, "+12V-2x6_1 Pin1 Current", 10.5, "A")])[0]["hard"]
    assert check(ok + [(psu, "+12V-2x6_1 Pin1 Current", 3.4e5, "A")]) == []  # garbage, not a fault
    big = check(ok + [(psu, "+12V-2x6_1 Pin1 Current", 35.0, "A")])  # implausible but finite: a soft pin fault
    assert len(big) == 1 and big[0]["kind"] == "pin" and not big[0]["hard"]
    assert coverage(ok[1:] + [(psu, "+12V-2x6_1 Pin1 Current", 35.0, "A")], 0) is None
    f = check(ok + [(psu, "12V-2x6_2 Alarm", 2.0, "")])
    assert f[0]["hard"] and f[0]["limit"] == "PSU reports pins out of balance"
    # debounce: one 8.3 A sample alone does nothing, the second one alerts; volt needs three
    app = App.__new__(App)
    app.streak, app.arrivals = collections.Counter(), collections.deque(maxlen=11)
    soft = check(ok + [(psu, "+12V-2x6_1 Pin1 Current", 8.3, "A")])
    assert app.evaluate(soft) == [] and len(app.evaluate(soft)) == 1
    other_pin = check([(psu, "+12V-2x6_2 Pin3 Current", 8.3, "A")])
    app.streak.clear()
    assert not app.evaluate(soft, 1)
    assert not app.evaluate(other_pin, 2)
    assert not app.evaluate(other_pin, 2)  # rereading shared memory doesn't add a sample
    assert app.evaluate(other_pin, 3) == other_pin
    app.evaluate([])  # lost telemetry breaks the streak
    assert not app.evaluate(other_pin, 4)
    app.streak = collections.Counter()
    assert app.evaluate(big) == [] and len(app.evaluate(big)) == 1  # two 35 A samples close programs
    volt = check(ok + [(psu, "+12V", 11.0, "V")])
    global DAY_FILE
    keep, DAY_FILE = DAY_FILE, os.path.join(tempfile.gettempdir(), "substashen_selftest_day.json")
    try:  # day stats survive a relaunch
        app.day_stats = dict(App.new_day(), peak={"1": 5.5}, pin_peak={("1", 3): 5.5}, alarms=2, psu={"+12V": [24.2, 2, 12.0, 12.2]})
        app.save_day()
        back = app.load_day()
        assert back["pin_peak"] == {("1", 3): 5.5} and back["alarms"] == 2 and back["date"] == datetime.date.today(), back
    finally:
        os.remove(DAY_FILE) if os.path.exists(DAY_FILE) else None
        DAY_FILE = keep
    assert app.evaluate(volt) == [] and app.evaluate(volt) == [] and len(app.evaluate(volt)) == 1
    # frozen plugin: repeated updates count, one late update seen on many ticks doesn't
    load = pins + [("GPU [#0]: x", "GPU Power", 200.0, "W")]
    app.frozen = (None, 0)
    assert all(app.frozen_reason(load, t, 1) is None for t in range(15))
    assert [app.frozen_reason(load, 15 + t, 2 + t) is None for t in range(5)] == [True] * 3 + [False] * 2
    # cable map: a few lagging samples never flip it, sustained evidence does, a repeated sample votes once
    app.settings, app.cable_map, app.map_score, app.map_sample = {}, {"1": "0", "2": "1"}, 0, None
    app.save_settings = lambda: None
    app.psu, app.pins = {"+12V": 12.0}, {"1": [(1, 20.0)], "2": [(1, 2.0)]}
    app.gpus = {"0": {"v": {"GPU Power": 20.0}}, "1": {"v": {"GPU Power": 240.0}}}
    for t in range(1, 100):
        app.last_sample = min(t, MAP_VOTES - 1)
        app.infer_cable_map()
    assert app.cable_map == {"1": "0", "2": "1"}
    app.last_sample = 1000
    app.infer_cable_map()
    assert app.cable_map == {"1": "1", "2": "0"}
    # the panel is always whole: this PC's portrait screen at 125 % beside a 4K one
    mons = [(-1440, 0, 1440, 2560, 1.25), (0, 0, 3840, 2160, 1.5)]
    for pos in (None, [-1437, 133], [-300, 2400], [3700, -500], [9000, 9000]):
        for zoom in (0.8, 1.0, 2.0):
            for extra in (0, 400):
                x, y, z, _ = fit_panel(mons, pos, 1.25, zoom, H, extra)
                right, bottom = x + W * 1.25 * z, y + H * 1.25 * z + extra
                assert any(m[0] <= x and m[1] <= y and right <= m[0] + m[2] + 1 and bottom <= m[1] + m[3] + 1 for m in mons), \
                    (pos, zoom, extra, x, y, z)
    assert fit_panel(mons, [-1429, 150], 1.25, 0.943, H)[:3] == (-1429, 150, 0.943)  # already whole: left alone
    assert fit_panel(mons[1:], [-1429, 150], 1.25, 0.943, H)[:2] == (0, 150)  # its monitor is off: moves to the other one
    # Afterburner's monitoring memory, rebuilt under a private name: offsets, in-place reads, stale and bad headers
    global MAHM_NAME, MSI_RECORD
    k32.CreateFileMappingW.restype = ctypes.c_void_p
    k32.CreateFileMappingW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
                                       ctypes.c_wchar_p]
    def mahm_entry(name, unit, val, gpu):
        return (name.encode().ljust(260, b"\0") + unit.encode().ljust(1040, b"\0") + struct.pack("<f", val)).ljust(1316, b"\0") \
            + struct.pack("<II", gpu, 0)
    ents = [(f"PSU 12VHPWR{c}_{p} current", "A", 4.0, 0) for c in (1, 2) for p in range(1, 7)] + \
           [("PSU 12V voltage", "V", 12.1, 0), ("GPU1 temperature", "C", 40.0, 0), ("GPU2 power", "W", 3.4e38, 1),
            ("Voltage", "mV", 805.0, 0)]
    head = lambda sig, n, t: struct.pack("<IIIIIiII", sig, 0x20000, 32, n, 1324, int(t), 2, 1304)
    body = b"".join(mahm_entry(*e) for e in ents) + b"".join(g.encode().ljust(520, b"\0") + d.encode().ljust(784, b"\0")
                                                             for g, d in gpus[:2])
    keep_name, MAHM_NAME = MAHM_NAME, f"SubstashenSelftest{os.getpid()}"
    fm = k32.CreateFileMappingW(ctypes.c_void_p(-1), None, 4, 0, 32 + len(body), MAHM_NAME)
    fv = k32.MapViewOfFile(fm, 2, 0, 0, 0)
    poke = lambda off, data: ctypes.memmove(fv + off, data, len(data))
    try:
        assert read_afterburner() is None and _map is None  # nothing written yet: no 'MAHM' signature
        poke(0, head(0x4D41484D, len(ents), time.time()) + body)
        got, age, _t = read_afterburner()
        assert len(got) == 15 and age < 3 and coverage(got, age) is None and check(got) == [], got  # FLT_MAX dropped
        assert ("GPU [#0]: NVIDIA GeForce RTX 5080: Dell", "GPU Temperature", 40.0, "C") in got
        assert ("GPU [#0]: NVIDIA GeForce RTX 5080: Dell", "GPU Voltage", 805.0, "mV") in got  # plain "Voltage" kept
        poke(32 + 3 * 1324 + 1300, struct.pack("<f", 10.5))  # cable 1 pin 4, read in place through the cached layout
        f = check(read_afterburner()[0])
        assert len(f) == 1 and f[0]["where"] == "Cable 1, pin 4" and f[0]["hard"], f
        poke(0, head(0x4D41484D, len(ents), time.time() - 60))  # Afterburner stopped updating: stale, view let go
        got, age, _t = read_afterburner()
        assert len(got) == 15 and age > STALE_S and _map is None, (age, _map)
        poke(0, head(0x4D41484D, 4000, time.time()))  # entry count past the end of the memory: refused, not read
        assert read_afterburner() is None and _map is None
        poke(0, head(0xDEAD, len(ents), time.time()))  # Afterburner's exit marker
        assert read_afterburner() is None and _map is None
    finally:
        _unmap()
        k32.UnmapViewOfFile(fv)
        k32.CloseHandle(fm)
        MAHM_NAME = keep_name
    # MSI Center's record: unusable days are skipped, never drawn
    keep_rec, MSI_RECORD = MSI_RECORD, os.path.join(tempfile.gettempdir(), "substashen_selftest_profile.cfg")
    try:
        with open(MSI_RECORD, "w", encoding="utf-8") as fh:
            fh.write("[Data]\nkWh_Total=12.5\n[WeeklyChart]\n11-28-2026=1.5\n11-27-2026=nan\n11-26-2026=-2\nsoon=3\n")
        assert read_msi_record() == {"kwh_total": 12.5, "daily": {datetime.date(2026, 11, 28): 1.5}}, read_msi_record()
    finally:
        os.remove(MSI_RECORD)
        MSI_RECORD = keep_rec
    # a program name the code page can't decode must not lose the list of programs to close
    code, text = run_bounded([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'| 0 N/A N/A 4242 C+G \\x81\\x8f.exe |')"], 20)
    assert code == 0 and "4242" in text, (code, text)
    assert max(abs(a - b) for a, b in zip(fan_path(9, 7, 2, 10, 90, "msi", 9), fan_path(9, 7, 2, 10, 450, "msi", 9))) < 1e-9
    assert abs(fan_path(9, 7, 2, 10, 90, "msi", 9)[0] - 9) < 1e-9 and abs(fan_path(9, 7, 2, 10, 90, "msi", 9)[1] - 9) < 1e-9
    assert level(5, 6, 8) == TXT2 and level(7, 6, 8) == WARN and level(9, 6, 8) == BAD
    for cmd in (0x41, 0x43, 0xC0, 0xC2, 0xF1, 0xE0):  # fan, zero-fan, OCP, buzzer, save-to-NVRAM: never sendable
        try:
            psu_read(cmd)
            raise AssertionError(f"PSU command 0x{cmd:02X} was allowed")
        except ValueError:
            pass
    # warn-only rules: imbalance needs load and 5 s; cap needs 30 s over cap+20 W; heat needs minutes near 7 A
    mem = {}
    uneven = {"1": [(1, 6.0)] + [(p, 2.0) for p in range(2, 7)]}  # 16 A total, 4 A spread
    assert advisory_checks(uneven, {}, 270, mem, 0, 1) == {} and "imb1" in advisory_checks(uneven, {}, 270, mem, 5, 1)
    light = {"1": [(1, 4.5)] + [(p, 0.5) for p in range(2, 7)]}  # same spread, only 7 A total: idle noise, no warning
    assert "imb1" not in advisory_checks(light, {}, 270, {}, 99, 1)
    mem = {}
    assert advisory_checks({}, {"0": 300}, 270, mem, 0, 1) == {} and "cap0" in advisory_checks({}, {"0": 300}, 270, mem, 30, 1)
    assert advisory_checks({}, {"0": 285}, 270, {}, 99, 1) == {}  # within the 20 W margin
    mem = {}  # power limit left at 100 % (profile not applied): warns after a minute; 75-78 % or n/a never does
    assert advisory_checks({}, {}, 270, mem, 0, 1, {"0": 100}) == {}
    assert "lim0" in advisory_checks({}, {}, 270, mem, 60, 1, {"0": 100})
    assert advisory_checks({}, {}, 270, {}, 999, 1, {"0": 75, "1": None}) == {}
    assert advisory_checks({}, {}, 270, {"lim0": 0}, 999, 1, {"0": 78}) == {}
    mem, hot = {}, {"2": [(3, 7.5)]}
    assert "heat2_3" not in advisory_checks({"2": [(3, 9.0)]}, {}, 270, {}, 0, 1)  # one spike is not "sustained"
    assert advisory_checks({"1": [(1, 3e5)] + [(p, 4.0) for p in range(2, 7)]}, {}, 270, {}, 0, 600) == {}  # garbage
    assert "heat2_3" not in advisory_checks({"2": [(3, 2.0)]}, {}, 270, mem, 0, 1)
    for t in range(1, 600):
        active = advisory_checks(hot, {}, 270, mem, t, 1)
    assert "heat2_3" in active
    for t in range(600, 1200):  # settles near 6.8 A: inside the exit band, stays on
        active = advisory_checks({"2": [(3, 6.8)]}, {}, 270, mem, t, 1)
    assert "heat2_3" in active
    for t in range(1200, 2400):  # 6.4 A: below the band, clears
        active = advisory_checks({"2": [(3, 6.4)]}, {}, 270, mem, t, 1)
    assert "heat2_3" not in active
    assert [parse_cap(v) for v in ("nan", 0, -5, "inf", "x", None, 300)] == [270.0] * 6 + [300.0]
    app.day_stats, app.pins = App.new_day(), {"1": [(1, 250.0), (2, 5.0)], "2": [(1, -3.0)]}
    app.day_pins(1)  # a broken 250 A or negative sample never becomes the day's peak
    assert app.day_stats["peak"] == {"1": 5.0} and app.day_stats["max_spread"] == 0, app.day_stats
    for kind in TONES:  # every alarm file builds and is loud
        w = wave.open(tone_file(kind))
        peak = max(abs(s) for s in array.array("h", w.readframes(w.getnframes())))
        assert peak > 0.8 * 32767, (kind, peak)
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        DEMO_FAULT = "--demo-fault" in sys.argv
        DEMO = DEMO_FAULT or "--demo" in sys.argv
        try:
            if "--after" in sys.argv:  # relaunched: let the old copy exit and release the single-instance lock
                k = ctypes.WinDLL("kernel32")
                k.OpenProcess.restype = ctypes.c_void_p
                k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                k.CloseHandle.argtypes = [ctypes.c_void_p]
                old = k.OpenProcess(0x00100000, False, int(sys.argv[sys.argv.index("--after") + 1]))  # SYNCHRONIZE
                if old:
                    k.WaitForSingleObject(old, 15000)
                    k.CloseHandle(old)
            # a demo may run beside the real copy, but only one demo at a time
            if single_instance("Local\\SubstashenDemo" if DEMO else "Local\\SubstashenSingleInstance"):
                incident("START", f"pid {os.getpid()}")
                App().root.mainloop()
            else:
                log("already running; this copy exits")
                ctypes.windll.user32.MessageBoxW(None, "Substashen is already running.", APP, 0x40)
        except Exception:
            log("start-up failed:\n" + traceback.format_exc())
            ctypes.windll.user32.MessageBoxW(None, "Substashen could not start. GPU protection is OFF.\n\n" +
                                             traceback.format_exc()[-700:] + "\nDetails: substashen.log", APP, 0x10)
