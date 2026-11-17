#!/usr/bin/env bash
# 데몬이 응답하지 않을 때, 재기동하기 전에 프로세스 상태를 파일로 남긴다.
#
# 2026-11-17 18:55 정지(diagnosis-2026-11-17-webui-stall.md 15절)에서는 메인 스레드가
# futex 대기에서 13분 넘게 돌아오지 않았고, 재기동으로 프로세스가 사라져 원인을
# 가릴 증거가 남지 않았다. 이 스크립트는 그 시점에 얻을 수 있는 것을 모은다.
#
#   tools/capture_daemon_stall.sh [PID]
#
# PID를 생략하면 <런처 홈>/daemon/daemon.json의 pid를 쓴다. 출력은
# <런처 홈>/daemon/stall-captures/<시각>-<pid>/ 이다.
#
# 수집 항목과 필요 조건:
#   threads.txt   스레드별 이름·상태·wchan·CPU tick(3초 간격 두 번)  권한 불필요
#   kstack/       스레드별 커널 스택(/proc/<pid>/task/<tid>/stack)     root
#   gdb.txt       모든 스레드의 C 스택(thread apply all bt)           gdb, ptrace_scope=0 또는 root
#   pyspy.txt     py-spy dump. free-threaded 3.14에서는 0.4.2·0.4.3 모두 실패함(기록용)
#   faulthandler  데몬이 SIGUSR1에 faulthandler를 등록한 경우에만 의미가 있다(미구현).
#
# gdb는 붙는 동안 프로세스를 잠시 멈춘다. 이미 응답하지 않는 데몬이 대상이므로
# 허용한다. 이 스크립트는 데몬을 종료·재기동하지 않는다.

set -u

home="${CLAUDE_LAUNCHER_HOME:-$HOME/.claude-launcher}"
pid="${1:-}"
if [ -z "$pid" ]; then
    pid=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' \
        "$home/daemon/daemon.json" 2>/dev/null) || pid=""
fi
if [ -z "$pid" ] || [ ! -d "/proc/$pid" ]; then
    echo "capture_daemon_stall: no live daemon pid (given: '${1:-}', daemon.json: '${pid}')" >&2
    exit 2
fi

# A shell that cannot read the daemon's environ cannot trace it either: it
# runs in another user namespace (a sandboxed agent shell, bubblewrap) or the
# daemon is not dumpable. Then wchan, kernel stacks and gdb all come back
# empty -- measured 2026-11-17 20:25 from a sandboxed Claude Code Bash: gdb
# "ptrace: Inappropriate ioctl for device", every wchan "0".
traceable=1
if ! head -c 1 "/proc/$pid/environ" > /dev/null 2>&1; then
    traceable=0
    echo "capture_daemon_stall: this shell cannot trace pid $pid (other user namespace," \
         "e.g. a sandboxed agent shell). Run it from an operator terminal; continuing" \
         "with what /proc still shows." >&2
fi
out="$home/daemon/stall-captures/$(date +%Y%m%dT%H%M%S)-$pid"
mkdir -p "$out/kstack"
echo "capture_daemon_stall: pid $pid -> $out"

{
    echo "pid: $pid"
    echo "at: $(date -Is)"
    echo "cmdline: $(tr '\0' ' ' < "/proc/$pid/cmdline")"
    echo "ptrace_scope: $(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null)"
    echo "traceable from this shell: $traceable"
    echo "uptime: $(cat /proc/uptime)"
    echo "loadavg: $(cat /proc/loadavg)"
    echo "--- meminfo"
    head -5 /proc/meminfo
    echo "--- pressure"
    for k in cpu io memory; do echo "$k: $(cat /proc/pressure/$k 2>/dev/null | tr '\n' ' ')"; done
} > "$out/summary.txt"

snap_threads() {
    for t in /proc/"$pid"/task/*; do
        tid=${t##*/}
        # stat 필드 14·15 = utime·stime
        read -r -a st < "$t/stat" 2>/dev/null || continue
        printf '%s\t%s\t%s\t%s\t%s\n' "$tid" "$(cat "$t/comm" 2>/dev/null)" \
            "$(awk '/^State:/{print $2}' "$t/status" 2>/dev/null)" \
            "$(cat "$t/wchan" 2>/dev/null)" "$((st[13] + st[14]))"
    done
}
{
    echo "# tid	comm	state	wchan	cpu_ticks (first sample)"
    snap_threads
    sleep 3
    echo "# tid	comm	state	wchan	cpu_ticks (3s later)"
    snap_threads
} > "$out/threads.txt"

kfail=0
for t in /proc/"$pid"/task/*; do
    tid=${t##*/}
    cat "$t/stack" > "$out/kstack/$tid" 2>/dev/null || kfail=$((kfail + 1))
done
[ "$kfail" -gt 0 ] && echo "kernel stacks unreadable for $kfail thread(s) (root needed: sudo $0 $pid)" \
    | tee -a "$out/summary.txt" >&2
find "$out/kstack" -empty -delete 2>/dev/null

if command -v gdb > /dev/null 2>&1; then
    timeout 120 gdb -p "$pid" -batch -nx \
        -ex "set pagination off" -ex "info threads" -ex "thread apply all bt" \
        > "$out/gdb.txt" 2>&1 || echo "gdb exit $?" >> "$out/summary.txt"
else
    echo "gdb not installed (sudo apt install gdb)" | tee -a "$out/summary.txt" >&2
fi

if command -v py-spy > /dev/null 2>&1; then
    timeout 60 py-spy dump --pid "$pid" > "$out/pyspy.txt" 2>&1 \
        || echo "py-spy exit $?" >> "$out/summary.txt"
fi

echo "capture_daemon_stall: done -> $out"
