"""Classroom Wi-Fi for the robot: see where it is connected, list nearby
networks, join the classroom router, or turn Wi-Fi off (LAN cable only).

Standard library only; it drives NetworkManager with `nmcli` (Ubuntu on the
RDK X5, the Pi and the Jetson use it). Joining a network takes the robot off
the network it is on now, so the switch runs in the background after the
answer has gone out, and a failure puts the previous connection back.

Two ways onto a network, chosen by the 연결 방식 (wifi.txt 연결방식=, kept in STATE_FILE "mode"):
  auto    (기본) the classroom networks it knows; none there after BOOT_WAIT_S, its own Wi-Fi
          (로봇 Wi-Fi: EDUINO-xxxx at 10.42.0.1) — and while nobody is on that, it looks for the
          classroom network again now and then
  router  the classroom networks only (a router or the school Wi-Fi), kept asking for
  hotspot its own Wi-Fi only
  off     Wi-Fi off (the LAN cable only, lan.py)
The robot's own Wi-Fi is a NetworkManager access point (HOTSPOT_CON, never joined by itself), not the
maker's hostapd hotspot: that one held the Wi-Fi chip, and the classroom network could not get it back
("device not ready"), so it stays retired (below). Every classroom network gets the same autoconnect
priority; NetworkManager joins whichever is there by itself. Set up from a USB stick (usb_setup.py).

The myCobot 280 RDK X5 image comes with Elephant Robotics' hotspot outside
NetworkManager: at desktop login ~/.config/autostart/hotspot_on.desktop runs
/usr/local/bin/hotspot-function/hotspot_on.sh (masks wpa_supplicant, starts
hostapd and isc-dhcp-server on wlan0, 10.42.0.1); hotspot_off.sh undoes it.
retire_hotspot() turns it off and keeps it off: the login autostart set
aside (renamed, not deleted), isc-dhcp-server disabled, wlan0 back to
NetworkManager, and a small boot service (eduino-wifi.service,
`wifi.py --boot`) that does it again at every power-on and then keeps
looking for the classroom network. Hotspot profiles inside NetworkManager
(other robot images) are kept but no longer joined by themselves. These
steps need root (the installer, the eduino-usb service, `sudo python3 wifi.py`).

Also a command-line tool for setting up robots one by one:
    sudo python3 wifi.py                       # where am I connected
    sudo python3 wifi.py EDUINO-LAB 비밀번호    # join the classroom router
    sudo python3 wifi.py --off                 # Wi-Fi off (a classroom on the LAN cable only, lan.py)
    sudo python3 wifi.py --hotspot             # the robot's own Wi-Fi only (EDUINO-xxxx, 10.42.0.1)
    sudo python3 wifi.py --auto                # the classroom Wi-Fi, else the robot's own Wi-Fi (기본)
    sudo python3 wifi.py --boot                # (the boot service) by the 연결 방식
"""

import contextlib
import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

try:
    import fcntl                        # the robot (Linux); the self-test on Windows has none
except ImportError:                     # pragma: no cover
    fcntl = None

CLASSROOM_PRIORITY = 10          # every classroom network the same (see remember)
CONNECT_TIMEOUT_S = 45
BOOT_WAIT_S = 120                # at power-on: how long NetworkManager may take to join by itself
                                 # (a router on the same power strip boots slower than the robot)
RETRY_S = 90                     # no classroom network yet: ask for it again this often

# The robot's own Wi-Fi (로봇 Wi-Fi): a NetworkManager access point, addresses handed out by NetworkManager.
HOTSPOT_CON = "eduino-robot-wifi"        # its profile (autoconnect off: only boot() and hotspot_on() bring it up)
HOTSPOT_ADDR = "10.42.0.1"               # the robot on its own Wi-Fi (the app asks here first)
HOTSPOT_PASSWORD = "eduino1234"          # unless wifi.txt 로봇와이파이비밀번호= says another (8~63 characters)
HOTSPOT_CHANNEL = 6                      # 2.4 GHz, allowed everywhere (the world regulatory domain too)
AUTO_WAIT_S = 180                        # auto, power-on: the classroom network waited for this long, then the robot's own
                                         # Wi-Fi (a slower router is still joined later: AUTO_RETRY_S). 2026-12-03: 60 → 180,
                                         # a router on the same power strip as 21 robots comes up later than the robots
GUEST_LOOK_S = 900                       # auto, own Wi-Fi on with a PC on it: for this long after it came up a classroom
                                         # network seen in the air still takes the robot back (later the PC is left alone)
AUTO_RETRY_S = 180                       # auto, own Wi-Fi on and nobody on it: look for the classroom network again
PROBE_SETTLE_S = 8                       # the robot's own Wi-Fi down: NetworkManager may join a classroom network by itself
WATCH_S = 20                             # watch(): how often the 연결 방식 is checked again
BACKOFF_S = (0, 60, 180, 300)            # the robot's own Wi-Fi would not come up: wait longer before the next try
NM_RESTART_S = 600                       # NetworkManager restarted at most this often (it drops the LAN cable a moment)
MODES = ("auto", "router", "hotspot", "off")
LOCK_FILE = "/run/eduino-wifi.lock"      # one switch at a time across eduino-wifi, eduino-usb and the console server


class _NetLock:
    """A lock over every Wi-Fi switch, for this process (re-entrant: a switch may turn the robot's Wi-Fi off inside
    it) and across processes (flock on LOCK_FILE; without /run or root — the self-test, a user-run tool — this
    process only)."""

    def __init__(self):
        self._here = threading.RLock()
        self._depth = 0
        self._file = None

    def acquire(self, blocking=True):
        if not self._here.acquire(blocking):
            return False
        if self._depth == 0 and fcntl is not None:
            f = None
            for how in ("a", "r"):              # root makes it; a non-root program (the console server) only reads it
                try:
                    f = open(LOCK_FILE, how)
                    break
                except OSError:
                    pass
            if f is not None:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                except OSError:
                    f.close()
                    self._here.release()
                    return False
                self._file = f
        self._depth += 1
        return True

    def release(self):
        self._depth -= 1
        if self._depth == 0 and self._file is not None:
            try:
                fcntl.flock(self._file, fcntl.LOCK_UN)
            finally:
                self._file.close()
                self._file = None
        self._here.release()


NET_LOCK = _NetLock()


@contextlib.contextmanager
def net_lock(blocking=True):
    """`with net_lock() as mine:` — mine False only when not blocking and another switch is going on."""
    mine = NET_LOCK.acquire(blocking)
    try:
        yield mine
    finally:
        if mine:
            NET_LOCK.release()

# Elephant Robotics' own hotspot on the myCobot 280 RDK X5 image (see the module notes).
MAKER_DIR = "/usr/local/bin/hotspot-function"
MAKER_AUTOSTART = "/home/*/.config/autostart/hotspot_on.desktop"
AUTOSTART_OFF = ".off-by-eduino"         # the login autostart, set aside for good
HOSTAPD_CONF = "/etc/hostapd.conf"
STATE_FILE = "/etc/eduino-wifi.json"     # {"ssid": ...}: the classroom network this robot uses; {"off": true}: Wi-Fi off
UNIT_FILE = "/etc/systemd/system/eduino-wifi.service"


def _split_terse(line):
    """nmcli -t separates fields with ':' and escapes ':' and '\\' inside values."""
    out, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


MAKER_NEEDS_ROOT = ("이 로봇(RDK X5)은 Wi-Fi 장치를 다루려면 관리자 권한이 필요해요. "
                    "로봇 터미널에서 한 번만: cd ~/robot_console && sudo python3 wifi.py <Wi-Fi 이름> <비밀번호>")


# The 와이파이 설정 화면's request (2026-12-03): the console server runs as the robot's user and cannot switch the
# Wi-Fi on this robot, so it leaves {"ssid", "password"} here (in that user's home, beside robot_console/) and the
# eduino-usb service (root) takes it within a few seconds and joins.
REQUEST_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".eduino_wifi_request.json")
REQUEST_MAX_AGE_S = 180
REQUEST_TAKER = "/etc/systemd/system/eduino-usb.service"


def leave_request(ssid, password):
    """(the console server) Ask the root service to join `ssid`. Returns an error or None."""
    ssid = (ssid or "").strip()
    password = password or ""
    if not ssid or len(ssid.encode("utf-8")) > 32:
        return "Wi-Fi 이름을 넣어 주세요."
    if password and not (8 <= len(password) <= 63):
        return "Wi-Fi 비밀번호는 8~63자예요."
    if not os.path.exists(REQUEST_TAKER):
        return "이 로봇에는 USB 설치(eduino-usb)가 안 되어 있어 여기서 Wi-Fi 를 바꿀 수 없어요. 설치 도구로 먼저 설치해 주세요."
    tmp = REQUEST_FILE + ".new"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"ssid": ssid, "password": password}, f)
        os.replace(tmp, REQUEST_FILE)
    except OSError as exc:
        return f"요청을 남기지 못했어요: {exc}"
    return None


def take_request():
    """(root) The request left by the console server, taken away as it is read: {"ssid", "password"} or None. Only
    a plain small file of the console's own user, a few minutes old at most (no link, nothing left from another day)."""
    try:
        fd = os.open(REQUEST_FILE, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        import stat
        st = os.fstat(fd)
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
        try:
            os.remove(REQUEST_FILE)
        except OSError:
            pass
    try:
        owner = os.stat(os.path.dirname(os.path.abspath(__file__))).st_uid
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or len(raw) > 4096:
            return None
        if abs(time.time() - st.st_mtime) > REQUEST_MAX_AGE_S:
            return None
        req = json.loads(raw.decode("utf-8"))
        ssid, password = req.get("ssid"), req.get("password") or ""
        if not isinstance(ssid, str) or not isinstance(password, str) or not ssid.strip():
            return None
        return {"ssid": ssid.strip(), "password": password}
    except (OSError, ValueError, AttributeError):
        return None


class MakerHotspot:
    """The maker's hostapd hotspot (myCobot 280 RDK X5 image): turned off with the maker's own script and kept off."""

    def __init__(self, log):
        self.log = log

    @staticmethod
    def present():
        return os.path.exists(os.path.join(MAKER_DIR, "hotspot_off.sh"))

    @staticmethod
    def running():
        return subprocess.run(["pgrep", "-x", "hostapd"], capture_output=True).returncode == 0

    def _script(self, name, timeout=60):
        try:
            p = subprocess.run(["bash", os.path.join(MAKER_DIR, name)], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:   # (2026-12-03) it hung (TimeoutExpired): the caller goes on
            self.log(f"[Wi-Fi] {name} 가 끝나지 않았어요 ({type(exc).__name__}). 이어서 해요.")
            return
        if p.returncode != 0:
            self.log(f"[Wi-Fi] {name}: {(p.stderr or p.stdout).strip()[-200:]}")

    def off(self):
        """Hotspot off, wlan0 back to NetworkManager (the driver reloads, so wait for it)."""
        self.log("[Wi-Fi] 제조사 핫스팟을 끄는 중 (hotspot_off.sh)…")
        self._script("hotspot_off.sh")
        if self.running():
            subprocess.run(["pkill", "-x", "hostapd"], capture_output=True)
        subprocess.run(["systemctl", "stop", "isc-dhcp-server"], capture_output=True)

    def retire(self, here):
        """Never on again: no login autostart, no DHCP server, our boot service in charge of power-on.
        True when something was still set the maker's way."""
        changed = False
        for path in glob.glob(MAKER_AUTOSTART):
            os.replace(path, path + AUTOSTART_OFF)
            changed = True
        # hotspot_on.sh enables it again; on the classroom network it must not hand out addresses
        if subprocess.run(["systemctl", "is-enabled", "isc-dhcp-server"], capture_output=True, text=True).stdout.strip() == "enabled":
            subprocess.run(["systemctl", "disable", "isc-dhcp-server"], capture_output=True)
            changed = True
        unit = f"""[Unit]
Description=Eduino: the maker's hotspot kept off, then the 연결 방식 kept (classroom Wi-Fi / robot Wi-Fi / off) (wifi.py --boot)
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
# simple, not oneshot: with no classroom network yet it keeps asking for it
Type=simple
ExecStart={sys.executable} {os.path.join(here, "wifi.py")} --boot
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""
        try:
            with open(UNIT_FILE, encoding="utf-8") as f:
                same = f.read() == unit
        except OSError:
            same = False
        if not same:
            write_whole(UNIT_FILE, unit)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
            changed = True
        subprocess.run(["systemctl", "enable", "eduino-wifi.service"], capture_output=True)
        return changed


def write_whole(path, text, mode=0o644):
    """A file written whole or not at all (a power cut mid-write must not leave half a service unit): a temporary
    file beside it, flushed to the disk, then renamed over it."""
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _run(cmd, timeout=20):
    """A system command's output ("" when it is missing or fails): steps that may not apply on every robot."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def robot_tag():
    """Four letters for this robot: the Wi-Fi chip's MAC (its last 4 hex digits — as usb_setup.robot_name), else the
    machine id's hash (never one value shared by several robots)."""
    for path in sorted(glob.glob("/sys/class/net/wl*/address")) + sorted(glob.glob("/sys/class/net/e*/address")):
        try:
            with open(path, encoding="ascii") as f:
                mac = f.read().strip().replace(":", "")
            if len(mac) >= 4 and mac != "000000000000":
                return mac[-4:].upper()
        except OSError:
            pass
    try:
        with open("/etc/machine-id", encoding="ascii") as f:
            return hashlib.sha1(f.read().strip().encode()).hexdigest()[-4:].upper()
    except OSError:
        return "0000"


def hotspot_conf(state=None):
    """The robot's own Wi-Fi: its name (EDUINO-<tag> unless set) and password (reads only)."""
    h = (state if state is not None else _read_state()).get("hotspot") or {}
    ssid = (h.get("ssid") or "").strip() or f"EDUINO-{robot_tag()}"
    password = h.get("password") or HOTSPOT_PASSWORD
    return {"ssid": _cut_bytes(ssid, 32), "password": password}


def keep_name(ssid):
    """The robot's own Wi-Fi name kept in STATE_FILE the first time it is used (as root, under NET_LOCK), so it stays
    the same at every power-on and on the USB result file even if the tag would come out otherwise."""
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    state = _read_state()
    h = state.get("hotspot") or {}
    if not h.get("ssid"):
        try:
            _write_state({**state, "hotspot": {**h, "ssid": ssid}})
        except OSError:
            pass


def _cut_bytes(text, n):
    """At most n bytes of UTF-8 (a Wi-Fi name is 32 bytes), never half a letter."""
    out = text.encode("utf-8")[:n]
    return out.decode("utf-8", "ignore")


def _ssids(state):
    return [s for s in state.get("ssids") or [state.get("ssid")] if s]


def wifi_mode(state=None):
    """The 연결 방식 in STATE_FILE ('auto' when not set: a robot set up before it existed gets both ways)."""
    state = state if state is not None else _read_state()
    if state.get("off"):
        return "off"
    mode = state.get("mode")
    return mode if mode in MODES else "auto"


_NM_RESTARTED = [0.0]                   # when this program last restarted NetworkManager


def _read_state():
    """STATE_FILE: {"mode", "ssid", "ssids", "hotspot": {"ssid", "password"}}, {"off": true} Wi-Fi off, {} not set yet."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state):
    """Written whole or not at all (a power cut mid-write must not leave an empty file: that would read as 'auto')."""
    tmp = STATE_FILE + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


class Wifi:
    def __init__(self, demo=False, log=print):
        self.demo = demo
        self.log = log
        self.lock = threading.Lock()
        # the last switch: {"ssid", "state": "switching"|"ok"|"failed", "error", "at"}
        self.last = None
        self._demo_net = {"ssid": "EDUINO-LAB", "mode": "wifi"}
        self.maker = None if demo or not MakerHotspot.present() else MakerHotspot(log)

    # ---------------------------------------------------------------- nmcli
    def _nm(self, *args, timeout=15):
        try:
            p = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise RuntimeError("이 로봇에는 nmcli(네트워크 관리자)가 없어요.")
        except subprocess.TimeoutExpired:
            raise RuntimeError("네트워크 관리자가 응답하지 않아요.")
        if p.returncode != 0:
            msg = (p.stderr or p.stdout).strip()
            if "not authorized" in msg.lower() or "insufficient privileges" in msg.lower():
                raise RuntimeError("이 서버에는 Wi-Fi 를 바꿀 권한이 없어요. 로봇 터미널에서 'sudo python3 wifi.py <Wi-Fi 이름> <비밀번호>' 로 바꿔 주세요.")
            if "secrets were required" in msg.lower() or "password" in msg.lower():
                raise RuntimeError("비밀번호가 맞지 않아요.")
            if "no suitable device found" in msg.lower():
                raise RuntimeError("로봇의 Wi-Fi 장치(wlan0)를 네트워크 관리자가 아직 쓰지 못해요. 로봇을 껐다 켠 뒤 다시 해 주세요.")
            if "no network with ssid" in msg.lower() or "could not be found" in msg.lower():
                raise RuntimeError("그 이름의 Wi-Fi 를 찾지 못했어요. 이름(대소문자·띄어쓰기)과 공유기가 켜져 있는지 확인해 주세요.")
            raise RuntimeError(msg or "nmcli 오류")
        return p.stdout

    def _device(self):
        for line in self._nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device").splitlines():
            dev, typ, state, conn = (_split_terse(line) + ["", "", "", ""])[:4]
            if typ == "wifi":
                return dev, state, conn
        raise RuntimeError("Wi-Fi 장치를 찾지 못했어요.")

    def _mode(self, conn):
        if not conn or conn == "--":
            return None, None
        out = self._nm("-t", "-f", "802-11-wireless.mode,802-11-wireless.ssid", "connection", "show", conn)
        vals = dict(_split_terse(l)[:2] for l in out.splitlines() if ":" in l)
        mode = vals.get("802-11-wireless.mode", "")
        return ("hotspot" if mode == "ap" else "wifi"), vals.get("802-11-wireless.ssid", conn)

    def _is_hotspot(self, conn):
        try:
            return self._mode(conn)[0] == "hotspot"
        except RuntimeError:
            return False

    def _take_wlan(self, radio=True):
        """Hand the Wi-Fi chip back to NetworkManager after the maker's hotspot: hostapd's hotspot_on.sh
        masks wpa_supplicant, and NetworkManager leaves a device it saw unmanaged alone, so without this
        a join fails with "No suitable device found" (only eth0 left to try). The chip may also be left
        blocked, in access-point mode or holding the hotspot's 10.42.0.1: NetworkManager then shows it
        "unavailable"."""
        _run(["rfkill", "unblock", "wifi"])
        _run(["systemctl", "unmask", "wpa_supplicant"])
        _run(["systemctl", "enable", "wpa_supplicant"])
        _run(["systemctl", "start", "wpa_supplicant"])
        own = self.own_hotspot_active(unknown=True)   # the robot's own Wi-Fi: NetworkManager's, never torn down here
        for path in glob.glob("/sys/class/net/*/wireless"):
            dev = path.split("/")[-2]
            if not MakerHotspot.running() and not own:
                # (2026-12 연결 간편화) Only a chip the maker's hotspot left behind is wiped: still in access-point
                # mode, or holding its 10.42.0.1. A flush every time also took away the address the classroom
                # Wi-Fi had just handed out (NetworkManager kept saying "connected", so the USB result said
                # 성공 with no address: 2026-12-02, two routers alike).
                if "type AP" in _run(["iw", "dev", dev, "info"]):
                    _run(["ip", "addr", "flush", "dev", dev])
                    _run(["ip", "link", "set", dev, "down"])
                    _run(["iw", "dev", dev, "set", "type", "managed"])
                elif f"inet {HOTSPOT_ADDR}/" in _run(["ip", "-4", "-o", "addr", "show", "dev", dev]):
                    _run(["ip", "addr", "del", f"{HOTSPOT_ADDR}/24", "dev", dev])
                _run(["ip", "link", "set", dev, "up"])
            try:
                self._nm("device", "set", dev, "managed", "yes")
            except RuntimeError:
                pass
        if radio:
            self._radio(True)

    def renew_address(self):
        """Wi-Fi joined but no IPv4 on it: ask NetworkManager to bring the connection up again (it asks the
        router for an address again). Needs root; True when it asked."""
        if self.demo or os.geteuid() != 0:
            return False
        try:
            dev, state, conn = self._device()
            if not conn or conn == "--":
                return False
            self._nm("--wait", "30", "connection", "up", "id", conn, "ifname", dev, timeout=40)
            return True
        except RuntimeError:
            return False

    def _ready_device(self):
        """The Wi-Fi device once NetworkManager can use it; if it stays unavailable, NetworkManager is
        restarted once (it can miss wpa_supplicant coming back after the hotspot) and waited for again."""
        dev, state, conn = self._wait_device()
        if state in ("unavailable", "unmanaged") and os.geteuid() == 0 and time.time() - _NM_RESTARTED[0] >= NM_RESTART_S:
            _NM_RESTARTED[0] = time.time()
            self.log(f"[Wi-Fi] {dev} 가 아직 준비되지 않아 ({state}) 네트워크 관리자를 다시 켜요.")
            self._take_wlan()
            _run(["systemctl", "restart", "NetworkManager"], timeout=60)
            time.sleep(3)
            self._take_wlan()
            dev, state, conn = self._wait_device()
        return dev, state, conn

    def _wait_device(self, timeout=40):
        """The Wi-Fi device once NetworkManager can use it (after the maker's script reloads the driver)."""
        end = time.time() + timeout
        while True:
            try:
                dev, state, conn = self._device()
                if state not in ("unavailable", "unmanaged"):
                    return dev, state, conn
            except RuntimeError:
                pass
            if time.time() > end:
                return self._device()
            time.sleep(1)

    def retire_hotspot(self):
        """No robot hotspot: the maker's hotspot off and kept off (login and power-on), hotspot profiles in
        NetworkManager no longer joined by themselves, wlan0 back to NetworkManager. Needs root; safe to run
        again and again (the installer, the eduino-usb service and every power-on do). True when it changed something."""
        if self.demo or os.geteuid() != 0:
            return False
        with net_lock():
            return self._retire()

    def _retire(self):
        changed = False
        if self.maker:
            if MakerHotspot.running():
                self.maker.off()
                changed = True
            changed = self.maker.retire(os.path.dirname(os.path.abspath(__file__))) or changed
        try:
            for line in self._nm("-t", "-f", "NAME,TYPE,AUTOCONNECT", "connection", "show").splitlines():
                name, typ, auto = (_split_terse(line) + ["", "", ""])[:3]
                if typ in ("802-11-wireless", "wifi") and auto == "yes" and name != HOTSPOT_CON and self._is_hotspot(name):
                    self._nm("connection", "modify", "id", name, "connection.autoconnect", "no")
                    self.log(f"[Wi-Fi] 핫스팟 '{name}' 은 이제 저절로 켜지지 않아요.")
                    changed = True
        except RuntimeError:
            pass
        self._take_wlan(radio=not _read_state().get("off"))
        if changed:
            self.log("[Wi-Fi] 제조사 핫스팟을 껐어요. 로봇 Wi-Fi 는 연결 방식에 따라 로봇 프로그램이 켜요.")
        return changed

    def boot(self):
        """Power-on (eduino-wifi.service): the maker's hotspot kept off, the classroom network waited for once, then
        kept by the 연결 방식 for as long as the robot runs (watch). Never returns."""
        try:
            self.retire_hotspot()
        except Exception as exc:                # (the maker's script may hang; the watch must still run)
            self.log(f"[Wi-Fi] 제조사 핫스팟을 끄다가 오류 (계속해요): {exc}")
        state = _read_state()
        mode = wifi_mode(state)
        if mode == "off":
            self._radio(False)
            self.log("[Wi-Fi] 켜짐: Wi-Fi 는 꺼 둠 (유선 LAN 으로만 연결).")
        else:
            try:
                self._ready_device()            # the chip freed from the maker's hotspot before asking for a network
            except RuntimeError:
                pass
            nets = self._known(state)
            if nets and mode == "router":
                self._wait_classroom(nets, BOOT_WAIT_S)
            elif nets and mode == "auto":
                self._wait_classroom(nets, AUTO_WAIT_S)
        self.watch(fresh=True)

    def _known(self, state):
        """The classroom networks to look for: those the 연결 방식 keeps (STATE_FILE), else the robot's own saved Wi-Fi
        profiles that join by themselves (a network joined by hand from the robot's desktop)."""
        nets = _ssids(state)
        if nets:
            return nets
        try:
            out = self._nm("-t", "-f", "NAME,TYPE,AUTOCONNECT", "connection", "show")
        except RuntimeError:
            return []
        found = []
        for line in out.splitlines():
            name, typ, auto = (_split_terse(line) + ["", "", ""])[:3]
            if typ in ("802-11-wireless", "wifi") and auto == "yes" and name != HOTSPOT_CON and not self._is_hotspot(name):
                found.append(name)
        return found

    def watch(self, fresh=False):
        """Keep the robot on a network by the 연결 방식, read again on every pass (a USB stick may change it):
          router  the classroom networks, asked for again every RETRY_S (never the robot's own Wi-Fi)
          hotspot the robot's own Wi-Fi up
          auto    a classroom network if one is up; none — the robot's own Wi-Fi (right after the power-on wait, at
                  once; later, after asking for a classroom network once); on its own Wi-Fi with nobody on it, every
                  AUTO_RETRY_S a look for a classroom network (its own Wi-Fi is down ~10~45 s then)
          off     the radio kept off
        A pass is skipped while another program is switching (NET_LOCK); after a failure to bring the robot's own
        Wi-Fi up the next tries wait longer (BACKOFF_S). An error in a pass is logged, never the end."""
        last_ask = last_probe = time.time()
        backoff, retry_at = 0, 0.0
        own_since = 0.0                         # when this watch brought the robot's own Wi-Fi up (0: it did not)
        while True:
            if not fresh:
                time.sleep(WATCH_S)
            try:
                with net_lock(blocking=False) as mine:
                    if not mine:
                        continue
                    state = _read_state()
                    mode = wifi_mode(state)
                    if mode == "off":
                        if self._radio_on():
                            self.hotspot_off()
                            self._radio(False)
                        continue
                    nets = self._known(state)
                    try:
                        _, dev_state, conn = self._device()
                    except RuntimeError:
                        continue
                    up = dev_state.startswith("connected")
                    on_own = up and conn == HOTSPOT_CON
                    on_class = up and conn != HOTSPOT_CON
                    now = time.time()
                    if on_class and not self._kept(conn, nets):
                        # (2026-12-03) On a Wi-Fi that is not in the setting any more (an older classroom's profile
                        # NetworkManager joined by itself): the robot stays reachable there, and moves over only
                        # when a network of the setting is really in the air; a failed move goes back.
                        if now - last_ask >= RETRY_S:
                            last_ask = now
                            self._leave_stray(conn, nets)
                        continue
                    if mode == "router":
                        if on_own:
                            self.hotspot_off()
                        if not on_class and nets and now - last_ask >= RETRY_S:
                            last_ask = now
                            self._take_wlan()
                            found = self._up_any(nets, 30)
                            if found:
                                self.log(f"[Wi-Fi] '{found}' 에 연결됐어요.")
                        continue
                    if mode == "auto" and on_class:
                        backoff = 0
                        continue
                    if not on_own:
                        if now < retry_at:
                            continue
                        if mode == "auto" and nets and not fresh and dev_state != "connecting":
                            found = self._up_any(nets, 20)
                            if found:
                                self.log(f"[Wi-Fi] '{found}' 에 연결됐어요.")
                                continue
                        if mode == "auto" and dev_state == "connecting":
                            continue            # NetworkManager is joining a network by itself: let it
                        if self.hotspot_on():
                            backoff = 0
                            own_since = time.time()
                        else:
                            backoff = min(backoff + 1, len(BACKOFF_S) - 1)
                            retry_at = time.time() + BACKOFF_S[backoff]
                        last_probe = time.time()
                    elif mode == "auto" and nets and now - last_probe >= AUTO_RETRY_S:
                        last_probe = now
                        if self.hotspot_guests():
                            # A PC is on the robot's Wi-Fi: not taken away from it — except (2026-12-03) in the first
                            # GUEST_LOOK_S after the robot's Wi-Fi came up, when a classroom network is seen in the
                            # air (the router was only slow at power-on). Later, or when the chip cannot look while
                            # it is an access point, nothing is changed (a class on the robot's Wi-Fi is not disturbed).
                            if not own_since or now - own_since > GUEST_LOOK_S:
                                continue
                            seen = self._visible_as_ap()
                            if not any(n in seen for n in nets):
                                continue
                            self.log("[Wi-Fi] 교실 Wi-Fi 가 보여서, PC 가 붙어 있어도 로봇 Wi-Fi 를 끄고 그쪽으로 옮겨요.")
                        if self._probe(nets):
                            continue
                        self.hotspot_on()
            except Exception as exc:            # one bad pass (nmcli output, a file) never ends the watch
                self.log(f"[Wi-Fi] 확인 중 오류 (계속해요): {exc}")
            finally:
                fresh = False

    def _probe(self, nets):
        """The robot's own Wi-Fi down for a look for a classroom network: NetworkManager may join one by itself (it
        is given a few seconds), else the ones seen in a scan are asked for (all of them when the scan fails).
        True when the robot is on a classroom network now."""
        self.hotspot_off()
        time.sleep(PROBE_SETTLE_S)
        try:
            _, dev_state, conn = self._device()
            if dev_state.startswith("connected") and conn != HOTSPOT_CON:
                self.log(f"[Wi-Fi] 교실 Wi-Fi '{conn}' 에 붙었어요 (로봇 Wi-Fi 끔).")
                return True
        except RuntimeError:
            pass
        seen = self._visible()
        tries = [n for n in nets if n in seen] if seen else nets
        found = self._up_any(tries, 20) if tries else None
        if found:
            self.log(f"[Wi-Fi] 교실 Wi-Fi '{found}' 가 생겨서 그쪽에 붙었어요 (로봇 Wi-Fi 끔).")
            return True
        return False

    def _kept(self, conn, nets):
        """Is the connection `conn` one of the setting's networks (by profile name or by its Wi-Fi name)? True too
        when there is no setting or NetworkManager cannot say: then nothing is changed."""
        if not nets or conn in nets:
            return True
        try:
            return self._mode(conn)[1] in nets
        except Exception:
            return True

    def _leave_stray(self, conn, nets):
        """From a Wi-Fi outside the setting over to one of the setting's, only when one is seen in a scan; the old
        connection is brought back when the move fails (the robot never ends up on nothing because of this)."""
        seen = self._visible()
        tries = [n for n in nets if n in seen]
        if not tries:
            return
        self.log(f"[Wi-Fi] 지금 붙은 '{conn}' 은 설정에 없는 Wi-Fi 예요. 설정한 {' · '.join(repr(n) for n in tries)} 로 옮겨요.")
        found = self._up_any(tries, 30)
        if found:
            self.log(f"[Wi-Fi] '{found}' 에 연결됐어요.")
            self._quiet_others(nets)
            return
        try:
            self._nm("--wait", "30", "connection", "up", "id", conn, timeout=40)
            self.log(f"[Wi-Fi] 옮기지 못해 '{conn}' 에 그대로 있어요.")
        except RuntimeError as exc:
            self.log(f"[Wi-Fi] '{conn}' 로도 돌아가지 못했어요: {exc}")

    def _quiet_others(self, ssids):
        """After a join: the other saved classroom profiles (an earlier classroom's Wi-Fi) no longer join by
        themselves, so a slow router at power-on does not send the robot back to the old network, where no PC is.
        Kept, not deleted: a stick with that Wi-Fi turns it on again (connect / remember make a fresh profile).
        Never the robot's own Wi-Fi, never a profile of the setting (by name or by Wi-Fi name)."""
        try:
            out = self._nm("-t", "-f", "NAME,TYPE,AUTOCONNECT", "connection", "show")
        except RuntimeError:
            return
        for line in out.splitlines():
            name, typ, auto = (_split_terse(line) + ["", "", ""])[:3]
            if typ not in ("802-11-wireless", "wifi") or auto != "yes" or name == HOTSPOT_CON or name in ssids:
                continue
            try:
                mode, ssid = self._mode(name)
                if mode != "wifi" or ssid in ssids:
                    continue
                self._nm("connection", "modify", "id", name, "connection.autoconnect", "no")
                self.log(f"[Wi-Fi] 예전 Wi-Fi '{name}' 은 이제 저절로 붙지 않아요 (지금 설정: {' · '.join(repr(s) for s in ssids)}).")
            except RuntimeError:
                pass

    def _visible_as_ap(self):
        """Network names seen while the robot's own Wi-Fi is up (NetworkManager does not scan as an access point;
        `iw … scan ap-force` asks the chip itself). [] when the chip cannot: nothing is changed then."""
        try:
            dev, _, _ = self._device()
            p = subprocess.run(["iw", "dev", dev, "scan", "ap-force"], capture_output=True, text=True, timeout=20)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return []
        if p.returncode != 0:
            return []
        return [line.split("SSID:", 1)[1].strip() for line in p.stdout.splitlines() if line.strip().startswith("SSID:")]

    def _visible(self):
        """Network names in a fresh scan (none when the chip cannot scan right now)."""
        try:
            dev, _, _ = self._device()
            out = self._nm("-t", "-f", "SSID", "device", "wifi", "list", "ifname", dev, "--rescan", "yes", timeout=25)
        except RuntimeError:
            return []
        return [s for s in (_split_terse(line)[0] for line in out.splitlines()) if s]

    def _wait_classroom(self, ssids, wait_s):
        """Wait up to wait_s for one of the classroom networks (asked for once halfway). True once on one."""
        end = time.time() + wait_s
        asked = False
        while True:
            try:
                _, dev_state, conn = self._device()
                if dev_state.startswith("connected") and conn in ssids:
                    self.log(f"[Wi-Fi] 켜짐: '{conn}' 에 연결됐어요.")
                    return True
                if not asked and dev_state == "disconnected" and time.time() > end - wait_s / 2:
                    asked = True
                    with net_lock():
                        self._up_any(ssids, 20)
            except RuntimeError:
                pass
            if time.time() > end:
                self.log(f"[Wi-Fi] 켜짐: {' · '.join(repr(s) for s in ssids)} 가 아직 없어요 (랜선은 그대로 쓸 수 있어요).")
                return False
            time.sleep(2)

    # ---------------------------------------------------------------- the robot's own Wi-Fi
    def own_hotspot_active(self, unknown=False):
        """Is the robot's own Wi-Fi (HOTSPOT_CON) up now? `unknown`: the answer when NetworkManager cannot say
        (True where a wrong False would tear the access point down)."""
        if self.demo:
            return self._demo_net.get("mode") == "hotspot"
        try:
            out = self._nm("-t", "-f", "NAME", "connection", "show", "--active")
        except RuntimeError:
            return unknown
        return any(_split_terse(line)[0] == HOTSPOT_CON for line in out.splitlines())

    def hotspot_on(self, ssid=None, password=None):
        """The robot's own Wi-Fi up. Already up with the same name and password: left as it is (the PCs on it stay).
        True when up. The name made from the robot's tag is kept in STATE_FILE (as root) the first time."""
        if self.demo:
            conf = hotspot_conf()
            self._demo_net = {"ssid": ssid or conf["ssid"], "mode": "hotspot"}
            return True
        with net_lock():
            conf = hotspot_conf()
            ssid = _cut_bytes(ssid or conf["ssid"], 32)
            password = password or conf["password"]
            keep_name(ssid)
            if self.own_hotspot_active():
                try:
                    now_ssid = self._nm("--escape", "no", "-g", "802-11-wireless.ssid", "connection", "show", "id", HOTSPOT_CON).strip()
                    now_pw = self._nm("--escape", "no", "-s", "-g", "802-11-wireless-security.psk", "connection", "show", "id", HOTSPOT_CON).strip()
                    if now_ssid == ssid and now_pw == password:
                        return True
                except RuntimeError:
                    pass
            try:
                self._radio(True)
                dev, _, _ = self._ready_device()
                try:
                    self._nm("connection", "delete", "id", HOTSPOT_CON)
                except RuntimeError:
                    pass
                self._nm("connection", "add", "type", "wifi", "ifname", dev, "con-name", HOTSPOT_CON, "ssid", ssid,
                         "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg", "802-11-wireless.channel", str(HOTSPOT_CHANNEL),
                         "802-11-wireless.powersave", "2",
                         "ipv4.method", "shared", "ipv4.addresses", f"{HOTSPOT_ADDR}/24", "ipv6.method", "disabled",
                         # WPA2 (AES) only: Windows and phones join it without asking about security types
                         "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp",
                         "wifi-sec.group", "ccmp", "wifi-sec.psk", password,
                         "connection.autoconnect", "no")
                self._nm("--wait", "30", "connection", "up", "id", HOTSPOT_CON, timeout=45)
                self._no_forward(dev)
                self._said = None
                self.log(f"[Wi-Fi] 로봇 Wi-Fi 를 켰어요: 이름 '{ssid}' · 주소 {HOTSPOT_ADDR}. PC 를 이 Wi-Fi 에 연결하세요.")
                return True
            except RuntimeError as exc:
                msg = f"[Wi-Fi] 로봇 Wi-Fi 를 켜지 못했어요: {exc}"
                if msg != getattr(self, "_said", None):     # the same failure again: not written again
                    self._said = msg
                    self.log(msg)
                return False

    def _no_forward(self, dev):
        """The robot's Wi-Fi reaches the robot only: no way through it to the LAN cable's network (NetworkManager's
        'shared' would pass it on — a school network behind a robot must not be open to anyone on its Wi-Fi)."""
        for rule in (["-i", dev], ["-o", dev]):
            if subprocess.run(["iptables", "-C", "FORWARD", *rule, "-j", "DROP"], capture_output=True).returncode != 0:
                if subprocess.run(["iptables", "-I", "FORWARD", "1", *rule, "-j", "DROP"], capture_output=True).returncode != 0:
                    self.log("[Wi-Fi] iptables 로 로봇 Wi-Fi 의 전달을 막지 못했어요 (iptables 없음?).")
                    return

    def hotspot_off(self):
        """The robot's own Wi-Fi down (its profile kept)."""
        if self.demo:
            if self._demo_net.get("mode") == "hotspot":
                self._demo_net = {"ssid": None, "mode": None}
            return
        with net_lock():
            if self.own_hotspot_active():
                try:
                    self._nm("connection", "down", "id", HOTSPOT_CON, timeout=20)
                except RuntimeError:
                    pass

    def hotspot_guests(self):
        """How many devices are on the robot's own Wi-Fi now (unknown — no `iw` — counts as one: never dropped)."""
        if self.demo:
            return 0
        try:
            dev, _, _ = self._device()
        except RuntimeError:
            return 1
        try:
            p = subprocess.run(["iw", "dev", dev, "station", "dump"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return 1
        return p.stdout.count("Station ") if p.returncode == 0 else 1

    def set_mode(self, mode, hotspot=None):
        """Keep the 연결 방식 (and the robot's own Wi-Fi's name / password) for the next pass and power-on. Needs root."""
        if self.demo or os.geteuid() != 0 or mode not in MODES:
            return
        with net_lock():
            state = _read_state()
            state.pop("off", None)
            if mode == "off":
                state = {"off": True}
            else:
                state["mode"] = mode
            if hotspot:
                h = {k: v for k, v in hotspot.items() if v}
                if h:
                    state["hotspot"] = {**(state.get("hotspot") or {}), **h}
            _write_state(state)

    def _up_any(self, ssids, wait_s):
        """The first of these remembered networks that comes up (its name), else None."""
        for ssid in ssids:
            try:
                self._nm("--wait", str(wait_s), "connection", "up", "id", ssid, timeout=wait_s + 10)
                _, state, conn = self._device()
                if state.startswith("connected") and conn == ssid:
                    return ssid
            except RuntimeError:
                pass
        return None

    def classroom_mode(self, ssid, ssids=None):
        """After a join: power-on asks for this network first (then the others remembered with it, ssids)."""
        if self.demo or os.geteuid() != 0:
            return
        ssids = [ssid] + [s for s in (ssids or []) if s != ssid]
        with net_lock():
            self._keep_classroom(ssid, ssids)
            try:
                self._quiet_others(ssids)       # (2026-12-03) an earlier classroom's Wi-Fi no longer pulls the robot back
            except Exception as exc:
                self.log(f"[Wi-Fi] 예전 Wi-Fi 정리 중 오류 (계속해요): {exc}")
        self.retire_hotspot()
        self.log(f"[Wi-Fi] 켤 때마다 {' · '.join(repr(s) for s in ssids)} 중 있는 쪽에 붙어요.")

    def _keep_classroom(self, ssid, ssids):
        old = _read_state()
        keep = {k: old[k] for k in ("mode", "hotspot") if k in old}
        if keep.get("mode") == "hotspot":
            keep["mode"] = "auto"               # joined a classroom network by hand: it is kept for power-on too
        _write_state({**keep, "ssid": ssid, "ssids": ssids})

    def adopt(self, conn, password):
        """A network joined by hand (the desktop's Wi-Fi menu): its profile may keep the password in the
        logged-in user's keyring and belong to that user only, so after power-on nobody is there to unlock
        it. Make it the robot's own, like one joined from wifi.txt: password stored for the system, for every
        user, joined by itself at power-on."""
        if self.demo or not conn:
            return
        args = ["connection", "modify", "id", conn, "connection.permissions", "", "connection.autoconnect", "yes",
                "connection.autoconnect-priority", str(CLASSROOM_PRIORITY), "802-11-wireless.powersave", "2"]
        try:                                    # the robot is on it now: a password kept for the system already works
            flags = self._nm("--escape", "no", "-g", "802-11-wireless-security.psk-flags", "connection", "show", "id", conn).strip()
        except RuntimeError:
            flags = ""
        if flags.startswith("0"):
            password = ""
        if password:
            args += ["802-11-wireless-security.psk", password, "802-11-wireless-security.psk-flags", "0"]
        try:
            self._nm(*args)
            self.log(f"[Wi-Fi] 손으로 연결한 '{conn}' 을 로봇이 켤 때마다 붙도록 저장했어요.")
        except RuntimeError as exc:
            self.log(f"[Wi-Fi] '{conn}' 을 저장하지 못했어요: {exc}")

    def remember(self, ssid, password):
        """Keep another network for later without joining it now: NetworkManager joins it by itself when
        it is there and the one in use is not. Every classroom network gets the same priority, so after a
        moment without signal the robot goes back to the one it was on (NetworkManager prefers the most
        recently used of equal ones), not over to another router where the PC cannot see it."""
        if self.demo:
            return
        try:
            dev, _, _ = self._device()
            try:
                self._nm("connection", "delete", "id", ssid)
            except RuntimeError:
                pass
            args = ["connection", "add", "type", "wifi", "ifname", dev, "con-name", ssid, "ssid", ssid,
                    "802-11-wireless.hidden", "yes", "802-11-wireless.powersave", "2",
                    "connection.autoconnect", "yes", "connection.autoconnect-priority", str(CLASSROOM_PRIORITY)]
            if password:
                args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
            self._nm(*args)
            self.log(f"[Wi-Fi] '{ssid}' 도 기억해 둬요 (있으면 저절로 붙어요).")
        except RuntimeError as exc:
            self.log(f"[Wi-Fi] '{ssid}' 를 기억하지 못했어요: {exc}")

    def even_out(self):
        """Robots set up before every remembered network had the same priority (wifi.txt order, 10, 9 …):
        give them all CLASSROOM_PRIORITY, so a short drop does not move the robot to the other router."""
        if self.demo:
            return
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                ssids = json.load(f).get("ssids") or []
        except (OSError, ValueError, AttributeError):
            return
        for ssid in ssids if len(ssids) > 1 else []:
            try:
                out = self._nm("-g", "connection.autoconnect-priority", "connection", "show", "id", ssid)
                if out.strip() != str(CLASSROOM_PRIORITY):
                    self._nm("connection", "modify", "id", ssid, "connection.autoconnect-priority", str(CLASSROOM_PRIORITY))
                    self.log(f"[Wi-Fi] '{ssid}' 의 순위를 다른 교실 Wi-Fi 와 같게 맞췄어요.")
            except RuntimeError:
                pass

    def _radio(self, on):
        try:
            self._nm("radio", "wifi", "on" if on else "off")
        except RuntimeError as exc:
            self.log(f"[Wi-Fi] 무선을 {'켜지' if on else '끄지'} 못했어요: {exc}")

    def _radio_on(self):
        """Is the Wi-Fi radio on (off after `--off`)?"""
        try:
            return self._nm("radio", "wifi").strip() != "disabled"
        except RuntimeError:
            return True

    # ---------------------------------------------------------------- API
    def off(self):
        """Wi-Fi off for a classroom that uses only the LAN cable (needs root). Returns an error or None."""
        if self.demo:
            self._demo_net = {"ssid": None, "mode": "off"}
            return None
        if os.geteuid() != 0:
            return MAKER_NEEDS_ROOT
        if not self.lock.acquire(blocking=False):
            return "이미 Wi-Fi 를 바꾸는 중이에요."
        try:
            _write_state({"off": True})
            with net_lock():
                self.hotspot_off()
                self.retire_hotspot()
                self._radio(False)
            self.log("[Wi-Fi] 꺼 둠: 켤 때도 Wi-Fi 를 켜지 않아요 (유선 LAN 으로만 연결).")
            self.last = {"ssid": "(Wi-Fi 끔)", "state": "ok", "error": "", "at": time.time()}
            return None
        except Exception as exc:
            return f"Wi-Fi 를 끄지 못했어요: {exc}"
        finally:
            self.lock.release()

    def status(self):
        """Where the robot is connected now."""
        if self.demo:
            return {**self._demo_net, "device": "wlan0", "last": self.last}
        if self.maker and MakerHotspot.running():   # a robot not set up by the kit yet
            return {"device": "wlan0", "state": "connected", "mode": "hotspot", "ssid": None,
                    "connection": "hostapd", "last": self.last}
        if not self._radio_on():
            return {"device": "wlan0", "state": "off", "mode": "off", "ssid": None, "connection": None, "last": self.last}
        dev, state, conn = self._device()
        mode, ssid = self._mode(conn) if state.startswith("connected") else (None, None)
        out = {"device": dev, "state": state, "mode": mode, "ssid": ssid, "connection": conn, "last": self.last,
               "way": wifi_mode()}
        if conn == HOTSPOT_CON:
            out.update(mode="robot-wifi", address=HOTSPOT_ADDR, guests=self.hotspot_guests())
        return out

    def scan(self):
        """Nearby networks, strongest first."""
        if self.demo:
            nets = [("EDUINO-LAB", 82), ("School-WiFi", 64), ("Library 2F", 31)]
            return [{"ssid": n, "signal": sig, "secure": True, "current": n == self._demo_net["ssid"]} for n, sig in nets]
        if self.maker and MakerHotspot.running():
            return []                           # the maker's hotspot holds the radio: nothing to scan with
        dev, _, _ = self._device()
        try:
            out = self._nm("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", dev, "--rescan", "yes", timeout=25)
        except RuntimeError:
            out = self._nm("-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", dev)
        seen = {}
        for line in out.splitlines():
            inuse, ssid, signal, sec = (_split_terse(line) + ["", "", "0", ""])[:4]
            if not ssid:
                continue
            item = {"ssid": ssid, "signal": int(signal or 0), "secure": bool(sec and sec != "--"), "current": inuse == "*"}
            if ssid not in seen or item["signal"] > seen[ssid]["signal"]:
                seen[ssid] = item
        return sorted(seen.values(), key=lambda n: -n["signal"])

    def connect(self, ssid, password, on_done=None):
        """Join `ssid` in the background (the answer to the browser goes out first). Returns an error or None."""
        ssid = (ssid or "").strip()
        if not ssid or len(ssid) > 32:
            return "Wi-Fi 이름을 넣어 주세요."
        if password and not (8 <= len(password) <= 63):
            return "Wi-Fi 비밀번호는 8~63자예요."
        if self.maker and os.geteuid() != 0:
            return MAKER_NEEDS_ROOT
        if not self.lock.acquire(blocking=False):
            return "이미 Wi-Fi 를 바꾸는 중이에요."
        self.last = {"ssid": ssid, "state": "switching", "error": "", "at": time.time()}
        threading.Thread(target=self._switch, args=(ssid, password, on_done), daemon=True).start()
        return None

    # ---------------------------------------------------------------- background work
    def _switch(self, ssid, password, on_done):
        locked = False
        try:
            time.sleep(1.5)                     # let the answer reach the browser first
            if self.demo:
                time.sleep(2)
                self._demo_net = {"ssid": ssid, "mode": "wifi"}
                self.last.update(state="ok")
                self.log(f"[Wi-Fi] (데모) '{ssid}' 에 연결했어요.")
                return
            NET_LOCK.acquire()                  # no other switch (boot watch, USB, console) in the middle of this one
            locked = True
            self._radio(True)                   # after `--off`
            was_own = self.own_hotspot_active()
            self.hotspot_off()                  # the robot's own Wi-Fi gives the chip to the classroom network
            self.retire_hotspot()               # a robot not set up by the kit yet still has its hotspot on
            self._take_wlan()
            dev, state, before = self._ready_device()
            if state in ("unavailable", "unmanaged"):
                raise RuntimeError(f"로봇의 Wi-Fi 장치({dev})가 준비되지 않았어요 ({state}). 로봇을 껐다 켠 뒤 다시 해 주세요.")
            self.log(f"[Wi-Fi] '{ssid}' 에 연결하는 중… (지금 연결: {before})")
            # A profile made from the name and password alone, not from the scan list: right after
            # the driver reloads the robot has not scanned yet, so the classroom network is not listed.
            # "hidden" makes NetworkManager ask for that name directly instead of waiting to see it.
            # The robot on this very network now (a password changed again): the new profile under another name,
            # the working one replaced only once the new one is up — a wrong password leaves the robot where it was.
            name = f"{ssid} (새로)" if before == ssid else ssid
            try:
                self._nm("connection", "delete", "id", name)       # an earlier try with the same name
            except RuntimeError:
                pass
            args = ["connection", "add", "type", "wifi", "ifname", dev, "con-name", name, "ssid", ssid,
                    "802-11-wireless.hidden", "yes",
                    # no Wi-Fi power saving: a dozing robot answers 로봇 찾기 too late and is missed
                    "802-11-wireless.powersave", "2",
                    # joined by itself at power-on, like every classroom network (see remember)
                    "connection.autoconnect", "yes", "connection.autoconnect-priority", str(CLASSROOM_PRIORITY)]
            if password:
                args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
            try:
                self._nm(*args)
                self._nm("--wait", str(CONNECT_TIMEOUT_S), "connection", "up", "id", name, "ifname", dev, timeout=CONNECT_TIMEOUT_S + 10)
                if name != ssid:
                    self._nm("connection", "delete", "id", ssid)
                    self._nm("connection", "modify", "id", name, "connection.id", ssid)
                self.classroom_mode(ssid)
                self.last.update(state="ok")
                self.log(f"[Wi-Fi] '{ssid}' 에 연결했어요. 다음부터 켜면 이 Wi-Fi 에 먼저 붙어요.")
            except RuntimeError as exc:
                self.last.update(state="failed", error=str(exc))
                self.log(f"[Wi-Fi] 연결 실패: {exc} — 원래 연결({before})로 돌아가요.")
                try:
                    self._nm("connection", "delete", "id", name)   # no half-made profile left to retry at boot
                except RuntimeError:
                    pass
                if was_own or (wifi_mode() in ("auto", "hotspot") and before in ("", "--", None)):
                    self.hotspot_on()           # back on the robot's own Wi-Fi (the PC that asked may be on it)
                elif before and before != "--" and not self._is_hotspot(before):
                    try:
                        self._nm("connection", "up", before, timeout=40)
                    except RuntimeError as exc2:
                        self.log(f"[Wi-Fi] 원래 연결로도 못 돌아갔어요: {exc2}")
        except Exception as exc:                # never leave the lock held
            self.last.update(state="failed", error=str(exc))
            self.log(f"[Wi-Fi] 연결 실패: {exc}")
        finally:
            if locked:
                NET_LOCK.release()
            self.lock.release()
            if on_done:
                on_done()


def _say(text):
    """Print, and keep going if the terminal is gone (joining Wi-Fi can cut an SSH session)."""
    try:
        print(text, flush=True)
    except OSError:
        pass
    try:
        with open("/var/log/eduino-wifi.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def _main(argv):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    w = Wifi(log=_say)
    if len(argv) >= 2 and argv[1] == "--boot":
        w.boot()
        return
    if len(argv) >= 2 and argv[1] == "--off":
        err = w.off()
        _say(err or "Wi-Fi 를 껐어요. 유선 LAN 으로 연결하세요 (PC 와 랜선 직결: 169.254.127.10).")
        return
    if len(argv) >= 2 and argv[1] == "--hotspot":
        # the robot's own Wi-Fi only from now on (NetworkManager's, not the maker's hotspot)
        if os.geteuid() != 0:
            raise SystemExit(MAKER_NEEDS_ROOT)
        w.set_mode("hotspot")
        w.retire_hotspot()
        ok = w.hotspot_on()
        c = hotspot_conf()
        _say(f"로봇 Wi-Fi: 이름 {c['ssid']} · 비밀번호 {c['password']} · 주소 {HOTSPOT_ADDR}" if ok else "로봇 Wi-Fi 를 켜지 못했어요.")
        return
    if len(argv) >= 2 and argv[1] == "--auto":
        if os.geteuid() != 0:
            raise SystemExit(MAKER_NEEDS_ROOT)
        w.set_mode("auto")
        _say("연결 방식: 자동 (교실 Wi-Fi, 없으면 로봇 Wi-Fi). 다음에 켤 때부터예요.")
        return
    if len(argv) >= 2:
        err = w.connect(argv[1], argv[2] if len(argv) > 2 else "")
    else:
        s = w.status()
        print(f"지금: {s.get('mode') or '연결 안 됨'} {s.get('ssid') or ''} ({s.get('device')})")
        for n in w.scan()[:10]:
            print(f"  {'*' if n['current'] else ' '} {n['signal']:3d}%  {n['ssid']}")
        return
    if err:
        raise SystemExit(err)
    while w.lock.locked() or (w.last and w.last["state"] == "switching"):
        time.sleep(0.5)
    _say(f"결과: {w.last}")


if __name__ == "__main__":
    _main(sys.argv)
