"""Classroom Wi-Fi and console updates from a USB stick: edit two lines on a PC, plug the stick in.

The stick carries a folder `eduino/` with `wifi.txt`:

    와이파이=EDUINO-LAB
    비밀번호=12345678
    사용자=3조 김민수

(`사용자` is optional: the name 로봇 찾기 shows next to the robot's address,
kept by robot_label.py; the older `이름=` still means the Wi-Fi name.)

(`와이파이=끔` turns its Wi-Fi off for a classroom that uses only the LAN cable, and an empty
`와이파이=` leaves the Wi-Fi as it is. The robot has no hotspot any more: `와이파이=핫스팟` from an
older stick only says so.) Installed once by
eduino/install.py, the `eduino-usb` service (root) looks at the USB sticks
every few seconds (mounting a stick itself when no desktop did); a stick whose
wifi.txt this robot has not applied yet is applied with wifi.py, the arm (or
the AGV) moves a little when it worked, and a result file with the robot's ID
and address is written back to the stick: `eduino/result-<robot name>.txt`
(an ASCII name: a FAT stick mounted without UTF-8 cannot take Korean ones).

A whole kit on the stick (eduino/robot_console.zip with its signature
robot_console.zip.sig, from tools/make_usb_kit.py) whose VERSION is newer than
~/robot_console/VERSION also updates the console first (kit_update.py): the
signature is checked with the public key already on the robot, the new console
is unpacked next to the old one, started and checked, and the old one is put
back when anything fails. The result file then also shows the version before
and after and how the update went.

The result file also records which wifi.txt it answers (a short checksum), so
one stick can go round every robot of a class, a stick left in is not applied
again at every power-on, and after a failure plugging it in again retries.
A kit is updated from only while it is newer than what the robot runs.

The eduino/ folder is looked for at the top of the stick and up to two folders
down (Windows "압축 풀기" into a folder makes X/eduino_usb/eduino/); when there
are several, the one whose kit is newest wins (else the newest wifi.txt).

Code is taken from a stick only from a kit signed with the project's key; from
any other stick only the Wi-Fi name, password and user name are read, so a
stranger's stick can at most move the robot to another Wi-Fi.

    sudo python3 usb_setup.py --watch          # the service
    sudo python3 usb_setup.py --once /media/x  # apply one stick now (also its update)
"""

import email.utils
import glob
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import kit_update
import lan
import robot_label
import wifi

KIT = "eduino"
CONFIG = "wifi.txt"
KIT_DEPTH = 2             # eduino/ is looked for this many folders below the top of the stick
SCAN_S = 3
BOOT_SETTLE_S = 60        # at power-on the boot service joins the classroom network first; do not race it
AUTOMOUNT_WAIT_S = 8      # a desktop mounts a new stick itself within a few seconds; after that we do
OWN_MOUNTS = "/run/eduino-usb"
NAME_KEYS = ("이름", "와이파이", "wifi", "ssid", "name")
PASS_KEYS = ("비밀번호", "암호", "password", "pass", "psk")
LABEL_KEYS = ("사용자", "사용자이름", "사용자 이름", "로봇이름", "로봇 이름", "user", "label")
HOTSPOT_WORDS = ("핫스팟", "hotspot", "로봇와이파이", "로봇 와이파이", "로봇wi-fi", "로봇 wi-fi")   # 와이파이=핫스팟: the robot's own Wi-Fi
OFF_WORDS = ("끔", "끄기", "off")
# 연결방식= (wifi.py MODES): 자동 = the classroom Wi-Fi, else the robot's own Wi-Fi (기본) · 공유기 = the classroom only ·
# 로봇와이파이 = the robot's own only · 끔 = the LAN cable only
WAY_KEYS = ("연결방식", "연결 방식", "방식", "mode", "way")
WAY_WORDS = {
    "auto": ("자동", "auto", "둘다", "둘 다"),
    "router": ("공유기", "학교", "학교와이파이", "학교 와이파이", "교실", "교실와이파이", "교실 와이파이", "router", "school", "classroom"),
    "hotspot": HOTSPOT_WORDS,
    "off": OFF_WORDS + ("랜선",),
}
# 번호바꾸기=예: a robot that already has a name takes this stick's 사용자= (without it only a robot with no name does:
# one stick going round 21 robots must not give them all the same name)
RELABEL_KEYS = ("번호바꾸기", "번호 바꾸기", "이름바꾸기", "이름 바꾸기", "사용자바꾸기", "사용자 바꾸기", "relabel")
YES_WORDS = ("예", "네", "응", "yes", "y", "true", "1", "on", "바꾸기")
OWN_NAME_KEYS = ("로봇와이파이", "로봇 와이파이", "로봇와이파이이름", "로봇 와이파이 이름", "hotspot_ssid")
OWN_PASS_KEYS = ("로봇와이파이비밀번호", "로봇 와이파이 비밀번호", "hotspot_password")
MORE_WIFI = 4             # wifi.txt may name up to this many networks: 와이파이= … 와이파이4= (each with 비밀번호N=)
CHECK_LABEL = "확인값"
KIT_LABEL = "키트"
UPDATE_TEXT = {
    kit_update.UPDATED: "성공",
    kit_update.CURRENT: "이미 최신",
    kit_update.NO_KIT: "없음 — 이 USB 에 robot_console.zip 이 없어요",
    kit_update.UNSIGNED: "서명 없음 — USB 의 프로그램은 쓰지 않았어요",
    kit_update.BAD_SIGNATURE: "서명 잘못됨 — USB 의 프로그램은 쓰지 않았어요",
    kit_update.NO_OPENSSL: "건너뜀",
    kit_update.FAILED: "실패 → 이전 버전으로 되돌림",
}
RESTART_SELF = [False]    # an update changed this program: the service restarts once the stick is done

say = wifi._say


def read_config(path):
    """(ssid, password) from wifi.txt, whatever Windows Notepad saved it as; ssid None if not there."""
    fields = read_fields(path)
    return fields["ssid"], fields["password"]


def read_fields(path):
    """ssid, password and label (사용자) from wifi.txt."""
    with open(path, "rb") as f:
        raw = f.read(64 * 1024)
    text = ""
    encodings = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp949", "latin-1")
    for enc in encodings:                   # old Notepad: "Unicode" = UTF-16, "ANSI" = cp949
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    ssid = password = label = way = way_text = own_ssid = own_password = None
    relabel = False
    more = {}                               # 2 → {"ssid", "password"}: 와이파이2= / 비밀번호2= …
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        key = key.lower()
        m = re.fullmatch(r"(.+?)\s*([2-9])", key)
        if m and int(m.group(2)) <= MORE_WIFI and (m.group(1) in NAME_KEYS or m.group(1) in PASS_KEYS):
            slot = more.setdefault(int(m.group(2)), {"ssid": None, "password": ""})
            if m.group(1) in NAME_KEYS:
                slot["ssid"] = value or None
            else:
                slot["password"] = value
        elif key in NAME_KEYS:
            ssid = value or None
        elif key in PASS_KEYS:
            password = value
        elif key in LABEL_KEYS:
            label = value
        elif key in WAY_KEYS:
            way = next((m for m, words in WAY_WORDS.items() if value.lower() in words), None) if value else None
            way_text = value or None
        elif key in RELABEL_KEYS:
            relabel = value.lower() in YES_WORDS
        elif key in OWN_NAME_KEYS:
            own_ssid = value or None
        elif key in OWN_PASS_KEYS:
            own_password = value or None
    # The other networks, in their order, only real names (not 핫스팟 / 끔) and not the first one again.
    others = [(n["ssid"], n["password"]) for _, n in sorted(more.items())
              if n["ssid"] and n["ssid"].lower() not in HOTSPOT_WORDS + OFF_WORDS and n["ssid"] != ssid]
    return {"ssid": ssid, "password": password or "", "label": robot_label.clean(label or ""), "more": others,
            "relabel": relabel,
            "way": way, "way_text": way_text if way is None else None, "own": {"ssid": own_ssid, "password": own_password}}


def fingerprint(path):
    with open(path, "rb") as f:
        return hashlib.sha1(f.read(64 * 1024)).hexdigest()[:12]


def robot_name():
    """Host name plus the end of the Wi-Fi address: every RDK X5 is called "ubuntu", so the name alone
    would let one robot's result stand for all of them."""
    tag = ""
    for path in sorted(glob.glob("/sys/class/net/wl*/address")) + sorted(glob.glob("/sys/class/net/e*/address")):
        try:
            with open(path, encoding="ascii") as f:
                mac = f.read().strip().replace(":", "")
        except OSError:
            continue
        if mac and mac.strip("0"):
            tag = mac[-4:]
            break
    if not tag:
        try:
            with open("/etc/machine-id", encoding="ascii") as f:
                tag = f.read().strip()[:4]
        except OSError:
            pass
    host = re.sub(r"[^A-Za-z0-9_.-]", "", socket.gethostname()) or "robot"
    return f"{host}-{tag}" if tag else host


def result_path(folder):
    return os.path.join(folder, f"result-{robot_name()}.txt")


def _result_text(folder):
    path = result_path(folder)
    if os.path.islink(path):
        return ""
    try:
        with open(path, encoding="utf-8-sig") as f:
            return f.read(4096)
    except (OSError, UnicodeDecodeError):
        return ""


def already_applied(folder, check):
    """This robot answered this very wifi.txt before, and it worked."""
    text = _result_text(folder)
    return f"{CHECK_LABEL}: {check}" in text and "결과: 성공" in text


def moved_away(path):
    """(2026-12-03) This wifi.txt was applied before, but the robot is on another setting now (another stick's Wi-Fi
    since then): True, so the same stick plugged in again brings the robot back. Only when it is plain to see —
    the robot's kept setting (wifi.py STATE_FILE) names other networks than this wifi.txt, or it is joined to a
    Wi-Fi this wifi.txt does not name. Anything unknown: False (as before, not applied again)."""
    was = _MOVED.get(path)
    if was and time.time() - was[0] < MOVED_CACHE_S:
        return was[1]                           # (asked every few seconds while a stick stays in: nmcli not each time)
    out = _moved_away(path)
    _MOVED[path] = (time.time(), out)
    return out


MOVED_CACHE_S = 30
_MOVED = {}


def _moved_away(path):
    try:
        fields = read_fields(path)
        word = (fields["ssid"] or "").lower()
        names = [fields["ssid"]] if fields["ssid"] and word not in HOTSPOT_WORDS + OFF_WORDS else []
        names += [s for s, _ in fields["more"]]
        if not names or fields.get("way") in ("hotspot", "off") or word in HOTSPOT_WORDS + OFF_WORDS:
            return False
        state = wifi._read_state()
        if state.get("off"):
            return True
        kept = wifi._ssids(state)
        if kept and not set(kept) & set(names):
            return True
        now = wifi.Wifi(False, say).status()
        return now.get("mode") == "wifi" and bool(now.get("ssid")) and now["ssid"] not in names
    except Exception:
        return False


def tried_before(folder, kit):
    """This robot looked at this very kit before and could not update from it (refused or failed)."""
    return bool(kit) and f"({KIT_LABEL} {kit})" in _result_text(folder)


# ------------------------------------------------------------------ sticks
def _mounts():
    """{device: mount point} of everything mounted now."""
    out = {}
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                dev, point = line.split()[:2]
                out.setdefault(dev, point.replace("\\040", " "))
    except OSError:
        pass
    return out


def usb_partitions():
    """/dev/sdXN of USB disks (the disk itself when it has no partitions), never the system disk."""
    mounted = _mounts()
    out = []
    for disk in sorted(os.listdir("/sys/block")) if os.path.isdir("/sys/block") else []:
        if not disk.startswith("sd") or "/usb" not in os.path.realpath(f"/sys/block/{disk}"):
            continue
        parts = sorted(p for p in os.listdir(f"/sys/block/{disk}") if p.startswith(disk))
        devs = [f"/dev/{p}" for p in parts] or [f"/dev/{disk}"]
        if any(mounted.get(d) in ("/", "/boot", "/boot/firmware") for d in devs):
            continue                            # a robot started from a USB disk
        out += devs
    return out


def own_mount(dev):
    """Mount a stick no desktop mounted (a robot with nobody logged in): only to read and write two files."""
    point = os.path.join(OWN_MOUNTS, os.path.basename(dev))
    os.makedirs(point, exist_ok=True)
    p = subprocess.run(["mount", "-o", "rw,nosuid,nodev,noexec", dev, point], capture_output=True, text=True)
    if p.returncode != 0:
        os.rmdir(point)
        return None
    return point


def own_unmount(point):
    subprocess.run(["umount", point], capture_output=True)
    try:
        os.rmdir(point)
    except OSError:
        pass


def _on_stick(mount, path):
    """Is path on the stick itself: no link on the way down, nothing leading off it?"""
    root = os.path.realpath(mount)
    if os.path.commonpath([root, os.path.realpath(path)]) != root:
        return False
    rel = os.path.relpath(path, mount)
    here = mount
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        here = os.path.join(here, part)
        if os.path.islink(here):
            return False
    return True


def kit_folders(mount):
    """Every eduino/ folder with a wifi.txt or a kit: at the top and up to KIT_DEPTH folders down."""
    found = []
    for depth in range(KIT_DEPTH + 1):
        pattern = os.path.join(glob.escape(mount), *(["*"] * depth), KIT)
        for folder in sorted(glob.glob(pattern)):
            if not os.path.isdir(folder) or not _on_stick(mount, folder):
                continue
            if any(os.path.isfile(os.path.join(folder, n)) for n in (CONFIG, kit_update.ZIP)):
                found.append(folder)
    return found


def _kit_age(mount, folder):
    """Sort key of one eduino/ folder: its kit's VERSION first, then when its wifi.txt was saved."""
    try:
        version = kit_update.zip_version(kit_file(mount, kit_update.ZIP, folder))
    except OSError:
        version = ""
    try:
        saved = os.lstat(kit_file(mount, CONFIG, folder)).st_mtime
    except OSError:
        saved = 0
    return version[:15], saved


def kit_folder(mount):
    """The stick's eduino/ folder. Windows "압축 풀기" makes eduino_usb/eduino/, and into another folder
    X/eduino_usb/eduino/; an old copy may be left at the top. Of several, the newest kit wins
    (VERSION in its robot_console.zip), else the newest wifi.txt."""
    found = kit_folders(mount)
    if not found:
        return os.path.join(mount, KIT)
    if len(found) == 1:
        return found[0]
    return max(found, key=lambda folder: _kit_age(mount, folder))


def kit_file(mount, name, folder=None):
    """A file in the stick's eduino/ folder, refusing links that lead off the stick."""
    path = os.path.join(folder or kit_folder(mount), name)
    if os.path.islink(path) or not _on_stick(mount, path):
        raise OSError(f"{path}: 링크는 쓰지 않아요")
    return path


PC_PROGRAM = "Physical AI Tool.html"
_ROBOTS = re.compile(r"var ROBOTS = /\*ROBOTS\*/(\[.*?\]);")


def add_to_pc_program(mount, ips, folder=None):
    """List this robot in the stick's PC program, so a PC that copies it opens this robot at once.

    The program keeps its robots in one line, `var ROBOTS = /*ROBOTS*/[...];`; only that line changes.
    """
    if not ips:
        return
    try:
        path = kit_file(mount, PC_PROGRAM, folder)
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return                                   # an older kit without the program
    m = _ROBOTS.search(text)
    if not m:
        return
    try:
        robots = [r for r in json.loads(m.group(1)) if isinstance(r, dict)]
    except ValueError:
        robots = []
    name = robot_name()
    me = {"id": ips[0].rsplit(".", 1)[1], "address": f"{ips[0]}:8080", "ips": ips, "name": name}
    robots = [r for r in robots if r.get("name") != name and r.get("address") != me["address"]] + [me]
    line = json.dumps(robots[-40:], ensure_ascii=False).replace("<", "\\u003c")
    tmp = path + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text[:m.start(1)] + line + text[m.end(1):])
        os.replace(tmp, path)
    except OSError as exc:
        say(f"[USB] PC 프로그램에 로봇을 적지 못했어요: {exc}")
        try:
            os.remove(tmp)
        except OSError:
            pass


# ------------------------------------------------------------------ one stick
def nod():
    """Tell the person at the robot it worked: the console server moves the robot a little (the base
    5° and back; nobody pressed anything, so not the big straightening of 로봇 찾기)."""
    try:
        req = urllib.request.Request("http://127.0.0.1:8080/api/identify", data=b'{"move": "nod"}', method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()
    except OSError:
        pass


def addresses():
    """The robot's network addresses, Wi-Fi first; not the fixed one for a cable straight to a PC (lan.py)."""
    # (not the robot's own Wi-Fi either: every robot is 10.42.0.1 there — the result file names it on its own line)
    return [ip for k, ip in lan.addresses() if k != "직결" and ip != wifi.HOTSPOT_ADDR]


def renew_wifi_address(say):
    """Joined but no IPv4 yet: NetworkManager asked again for the address (wifi.Wifi.renew_address)."""
    try:
        return wifi.Wifi(False, say).renew_address()
    except Exception as exc:  # never lets a stick fail on this extra step
        say(f"[USB] 주소를 다시 받지 못했어요: {exc}")
        return False


def _wait(w):
    while w.lock.locked():
        time.sleep(0.5)
    return w.last or {}


def update_from_stick(mount, folder, retry=True):
    """The console update from this eduino/ folder's kit (kit_update.py); its outcome."""
    before = kit_update.installed_version()
    try:
        zip_path = kit_file(mount, kit_update.ZIP, folder)
        sig_path = kit_file(mount, kit_update.SIG, folder)
    except OSError as exc:
        return kit_update.outcome(kit_update.UNSIGNED, before, reason=str(exc))
    kit = kit_update.zip_version(zip_path) if os.path.isfile(zip_path) else ""
    if not retry and kit_update.newer(kit, before) and tried_before(folder, kit):
        return kit_update.outcome(kit_update.FAILED, before, kit=kit,
                                  reason="전에 안 된 키트라 켤 때는 다시 하지 않아요. USB 를 뺐다 꽂으면 다시 해요")
    result = kit_update.update(zip_path, sig_path, say)
    if result["status"] == kit_update.UPDATED and result["self_changed"]:
        RESTART_SELF[0] = True
    return result


def update_lines(result):
    """The result file's lines about the console version and the update."""
    if result is None:
        v = kit_update.installed_version()
        return [f"버전: {v or '표시 없음'}"]
    before, after = result["before"] or "표시 없음", result["after"] or "표시 없음"
    text = UPDATE_TEXT.get(result["status"], result["status"])
    if result["reason"]:
        text += f" — {result['reason']}"
    if result["kit"]:
        text += f" ({KIT_LABEL} {result['kit']})"
    return [f"버전: {before} → {after}" if before != after else f"버전: {after}", f"업데이트: {text}"]


def apply_wifi(path):
    """Apply one wifi.txt: (ok, message, label)."""
    fields = read_fields(path)
    ssid, password, label = fields["ssid"], fields["password"], fields["label"]
    had = robot_label.read_label()
    if label and had and label != had and not fields.get("relabel"):
        # (2026-12-03) This robot has a name already: a stick that goes round the classroom does not rename it.
        say(f"[USB] 이 로봇은 이미 이름이 있어요 ('{had}'). USB 의 사용자={label} 는 쓰지 않았어요. "
            "바꾸려면 wifi.txt 에 번호바꾸기=예 를 적어 주세요.")
        label = ""
    if label:                                   # the name first: it shows even if the Wi-Fi fails
        try:
            label = robot_label.write_label(label)
            say(f"[USB] 사용자 이름: {label}")
        except OSError as exc:
            say(f"[USB] 사용자 이름을 저장하지 못했어요: {exc}")
    label = label or robot_label.read_label()
    w = wifi.Wifi(False, say)
    word = (ssid or "").lower()
    # The 연결 방식: 와이파이=끔 / 핫스팟 says it (older forms and tools write only that; the kit's 연결방식=자동 line
    # is the template's, left as it was), else as written in 연결방식=, else 자동 (both ways).
    word_way = "hotspot" if word in HOTSPOT_WORDS else "off" if word in OFF_WORDS else None
    way = word_way if word_way and fields["way"] in (None, "auto") else fields["way"] or word_way or "auto"
    own = fields["own"]
    if fields.get("way_text"):                  # a word the robot does not know: nothing is changed
        return False, (f"연결방식={fields['way_text']} 은 모르는 말이에요. 자동 · 공유기 · 로봇와이파이 · 끔 중 하나를 적어 "
                       "다시 꽂아 주세요."), label
    problem = own_wifi_problem(own)
    if problem:
        return False, problem + " wifi.txt 를 고쳐 다시 꽂아 주세요.", label
    if way == "off":
        err = w.off()
        ok = err is None
        msg = "Wi-Fi 를 껐어요 (유선 LAN 으로만 연결). 다시 켜려면 연결방식=자동 으로 적어 꽂으세요." if ok else err
        return ok, msg, label
    if way != "router":
        w.set_mode(way, own)                    # (공유기: kept only once a classroom network is joined — below)
    if way == "hotspot":
        w.retire_hotspot()
        ok = w.hotspot_on()
        c = wifi.hotspot_conf()
        msg = (f"로봇 Wi-Fi 를 켰어요: 이름 {c['ssid']} · 비밀번호 {c['password']} · 주소 {wifi.HOTSPOT_ADDR}. PC 를 이 Wi-Fi 에 연결해요."
               if ok else "로봇 Wi-Fi 를 켜지 못했어요. 로봇을 껐다 켠 뒤 다시 꽂아 주세요.")
        return ok, msg, label
    nets = [(ssid, password)] if ssid and word not in HOTSPOT_WORDS + OFF_WORDS else []
    nets += fields["more"]
    if way == "router" and not nets:
        return False, "연결방식=공유기 에는 '와이파이=' 에 교실 Wi-Fi 이름이 있어야 해요. 적어서 다시 꽂아 주세요.", label
    if nets:
        ok, msg = join_any(w, nets)
    else:
        ok, msg = None, "wifi.txt 의 '와이파이=' 가 비어 있어 교실 Wi-Fi 는 그대로예요."
    if way == "router":
        if ok:
            w.set_mode("router", own)           # joined: from now on the classroom networks only
        else:
            msg += " 연결 방식은 그대로예요 (로봇 Wi-Fi 가 켜져 있었다면 그대로 켜져 있어요)."
        return ok, msg, label
    if way == "auto" and w.own_hotspot_active():
        w.hotspot_on()                          # a new robot Wi-Fi name or password from this stick takes at once
    if way == "auto" and not ok:
        # 자동: no classroom network here (or none given) — the robot's own Wi-Fi now, the classroom one when it comes.
        try:
            connected = (w.status().get("state") or "").startswith("connected")
        except RuntimeError:
            connected = False
        # (a failed join put the robot back on its network: it stays there — the PCs on it keep the robot)
        if not connected:
            if w.own_hotspot_active() or w.hotspot_on():
                c = wifi.hotspot_conf()
                msg += f" 대신 로봇 Wi-Fi 를 켰어요: 이름 {c['ssid']} · 비밀번호 {c['password']} · 주소 {wifi.HOTSPOT_ADDR}."
                ok = True if ok is None else ok
    return ok, msg, label


def own_wifi_problem(own):
    """What is wrong with the robot's own Wi-Fi name / password in wifi.txt ('' = fine): WPA2 takes 8~63 plain
    letters (ASCII) as its password, a Wi-Fi name is 32 bytes at most."""
    pw, name = own.get("password") or "", own.get("ssid") or ""
    if pw and not (8 <= len(pw) <= 63 and all(32 <= ord(c) < 127 for c in pw)):
        return "로봇와이파이비밀번호 는 영문 · 숫자 · 기호 8~63자예요."
    if name and len(name.encode("utf-8")) > 32:
        return "로봇와이파이 이름이 너무 길어요 (한글 10자 · 영문 32자까지)."
    if name and any(ord(c) < 32 for c in name):
        return "로봇와이파이 이름에 쓸 수 없는 글자가 있어요."
    return ""


WAY_TEXT = {"auto": "자동 (교실 Wi-Fi, 없으면 로봇 Wi-Fi)", "router": "공유기 · 학교 Wi-Fi 만", "hotspot": "로봇 Wi-Fi 만", "off": "랜선만 (Wi-Fi 끔)"}


def own_wifi_line():
    """The result file's line for the robot's own Wi-Fi (its name and password: the PC joins it)."""
    way = wifi.wifi_mode()
    if way == "off":
        return f"연결 방식: {WAY_TEXT[way]}"
    c = wifi.hotspot_conf()
    own = f"로봇 Wi-Fi: 이름 {c['ssid']} · 비밀번호 {c['password']} · 주소 {wifi.HOTSPOT_ADDR}"
    return f"연결 방식: {WAY_TEXT[way]}" + ("" if way == "router" else f"\r\n{own}")


def join_any(w, nets):
    """The first of these networks that is here (wifi.txt order); the robot remembers all of them, so
    after power-on it joins whichever one is there (a teacher who uses two routers sets both once)."""
    names = [s for s, _ in nets]
    try:
        now = w.status()
    except RuntimeError:
        now = {}
    joined, why = None, []
    if now.get("mode") == "wifi" and now.get("ssid") in names:
        joined = now["ssid"]
        ok, msg = True, f"이미 '{joined}' 에 연결돼 있어요."
        # joined by hand, maybe: keep it for power-on, with this stick's password
        w.adopt(now.get("connection") or joined, dict(nets).get(joined, ""))
    else:
        ok, msg = False, ""
        for ssid, password in nets:
            say(f"[USB] '{ssid}' 에 연결해요.")
            err = w.connect(ssid, password)
            last = {} if err else _wait(w)
            if err is None and last.get("state") == "ok":
                joined, ok, msg = ssid, True, f"'{ssid}' 에 연결했어요."
                break
            why.append(f"'{ssid}': {err or last.get('error') or '연결하지 못했어요.'}")
        if not joined:
            msg = " · ".join(why) if len(why) > 1 else (why[0].split(": ", 1)[1] if why else "연결하지 못했어요.")
    if joined and len(nets) > 1:
        for ssid, password in nets:
            if ssid != joined:
                w.remember(ssid, password)
        msg += f" 다른 Wi-Fi {len(nets) - 1}개도 기억해 두어, 켤 때 있는 쪽에 붙어요."
    if joined:
        w.classroom_mode(joined, names)     # power-on asks for these (eduino-wifi.service)
    return ok, msg


def apply(mount, update=True, wifi_again=True, retry=True):
    """Apply one stick: the console update from a signed kit first (update=True), then eduino/wifi.txt
    (wifi_again=False: not again when this robot already applied this very wifi.txt; retry=False:
    not again a kit this robot could not update from before). Returns the Wi-Fi part's (ok, message)
    and writes the result next to it."""
    folder = kit_folder(mount)
    upd = update_from_stick(mount, folder, retry) if update else None
    try:
        path = kit_file(mount, CONFIG, folder)
        check = fingerprint(path)
    except OSError:
        path = check = None
    joined = False                              # the Wi-Fi was (re)applied just now
    if check is None:
        ok, msg, label = None, "이 USB 에 wifi.txt 가 없어 Wi-Fi 는 그대로예요.", robot_label.read_label()
    elif not wifi_again and already_applied(folder, check) and not moved_away(path):
        ok, msg, label = True, "이 wifi.txt 는 전에 적용했어요 (Wi-Fi 그대로).", robot_label.read_label()
    else:
        ok, msg, label = apply_wifi(path)
        joined = True
    lan.ensure(say)
    ips = []
    if ok and joined:
        for _ in range(10):                     # the new address comes a moment after the join
            ips = addresses()
            if ips:
                break
            time.sleep(1)
        if not ips:
            # (2026-12) Joined but no address: ask once more, then say so instead of 성공.
            say("[USB] Wi-Fi 에 붙었지만 주소를 아직 못 받아 다시 받아 와요.")
            if renew_wifi_address(say):
                for _ in range(20):
                    ips = addresses()
                    if ips:
                        break
                    time.sleep(1)
        if not ips:
            ok = False
            msg = (msg + " 하지만 공유기에서 주소를 받지 못했어요: 공유기의 DHCP(주소 자동 배정)가 켜져 있는지, "
                   "접속 기기 수 제한 · MAC 차단이 없는지 확인하고 USB 를 다시 꽂아 주세요.")
    else:
        ips = addresses()
    updated = bool(upd) and upd["status"] == kit_update.UPDATED
    if (ok and joined) or updated:
        nod()                                   # once, whatever was done
    rid = ips[0].rsplit(".", 1)[1] if ips else "-"
    wifi_word = "성공" if ok else "실패" if ok is False else "그대로"
    lines = [
        time.strftime("%Y-%m-%d %H:%M"),
        f"로봇: {robot_name()}" + (f"   사용자: {label}" if label else ""),
        f"결과: {wifi_word} — {msg}",
        *update_lines(upd),
        f"로봇 ID: {rid}   주소: {lan.describe()}",
        own_wifi_line(),
        f"PC 브라우저: http://{ips[0]}:8080/console" if ips else "",
        "PC 프로그램: 이 USB 의 eduino/Physical AI Tool.html 을 PC 바탕화면에 복사 → 더블클릭 → 이 로봇 [열기]" if ok else "",
        "실패하면 로봇은 원래 연결로 돌아가요. wifi.txt 를 고쳐 저장하고 다시 꽂으면 다시 해요." if ok is False else "",
        f"{CHECK_LABEL}: {check}" if check else "",
    ]
    try:
        out = kit_file(mount, os.path.basename(result_path("")), folder)
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            f.write("\r\n".join(line for line in lines if line) + "\r\n")
        os.sync()
    except OSError as exc:
        say(f"[USB] 결과 파일을 쓰지 못했어요: {exc}")
    if ok:
        add_to_pc_program(mount, ips, folder)
        try:
            os.sync()
        except OSError:
            pass
    summary = f"{wifi_word} — {msg}"
    if upd:
        summary += f" / 업데이트: {UPDATE_TEXT.get(upd['status'], upd['status'])}"
    say(f"[USB] {mount}: {summary} (로봇 ID {rid})")
    return bool(ok), msg


def pending(mount, retry=True):
    """What this robot still has to do with the stick (a short key, so each plug-in is handled once), else None:
    a wifi.txt it has not applied yet, or a kit newer than the console it runs."""
    try:
        folder = kit_folder(mount)
    except OSError:
        return None
    try:
        check = fingerprint(kit_file(mount, CONFIG, folder))
    except OSError:
        check = None
    try:
        kit = kit_update.zip_version(kit_file(mount, kit_update.ZIP, folder))
    except OSError:
        kit = ""
    wifi_todo = bool(check) and not already_applied(folder, check)
    if check and not wifi_todo:
        try:
            wifi_todo = moved_away(kit_file(mount, CONFIG, folder))
        except OSError:
            pass
    update_todo = kit_update.newer(kit, kit_update.installed_version()) and (retry or not tried_before(folder, kit))
    if not (wifi_todo or update_todo):
        return None
    return f"{check or '-'}/{kit or '-'}"


# ------------------------------------------------------------------ the service
def handle_wifi_request():
    """(2026-12-03) The console server (not root) cannot switch the Wi-Fi on the RDK X5: its 와이파이 설정 화면
    (http://10.42.0.1:8080/setup) leaves the chosen network in a small file (wifi.leave_request) and this service,
    which is root, joins it — exactly as a wifi.txt would (a failure puts the robot's own Wi-Fi back)."""
    req = wifi.take_request()
    if not req:
        return
    say(f"[설정 화면] '{req['ssid']}' 에 연결해 달라는 요청을 받았어요.")
    w = wifi.Wifi(False, say)
    err = w.connect(req["ssid"], req["password"])
    if err:
        say(f"[설정 화면] 연결하지 못했어요: {err}")
        return
    last = _wait(w)
    if last.get("state") == "ok":
        say(f"[설정 화면] '{req['ssid']}' 에 연결했어요.")
        lan.ensure(say)
        nod()
    else:
        say(f"[설정 화면] 연결하지 못했어요: {last.get('error') or '알 수 없는 이유'}")


CLOCK_HOST = "physical-ai-robotarm-basic.vercel.app"   # the platform the robot reports to (registry.py)
CLOCK_TRIES = 30
CLOCK_EVERY_S = 60
CLOCK_FLOOR = 1764547200                               # 2025-12-01: an answer older than this is not believed


def fix_clock():
    """(2026-12-03) A robot whose clock is far in the past (no clock battery, the school blocks NTP) cannot check
    the platform's certificate, so it never shows in the platform's list. Once it reaches the internet: when the
    system says the clock was not set from the network and the platform's own answer (plain HTTP, its Date line)
    is more than an hour ahead of the robot, the clock is moved forward to it. Never backwards, never when NTP
    works. True when there is nothing more to do in this run."""
    try:
        synced = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        synced = ""
    if synced == "yes":
        return True
    conn = http.client.HTTPConnection(CLOCK_HOST, 80, timeout=5)
    try:
        conn.request("HEAD", "/")
        date = conn.getresponse().getheader("Date")
    finally:
        conn.close()
    if not date:
        return False
    there = email.utils.parsedate_to_datetime(date).timestamp()
    if there < CLOCK_FLOOR:
        return False
    if there - time.time() < 3600:
        return True                             # right, or ahead: left alone
    p = subprocess.run(["date", "-u", "-s", f"@{int(there)}"], capture_output=True, text=True, timeout=10)
    if p.returncode != 0:
        say(f"[시계] 로봇 시계를 맞추지 못했어요: {(p.stderr or p.stdout).strip()[-120:]}")
        return True
    say(f"[시계] 로봇 시계가 많이 늦어 인터넷 시각으로 맞췄어요: {time.strftime('%Y-%m-%d %H:%M')}")
    return True


def watch():
    """Handle each stick once per plug-in (again if wifi.txt changes while it is in, or it failed and is re-plugged).

    A stick already in at power-on is handled too; only a kit this robot could not update from
    before waits for the stick to be plugged in again (no stop-and-start of the server at every boot)."""
    lan.ensure(say)                     # at once: a cable straight to a PC works from power-on
    w = wifi.Wifi(False, say)
    w.retire_hotspot()                  # robots set up by an older kit: their hotspot off for good
    w.even_out()                        # and every classroom Wi-Fi the same priority
    time.sleep(BOOT_SETTLE_S)
    done = {}        # device -> what was handled while this stick is in
    own_done = set() # devices we mounted ourselves once during this plug-in
    first_seen = {}  # device -> when it appeared unmounted
    at_start = set(usb_partitions())   # in since power-on
    clock_left, clock_at = CLOCK_TRIES, 0.0
    while True:
        try:
            handle_wifi_request()               # from the 와이파이 설정 화면 (the server is not root)
        except Exception as exc:                # never stops the stick watch
            say(f"[설정 화면] 요청을 처리하지 못했어요: {exc}")
        if clock_left > 0 and time.time() - clock_at >= CLOCK_EVERY_S:
            clock_at = time.time()
            try:
                clock_left = 0 if fix_clock() else clock_left - 1
            except Exception:                   # no internet yet: asked again later
                clock_left -= 1
            if clock_left == 0:
                clock_at = 0.0
        present = usb_partitions()
        mounted = _mounts()
        for dev in present:
            point = mounted.get(dev)
            own = False
            if not point:
                if dev in own_done:
                    continue                    # looked at once already: once per plug-in
                first_seen.setdefault(dev, time.time())
                if time.time() - first_seen[dev] < AUTOMOUNT_WAIT_S:
                    continue
                own_done.add(dev)
                point = own_mount(dev)
                if not point:
                    continue                    # not a file system we can read
                own = True
            try:
                retry = dev not in at_start
                check = pending(point, retry)
                if check and done.get(dev) != check:
                    done[dev] = check
                    apply(point, wifi_again=False, retry=retry)
            except Exception as exc:            # a bad stick must not stop the service
                say(f"[USB] {dev}: {exc}")
            finally:
                if own:
                    own_unmount(point)
            if RESTART_SELF[0]:
                RESTART_SELF[0] = False
                say("[USB] 업데이트로 이 프로그램도 바뀌어 eduino-usb 를 다시 시작해요.")
                if kit_update.restart_self() == 0:
                    return                      # systemd starts the new one
        for dev in set(done) | own_done | set(first_seen) | at_start:
            if dev not in present:              # pulled out: the next plug-in is looked at again
                done.pop(dev, None)
                own_done.discard(dev)
                first_seen.pop(dev, None)
                at_start.discard(dev)
        lan.ensure(say)                         # the LAN port's address for a cable straight to a PC
        time.sleep(SCAN_S)


if __name__ == "__main__":
    # Joining Wi-Fi can cut the SSH session this was started from: keep going without it.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if os.geteuid() != 0:
        raise SystemExit("관리자 권한이 필요해요: sudo python3 usb_setup.py ...")
    if len(sys.argv) >= 3 and sys.argv[1] == "--once":
        ok, _ = apply(sys.argv[2])
        if RESTART_SELF[0]:
            kit_update.restart_self()
        sys.exit(0 if ok else 1)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--watch":
        watch()
    else:
        raise SystemExit(__doc__)
