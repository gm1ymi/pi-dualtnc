# Raspberry Pi Dual-Mode KISS TNC (Modem73 + 1200 bd AX.25)

Dual-port KISS TNC built for a **Raspberry Pi + Masters Communications DRA-45 + Yaesu FT-2600M**, serving a **separate JNOS host** over standard TCP-KISS (`:8001`).

* **KISS Port 0 (`ax1200`)** → Direwolf 1200 bd Bell 202 AFSK (internal `127.0.0.1:8101`; pre-emphasized TX via FT-2600M Pin 9, flat RX via Pin 2 with `E+` twist compensation)
* **KISS Port 1 (`m73`)** → Modem73 OFDM / ROBUST / MFSK (internal `127.0.0.1:8102`; flat TX via FT-2600M Pin 3, flat RX via Pin 2)
* **PTT & Half-Duplex Safety** → `pi_dualtnc.py` arbitrates both KISS TX queues and a `rigctld`-compatible PTT proxy (`:4532` → real `rigctld` CM119A GPIO3 on `:4533`), preventing simultaneous TX stomp or premature unkey.

For a deep dive into the system diagrams, KISS multiplexing, PTT arbitration, and split-TX audio design, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## 1. Split-TX / Flat-RX Crossover Cable (DRA-45 DB-9M ↔ FT-2600M DB-9M)

**Do not use a straight-through DB-9 cable.** Both jacks are female and use incompatible pinouts. Build a 5-conductor shielded **DB-9 Male to DB-9 Male** cable:

| Signal | DRA-45 (DB-9F) | Direction | FT-2600M (DB-9F) | Used By / Notes |
| :--- | :---: | :---: | :---: | :--- |
| **Flat TX (Right)** | **Pin 1** (`R14`) | `───►` | **Pin 3** (9600 TX, ~800 mV) | **Modem73** (pure flat modulator) |
| **1200 TX (Left)** | **Pin 8** (`R16`) | `───►` | **Pin 9** (1200 TX, ~40 mV) | **Direwolf** (hardware FM pre-emphasis; start `R16` fully CCW!) |
| **PTT** | **Pin 3** (GPIO3) | `───►` | **Pin 7** (Ext PTT, GND=TX) | Shared via `rigctld` + `pi_dualtnc.py` |
| **Flat RX (Mono)** | **Pin 5** (`R12`) | `◄───` | **Pin 2** (9600 RX, ~600 mV) | Shared flat RX (`dra45_dsnoop`) |
| **Ground** | **Pin 6** (GND) | `────` | **Pin 5** (GND) | Tie shield to GND |

> **DRA-45 Jumper Check**
> * **`JU5` (Aux / Left TX to Pin 8)**: **MUST be installed!** Pin 8 is disconnected from the factory; without `JU5`, Direwolf (`R16`) transmits a dead carrier.
> * **`H1` & `H2`**: Jumpers installed across the **center two pins** (unless FL-10 filter modules are installed).
> * **`JU3` (COS) & `JU4` (CTCSS)**: **Remove** so squelch transitions cannot trigger CM119A HID volume-down events.
> * **L/R Verification**: Confirmed on DRA-45: `R14` / Pin 1 = Right (Modem73) and `R16` / Pin 8 (`JU5` on) = Left (Direwolf). If a board rev reverses L/R, swap the `ttable` rows in `config/asound.conf` instead of re-soldering.
>
> **FT-2600M Settings**
> * Menu **#18 (`PCKT`) → `MIC OFF`** (mutes hand mic on rear PTT).
> * Enable radio **TOT** (1–3 min) as a hardware failsafe.
> * Set TX power to **Low/Med (5–25 W)** for continuous OFDM duty cycle.

---

## 2. Raspberry Pi Installation

### Automated Install (Recommended)
Run the installer script on your Raspberry Pi to install **Direwolf**, **Hamlib (`rigctld`)**, **Modem73** (latest `.deb` release for your Pi architecture, with automatic source-build fallback), the DRA-45 `udev` rule, split-TX `/etc/asound.conf`, `pi_dualtnc.py`, `/etc/direwolf-dualtnc.conf`, and all four `systemd` services:

```bash
git clone https://github.com/gm1ymi/pi-dualtnc.git
cd pi-dualtnc
sudo ./install.sh --callsign YOURCALL-1
```

Useful installer flags:
* `--user <username>` — override the Linux user that runs the services (defaults to `$SUDO_USER`)
* `--alsa-card <name>` — override auto-detected DRA-45 ALSA card name (see `aplay -l`)
* `--modem73-from-source` — force compiling Modem73 from GitHub source
* `--force-config` — overwrite existing `/etc/asound.conf` and `/etc/direwolf-dualtnc.conf` (creating timestamped backups)
* `--skip-start` — enable services without starting them immediately

Modem73 is automatically configured via CLI flags in `modem73-dualtnc.service` (`--audio-backend alsa -d dra45_modem73 --rigctl 127.0.0.1:4532 --csma-mode sync --csma-band vhf --csma-preset relaxed --normal`). Using `--csma-mode sync` is critical on unsquelched flat FM discriminator audio (FT-2600M Pin 2), because idle FM hiss (~-13 dB) otherwise trips threshold CSMA (`-30 dB`) and blocks TX. You can attach the live TUI to the running service at any time without stopping it:
```bash
modem73 -A
```

### Manual Install (Alternative)
1. **Install prerequisites:**
   ```bash
   sudo apt update
   sudo apt install -y direwolf libhamlib-utils python3 alsa-utils
   ```
   Install `modem73` from [RFnexus/modem73](https://github.com/RFnexus/modem73) to `/usr/local/bin/modem73`.

2. **Install udev rule & ALSA split-TX config:**
   ```bash
   sudo cp config/99-dra45.rules /etc/udev/rules.d/
   sudo udevadm control --reload-rules && sudo udevadm trigger
   sudo usermod -aG audio $USER

   # Check your CM119A card name (`aplay -l`) and update "hw:Device,0" if needed
   sudo cp config/asound.conf /etc/asound.conf
   ```

3. **Install daemon & configs:**
   ```bash
   sudo install -m 0755 pi_dualtnc.py /usr/local/bin/pi_dualtnc.py
   sudo cp config/direwolf.conf /etc/direwolf-dualtnc.conf
   # Edit MYCALL in /etc/direwolf-dualtnc.conf
   ```

4. **Configure Modem73:**
   * Audio backend: **ALSA**, device **`dra45_modem73`** (Right TX → Pin 1/`R14`, Flat RX ← Pin 5/`R12`).
   * Internal KISS TCP port: **`8102`** (`--port 8102`).
   * PTT: **`rigctl`** pointing to **`127.0.0.1:4532`**, with **CSMA enabled**.

5. **Install & start systemd services** (update `User=pi` in the service files if your Pi username differs):
   ```bash
   sudo cp systemd/*.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now rigctld-dra45 pi-dualtnc direwolf-dualtnc modem73-dualtnc
   ```

---

## 3. Separate JNOS Host Setup (Persistent-PTY TCP-KISS Bridge)

Use `jnos/jnos_kiss_bridge.py` on the JNOS host to bridge the Raspberry Pi's dual-port KISS TCP socket (`:8001`) to a **persistent** local pseudo-terminal (`/dev/ttyTNC`), then attach both ports with JNOS's classic multi-port `asy` + `kiss` drivers.

> **Why `jnos_kiss_bridge.py` instead of `socat` or `winrpr`?**
> * `winrpr` has a single-connection limitation that breaks multi-port KISS.
> * Plain `socat` exits and creates a **new** `/dev/pts/N` whenever the Pi restarts, leaving JNOS attached to a dead/orphaned PTY fd until JNOS is restarted. `jnos_kiss_bridge.py` keeps `/dev/ttyTNC` permanently open and reconnects TCP transparently in the background.

1. Install `jnos_kiss_bridge.py` on the JNOS Linux host:
   ```bash
   sudo install -m 0755 jnos/jnos_kiss_bridge.py /usr/local/bin/jnos_kiss_bridge.py
   ```
2. Edit `jnos/jnos-kiss-bridge.service` and replace `192.168.1.50` with your Raspberry Pi's IP address, then install and start it:
   ```bash
   sudo cp jnos/jnos-kiss-bridge.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now jnos-kiss-bridge
   ```
3. Merge **one** of the two JNOS `autoexec.nos` snippets into your JNOS configuration:
   * **AX.25 v2.0 only (`jnos/autoexec.nos.v20.snippet`):** Standard v2.0 defaults (`4096 256 19200`, `paclen 236`, `maxframe 2`/`4`, no v2.2 extensions).
   * **AX.25 v2.2 optimized (`jnos/autoexec.nos.v22.snippet`):** Built for JNOS 2.0r compiled with `-DAX25_V22_Sep2017` (`SABME` modulo-128, `XID`, `Multi-SREJ`, >256 B I-fields).
     > **Disclaimer:** The AX.25 v2.2 settings in `jnos/autoexec.nos.v22.snippet` have **not been tested on-air yet** and are specifically optimized for JNOS 2.0r AX.25 v2.2 (`-DAX25_V22_Sep2017`) paired with Modem73's 512-byte normal OFDM frames.

   | Parameter | **AX.25 v2.0** (`v20.snippet`) | **AX.25 v2.2** (`v22.snippet`) |
   | :--- | :--- | :--- |
   | `attach asy` | `... ax1200 4096 256 19200` | `... ax1200 16384 256 115200` |
   | `attach kiss` | `attach kiss ax1200 1 m73` | `attach kiss ax1200 1 m73 480` |
   | Outbound version | `2.0` (default) | `ifconfig <if> ax25 version 2.2` *(auto-fallback to v2.0)* |
   | SREJ / XID | *(none)* | `ax25 srej multi` + `ax25 xid after` |
   | `m73` `mtu` / `paclen` | `256` / `236` | `480` / `480` *(fits 512 B OFDM frame)* |
   | `ax1200` / `m73` `maxframe` | `2` / `4` | `4` / `6` *(with `window 4096` on `m73`)* |
   | `m73` `irtt` | `12000` ms | `12000` ms |

### Optional: Restrict TCP-KISS Port `8001` to Your JNOS Host (`ufw`)
By default `pi-dualtnc` listens on `0.0.0.0:8001` while all internal backend ports (`8101`, `8102`, `8073`, `4532`, `4533`) stay bound to `127.0.0.1`. To restrict port `8001` on the Raspberry Pi so **only** your JNOS host can connect (replace `<JNOS_IP>` with your JNOS machine's LAN or VPN/Tailscale IP):

```bash
sudo apt install -y ufw
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow ssh
sudo ufw allow from <JNOS_IP> to any port 8001 proto tcp
sudo ufw enable
sudo ufw status verbose
```
*(Always allow `ssh` before running `ufw enable` on a headless Pi.)*

---

## 4. Potentiometer Calibration (`R12`, `R14`, `R16`)

1. **Disable CM119A Auto Gain Control** (removes the +20 dB mic boost that clips RX audio) and set Speaker to ~70% (`install.sh` does this automatically, or run manually):
   ```bash
   amixer -c Device sset 'Auto Gain Control' off
   amixer -c Device sset Speaker 70% unmute
   sudo alsactl store
   ```
2. **RX (`R12`)**: Receive a strong 1200 bd packet or open-squelch noise and adjust `R12` until Direwolf reports audio levels around **~50** and Modem73 sits cleanly in the green without clipping.
3. **Direwolf 1200 bd TX (`R16` → DRA-45 Pin 8 with `JU5` ON → FT-2600M Pin 9)**: Start `R16` **fully counter-clockwise**. Key a 3-second Left-channel test tone (or `direwolf -x a -c /etc/direwolf-dualtnc.conf` after stopping `direwolf-dualtnc`) and slowly advance `R16` clockwise while listening on a second receiver/SDR until 1200 bd AFSK reaches ~2.5–3.0 kHz clean deviation:
   ```bash
   (echo "T 1"; sleep 3; echo "T 0") | nc 127.0.0.1 4532 & speaker-test -D dra45_direwolf -c 1 -r 48000 -t sine -f 1200 -l 1; wait
   ```
4. **Modem73 Flat TX (`R14` → DRA-45 Pin 1 → FT-2600M Pin 3)**: Start `R14` low. Test with `dra45_modem73` (or a Modem73 TX frame) and advance `R14` until OFDM deviation stays cleanly linear below the FT-2600M FM limiter.

---

## 5. Verification Tests

Run the local mock integration test suite on any Linux host or Raspberry Pi:
```bash
python3 -m unittest discover -v
```

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE) for details.
