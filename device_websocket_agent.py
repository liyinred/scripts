#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Author: wenhao
"""
设备 WebSocket 代理通信（Python 2.7 / CentOS 7 兼容）。

功能模块
1. 设备连接：生成设备标识、绑定供应商、维护心跳并执行指令，重连后补报业务进度和结果。
2. 信息采集：读取系统、硬件、网络接口及 SSH 端口信息。
3. 带宽管理：设置或解除定时上行限速，执行 iperf3 压测。
4. 业务管理：支持业务接入、切换、下线及在线修改并持久化 MAC 地址。
5. 远程终端：通过 PTY 提供交互式 Shell，支持调整终端尺寸。
"""

from __future__ import print_function

import argparse
import base64
import binascii
import tempfile
import hashlib
import json
import logging
import math
import os
import errno
import re
import select
import socket
import ssl
import struct
import subprocess
import sys
import time
import threading

try:
    from Queue import Queue, Empty
except ImportError:
    from queue import Queue, Empty

try:
    from urllib import quote
    from urlparse import urlparse
except ImportError:
    from urllib.parse import quote
    from urllib.parse import urlparse


DEFAULT_RECONNECT_DELAY = 5
DEFAULT_SOCKET_TIMEOUT = 30
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEVICE_ID_SALT = "32d950015e269bf9492d744b8f5512485293394892735c8821f2013f470a0c2e"
DEVICE_ID_VERSION = "v2"
DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}$")
PHYSICAL_BLOCK_DEVICE_PATTERN = re.compile(
    r"^(sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+)$"
)
MACHINE_ID_PATH = "/etc/machine-id"
PROC_NET_DEV_PATH = "/proc/net/dev"
SYS_CLASS_NET_PATH = "/sys/class/net"
LSBLK_DISK_KIND_COLUMNS = "NAME,TYPE,ROTA"
LSBLK_DISK_COLUMNS = "NAME,TYPE,SIZE,MOUNTPOINT,FSUSED"
LSBLK_COMPAT_DISK_COLUMNS = "NAME,TYPE,SIZE,MOUNTPOINT"
SSH_CONNECTION_PORT_COMMAND = (
    "ss -tnp | grep \":$(echo $SSH_CONNECTION | cut -d' ' -f4 | cut -d' ' -f1)\" "
    "| head -1 | awk '{print $4}' | cut -d: -f2"
)
IGNORED_PUBLIC_IP_INTERFACE_NAMES = ("lo", "docker0")
PUBLIC_IP_LOOKUP_URLS = {
    4: ("4.itdog.cn",),
    6: ("6.itdog.cn",),
}
PUBLIC_IP_LOOKUP_TIMEOUT_SECONDS = 5
DEFAULT_TERMINAL_COLUMNS = 120
DEFAULT_TERMINAL_ROWS = 32
TERMINAL_OUTPUT_CHUNK_SIZE = 4096
ENABLE_UPLOAD_LIMIT_COMMAND = (
    'curl -fSL "https://gitee.com/liyinred/scripts/raw/master/'
    'device_upload_limit.sh" | sudo bash -s -- install-cron '
    '-s {start} -e {end} -r {rate}mbit'
)
DISABLE_UPLOAD_LIMIT_COMMAND = (
    "sudo /bin/bash /usr/local/sbin/device_upload_limit.sh remove-cron"
)
IPERF3_SUMMARY_PATTERN = re.compile(
    r"^\[\s*(?:\d+|SUM)\]\s+\S+\s+sec\s+"
    r"(?P<transfer>[0-9]+(?:\.[0-9]+)?)\s+"
    r"(?P<transfer_unit>[KMGT]?Bytes)\s+"
    r"(?P<bitrate>[0-9]+(?:\.[0-9]+)?)\s+"
    r"(?P<bitrate_unit>[KMGT]?bits/sec)"
    r"(?:\s+(?P<retransmissions>[0-9]+))?\s+"
    r"(?P<role>sender|receiver)\s*$"
)
IPERF3_BITRATE_MULTIPLIERS = {
    "bits/sec": 1,
    "Kbits/sec": 1000,
    "Mbits/sec": 1000 ** 2,
    "Gbits/sec": 1000 ** 3,
    "Tbits/sec": 1000 ** 4,
}
IPERF3_TRANSFER_MULTIPLIERS = {
    "Bytes": 1,
    "KBytes": 1024,
    "MBytes": 1024 ** 2,
    "GBytes": 1024 ** 3,
    "TBytes": 1024 ** 4,
}
ESTIMATED_PACKET_BYTES = 1500.0
MAX_BANDWIDTH_TEST_DURATION_SECONDS = 3600

OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

try:
    TEXT_TYPE = unicode
    STRING_TYPES = (basestring,)
except NameError:
    TEXT_TYPE = str
    STRING_TYPES = (str,)

try:
    INTEGER_TYPES = (int, long)
except NameError:
    INTEGER_TYPES = (int,)


def read_text_file(path):
    """读取文本文件内容。"""
    try:
        with open(path, "r") as file_obj:
            content = file_obj.read().strip()
            return content or None
    except IOError:
        return None


def run_command(command, allow_nonzero=False, error_label=None, env=None, format_error=None,
                cwd=None, success_marker=None, input_data=None):
    """执行命令并返回解码后的标准输出，无输出时返回 None。

    allow_nonzero 允许非零退出码，success_marker 要求任一输出流包含指定字节串。
    失败时默认返回 None，可通过 error_label 或 format_error 抛出 RuntimeError。
    format_error 接收退出码、标准输出和标准错误，可用于脱敏。"""
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
            stdin=subprocess.PIPE if input_data is not None else None
        )
        stdout_data, stderr_data = process.communicate(input_data)
    except OSError as exc:
        if error_label:
            raise RuntimeError("无法启动%s: %s" % (error_label, exc))
        return None
    missing_marker = (success_marker and success_marker not in stdout_data
                      and success_marker not in stderr_data)
    if (process.returncode != 0 and not allow_nonzero) or missing_marker:
        if format_error is not None:
            raise RuntimeError(format_error(process.returncode, stdout_data, stderr_data))
        if error_label:
            error_text = (stderr_data or stdout_data or b"").decode("utf-8", "ignore").strip()
            raise RuntimeError(error_text or "%s执行失败，退出码 %s" % (error_label, process.returncode))
        return None
    return stdout_data.decode("utf-8", "ignore").strip() if stdout_data else None


def validate_upload_limit_config(start, end, rate):
    """接受整数小时或 HH:MM 字符串，返回 HH:MM 起止时间和正整数速率（Mbit/s）。"""
    times = []
    for value in (start, end):
        if not isinstance(value, bool) and isinstance(value, INTEGER_TYPES) and 0 <= value <= 23:
            value = "%02d:00" % value
        if not isinstance(value, STRING_TYPES) or not re.match(r"^([01][0-9]|2[0-3]):[0-5][0-9]\Z", value):
            raise ValueError("限速开始时间和结束时间必须为 HH:MM 格式")
        times.append(value)
    start, end = times
    if isinstance(rate, bool) or not isinstance(rate, INTEGER_TYPES):
        raise ValueError("限速速率必须为整数")
    if start == end:
        raise ValueError("限速开始时间和结束时间不能相同")
    if rate <= 0:
        raise ValueError("限速速率必须为正整数")
    return start, end, rate


def execute_upload_limit_command(enabled, start="20:00", end="22:00", rate=50):
    """按 enabled 安装或移除上行限速定时任务，成功时返回空字典。"""
    if enabled:
        start, end, rate = validate_upload_limit_config(start, end, rate)
        command = ENABLE_UPLOAD_LIMIT_COMMAND.format(start=start, end=end, rate=rate)
    else:
        command = DISABLE_UPLOAD_LIMIT_COMMAND
    run_command(
        ["/bin/bash", "-o", "pipefail", "-c", command], error_label="限速命令"
    )
    return {}


def validate_bandwidth_test_config(server_ip, duration_seconds):
    """校验并返回 iperf3 服务端 IPv4 地址和压测时长（秒）。"""
    normalized_server_ip = (server_ip or "").strip()
    ip_segments = normalized_server_ip.split(".")
    if len(ip_segments) != 4 or any(
        not segment.isdigit()
        or str(int(segment)) != segment
        or not 0 <= int(segment) <= 255
        for segment in ip_segments
    ):
        raise ValueError("接收端 IP 必须为完整 IPv4 地址")
    if isinstance(duration_seconds, bool) or not isinstance(
        duration_seconds, INTEGER_TYPES
    ):
        raise ValueError("压测时间必须为整数")
    if not 1 <= duration_seconds <= MAX_BANDWIDTH_TEST_DURATION_SECONDS:
        raise ValueError("压测时间必须为 1-%s 秒" % MAX_BANDWIDTH_TEST_DURATION_SECONDS)
    return normalized_server_ip, duration_seconds


def parse_iperf3_bandwidth_test_output(output):
    """从 iperf3 汇总行计算接收速率 bitrateBps 和重传率 retransmissionRate（%）。

    按每包 1500 字节估算发送包数，结合 sender 的 Retr 计算重传率，保留两位小数。"""
    summaries = {}
    for raw_line in (output or "").splitlines():
        summary_match = IPERF3_SUMMARY_PATTERN.match(raw_line.strip())
        if summary_match:
            summaries[summary_match.group("role")] = summary_match.groupdict()
    sender_summary = summaries.get("sender")
    receiver_summary = summaries.get("receiver")
    if sender_summary is None or receiver_summary is None:
        raise ValueError("iperf3 输出缺少 sender 或 receiver 汇总行")
    try:
        bitrate_bps = int(
            round(
                float(receiver_summary["bitrate"])
                * IPERF3_BITRATE_MULTIPLIERS[receiver_summary["bitrate_unit"]]
            )
        )
        sender_bytes = (
            float(sender_summary["transfer"])
            * IPERF3_TRANSFER_MULTIPLIERS[sender_summary["transfer_unit"]]
        )
        retransmissions = int(sender_summary["retransmissions"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("iperf3 汇总行数值非法")
    if bitrate_bps < 0 or sender_bytes <= 0 or retransmissions < 0:
        raise ValueError("iperf3 汇总行数值非法")
    estimated_packet_count = sender_bytes / ESTIMATED_PACKET_BYTES
    retransmission_rate = round(retransmissions / estimated_packet_count * 100, 2)
    return {
        "bitrateBps": bitrate_bps,
        "retransmissionRate": retransmission_rate,
    }


def execute_bandwidth_test(server_ip, duration_seconds):
    """执行 iperf3 压测，返回接收速率（bps）和估算重传率（%）。"""
    server_ip, duration_seconds = validate_bandwidth_test_config(
        server_ip, duration_seconds
    )
    command_environment = os.environ.copy()
    command_environment["LC_ALL"] = "C"
    output = run_command(
        ["iperf3", "-c", server_ip, "-t", str(duration_seconds)],
        error_label="iperf3", env=command_environment,
    )
    return parse_iperf3_bandwidth_test_output(output)


def parse_tcp_port(port_text):
    """解析 TCP 端口号，缺失或无效时返回 None。"""
    try:
        port = int((port_text or "").strip())
    except (TypeError, ValueError):
        return None
    if 1 <= port <= 65535:
        return port
    return None


def read_ssh_port():
    """通过 ss 和 SSH_CONNECTION 获取 SSH 本地端口，失败时默认使用 22。"""
    output = run_command(["/bin/sh", "-c", SSH_CONNECTION_PORT_COMMAND])
    return parse_tcp_port(output) or 22


def normalize_device_id(device_id):
    """规范化并校验 device_id。"""
    normalized = (device_id or "").strip()
    if not DEVICE_ID_PATTERN.match(normalized):
        raise ValueError("invalid device_id")
    return normalized


def read_machine_id():
    """读取 CentOS7 主机的 machine-id。"""
    machine_id = read_text_file(MACHINE_ID_PATH)
    if not machine_id:
        raise RuntimeError("failed to read /etc/machine-id, exit")
    return machine_id


def generate_device_id(machine_id):
    """对 salt 与 machine_id 的 SHA256 摘要前 12 字节做 URL-safe Base64 编码，生成 v2 设备标识。"""
    digest_source = DEVICE_ID_SALT + machine_id
    digest = hashlib.sha256(digest_source.encode("utf-8")).digest()
    device_id = base64.urlsafe_b64encode(digest[:12]).decode("ascii")
    return normalize_device_id(device_id)


def iter_fields(content, separator=":"):
    """逐行按首个分隔符提取非空字段名和值，保留原始顺序。"""
    for line in (content or "").splitlines():
        key, delimiter, value = line.partition(separator)
        if delimiter and key.strip():
            yield key.strip(), value.strip()


def read_os_image_version():
    """组合 os-release 的系统名和版本号，缺失时返回 Linux。"""
    fields = {key: value.strip('"').strip("'").strip()
              for key, value in iter_fields(read_text_file("/etc/os-release"), "=")
              if key in ("NAME", "VERSION_ID")}
    return " ".join(fields.get(key, "") for key in ("NAME", "VERSION_ID")).strip() or "Linux"


def collect_memory_info():
    """返回总内存和已用字节数，旧内核缺少 MemAvailable 时估算可用内存。"""
    memory = {}
    for key, value in iter_fields(read_text_file("/proc/meminfo")):
        try:
            memory[key] = int(value.split()[0])
        except (IndexError, ValueError):
            continue
    total = memory.get("MemTotal")
    available = memory.get("MemAvailable")
    if available is None and "MemFree" in memory:
        available = memory["MemFree"] + memory.get("Buffers", 0) + memory.get("Cached", 0)
    used = None
    if total is not None and available is not None:
        used = max(0, total - available) * 1024
    return {"totalMemory": None if total is None else total * 1024, "usedMemory": used}


def collect_cpu_info():
    """读取 CPU 架构、线程和物理核心数，拓扑缺失时用线程数代替核心数。"""
    output = run_command(["/bin/sh", "-c", "LC_ALL=C lscpu"])
    fields = {key.lower(): value for key, value in iter_fields(output)}
    arch = fields.get("architecture", "").lower() or None
    aliases = {
        "x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm", "armv6l": "arm",
        "i386": "386", "i486": "386", "i586": "386", "i686": "386",
    }
    threads = parse_nonnegative_int(fields.get("cpu(s)")) or None
    sockets = parse_nonnegative_int(fields.get("socket(s)"))
    cores = parse_nonnegative_int(fields.get("core(s) per socket"))
    return {
        "cpuArchitecture": aliases.get(arch, arch),
        "cpuThreads": threads,
        "cpuCores": sockets * cores if sockets and cores else threads,
    }


def is_physical_block_device(device_name):
    """判断 block device 是否为需要统计的物理磁盘。"""
    return bool(PHYSICAL_BLOCK_DEVICE_PATTERN.match(device_name or ""))


def disk_parent_name(fields):
    """返回磁盘或分区对应的物理盘名，忽略逻辑卷等其他设备。"""
    name = fields.get("NAME", "")
    if fields.get("TYPE") == "disk":
        return name if is_physical_block_device(name) else None
    match = re.match(r"^(?:(nvme\d+n\d+)p|((?:sd|hd|vd|xvd)[a-z]+))\d+$", name)
    return (match.group(1) or match.group(2)) if match else None


def parse_lsblk_disk_kinds(output):
    """根据 lsblk 的 ROTA 值识别物理磁盘类型。"""
    kinds = {}
    for line in (output or "").splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        name, kind, rota = parts
        if kind == "disk" and is_physical_block_device(name) and rota in ("0", "1"):
            kinds[name] = "ssd" if rota == "0" else "hdd"
    return kinds


def parse_nonnegative_int(value):
    """解析非负整数，无效时返回 None。"""
    try:
        numeric_value = int(value)
    except (TypeError, ValueError):
        return None
    return numeric_value if numeric_value >= 0 else None


def parse_nonnegative_float(value):
    """解析有限的非负浮点数，无效时返回 None。"""
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return None
    if numeric_value < 0 or math.isnan(numeric_value) or math.isinf(numeric_value):
        return None
    return numeric_value


def parse_iostat_disk_iops(output):
    """按列名读取最后一轮 iostat 采样，忽略缺失或无效的读写 IOPS。"""
    sample = {}
    columns = []
    for line in (output or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0].rstrip(":") == "Device":
            columns = parts
            sample = {}
        elif is_physical_block_device(parts[0]):
            values = dict(zip(columns, parts))
            read = parse_nonnegative_float(values.get("r/s"))
            write = parse_nonnegative_float(values.get("w/s"))
            if read is not None and write is not None:
                sample[parts[0]] = {"readIops": read, "writeIops": write}
    return sample


def parse_smart_health(output):
    """从 smartctl -H 输出识别磁盘状态，返回 PASSED、FAILED 或 UNKNOWN。"""
    normalized_output = (output or "").upper()
    if re.search(r"(?:RESULT|STATUS)\s*:\s*(?:PASSED|OK)\b", normalized_output):
        return "PASSED"
    if re.search(r"(?:RESULT|STATUS)\s*:\s*(?:FAILED|BAD)\b", normalized_output):
        return "FAILED"
    return "UNKNOWN"


def parse_ssd_health_percentage(output):
    """用 100 减去 Percentage Used 得到 SSD 剩余健康度（0～100%），字段缺失时返回 None。"""
    matched = re.search(r"Percentage Used\s*:\s*(\d+)\s*%", output or "", re.I)
    if not matched:
        return None
    return max(0, min(100, 100 - int(matched.group(1))))


def collect_mountpoint_used_bytes(mountpoint):
    """读取 df 末行的挂载点已用字节数，未挂载或解析失败时返回 None。"""
    if not (mountpoint or "").startswith("/"):
        return None
    output = run_command(["df", "-B1", "-P", mountpoint])
    lines = [line for line in (output or "").splitlines() if line.strip()]
    columns = lines[-1].split() if len(lines) >= 2 else []
    return parse_nonnegative_int(columns[2]) if len(columns) >= 6 else None


def collect_disk_used_bytes(rows):
    """按物理盘汇总占用，整盘没有有效 df 结果时才采用 lsblk 的 FSUSED。"""
    mounted = {}
    fallback = {}
    for fields in rows:
        name = disk_parent_name(fields)
        if not name:
            continue
        used = parse_nonnegative_int(fields.get("FSUSED")) or 0
        if fields.get("TYPE") == "disk":
            fallback[name] = used
        else:
            fallback[name] = fallback.get(name, 0) + used
        measured = collect_mountpoint_used_bytes(fields.get("MOUNTPOINT"))
        if measured is not None:
            mounted[name] = mounted.get(name, 0) + measured
    fallback.update(mounted)
    return fallback


def collect_disk_health(device_name, disk_type):
    """SSD 优先返回剩余健康度百分比，其他情况返回 SMART 状态。"""
    path = "/dev/" + device_name
    if disk_type == "SSD":
        output = run_command(["smartctl", "-a", path], allow_nonzero=True)
        percentage = parse_ssd_health_percentage(output)
        if percentage is not None:
            return percentage
    return parse_smart_health(run_command(["smartctl", "-H", path], allow_nonzero=True))


def collect_disk_info():
    """汇总 SSD/HDD 数量、容量和明细，兼容不支持 FSUSED 的 lsblk。"""
    kinds_output = run_command(["lsblk", "-dn", "-o", LSBLK_DISK_KIND_COLUMNS])
    command = ["lsblk", "-P", "-b", "-n", "-o"]
    output = run_command(command + [LSBLK_DISK_COLUMNS])
    if not output:
        output = run_command(command + [LSBLK_COMPAT_DISK_COLUMNS])
    # 查询失败返回 None，查询成功但没有对应类型的磁盘时返回 0。
    initial = 0 if kinds_output and output else None
    info = {
        "ssdTotalDisk": initial, "hddTotalDisk": initial,
        "ssdCount": initial, "hddCount": initial, "diskDetails": [],
    }
    if initial is None:
        return info

    kinds = parse_lsblk_disk_kinds(kinds_output)
    rows = [dict(re.findall(r'([A-Z]+)="([^"]*)"', line)) for line in output.splitlines()]
    used = collect_disk_used_bytes(rows)
    iops = parse_iostat_disk_iops(run_command(["/bin/sh", "-c", "LC_ALL=C iostat -dx 1 2"]))
    for fields in rows:
        name = fields.get("NAME")
        if fields.get("TYPE") != "disk" or name not in kinds:
            continue
        try:
            size = int(fields.get("SIZE", ""))
        except ValueError:
            continue
        kind = kinds[name]
        info[kind + "Count"] += 1
        info[kind + "TotalDisk"] += size
        disk_type = kind.upper()
        detail = {
            "name": name, "type": disk_type, "totalBytes": size,
            "usedBytes": min(used.get(name, 0), size),
            "health": collect_disk_health(name, disk_type),
            "readIops": None, "writeIops": None,
        }
        detail.update(iops.get(name, {}))
        info["diskDetails"].append(detail)
    return info


def normalize_mac_address(mac_address):
    """规范化 MAC 地址文本。"""
    normalized = (mac_address or "").strip().lower()
    if not re.match(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$", normalized):
        return None
    if normalized == "00:00:00:00:00:00":
        return None
    return normalized


def read_network_interface_mac(interface_name):
    """读取单个网络接口的 MAC 地址。"""
    address_path = os.path.join(SYS_CLASS_NET_PATH, interface_name, "address")
    return normalize_mac_address(read_text_file(address_path))


def collect_base_network_interfaces():
    """按原始顺序返回有效接口的名称和 MAC 地址。"""
    interfaces = []
    for name, _ in iter_fields(read_text_file(PROC_NET_DEV_PATH)):
        if name in IGNORED_PUBLIC_IP_INTERFACE_NAMES:
            continue
        mac = read_network_interface_mac(name)
        if mac:
            interfaces.append({"name": name, "macAddress": mac})
    return interfaces


def collect_network_interface_mac_addresses():
    """按接口顺序返回去重后的 MAC 地址列表。"""
    addresses = []
    seen = set()
    for interface in collect_base_network_interfaces():
        mac = interface["macAddress"]
        if mac not in seen:
            seen.add(mac)
            addresses.append(mac)
    return addresses


def collect_interface_ipv6_addresses():
    """一次读取所有接口的 IPv6 地址，按接口名分组返回。"""
    addresses = {}
    for line in (read_text_file("/proc/net/if_inet6") or "").splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        raw_address = parts[0]
        if len(raw_address) != 32:
            continue
        interface_addresses = addresses.setdefault(parts[-1], [])
        chunks = [raw_address[index : index + 4] for index in range(0, 32, 4)]
        try:
            packed_address = socket.inet_pton(socket.AF_INET6, ":".join(chunks))
            interface_addresses.append(socket.inet_ntop(socket.AF_INET6, packed_address))
        except (AttributeError, socket.error):
            interface_addresses.append(":".join(chunks))
    return addresses


def collect_public_ip(ip_version, interface_name=None):
    """查询公网地址，指定接口时逐个尝试查询源并校验 IP 版本。"""
    if interface_name in IGNORED_PUBLIC_IP_INTERFACE_NAMES:
        return None
    command = ["curl", "-%s" % ip_version]
    if interface_name:
        command.extend(["--interface", interface_name, "-s"])
    command.extend(["--max-time", str(PUBLIC_IP_LOOKUP_TIMEOUT_SECONDS)])
    family = socket.AF_INET if ip_version == 4 else socket.AF_INET6
    for url in PUBLIC_IP_LOOKUP_URLS.get(ip_version, ()):
        address = run_command(command + [url])
        if not interface_name:
            return address
        if not address:
            continue
        try:
            socket.inet_pton(family, address.strip())
        except (AttributeError, socket.error):
            continue
        return address.strip()
    return None


def collect_network_interfaces():
    """采集有效接口的名称、MAC、本地 IPv6 和公网 IPv4/IPv6，本地 IPv4 列表留空。"""
    interfaces = collect_base_network_interfaces()
    ipv6_addresses = collect_interface_ipv6_addresses()
    for interface in interfaces:
        name = interface["name"]
        interface.update({
            "ipv4Addresses": [],
            "ipv6Addresses": ipv6_addresses.get(name, []),
            "publicIpv4": collect_public_ip(4, name),
            "publicIpv6": collect_public_ip(6, name),
        })
    return interfaces


def collect_system_info():
    """按后端字段约定汇总 CPU、磁盘、内存、系统版本和网络信息。"""
    info = collect_cpu_info()
    info.update(collect_disk_info())
    info.update(collect_memory_info())
    info.update({
        "osImageVersion": read_os_image_version(),
        "macAddresses": collect_network_interface_mac_addresses(),
        "publicIpv4": collect_public_ip(4),
    })
    return info


def collect_acceptance_info():
    """返回设备验收单所需的网络接口明细和 SSH 端口。"""
    return {
        "networkInterfaces": collect_network_interfaces(),
        "sshPort": read_ssh_port(),
    }


def build_websocket_url(server_url, device_id, machine_id):
    """构造设备 WebSocket URL，附加 machine-id 和设备标识版本。"""
    parsed_url = urlparse(server_url)
    if not parsed_url.scheme or not parsed_url.netloc:
        raise ValueError("server_url must include scheme and host")
    if parsed_url.scheme in ("http", "ws"):
        scheme = "ws"
    elif parsed_url.scheme in ("https", "wss"):
        scheme = "wss"
    else:
        raise ValueError("server_url scheme must be http, https, ws or wss")
    base_path = parsed_url.path.rstrip("/")
    if base_path.endswith("/api"):
        api_path = base_path
    else:
        api_path = base_path + "/api"
    return "%s://%s%s/device-connections/%s/ws?machine-id=%s&id-version=%s" % (
        scheme,
        parsed_url.netloc,
        api_path,
        device_id,
        quote(machine_id, safe=""),
        quote(DEVICE_ID_VERSION, safe=""),
    )


def bind_supplier(websocket_url, machine_id, token):
    """复用连接地址和设备身份，通过一次性 HTTP 请求绑定供应商，凭据只走标准输入。"""
    if not re.match(r"^(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9]{6}\Z", token):
        raise ValueError("供应商 token 必须为六位英文字母和数字的组合")
    parsed = urlparse(websocket_url)
    scheme = "https" if parsed.scheme == "wss" else "http"
    url = "%s://%s%s/bind-supplier" % (scheme, parsed.netloc, parsed.path.rsplit("/", 1)[0])
    payload = json.dumps({"machineId": machine_id, "token": token}).encode("utf-8")
    response = run_command(
        ["curl", "-q", "-fsS", "--max-time", "30", "-H", "Content-Type: application/json",
         "--data-binary", "@-", url],
        input_data=payload, error_label="供应商认证"
    )
    result = json.loads(response or "{}")
    if not isinstance(result, dict) or result.get("data") is not True or result.get("code") != 200:
        raise RuntimeError("未收到供应商绑定成功确认")


def parse_websocket_url(websocket_url):
    """解析 WebSocket URL。"""
    parsed_url = urlparse(websocket_url)
    if parsed_url.scheme not in ("ws", "wss"):
        raise ValueError("websocket url scheme must be ws or wss")
    if not parsed_url.hostname:
        raise ValueError("websocket url missing hostname")
    port = parsed_url.port
    if port is None:
        port = 443 if parsed_url.scheme == "wss" else 80
    path = parsed_url.path or "/"
    if parsed_url.query:
        path += "?" + parsed_url.query
    return parsed_url.scheme, parsed_url.hostname, port, path


def create_socket_connection(scheme, host, port, timeout_seconds):
    """建立 TCP 连接，使用 wss 时启用 TLS，返回已连接的 socket。"""
    raw_socket = socket.create_connection((host, port), timeout_seconds)
    if scheme != "wss":
        return raw_socket
    try:
        if hasattr(ssl, "SSLContext"):
            context = ssl.SSLContext(ssl.PROTOCOL_SSLv23)
            return context.wrap_socket(raw_socket, server_hostname=host)
        return ssl.wrap_socket(raw_socket)
    except Exception:
        raw_socket.close()
        raise


def read_http_headers(sock):
    """读取 HTTP 响应头，返回头部文本和已读到的后续字节。"""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("empty websocket handshake response")
        data += chunk
        if data.find(b"\r\n\r\n") > 65536 or (
            b"\r\n\r\n" not in data and len(data) > 65536
        ):
            raise RuntimeError("websocket handshake response header too large")
    headers, remaining = data.split(b"\r\n\r\n", 1)
    return headers.decode("iso-8859-1"), remaining


def parse_header_map(header_text):
    """解析 HTTP 响应头为大小写无关的字典。"""
    headers = {}
    for line in header_text.split("\r\n")[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    return headers


def perform_websocket_handshake(sock, host, port, path):
    """完成 WebSocket 握手并返回响应头之后已读取的字节。"""
    nonce = base64.b64encode(os.urandom(16)).decode("ascii")
    host_header = host if port in (80, 443) else "%s:%s" % (host, port)
    request = (
        "GET %s HTTP/1.1\r\n"
        "Host: %s\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: %s\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ) % (path, host_header, nonce)
    if isinstance(request, TEXT_TYPE):
        request = request.encode("ascii")
    sock.sendall(request)
    header_text, remaining = read_http_headers(sock)
    status_line = header_text.split("\r\n", 1)[0]
    if " 101 " not in status_line:
        raise RuntimeError("websocket handshake failed: %s" % status_line)
    headers = parse_header_map(header_text)
    expected_accept = base64.b64encode(
        hashlib.sha1((nonce + WEBSOCKET_GUID).encode("ascii")).digest()
    ).decode("ascii")
    actual_accept = headers.get("sec-websocket-accept")
    if actual_accept != expected_accept:
        raise RuntimeError("websocket Sec-WebSocket-Accept validation failed")
    return remaining


def mask_payload(payload, mask_key):
    """用 mask_key 对载荷进行异或运算，添加或移除掩码。"""
    key = bytearray(mask_key)
    return bytes(bytearray(
        value ^ key[index % 4]
        for index, value in enumerate(bytearray(payload))
    ))


def send_websocket_frame(sock, opcode, payload):
    """按指定操作码发送带掩码的 WebSocket 帧。"""
    if isinstance(payload, TEXT_TYPE):
        payload = payload.encode("utf-8")
    payload_length = len(payload)
    first_byte = 0x80 | opcode
    mask_bit = 0x80
    if payload_length < 126:
        header = struct.pack("!BB", first_byte, mask_bit | payload_length)
    elif payload_length <= 0xFFFF:
        header = struct.pack("!BBH", first_byte, mask_bit | 126, payload_length)
    else:
        header = struct.pack("!BBQ", first_byte, mask_bit | 127, payload_length)
    mask_key = os.urandom(4)
    sock.sendall(header + mask_key + mask_payload(payload, mask_key))


class WebSocketReader(object):
    """保留尚未完整接收的帧及文本分片。"""

    def __init__(self, data=b""):
        """用握手后剩余的字节初始化接收缓冲区。"""
        self.buffer = data
        self.fragments = []
        self.fragmented = False
        self.network_probe = None

    def receive(self, sock):
        """解析缓冲区中的完整帧并回复 Ping，返回文本消息列表，其中 None 表示关闭。"""
        messages = []
        while len(self.buffer) >= 2:
            first, second = struct.unpack("!BB", self.buffer[:2])
            fin, opcode = bool(first & 0x80), first & 0x0F
            length, offset = second & 0x7F, 2
            if length in (126, 127):
                size = 2 if length == 126 else 8
                if len(self.buffer) < offset + size:
                    break
                length = struct.unpack(
                    "!H" if size == 2 else "!Q", self.buffer[2:2 + size]
                )[0]
                offset += size
            masked = bool(second & 0x80)
            payload_offset = offset + (4 if masked else 0)
            if len(self.buffer) < payload_offset + length:
                break
            payload = self.buffer[payload_offset:payload_offset + length]
            if masked:
                payload = mask_payload(payload, self.buffer[offset:offset + 4])
            self.buffer = self.buffer[payload_offset + length:]
            if opcode == OPCODE_CLOSE:
                messages.append(None)
                break
            if opcode == OPCODE_PING:
                send_websocket_frame(sock, OPCODE_PONG, payload)
                continue
            if opcode == OPCODE_PONG:
                if self.network_probe and payload == self.network_probe[0]:
                    self.network_probe[1].set()
                continue
            if opcode == OPCODE_TEXT and not self.fragmented:
                self.fragments = [payload]
            elif opcode == OPCODE_CONTINUATION and self.fragmented:
                self.fragments.append(payload)
            else:
                raise RuntimeError("unsupported websocket frame opcode=%s" % opcode)
            self.fragmented = not fin
            if fin:
                messages.append(b"".join(self.fragments).decode("utf-8", "ignore"))
                self.fragments = []
        return messages


def send_json_message(sock, payload):
    """通过 WebSocket 发送 JSON 文本消息。"""
    message = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if isinstance(message, TEXT_TYPE):
        message = message.encode("utf-8")
    send_websocket_frame(sock, OPCODE_TEXT, message)


BUSINESS_TOKENS = {"PCDN": "9b3bc1", "ACDN": "731de3"}
BUSINESS_CONFIG_PATH = "/etc/pcdn/pcdn.conf"
VLAN_APPLY_PATH = "/usr/local/libexec/batch_vlan_setup_apply"
IFCFG_DIR = "/etc/sysconfig/network-scripts"
MAC_COMMAND = "change_business_macs_persistent"
JOIN_COMMAND = "join_business_accepted_persistent"
OFFLINE_COMMAND = "offline_business_with_cleanup"
RESUMABLE_COMMANDS = (MAC_COMMAND, JOIN_COMMAND, OFFLINE_COMMAND)
INSTALLER_VERSION = "0.7.24"
INSTALLER_NAME = "installer-%s.tar.gz" % INSTALLER_VERSION
INSTALLER_DIR = "/root/installer-amd64-%s" % INSTALLER_VERSION
INSTALLER_URL = "https://pcdn-tx-1327241258.cos.ap-guangzhou.myqcloud.com/" + INSTALLER_NAME
TRAFFIC_INSTALLER_URL = "https://gitee.com/liyinred/scripts/raw/master/net_traffic_monitor.sh"
TRAFFIC_UPLOAD_URL = "http://193.112.177.41:8000/api/traffic/upload"
INSTALLER_NETWORK_WAIT_SECONDS = 300
NETWORK_PROBE_INTERVAL_SECONDS = 5

# 清理路径固定，不拼接请求参数。
BUSINESS_CLEANUP = r"""
set -eu
cd /root
for dir in pcdn_index_data storage{1..20}_ssd; do
    [[ -d "/pcdn_data/$dir" ]] || continue
    find "/pcdn_data/$dir" -mindepth 1 -delete
done
for dir in pcdn_index_data storage{1..10}_hdd; do
    [[ -d "/pcdn_data_hdd/$dir" ]] || continue
    find "/pcdn_data_hdd/$dir" -mindepth 1 -delete
done
# 仅在 kubelet 服务不存在时跳过，查询异常或停止失败时中止清理。
kubelet_state=$(systemctl show kubelet.service -p LoadState)
case "$kubelet_state" in
    LoadState=not-found) ;;
    LoadState=loaded) systemctl stop kubelet.service ;;
    *)
        echo "Unexpected kubelet service state: $kubelet_state" >&2
        exit 1
        ;;
esac
# 重试时上一次清理可能已停止 Docker，仅在明确停止时跳过守护进程命令。
docker_state=$(systemctl show docker.service -p ActiveState)
case "$docker_state" in
    ActiveState=active)
        containers=$(docker ps -aq)
        if [[ -n "$containers" ]]; then docker rm -f $containers; fi
        ;;
    ActiveState=inactive) ;;
    *)
        echo "Unexpected Docker service state: $docker_state" >&2
        exit 1
        ;;
esac
rm -rf /tmp/*
journalctl --vacuum-time=3d
# 保留原命令的短路行为，-delete 只作用于 .old。
find /var/log -name '*.gz' -o -name '*.old' -delete
if [[ "$docker_state" == ActiveState=active ]]; then
    docker image prune -a -f
fi
# 保留挂载点及其父目录，只清空 Secret tmpfs 内的文件和子目录。
pods=/var/lib/kubelet/pods
if [[ -d "$pods" ]]; then
    mounts=$(findmnt -rn -o TARGET,FSTYPE)
    secret_path='^[^/]+/volumes/kubernetes\.io~secret/[^/]+$'
    filters=(-mindepth 1 -xdev)
    while read -r target fstype; do
        [[ "$target" == "$pods/"* ]] || continue
        filters+=('!' -path "$target")
        relative=${target#"$pods/"}
        if [[ "$fstype" == tmpfs && "$relative" =~ $secret_path ]]; then
            find "$target" -xdev -mindepth 1 -delete
        else
            # 同一文件系统的 bind mount 无法仅靠 -xdev 排除。
            filters+=('!' -path "$target/*")
        fi
    done <<< "$mounts"
    # -delete 按深度优先遍历，仅删除已清空的目录，保留挂载点的祖先。
    find "$pods" "${filters[@]}" \( '!' -type d -o -empty \) -delete
fi
systemctl stop docker
rm -rf /var/lib/docker/*
"""


# CentOS 7 的 Python 2.7 无内置 ipaddress，按网络前缀排除非公网地址。
NON_PUBLIC_IPV4 = (
    ("0.0.0.0", 8), ("10.0.0.0", 8), ("100.64.0.0", 10), ("127.0.0.0", 8),
    ("169.254.0.0", 16), ("172.16.0.0", 12), ("192.0.0.0", 24),
    ("192.0.2.0", 24), ("192.88.99.0", 24), ("192.168.0.0", 16),
    ("198.18.0.0", 15), ("198.51.100.0", 24), ("203.0.113.0", 24),
    ("224.0.0.0", 3),
)


NON_PUBLIC_IPV6 = (
    ("2001::", 23), ("2001:db8::", 32), ("2002::", 16), ("3fff::", 20),
)


def is_public_binding(address):
    """判断本地地址是否为公网单播地址，排除私网、共享及文档等特殊网段。"""
    if address in ("192.0.0.9", "192.0.0.10"):
        return True
    family, excluded = socket.AF_INET, NON_PUBLIC_IPV4
    if ":" in address:
        family, excluded = socket.AF_INET6, NON_PUBLIC_IPV6
    try:
        packed = socket.inet_pton(family, address)
    except socket.error:
        return False
    value = int(binascii.hexlify(packed), 16)
    # IPv6 只接受 2000::/3 中的全球单播地址。
    if family == socket.AF_INET6 and value >> 125 != 1:
        return False
    for network, bits in excluded:
        start = int(binascii.hexlify(socket.inet_pton(family, network)), 16)
        shift = len(packed) * 8 - bits
        if value >> shift == start >> shift:
            return False
    return True


def parse_route_interfaces(line):
    """提取路由记录中的全部出口，包含多路径路由的各个下一跳。"""
    devices = set(re.findall(r"(?:^|\s)dev\s+([^\s\\]+)", line))
    if not devices:
        raise RuntimeError("无法识别路由出口，已停止业务操作")
    return devices


def collect_default_route_interfaces():
    """分别选取 IPv4、IPv6 主表中最低 Metric 的全部默认出口，缺省 Metric 为 0。"""
    names = set()
    for family in ("-4", "-6"):
        output = run_command(["ip", family, "-o", "route", "show", "table", "main",
                              "exact", "default"], error_label="读取默认路由")
        best_metric = None
        preferred = set()
        for line in (output or "").splitlines():
            if line.startswith(("blackhole ", "unreachable ", "prohibit ", "throw ")):
                continue
            match = re.search(r"\bmetric\s+(\d+)", line)
            metric = int(match.group(1)) if match else 0
            if best_metric is None or metric < best_metric:
                best_metric = metric
                preferred.clear()
            if metric == best_metric:
                preferred.update(parse_route_interfaces(line))
        names.update(preferred)
    return names


def collect_protected_interfaces(local_ip, peer_ip):
    """合并首选默认出口和按 WebSocket 实际源、目的地址查询的管理出口。"""
    protected = collect_default_route_interfaces()
    family = "-6" if ":" in peer_ip else "-4"
    route = run_command(["ip", family, "-o", "route", "get", peer_ip, "from", local_ip],
                        error_label="查询 WebSocket 管理出口")
    protected.update(parse_route_interfaces(route or ""))
    return protected


def ensure_business_route_safe(name, confirmed, protected):
    """仅允许已确认断网风险的接口修改首选默认出口或管理出口。"""
    if name in protected and name not in confirmed:
        raise ValueError("所选接口为默认路由或管理出口，请重新选择并确认断网风险")


def collect_business_interfaces(read_protected):
    """按接口保留首个有效公网 IPv4、IPv6，复用默认路由标记保护管理出口。"""
    output = run_command(["ip", "-o", "addr", "show", "scope", "global"],
                         error_label="读取本机网络地址")
    addresses = {}
    for line in (output or "").splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] not in ("inet", "inet6"):
            continue
        if "tentative" in fields or "dadfailed" in fields:
            continue
        address = fields[3].split("/")[0]
        if is_public_binding(address):
            name = fields[1].split("@")[0]
            key = "publicIpv4" if fields[2] == "inet" else "publicIpv6"
            addresses.setdefault(name, {}).setdefault(key, address)
    protected = read_protected()
    return [dict(item, isDefaultRoute=item["name"] in protected, **addresses[item["name"]])
            for item in collect_base_network_interfaces() if item["name"] in addresses]


def validate_business_interfaces(interfaces, read_protected):
    """核对接口快照和受保护出口，返回有序接口名及已确认风险的接口集合。"""
    confirmed = set(item["name"] for item in interfaces
                    if item.get("defaultRouteConfirmed") is True)
    snapshot = collect_business_interfaces(read_protected)
    current = dict((item["name"], item["macAddress"]) for item in snapshot)
    defaults = set(item["name"] for item in snapshot if item["isDefaultRoute"])
    names = []
    for item in interfaces:
        name = item["name"]
        if (name not in current or name in names or re.search(r"[,\s/]", name)
                or current[name] != item["macAddress"]):
            raise ValueError("公网 IP 绑定、接口或 MAC 已变化，请重新选择")
        ensure_business_route_safe(name, confirmed, defaults)
        names.append(name)
    if not names:
        raise ValueError("请选择网络接口")
    return names, confirmed


def generate_business_mac():
    """预生成本地单播 MAC，供验收单与实际接入共用。"""
    octets = bytearray(os.urandom(6))
    # 首字节仅固定本地管理位和单播位，其余位保留随机值。
    octets[0] = (octets[0] & 0xfc) | 0x02
    return ":".join("%02x" % octet for octet in octets)


def update_vlan_config(content, name, mac):
    """同步项目 VLAN 重放脚本中的配置记录和执行参数，未管理该接口时返回 None。"""
    lines = content.splitlines(True)
    records = []
    commands = []
    for index, line in enumerate(lines):
        fields = line.split()
        if (fields[4:5] == [name] and fields[0] == "#"
                and fields[1] in ("BATCH_VLAN_CONFIG_V1", "BATCH_VLAN_CONFIG_V2")):
            records.append(index)
        if fields[:1] == ["ensure_vlan"] and fields[2:3] == [name]:
            commands.append(index)
    if not records and not commands:
        return None
    if len(records) != 1 or len(commands) != 1:
        raise ValueError("VLAN 重放配置不完整或重复")
    record, command = records[0], commands[0]
    fields = lines[record].split()
    args = lines[command].split()
    if (len(fields) < 6 or not normalize_mac_address(fields[5])
            or args[1:5] != [fields[2], name, fields[3], fields[5]]):
        raise ValueError("VLAN 重放配置与启动命令不一致")
    for index in (record, command):
        lines[index] = lines[index].replace(fields[5], mac, 1)
    return "".join(lines)


def update_ifcfg(content, name, mac):
    """更新 network-scripts 的 MACADDR，保留用于匹配物理设备的 HWADDR。"""
    device = re.findall(r"(?m)^[ \t]*DEVICE[ \t]*=([^\n#]*)", content)
    if device and [value.strip().strip("'\"") for value in device] != [name]:
        raise ValueError("ifcfg 的 DEVICE 与目标接口不一致")
    pattern = r"(?m)^[ \t]*(?:export[ \t]+)?MACADDR[ \t]*=[^\n]*"
    setting = "MACADDR=" + mac
    updated, count = re.subn(pattern, setting, content)
    if count > 1:
        raise ValueError("ifcfg 存在重复 MACADDR")
    return updated if count else content.rstrip("\n") + "\n" + setting + "\n"


def file_mac_update(path, transform, name, mac):
    """生成可回滚的文件更新，保留属主及权限，同目录原子替换并回读。"""
    if os.path.islink(path) or not os.path.isfile(path):
        raise ValueError("未找到可安全更新的网络配置文件：%s" % path)

    def read():
        """按字节读取原文件，保留非 UTF-8 注释。"""
        with open(path, "rb") as source:
            return source.read()

    original = read()
    updated = transform(original.decode("latin1"), name, mac)
    if updated is None:
        return None
    updated = updated.encode("latin1")
    metadata = os.stat(path)

    def write(restore=False):
        """仅替换预期版本，避免回滚时覆盖外部修改。"""
        before, after = (updated, original) if restore else (original, updated)
        current = read()
        if current == after:
            return
        if current != before:
            raise RuntimeError("网络配置已被其他进程修改")
        temp = tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False)
        try:
            with temp:
                temp.write(after)
                temp.flush()
                os.fchown(temp.fileno(), metadata.st_uid, metadata.st_gid)
                os.fchmod(temp.fileno(), metadata.st_mode & 0o777)
                os.fsync(temp.fileno())
            os.rename(temp.name, path)
        finally:
            if os.path.exists(temp.name):
                os.unlink(temp.name)
        if read() != after:
            raise RuntimeError("网络配置写入校验失败")

    return write


def prepare_mac_update(name, mac):
    """优先更新 VLAN 重放配置，其余接口使用 ifcfg，返回可回滚的写入函数。"""
    if not re.match(r"^[a-zA-Z0-9_.-]{1,15}\Z", name) or not normalize_mac_address(mac):
        raise ValueError("接口名或目标 MAC 无效")
    if os.path.exists(VLAN_APPLY_PATH):
        update = file_mac_update(VLAN_APPLY_PATH, update_vlan_config, name, mac)
        if update:
            run_command(["systemctl", "is-enabled", "batch_vlan_setup.service"],
                        error_label="检查 VLAN 开机重放服务")
            return update

    path = os.path.join(IFCFG_DIR, "ifcfg-" + name)
    return file_mac_update(path, update_ifcfg, name, mac)


def prepare_business_acceptance(read_protected, selected=()):
    """预检接口持久化配置，返回验收 MAC 和代理支持的接入能力。"""
    interfaces = collect_business_interfaces(read_protected)
    for item in interfaces:
        item["plannedMac"] = generate_business_mac()
        if item["name"] in selected:
            prepare_mac_update(item["name"], item["plannedMac"])
    return {"networkInterfaces": interfaces, "sshPort": read_ssh_port(),
            "supportsCompanyCheck": True, "supportsPersistentMac": True,
            "supportsTrafficMonitor": True}


def change_business_mac(name, confirmed, mac, read_protected):
    """先保存启动配置，再在线改址并回读，失败时回滚当前接口。"""
    update = prepare_mac_update(name, mac)
    original = read_network_interface_mac(name)
    if not original:
        raise RuntimeError("无法读取原网卡 MAC")
    ensure_business_route_safe(name, confirmed, read_protected())
    command = ["ip", "link", "set", "dev", name, "address"]
    attempted = False
    try:
        update()
        ensure_business_route_safe(name, confirmed, read_protected())
        attempted = True
        run_command(command + [mac], error_label="在线修改 MAC")
        if read_network_interface_mac(name) != mac:
            raise RuntimeError("网卡 MAC 校验失败")
    except Exception as exc:
        errors = []
        try:
            update(True)
        except Exception as rollback:
            errors.append(exception_text(rollback))
        if attempted and read_network_interface_mac(name) != original:
            try:
                run_command(command + [original], error_label="恢复网卡 MAC")
                if read_network_interface_mac(name) != original:
                    raise RuntimeError("原网卡 MAC 恢复校验失败")
            except Exception as rollback:
                errors.append(exception_text(rollback))
        if errors:
            raise RuntimeError(u"%s，回滚失败：%s" % (exception_text(exc), u"；".join(errors)))
        raise
    return mac


def apply_business_macs(names, macs, confirmed, read_protected):
    """按接口顺序持久化并在线改址，遇错停止，返回已确认的变更及失败原因。"""
    if len(names) != len(macs):
        raise ValueError("接口与目标 MAC 数量不符")
    changes = []
    for name, mac in zip(names, macs):
        try:
            change_business_mac(name, confirmed, mac, read_protected)
        except Exception as exc:
            return {"macChanges": changes, "error": u"%s 改址未确认：%s" % (
                name, exception_text(exc))}
        changes.append({"name": name, "macAddress": mac})
    return {"macChanges": changes}


def change_business_macs(interfaces, read_protected):
    """独立换址时为每个接口生成与本机现有地址及本批次均不重复的 MAC。"""
    names, confirmed = validate_business_interfaces(interfaces, read_protected)
    used = set(collect_network_interface_mac_addresses())
    macs = []
    while len(macs) < len(names):
        mac = generate_business_mac()
        if mac not in used:
            used.add(mac)
            macs.append(mac)
    return apply_business_macs(names, macs, confirmed, read_protected)


def write_business_config(names, macs):
    """按相同顺序原子覆盖业务 MAC 和接口配置。"""
    directory = os.path.dirname(BUSINESS_CONFIG_PATH)
    if not os.path.isdir(directory):
        os.makedirs(directory)
    content = "macs %s\nnics %s\n" % (",".join(macs), ",".join(names))
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as config:
        config.write(content.encode("utf-8"))
    os.rename(config.name, BUSINESS_CONFIG_PATH)


def verify_business_company():
    """接入后读取最终配置，要求至少一条完整的 company 指令匹配允许值。"""
    content = read_text_file(BUSINESS_CONFIG_PATH)
    if not content:
        raise RuntimeError(u"无法读取 /etc/pcdn/pcdn.conf 或文件为空，请检查安装结果")
    for line in content.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "company" and fields[1] in ("XiaoHeZhuanXian", "XiaoHe"):
            return
    raise RuntimeError(u"/etc/pcdn/pcdn.conf 未找到有效配置：company XiaoHeZhuanXian 或 company XiaoHe")


def format_join_error(code, stdout, stderr):
    """保留 edgeadm 退出码及两路输出尾部，去除终端颜色和业务凭据。"""
    parts = [u"edgeadm join 执行失败，退出码 %s" % code if code else
             u"edgeadm join 退出码为 0，但未输出安装成功标志，请检查注册结果"]
    for label, output in ((u"stderr", stderr), (u"stdout", stdout)):
        text = (output or b"").decode("utf-8", "replace").strip()
        text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text)
        for token in BUSINESS_TOKENS.values():
            text = re.sub(re.escape(token), "***", text, flags=re.I)
        text = re.sub(r"(?i)((?:token|password|secret|authorization)[\"']?[\s:=]+[\"']?(?:bearer\s+)?)[^\s,\"']+",
                      r"\1***", text)
        if text:
            parts.append(u"%s: %s" % (label, text[-1000:]))
    return u"\n".join(parts)


def wait_for_business_network(check_websocket, needs_download=True):
    """确认管理连接双向可用，仅需下载时检查安装包服务器。"""
    clock = getattr(time, "monotonic", time.time)
    deadline = clock() + INSTALLER_NETWORK_WAIT_SECONDS
    detail = u"未收到 WebSocket 心跳响应"
    while clock() < deadline:
        started = clock()
        timeout = int(min(NETWORK_PROBE_INTERVAL_SECONDS, deadline - started))
        if timeout < 1:
            break
        try:
            if needs_download:
                run_command(["curl", "-sSI", "--max-time", str(timeout), "-o", "/dev/null",
                             INSTALLER_URL], error_label="检查下载服务器连接")
        except RuntimeError as exc:
            detail = exception_text(exc)
        else:
            remaining = deadline - clock()
            if remaining > 0 and check_websocket(min(NETWORK_PROBE_INTERVAL_SECONDS, remaining)):
                return
            detail = u"未收到 WebSocket 心跳响应"
        logger.warning(u"等待网络通信恢复：%s", detail)
        delay = min(deadline, started + NETWORK_PROBE_INTERVAL_SECONDS) - clock()
        if delay > 0:
            time.sleep(delay)
    raise RuntimeError(u"等待网络通信恢复超时（%s 秒）：%s" %
                       (INSTALLER_NETWORK_WAIT_SECONDS, detail))


def download_installer(archive):
    """下载成功后原子改名，避免下次接入误用中断下载留下的残包。"""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(archive), delete=False) as temp:
        path = temp.name
    try:
        run_command(["curl", "-fsSL", "--retry", "3", "--max-time", "300",
                     "-o", path, INSTALLER_URL], error_label="下载安装包")
        os.rename(path, archive)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def deploy_traffic_monitor():
    """完整下载流量探针安装脚本后执行，启用普通节点流量上报。"""
    try:
        script = run_command(["curl", "-fsSL", "--max-time", "120", TRAFFIC_INSTALLER_URL],
                             error_label="下载流量探针安装脚本")
        if not script:
            raise RuntimeError(u"流量探针安装脚本为空")
        run_command(["sudo", "bash", "-s", "--", "true", TRAFFIC_UPLOAD_URL],
                    input_data=(script + u"\n").encode("utf-8"), error_label="安装流量探针")
    except RuntimeError as exc:
        raise RuntimeError(u"业务已接入，流量探针部署失败：%s" % exception_text(exc))


def cleanup_business(report):
    """下线和切换共用整机清理流程，清理失败时终止当前业务操作。"""
    report("cleanup")
    run_command(["bash", "-c", BUSINESS_CLEANUP], error_label="清理旧业务")


def join_business(message, read_protected, report, check_websocket):
    """按验收 MAC 改址并接入业务，使用设备已有的 curl 部署流量探针后校验 company。"""
    report("validate")
    mode = message.get("mode")
    token = BUSINESS_TOKENS.get(message.get("businessType"))
    if mode not in ("join", "switch") or not token:
        raise ValueError("业务模式或类型无效")
    interfaces = message["interfaces"]
    names, confirmed = validate_business_interfaces(interfaces, read_protected)
    macs = [item.get("plannedMac") for item in interfaces]
    if (not all(isinstance(mac, STRING_TYPES) and
                re.match(r"^[0-9a-f][26ae](:[0-9a-f]{2}){5}\Z", mac) for mac in macs)
            or len(set(macs)) != len(names)
            or set(macs).intersection(item["macAddress"] for item in interfaces)):
        raise ValueError("验收单 MAC 缺失、不合法或重复")
    if mode == "switch":
        for name, mac in zip(names, macs):
            prepare_mac_update(name, mac)
        cleanup_business(report)
    report("mac")
    result = apply_business_macs(names, macs, confirmed, read_protected)
    if "error" in result:
        detail = result["error"]
        if result["macChanges"]:
            detail += u"。已确认修改：" + u"、".join(
                u"%(name)s (%(macAddress)s)" % item for item in result["macChanges"])
        raise RuntimeError(detail)
    report("config")
    write_business_config(names, macs)
    archive = "/root/" + INSTALLER_NAME
    wait_for_business_network(check_websocket, needs_download=not os.path.isfile(archive))
    if not os.path.isfile(archive):
        report("download")
        download_installer(archive)
    report("extract")
    run_command(["tar", "-zxvf", archive, "-C", "/root"], error_label="解压安装包")
    report("join")
    run_command(["./edgeadm", "join", "--token", token], cwd=INSTALLER_DIR,
                error_label="edgeadm join", format_error=format_join_error,
                success_marker=b"install edge node succeed")
    deploy_traffic_monitor()
    report("verifyCompany")
    verify_business_company()
    return {"joined": True, "trafficMonitorDeployed": True, "companyVerified": True}


def exception_text(exc):
    """保留异常中的 Unicode 原文，兼容 Python 2 的 UTF-8 字节串异常。"""
    if len(exc.args) == 1:
        message = exc.args[0]
        if isinstance(message, TEXT_TYPE):
            return message
        if isinstance(message, bytes):
            return message.decode("utf-8", "replace")
    try:
        return TEXT_TYPE(exc)
    except UnicodeError:
        fallback = repr(exc)
        return fallback if isinstance(fallback, TEXT_TYPE) else fallback.decode("utf-8", "replace")


def build_command_response(command_message, read_protected, results, check_websocket):
    """分发设备指令并上报进度，下线时先停服再清理旧业务。"""
    request_id = command_message.get("requestId")

    def report(stage):
        """通过任务结果队列上报当前阶段，由主线程串行发送。"""
        if results is not None:
            results.put({"type": "command_progress", "requestId": request_id,
                         "stage": stage})

    command = command_message.get("command")
    response = {
        "type": "command_result",
        "requestId": request_id,
        "success": True,
        "data": {},
    }
    try:
        if command == "collect_system_info":
            response["data"] = collect_system_info()
        elif command == "collect_acceptance_info":
            response["data"] = collect_acceptance_info()
        elif command == "enable_upload_limit":
            response["data"] = execute_upload_limit_command(
                True,
                command_message.get("start"),
                command_message.get("end"),
                command_message.get("rate"),
            )
        elif command == "disable_upload_limit":
            response["data"] = execute_upload_limit_command(False)
        elif command == "collect_business_interfaces":
            response["data"] = {"networkInterfaces": collect_business_interfaces(read_protected),
                                "supportsOfflineCleanup": True}
        elif command == OFFLINE_COMMAND:
            run_command(["sudo", "systemctl", "disable", "--now", "traffic"],
                        error_label="停止并禁用 traffic 服务")
            cleanup_business(report)
            response["data"] = {"trafficDisabled": True, "cleanupCompleted": True}
        elif command == "prepare_business_acceptance":
            response["data"] = prepare_business_acceptance(
                read_protected, command_message.get("selectedInterfaces", ()))
        elif command == MAC_COMMAND:
            response["data"] = change_business_macs(command_message["interfaces"], read_protected)
        elif command == JOIN_COMMAND:
            response["data"] = join_business(command_message, read_protected, report, check_websocket)
        elif command == "bandwidth_test":
            response["data"] = execute_bandwidth_test(
                command_message.get("serverIp"),
                command_message.get("durationSeconds"),
            )
        else:
            response["success"] = False
            response["error"] = "unsupported command: %s" % command
    except Exception as exc:
        response["success"] = False
        response["error"] = exception_text(exc)
        response["data"] = {}
    return response


class TerminalSession(object):
    """设备端交互终端会话。"""

    def __init__(self, terminal_id, cols, rows):
        """保存终端会话标识和初始行列数，初始化子进程状态。"""
        self.terminal_id = terminal_id
        self.cols = cols
        self.rows = rows
        self.pid = None
        self.fd = None

    def start(self):
        """在终端子进程中进入当前用户主目录，目录不可用时沿用原工作目录。"""
        import pty

        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(os.path.expanduser("~"))
            except OSError as exc:
                logger.warning("failed to enter user home directory: %s", exc)
            shell = os.environ.get("SHELL") or "/bin/bash"
            os.environ["TERM"] = "xterm-256color"
            os.execvp(shell, [shell])
        self.pid = pid
        self.fd = fd
        self.resize(self.cols, self.rows)

    def resize(self, cols, rows):
        """调整伪终端的列数和行数。"""
        if self.fd is None:
            return
        try:
            import fcntl
            import termios

            size = struct.pack("HHHH", int(rows), int(cols), 0, 0)
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, size)
        except Exception:
            logger.warning("failed to resize terminal session %s", self.terminal_id)

    def write(self, data):
        """将浏览器输入的文本写入伪终端。"""
        if self.fd is None:
            return
        if isinstance(data, TEXT_TYPE):
            data = data.encode("utf-8")
        os.write(self.fd, data)

    def read(self):
        """读取一段伪终端输出并解码为文本。"""
        if self.fd is None:
            return ""
        data = os.read(self.fd, TERMINAL_OUTPUT_CHUNK_SIZE)
        if not data:
            return ""
        return data.decode("utf-8", "ignore")

    def close(self):
        """关闭伪终端并终止 shell 子进程。"""
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.pid is not None:
            try:
                os.kill(self.pid, 15)
            except OSError:
                pass
            self.pid = None


def parse_terminal_size(payload):
    """解析启动和调整尺寸消息，列数、行数分别回退到默认值。"""
    cols = parse_nonnegative_int(payload.get("cols")) or DEFAULT_TERMINAL_COLUMNS
    rows = parse_nonnegative_int(payload.get("rows")) or DEFAULT_TERMINAL_ROWS
    return cols, rows


def send_terminal_message(sock, message_type, terminal_id, **fields):
    """为终端事件补充会话标识和消息类型并发送。"""
    fields.update(type=message_type, terminalId=terminal_id)
    send_json_message(sock, fields)


def close_terminal_session(sock, terminal_sessions, terminal_id):
    """主动关闭或读到 EOF 时移除会话，仅通知一次关闭事件。"""
    session = terminal_sessions.pop(terminal_id, None)
    if session is not None:
        session.close()
        send_terminal_message(sock, "terminal_closed", terminal_id)


def handle_terminal_message(sock, payload, terminal_sessions):
    """处理终端启动、输入、尺寸调整和关闭指令，并上报结果。"""
    message_type = payload.get("type")
    terminal_id = payload.get("terminalId")
    if not isinstance(terminal_id, TEXT_TYPE) or not terminal_id:
        return
    session = terminal_sessions.get(terminal_id)
    if message_type == "terminal_start":
        if session is not None:
            return
        session = TerminalSession(terminal_id, *parse_terminal_size(payload))
        try:
            session.start()
            terminal_sessions[terminal_id] = session
        except Exception as exc:
            send_terminal_message(sock, "terminal_error", terminal_id, error=exception_text(exc))
    elif session is None:
        return
    elif message_type == "terminal_input":
        session.write(payload.get("data") or "")
    elif message_type == "terminal_resize":
        session.resize(*parse_terminal_size(payload))
    elif message_type == "terminal_close":
        close_terminal_session(sock, terminal_sessions, terminal_id)


def flush_terminal_outputs(sock, terminal_sessions, fd_to_session, readable_fds):
    """读取并上报就绪终端的输出。"""
    for fd in readable_fds:
        session = fd_to_session.get(fd)
        if session is None:
            continue
        try:
            output = session.read()
        except OSError as exc:
            if exc.errno not in (errno.EIO, errno.EBADF):
                raise
            output = ""
        if output:
            send_terminal_message(sock, "terminal_output", session.terminal_id, data=output)
        else:
            close_terminal_session(sock, terminal_sessions, session.terminal_id)


class BusinessReport(object):
    """跨连接保留单个任务的阶段和结果，只有通信线程操作重放记录。"""

    def __init__(self, request_id):
        """为工作线程提供独立队列，首条消息标识可恢复的原任务。"""
        self.results = Queue()
        self.history = [{"type": "business_resume", "requestId": request_id}]
        self.sent = 0
        self.expires = None

    def flush(self, sock):
        """按序发送阶段，最终结果保留至收到 ACK 或超过缓存期限。"""
        while True:
            try:
                message = self.results.get_nowait()
            except Empty:
                break
            if message["type"] == "command_result":
                message["ackRequired"] = True
                self.expires = time.time() + 1800
            else:
                message["sequence"] = len(self.history)
            self.history.append(message)
        while self.sent < len(self.history):
            send_json_message(sock, self.history[self.sent])
            self.sent += 1


class CommandWorker(object):
    """跨重连复用的串行命令 worker，避免耗时命令阻塞 socket。"""

    def __init__(self):
        """初始化任务队列并启动后台线程。"""
        self.jobs = Queue()
        self.reports = {}
        self.network_probe = None
        thread = threading.Thread(target=self.run)
        thread.daemon = True
        thread.start()

    def check_websocket(self, timeout):
        """串行工作线程发起一次探测，由当前通信线程发送 Ping 并确认对应 Pong。"""
        received = threading.Event()
        self.network_probe = (os.urandom(16), received)
        try:
            return received.wait(timeout)
        finally:
            self.network_probe = None

    def submit(self, payload, results, active, read_protected):
        """按后端协商结果分配业务缓存，返回是否需要当前会话跟踪普通命令。"""
        if payload.get("resumable") is True and payload.get("command") in RESUMABLE_COMMANDS:
            request_id = payload["requestId"]
            if request_id not in self.reports:
                report = BusinessReport(request_id)
                self.reports[request_id] = report
                self.jobs.put((payload, report.results, None, read_protected))
            return False
        self.jobs.put((payload, results, active, read_protected))
        return True

    def run(self):
        """普通命令绑定会话，业务命令保留结果，改址仍受原会话出口检查约束。"""
        while True:
            payload, results, active, read_protected = self.jobs.get()
            try:
                if active is None or active.is_set():
                    try:
                        response = build_command_response(
                            payload, read_protected, results, self.check_websocket)
                    except Exception:
                        logger.exception("Failed to build command response")
                        response = {
                            "type": "command_result",
                            "requestId": payload.get("requestId"),
                            "success": False,
                            "error": u"设备代理生成响应失败，请检查服务日志",
                            "data": {},
                        }
                    if active is None or active.is_set():
                        results.put(response)
            finally:
                self.jobs.task_done()


def handle_websocket_session(websocket_url, timeout_seconds, command_worker):
    """记录 WebSocket 连接两端地址，分发命令并转发进度和结果。"""
    scheme, host, port, path = parse_websocket_url(websocket_url)
    sock = create_socket_connection(scheme, host, port, timeout_seconds)
    terminal_sessions = {}
    results = Queue()
    active = threading.Event()
    active.set()
    pending_commands = 0
    try:
        reader = WebSocketReader(perform_websocket_handshake(sock, host, port, path))
        local_ip = sock.getsockname()[0]
        peer_ip = sock.getpeername()[0]

        def read_protected():
            """按本次连接实时查询出口，连接失效时禁止沿用旧会话改址。"""
            protected = collect_protected_interfaces(local_ip, peer_ip)
            if not active.is_set():
                raise RuntimeError("WebSocket 管理连接已断开，请重新确认网络接口")
            return protected

        logger.info("websocket connected")
        reports = command_worker.reports
        for report in reports.values():
            report.sent = 0
        last_received = time.time()
        while True:
            for message in reader.receive(sock):
                if message is None:
                    logger.info("backend closed websocket connection")
                    return
                payload = json.loads(message)
                if payload.get("type") == "command":
                    if command_worker.submit(payload, results, active, read_protected):
                        pending_commands += 1
                elif payload.get("type") == "command_ack":
                    request_id = payload.get("requestId")
                    if request_id in reports and reports[request_id].expires:
                        del reports[request_id]
                elif payload.get("type") in (
                    "terminal_start", "terminal_input", "terminal_resize", "terminal_close"
                ):
                    handle_terminal_message(sock, payload, terminal_sessions)
            while True:
                try:
                    response = results.get_nowait()
                except Empty:
                    break
                if response.get("type") == "command_result":
                    pending_commands -= 1
                send_json_message(sock, response)
            for request_id, report in list(reports.items()):
                if report.expires and time.time() >= report.expires:
                    del reports[request_id]
                else:
                    report.flush(sock)
            probe = command_worker.network_probe
            if probe is not reader.network_probe:
                reader.network_probe = probe
                if probe:
                    send_websocket_frame(sock, OPCODE_PING, probe[0])
            fd_to_session = {
                session.fd: session for session in terminal_sessions.values()
                if session.fd is not None
            }
            wait_seconds = max(0, timeout_seconds - (time.time() - last_received))
            if pending_commands or any(not report.expires for report in reports.values()):
                wait_seconds = min(wait_seconds, 0.1)
            tls_pending = isinstance(sock, ssl.SSLSocket) and sock.pending() > 0
            readable, _writable, _errors = select.select(
                [sock] + list(fd_to_session), [], [], 0 if tls_pending else wait_seconds
            )
            flush_terminal_outputs(sock, terminal_sessions, fd_to_session, readable)
            if sock in readable or tls_pending:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                reader.buffer += chunk
                last_received = time.time()
            elif time.time() - last_received >= timeout_seconds:
                send_websocket_frame(sock, OPCODE_PING, b"")
                last_received = time.time()
    finally:
        active.clear()
        for session in list(terminal_sessions.values()):
            session.close()
        try:
            send_websocket_frame(sock, OPCODE_CLOSE, b"")
        except Exception:
            pass
        sock.close()


def parse_args(argv):
    """解析不含脚本名的命令行参数，返回运行配置。"""
    parser = argparse.ArgumentParser(
        description="CentOS7 device WebSocket agent for pcdn-tx backend."
    )
    parser.add_argument(
        "--server-url",
        required=True,
        help="Backend base URL, for example http://127.0.0.1:8001.",
    )
    parser.add_argument(
        "--reconnect-delay",
        type=int,
        default=DEFAULT_RECONNECT_DELAY,
        help="Reconnect delay in seconds.",
    )
    parser.add_argument(
        "--socket-timeout",
        type=int,
        default=DEFAULT_SOCKET_TIMEOUT,
        help="Socket timeout in seconds.",
    )
    parser.add_argument("--bind-supplier", action="store_true",
                        help="Read supplier token from stdin, bind once and exit.")
    return parser.parse_args(argv)


def main(argv):
    """生成设备标识，执行一次性供应商绑定或循环连接 WebSocket，返回进程退出码。"""
    args = parse_args(argv)
    try:
        machine_id = read_machine_id()
        device_id = generate_device_id(machine_id)
        websocket_url = build_websocket_url(
            args.server_url,
            device_id,
            machine_id,
        )
        if args.bind_supplier:
            bind_supplier(websocket_url, machine_id, sys.stdin.readline().strip())
            return 0
    except (RuntimeError, ValueError) as exc:
        logger.error("%s", exc)
        return 2

    command_worker = CommandWorker()
    logger.info("device_id=%s", device_id)
    logger.info("websocket_url=%s", websocket_url)
    while True:
        try:
            handle_websocket_session(websocket_url, args.socket_timeout, command_worker)
        except KeyboardInterrupt:
            logger.info("interrupted, exit")
            return 0
        except Exception as exc:
            logger.warning(
                "websocket session error: %s, reconnect after %s seconds",
                exc,
                args.reconnect_delay,
            )
            time.sleep(max(1, args.reconnect_delay))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
