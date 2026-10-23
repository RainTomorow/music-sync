#!/bin/bash
# CPU stress test with temperature/clock/throttle logging for the Pi.
#   bash pi_stress_test.sh [stress_seconds=300] [interval=5] [baseline=30] [cooldown=60]
# Phases: idle baseline -> full CPU load on every core -> cooldown.
# CPU only (no memory pressure, so it can't trigger the zram freeze), burners are
# always killed on exit, and the run aborts if the SoC reaches ABORT_TEMP.
# Writes ~/stress_<timestamp>.csv and prints a summary.

STRESS=${1:-300}
INTERVAL=${2:-5}
BASELINE=${3:-30}
COOLDOWN=${4:-60}
ABORT_TEMP=80          # Pi 1 firmware throttles at 85C
DASHBOARD_URL=${DASHBOARD_URL:-http://127.0.0.1:4700/}
CSV=~/stress_$(date +%Y%m%d-%H%M%S).csv
BURNERS=()

cleanup() {
    for pid in "${BURNERS[@]}"; do kill "$pid" 2>/dev/null; done
    wait 2>/dev/null
}
trap cleanup EXIT INT TERM

temp_c()   { awk '{printf "%.1f", $1/1000}' /sys/class/thermal/thermal_zone0/temp; }
clock_mhz(){ vcgencmd measure_clock arm | awk -F= '{printf "%d", $2/1000000}'; }
throttled(){ vcgencmd get_throttled | cut -d= -f2; }
load1()    { cut -d' ' -f1 /proc/loadavg; }
mem_avail(){ awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo; }
dash_ms()  { curl -s -o /dev/null -w '%{http_code} %{time_total}' --max-time 10 "$DASHBOARD_URL" 2>/dev/null \
               | awk '{ if ($1 != "200") print "timeout"; else printf "%d", $2*1000 }'; }

sample() {  # phase elapsed
    local t; t=$(temp_c)
    printf '%s,%s,%s,%s,%s,%s,%s,%s,%s\n' "$(date +%T)" "$1" "$2" "$t" "$(clock_mhz)" \
        "$(throttled)" "$(load1)" "$(mem_avail)" "$(dash_ms)" >> "$CSV"
    printf '%-8s %4ss  %5s C  %4s MHz  throttled=%s  load=%s\n' "$1" "$2" "$t" "$(clock_mhz)" "$(throttled)" "$(load1)"
    if awk -v t="$t" -v a="$ABORT_TEMP" 'BEGIN{exit !(t >= a)}'; then
        echo "ABORT: ${t}C >= ${ABORT_TEMP}C"; ABORTED=1
    fi
}

run_phase() {  # name seconds
    local start=$SECONDS
    while (( SECONDS - start < $2 )) && [ -z "$ABORTED" ]; do
        sample "$1" $(( SECONDS - start ))
        sleep "$INTERVAL"
    done
}

echo "time,phase,elapsed_s,temp_c,arm_mhz,throttled,load1,mem_avail_mb,dashboard_ms" > "$CSV"
echo "Pi stress test: ${BASELINE}s baseline, ${STRESS}s load on $(nproc) core(s), ${COOLDOWN}s cooldown -> $CSV"

run_phase baseline "$BASELINE"

if [ -z "$ABORTED" ]; then
    for _ in $(seq "$(nproc)"); do
        timeout "$STRESS" sh -c 'while :; do :; done' &
        BURNERS+=($!)
    done
    run_phase stress "$STRESS"
    cleanup
    BURNERS=()
fi

ABORTED_STRESS=$ABORTED
ABORTED=
run_phase cooldown "$COOLDOWN"

echo
echo "=== Summary ($CSV) ==="
awk -F, 'NR > 1 {
    p = $2; n[p]++; s[p] += $4
    if (!(p in mn) || $4 < mn[p]) mn[p] = $4
    if (!(p in mx) || $4 > mx[p]) mx[p] = $4
    if (!(p in fmin) || $5 < fmin[p]) fmin[p] = $5
    if ($6 != "0x0") thr[p] = $6
    if ($9 != "timeout") { ds[p] += $9; dn[p]++; if ($9 > dmax[p]) dmax[p] = $9 } else dto[p]++
    last[p] = $4; if (!(p in first)) first[p] = $4
}
END {
    printf "%-9s %7s %7s %7s %7s %7s %8s %10s %10s %8s\n", "phase", "start", "min", "avg", "max", "end", "min MHz", "dash avg", "dash max", "timeouts"
    split("baseline stress cooldown", order, " ")
    for (i = 1; i <= 3; i++) { p = order[i]; if (!(p in n)) continue
        printf "%-9s %6.1fC %6.1fC %6.1fC %6.1fC %6.1fC %8d %8s ms %8s ms %8d\n", p, first[p], mn[p], s[p]/n[p], mx[p], last[p], fmin[p],
            (dn[p] ? sprintf("%d", ds[p]/dn[p]) : "-"), (dn[p] ? dmax[p] : "-"), dto[p] + 0
        if (p in thr) printf "          throttle flags seen: %s\n", thr[p] }
}' "$CSV"
[ -n "$ABORTED_STRESS" ] && echo "Stress phase was ABORTED at ${ABORT_TEMP}C."
echo "Throttle flags now: $(vcgencmd get_throttled)  (0x0 = never under-volted/throttled since boot)"
