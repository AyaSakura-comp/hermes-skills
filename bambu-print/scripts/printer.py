#!/home/chihmin/opt/bambu/venv/bin/python
"""Bambu Lab printer control over LAN (MQTT 8883 + implicit FTPS 990).

  printer.py discover                      # listen for SSDP broadcasts (no credentials)
  printer.py setup --ip IP --serial SN --access-code CODE [--model P2S]
  printer.py status [--json]               # state, temps, progress, AMS trays
  printer.py send job.gcode.3mf --yes [--plate 1] [--ams-map 0] [--no-ams] [--no-level] [--timelapse]
  printer.py pause|resume|stop --yes
  printer.py snapshot --out /tmp/cam.jpg
  printer.py light on|off

`send`, `pause`, `resume`, `stop` refuse to run without --yes (agent must get user confirmation first).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from bambu_common import CONFIG_PATH, MODEL_CODES  # noqa: E402

import paho.mqtt.client as mqtt  # noqa: E402


# --------------------------------------------------------------------------- discovery
def discover(timeout: float = 12.0) -> list[dict]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", 2021))
    s.settimeout(1.0)
    found: dict[str, dict] = {}
    end = time.time() + timeout
    while time.time() < end:
        try:
            data, addr = s.recvfrom(4096)
        except socket.timeout:
            continue
        txt = data.decode("utf-8", "replace")
        if "bambulab" not in txt:
            continue
        h = {}
        for line in txt.split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                h[k.strip()] = v.strip()
        sn = h.get("USN")
        code = h.get("DevModel.bambu.com")
        found[sn] = {"ip": addr[0], "serial": sn, "model_code": code,
                     "model": MODEL_CODES.get(code, code), "name": h.get("DevName.bambu.com"),
                     "connect": h.get("DevConnect.bambu.com"), "bind": h.get("DevBind.bambu.com"),
                     "firmware": h.get("DevVersion.bambu.com")}
    return list(found.values())


# --------------------------------------------------------------------------- MQTT
class Bambu:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.data: dict = {}
        self.ready = threading.Event()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"pi-bambu-{os.getpid()}")
        self.c.username_pw_set("bblp", cfg["access_code"])
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.c.tls_set_context(ctx)
        self.c.on_connect = self._on_connect
        self.c.on_message = self._on_msg
        self.rc = None

    @property
    def report(self):
        return f"device/{self.cfg['serial']}/report"

    @property
    def request(self):
        return f"device/{self.cfg['serial']}/request"

    def _on_connect(self, c, u, flags, rc, props=None):
        self.rc = rc
        if rc == 0:
            c.subscribe(self.report)
            self.publish({"pushing": {"sequence_id": "0", "command": "pushall"}})
            self.publish({"info": {"sequence_id": "0", "command": "get_version"}})
        else:
            self.ready.set()

    def _on_msg(self, c, u, msg):
        try:
            d = json.loads(msg.payload)
        except Exception:
            return
        for k, v in d.items():
            if isinstance(v, dict):
                self.data.setdefault(k, {}).update(v)
            else:
                self.data[k] = v
        if "print" in d and "gcode_state" in self.data.get("print", {}):
            self.ready.set()

    def publish(self, payload: dict):
        return self.c.publish(self.request, json.dumps(payload))

    def connect(self, timeout=15):
        self.c.connect(self.cfg["ip"], 8883, 30)
        self.c.loop_start()
        if not self.ready.wait(timeout):
            raise SystemExit(f"no MQTT report from printer within {timeout}s "
                             "(check IP, access code, LAN/Developer mode)")
        if self.rc not in (0, None) and not self.data:
            raise SystemExit(f"MQTT connect refused rc={self.rc} (wrong access code?)")
        time.sleep(1.0)
        return self

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


def summarize(d: dict) -> dict:
    p = d.get("print", {})
    out = {k: p.get(k) for k in ("gcode_state", "mc_percent", "mc_remaining_time", "layer_num",
                                  "total_layer_num", "subtask_name", "gcode_file", "nozzle_temper",
                                  "nozzle_target_temper", "bed_temper", "bed_target_temper",
                                  "chamber_temper", "print_error", "spd_lvl", "wifi_signal")}
    out["hms"] = p.get("hms")
    trays = []
    for unit in (p.get("ams") or {}).get("ams", []) or []:
        for t in unit.get("tray", []):
            if t.get("tray_type"):
                trays.append({"ams": unit.get("id"), "tray": t.get("id"),
                              "slot_index": int(unit.get("id", 0)) * 4 + int(t.get("id", 0)),
                              "type": t.get("tray_type"), "color": t.get("tray_color"),
                              "name": t.get("tray_sub_brands"), "remain%": t.get("remain")})
    out["ams_trays"] = trays
    vt = p.get("vt_tray") or {}
    if vt.get("tray_type"):
        out["external_spool"] = {"type": vt.get("tray_type"), "color": vt.get("tray_color")}
    return out


# --------------------------------------------------------------------------- FTPS
def ftp_upload(cfg: dict, local: Path, remote: str):
    from bambulabs_api.ftp_client import ImplicitFTP_TLS
    ftps = ImplicitFTP_TLS()
    ftps.context.check_hostname = False
    ftps.context.verify_mode = ssl.CERT_NONE
    ftps.connect(host=cfg["ip"], port=990, timeout=30)
    ftps.login("bblp", cfg["access_code"])
    ftps.prot_p()
    with open(local, "rb") as fh:
        ftps.storbinary(f"STOR {remote}", fh)
    try:
        size = ftps.size(remote)
    except Exception:
        size = None
    ftps.quit()
    return size


# --------------------------------------------------------------------------- commands
def need_yes(a):
    if not a.yes:
        raise SystemExit("REFUSED: this action moves/heats the printer. Ask the user, then rerun with --yes.")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover"); d.add_argument("--timeout", type=float, default=12)
    s = sub.add_parser("setup")
    s.add_argument("--ip", required=True); s.add_argument("--serial", required=True)
    s.add_argument("--access-code", required=True); s.add_argument("--model", default="P2S")
    s.add_argument("--nozzle", default="0.4"); s.add_argument("--bed-type", default="textured_plate")
    st = sub.add_parser("status"); st.add_argument("--json", action="store_true"); st.add_argument("--raw", action="store_true")
    se = sub.add_parser("send")
    se.add_argument("file"); se.add_argument("--plate", type=int, default=1)
    se.add_argument("--ams-map", default="0", help="comma list: AMS slot per filament (0-based); -1 = external spool")
    se.add_argument("--no-ams", action="store_true"); se.add_argument("--no-level", action="store_true")
    se.add_argument("--timelapse", action="store_true"); se.add_argument("--yes", action="store_true")
    se.add_argument("--upload-only", action="store_true")
    for n in ("pause", "resume", "stop"):
        x = sub.add_parser(n); x.add_argument("--yes", action="store_true")
    sn = sub.add_parser("snapshot"); sn.add_argument("--out", default="/tmp/bambu-cam.jpg")
    li = sub.add_parser("light"); li.add_argument("state", choices=["on", "off"])
    a = ap.parse_args()

    if a.cmd == "discover":
        print(json.dumps(discover(a.timeout), ensure_ascii=False, indent=2))
        return
    if a.cmd == "setup":
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(CONFIG_PATH.parent, 0o700)
        CONFIG_PATH.write_text(json.dumps({"ip": a.ip, "serial": a.serial, "access_code": a.access_code,
                                           "model": a.model, "nozzle": a.nozzle, "bed_type": a.bed_type}, indent=2))
        os.chmod(CONFIG_PATH, 0o600)
        print(f"saved {CONFIG_PATH} (access code not echoed)")
        return

    if not CONFIG_PATH.exists():
        raise SystemExit(f"NOT CONFIGURED: run printer.py discover, then printer.py setup --ip .. --serial .. --access-code ..")
    cfg = json.loads(CONFIG_PATH.read_text())

    if a.cmd == "snapshot":
        # P1/A1 style JPEG stream on 6000 first, then X1/P2/H2 style RTSPS on 322
        try:
            import bambulabs_api as bl
            pr = bl.Printer(cfg["ip"], cfg["access_code"], cfg["serial"])
            pr.camera_start(); time.sleep(4)
            pr.get_camera_image().save(a.out); pr.camera_stop()
            print(a.out); return
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"port-6000 camera failed: {e}; trying RTSPS\n")
        url = f"rtsps://bblp:{cfg['access_code']}@{cfg['ip']}:322/streaming/live/1"
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", url,
                            "-frames:v", "1", a.out], capture_output=True, text=True, timeout=40)
        if r.returncode:
            raise SystemExit("snapshot failed (enable LAN liveview on the printer)")
        print(a.out); return

    b = Bambu(cfg).connect()
    try:
        if a.cmd == "status":
            print(json.dumps(b.data if a.raw else summarize(b.data), ensure_ascii=False, indent=2))
        elif a.cmd == "light":
            b.publish({"system": {"sequence_id": "0", "command": "ledctrl", "led_node": "chamber_light",
                                  "led_mode": a.state, "led_on_time": 500, "led_off_time": 500,
                                  "loop_times": 0, "interval_time": 0}})
            time.sleep(1); print("ok")
        elif a.cmd in ("pause", "resume", "stop"):
            need_yes(a)
            b.publish({"print": {"sequence_id": "0", "command": a.cmd, "param": ""}})
            time.sleep(2); print(json.dumps(summarize(b.data), ensure_ascii=False, indent=2))
        elif a.cmd == "send":
            need_yes(a)
            f = Path(a.file).resolve()
            if not f.name.endswith(".3mf"):
                raise SystemExit("send expects a sliced .gcode.3mf from slice.py")
            state = b.data.get("print", {}).get("gcode_state")
            if state in ("RUNNING", "PAUSE", "PREPARE", "SLICING"):
                raise SystemExit(f"printer busy (gcode_state={state}); refusing")
            remote = f.name.replace(" ", "_")
            size = ftp_upload(cfg, f, remote)
            print(f"uploaded {remote} ({size} bytes on printer)")
            if a.upload_only:
                return
            ams_map = [int(x) for x in a.ams_map.split(",")]
            payload = {"print": {
                "sequence_id": "0", "command": "project_file",
                "param": f"Metadata/plate_{a.plate}.gcode", "subtask_name": f.name.split(".")[0],
                "url": f"ftp:///{remote}", "file": remote, "md5": "",
                "bed_type": cfg.get("bed_type", "textured_plate"),
                "timelapse": bool(a.timelapse), "bed_leveling": not a.no_level,
                "flow_cali": True, "vibration_cali": True, "layer_inspect": False,
                "use_ams": not a.no_ams and ams_map != [-1],
                "ams_mapping": ams_map if not a.no_ams else [],
                "profile_id": "0", "project_id": "0", "subtask_id": "0", "task_id": "0",
            }}
            b.publish(payload)
            for _ in range(20):
                time.sleep(1.5)
                p = b.data.get("print", {})
                if p.get("gcode_state") in ("PREPARE", "RUNNING") or p.get("print_error"):
                    break
            print(json.dumps(summarize(b.data), ensure_ascii=False, indent=2))
    finally:
        b.close()


if __name__ == "__main__":
    main()
