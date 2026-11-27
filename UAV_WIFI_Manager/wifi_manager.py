#!/usr/bin/env python3
"""
UAV Wi-Fi Manager
- Monitoring Only or Intelligent Auto-Switch, controlled by config.json.
- Uses NetworkManager (nmcli) and nl80211 (iw).
- Does not store, print, or request Wi-Fi passwords.
"""

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STOP = False


def stop_handler(_signum, _frame):
    global STOP
    STOP = True


def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    cfg.setdefault("interface", "wlan0")
    cfg.setdefault("mode", "monitoring_only")
    cfg.setdefault("scan_interval_seconds", 15)
    cfg.setdefault("scan_wait_seconds", 2)
    cfg.setdefault("switching", {})
    cfg.setdefault("monitoring", {})
    cfg.setdefault("logging", {})

    sw = cfg["switching"]
    defaults = {
        "enabled": False,
        "minimum_signal_gain_percent": 12,
        "minimum_candidate_signal_percent": 55,
        "minimum_current_signal_percent": 0,
        "stable_scans_required": 3,
        "minimum_dwell_seconds": 120,
        "cooldown_seconds": 180,
        "switch_timeout_seconds": 35,
        "verify_internet_after_switch": True,
        "verification_targets": ["1.1.1.1", "8.8.8.8"],
        "verification_ping_count": 2,
        "rollback_on_failure": True
    }
    for key, value in defaults.items():
        sw.setdefault(key, value)

    if cfg["mode"] not in ("monitoring_only", "auto_switch"):
        raise ValueError("mode must be monitoring_only or auto_switch")
    if cfg["mode"] == "auto_switch" and not sw["enabled"]:
        logging.warning("mode=auto_switch but switching.enabled=false; staying in monitoring mode")
    if sw["stable_scans_required"] < 1:
        raise ValueError("stable_scans_required must be >= 1")
    return cfg


def setup_logging(cfg):
    log_cfg = cfg["logging"]
    log_dir = ROOT / log_cfg.get("directory", "logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, str(log_cfg.get("level", "INFO")).upper(), logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(level)

    file_handler = RotatingFileHandler(
        log_dir / "wifi_manager.log",
        maxBytes=int(log_cfg.get("rotate_bytes", 2_000_000)),
        backupCount=int(log_cfg.get("backup_count", 5)),
        encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(console)


def run_cmd(args, timeout=15):
    try:
        p = subprocess.run(
            args, text=True, capture_output=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False
        )
        if p.returncode != 0:
            logging.debug("Command failed (%s): %s", p.returncode, " ".join(args))
            return None
        return p.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        logging.warning("Command error: %s", exc)
        return None


def require_commands():
    missing = [c for c in ("nmcli", "iw", "ping") if shutil.which(c) is None]
    if missing:
        raise RuntimeError("Missing required commands: " + ", ".join(missing))
    state = run_cmd(["nmcli", "-t", "-f", "RUNNING", "general"], timeout=5)
    if state != "running":
        raise RuntimeError("NetworkManager is not running")


def split_nmcli(line):
    """Split nmcli terse rows, where escaped ':' and '\\' are data."""
    out, cur = [], []
    escaped = False
    for ch in line:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if escaped:
        cur.append("\\")
    out.append("".join(cur))
    return out


def normalize_bssid(value):
    if not value or value.strip() in ("--", ""):
        return None
    value = value.replace("\\:", ":").strip().lower()
    return value if re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", value) else None


def get_current_connection(interface):
    result = {"bssid": None, "signal_dbm": None, "ssid": None,
              "profile_name": None, "profile_uuid": None, "connected_since": None}
    link = run_cmd(["iw", "dev", interface, "link"], timeout=5)
    if link and "Not connected" not in link:
        for line in link.splitlines():
            line = line.strip()
            if line.startswith("Connected to "):
                parts = line.split()
                if len(parts) >= 3:
                    result["bssid"] = normalize_bssid(parts[2])
            elif line.startswith("SSID:"):
                result["ssid"] = line.split(":", 1)[1].strip()
            elif line.startswith("signal:"):
                m = re.search(r"(-?\d+)\s*dBm", line)
                if m:
                    result["signal_dbm"] = int(m.group(1))

    active = run_cmd([
        "nmcli", "-t", "-e", "yes", "-f",
        "NAME,UUID,TYPE,DEVICE", "connection", "show", "--active"
    ])
    if active:
        for row in active.splitlines():
            fields = split_nmcli(row)
            if len(fields) >= 4 and fields[2] in ("wifi", "802-11-wireless") and fields[3] == interface:
                result["profile_name"] = fields[0]
                result["profile_uuid"] = fields[1]
                break
    return result


def get_saved_profiles():
    raw = run_cmd([
        "nmcli", "-t", "-e", "yes", "-f", "NAME,UUID,TYPE",
        "connection", "show"
    ])
    profiles = []
    if not raw:
        return profiles

    for row in raw.splitlines():
        fields = split_nmcli(row)
        if len(fields) != 3 or fields[2] not in ("wifi", "802-11-wireless"):
            continue
        name, uuid, _kind = fields
        details = run_cmd([
            "nmcli", "-g",
            "connection.id,802-11-wireless.ssid,802-11-wireless.bssid,connection.autoconnect",
            "connection", "show", "uuid", uuid
        ])
        if details is None:
            continue
        values = details.splitlines()
        if len(values) < 4:
            continue
        profiles.append({
            "name": values[0],
            "uuid": uuid,
            "ssid": values[1],
            "bssid": normalize_bssid(values[2]),
            "autoconnect": values[3].strip().lower() == "yes"
        })
    return profiles


def scan_wifi(interface, wait_seconds):
    run_cmd(["nmcli", "device", "wifi", "rescan", "ifname", interface], timeout=20)
    time.sleep(max(0, wait_seconds))
    raw = run_cmd([
        "nmcli", "-t", "-e", "yes", "-f",
        "IN-USE,SSID,BSSID,FREQ,SIGNAL,RATE",
        "device", "wifi", "list", "ifname", interface
    ], timeout=15)
    networks = []
    if not raw:
        return networks

    for row in raw.splitlines():
        fields = split_nmcli(row)
        if len(fields) != 6:
            continue
        in_use, ssid, bssid, freq, signal_pct, rate = fields
        bssid = normalize_bssid(bssid)
        if not bssid:
            continue
        try:
            pct = int(signal_pct)
        except ValueError:
            continue
        networks.append({
            "in_use": in_use == "*",
            "ssid": ssid,
            "bssid": bssid,
            "frequency": freq,
            "signal": max(0, min(100, pct)),
            "rate": rate,
            "profiles": [],
            "eligible": False
        })
    return networks


def match_profiles(networks, profiles):
    for net in networks:
        matched = []
        for profile in profiles:
            if not profile["autoconnect"] or profile["ssid"] != net["ssid"]:
                continue
            # A profile pinned to a different BSSID cannot authenticate to this AP.
            if profile["bssid"] and profile["bssid"] != net["bssid"]:
                continue
            matched.append(profile)
        net["profiles"] = matched
        net["eligible"] = bool(matched)
    return networks


def ping_ok(target, count=2, timeout=3):
    result = run_cmd([
        "ping", "-n", "-c", str(count), "-W", str(timeout), target
    ], timeout=(count * timeout) + 3)
    return result is not None and " 0 received" not in result and "100% packet loss" not in result


def internet_ok(cfg):
    sw = cfg["switching"]
    targets = sw.get("verification_targets", ["1.1.1.1", "8.8.8.8"])
    return any(ping_ok(t, int(sw["verification_ping_count"])) for t in targets)


def choose_profile(network):
    """Prefer autoconnect profile; if several, use first stable profile."""
    profiles = network.get("profiles", [])
    return profiles[0] if profiles else None


def perform_switch(interface, candidate, cfg, previous):
    sw = cfg["switching"]
    profile = choose_profile(candidate)
    if not profile:
        logging.error("Switch aborted: no usable saved profile for candidate")
        return False

    # Use the existing NetworkManager profile and target BSSID for this activation.
    # No password is read or changed; profile configuration is not modified.
    cmd = [
        "nmcli", "connection", "up", "uuid", profile["uuid"],
        "ifname", interface, "ap", candidate["bssid"]
    ]
    logging.warning("AUTO-SWITCH: activating %s (%s) via profile %s",
                    candidate["ssid"], candidate["bssid"], profile["name"])
    result = run_cmd(cmd, timeout=int(sw["switch_timeout_seconds"]))
    if result is None:
        logging.error("NetworkManager could not activate candidate AP")
        return False

    time.sleep(3)
    current = get_current_connection(interface)
    associated = current["bssid"] == candidate["bssid"]
    verified = associated

    if associated and sw["verify_internet_after_switch"]:
        verified = internet_ok(cfg)

    if verified:
        logging.info("Switch verified: connected to %s (%s)", candidate["ssid"], candidate["bssid"])
        return True

    logging.error("Candidate switch failed verification; attempting rollback")
    if sw["rollback_on_failure"] and previous.get("profile_uuid") and previous.get("bssid"):
        rollback = run_cmd([
            "nmcli", "connection", "up", "uuid", previous["profile_uuid"],
            "ifname", interface, "ap", previous["bssid"]
        ], timeout=int(sw["switch_timeout_seconds"]))
        if rollback is None:
            logging.critical("Rollback command failed; network may require manual recovery")
        else:
            logging.info("Rollback command issued to previous AP %s", previous["bssid"])
    return False


def print_report(current, networks, profiles, decision, cfg):
    current_ap = next((n for n in networks if n["bssid"] == current["bssid"]), None)
    eligible = sorted((n for n in networks if n["eligible"]),
                      key=lambda n: n["signal"], reverse=True)
    unknown = sorted((n for n in networks if not n["eligible"]),
                     key=lambda n: n["signal"], reverse=True)

    print("\n" + "=" * 78)
    print("                         UAV WIFI MANAGER")
    print("=" * 78)
    print("[MODE]", cfg["mode"].upper(),
          "| Auto-switch enabled:", cfg["switching"]["enabled"])
    print("\n[CURRENT CONNECTION]")
    print("SSID       :", current.get("ssid") or (current_ap["ssid"] if current_ap else "Unknown"))
    print("BSSID      :", current.get("bssid") or "Not connected")
    print("RSSI       :", f'{current["signal_dbm"]} dBm' if current["signal_dbm"] is not None else "Unavailable")
    print("SIGNAL     :", f'{current_ap["signal"]}%' if current_ap else "Not present in scan")
    print("PROFILE    :", current.get("profile_name") or "Unknown")

    print("\n[SAVED WI-FI PROFILES]", len(profiles))
    print("\n[ELIGIBLE ACCESS POINTS]")
    if not eligible:
        print("No eligible AP found.")
    for n in eligible:
        marker = "*" if n["bssid"] == current.get("bssid") else " "
        print(f"{marker} {n['ssid'][:24]:24} {n['bssid']:17} {n['signal']:3}% {n['frequency']:>5} MHz")
        print("    Profiles:", ", ".join(p["name"] for p in n["profiles"]))

    if cfg["monitoring"].get("show_unknown_access_points", True):
        print("\n[UNKNOWN / INELIGIBLE ACCESS POINTS]")
        for n in unknown:
            print(f"  {n['ssid'][:24]:24} {n['bssid']:17} {n['signal']:3}% {n['frequency']:>5} MHz")

    print("\n[NETWORK DECISION]")
    if decision:
        print("Best AP    :", decision.get("ssid"))
        print("Best BSSID :", decision.get("bssid"))
        print("Best Signal:", f'{decision.get("signal", 0)}%')
        print("Gain       :", f'{decision.get("gain", 0):+d} percentage points')
        print("Decision   :", decision.get("reason"))
    else:
        print("Decision   : No eligible alternative AP")

    print("\nNo Wi-Fi profile settings or credentials were modified.")
    print("Time:", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 78)


def main():
    cfg = load_config()
    setup_logging(cfg)
    require_commands()
    interface = cfg["interface"]
    sw = cfg["switching"]

    logging.info("Starting UAV Wi-Fi Manager on %s; mode=%s", interface, cfg["mode"])
    logging.info("Auto-switch effective=%s",
                 cfg["mode"] == "auto_switch" and sw["enabled"])

    candidate_streak = {}
    last_switch_time = 0.0
    last_connection_change = time.monotonic()
    previous_bssid = None

    while not STOP:
        cycle_start = time.monotonic()
        current = get_current_connection(interface)
        if current["bssid"] != previous_bssid:
            previous_bssid = current["bssid"]
            last_connection_change = time.monotonic()
            candidate_streak.clear()

        profiles = get_saved_profiles()
        networks = match_profiles(scan_wifi(interface, cfg["scan_wait_seconds"]), profiles)
        current_ap = next((n for n in networks if n["bssid"] == current["bssid"]), None)

        candidates = [
            n for n in networks
            if n["eligible"] and n["bssid"] != current["bssid"]
            and n["signal"] >= int(sw["minimum_candidate_signal_percent"])
        ]
        candidates.sort(key=lambda n: n["signal"], reverse=True)

        decision = None
        if current_ap and candidates:
            best = candidates[0]
            gain = best["signal"] - current_ap["signal"]
            decision = {
                "ssid": best["ssid"], "bssid": best["bssid"],
                "signal": best["signal"], "gain": gain,
                "reason": "BETTER AP DETECTED" if gain >= int(sw["minimum_signal_gain_percent"])
                          else "KEEP MONITORING (gain below threshold)"
            }
            if gain >= int(sw["minimum_signal_gain_percent"]):
                candidate_streak[best["bssid"]] = candidate_streak.get(best["bssid"], 0) + 1
            else:
                candidate_streak.clear()
        elif not current_ap:
            decision = {"reason": "Current AP not identified; automatic switch inhibited"}
            candidate_streak.clear()
        else:
            candidate_streak.clear()

        auto_enabled = cfg["mode"] == "auto_switch" and sw["enabled"]
        if auto_enabled and current_ap and candidates:
            best = candidates[0]
            gain = best["signal"] - current_ap["signal"]
            stable = candidate_streak.get(best["bssid"], 0) >= int(sw["stable_scans_required"])
            dwell_ok = (time.monotonic() - last_connection_change) >= int(sw["minimum_dwell_seconds"])
            cooldown_ok = (time.monotonic() - last_switch_time) >= int(sw["cooldown_seconds"])
            current_signal_ok = current_ap["signal"] >= int(sw["minimum_current_signal_percent"])
            gain_ok = gain >= int(sw["minimum_signal_gain_percent"])

            if stable and dwell_ok and cooldown_ok and current_signal_ok and gain_ok:
                old = dict(current)
                success = perform_switch(interface, best, cfg, old)
                last_switch_time = time.monotonic()
                candidate_streak.clear()
                if success:
                    last_connection_change = time.monotonic()
                    previous_bssid = best["bssid"]
                    if decision:
                        decision["reason"] = "AUTO-SWITCH COMPLETED AND VERIFIED"
                elif decision:
                    decision["reason"] = "SWITCH FAILED / ROLLBACK ATTEMPTED"
            elif decision and gain_ok:
                waits = []
                if not stable: waits.append("stability")
                if not dwell_ok: waits.append("minimum dwell")
                if not cooldown_ok: waits.append("cooldown")
                if not current_signal_ok: waits.append("current-signal policy")
                decision["reason"] = "BETTER AP DETECTED; waiting for " + ", ".join(waits)

        print_report(current, networks, profiles, decision, cfg)
        elapsed = time.monotonic() - cycle_start
        sleep_for = max(1, int(cfg["scan_interval_seconds"] - elapsed))
        for _ in range(sleep_for):
            if STOP:
                break
            time.sleep(1)

    logging.info("UAV Wi-Fi Manager stopped cleanly")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)
    try:
        main()
    except Exception as exc:
        logging.exception("Fatal error: %s", exc)
        sys.exit(1)
