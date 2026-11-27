# UAV Wi-Fi Manager

Python 3 service for Raspberry Pi / Ubuntu with NetworkManager.

## Capabilities

- Scans nearby Wi-Fi APs using `nmcli`.
- Reads the active BSSID and RSSI using `iw`.
- Matches APs to saved NetworkManager Wi-Fi profiles.
- Classifies eligible and unknown APs.
- Monitoring-only mode.
- Optional Intelligent Auto-Switch mode with signal-gain threshold, stable-scan requirement, minimum dwell, cooldown, post-switch verification and rollback attempt.
- Rotating logs.

## Safety defaults

`config.json` defaults to:

```json
"mode": "monitoring_only",
"switching": { "enabled": false }
```

This is intentional. Auto-switch can interrupt the UAV's command/control link. Test first on a non-flight bench network. Do not enable auto-switch while this Wi-Fi link is the sole command/control path unless an independent failsafe/communications path exists.

## Install

```bash
sudo apt update
sudo apt install -y network-manager iw iputils-ping
mkdir -p ~/UAV_WIFI_Manager
# Copy the project files into ~/UAV_WIFI_Manager
cd ~/UAV_WIFI_Manager
chmod +x wifi_manager.py
python3 wifi_manager.py
```

No third-party Python packages are required.

## Modes

### Monitoring only

Keep:

```json
"mode": "monitoring_only",
"switching": { "enabled": false }
```

### Intelligent Auto-Switch

After bench testing, set both:

```json
"mode": "auto_switch",
"switching": { "enabled": true }
```

Tune the thresholds for your radio environment. `minimum_signal_gain_percent` is a difference in NetworkManager's SIGNAL percentage points; it is not dBm. The script only considers APs matching an autoconnect saved profile. If a profile is pinned to another BSSID, it is not considered a match.

Auto-switch activates an existing profile against a specific BSSID using `nmcli connection up ... ap BSSID`. It does not edit the saved profile or handle passwords itself. If post-switch verification fails, it attempts to reconnect to the previous profile/BSSID.

## Run

```bash
python3 wifi_manager.py
```

Stop with `Ctrl+C`.

## Check current link and routes

```bash
iw dev wlan0 link
nmcli -f NAME,TYPE,DEVICE connection show --active
ip route
ping -c 5 1.1.1.1
```

## Optional systemd service

Edit `uav-wifi-manager.service` and replace `son` if your Linux username differs. Then:

```bash
sudo cp uav-wifi-manager.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now uav-wifi-manager
sudo systemctl status uav-wifi-manager
journalctl -u uav-wifi-manager -f
```

## Important limitations

- RSSI from `iw` is only available for the currently associated AP. Candidate APs are compared using NetworkManager SIGNAL percentages.
- SIGNAL percentage is driver/NetworkManager-reported and should be calibrated in field tests.
- Ping verification proves IP reachability to a target, not application-level UAV control connectivity.
- Rollback is best-effort. If the previous AP disappears or NetworkManager fails, manual recovery may be required.
- The program does not guarantee seamless roaming or zero packet loss.
- It does not implement multi-link bonding; it selects one Wi-Fi association.
- Run with appropriate privileges for NetworkManager operations. On many Ubuntu desktop systems, the logged-in user can use nmcli via polkit. For a service, validate permissions before flight testing.
