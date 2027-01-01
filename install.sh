#!/usr/bin/env bash
# install.sh - Automated Raspberry Pi installer for pi-dualtnc
#
# Installs:
#   - Direwolf (1200 bd AX.25), Hamlib (rigctld), Python 3, ALSA utils
#   - Modem73 (latest official .deb for Pi arch, with automatic source-build fallback)
#   - DRA-45 CM119A udev rule (/etc/udev/rules.d/99-dra45.rules)
#   - Option B split-TX + flat-RX ALSA config (/etc/asound.conf)
#   - pi_dualtnc.py (/usr/local/bin/pi_dualtnc.py)
#   - Direwolf config (/etc/direwolf-dualtnc.conf)
#   - systemd services: rigctld-dra45, pi-dualtnc, direwolf-dualtnc, modem73-dualtnc

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

TARGET_USER="${SUDO_USER:-pi}"
CALLSIGN=""
ALSA_CARD=""
MODEM73_FROM_SOURCE=0
FORCE_CONFIG=0
SKIP_START=0

usage() {
    cat <<EOF
Usage: sudo ./install.sh [OPTIONS]

Options:
  --callsign CALL        Station callsign-SSID for Direwolf MYCALL (e.g. GM1YMI-1)
  --user USER            Linux user to run services as (default: \$SUDO_USER or 'pi')
  --alsa-card NAME       ALSA card name for DRA-45 (default: auto-detect or 'Device')
  --modem73-from-source  Build modem73 from GitHub source instead of using .deb release
  --force-config         Overwrite existing /etc/direwolf-dualtnc.conf and /etc/asound.conf
  --skip-start           Enable systemd services without starting them immediately
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --callsign)            CALLSIGN="$2"; shift 2 ;;
        --user)                TARGET_USER="$2"; shift 2 ;;
        --alsa-card)           ALSA_CARD="$2"; shift 2 ;;
        --modem73-from-source) MODEM73_FROM_SOURCE=1; shift ;;
        --force-config)        FORCE_CONFIG=1; shift ;;
        --skip-start)          SKIP_START=1; shift ;;
        -h|--help)             usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
    esac
done

if [[ "${EUID}" -ne 0 ]]; then
    echo "ERROR: Please run as root (e.g. sudo ./install.sh --callsign YOURCALL-1)" >&2
    exit 1
fi

if ! id "${TARGET_USER}" >/dev/null 2>&1; then
    echo "ERROR: User '${TARGET_USER}' does not exist. Pass --user <username>." >&2
    exit 1
fi

if [[ -z "${CALLSIGN}" && -t 0 ]]; then
    read -r -p "Enter your callsign-SSID for Direwolf MYCALL [N0CALL-1]: " CALLSIGN
fi
CALLSIGN="${CALLSIGN:-N0CALL-1}"
CALLSIGN="${CALLSIGN^^}"

log() {
    printf "\n==> %s\n" "$*"
}

backup_file() {
    local target="$1"
    if [[ -f "${target}" ]]; then
        local bak="${target}.bak.$(date +%Y%m%d-%H%M%S)"
        cp -a "${target}" "${bak}"
        echo "Backed up existing ${target} -> ${bak}"
    fi
}

# ---------------------------------------------------------------------------
# 1. Install base packages & Direwolf
# ---------------------------------------------------------------------------
log "Installing base packages (Direwolf, Hamlib rigctld, Python 3, ALSA utils)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
    direwolf \
    libhamlib-utils \
    python3 \
    alsa-utils \
    curl \
    git \
    jq \
    ca-certificates

# ---------------------------------------------------------------------------
# 2. Install Modem73 (.deb release first, automatic source-build fallback)
# ---------------------------------------------------------------------------
install_modem73_deb() {
    local arch
    arch="$(dpkg --print-architecture)"
    echo "Checking latest RFnexus/modem73 GitHub release for architecture '${arch}'..."

    local deb_url
    deb_url="$(
        curl -fsSL "https://api.github.com/repos/RFnexus/modem73/releases/latest" \
        | jq -r --arg arch "${arch}" \
            '.assets[]?.browser_download_url | select(test("_" + $arch + "\\.deb$|-" + $arch + "\\.deb$"))' \
        | head -n 1
    )" || true

    if [[ -z "${deb_url}" ]]; then
        echo "No matching .deb asset found for '${arch}'; will build from source."
        return 1
    fi

    local tmp_deb="/tmp/modem73_${arch}.deb"
    echo "Downloading ${deb_url}..."
    curl -fsSL -o "${tmp_deb}" "${deb_url}"
    apt-get install -y "${tmp_deb}"
    rm -f "${tmp_deb}"
    return 0
}

install_modem73_source() {
    log "Building modem73 from source (https://github.com/RFnexus/modem73)..."
    apt-get install -y \
        build-essential \
        g++ \
        libncurses-dev \
        libasound2-dev \
        libhamlib-dev \
        libhidapi-dev

    local build_dir="/usr/local/src/modem73"
    if [[ -d "${build_dir}/.git" ]]; then
        git -C "${build_dir}" pull --ff-only
    else
        rm -rf "${build_dir}"
        git clone --depth 1 https://github.com/RFnexus/modem73.git "${build_dir}"
    fi

    # Avoid OOM on low-RAM boards (e.g. Pi Zero 2 W)
    local mem_kb jobs
    mem_kb="$(awk '/MemTotal:/ {print $2}' /proc/meminfo)"
    if [[ "${mem_kb}" -lt 1500000 ]]; then
        jobs=1
    else
        jobs="$(nproc)"
    fi

    make -C "${build_dir}" -j"${jobs}"
    if make -C "${build_dir}" -n install >/dev/null 2>&1; then
        make -C "${build_dir}" install
    elif [[ -x "${build_dir}/modem73" ]]; then
        install -m 0755 "${build_dir}/modem73" /usr/local/bin/modem73
    else
        echo "ERROR: Built modem73 binary not found in ${build_dir}" >&2
        exit 1
    fi
}

log "Checking / installing modem73..."
if command -v modem73 >/dev/null 2>&1 && [[ "${MODEM73_FROM_SOURCE}" -eq 0 ]]; then
    echo "modem73 already installed at $(command -v modem73); skipping download."
else
    if [[ "${MODEM73_FROM_SOURCE}" -eq 1 ]]; then
        install_modem73_source
    else
        install_modem73_deb || install_modem73_source
    fi
fi

MODEM73_BIN="$(command -v modem73 || true)"
if [[ -z "${MODEM73_BIN}" ]]; then
    echo "ERROR: modem73 binary not found in PATH after installation." >&2
    exit 1
fi
echo "Using modem73 binary: ${MODEM73_BIN}"

# ---------------------------------------------------------------------------
# 3. DRA-45 CM119A udev rule & group membership
# ---------------------------------------------------------------------------
log "Installing DRA-45 udev rule and updating groups for '${TARGET_USER}'..."
install -m 0644 "${SCRIPT_DIR}/config/99-dra45.rules" /etc/udev/rules.d/99-dra45.rules
udevadm control --reload-rules
udevadm trigger
usermod -aG audio,dialout "${TARGET_USER}"

# ---------------------------------------------------------------------------
# 4. Option B ALSA split-TX + flat-RX configuration (/etc/asound.conf)
# ---------------------------------------------------------------------------
detect_dra45_alsa_card() {
    # Look for C-Media / USB PnP Sound Device in `aplay -l`
    local card
    card="$(
        aplay -l 2>/dev/null \
        | awk -F'[][]' '/USB PnP Sound Device|C-Media|CM108|CM119/ {
            split($1, a, ": ");
            split(a[2], b, " ");
            print b[1];
            exit
        }'
    )" || true
    echo "${card:-Device}"
}

if [[ -z "${ALSA_CARD}" ]]; then
    ALSA_CARD="$(detect_dra45_alsa_card)"
fi
echo "Configuring /etc/asound.conf for ALSA card '${ALSA_CARD}' (Option B split-TX)..."

if [[ ! -f /etc/asound.conf || "${FORCE_CONFIG}" -eq 1 ]]; then
    backup_file /etc/asound.conf
    sed "s|hw:Device,0|hw:${ALSA_CARD},0|g" "${SCRIPT_DIR}/config/asound.conf" > /etc/asound.conf
    chmod 0644 /etc/asound.conf
else
    echo "Keeping existing /etc/asound.conf (re-run with --force-config to overwrite)."
fi

# Disable CM119A +20 dB Auto Gain Control boost (prevents RX clipping) and set Speaker to 70%
amixer -c "${ALSA_CARD}" sset 'Auto Gain Control' off >/dev/null 2>&1 || true
amixer -c "${ALSA_CARD}" sset Speaker 70% unmute >/dev/null 2>&1 || true
alsactl store >/dev/null 2>&1 || true

# ---------------------------------------------------------------------------
# 5. Install pi_dualtnc.py and Direwolf config
# ---------------------------------------------------------------------------
log "Installing pi_dualtnc.py and /etc/direwolf-dualtnc.conf..."
install -m 0755 "${SCRIPT_DIR}/pi_dualtnc.py" /usr/local/bin/pi_dualtnc.py

if [[ ! -f /etc/direwolf-dualtnc.conf || "${FORCE_CONFIG}" -eq 1 ]]; then
    backup_file /etc/direwolf-dualtnc.conf
    sed "s|^MYCALL .*|MYCALL ${CALLSIGN}|" "${SCRIPT_DIR}/config/direwolf.conf" > /etc/direwolf-dualtnc.conf
    chmod 0644 /etc/direwolf-dualtnc.conf
else
    echo "Keeping existing /etc/direwolf-dualtnc.conf (re-run with --force-config to overwrite)."
fi

# ---------------------------------------------------------------------------
# 6. Install & enable systemd services
# ---------------------------------------------------------------------------
log "Installing systemd services for user '${TARGET_USER}'..."
RIGCTLD_BIN="$(command -v rigctld)"
DIREWOLF_BIN="$(command -v direwolf)"

install_unit() {
    local src="$1"
    local dst="/etc/systemd/system/$(basename "${src}")"
    sed \
        -e "s|^User=.*|User=${TARGET_USER}|g" \
        -e "s|/usr/bin/rigctld|${RIGCTLD_BIN}|g" \
        -e "s|/usr/bin/direwolf|${DIREWOLF_BIN}|g" \
        -e "s|/usr/local/bin/modem73|${MODEM73_BIN}|g" \
        -e "s|-c N0CALL|-c ${CALLSIGN}|g" \
        "${src}" > "${dst}"
    chmod 0644 "${dst}"
}

install_unit "${SCRIPT_DIR}/systemd/rigctld-dra45.service"
install_unit "${SCRIPT_DIR}/systemd/pi-dualtnc.service"
install_unit "${SCRIPT_DIR}/systemd/direwolf-dualtnc.service"
install_unit "${SCRIPT_DIR}/systemd/modem73-dualtnc.service"

systemctl daemon-reload
systemctl enable \
    rigctld-dra45.service \
    pi-dualtnc.service \
    direwolf-dualtnc.service \
    modem73-dualtnc.service

if [[ "${SKIP_START}" -eq 0 ]]; then
    log "Starting services..."
    systemctl restart rigctld-dra45.service pi-dualtnc.service direwolf-dualtnc.service modem73-dualtnc.service || true
fi

# ---------------------------------------------------------------------------
# 7. Summary & Next Steps
# ---------------------------------------------------------------------------
PI_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
PI_IP="${PI_IP:-<PI_IP>}"

cat <<EOF

========================================================================
pi-dualtnc installation complete!
========================================================================
  User:           ${TARGET_USER}
  Callsign:       ${CALLSIGN}
  ALSA Card:      hw:${ALSA_CARD},0  (devices: dra45_direwolf, dra45_modem73)
  DRA-45 PTT:     $(ls -l /dev/dra45-ptt 2>/dev/null || echo "/dev/dra45-ptt not detected yet (plug in DRA-45)")
  Modem73 binary: ${MODEM73_BIN}
  JNOS KISS TCP:  ${PI_IP}:8001  (Port 0 = Direwolf 1200bd, Port 1 = Modem73)

Remaining steps:
  1. Monitor Modem73 live anytime (attaches TUI to the running service):
       modem73 -A

  2. Calibrate DRA-45 pots (see README.md):
       - R12: Shared flat RX (FT-2600M Pin 2)
       - R16: Direwolf 1200bd TX (FT-2600M Pin 9 - start fully CCW!)
       - R14: Modem73 flat TX (FT-2600M Pin 3)

  3. On your separate JNOS host, install jnos/jnos_kiss_bridge.py +
     jnos/jnos-kiss-bridge.service pointed at --host ${PI_IP} --port 8001
     (creates persistent /dev/ttyTNC), then merge one of:
       - jnos/autoexec.nos.v20.snippet  (standard AX.25 v2.0)
       - jnos/autoexec.nos.v22.snippet  (AX.25 v2.2 optimized - untested)

  4. Check service logs anytime with:
       journalctl -u rigctld-dra45 -u pi-dualtnc -u direwolf-dualtnc -u modem73-dualtnc -f
========================================================================
EOF
