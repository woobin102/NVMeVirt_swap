#!/usr/bin/env bash
#
# One-shot swap-path latency breakdown for NVMeVirt.
# Implements SWAP_LATENCY_BREAKDOWN.md section 11.2 end-to-end:
#   detect device -> make it swap -> capture kernel + device traces
#   -> drive swap pressure -> parse.
#
# Prereqs (see SWAP_LATENCY_BREAKDOWN.md section 11.1):
#   - module built with CONFIG_NVMEVIRT_SSD and -DPERF_DEBUG, and LOADED
#     (insmod ./nvmev.ko memmap_start=8G memmap_size=4G cpus=7,8)
#   - bpftrace installed (sudo apt install bpftrace)
#
# Run:  sudo bash oneshot.sh
#
set -u

NV="${NV:-}"                         # NVMeVirt device; auto-detected if empty
WORKLOAD_GB="${WORKLOAD_GB:-2}"      # anonymous memory the workload allocates
MEM_HIGH="${MEM_HIGH:-512M}"         # cgroup soft limit -> forces swap-out
HOLD="${HOLD:-10}"                   # seconds to keep pressure after the walk
KLOG="${KLOG:-kernel.log}"
NVLOG="${NVLOG:-nvmev.log}"
DID_SWAPON=0

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo ">> $*"; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo bash oneshot.sh)"
lsmod | grep -q '^nvmev' || die "nvmev not loaded. insmod ./nvmev.ko memmap_start=8G memmap_size=4G cpus=7,8"
command -v bpftrace >/dev/null || die "bpftrace not installed (sudo apt install bpftrace)"

cleanup() {
    info "stopping captures"
    [ -n "${BPF:-}" ]   && kill -INT "$BPF"   2>/dev/null
    [ -n "${TRACE:-}" ] && kill -INT "$TRACE" 2>/dev/null
    wait 2>/dev/null
    if [ "$DID_SWAPON" -eq 1 ]; then
        info "swapoff $NV (cleanup)"
        swapoff "$NV" 2>/dev/null
    fi
}
trap cleanup EXIT INT TERM

# --- 1. find the NVMeVirt block device -------------------------------------
if [ -z "$NV" ]; then
    for d in /sys/block/nvme*n*; do
        [ -e "$d" ] || continue
        m=$(tr -d ' ' < "$d/device/model" 2>/dev/null)
        case "$m" in
            CSL_Virt_*|NVMeVirt_*) NV=/dev/$(basename "$d"); break ;;
        esac
    done
fi
[ -n "$NV" ] && [ -b "$NV" ] || die "no NVMeVirt device found (model CSL_Virt_*). Is it loaded?"
info "device: $NV (model=$(tr -d ' ' < /sys/block/$(basename "$NV")/device/model))"

# --- 2. make it swap (whole device, no partition needed) -------------------
if grep -q "^$NV " /proc/swaps; then
    info "$NV is already swap"
else
    info "mkswap + swapon $NV (high priority so the workload prefers it)"
    mkswap "$NV" >/dev/null || die "mkswap failed"
    swapon -p 100 "$NV"     || die "swapon failed"
    DID_SWAPON=1
fi

# --- 3. swap device major:minor for the bpftrace filter --------------------
read -r MAJ_HEX MIN_HEX < <(stat -c '%t %T' "$NV")
MAJ=$((16#$MAJ_HEX)); MIN=$((16#$MIN_HEX))
info "swap dev major=$MAJ minor=$MIN"

# --- 4. arm device-side ftrace + start both captures -----------------------
TR=/sys/kernel/debug/tracing
echo 65536 > "$TR/buffer_size_kb" 2>/dev/null
: > "$TR/trace"
echo 1 > "$TR/tracing_on"

info "starting kernel-side capture (bpftrace) -> $KLOG"
bpftrace tools/swap_kernel.bt "$MAJ" "$MIN" > "$KLOG" 2>/dev/null &
BPF=$!

info "starting device-side capture (trace_pipe) -> $NVLOG"
sh -c "cat $TR/trace_pipe | grep --line-buffered nvmev_lat > '$NVLOG'" &
TRACE=$!

sleep 1   # let probes attach

# --- 5. drive swap pressure inside a memory cgroup -------------------------
info "driving swap: ${WORKLOAD_GB}G alloc under MemoryHigh=$MEM_HIGH"
WPY=$(mktemp /tmp/swapwork.XXXXXX.py)
cat > "$WPY" <<PY
import time
buf = bytearray(${WORKLOAD_GB} * 1024 * 1024 * 1024)
for i in range(0, len(buf), 4096):
    buf[i] = (i >> 12) & 0xff
time.sleep(${HOLD})
PY
systemd-run --scope -p MemoryHigh="$MEM_HIGH" -- python3 "$WPY"
rm -f "$WPY"

# --- 6. stop + parse (cleanup trap also runs) ------------------------------
echo 0 > "$TR/tracing_on"
kill -INT "$BPF" "$TRACE" 2>/dev/null
wait 2>/dev/null
BPF=""; TRACE=""

NLINES=$(wc -l < "$NVLOG" 2>/dev/null || echo 0)
echo
info "captured $NLINES nvmev_lat lines -> $NVLOG"
if [ "${NLINES:-0}" -eq 0 ]; then
    echo "no device-side lines. checklist:"
    echo "  [ ] module built with CONFIG_NVMEVIRT_SSD (conv_ftl path) + -DPERF_DEBUG"
    echo "  [ ] the loaded nvmev.ko is that build (rmmod + insmod after rebuild)"
    echo "  [ ] workload actually swapped (check: swapon --show, /proc/swaps Used > 0)"
    exit 1
fi

echo
echo "===== NVMeVirt device-side FTL breakdown ====="
python3 tools/parse_nvmev.py "$NVLOG"
echo
echo "===== kernel-side stage histograms ====="
cat "$KLOG"
