#!/usr/bin/env python3
"""一次直播录制巡检采样：房间文件增长、进程资源和磁盘，追加 CSV。

只读生产目录和日志，只写 CSV/state 两个监控文件；不碰录制产物和进程。
"""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from datetime import datetime
from pathlib import Path

ROOM_FILE_RE = re.compile(
    r"^(?P<remark>.+)_(?P<room>\d+)_"
    r"(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2})\.flv(?:\.part)?$"
)
STATUS_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \S+ "
    r"\[(?P<room>\d+)\] native: status rss=(?P<rss>\d+)MB "
    r"cpu=(?P<cpu>[\d.]+) packets=(?P<packets>\d+) bytes=(?P<bytes>\d+) "
    r"py_rss=(?P<py_rss>\d+)MB py_cpu=(?P<py_cpu>[\d.]+)s"
)
BUILD_RE = re.compile(r"build: ([0-9a-f]+) session: (\S+)")
LEVEL_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} (ERR|WARN) ")
FIELDS = [
    "ts", "room", "remark", "state", "file", "file_mb", "growth_mb_min",
    "part_mb", "daemon_pid", "build", "daemon_rss_mb", "daemon_cpu_pct",
    "daemon_etime_s", "daemon_cpu_s", "enc_rss_mb", "enc_cpu", "py_rss_mb",
    "py_cpu_s", "packets", "bytes", "native_age_s", "disk_free_gb",
    "disk_used_gb", "load1", "load5", "load15", "swap_used_mb", "log_err",
    "log_warn", "log_traceback", "broken", "log_bytes", "notes",
]


def _run(cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _num(value, digits=1):
    if value is None:
        return ""
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return ""


def _ps_time_seconds(text):
    text = str(text or "").strip()
    if not text:
        return None
    days = 0
    if "-" in text:
        head, text = text.split("-", 1)
        days = int(head)
    parts = text.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 3:
        return days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return days * 86400 + nums[0] * 60 + nums[1]
    return days * 86400 + nums[0]


def _daemon_pid():
    out = _run(["launchctl", "print", f"gui/{os.getuid()}/com.bilirec"])
    if out is not None:
        match = re.search(r"^\s*pid = (\d+)", out.stdout, re.M)
        if match:
            return int(match.group(1))
    out = _run(["pgrep", "-f", "bilirec --config"])
    if out is not None:
        for line in out.stdout.splitlines():
            if line.strip().isdigit():
                return int(line.strip())
    return None


def _daemon_metrics(pid):
    if not pid:
        return {}
    out = _run(["ps", "-p", str(pid), "-o", "rss=,%cpu=,etime=,time="])
    if out is None or not out.stdout.strip():
        return {}
    parts = out.stdout.split()
    if len(parts) < 4:
        return {}
    return {
        "daemon_rss_mb": _num(int(parts[0]) / 1024),
        "daemon_cpu_pct": _num(parts[1]),
        "daemon_etime_s": _num(_ps_time_seconds(parts[2]), 0),
        "daemon_cpu_s": _num(_ps_time_seconds(parts[3]), 1),
    }


def _swap_used_mb():
    out = _run(["sysctl", "-n", "vm.swapusage"])
    if out is None:
        return ""
    match = re.search(r"used = ([\d.]+)([MG])", out.stdout)
    if not match:
        return ""
    value = float(match.group(1))
    return _num(value * 1024 if match.group(2) == "G" else value)


def _tail_bytes(path, size=512 * 1024):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            fh.seek(max(0, end - size))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _log_delta(path, state):
    try:
        size = path.stat().st_size
    except OSError:
        return 0, 0, 0, 0
    offset = int(state.get("log_offset") or 0)
    if not state:
        offset = size
    elif size < offset:
        offset = 0
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return 0, 0, 0, size
    err = warn = 0
    for line in text.splitlines():
        match = LEVEL_RE.match(line)
        if match:
            if match.group(1) == "ERR":
                err += 1
            else:
                warn += 1
    return err, warn, text.count("Traceback (most recent call last):"), size


def _latest_native_status(log_text):
    found = {}
    for line in log_text.splitlines():
        match = STATUS_RE.match(line)
        if not match:
            continue
        room = match.group("room")
        try:
            age = time.time() - datetime.strptime(
                match.group("ts"), "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            age = None
        found[room] = {
            "enc_rss_mb": match.group("rss"),
            "enc_cpu": match.group("cpu"),
            "py_rss_mb": match.group("py_rss"),
            "py_cpu_s": match.group("py_cpu"),
            "packets": match.group("packets"),
            "bytes": match.group("bytes"),
            "native_age_s": _num(age, 0),
        }
    return found


def _rooms_from_config(path):
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    record_dir = Path(os.path.expanduser(str(raw.get("record_dir") or ".")))
    rooms = [(str(r["room_id"]), str(r["remark"])) for r in raw.get("rooms") or []]
    return record_dir, rooms


def _known_files(record_dir):
    entries = []
    try:
        for path in Path(record_dir).iterdir():
            if not path.is_file():
                continue
            match = ROOM_FILE_RE.match(path.name)
            if match is None:
                continue
            entries.append((match.group("room"), match.group("remark"),
                            match.group("stamp"), path))
    except OSError:
        pass
    return entries


def _room_snapshot(room, remark, files, today, now):
    parts = []
    finals = []
    for _room, _remark, stamp, path in files:
        if _room != room or _remark != remark:
            continue
        if path.name.endswith(".flv.part"):
            parts.append((stamp, path))
        else:
            finals.append((stamp, path))
    if parts:
        stamp, path = max(parts, key=lambda item: (item[0], item[1].name))
        return "recording", path, None
    if finals:
        stamp, path = max(finals, key=lambda item: (item[0], item[1].name))
        try:
            age = now - path.stat().st_mtime
        except OSError:
            age = None
        if stamp[:10] == today or (age is not None and age < 6 * 3600):
            return "sealed", path, None
    return "idle", None, None


def collect(config_path, log_path, state_path, csv_path):
    record_dir, rooms = _rooms_from_config(config_path)
    state = {}
    try:
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    prev_files = dict(state.get("files") or {})
    prev_status = dict(state.get("native") or {})
    now = time.time()
    today = datetime.now().strftime("%Y-%m-%d")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pid = _daemon_pid()
    daemon = _daemon_metrics(pid)
    log_text = _tail_bytes(log_path)
    builds = BUILD_RE.findall(log_text)
    build = builds[-1][0] if builds else str(state.get("build") or "")
    log_err, log_warn, log_tb, log_bytes = _log_delta(log_path, state)
    native = _latest_native_status(log_text)
    try:
        disk = shutil.disk_usage(record_dir)
        disk_free_gb = disk.free / 1024 ** 3
        disk_used_gb = disk.used / 1024 ** 3
    except OSError:
        disk_free_gb = disk_used_gb = None
    load1, load5, load15 = os.getloadavg()
    swap_mb = _swap_used_mb()
    broken = 0
    try:
        broken = sum(1 for p in Path(record_dir).iterdir()
                     if p.is_file() and p.name.endswith(".broken"))
    except OSError:
        pass
    files = _known_files(record_dir)
    rows = []
    new_files = dict(prev_files)
    new_status = dict(prev_status)
    for room, remark in rooms:
        snap_state, active, _unused = _room_snapshot(room, remark, files,
                                                     today, now)
        file_mb = growth = part_mb = ""
        file_name = ""
        if active is not None:
            file_name = active.name
            try:
                size = active.stat().st_size
            except OSError:
                size = 0
            file_mb = _num(size / 1024 ** 2, 2)
            if snap_state == "recording":
                part_mb = file_mb
            candidates = [str(active)]
            if active.name.endswith(".flv"):
                candidates.append(str(active) + ".part")
            for key in candidates:
                if key in prev_files:
                    prev_size, prev_ts = prev_files[key]
                    minutes = max((now - float(prev_ts or now)) / 60.0, 1e-6)
                    growth = _num((size - int(prev_size or 0)) / 1024 ** 2 / minutes, 2)
                    break
            new_files[str(active)] = [size, now]
        stat = dict(native.get(room) or {})
        if stat.get("native_age_s") not in ("", None):
            try:
                if float(stat["native_age_s"]) > 180:
                    stat = {}
            except (TypeError, ValueError):
                stat = {}
        if stat:
            new_status[room] = stat
        rows.append({
            "ts": ts, "room": room, "remark": remark,
            "state": snap_state, "file": file_name, "file_mb": file_mb,
            "growth_mb_min": growth, "part_mb": part_mb,
            "daemon_pid": pid or "", "build": build,
            **daemon,
            "enc_rss_mb": stat.get("enc_rss_mb", ""),
            "enc_cpu": stat.get("enc_cpu", ""),
            "py_rss_mb": stat.get("py_rss_mb", ""),
            "py_cpu_s": stat.get("py_cpu_s", ""),
            "packets": stat.get("packets", ""),
            "bytes": stat.get("bytes", ""),
            "native_age_s": stat.get("native_age_s", ""),
            "disk_free_gb": _num(disk_free_gb, 2),
            "disk_used_gb": _num(disk_used_gb, 1),
            "load1": _num(load1, 2), "load5": _num(load5, 2),
            "load15": _num(load15, 2), "swap_used_mb": swap_mb,
            "log_err": log_err, "log_warn": log_warn,
            "log_traceback": log_tb, "broken": broken,
            "log_bytes": log_bytes,
            "notes": "",
        })
    if not rows:
        rows.append({
            "ts": ts, "room": "", "remark": "", "state": "no-rooms",
            "daemon_pid": pid or "", "build": build, **daemon,
            "disk_free_gb": _num(disk_free_gb, 2),
            "disk_used_gb": _num(disk_used_gb, 1),
            "load1": _num(load1, 2), "load5": _num(load5, 2),
            "load15": _num(load15, 2), "swap_used_mb": swap_mb,
            "log_err": log_err, "log_warn": log_warn,
            "log_traceback": log_tb, "broken": broken,
            "log_bytes": log_bytes,
        })
    csv_path = Path(csv_path)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in FIELDS})
    state_out = {
        "files": new_files, "native": new_status, "build": build,
        "log_offset": log_bytes, "last_run": now,
    }
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state_out, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_path)
    return rows, csv_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="BiliRecord 直播性能采样")
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parents[1] / "bilirec.recordonly.toml"),
    )
    parser.add_argument(
        "--log", default=str(Path.home() / "Library/Logs/bilirec-record.log"))
    parser.add_argument("--csv", default="")
    parser.add_argument(
        "--state", default=str(Path.home() / ".cache/bilirec/live-metrics-state.json"))
    args = parser.parse_args(argv)
    today = datetime.now().strftime("%Y%m%d")
    csv_path = args.csv or str(
        Path.home() / f"Library/Logs/bilirec-live-metrics-{today}.csv")
    rows, path = collect(args.config, Path(args.log), args.state, csv_path)
    for row in rows:
        print(
            f"{row['ts']} room={row['room'] or '-'} {row['remark']} "
            f"state={row['state']} file_mb={row['file_mb']} "
            f"growth_mb_min={row['growth_mb_min']} "
            f"daemon_rss_mb={row.get('daemon_rss_mb', '')} "
            f"daemon_cpu={row.get('daemon_cpu_pct', '')}% "
            f"enc_rss_mb={row.get('enc_rss_mb', '')} "
            f"enc_cpu={row.get('enc_cpu', '')} "
            f"disk_free_gb={row.get('disk_free_gb', '')} "
            f"load1={row.get('load1', '')} "
            f"log_err={row.get('log_err', '')} "
            f"log_warn={row.get('log_warn', '')} "
            f"build={row.get('build', '')}")
    print(f"csv={path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
