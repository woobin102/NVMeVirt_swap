# Swap-Path Latency Breakdown with NVMeVirt

End-to-end methodology for decomposing the latency of a Linux swap I/O when
the swap device is backed by NVMeVirt. Combines kernel-side tracepoints with
device-side per-request timestamps inside NVMeVirt, joined on `(qid, cid)`.

---

## 1. Goal

For each swap I/O, attribute the wall-clock latency to a fixed set of stages:

```
swap entry -> page reclaim -> bio build -> block layer ->
NVMe driver -> doorbell -> NVMeVirt dispatch ->
[FTL service time: fw + WB + LUN wait + NAND + channel + PCIe + GC] ->
CQE post -> IRQ delivery -> end_swap_bio -> mm wake-up
```

The FTL service time is itself decomposed into resource components emitted by
NVMeVirt.

---

## 2. How deeply does NVMeVirt model each stage?

NVMeVirt is an analytical timing simulator for one SSD model. The stages above
the NVMe driver are real Linux; the stages inside a real controller are either
constants or absent.

### Stages NOT modeled by NVMeVirt (measure on the kernel side)

| Stage                                              | Where it runs |
|----------------------------------------------------|---------------|
| Page reclaim (`shrink_*`, LRU scan, `try_to_unmap`)| Host kernel   |
| Swap slot allocation (`get_swap_page`)             | Host kernel   |
| `swap_readpage` / `swap_writepage` entry           | Host kernel   |
| Block layer (`blk_mq_*`, plugging, merging)        | Host kernel   |
| NVMe driver (`nvme_setup_cmd`, doorbell write)     | Host kernel   |
| MMIO doorbell trap (only in VM setups)             | KVM           |
| `end_swap_bio_*`, page-up, scheduler wakeup        | Host kernel   |

### Stages modeled by NVMeVirt (device side)

| Stage                                  | Depth                                                       | File:line                                    |
|----------------------------------------|-------------------------------------------------------------|----------------------------------------------|
| SQE pickup / dispatch                  | Real CPU cost only (runs on host)                           | `io.c:441`                                   |
| Firmware command processing            | Analytical constants `fw_rd_lat`, `fw_4kb_rd_lat`, `fw_wbuf_lat0/1` | `ssd.c:117-127`, `conv_ftl.c:867-871` |
| L2P (page-table) lookup                | **Not modeled** -- array deref, 0 ns charged                | `conv_ftl.c:25` (`get_maptbl_ent`)           |
| Address calc / write-pointer rotation  | **Not modeled** -- pure bookkeeping, 0 ns                   | `advance_write_pointer`                      |
| Write buffer admission + deferred release | Analytical `ssd_advance_write_buffer` + `schedule_internal_operation` | `ssd.c:349`, `conv_ftl.c:965, 1007` |
| LUN-level queueing                     | Yes -- `max(next_lun_avail_time, cmd_stime)`                | `ssd.c:392, 422, 435`                        |
| Plane-level parallelism                | **Not modeled**                                             | -                                            |
| NAND tR (cell-type aware LSB/MSB/CSB)  | Yes                                                         | `ssd.c:111-116, 394-398`                     |
| NAND tPROG (one-shot TLC)              | Yes                                                         | `ssd.c:117, 428`                             |
| NAND tBERS                             | Yes, but `NAND_ERASE_LATENCY = 0` in every preset -- silently undercounts | `ssd_config.h:96, 151, 216`        |
| Suspend / cache mode                   | **Not modeled**                                             | -                                            |
| Channel transfer + bandwidth contention| Credit-bucket time-wheel                                    | `channel_model.c`                            |
| PCIe transfer + contention             | Same model, separate instance                               | `ssd.c:286, 336-340`                         |
| Foreground GC interference             | Yes -- GC pushes `next_lun_avail_time`, host waits behind it| `conv_ftl.c:104, 815-820`                    |
| Background GC                          | **Not modeled** (dead `should_gc`, dead `gc_endtime`)       | -                                            |
| Read retry / ECC escalation / disturb  | **Not modeled**                                             | -                                            |
| Wear leveling / bad-block remap        | **Not modeled**                                             | -                                            |
| CQE post -> IRQ injection              | Real CPU cost; `cq_filled - target` is delivery slack       | `io.c:618-688`                               |

---

## 3. Device-side timestamps already in NVMeVirt

Each in-flight request carries six timestamps in `struct nvmev_io_work`
(`nvmev.h:172-199`). They are stamped at known points in `io.c`:

| Field             | Stamped at                       | Meaning                                                    |
|-------------------|----------------------------------|------------------------------------------------------------|
| `nsecs_start`     | `__nvmev_proc_io` (`io.c:444`)   | NVMeVirt observed the SQE                                  |
| `nsecs_enqueue`   | `__enqueue_io_req` (`io.c:341`)  | FTL finished modeling, work inserted into worker queue     |
| `nsecs_target`    | `ret.nsecs_target` (`io.c:342`)  | FTL's modeled completion deadline                          |
| `nsecs_copy_start`| worker thread (`io.c:636`)       | data copy (host buffer <-> guest PRP (Physical Region Page)) began                |
| `nsecs_copy_done` | worker thread (`io.c:659`)       | data copy finished                                         |
| `nsecs_cq_filled` | worker thread (`io.c:682`)       | CQE written, IRQ about to be injected                      |

With `PERF_DEBUG`, the worker already emits a per-request `trace_printk`
(`io.c:683-688`). `w->command_id` is already populated at `io.c:339` -- it is
the NVMe CID, which makes `(qid, cid)` a clean join key against the kernel
NVMe tracepoints.

---

## 4. The FTL timing model in one paragraph

Every operation funnels through `ssd_advance_nand` (`ssd.c:362-454`).
The line `nand_stime = max(lun->next_lun_avail_time, cmd_stime);` is the
entire LUN-level queueing model. NAND tR / tPROG / tBERS is then added to
`nand_stime`; data transfer goes through `chmodel_request` against the
per-channel credit-bucket time-wheel (`channel_model.c`); reads can
overlap PCIe via `ssd_advance_pcie`. Writes additionally pass through the
write buffer (`ssd_advance_write_buffer`) and, with early completion
(default), the command completes at the WB finish time while NAND program
is staged behind a `schedule_internal_operation`. GC and host I/O share
the same `next_lun_avail_time` and `chmodel_request` credits, so GC
interference appears automatically as LUN wait time for the next host
op.

---

## 5. The breakdown formula

After collecting timestamps from both sides and joining on `(qid, cid)`:

```
swap latency =
   (t_bio_q          - t_swap_in)        // page reclaim + bio build
 + (t_rq_issue       - t_bio_q)          // block layer queue
 + (t_nvme_setup     - t_rq_issue)       // blk-mq -> NVMe driver
 + (t_doorbell       - t_nvme_setup)     // SQE build + doorbell write
 + (nsecs_start      - t_doorbell)       // NVMeVirt dispatch latency
 + fw                                    \
 + wb                                     |
 + lun_wait_host                          |
 + lun_wait_gc                            |- FTL service time
 + nand                                   |  (resource time, NOT serial)
 + channel                                |
 + pcie                                  /
 + (nsecs_cq_filled  - nsecs_target)     // NVMeVirt delivery slack
 + (t_nvme_complete  - nsecs_cq_filled)  // IRQ injection
 + (t_swap_done      - t_nvme_complete)  // end_swap_bio + mm wake-up
```

`nsecs_start` and `nsecs_cq_filled` come from the NVMeVirt `trace_printk`.
The FTL service components require the plumbing in section 6.

The components `fw + wb + lun + nand + channel + pcie` sum to the
**resource time** consumed; they will **exceed** `nsecs_target -
nsecs_start` because reads fan out across LUNs/channels with a `max`.
The critical path of the device is `nsecs_target - nsecs_start`. Report
both, and label them.

---

## 6. Patching NVMeVirt for FTL component breakdown

Add a per-request accumulator that captures where the modeled time goes.

### 6.1 New struct (in `nvmev.h`)

```c
struct lat_breakdown {
    uint64_t fw;            /* firmware command latency                    */
    uint64_t wb;            /* write buffer admission                      */
    uint64_t lun_wait_host; /* LUN queueing behind another host I/O        */
    uint64_t lun_wait_gc;   /* LUN queueing behind GC                      */
    uint64_t nand;          /* sum of pg_rd_lat / pg_wr_lat / blk_er_lat   */
    uint64_t channel;       /* sum of channel xfer time                    */
    uint64_t pcie;          /* sum of PCIe xfer time                       */
    uint64_t gc_inline;     /* GC NAND ops triggered by this host write    */
};
```

Add `struct lat_breakdown lat;` to both `struct nvmev_io_work` and
`struct nvmev_result`.

### 6.2 Expose components from `ssd_advance_nand` (`ssd.c:362`)

Change the signature to also fill an output struct:

```c
struct nand_lat_parts {
    uint64_t lun_wait;
    uint64_t nand;
    uint64_t channel;
    uint64_t pcie;
    int      wait_was_gc;
};

uint64_t ssd_advance_nand(struct ssd *ssd, struct nand_cmd *ncmd,
                          struct nand_lat_parts *out);
```

Inside the function, compute:

```c
uint64_t wait = (lun->next_lun_avail_time > cmd_stime)
              ? (lun->next_lun_avail_time - cmd_stime) : 0;
out->lun_wait    = wait;
out->wait_was_gc = (wait > 0) && (lun->last_io_type == GC_IO);
/* fill out->nand, out->channel, out->pcie inside each opcode branch */
```

Add `enum nand_io_type last_io_type;` to `struct nand_lun` (`ssd.h`) and
set it at the end of every `ssd_advance_nand` call.

### 6.3 Accumulate in `conv_read` / `conv_write` (`conv_ftl.c`)

```c
struct lat_breakdown lat = {0};
lat.fw = (LBA_TO_BYTE(nr_lba) <= KB(4)*nr_parts)
       ? spp->fw_4kb_rd_lat : spp->fw_rd_lat;

for (... per NAND cmd ...) {
    struct nand_lat_parts p;
    nsecs_completed = ssd_advance_nand(conv_ftl->ssd, &srd, &p);
    if (p.wait_was_gc) lat.lun_wait_gc   += p.lun_wait;
    else               lat.lun_wait_host += p.lun_wait;
    lat.nand    += p.nand;
    lat.channel += p.channel;
    lat.pcie    += p.pcie;
    nsecs_latest = max(nsecs_completed, nsecs_latest);
}
ret->lat = lat;
ret->nsecs_target = nsecs_latest;
```

For `conv_write`, also set `lat.wb = nsecs_xfer_completed - req->nsecs_start;`.

### 6.4 Carry through `__enqueue_io_req` (`io.c:317`)

```c
w->lat = ret->lat;
```

### 6.5 Emit in the trace line (`io.c:683`)

Extend the existing `PERF_DEBUG` `trace_printk` to include `qid`, `cid`,
and the breakdown fields:

```c
trace_printk("nvmev_lat qid=%d cid=%u start=%llu "
             "fw=%llu wb=%llu lun_h=%llu lun_gc=%llu "
             "nand=%llu chan=%llu pcie=%llu gc=%llu "
             "target=%llu cq_filled=%llu\n",
             w->sqid, w->command_id, w->nsecs_start,
             w->lat.fw, w->lat.wb, w->lat.lun_wait_host, w->lat.lun_wait_gc,
             w->lat.nand, w->lat.channel, w->lat.pcie, w->lat.gc_inline,
             w->nsecs_target - w->nsecs_start,
             w->nsecs_cq_filled - w->nsecs_start);
```

### 6.6 Enable `PERF_DEBUG`

In `Makefile.local`:

```make
ccflags-y += -DPERF_DEBUG
```

---

## 7. Kernel-side stamps

| Tag                | Probe                                          | Stage end                  |
|--------------------|------------------------------------------------|----------------------------|
| `t_swap_in`        | kprobe `swap_readpage` / `swap_writepage`      | swap entry                 |
| `t_bio_q`          | tracepoint `block:block_bio_queue`             | reclaim -> block           |
| `t_rq_issue`       | tracepoint `block:block_rq_issue`              | plug -> dispatch           |
| `t_nvme_setup`     | tracepoint `nvme:nvme_setup_cmd` (gives qid,cid)| NVMe driver build         |
| `t_doorbell`       | kretprobe on `nvme_submit_cmd`                 | doorbell written           |
| `t_nvme_complete`  | tracepoint `nvme:nvme_complete_rq`             | IRQ-side completion        |
| `t_swap_done`      | kprobe `end_swap_bio_read` / `end_swap_bio_write`| return to mm             |

Drive these with one bpftrace script keyed by `qid|cid`. For tracepoints
that only expose a `struct request *`, derive `qid = req->mq_hctx->queue_num`
and `cid = req->tag`. Filter to swap I/O only via the swap device's
`major:minor`, or via `bio->bi_opf & REQ_SWAP`.

---

## 8. Required configuration before running

1. **Set a non-zero erase latency.** Override `NAND_ERASE_LATENCY` in the
   active `ssd_config.h` preset to a realistic value (TLC: ~3-15 ms).
   Otherwise GC interference is silently understated.

2. **Pin the NVMeVirt threads.** Use the `cpus=` module parameter when
   loading nvmev, and add the same cores to `isolcpus=` in the kernel
   command line. If `cq_filled - target` is large or noisy, the host
   scheduler is interfering and your numbers are contaminated.

3. **Decide on a workload.** For controlled swap pressure prefer a memory
   cgroup with a low `memory.high`; for natural pressure run a memory-hungry
   workload (e.g. `stress-ng --vm`) while the cgroup or system swap is
   pointed at NVMeVirt.

---

## 9. Caveats to bake into the methodology

- **Resource time vs. critical path.** `fw + wb + lun + nand + channel +
  pcie` is resource time consumed, not a stacked timeline. Reads fan out
  across LUNs/channels and the device returns `max` of the branches. The
  critical path is `nsecs_target - nsecs_start`. Report both.

- **No background GC.** NVMeVirt only triggers GC when host writes drain
  the write-credit reserve (`should_gc_high`, threshold 2 free lines).
  Idle phases do not reclaim. Under bursty swap workloads this produces
  fat GC tails that a real device would not show. Either add background
  GC, or disclose this in the methodology.

- **L2P lookup and address calculation are 0 ns** in the model. If a
  paper argues they matter, add explicit knobs (`fw_l2p_lookup_lat`,
  `fw_addr_calc_lat`) and charge them per LPN in the `conv_read` /
  `conv_write` loops.

- **`cq_filled - target` is delivery slack.** It is real CPU cost of the
  worker kthread, not a modeled component. Large values mean the harness
  is the bottleneck, not the device.

- **REQ_SWAP filter is required.** Without it, journal/FS I/O contaminates
  the trace.

---

## 10. Files touched by the patch

| File                | Change                                                            |
|---------------------|-------------------------------------------------------------------|
| `Makefile.local`    | `ccflags-y += -DPERF_DEBUG`                                       |
| `nvmev.h`           | add `struct lat_breakdown`; add `lat` to `nvmev_io_work` and `nvmev_result` |
| `ssd.h`             | add `last_io_type` to `struct nand_lun`; add `struct nand_lat_parts` and `ssd_advance_nand_lat()` prototype |
| `ssd.c`             | new `ssd_advance_nand_lat()` filling `nand_lat_parts`; `ssd_advance_nand()` kept as wrapper |
| `conv_ftl.c`        | accumulate `lat` in `conv_read` / `conv_write` via `ssd_advance_nand_lat`; pass to `ret` |
| `io.c`              | copy `ret->lat` into `w->lat` in `__enqueue_io_req`; extend `trace_printk` |
| `tools/swap_kernel.bt` | bpftrace probes for kernel-side stage histograms                |
| `tools/parse_nvmev.py` | parser/summarizer for `nvmev_lat` lines                         |
| `ssd_config.h` (selected preset) | non-zero `NAND_ERASE_LATENCY` (optional but recommended) |

---

## 11. Running the breakdown end-to-end

### 11.1 Prerequisites

- Build the module with the CONV target (`CONFIG_NVMEVIRT_SSD := y` in
  `Kbuild`) and load it.
- Make NVMeVirt the swap device: `mkswap /dev/nvmeXnX && swapon /dev/nvmeXnX`.
- Confirm it is swap: `cat /proc/swaps`.
- Optional but strongly recommended: pin `nvmev_io_worker_*` threads to
  isolated cores via the `cpus=` module parameter, and add those cores to
  `isolcpus=` in the kernel command line. Otherwise host scheduler jitter
  contaminates `cq_filled`.
- Install bpftrace: `sudo apt install bpftrace`.

### 11.2 One-shot run

```bash
# 1. Find the ACTIVE swap device (not necessarily nvme0n1) and its major:minor
cat /proc/swaps
#   Filename       Type        Size      Used    Priority
#   /dev/nvme1n1   partition   14698700  1033472 -2
SWAP=/dev/nvme1n1

# stat prints them in hex; convert to decimal for the bpftrace args
read MAJ_HEX MIN_HEX < <(stat -c '%t %T' "$SWAP")
MAJ=$((16#$MAJ_HEX)); MIN=$((16#$MIN_HEX))
echo "swap device $SWAP -> major=$MAJ minor=$MIN"

# 2. Start kernel-side capture (background)
sudo bpftrace tools/swap_kernel.bt $MAJ $MIN > kernel.log &
BPF=$!

# 3. Start NVMeVirt device-side capture (background)
sudo sh -c 'cat /sys/kernel/debug/tracing/trace_pipe \
    | grep --line-buffered nvmev_lat > nvmev.log' &
TRACE=$!

# Give probes a moment to attach
sleep 1

# 4. Drive a swap workload. No extra packages needed -- this allocates
#    inside a memory cgroup that forces aggressive swap.
sudo systemd-run --scope -p MemoryHigh=512M -p MemoryMax=1G -- \
    python3 -c '
import time
buf = bytearray(2 * 1024 * 1024 * 1024)   # 2 GiB; touches pages on alloc
for i in range(0, len(buf), 4096):        # walk to keep pressure high
    buf[i] = (i >> 12) & 0xff
time.sleep(10)
'

# Alternative if you prefer stress-ng:
#   sudo apt install -y stress-ng
#   sudo systemd-run --scope -p MemoryHigh=512M -p MemoryMax=1G \
#       stress-ng --vm 1 --vm-bytes 8G --timeout 30

# 5. Stop captures
sudo kill -INT $BPF $TRACE
wait 2>/dev/null

# 6. Summarize
python3 tools/parse_nvmev.py nvmev.log
echo "----- kernel histograms -----"
cat kernel.log
```

Caveat on the device filter: in 6.x kernels `dev_t` packs as
`major << 20 | minor`, so for nvme (extended-major 259) you typically see
`stat -c '%t %T'` returning `103 X` (hex). The block tracepoint's `args->dev`
field uses the same encoding, which is what `swap_kernel.bt` decodes.

### 11.3 Reading the output

NVMeVirt summary (`parse_nvmev.py`) reports two things:

- **Critical-path device latency** (`target`, `cq_filled`, `slack`): the
  device's per-request time as seen by the host. `slack = cq_filled -
  target` should be small; if it is not, your worker pinning is wrong.
- **FTL resource time**: sum across requests, broken down into
  fw / wb / lun_h / lun_gc / nand / chan / pcie / gc. This answers "where
  did the modeled device time go." Treat as resource attribution, not as
  a stacked timeline (see section 9).

Kernel summary (`swap_kernel.bt`) reports four histograms:

- `@reclaim_to_block_us`: page reclaim + bio build time
- `@block_to_issue_us`: block layer queueing
- `@issue_to_complete_us`: end-to-end device time as the kernel sees it
  (matches `cq_filled` from NVMeVirt + IRQ delivery)
- `@complete_to_done_us`: IRQ -> `end_swap_bio_*` -> mm wake

`issue_to_complete_us - cq_filled` is the kernel/IRQ delivery cost on top
of the modeled device.

### 11.4 Per-request CSV (optional)

For plotting or distribution work:

```bash
python3 tools/parse_nvmev.py --csv nvmev.log > breakdown.csv
# Columns: qid,cid,start,fw,wb,lun_h,lun_gc,nand,chan,pcie,gc,target,
#          cq_filled,slack,comp_sum
```

### 11.5 Joining kernel and device sides per-request (advanced)

`swap_kernel.bt` aggregates as histograms because per-request join across
`bio -> request -> (qid, cid)` is brittle in bpftrace alone. If you need
a per-request join, extend the script: a `kprobe:nvme_setup_cmd` lets you
read `req->tag` (cid) and `req->mq_hctx->queue_num` (qid) from the kprobe
arg, and `req->bio` lets you bridge from the bio you stamped at
`block:block_bio_queue`. Then key all kernel stamps by `(qid, cid)` and
join with the `nvmev_lat` lines on the same key.

### 11.6 What "good" looks like

For a working setup:

- `slack` median should be < 1 us. If it is tens of us, fix CPU pinning.
- `nand` should dominate the FTL resource time for read-heavy swap-in.
- `wb` should dominate for write-heavy swap-out under early-completion
  (default in CONV).
- `lun_gc` should be near zero until free lines drop near
  `gc_thres_lines_high` (= 2); then it spikes. That spike pattern is
  NVMeVirt's foreground-only GC -- see section 9.
