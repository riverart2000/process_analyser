#!/usr/bin/env python3
# Self-bootstrap: if dependencies are missing, create a local venv, install
# them, then re-exec.  Works on a fresh macOS or Linux machine — just copy
# this single file and run it.
import sys as _sys, os as _os, subprocess as _sp
try:
    import psutil as _  # noqa: F401
    import rich as _    # noqa: F401
except ImportError:
    _here    = _os.path.dirname(_os.path.abspath(__file__))
    _venv    = _os.path.join(_here, ".venv")
    _venv_py = _os.path.join(_venv, "bin", "python3")
    # Create venv if it doesn't exist yet
    if not _os.path.isfile(_venv_py):
        print("First run: creating .venv and installing dependencies …", flush=True)
        _sp.check_call([_sys.executable, "-m", "venv", _venv])
        _sp.check_call([_venv_py, "-m", "pip", "install", "-q", "psutil", "rich"])
        print("Done — starting process_analyser.\n", flush=True)
    # Re-launch as a child process and exit the bootstrap parent
    _sys.exit(_sp.call([_venv_py] + _sys.argv))

"""
process_analyser — live process resource monitor with bottleneck analysis.

Run WITHOUT arguments for a system-wide live dashboard showing top CPU, memory,
disk I/O and network processes, per-core utilisation bars, and critical alerts.

Pass a process name or PID to deep-dive into matching processes.

Supports macOS and Linux.
Usage:
  process_analyser                      # system-wide live dashboard
  process_analyser <name|PID>           # process-specific live dashboard
  process_analyser [target] --once      # single snapshot then exit
  process_analyser [target] -i SECONDS  # custom refresh interval
  process_analyser --top N              # top-N per category (system mode)
"""

import argparse
import sys
import time
from datetime import datetime

import psutil
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

console = Console()

# ─── Process discovery ────────────────────────────────────────────────────────

def find_processes(target: str) -> list:
    """Return a list of psutil.Process objects matching a name substring or PID."""
    # Try PID first
    try:
        pid = int(target)
        try:
            return [psutil.Process(pid)]
        except psutil.NoSuchProcess:
            console.print(f"[red]No process with PID {pid}[/red]")
            return []
    except ValueError:
        pass

    # Name / cmdline substring match
    found = []
    target_lower = target.lower()
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info["name"] or "").lower()
            cmdline = " ".join(proc.info["cmdline"] or []).lower()
            if target_lower in name or target_lower in cmdline:
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


# ─── Stats collection ─────────────────────────────────────────────────────────

def collect_stats(proc: psutil.Process) -> dict:
    """Collect resource stats for one process. Handles access errors gracefully."""
    s = {
        "pid": proc.pid,
        "name": "",
        "status": "",
        "cpu_pct": 0.0,
        "rss": 0,
        "vms": 0,
        "mem_pct": 0.0,
        "threads": 0,
        "open_files": -1,
        "connections": -1,
        "conn_states": {},
        "children": -1,
        "error": None,
    }
    try:
        s["name"] = proc.name()
        s["status"] = proc.status()
        s["cpu_pct"] = proc.cpu_percent(interval=None)

        mem = proc.memory_info()
        s["rss"] = mem.rss
        s["vms"] = mem.vms
        s["mem_pct"] = proc.memory_percent()
        s["threads"] = proc.num_threads()

        try:
            s["open_files"] = len(proc.open_files())
        except psutil.AccessDenied:
            pass

        try:
            # net_connections() introduced in psutil 6; fall back to connections()
            _get_conns = getattr(proc, "net_connections", None) or proc.connections
            conns = _get_conns(kind="all")
            s["connections"] = len(conns)
            for c in conns:
                state = c.status or "unknown"
                s["conn_states"][state] = s["conn_states"].get(state, 0) + 1
        except psutil.AccessDenied:
            pass

        try:
            s["children"] = len(proc.children(recursive=True))
        except psutil.AccessDenied:
            pass

    except psutil.NoSuchProcess:
        s["error"] = "process ended"
    except psutil.AccessDenied:
        s["error"] = "access denied"

    return s


# ─── Bottleneck analysis ───────────────────────────────────────────────────────

def analyse(stats_list: list) -> tuple:
    """Return (bottlenecks: list[str], suggestions: list[str])."""
    live = [s for s in stats_list if not s["error"]]
    if not live:
        return ["[red]Cannot read process data[/red]"], []

    total_cpu = sum(s["cpu_pct"] for s in live)
    total_rss = sum(s["rss"] for s in live)
    total_mem_pct = sum(s["mem_pct"] for s in live)
    total_files = sum(s["open_files"] for s in live if s["open_files"] >= 0)
    total_threads = sum(s["threads"] for s in live)

    merged_states: dict = {}
    for s in live:
        for state, count in s["conn_states"].items():
            merged_states[state] = merged_states.get(state, 0) + count

    bottlenecks = []
    suggestions = []

    # CPU
    if total_cpu > 80:
        bottlenecks.append(f"[red]HIGH CPU[/red]: {total_cpu:.1f}% — process is CPU-bound")
        suggestions.append(
            "Profile hot paths with py-spy (sudo py-spy top --pid <PID>). "
            "Consider multiprocessing, Cython, or algorithmic improvements."
        )
    elif total_cpu > 50:
        bottlenecks.append(f"[yellow]ELEVATED CPU[/yellow]: {total_cpu:.1f}%")
        suggestions.append("Check for busy-wait loops or polling that could use event-driven I/O instead.")

    # Memory
    if total_mem_pct > 20:
        bottlenecks.append(
            f"[red]HIGH MEMORY[/red]: {fmt_bytes(total_rss)} ({total_mem_pct:.1f}% of system RAM)"
        )
        suggestions.append(
            "Use memory_profiler or tracemalloc to locate leaks. "
            "Consider streaming / chunked processing to avoid loading full datasets."
        )
    elif total_rss > 200 * 1024 * 1024:
        bottlenecks.append(f"[yellow]ELEVATED MEMORY[/yellow]: {fmt_bytes(total_rss)}")
        suggestions.append(
            "Review object lifetimes and caching strategy. "
            "Use __slots__ for high-volume objects; prefer generators over lists where possible."
        )

    # Open file descriptors
    if total_files > 200:
        bottlenecks.append(f"[red]MANY OPEN FILES[/red]: {total_files} — risk of hitting ulimit")
        suggestions.append(
            "Check for file descriptor leaks; always close files with context managers. "
            "Raise ulimit with 'ulimit -n 65536' if intentional (e.g., a busy server)."
        )
    elif total_files > 50:
        bottlenecks.append(f"[yellow]OPEN FILES[/yellow]: {total_files}")
        suggestions.append("Verify all file handles are closed after use.")

    # Socket leaks / churn
    close_wait = merged_states.get("CLOSE_WAIT", 0)
    time_wait = merged_states.get("TIME_WAIT", 0)
    if close_wait > 10:
        bottlenecks.append(f"[red]SOCKET LEAK[/red]: {close_wait} CLOSE_WAIT connections — sockets not being closed")
        suggestions.append(
            "Ensure HTTP clients and DB connections are explicitly closed or use a connection pool."
        )
    if time_wait > 20:
        bottlenecks.append(f"[yellow]SOCKET CHURN[/yellow]: {time_wait} TIME_WAIT connections")
        suggestions.append(
            "Enable connection keep-alive, or tune net.ipv4.tcp_tw_reuse on Linux. "
            "On macOS: sysctl -w net.inet.tcp.tw_reuse=1."
        )

    # Thread count
    if total_threads > 50:
        bottlenecks.append(f"[red]MANY THREADS[/red]: {total_threads} — potential GIL contention or thread churn")
        suggestions.append(
            "Replace unbounded thread creation with a ThreadPoolExecutor or asyncio for I/O-heavy work."
        )
    elif total_threads > 20:
        bottlenecks.append(f"[yellow]HIGH THREAD COUNT[/yellow]: {total_threads}")
        suggestions.append("Consider async I/O to reduce per-thread overhead if threads are mostly I/O-waiting.")

    if not bottlenecks:
        bottlenecks.append("[green]No significant bottlenecks detected — resource usage looks healthy.[/green]")

    return bottlenecks, suggestions


# ─── Formatting helpers ────────────────────────────────────────────────────────

def fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def cpu_style(pct: float) -> str:
    if pct > 80:
        return "red"
    if pct > 50:
        return "yellow"
    return "green"


def mem_style(pct: float, rss: int) -> str:
    if pct > 20:
        return "red"
    if rss > 200 * 1024 * 1024:
        return "yellow"
    return "green"


# ─── System-wide snapshot ────────────────────────────────────────────────────

def collect_system_snapshot(prev_io: dict, prev_time: float) -> dict:
    """Collect system-wide and per-process stats for the system dashboard."""
    now = time.monotonic()
    elapsed = max(now - prev_time, 0.1) if prev_time else 1.0

    cpu_pct = psutil.cpu_percent(interval=None)
    cpu_cores = psutil.cpu_percent(interval=None, percpu=True)
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    try:
        load = psutil.getloadavg()
    except AttributeError:
        load = (0.0, 0.0, 0.0)

    uptime_s = int(time.time() - psutil.boot_time())

    procs = []
    new_io: dict = {}

    for proc in psutil.process_iter(["pid", "name", "status"]):
        try:
            p = {
                "pid": proc.pid,
                "name": proc.info["name"] or "",
                "status": proc.info["status"] or "",
                "cpu_pct": 0.0,
                "rss": 0,
                "mem_pct": 0.0,
                "io_read_rate": 0.0,
                "io_write_rate": 0.0,
                "connections": 0,
                "conn_states": {},
            }

            try:
                p["cpu_pct"] = proc.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

            try:
                mem = proc.memory_info()
                p["rss"] = mem.rss
                p["mem_pct"] = proc.memory_percent()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

            try:
                io = proc.io_counters()
                cur_r, cur_w = io.read_bytes, io.write_bytes
                new_io[proc.pid] = (cur_r, cur_w)
                if proc.pid in prev_io:
                    pr, pw = prev_io[proc.pid]
                    p["io_read_rate"] = max(cur_r - pr, 0) / elapsed
                    p["io_write_rate"] = max(cur_w - pw, 0) / elapsed
            except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError, NotImplementedError):
                new_io[proc.pid] = (0, 0)

            try:
                _gc = getattr(proc, "net_connections", None) or proc.connections
                conns = _gc(kind="all")
                p["connections"] = len(conns)
                for c in conns:
                    state = c.status or "unknown"
                    p["conn_states"][state] = p["conn_states"].get(state, 0) + 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    return {
        "cpu_pct": cpu_pct,
        "cpu_cores": cpu_cores,
        "vm": vm,
        "swap": swap,
        "load": load,
        "uptime_s": uptime_s,
        "procs": procs,
        "new_io": new_io,
        "prev_time": now,
    }


# ─── System dashboard helpers ─────────────────────────────────────────────────

def _bar(pct: float, width: int = 16) -> str:
    """Unicode block progress bar for the given percentage (0–100)."""
    blocks = "\u258f\u258e\u258d\u258c\u258b\u258a\u2589\u2588"
    pct = max(0.0, min(100.0, pct))
    filled = pct / 100 * width
    full = int(filled)
    partial_idx = int((filled - full) * len(blocks))
    bar = "\u2588" * full
    remaining = width - full
    if remaining > 0:
        if partial_idx > 0:
            bar += blocks[partial_idx - 1]
            remaining -= 1
        bar += "\u2591" * remaining
    return bar


def _pct_style(pct: float, warn: float = 60.0, crit: float = 80.0) -> str:
    if pct >= crit:
        return "red"
    if pct >= warn:
        return "yellow"
    return "green"


def _fmt_uptime(seconds: int) -> str:
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def build_system_alerts(snap: dict):
    """Return a Text with critical alerts, or None if all is healthy."""
    alerts = []
    if snap["cpu_pct"] > 80:
        alerts.append(f"CPU {snap['cpu_pct']:.0f}%")
    hot_cores = [i for i, c in enumerate(snap["cpu_cores"]) if c > 90]
    if hot_cores:
        alerts.append("Core(s) " + ", ".join(f"#{i}" for i in hot_cores[:4]) + " >90%")
    vm = snap["vm"]
    if vm.percent > 85:
        alerts.append(f"RAM {vm.percent:.0f}%  ({fmt_bytes(vm.available)} free)")
    swap = snap["swap"]
    if swap.total and swap.percent > 50:
        alerts.append(f"Swap {swap.percent:.0f}%")
    if not alerts:
        return None
    return Text("  \u26a0  ALERT: " + "   |   ".join(alerts) + "  ", style="bold white on red")


def build_system_summary(snap: dict, interval: int) -> Panel:
    cpu = snap["cpu_pct"]
    cores = snap["cpu_cores"]
    vm = snap["vm"]
    swap = snap["swap"]
    load = snap["load"]
    ts = datetime.now().strftime("%H:%M:%S")

    cpu_s = _pct_style(cpu)
    cpu_row = Text()
    cpu_row.append("CPU   ")
    cpu_row.append(_bar(cpu), style=cpu_s)
    cpu_row.append(f"  {cpu:5.1f}%", style=f"bold {cpu_s}")
    cpu_row.append(f"   Load avg: {load[0]:.2f}  {load[1]:.2f}  {load[2]:.2f}  (1 / 5 / 15 min)", style="dim")

    core_rows = []
    for i in range(0, len(cores), 4):
        row = Text()
        for j, c in enumerate(cores[i : i + 4]):
            cs = _pct_style(c)
            row.append(f"  [{i + j:2d}] ", style="dim")
            row.append(_bar(c, width=8), style=cs)
            row.append(f" {c:4.0f}%", style=cs)
        core_rows.append(row)

    ram_s = _pct_style(vm.percent, warn=70.0, crit=85.0)
    ram_row = Text()
    ram_row.append("RAM   ")
    ram_row.append(_bar(vm.percent), style=ram_s)
    ram_row.append(
        f"  {fmt_bytes(vm.used)} / {fmt_bytes(vm.total)} ({vm.percent:.0f}%)",
        style=f"bold {ram_s}",
    )
    ram_row.append(f"   Available: {fmt_bytes(vm.available)}", style="dim")

    if swap.total:
        sw_s = _pct_style(swap.percent, warn=30.0, crit=50.0)
        swap_row = Text()
        swap_row.append("Swap  ")
        swap_row.append(_bar(swap.percent), style=sw_s)
        swap_row.append(
            f"  {fmt_bytes(swap.used)} / {fmt_bytes(swap.total)} ({swap.percent:.0f}%)",
            style=f"bold {sw_s}",
        )
    else:
        swap_row = Text("Swap  (none configured)", style="dim")

    footer = Text(
        f"  Uptime: {_fmt_uptime(snap['uptime_s'])}   Updated: {ts}   Refresh: {interval}s",
        style="dim",
    )
    return Panel(
        Group(cpu_row, *core_rows, Text(""), ram_row, swap_row, Text(""), footer),
        title="[bold white]System Overview[/bold white]",
        border_style="blue",
    )


def _top_table(title: str, rows: list, columns: list, border: str = "cyan") -> Panel:
    tbl = Table(box=box.ROUNDED, show_header=True, header_style="bold cyan", expand=True, padding=(0, 1))
    for col_name, kwargs in columns:
        tbl.add_column(col_name, **kwargs)
    for row in rows:
        tbl.add_row(*row)
    return Panel(tbl, title=f"[bold {border}]{title}[/bold {border}]", border_style=border)


def build_top_cpu(procs: list, top_n: int) -> Panel:
    top = sorted(procs, key=lambda p: p["cpu_pct"], reverse=True)[:top_n]
    columns = [
        ("PID",    {"style": "dim", "width": 7}),
        ("Name",   {"min_width": 18}),
        ("CPU %",  {"justify": "right", "width": 8}),
        ("RSS",    {"justify": "right", "width": 10}),
        ("Mem %",  {"justify": "right", "width": 7}),
        ("Status", {"width": 10}),
    ]
    rows = []
    for p in top:
        cs = _pct_style(p["cpu_pct"])
        st_s = "green" if p["status"] == "running" else "dim"
        rows.append((
            str(p["pid"]),
            p["name"],
            f"[{cs}]{p['cpu_pct']:.1f}[/{cs}]",
            fmt_bytes(p["rss"]),
            f"{p['mem_pct']:.1f}",
            f"[{st_s}]{p['status']}[/{st_s}]",
        ))
    border = "red" if top and top[0]["cpu_pct"] > 80 else "cyan"
    return _top_table(f"Top {top_n} \u2014 CPU", rows, columns, border=border)


def build_top_memory(procs: list, top_n: int) -> Panel:
    top = sorted(procs, key=lambda p: p["rss"], reverse=True)[:top_n]
    columns = [
        ("PID",    {"style": "dim", "width": 7}),
        ("Name",   {"min_width": 18}),
        ("RSS",    {"justify": "right", "width": 10}),
        ("Mem %",  {"justify": "right", "width": 7}),
        ("Status", {"width": 10}),
    ]
    rows = []
    for p in top:
        ms = _pct_style(p["mem_pct"], warn=10.0, crit=20.0)
        st_s = "green" if p["status"] == "running" else "dim"
        rows.append((
            str(p["pid"]),
            p["name"],
            f"[{ms}]{fmt_bytes(p['rss'])}[/{ms}]",
            f"[{ms}]{p['mem_pct']:.1f}[/{ms}]",
            f"[{st_s}]{p['status']}[/{st_s}]",
        ))
    border = "red" if top and top[0]["mem_pct"] > 20 else "magenta"
    return _top_table(f"Top {top_n} \u2014 Memory", rows, columns, border=border)


def build_top_disk(procs: list, top_n: int) -> Panel:
    top = sorted(procs, key=lambda p: p["io_read_rate"] + p["io_write_rate"], reverse=True)[:top_n]
    columns = [
        ("PID",     {"style": "dim", "width": 7}),
        ("Name",    {"min_width": 18}),
        ("Read/s",  {"justify": "right", "width": 10}),
        ("Write/s", {"justify": "right", "width": 10}),
        ("Total/s", {"justify": "right", "width": 10}),
    ]
    rows = []
    for p in top:
        total = p["io_read_rate"] + p["io_write_rate"]
        ds = "yellow" if total > 10 * 1024 * 1024 else "green"
        rows.append((
            str(p["pid"]),
            p["name"],
            f"{fmt_bytes(int(p['io_read_rate']))}/s",
            f"[{ds}]{fmt_bytes(int(p['io_write_rate']))}/s[/{ds}]",
            f"[bold {ds}]{fmt_bytes(int(total))}/s[/bold {ds}]",
        ))
    return _top_table(f"Top {top_n} \u2014 Disk I/O", rows, columns, border="yellow")


def build_top_network(procs: list, top_n: int) -> Panel:
    top = sorted(procs, key=lambda p: p["connections"], reverse=True)[:top_n]
    columns = [
        ("PID",         {"style": "dim", "width": 7}),
        ("Name",        {"min_width": 18}),
        ("Conns",       {"justify": "right", "width": 6}),
        ("ESTABLISHED", {"justify": "right", "width": 13}),
        ("TIME_WAIT",   {"justify": "right", "width": 11}),
        ("CLOSE_WAIT",  {"justify": "right", "width": 12}),
        ("LISTEN",      {"justify": "right", "width": 8}),
    ]
    rows = []
    for p in top:
        cs_map = p["conn_states"]
        cw = cs_map.get("CLOSE_WAIT", 0)
        cw_s = "red" if cw > 10 else ("yellow" if cw > 3 else "green")
        rows.append((
            str(p["pid"]),
            p["name"],
            str(p["connections"]),
            str(cs_map.get("ESTABLISHED", 0)),
            str(cs_map.get("TIME_WAIT", 0)),
            f"[{cw_s}]{cw}[/{cw_s}]",
            str(cs_map.get("LISTEN", 0)),
        ))
    return _top_table(f"Top {top_n} \u2014 Network Connections", rows, columns, border="green")


def build_system_dashboard(snap: dict, interval: int, top_n: int) -> Group:
    """Assemble the full system-wide dashboard."""
    parts = []
    alert = build_system_alerts(snap)
    if alert is not None:
        parts.append(Panel(alert, border_style="red", padding=(0, 0)))
    parts.append(build_system_summary(snap, interval))
    procs = snap["procs"]
    parts.append(build_top_cpu(procs, top_n))
    parts.append(build_top_memory(procs, top_n))
    parts.append(build_top_disk(procs, top_n))
    parts.append(build_top_network(procs, top_n))
    return Group(*parts)


# ─── System mode runner ───────────────────────────────────────────────────────

def run_system_mode(interval: int, once: bool, top_n: int):
    """Run the system-wide dashboard (invoked when no target is specified)."""
    # Prime cpu_percent counters — first call always returns 0.0
    psutil.cpu_percent(interval=None, percpu=True)
    for proc in psutil.process_iter():
        try:
            proc.cpu_percent(interval=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    prev_io: dict = {}
    prev_time = time.monotonic()

    if once:
        time.sleep(1)
        snap = collect_system_snapshot(prev_io, prev_time)
        console.print(build_system_dashboard(snap, interval, top_n))
        return

    with Live(console=console, refresh_per_second=1, screen=True) as live:
        try:
            while True:
                snap = collect_system_snapshot(prev_io, prev_time)
                prev_io = snap["new_io"]
                prev_time = snap["prev_time"]
                live.update(build_system_dashboard(snap, interval, top_n))
                time.sleep(interval)
        except KeyboardInterrupt:
            pass


# ─── Dashboard rendering ──────────────────────────────────────────────────────

def build_dashboard(stats_list: list, target: str, interval: int) -> Panel:
    timestamp = datetime.now().strftime("%H:%M:%S")
    proc_count = len(stats_list)

    # System-level summary line
    vm = psutil.virtual_memory()
    sys_cpu = psutil.cpu_percent(interval=None)
    sys_line = Text(
        f"System  CPU: {sys_cpu:.1f}%   "
        f"RAM: {fmt_bytes(vm.used)} / {fmt_bytes(vm.total)} ({vm.percent:.0f}% used)   "
        f"Updated: {timestamp}   Refresh: {interval}s",
        style="dim",
    )

    # Process table
    tbl = Table(box=box.ROUNDED, show_header=True, header_style="bold cyan", expand=True)
    tbl.add_column("PID",      style="dim",    width=7)
    tbl.add_column("Name",                     min_width=14)
    tbl.add_column("Status",                   width=10)
    tbl.add_column("CPU %",    justify="right", width=7)
    tbl.add_column("RSS",      justify="right", width=10)
    tbl.add_column("Mem %",    justify="right", width=7)
    tbl.add_column("Threads",  justify="right", width=8)
    tbl.add_column("Files",    justify="right", width=7)
    tbl.add_column("Conns",    justify="right", width=7)
    tbl.add_column("Children", justify="right", width=9)

    for s in stats_list:
        if s["error"]:
            tbl.add_row(
                str(s["pid"]), s["name"] or "?",
                f"[red]{s['error']}[/red]",
                *(["-"] * 7),
            )
            continue

        cs = cpu_style(s["cpu_pct"])
        ms = mem_style(s["mem_pct"], s["rss"])
        st_style = "green" if s["status"] == "running" else "dim"
        files_str = str(s["open_files"]) if s["open_files"] >= 0 else "N/A"
        conns_str = str(s["connections"]) if s["connections"] >= 0 else "N/A"
        children_str = str(s["children"]) if s["children"] >= 0 else "N/A"

        tbl.add_row(
            str(s["pid"]),
            s["name"],
            f"[{st_style}]{s['status']}[/{st_style}]",
            f"[{cs}]{s['cpu_pct']:.1f}[/{cs}]",
            f"[{ms}]{fmt_bytes(s['rss'])}[/{ms}]",
            f"[{ms}]{s['mem_pct']:.1f}[/{ms}]",
            str(s["threads"]),
            files_str,
            conns_str,
            children_str,
        )

    # Bottleneck + suggestion panels
    bottlenecks, suggestions = analyse(stats_list)

    bn_text = Text()
    for b in bottlenecks:
        bn_text.append_text(Text.from_markup(f"  • {b}\n"))

    if suggestions:
        sug_text = Text()
        for i, sug in enumerate(suggestions, 1):
            sug_text.append(f"  {i}. {sug}\n", style="cyan")
        analysis_panel = Group(
            Panel(bn_text, title="[bold yellow]Bottlenecks[/bold yellow]", border_style="yellow"),
            Panel(sug_text, title="[bold cyan]Efficiency Suggestions[/bold cyan]", border_style="cyan"),
        )
    else:
        analysis_panel = Panel(bn_text, title="[bold green]Analysis[/bold green]", border_style="green")

    title = (
        f"[bold white]Process Analyser[/bold white]  "
        f"target: [cyan]{target}[/cyan]  "
        f"({proc_count} process{'es' if proc_count != 1 else ''})"
    )
    return Panel(
        Group(sys_line, Text(""), tbl, Text(""), analysis_panel),
        title=title,
        border_style="blue",
    )


# ─── Entry point ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=(
            "Live process resource monitor. "
            "Run without arguments for a system-wide overview. "
            "Pass a name or PID to deep-dive into matching processes. "
            "macOS / Linux."
        )
    )
    parser.add_argument(
        "target", nargs="?", default=None,
        help="Process name (substring match) or PID. Omit for system-wide mode.",
    )
    parser.add_argument(
        "-i", "--interval",
        type=int, default=5, metavar="SECONDS",
        help="Refresh interval in seconds (default: 5)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Print a single snapshot and exit instead of running live",
    )
    parser.add_argument(
        "--top", type=int, default=5, metavar="N",
        help="Top-N processes per category in system mode (default: 5)",
    )
    args = parser.parse_args()

    # ── System-wide mode (no target given) ──────────────────────────────────
    if args.target is None:
        run_system_mode(args.interval, args.once, args.top)
        return

    # ── Process-specific mode ────────────────────────────────────────────────
    procs = find_processes(args.target)
    if not procs:
        console.print(f"[red]No processes found matching '{args.target}'[/red]")
        sys.exit(1)

    for p in procs:
        try:
            p.cpu_percent(interval=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    psutil.cpu_percent(interval=None)  # system-level warmup

    if args.once:
        time.sleep(1)  # allow one measurement window
        procs = find_processes(args.target)
        stats = [collect_stats(p) for p in procs]
        console.print(build_dashboard(stats, args.target, args.interval))
        return

    with Live(console=console, refresh_per_second=1, screen=True) as live:
        try:
            while True:
                procs = find_processes(args.target)
                if not procs:
                    live.update(
                        Panel(
                            f"[yellow]No processes found matching '{args.target}'. Waiting...[/yellow]",
                            title="Process Analyser",
                            border_style="yellow",
                        )
                    )
                else:
                    stats = [collect_stats(p) for p in procs]
                    live.update(build_dashboard(stats, args.target, args.interval))
                time.sleep(args.interval)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
