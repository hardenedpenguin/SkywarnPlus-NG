# Remote ASL3 Nodes (`skywarnplus-ng-remote`)

Run **one central `skywarnplus-ng` instance** (on an ASL3 host or a standalone Debian VM with no local AllStarLink nodes) and deliver voice alerts, tail messages, courtesy tones, ID swaps, and mobile GPS zone tracking to **one or more remote AllStarLink 3 hosts** over SSH.

---

## Architecture Overview

1. **Central server (`skywarnplus-ng`):**
   - Polls NWS + optional geo-hazard feeds, renders Piper/gTTS audio once, tracks state/retries/quiet hours, and serves the web dashboard.
   - Connects to each remote host over OpenSSH (`ControlMaster` multiplexed, `BatchMode=yes`, `IdentitiesOnly=yes`) using a dedicated Ed25519 keypair at `<data_dir>/ssh/id_ed25519`.
   - Uploads each alert audio file **once per host** (content-addressed by SHA-256), even when multiple nodes live on that host, then triggers `rpt localplay` or `rpt playback` per node.
2. **Remote ASL3 host (`skywarnplus-ng-remote`):**
   - Architecture-independent (`all`), stdlib-only Python helper package — no `piper-tts`, `ffmpeg`, `numpy`, or virtualenv required on the remote node.
   - Creates unprivileged system user `skywarn` (`/var/lib/skywarnplus-remote`, shell `/bin/sh`). The account needs a real shell because `sshd` runs the forced command through it; do not change it to `/usr/sbin/nologin`.
   - Locks the central SSH public key in `/var/lib/skywarnplus-remote/.ssh/authorized_keys` with `command="/usr/libexec/skywarnplus-remote/agent",restrict`. These per-key options (not an account-wide shell restriction) confine the central host to the agent: no interactive shell, no port/agent/X11 forwarding, no PTY.
   - Keeps `/var/lib/skywarnplus-remote` owned by `root` (`0755`) so the agent account cannot swap its entries for symlinks that root-run tools would follow. Only the asset directories `alerts`, `tail`, `tones`, and `id` are owned by `skywarn`; `.ssh` is `root:skywarn` `0750` and `authorized_keys` is `root:skywarn` `0640`, so the agent can read but not change its own authorized keys. Upgrades from earlier releases migrate this layout and replace any symlink found in those locations.
   - Grants `skywarn` a single root-owned `sudoers` rule (`NOPASSWD` as `asterisk`) to `/usr/libexec/skywarnplus-remote/asterisk-ctl`, which accepts only validated `rpt` commands (`localnodes`, `show`, `localplay`, `playback`, `stop`) and verified asset installs into directories permitted in `/etc/skywarnplus-remote/agent.conf`.

---

## Quick Start

### 1. Install `skywarnplus-ng-remote` on each remote ASL3 host

From the APT repository (or using the `skywarnplus-ng-remote_*_all.deb` release artifact):

```bash
sudo apt update
sudo apt install skywarnplus-ng-remote
```

### 2. Get the central SSH authorize command

On your **central** `skywarnplus-ng` server, either:

- Open **Configuration → Asterisk → Remote ASL3 Hosts (SSH)** in the dashboard and click **Show SSH Authorize Command**, or
- Run `skycontrol` from the shell:

```bash
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skycontrol hosts pubkey
```

Copy the printed command:

```bash
sudo skywarnplus-remote-authorize 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... skywarnplus-ng@central'
```

Run that command on each **remote ASL3 host**. Re-running it with the same key is idempotent.

### 3. Configure hosts and nodes on the central server

Add your remote host(s) under **Configuration → Asterisk → Remote ASL3 Hosts (SSH)** (or in `/etc/skywarnplus-ng/config.yaml`), assign each remote node's `host`, and save:

```yaml
hosts:
  uno:
    address: "10.44.0.2"
    port: 22
    user: "skywarn"
    strict_host_key_checking: "accept-new"   # or "yes" to pre-populate known_hosts
    connect_timeout_seconds: 10
    # Optional per-host location (static coordinates or remote gpsd over VPN/LAN):
    gpsd:
      enabled: false
      static_lat: 29.0512
      static_lon: -95.4521

  crazytrain:
    address: "10.44.0.3"
    port: 22
    user: "skywarn"
    gpsd:
      enabled: true
      host: "10.44.0.3"     # defaults to hosts.<name>.address when omitted
      port: 2947
      hysteresis_polls: 3

asterisk:
  enabled: true
  playback_mode: local
  nodes:
    # Local node on the central server (omit host):
    - number: 546050
      counties: ["TXC039"]

    # Fixed remote node on 'uno' using uno's static forecast zone:
    - number: 546054
      host: uno
      playback_mode: local
      gps_controlled: true
      gps_only: true

    # Mobile remote node on 'crazytrain' tracking crazytrain's gpsd:
    - number: 546055
      host: crazytrain
      counties: ["TXC039"]
      gps_controlled: true
```

> **Central VM without local nodes:** The `skywarnplus-ng` package depends on `asl3-asterisk`, so installing it from the package still installs Asterisk on the central machine. When *every* node in `asterisk.nodes` specifies a `host:`, no local node or `rpt.conf` configuration is required, and `skywarnplus-ng` does not require `/usr/sbin/asterisk` to be running locally.

### 4. Verify connectivity and test audio

From the CLI on the central server:

```bash
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skycontrol hosts list
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skycontrol hosts test
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skycontrol hosts test uno
```

Or in the web dashboard:

- Click **Test Host** next to a host under **Configuration → Remote ASL3 Hosts** to verify SSH auth, agent version, and `rpt localnodes`.
- Click **Chime** next to any node (on **Dashboard → ASL3 Nodes** or **Configuration → Target Nodes**) to play `Boop.wav` on that single node.

---

## Per-Host Mobile GPS (`hosts.<name>.gpsd`)

Nodes marked `gps_controlled: true` resolve their NWS forecast zone (`TXZ###`, etc.) from a position source:

- If a node's remote host defines `hosts.<name>.gpsd` (either `enabled: true` for live `gpsd` or `static_lat` + `static_lon` for a pinned remote site), `MobileCountyService` tracks that host's position independently — with its own hysteresis counter, staleness timer, and NWS `/points` zone cache.
- If `hosts.<name>.gpsd` is omitted, a `gps_controlled` node on that host falls back to the central `gpsd` / `geo_hazard_position` source.
- For remote mobile nodes where `gpsd` listens on `localhost` by default, expose it to the central server only over your WireGuard/VPN interface (for example `10.44.0.x`), never the public internet, and firewall port `2947` to the central server's VPN address.
  - On systemd hosts, adding the VPN address to `gpsd.socket` (even with `-G`) can leave connections hanging. A reliable alternative is to forward the VPN address to the local `gpsd` with `systemd-socket-proxyd`:

    ```ini
    # /etc/systemd/system/gpsd-wg-proxy.socket
    [Unit]
    Description=Expose gpsd to the SkywarnPlus-NG central controller over WireGuard

    [Socket]
    ListenStream=10.44.0.3:2947
    FreeBind=yes

    [Install]
    WantedBy=sockets.target
    ```

    ```ini
    # /etc/systemd/system/gpsd-wg-proxy.service
    [Unit]
    Description=Proxy WireGuard gpsd connections to local gpsd
    Requires=gpsd.socket
    After=gpsd.socket

    [Service]
    ExecStart=/usr/lib/systemd/systemd-socket-proxyd 127.0.0.1:2947
    PrivateTmp=yes
    DynamicUser=yes
    ```

    Then run `sudo systemctl daemon-reload && sudo systemctl enable --now gpsd-wg-proxy.socket`. With firewalld, allow only the central address, for example `sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.44.0.1/32 port port=2947 protocol=tcp accept'` (then `--reload`).

---

## Remote Tail Messages, Courtesy Tones, and ID Swaps

All file-based `app_rpt` integrations can be pushed per host, filtered automatically to the alerts matching the counties/forecast zones monitored by the nodes on that host:

```yaml
alerts:
  tail_message: true
  tail_message_path: "/var/lib/skywarnplus-ng/data/wx-tail.wav"
  tail_message_targets:
    uno: "/var/lib/skywarnplus-remote/tail/wx-tail.wav"
    crazytrain: "/var/lib/skywarnplus-remote/tail/wx-tail.wav"

asterisk:
  courtesy_tones:
    enabled: true
    tone_dir: "SOUNDS/TONES"
    ct_alerts: ["Tornado Warning", "Severe Thunderstorm Warning"]
    tones:
      ct1:
        Normal: "Boop.ulaw"
        WX: "WxTone.ulaw"
    targets:
      uno: "/var/lib/skywarnplus-remote/tones"

  id_change:
    enabled: true
    id_dir: "SOUNDS/ID"
    normal_id: "NORMALID.ulaw"
    wx_id: "WXID.ulaw"
    rpt_id: "RPTID.ulaw"
    id_alerts: ["Tornado Warning"]
    targets:
      uno: "/var/lib/skywarnplus-remote/id"   # directory; rpt_id is appended
```

On the remote ASL3 host, point `rpt.conf` at the corresponding paths under `/var/lib/skywarnplus-remote/`:

- **Tail message (`rpt.conf`):** `tailmessagelist=/var/lib/skywarnplus-remote/tail/wx-tail` (Asterisk omits the `.wav` extension; when no alerts apply to that host, the file is removed so `app_rpt` stays silent).
- **Courtesy tone (`rpt.conf`):** `telemdynamic` / `unlinkedct` pointing into `/var/lib/skywarnplus-remote/tones/ct1` (without extension).
- **Voice ID (`rpt.conf`):** `idrecording=/var/lib/skywarnplus-remote/id/RPTID` (without extension).

### Custom Remote Asset Directories (`/etc/skywarnplus-remote/agent.conf`)

By default, `skywarnplus-ng-remote` permits asset writes only under:

- `tail_dir = /var/lib/skywarnplus-remote/tail`
- `tone_dir = /var/lib/skywarnplus-remote/tones`
- `id_dir = /var/lib/skywarnplus-remote/id`

If your remote `rpt.conf` expects files directly inside an `asterisk`-owned directory (for example `/var/lib/asterisk/sounds/custom`), edit `/etc/skywarnplus-remote/agent.conf` **as root** (`0644`, `root:root`) on the remote host to allow that directory. `asterisk-ctl`, which performs installs as `asterisk`, trusts custom paths only when `/etc/skywarnplus-remote/agent.conf` is root-owned and not group/world-writable. The `agent` reads the same file without those checks and uses its directory settings only for writes the `skywarn` user could already perform directly.

When you change `tail_dir`, `tone_dir`, or `id_dir`, also update the matching central target (`alerts.tail_message_targets`, `asterisk.courtesy_tones.targets`, or `asterisk.id_change.targets` for that host) so the destination stays inside the permitted directory; otherwise the remote host rejects the upload.

---

## Remote SkyDescribe (DTMF 841–849)

On a remote ASL3 host, configure your `rpt.conf` DTMF function lines to request on-demand alert descriptions over SSH or HTTP from the central server, or trigger announcements via the central API. Voice alerts, retries, quiet-hours hold/release, tail messages, courtesy tones, and ID swaps all work automatically without extra dialplan rules.

---

## Troubleshooting

| Symptom | Cause & Fix |
|---------|-------------|
| `Permission denied (publickey)` | Run `skycontrol hosts pubkey` on central and execute the `sudo skywarnplus-remote-authorize '...'` command on the remote host. |
| `Host key verification failed` | Remote host was reinstalled or its SSH host key changed. Remove the stale entry from `<data_dir>/ssh/known_hosts` (typically `/var/lib/skywarnplus-ng/data/ssh/known_hosts`) and re-test. |
| `Node(s) [546054] are not hosted on uno` | `asterisk -rx "rpt localnodes"` on `uno` did not list `546054`. Verify `rpt.conf` and `systemctl status asterisk` on `uno`. |
| `destination ... is outside permitted tail_dir` | Update `tail_message_targets` / `targets` to use `/var/lib/skywarnplus-remote/{tail,tones,id}`, or allow your custom directory in root-owned `/etc/skywarnplus-remote/agent.conf` on the remote host. |
