"""플랫폼에 '이 로봇 여기 있어요' 알리기 (2026-12 연결 간편화).

The robot tells the platform, every minute, who it is and where it is on its own network (its private
addresses, name, version). A browser on the same school network asks the platform which robots are
"near" it (the same public address as the robot's last report) and links to its seat's robot by name,
so nobody types or scans an IP.

What goes out: a random device id, its private addresses, the name (사용자), version and model. Nothing
of the arm's motion and no Wi-Fi password. Turned off with `off` in registry.txt beside this file; another
address on its first line (https:// only) sends the reports there instead (the platform, later).

Who the robot is: /var/lib or the home of the service user keeps a random id and a secret
(`~/.eduino_device.json`, kept across kit updates). The platform remembers the first secret it saw for
an id and refuses reports with another one, so another machine cannot pose as this robot. The claim code
(6 letters, from the secret) proves someone is next to the robot: the robot shows it only on its own
screen and to pages on its own network (GET /api/device), never to the platform.

Standard library only.
"""

import hashlib
import json
import os
import secrets
import threading
import time
import urllib.request

DEFAULT_URL = "https://physical-ai-robotarm-basic.vercel.app/api/devices/heartbeat"
EVERY_S = int(os.environ.get("EDUINO_REGISTRY_EVERY", "60"))
FIRST_S = 5
EARLY_S = (5, 10, 20)                   # after power-on the Wi-Fi may come a moment later: the first reports again soon
_HERE = os.path.dirname(os.path.abspath(__file__))
_CONF = os.path.join(_HERE, "registry.txt")
_ID_FILE = os.path.expanduser(os.environ.get("EDUINO_DEVICE_FILE", "~/.eduino_device.json"))
# Claim codes: no 0/O, 1/I/L (read off a screen by a teacher).
_CODE = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

STATUS = {"url": "", "last": None, "ok": None, "error": ""}
PORT = [8080]


def target_url():
    """Where reports go: registry.txt's first line (`off` = nowhere), else DEFAULT_URL."""
    try:
        with open(_CONF, encoding="utf-8") as f:
            line = f.readline().strip()
    except (OSError, ValueError):               # (ValueError: not UTF-8 — Notepad's ANSI; the reports must not stop)
        return DEFAULT_URL
    if line.lower() == "off":
        return ""
    # https only; http just for a test server on this machine or the classroom network
    ok = line.startswith("https://") or line.startswith(("http://127.0.0.1", "http://localhost", "http://192.168.", "http://10."))
    return line if ok else DEFAULT_URL


def _claim(secret):
    digest = hashlib.sha256(("claim:" + secret).encode()).digest()
    return "".join(_CODE[b % len(_CODE)] for b in digest[:6])


def device():
    """{id, secret, claim}: made once on this robot and kept."""
    try:
        with open(_ID_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("id"), str) and isinstance(d.get("secret"), str) and len(d["secret"]) >= 32:
            return {"id": d["id"], "secret": d["secret"], "claim": _claim(d["secret"])}
    except (OSError, ValueError, AttributeError):
        pass
    d = {"id": "rb-" + secrets.token_hex(8), "secret": secrets.token_hex(24)}
    try:
        # Written whole or not at all (2026-12-03): a power cut mid-write left an empty file, and the robot came
        # back as a new one (a new id) with its seat lost.
        os.makedirs(os.path.dirname(_ID_FILE) or ".", exist_ok=True)
        tmp = _ID_FILE + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _ID_FILE)
    except OSError:
        pass  # (kept for this run only: the next start makes another id)
    return {**d, "claim": _claim(d["secret"])}


def report(identity, version):
    """One report now; returns (ok, error)."""
    url = target_url()
    STATUS["url"] = url
    if not url:
        return False, "꺼 둠 (registry.txt)"
    me = device()
    body = {
        "id": me["id"],
        "secret": me["secret"],
        # 등록 코드의 해시: 플랫폼이 교사가 넣은 코드를 확인할 때 (코드 원본은 보내지 않음)
        "claimHash": hashlib.sha256(("claimcode:" + me["claim"]).encode()).hexdigest(),
        "label": identity.get("label", ""),
        "robotId": identity.get("robotId", ""),
        "ips": [ip for ip in identity.get("ips", []) if not ip.startswith("169.254.")][:4],
        "host": identity.get("host", ""),
        "model": identity.get("model", ""),
        "kind": identity.get("kind", "arm"),
        "wifi": identity.get("wifi", ""),
        "net": identity.get("net", ""),
        "version": version,
        "port": PORT[0],
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "eduino-robot-console"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            ok = 200 <= r.status < 300
            return ok, "" if ok else f"HTTP {r.status}"
    except Exception as exc:  # no internet in the classroom, the platform away: try again later
        return False, str(exc)[:200]


def start(identity, version, log=print, port=8080):
    """Report now and every EVERY_S seconds in the background (and soon after the address changes)."""
    PORT[0] = port
    def loop():
        time.sleep(FIRST_S)
        last_ips = None
        last_ok = None
        early = list(EARLY_S)                   # until the first report gets through: sooner than every minute
        while True:
            try:
                ok, err = report(identity, version)
            except Exception as exc:            # (a broken file, anything): the reports never stop
                ok, err = False, str(exc)[:200]
            STATUS.update(last=time.time(), ok=ok, error=err)
            if ok != last_ok:
                log("[플랫폼] 이 로봇을 알렸어요" if ok else f"[플랫폼] 알리지 못했어요: {err}")
                last_ok = ok
            if ok:
                early = []
            for _ in range(early.pop(0) if early else EVERY_S):
                time.sleep(1)
                if identity.get("ips") != last_ips and last_ips is not None:
                    break
            last_ips = list(identity.get("ips", []))

    threading.Thread(target=loop, daemon=True).start()
