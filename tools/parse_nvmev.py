#!/usr/bin/env python3
"""Parse NVMeVirt PERF_DEBUG `nvmev_lat` lines into a per-request breakdown.

NVMeVirt built with PERF_DEBUG emits one line per completed request to
/sys/kernel/debug/tracing/trace_pipe, e.g.:

  ... bprintf: nvmev_lat qid=2 cid=37 start=12834... fw=8000 wb=0 \\
      lun_h=12000 lun_gc=185000 nand=36013 chan=5120 pcie=2048 gc=0 \\
      target=248181 cq_filled=248430

Fields (all ns; see SWAP_LATENCY_BREAKDOWN.md sections 5 and 9):
  qid, cid      : NVMe queue / command id (join key for kernel-side traces)
  start         : NVMeVirt's __nvmev_proc_io wallclock (ns since boot)
  fw, wb        : firmware overhead, write-buffer admission
  lun_h, lun_gc : LUN queueing behind host I/O / behind GC
  nand          : sum of NAND tR / tPROG / tBERS (resource time)
  chan, pcie    : channel / PCIe transfer time (resource time)
  gc            : GC NAND time inline-charged to this host write (currently 0)
  target        : critical-path device time (nsecs_target - nsecs_start)
  cq_filled     : actual CQE post time (includes worker delivery slack)

NOTE: fw+wb+lun_h+lun_gc+nand+chan+pcie+gc is RESOURCE TIME consumed; it can
exceed `target` because reads fan out across LUNs/channels with max(). Report
both: the components for resource attribution, `target` for critical path.

Usage:
  # Capture lines while workload runs
  sudo cat /sys/kernel/debug/tracing/trace_pipe \\
      | grep --line-buffered nvmev_lat > nvmev.log

  # Summarize
  python3 tools/parse_nvmev.py nvmev.log

  # Per-request CSV
  python3 tools/parse_nvmev.py --csv nvmev.log > breakdown.csv

  # Pipe directly while collecting
  sudo cat /sys/kernel/debug/tracing/trace_pipe \\
      | python3 tools/parse_nvmev.py -
"""
import argparse
import re
import sys
from statistics import mean, median

FIELDS = ("qid", "cid", "start",
          "fw", "wb", "lun_h", "lun_gc",
          "nand", "chan", "pcie", "gc",
          "target", "cq_filled")
PAT = re.compile(r"nvmev_lat " + r" ".join(rf"{k}=(\d+)" for k in FIELDS))

COMPONENTS = ("fw", "wb", "lun_h", "lun_gc", "nand", "chan", "pcie", "gc")


def parse(line):
    m = PAT.search(line)
    if not m:
        return None
    return dict(zip(FIELDS, (int(x) for x in m.groups())))


def percentiles(xs, ps=(50, 95, 99)):
    if not xs:
        return {p: 0 for p in ps}
    s = sorted(xs)
    n = len(s)
    return {p: s[min(n - 1, int(round(p / 100.0 * (n - 1))))] for p in ps}


def fmt_us(ns):
    return f"{ns / 1000:.2f}"


def summarize(rows):
    if not rows:
        print("no rows parsed", file=sys.stderr)
        return
    n = len(rows)
    print(f"# requests: {n}")

    targets = [r["target"] for r in rows]
    cqs = [r["cq_filled"] for r in rows]
    slack = [c - t for c, t in zip(cqs, targets)]

    tp = percentiles(targets)
    cp = percentiles(cqs)
    sp = percentiles(slack)

    print("\n# Critical-path device latency (us):")
    print(f"  target     mean {fmt_us(mean(targets))}  "
          f"p50 {fmt_us(tp[50])}  p95 {fmt_us(tp[95])}  p99 {fmt_us(tp[99])}")
    print(f"  cq_filled  mean {fmt_us(mean(cqs))}  "
          f"p50 {fmt_us(cp[50])}  p95 {fmt_us(cp[95])}  p99 {fmt_us(cp[99])}")
    print(f"  slack      mean {fmt_us(mean(slack))}  "
          f"p50 {fmt_us(sp[50])}  p95 {fmt_us(sp[95])}  p99 {fmt_us(sp[99])}")
    print("  (slack = cq_filled - target; large/noisy means io_workers")
    print("   are not properly pinned -- see doc section 8.)")

    sums = {c: sum(r[c] for r in rows) for c in COMPONENTS}
    total = sum(sums.values()) or 1
    print("\n# FTL resource time (sum across requests; NOT a stacked timeline):")
    print(f"  {'component':<10s} {'sum (us)':>14s} {'mean/req (us)':>16s} {'%':>7s}")
    for c in COMPONENTS:
        s = sums[c]
        print(f"  {c:<10s} {s/1000:>14.2f} {s/1000/n:>16.3f} "
              f"{100.0 * s / total:>6.2f}%")

    gc_rows = [r for r in rows if r["lun_gc"] > 0]
    if gc_rows:
        print(f"\n# {len(gc_rows)} of {n} requests waited behind GC "
              f"({100.0 * len(gc_rows) / n:.1f}%)")
        gc_waits = [r["lun_gc"] for r in gc_rows]
        gp = percentiles(gc_waits)
        print(f"  lun_gc wait when present  "
              f"mean {fmt_us(mean(gc_waits))}  "
              f"p50 {fmt_us(gp[50])}  p95 {fmt_us(gp[95])}  p99 {fmt_us(gp[99])}")


def emit_csv(rows, out):
    cols = list(FIELDS) + ["slack", "comp_sum"]
    out.write(",".join(cols) + "\n")
    for r in rows:
        r["slack"] = r["cq_filled"] - r["target"]
        r["comp_sum"] = sum(r[c] for c in COMPONENTS)
        out.write(",".join(str(r[c]) for c in cols) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="input file or '-' for stdin")
    ap.add_argument("--csv", action="store_true", help="emit per-request CSV")
    args = ap.parse_args()

    src = sys.stdin if args.path == "-" else open(args.path)
    rows = []
    with src:
        for line in src:
            r = parse(line)
            if r:
                rows.append(r)

    if args.csv:
        emit_csv(rows, sys.stdout)
    else:
        summarize(rows)


if __name__ == "__main__":
    main()
