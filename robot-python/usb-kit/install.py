#!/usr/bin/env python3
"""에듀이노 USB 키트 설치 — 로봇마다 한 번, 로봇 터미널에서:

    sudo python3 /media/*/eduino/install.py        (RDK X5: the stick is /media/<label>)
    sudo python3 "$(find /media /mnt -maxdepth 6 -path '*eduino/install.py' 2>/dev/null | head -1)"   (anywhere)

Everything a robot needs for class, from the stick it runs from:
  1. unpacks robot_console.zip into the robot user's ~/robot_console
  2. FIRST turns the robot's own hotspot off for good (it held the Wi-Fi chip, so the
     classroom Wi-Fi could not get it; wifi.py retire_hotspot), then applies this
     stick's wifi.txt right away and writes the result (robot ID, address,
     console version) next to it: eduino/result-<robot name>.txt
  3. makes the console server start at power-on (autostart.py; arm or myAGV, found out here)
  4. installs the `eduino-usb` service: from now on a stick with a new eduino/wifi.txt
     is applied as soon as it is plugged in, and a newer signed kit updates
     ~/robot_console by itself (usb_setup.py, kit_update.py)

The zip's robot_console/VERSION stays in ~/robot_console/VERSION: the version the
robot runs, which the eduino-usb service compares with the kit on a stick.

Options:  arm | agv   choose the robot instead of detecting it
          --no-wifi   leave the Wi-Fi as it is

Turning the hotspot off cuts an SSH session over it; the setup goes on without
it and the result file on the stick tells how it went.
"""

import glob
import os
import pwd
import shutil
import signal
import subprocess
import sys
import zipfile
import zlib

KIT = os.path.dirname(os.path.abspath(__file__))
MOUNT = os.path.dirname(KIT)
ZIP = os.path.join(KIT, "robot_console.zip")
USB_UNIT = "/etc/systemd/system/eduino-usb.service"
# What a person may have put in ~/robot_console: kept over a reinstall (the kit update keeps them too, kit_update.carry_over).
KEEP_FILES = ("registry.txt", "web_origins.txt")
# SSH: password logins only over the LAN cable and on the robot itself (ssh_cable_only).
SSH_DROPIN = "/etc/ssh/sshd_config.d/60-eduino-cable-only.conf"
SSH_CABLE = ("192.168.127.0/24", "169.254.0.0/16", "127.0.0.0/8", "::1")
# The Windows 설치 도구 copies the kit here (desktop-go/setup.go setupDir): its wifi.txt is removed at the end.
TOOL_DIR = "/tmp/eduino-setup"
MAKER_DIR = "/usr/local/bin/hotspot-function"     # Elephant Robotics' hotspot scripts: the myCobot 280 RDK X5 image


def write_whole(path, text, mode=0o644):
    """A file written whole or not at all (the power is often pulled right after an install: half a service
    unit would leave the robot without its server): a temporary file beside it, flushed, then renamed over it."""
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def swap_in(new, dest, prev):
    """The new console folder in place of the old one with no moment without a ~/robot_console: the two change
    places in one step where the system can (renameat2 RENAME_EXCHANGE), else two renames; the old one is kept as
    `prev` (as a kit update does)."""
    if not os.path.isdir(dest):
        os.rename(new, dest)
        return
    if os.path.isdir(prev) and not os.path.islink(prev):
        shutil.rmtree(prev)
    exchanged = False
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        at_fdcwd, exchange = -100, 2
        exchanged = libc.renameat2(at_fdcwd, os.fsencode(new), at_fdcwd, os.fsencode(dest), exchange) == 0
    except Exception:
        pass
    if exchanged:                                 # the old console is at `new` now: kept as prev when that works
        try:
            os.rename(new, prev)
        except OSError:
            pass
        return
    os.rename(dest, prev)
    try:
        os.rename(new, dest)
    except OSError:
        os.rename(prev, dest)                     # back as it was
        raise


def robot_addresses(dest):
    """This robot's network addresses (the unpacked console's helper), or [] when there are none yet."""
    try:
        sys.path.insert(0, dest)
        import usb_setup
        return usb_setup.addresses()
    except Exception:
        return []


def say(text=""):
    try:
        print(text, flush=True)
    except OSError:
        pass                                      # the terminal went away with the Wi-Fi


def step(n, text):
    say(f"\n[{n}/4] {text}")


def robot_user():
    """The robot's everyday user (the one who ran sudo; else the first ordinary account)."""
    name = os.environ.get("SUDO_USER")
    if name and name != "root":
        return pwd.getpwnam(name)
    people = sorted((p for p in pwd.getpwall() if 1000 <= p.pw_uid < 60000 and p.pw_dir.startswith("/home/")),
                    key=lambda p: p.pw_uid)
    if not people:
        raise SystemExit("로봇 사용자 계정을 찾지 못했어요. 'sudo python3 install.py' 로 실행해 주세요.")
    return people[0]


def board():
    try:
        with open("/proc/device-tree/model", encoding="utf-8", errors="replace") as f:
            return f.read().strip("\0 \n")
    except OSError:
        return ""


def detect_kind():
    """'arm' or 'agv' (None: ask)."""
    model = board().lower()
    if os.path.isdir(MAKER_DIR) or "rdk" in model:
        return "arm"                              # myCobot 280 RDK X5
    if "raspberry pi" in model or os.path.exists("/etc/nv_tegra_release"):
        return None                               # myAGV 2023 (Pi / Jetson Nano), or a myCobot 280 Pi / Jetson Nano
    return None


def ask_kind():
    if not sys.stdin.isatty():
        say("  로봇 종류를 알아내지 못해 myAGV 로 설치해요. 로봇팔이면: sudo python3 install.py arm")
        return "agv"
    say(f"  보드: {board() or '알 수 없음'}")
    while True:
        try:
            a = input("  이 로봇은? 1) 이동 로봇 myAGV   2) 로봇팔 myCobot  [1]: ").strip()
        except EOFError:
            a = ""
        if a in ("", "1"):
            return "agv"
        if a == "2":
            return "arm"


def unpack(user):
    dest = os.path.join(user.pw_dir, "robot_console")
    if not os.path.exists(ZIP):
        if not os.path.exists(os.path.join(dest, "usb_setup.py")):
            raise SystemExit(f"{ZIP} 가 없고, 로봇에도 ~/robot_console 이 없어요. 키트를 다시 받아 USB 에 복사해 주세요.")
        say(f"  robot_console.zip 이 없어 로봇에 있던 {dest} 를 그대로 써요.")
        return dest
    broken = ("USB 의 robot_console.zip 이 깨졌어요 (복사가 덜 됐거나, 다 쓰기 전에 USB 를 뺐거나, USB 메모리 불량). "
              "로봇은 그대로예요. PC 에서 USB 를 다시 만들고 [꺼내기] 를 누른 뒤 빼서 꽂아 주세요.")
    try:
        with zipfile.ZipFile(ZIP) as z:
            bad = [n for n in z.namelist() if not n.startswith("robot_console/") or ".." in n.split("/")]
            if bad or "robot_console/usb_setup.py" not in z.namelist():
                raise SystemExit("robot_console.zip 이 이 키트의 것이 아니에요. 키트를 다시 받아 주세요.")
            # every file read through and checked (CRC) before anything on the robot is touched
            if z.testzip() is not None:
                raise SystemExit(broken)
            # unpacked beside the old one, swapped in only when complete: a failure leaves the robot as it was
            stage = os.path.join(user.pw_dir, ".robot_console.new")
            if os.path.isdir(stage):
                shutil.rmtree(stage)
            os.makedirs(stage)
            z.extractall(stage)
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
        shutil.rmtree(os.path.join(user.pw_dir, ".robot_console.new"), ignore_errors=True)
        raise SystemExit(f"{broken}\n  ({exc})")
    new = os.path.join(stage, "robot_console")
    for name in KEEP_FILES:                       # a person's own settings in the old folder come along
        old = os.path.join(dest, name)
        try:
            if os.path.isfile(old) and not os.path.islink(old) and not os.path.lexists(os.path.join(new, name)):
                shutil.copy2(old, os.path.join(new, name))
                say(f"  {name} 은 전에 쓰던 것을 그대로 가져왔어요.")
        except OSError as exc:
            say(f"  {name} 을 가져오지 못했어요: {exc}")
    for root, dirs, files in os.walk(new):
        for name in dirs + files:
            os.lchown(os.path.join(root, name), user.pw_uid, user.pw_gid)
    os.chown(new, user.pw_uid, user.pw_gid)
    os.sync()                                     # the new files are on the disk before they take the old ones' place
    # the running server holds the old files; it is restarted by autostart.py
    subprocess.run(["systemctl", "stop", "robot-console.service"], capture_output=True)
    # (2026-12-03) swapped, not deleted-then-moved: a power cut in between left no ~/robot_console at all, and
    # every service of the robot points into it. The old one stays beside it as robot_console.prev.
    swap_in(new, dest, dest + ".prev")
    shutil.rmtree(stage, ignore_errors=True)
    os.sync()
    say(f"  {dest} 에 풀었어요 (버전 {installed_version(dest)}).")
    return dest


def installed_version(dest):
    try:
        with open(os.path.join(dest, "VERSION"), encoding="utf-8", errors="replace") as f:
            return f.read(200).strip() or "표시 없음"
    except OSError:
        return "표시 없음"


def check_pymycobot(kind=None):
    p = subprocess.run([sys.executable, "-c", "import pymycobot; print(pymycobot.__version__)"], capture_output=True, text=True)
    if p.returncode == 0:
        say(f"  pymycobot {p.stdout.strip()}")
        if kind == "arm":
            # the console server drives the arm with this very class (server.py): an older pymycobot has none
            c = subprocess.run([sys.executable, "-c", "from pymycobot import MyCobot280RDKX5"], capture_output=True, text=True)
            if c.returncode != 0:
                say("  ⚠ 이 pymycobot 은 오래돼서 이 로봇팔(MyCobot280RDKX5)을 몰라요. 인터넷이 되는 곳에서 "
                    "'pip3 install -U pymycobot' 을 한 번 해 주세요 (그 전에는 로봇이 안 움직여요).")
    else:
        say("  ⚠ pymycobot 이 없어요. 인터넷이 되는 곳에서 'pip3 install pymycobot' 을 한 번 해 주세요 (그 전에는 로봇이 안 움직여요).")


def usb_unit(dest):
    return f"""[Unit]
Description=Eduino: a USB stick's signed kit updates the console, its eduino/wifi.txt sets the Wi-Fi (usb_setup.py)
After=NetworkManager.service

[Service]
Type=simple
Environment=PYTHONUNBUFFERED=1
# root must not leave __pycache__ in the robot user's folder (it could not delete it)
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart={sys.executable} {os.path.join(dest, "usb_setup.py")} --watch
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def ssh_cable_only():
    """SSH password logins only over the LAN cable (the 설치 도구's way in) and on the robot itself: on the classroom
    Wi-Fi the factory accounts no longer open the robot to every PC. The passwords themselves are not touched.
    A small file in /etc/ssh/sshd_config.d/, checked before it counts: `sshd -t` must take it and `sshd -T` must
    still allow a password from the cable's address — else the file is removed and SSH is as it was. Sessions that
    are open stay open. Returns a line for the log."""
    if os.path.exists(SSH_DROPIN):
        return "SSH: 이미 랜선에서만 비밀번호로 들어올 수 있게 되어 있어요."
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    if not os.path.exists(sshd) or not os.path.isdir(os.path.dirname(SSH_DROPIN)):
        return "SSH: 이 로봇에는 sshd 설정 폴더가 없어 그대로 뒀어요."
    try:
        with open("/etc/ssh/sshd_config", encoding="utf-8", errors="replace") as f:
            included = any(line.split("#")[0].strip().lower().startswith("include") and "sshd_config.d" in line
                           for line in f)
    except OSError:
        included = False
    if not included:
        return "SSH: sshd_config 가 설정 폴더(sshd_config.d)를 읽지 않아 그대로 뒀어요."

    def effective(addr):
        """What sshd would do for a login from addr: {keyword: value}, None when it cannot say."""
        p = subprocess.run([sshd, "-T", "-C", f"user=root,host=robot,addr={addr}"], capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            return None
        return dict(line.split(None, 1) for line in p.stdout.splitlines() if " " in line)

    def remove():
        try:
            os.remove(SSH_DROPIN)
        except OSError:
            pass

    try:
        before, before_local = effective("192.168.127.2"), effective("127.0.0.1")
        if before is None or before_local is None:
            return "SSH: sshd 가 설정을 알려 주지 않아 그대로 뒀어요."
        match = "Match Address *," + ",".join("!" + a for a in SSH_CABLE)
        head = ("# Eduino (install.py): SSH password logins only over the LAN cable and on the robot itself.\n"
                "# Remove this file and run `systemctl reload ssh` to undo.\n")
        for body in (f"{match}\n    PasswordAuthentication no\n    KbdInteractiveAuthentication no\n",
                     f"{match}\n    PasswordAuthentication no\n"):
            write_whole(SSH_DROPIN, head + body, 0o644)
            if subprocess.run([sshd, "-t"], capture_output=True, timeout=20).returncode != 0:
                remove()
                continue
            cable, local, wifi_side = effective("192.168.127.2"), effective("127.0.0.1"), effective("192.168.0.50")
            # over the cable and on the robot nothing at all may have changed
            same = cable == before and local == before_local
            if not same or wifi_side is None or wifi_side.get("passwordauthentication") != "no":
                remove()
                continue
            for name in ("ssh", "sshd"):
                if subprocess.run(["systemctl", "reload", name], capture_output=True, timeout=30).returncode == 0:
                    break
            return "SSH: 이제 비밀번호 로그인은 랜선(설치 도구)과 로봇 자신에서만 돼요. 교실 Wi-Fi 에서는 막았어요."
        return "SSH: 이 로봇의 sshd 가 그 설정을 받지 않아 그대로 뒀어요."
    except Exception as exc:                      # anything unexpected: SSH exactly as it was
        remove()
        return f"SSH: 설정하지 못해 그대로 뒀어요 ({type(exc).__name__})."


def main(argv):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    args = argv[1:]
    if any(a in ("-h", "--help") for a in args):
        say(__doc__)
        return 0
    if os.geteuid() != 0:
        raise SystemExit("관리자 권한이 필요해요:  sudo python3 " + os.path.abspath(__file__))
    user = robot_user()
    kind = "arm" if "arm" in args else "agv" if "agv" in args else detect_kind()
    say("에듀이노 USB 키트 설치")
    say(f"  로봇 사용자: {user.pw_name}   USB: {MOUNT}")

    step(1, "콘솔 파일 풀기")
    dest = unpack(user)
    check_pymycobot(kind)

    # 2026-12-03: hotspot off and the classroom Wi-Fi first, before anything else can stop the install:
    # a new robot is on the network (and in the platform list) as early as possible.
    step(2, "로봇 핫스팟 끄기 · 교실 Wi-Fi 연결 (먼저)")
    sys.path.insert(0, dest)
    sys.dont_write_bytecode = True                # no root-owned __pycache__ in the user's folder
    import wifi as robot_wifi                     # the copy just unpacked
    say("  제조사 핫스팟을 꺼요 (켜 두면 Wi-Fi 를 놓아주지 않아요). 핫스팟으로 SSH 접속 중이면 여기서 창이 끊겨요 — 정상이에요.")
    if not robot_wifi.Wifi(False, say).retire_hotspot():
        say("  제조사 핫스팟은 이미 꺼져 있어요.")
    ok = True
    if "--no-wifi" in args:
        say("  건너뛰었어요 (--no-wifi).")
    elif not os.path.exists(os.path.join(KIT, "wifi.txt")):
        say("  이 USB 에 eduino/wifi.txt 가 없어요. 나중에 wifi.txt 를 넣어 꽂으면 연결돼요.")
    else:
        import usb_setup                          # the copy just unpacked
        ssid, _ = usb_setup.read_config(os.path.join(KIT, "wifi.txt"))
        # (no Wi-Fi name: the 연결 방식 still applies — 자동 / 로봇와이파이 turn on the robot's own Wi-Fi)
        say(f"  '{ssid}' 에 연결해요." if ssid else "  wifi.txt 의 연결 방식대로 맞춰요 (교실 Wi-Fi 이름 없음 → 로봇 Wi-Fi).")
        # 2026-12-03: a Wi-Fi fault (vendor script hanging, nmcli error) must not stop steps 3 and 4:
        # without them the robot has no server and never reads a USB stick again.
        try:
            ok, _ = usb_setup.apply(MOUNT)
        except KeyboardInterrupt:
            raise
        except BaseException as e:                # includes TimeoutExpired and SystemExit from the Wi-Fi code
            ok = False
            say(f"  Wi-Fi 연결 중 오류가 났어요 ({type(e).__name__}: {e}). 설치는 이어서 해요.")
    step(3, "전원을 켜면 콘솔 서버가 저절로 켜지게")
    if not kind:
        kind = ask_kind()
    say(f"  로봇: {'로봇팔 myCobot (server.py)' if kind == 'arm' else '이동 로봇 myAGV (agv_server.py)'}")
    env = {**os.environ, "SUDO_USER": user.pw_name}
    auto = [sys.executable, os.path.join(dest, "autostart.py")] + (["--agv"] if kind == "agv" else [])
    if subprocess.run(auto, cwd=dest, env=env).returncode != 0:
        raise SystemExit("자동 시작 설치에 실패했어요 (위 메시지 참고).")

    step(4, "USB 로 Wi-Fi 바꾸기·업데이트 (앞으로는 USB 를 꽂기만)")
    write_whole(USB_UNIT, usb_unit(dest))
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    subprocess.run(["systemctl", "enable", "eduino-usb.service"], capture_output=True)
    # (the stick was applied in step 2; started at the end)
    subprocess.run(["systemctl", "stop", "eduino-usb.service"], capture_output=True)
    say("  설치했어요: eduino-usb (USB 를 꽂으면 새 키트로 업데이트하고 eduino/wifi.txt 를 읽어 연결)")

    subprocess.run(["systemctl", "start", "eduino-usb.service"], capture_output=True)
    say("  " + ssh_cable_only())
    if os.path.abspath(MOUNT) == TOOL_DIR:
        # (2026-12-03) the 설치 도구's copy of wifi.txt holds the classroom Wi-Fi password, readable by every account
        # until the next power-on: removed now (the robot keeps the Wi-Fi itself; a USB stick's own wifi.txt stays).
        try:
            os.remove(os.path.join(KIT, "wifi.txt"))
        except OSError:
            pass
    os.sync()                                     # the power is often pulled right after the last line

    say("\n끝났어요." if ok else "\n설치는 끝났지만 Wi-Fi 연결은 실패했어요 (위 메시지와 USB 의 결과 파일 참고).")
    results = glob.glob(os.path.join(KIT, "result-*.txt"))
    if results:
        say(f"  결과 파일: {max(results, key=os.path.getmtime)}")
    ips = robot_addresses(dest)
    say("")
    say("=" * 60)
    if ips:
        say(f"  PC 에서 열기 (로봇 ID {ips[0].rsplit('.', 1)[1]})")
        say(f"    주소: http://{ips[0]}:8080/console")
    else:
        say("  PC 에서 열기: 로봇이 아직 네트워크 주소가 없어요 (Wi-Fi 연결을 확인해요)")
    say("    또는 이 USB 의 eduino/'Physical AI Tool.html' 을 PC 바탕화면에 복사해")
    say("    더블클릭 → 로봇이 목록에 나오면 [열기] (주소를 몰라도 돼요)")
    say("=" * 60)
    say("  다음부터: PC 에서 wifi.txt 를 고치고 새 키트의 eduino 폴더를 USB 에 복사 → 로봇에 꽂기")
    say("            → 1~2분 뒤 로봇이 살짝 움직이면 끝 (업데이트도 저절로, 결과 파일에 버전).")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
