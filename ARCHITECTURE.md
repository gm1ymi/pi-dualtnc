# Architecture — Raspberry Pi Dual-Mode KISS TNC (`pi-dualtnc`)

This document explains how **pi-dualtnc** allows **Direwolf** (legacy 1200 bd Bell 202 AX.25) and **Modem73** (high-speed OFDM / ROBUST / MFSK) to share a single half-duplex **Yaesu FT-2600M** transceiver through a **Masters Communications DRA-45**, presenting a unified **dual-port KISS TNC** over TCP to a **separate JNOS host**.

---

## 1. High-Level System Topology

```mermaid
flowchart TD
    subgraph JNOS["Separate JNOS Host"]
        JNOSCore["JNOS 2.0 / 2.0r<br/>Port 0: ax1200 (1200bd)<br/>Port 1: m73 (Modem73)"]
        PTY["/dev/ttyTNC (Persistent PTY)"]
        Bridge["jnos_kiss_bridge.py<br/>(jnos-kiss-bridge.service)"]
        JNOSCore <--> PTY <--> Bridge
    end

    subgraph PI["Raspberry Pi (Raspberry Pi OS Lite 64-bit, Pure ALSA)"]
        Mux["pi_dualtnc.py<br/>Dual-Port KISS Mux (0.0.0.0:8001)<br/>+ PTT Arbiter Proxy (127.0.0.1:4532)"]
        DW["Direwolf (1200bd Bell 202 E+)<br/>KISS: 127.0.0.1:8101"]
        M73["Modem73 (--headless, VHF CSMA)<br/>KISS: 127.0.0.1:8102 | Ctrl: 127.0.0.1:8073"]
        Rigctld["Hamlib rigctld (127.0.0.1:4533)<br/>Model 1 + CM108 PTT"]

        subgraph ALSA["ALSA Split-TX / Shared-RX (/etc/asound.conf, 48 kHz)"]
            DWPCM["dra45_direwolf<br/>TX: Left only | RX: dsnoop"]
            M73PCM["dra45_modem73<br/>TX: Right only | RX: dsnoop"]
            Dmix["dra45_dmix (Stereo Out)<br/>dra45_dsnoop (Mono In)"]
            DWPCM <--> Dmix
            M73PCM <--> Dmix
        end

        Mux <-->|"KISS Port 0 (:8101)"| DW
        Mux <-->|"KISS Port 1 (:8102)"| M73
        DW -->|"PTT RIG 2 (:4532)"| Mux
        M73 -->|"--rigctl (:4532)"| Mux
        Mux -->|"Arbitrated T 1 / T 0 (:4533)"| Rigctld
        DW <--> DWPCM
        M73 <--> M73PCM
    end

    subgraph HW["Radio Interface & Transceiver"]
        DRA["Masters Communications DRA-45 (CM119A)<br/>USB Audio + HID GPIO3 (/dev/dra45-ptt)<br/>Pots: R16 (Left TX), R14 (Right TX), R12 (RX)"]
        FT["Yaesu FT-2600M (Rear DB-9 DATA Jack)<br/>Pin 9: 1200 Pre-Emph TX | Pin 3: 9600 Flat TX<br/>Pin 2: 9600 Flat RX | Pin 7: Ext PTT"]
        DRA -->|"Pin 8 (R16) -> Pin 9 (1200 TX)"| FT
        DRA -->|"Pin 1 (R14) -> Pin 3 (9600 Flat TX)"| FT
        DRA -->|"Pin 3 (GPIO3) -> Pin 7 (PTT)"| FT
        FT -->|"Pin 2 (9600 Flat RX) -> Pin 5 (R12)"| DRA
    end

    Bridge <-->|"LAN / VPN TCP :8001<br/>Multi-Port KISS Stream"| Mux
    Dmix <-->|"USB Audio (hw:Device,0)"| DRA
    Rigctld -->|"HID GPIO3 (/dev/dra45-ptt)"| DRA
```

---

## 2. Multi-Port KISS Multiplexing & Data Flow

### Why `jnos_kiss_bridge.py` + `attach asy` + `attach kiss` (Instead of `winrpr` or `socat`)
JNOS's `winrpr` TCP-KISS driver has a single-connection limitation that prevents cleanly running multiple multiplexed KISS ports, while plain `socat` exits and creates a **new** `/dev/pts/N` whenever the Pi restarts—leaving JNOS attached to an orphaned PTY file descriptor. Instead, the separate JNOS host runs `jnos/jnos_kiss_bridge.py` (`jnos/jnos-kiss-bridge.service`), which keeps **one permanent raw PTY (`/dev/ttyTNC`)** open across Pi restarts while automatically reconnecting TCP (`<PI_IP>:8001`). JNOS then uses its mature multi-port `asy` + `kiss` drivers:

```text
attach asy ttyTNC - ax25 ax1200 16384 256 115200
attach kiss ax1200 1 m73 480
```

Every KISS frame carries a **command/port byte** immediately after the opening `FEND` (`0xC0`):
* **High nibble (`byte >> 4`)**: KISS Port number (`0` = `ax1200`, `1` = `m73`).
* **Low nibble (`byte & 0x0F`)**: Command (`0x00` = data frame; `0x01`–`0x05` = TNC parameters such as `TXDELAY`, `PERSIST`, `SLOTTIME`, `TXTAIL`).

### Frame Routing Inside `pi_dualtnc.py`
* **Outbound (JNOS → Radio):**
  1. `DualKissMultiplexer` parses the incoming KISS stream incrementally (`KissStreamParser`), handling arbitrary TCP chunk boundaries and `FESC`/`TFEND`/`TFESC` escaping.
  2. Frames tagged **Port `0`** are queued for **Direwolf (`127.0.0.1:8101`)** with both data (`0x00`) and KISS parameter commands (`0x01`–`0x05`) forwarded.
  3. Frames tagged **Port `1`** are re-tagged to Port `0` and queued for **Modem73 (`127.0.0.1:8102`)**. Legacy KISS parameter frames (`0x01`–`0x05`) are filtered out by default (`--forward-m73-params` overrides this) so JNOS's 1200-baud TNC parameter commands do not confuse Modem73.
* **Inbound (Radio → JNOS):**
  1. Both Direwolf and Modem73 listen continuously and concurrently to the FT-2600M's receiver audio.
  2. Any packet decoded by **Direwolf** is tagged **Port `0` (`0x00`)** and forwarded to connected JNOS client(s).
  3. Any packet decoded by **Modem73** is tagged **Port `1` (`0x10`)** and forwarded to connected JNOS client(s).
  4. JNOS's `kiss_recv()` demultiplexes the high nibble and delivers the AX.25 frame to `ax1200` or `m73` transparently.

---

## 3. Half-Duplex PTT Arbitration & Collision Prevention

### The Half-Duplex Blind Spot
On a simplex FM transceiver like the FT-2600M, **transmitting mutes the receiver**. If Direwolf and Modem73 shared a radio independently using only audio CSMA/DCD:
* While Direwolf is transmitting, the FT-2600M receiver is silent → Modem73's audio CSMA sees an "idle" channel and could key up directly on top of Direwolf (or issue `T 0` and truncate Direwolf mid-packet).
* The exact same hazard exists in reverse when Modem73 is transmitting.

### Two-Layer Mutual Exclusion in `pi_dualtnc.py`

```mermaid
sequenceDiagram
    participant JNOS as JNOS (jnos_kiss_bridge :8001)
    participant Arb as pi_dualtnc.py (Mux + PTT :4532)
    participant DW as Direwolf (:8101)
    participant M73 as Modem73 (:8102)
    participant Rig as rigctld (:4533 -> DRA-45)

    JNOS->>Arb: KISS Port 0 frame (ax1200)
    JNOS->>Arb: KISS Port 1 frame (m73)
    Arb->>DW: Forward Port 0 frame (sets TX lease)
    Note over Arb,M73: Port 1 frame held in queue while Port 0 active
    DW->>Arb: T 1 (Key PTT)
    Arb->>Rig: T 1 (CM119A GPIO3 HIGH)
    Rig-->>Arb: RPRT 0
    Arb-->>DW: RPRT 0 (PTT owner = Direwolf)
    Note over DW,Rig: Direwolf transmits 1200bd AFSK on Left TX (Pin 9)
    DW->>Arb: T 0 (Release PTT)
    Arb->>Rig: T 0 (CM119A GPIO3 LOW)
    Rig-->>Arb: RPRT 0
    Arb-->>DW: RPRT 0 (starts 0.30s turnaround guard)
    Note over Arb: Wait 0.30s RX turnaround guard
    Arb->>M73: Forward queued Port 1 frame
    M73->>Arb: T 1 (Key PTT)
    Arb->>Rig: T 1 (CM119A GPIO3 HIGH)
    Note over M73,Rig: Modem73 transmits OFDM on Right TX (Pin 3)
    M73->>Arb: T 0 (Release PTT)
    Arb->>Rig: T 0 (CM119A GPIO3 LOW)
```

1. **Layer 1 — KISS TX Queue Gating (`DualKissMultiplexer._run_backend_tx`):**
   * When a KISS data frame is dispatched to one modem, the arbiter reserves a brief TX lease (`--tx-lease`, default `0.60 s`).
   * While PTT is held by either modem—or during the post-TX turnaround guard (`--tx-guard`, default `0.30 s`)—outbound data frames for the other modem remain buffered in memory rather than being handed to the idle modem.
2. **Layer 2 — `rigctld`-Compatible PTT Proxy (`PttArbiter` on `127.0.0.1:4532`):**
   * Both Direwolf (`PTT RIG 2 localhost:4532`) and Modem73 (`--rigctl 127.0.0.1:4532`) connect to `pi_dualtnc.py` instead of touching `/dev/dra45-ptt` directly.
   * All non-PTT Hamlib handshake/query commands (`\dump_state`, `\chk_vfo`, `+`-prefixed extended commands, and multi-line replies like `s` / `m`) are proxied verbatim to the real `rigctld` on `127.0.0.1:4533`, guaranteeing fast startup across Hamlib 4.5/4.6+ versions.
   * PTT commands (`T 1`, `T 0`, `t`) are intercepted by an `asyncio.Lock` tracking **per-client ownership**:
     * A non-owner's `T 0` is safely acknowledged (`RPRT 0`) without dropping hardware PTT.
     * A second client's `T 1` blocks until the active owner releases PTT and the `0.30 s` guard time elapses.

### Triple-Layer Stuck-TX Failsafe
1. **Disconnect & Software TOT (`pi_dualtnc.py`):** If a modem process crashes while holding PTT, the proxy's `finally:` handler immediately sends `T 0` to `rigctld`. If a modem stays keyed longer than `--tot` (default `45 s`), the software watchdog forces PTT off.
2. **DRA-45 Hardware Heartbeat:** The DRA-45's onboard heartbeat monitor protects against USB/host hangs.
3. **FT-2600M Radio TOT:** The transceiver's internal 1–3 minute Time-Out Timer acts as a final RF backstop.

---

## 4. Audio Architecture (Hardware Split-TX + Flat Shared RX)

### Why Split-TX Instead of Single-Wire Flat Audio?
* **Modem73 (OFDM)** needs **flat baseband audio** (no FM pre-emphasis tilt or mic limiter clipping) across its 2400 Hz passband to sustain higher QAM constellations.
* **Direwolf (1200 bd Bell 202)** outputs equal-amplitude (0 dB twist) 1200/2200 Hz tones with no built-in TX pre-emphasis option; feeding flat 1200 bd AFSK into a flat modulator hurts compatibility with legacy de-emphasized hardware TNCs.
* **Hardware split-TX solves both with zero software EQ** by exploiting the DRA-45's dual independent TX amplifiers (`R16` Left, `R14` Right) and the FT-2600M's simultaneous DB-9 TX inputs (Pin 9 pre-emphasized, Pin 3 flat):

```mermaid
flowchart LR
    subgraph ALSA_TX["ALSA Stereo Playback (48 kHz)"]
        DW_TX["Direwolf Mono TX"] --> RouteL["dra45_tx_left<br/>ttable: ch0 -> Left (1.0), Right (0.0)"]
        M73_TX["Modem73 Mono TX"] --> RouteR["dra45_tx_right<br/>ttable: ch0 -> Left (0.0), Right (1.0)"]
        RouteL --> Dmix["dra45_dmix (hw:Device,0)"]
        RouteR --> Dmix
    end

    subgraph DRA_FT_TX["DRA-45 -> FT-2600M TX"]
        Dmix -->|"CM119A Left DAC"| R16["DRA-45 Pin 8 (Pot R16)"] -->|"40 mV pre-emph"| P9["FT-2600M Pin 9 (1200 TX)"]
        Dmix -->|"CM119A Right DAC"| R14["DRA-45 Pin 1 (Pot R14)"] -->|"800 mV flat"| P3["FT-2600M Pin 3 (9600 TX)"]
    end

    subgraph RX_PATH["Shared Flat RX Path"]
        P2["FT-2600M Pin 2 (9600 Flat RX, 600 mV)"] --> R12["DRA-45 Pin 5 (Pot R12)"]
        R12 -->|"CM119A Mono ADC"| Dsnoop["dra45_dsnoop (hw:Device,0, 48 kHz)"]
        Dsnoop --> DW_RX["Direwolf (MODEM 1200 E+ twist slicers)"]
        Dsnoop --> M73_RX["Modem73 (Flat OFDM / RDM / MFSK)"]
    end
```

### Hardware & OS Design Notes
* **Pure ALSA on Raspberry Pi OS Lite:** Using Lite avoids Desktop PipeWire/PulseAudio grabbing `hw:Device,0` exclusively, letting `dra45_dmix` + `dra45_dsnoop` share the CM119A deterministically at 48 kHz.
* **Independent Deviation Pots:** `R16` sets Direwolf's 1200 bd deviation (~2.5–3 kHz) into Pin 9 independently of `R14` setting Modem73's linear OFDM drive into Pin 3. Because the PTT arbiter allows only one transmitter at a time, the idle channel outputs digital silence.
* **Flat RX Sharing & CSMA Mode:** Direwolf's `MODEM 1200 1200:2200 E+` multi-slicer demodulator natively compensates for the approx. +5.3 dB mark/space pre-emphasis twist present on flat discriminator RX (Pin 2), while Modem73 receives clean unfiltered discriminator audio. Because FT-2600M Pin 2 is **unsquelched**, an idle channel produces loud FM discriminator hiss (around -13 dB), which exceeds Modem73's default `-30 dB` energy threshold; `modem73-dualtnc.service` therefore runs with **`--csma-mode sync`** (busy only when a real modem signal is detected, never blocked by idle FM hiss).
* **DRA-45 Jumpers & Mixer:** **`JU5` must be installed** to route Aux/Left TX audio (`R16`) to DB-9 Pin 8 (it is open from the factory). `H1`/`H2` center pins must be jumpered (when no FL-10 filters are fitted), **`JU3`/`JU4` must be removed** (CM119A COS/CTCSS pins map to USB HID volume buttons), and CM119A `'Auto Gain Control'` should be set **`off`** to avoid +20 dB RX clipping.

---

## 5. Network Port Map & Security Boundary

| Port | Bind Address | Service | Purpose |
| :---: | :--- | :--- | :--- |
| **`8001/tcp`** | `0.0.0.0` | `pi-dualtnc.service` | **External** dual-port KISS TCP interface for the separate JNOS host (optionally restricted to `<JNOS_IP>` via `ufw`). |
| **`8101/tcp`** | `127.0.0.1` | `direwolf-dualtnc.service` | Internal KISS backend for Direwolf (mapped to KISS Port `0`). |
| **`8102/tcp`** | `127.0.0.1` | `modem73-dualtnc.service` | Internal KISS backend for Modem73 (mapped to KISS Port `1`). |
| **`8073/tcp`** | `127.0.0.1` | `modem73-dualtnc.service` | Local Modem73 JSON control port (used by `modem73 -A` over SSH for live TUI attach). |
| **`4532/tcp`** | `127.0.0.1` | `pi-dualtnc.service` | Internal `rigctld`-compatible PTT arbiter proxy consumed by Direwolf and Modem73. |
| **`4533/tcp`** | `127.0.0.1` | `rigctld-dra45.service` | Internal Hamlib `rigctld` daemon driving `/dev/dra45-ptt` (CM119A GPIO3). |

---

## 6. JNOS AX.25 v2.0 vs. AX.25 v2.2 Considerations

Because KISS is a transparent byte-framing layer, `pi-dualtnc` carries **both AX.25 v2.0 and AX.25 v2.2** frames without modification:

* **AX.25 v2.0 (`jnos/autoexec.nos.v20.snippet`):** Standard `4096 256 19200` PTY, `mtu 256` / `paclen 236` on both ports, `maxframe 2` (`ax1200`) / `4` (`m73`).
* **AX.25 v2.2 (`jnos/autoexec.nos.v22.snippet`, untested on-air):** Targets JNOS 2.0r compiled with `-DAX25_V22_Sep2017`:
  * Opts into outbound v2.2 per interface (`ifconfig <if> ax25 version 2.2`, `srej multi`, `xid after`), with automatic `SABME` → `SABM` fallback for legacy v2.0 peers.
  * Raises the shared PTY ring buffer to `16384` and passes `480` as the 5th MTU argument to `attach kiss ax1200 1 m73 480` (taking advantage of JNOS's dynamic `SLIP_ALLOC` RX mbuf chaining in `slip.c`).
  * Matches `m73` `paclen 480` to Modem73's **512-byte** normal OFDM payload (leaving room for the ~17-byte AX.25 v2.2 modulo-128 header) and raises `window 4096`.
* **OFDM Turnaround Timing (`irtt`):** Both snippets set `ifconfig m73 ax25 irtt 12000` (12 seconds) because a single Modem73 QPSK 1/2 frame takes ~2.6 s on air—an overly short `T1` timer would cause JNOS to retransmit while the remote station's ACK is still in flight.

---

## 7. Service Lifecycle & Resilience

```mermaid
flowchart LR
    Udev["99-dra45.rules<br/>(/dev/dra45-ptt)"] --> Rig["rigctld-dra45.service<br/>(:4533)"]
    Rig --> Dual["pi-dualtnc.service<br/>(:8001, :4532)"]
    Dual --> DW["direwolf-dualtnc.service<br/>(:8101)"]
    Dual --> M73["modem73-dualtnc.service<br/>(:8102, :8073)"]
```

* **Backend Reconnects:** If `direwolf-dualtnc` or `modem73-dualtnc` restarts, `pi_dualtnc.py` automatically reconnects every 2 seconds without dropping the JNOS TCP session on `:8001`.
* **JNOS Reconnects:** On the separate JNOS host, `jnos-kiss-bridge.service` runs `jnos_kiss_bridge.py` with TCP keepalives (`keepidle=15, keepintvl=5, keepcnt=3`), keeping `/dev/ttyTNC` permanently open so transient LAN blips or Pi restarts recover automatically without restarting JNOS.
* **Live Operations:** Attach to Modem73's TUI without interrupting the service via `modem73 -A`, and inspect the full stack logs via:
  ```bash
  journalctl -u rigctld-dra45 -u pi-dualtnc -u direwolf-dualtnc -u modem73-dualtnc -f
  ```
