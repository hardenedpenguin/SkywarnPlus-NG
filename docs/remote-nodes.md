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
   - Queues DTMF SkyDescribe requests in `/var/lib/skywarnplus-remote/requests` (`skywarn:asterisk`, mode `1770`: app_rpt can add requests, no other local user can read or add them) and hands them to the central server through the agent's `wait-request` command. See [Remote SkyDescribe](#remote-skydescribe-dtmf-841849).

---

## Quick Start

### 1. Install `skywarnplus-ng-remote` on each remote ASL3 host

The remote host needs the same [hardenedpenguin APT repository](debian.md#apt-repository) as a normal install. `Unable to locate package skywarnplus-ng-remote` means that repository is missing, or `apt update` has not been run since it was added. You can also install the `skywarnplus-ng-remote_*_all.deb` file from [GitHub Releases](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases).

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

Run that command on each **remote ASL3 host**. Use the command `skycontrol hosts pubkey` prints, as one line. The example above is a placeholder.

The installed command is `skywarnplus-remote-authorize` (in `/usr/sbin`). Re-running it with the same key is safe. If that key was added earlier without the agent restriction (`ssh-copy-id`, or a plain `ssh-ed25519` line), the command rewrites the line to:

```text
command="/usr/libexec/skywarnplus-remote/agent",restrict ssh-ed25519 AAAA... comment
```

and prints `Updated key`. A line that is already restricted is left alone.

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

### Tailscale

A Tailscale address (`100.x.y.z`) or MagicDNS name works as the host **Address**. Tailscale is only the network path. OpenSSH on the remote host still has to accept the connection on port 22, and the `skywarn` key still has to be restricted to the agent.

**Tailscale SSH must be off** on each remote host. When it is on (`tailscale set --ssh` or `tailscale up --ssh`), Tailscale takes port 22 on the Tailscale IP and ignores `authorized_keys`, including the forced agent command. The central server then reaches a normal shell. **Test Host** sends the agent command `ping`, and the shell replies:

```text
ping: usage error: Destination address required
```

That reply means the agent did not run. The same text appears when the key is present but not restricted.

On the remote host:

```bash
tailscale debug prefs | grep -i RunSSH
sudo cat /var/lib/skywarnplus-remote/.ssh/authorized_keys
```

- `RunSSH` true: turn Tailscale SSH off with `sudo tailscale set --ssh=false`. Tailscale networking stays up, and OpenSSH keeps port 22.
- The central key line must start with `command="/usr/libexec/skywarnplus-remote/agent",restrict`. If it does not, re-run `skywarnplus-remote-authorize` with the key from the central server.

A LAN address for the same host avoids Tailscale SSH, because Tailscale claims port 22 only on the Tailscale IP. If the LAN address works and the `100.x` address returns the `ping` error, Tailscale SSH is intercepting the connection.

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

DTMF **841–849** on a remote node describe active alerts **1–9** on the air, exactly as on a local node. The central server does the work (text-to-speech, choosing the alert) and plays the result back **only on the node that received the DTMF**.

### How it works

1. app_rpt runs `/usr/libexec/skywarnplus-remote/describe-request <node> <1-9>` (as `asterisk`) for the DTMF code. It only accepts a node number and an index, writes a small file into `/var/lib/skywarnplus-remote/requests`, and exits.
2. The central server keeps one `wait-request` call open to each remote host over the **existing SSH connection**, so nothing new is exposed: the remote host holds no credentials for the central server and the central server needs no open port. A request arrives in about a second.
3. The central server picks the Nth alert among those **active for that node's own areas** (its counties, or its GPS forecast zone), renders the audio, uploads it, and plays it with the node's `playback_mode`.

Alert numbers follow the dashboard order of active alerts, grouped by alert type (two Tornado Warnings count as one entry, as with the local `describe` command). Pressing the same code again within a few seconds is treated as one request, and requests that sat on the remote host for more than two minutes are ignored.

### Setup

DTMF setup is automatic when you install or upgrade `skywarnplus-ng-remote` and Asterisk is running: the package writes `/etc/asterisk/custom/rpt/skydescribe.conf` for every node in `rpt localnodes`. If Asterisk was not running, or you add a node later:

```bash
sudo skywarnplus-remote-dtmf-conf             # nodes from 'rpt localnodes'
sudo skywarnplus-remote-dtmf-conf --node 546054 --node 546055
sudo skywarnplus-remote-dtmf-conf --show      # print instead of writing
```

The tool replaces a `skydescribe.conf` only if it wrote it (or the central package's older version of it); otherwise it leaves the file alone unless you pass `--force`.

Then enable SkyDescribe for the node as you would on a local node (the ASL menu lists **skydescribe**), or include the template in the node's functions stanza:

The node number is part of each command, so the file always defines one `[functions-skydescribe-<node>](!)` template per node. Make each node's functions stanza inherit its own, for example `[functions-546054](functions-main,functions-skydescribe-546054)`.

- **One node on the host:** the file also defines the plain `[functions-skydescribe](!)` template, which is what the ASL menu uses, so either name works.
- **Several nodes on the host:** the plain name is **not** defined (it could not tell the nodes apart). If a host gains a second node and you re-run `skywarnplus-remote-dtmf-conf`, any stanza that inherited `functions-skydescribe` must be changed to its node's `functions-skydescribe-<node>` template and app_rpt reloaded. The tool prints a warning when it removes the plain template.

Reload app_rpt (`sudo asterisk -rx "module reload app_rpt.so"`) afterward. The central server needs **no configuration**: it listens on every host that has nodes, as long as `skydescribe.enabled` is true (the default).

> **Upgrade both sides.** The central server must be running a release that includes this feature, and each remote host needs the matching `skywarnplus-ng-remote`. A remote with an older agent keeps receiving alerts normally; the central log shows one warning (`its skywarnplus-ng-remote is too old for DTMF SkyDescribe`) and it checks that host again every ten minutes, so DTMF starts working soon after you upgrade the remote.

Voice alerts, retries, quiet-hours hold/release, tail messages, courtesy tones, and ID swaps all work automatically without extra dialplan rules.

---

## Troubleshooting

| Symptom | Cause & Fix |
|---------|-------------|
| `Permission denied (publickey)` | Run `skycontrol hosts pubkey` on central and execute the `sudo skywarnplus-remote-authorize '...'` command on the remote host. |
| `ping: usage error: Destination address required` | The remote shell ran `ping`, so the agent did not. Re-run `skywarnplus-remote-authorize` so the key is restricted to the agent, and turn Tailscale SSH off on the remote (`sudo tailscale set --ssh=false`). See [Tailscale](#tailscale). |
| `Unable to locate package skywarnplus-ng-remote` | Add the hardenedpenguin APT repository on the remote host, then `sudo apt update`. See [Debian install](debian.md#apt-repository). |
| `Host key verification failed` | Remote host was reinstalled or its SSH host key changed. Remove the stale entry from `<data_dir>/ssh/known_hosts` (typically `/var/lib/skywarnplus-ng/data/ssh/known_hosts`) and re-test. |
| `Node(s) [546054] are not hosted on uno` | `asterisk -rx "rpt localnodes"` on `uno` did not list `546054`. Verify `rpt.conf` and `systemctl status asterisk` on `uno`. |
| DTMF 841–849 does nothing on a remote node | 1) On the remote: `sudo -u asterisk /usr/libexec/skywarnplus-remote/describe-request <node> 1` should exit 0 and `sudo ls /var/lib/skywarnplus-remote/requests` (the directory is private to `skywarn` and `asterisk`) should show a file that disappears within seconds (if it stays, the central server is not collecting). 2) `skydescribe.conf` missing or not enabled for the node, or app_rpt not reloaded: re-run `sudo skywarnplus-remote-dtmf-conf`. 3) Central log says the remote agent is `too old`: upgrade `skywarnplus-ng-remote`. 4) Central log says `not a node configured on that host`: the node must be listed under `asterisk.nodes` with the right `host:`. |
| `describe-request: ... does not exist` | `/var/lib/skywarnplus-remote/requests` is missing; reinstall or upgrade `skywarnplus-ng-remote` (its install script creates it). |
| `destination ... is outside permitted tail_dir` | Update `tail_message_targets` / `targets` to use `/var/lib/skywarnplus-remote/{tail,tones,id}`, or allow your custom directory in root-owned `/etc/skywarnplus-remote/agent.conf` on the remote host. |
