#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Author: wenhao
"""
CentOS 7 设备 WebSocket 代理（兼容 Python 2.7）。

功能模块
1. 设备身份：生成稳定的设备标识，支持绑定供应商。
2. 连接与指令：维护心跳、断线重连，串行执行指令并上报进度和结果。
3. 信息采集：读取系统、硬件、网络接口及验收所需的 SSH 端口信息。
4. 带宽管理：设置或解除定时上行限速，执行 iperf3 压测。
5. 业务管理：接入或切换业务，支持独立在线换 MAC，改址前复核默认路由和管理出口。
6. 远程终端：通过 PTY 提供交互式 Shell。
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
    current_port = parse_tcp_port(
        run_command(["/bin/sh", "-c", SSH_CONNECTION_PORT_COMMAND])
    )
    if current_port is not None:
        return current_port
    return 22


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


def parse_lscpu_fields(output):
    """将 lscpu 输出解析为字段字典，字段名统一转为小写。"""
    fields = {}
    for line in (output or "").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        normalized_key = key.strip().lower()
        if normalized_key:
            fields[normalized_key] = value.strip()
    return fields


def parse_os_release_fields(content):
    """解析 /etc/os-release 字段。"""
    fields = {}
    if not content:
        return fields
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        fields[key.strip()] = value.strip().strip('"').strip("'")
    return fields


def build_os_image_version_from_os_release(fields):
    """根据 os-release 字段组成镜像版本内容。"""
    name = fields.get("NAME", "").strip()
    version_id = fields.get("VERSION_ID", "").strip()
    os_image_version = " ".join(part for part in (name, version_id) if part)
    return os_image_version or "Linux"


def read_os_image_version():
    """读取 /etc/os-release 并组成系统镜像版本。"""
    os_release = read_text_file("/etc/os-release")
    return build_os_image_version_from_os_release(parse_os_release_fields(os_release))


def read_memory_info_kb():
    """从 /proc/meminfo 读取以 kB 为单位的内存指标，失败时返回空字典。"""
    content = read_text_file("/proc/meminfo")
    if not content:
        return {}
    memory_info = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        parts = value.split()
        if not parts:
            continue
        try:
            memory_info[key.strip()] = int(parts[0])
        except ValueError:
            continue
    return memory_info


def read_total_memory_bytes(memory_info):
    """将 MemTotal 转为字节数，缺失时返回 None。"""
    total_memory_kb = memory_info.get("MemTotal")
    if total_memory_kb is None:
        return None
    return total_memory_kb * 1024


def read_used_memory_bytes(memory_info):
    """返回已用内存字节数，无法计算时返回 None。

    从 MemTotal 中扣除 MemAvailable，后者缺失时用 MemFree、Buffers 和 Cached 之和估算。"""
    total_memory_kb = memory_info.get("MemTotal")
    if total_memory_kb is None:
        return None
    available_memory_kb = memory_info.get("MemAvailable")
    if available_memory_kb is None:
        free_memory_kb = memory_info.get("MemFree")
        buffers_kb = memory_info.get("Buffers", 0)
        cached_kb = memory_info.get("Cached", 0)
        if free_memory_kb is None:
            return None
        available_memory_kb = free_memory_kb + buffers_kb + cached_kb
    used_memory_kb = total_memory_kb - available_memory_kb
    if used_memory_kb < 0:
        used_memory_kb = 0
    return used_memory_kb * 1024


def is_physical_block_device(device_name):
    """判断 block device 是否为需要统计的物理磁盘。"""
    return bool(PHYSICAL_BLOCK_DEVICE_PATTERN.match(device_name or ""))


def parse_lsblk_pairs(line):
    """将 lsblk -P 的单行输出解析为字段字典。"""
    pairs = {}
    for key, value in re.findall(r'([A-Z]+)="([^"]*)"', line or ""):
        pairs[key] = value
    return pairs


def get_partition_parent_device_name(device_name):
    """根据分区名推导父磁盘名，无法识别时返回 None。"""
    if not device_name:
        return None
    nvme_match = re.match(r"^(nvme\d+n\d+)p\d+$", device_name)
    if nvme_match:
        return nvme_match.group(1)
    disk_match = re.match(r"^((?:sd|hd|vd|xvd)[a-z]+)\d+$", device_name)
    if disk_match:
        return disk_match.group(1)
    return None


def parse_lsblk_disk_kinds(output):
    """按 lsblk 的 ROTA 值将物理磁盘名映射到 ssd（0）或 hdd（1）。"""
    disk_kinds = {}
    for line in (output or "").splitlines():
        columns = line.split()
        if len(columns) != 3:
            continue
        device_name, device_type, rotational = columns
        if device_type != "disk" or not is_physical_block_device(device_name):
            continue
        if rotational == "0":
            disk_kinds[device_name] = "ssd"
        elif rotational == "1":
            disk_kinds[device_name] = "hdd"
    return disk_kinds


def parse_lsblk_disk_info(
    rows,
    disk_kinds,
    disk_used_bytes_overrides=None,
):
    """按 disk_kinds 汇总 lsblk 记录中的 SSD/HDD 容量和数量，并生成 diskDetails。

    disk_used_bytes_overrides 可按磁盘名覆盖占用字节数，健康状态默认为 UNKNOWN。"""
    ssd_total_disk = 0
    hdd_total_disk = 0
    ssd_count = 0
    hdd_count = 0
    disk_rows = []
    disk_used_bytes = {}
    for fields in rows:
        device_name = fields.get("NAME")
        device_type = fields.get("TYPE")
        if device_type == "disk":
            disk_rows.append(fields)
            disk_used_bytes[device_name] = parse_nonnegative_int(
                fields.get("FSUSED")
            )
            continue
        parent_device_name = get_partition_parent_device_name(device_name)
        partition_used_bytes = parse_nonnegative_int(fields.get("FSUSED"))
        if parent_device_name and partition_used_bytes is not None:
            current_used_bytes = disk_used_bytes.get(parent_device_name) or 0
            disk_used_bytes[parent_device_name] = (
                current_used_bytes + partition_used_bytes
            )

    for device_name, used_bytes in (disk_used_bytes_overrides or {}).items():
        disk_used_bytes[device_name] = used_bytes

    disk_details = []
    for fields in disk_rows:
        device_name = fields.get("NAME")
        if not is_physical_block_device(device_name):
            continue
        try:
            device_size = int(fields.get("SIZE", ""))
        except ValueError:
            continue
        disk_kind = disk_kinds.get(device_name)
        if disk_kind == "ssd":
            ssd_count += 1
            ssd_total_disk += device_size
        elif disk_kind == "hdd":
            hdd_count += 1
            hdd_total_disk += device_size
        else:
            continue
        disk_details.append(
            {
                "name": device_name,
                "type": disk_kind.upper(),
                "usedBytes": min(disk_used_bytes.get(device_name) or 0, device_size),
                "totalBytes": device_size,
                "health": "UNKNOWN",
                "readIops": None,
                "writeIops": None,
            }
        )
    return {
        "ssdTotalDisk": ssd_total_disk,
        "hddTotalDisk": hdd_total_disk,
        "ssdCount": ssd_count,
        "hddCount": hdd_count,
        "diskDetails": disk_details,
    }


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
    """从 iostat 最后一次采样的 r/s 和 w/s 列提取各物理磁盘的读写 IOPS。"""
    read_iops_index = None
    write_iops_index = None
    current_sample = {}
    for line in (output or "").splitlines():
        columns = line.split()
        if not columns:
            continue
        if columns[0].rstrip(":") == "Device":
            try:
                read_iops_index = columns.index("r/s")
                write_iops_index = columns.index("w/s")
            except ValueError:
                read_iops_index = None
                write_iops_index = None
            current_sample = {}
            continue
        if (
            read_iops_index is None
            or write_iops_index is None
            or len(columns) <= max(read_iops_index, write_iops_index)
        ):
            continue
        device_name = columns[0]
        if not is_physical_block_device(device_name):
            continue
        read_iops = parse_nonnegative_float(columns[read_iops_index])
        write_iops = parse_nonnegative_float(columns[write_iops_index])
        if read_iops is not None and write_iops is not None:
            current_sample[device_name] = {
                "readIops": read_iops,
                "writeIops": write_iops,
            }
    return current_sample


def collect_disk_iops():
    """取 iostat 间隔一秒的第二次采样，返回各磁盘的读写 IOPS，失败时返回空字典。"""
    output = run_command(["/bin/sh", "-c", "LC_ALL=C iostat -dx 1 2"])
    return parse_iostat_disk_iops(output)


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


def parse_df_used_bytes(output):
    """读取 df -B1 -P 末行的已用字节数，解析失败时返回 None。"""
    lines = [line for line in (output or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    columns = lines[-1].split()
    if len(columns) < 6:
        return None
    return parse_nonnegative_int(columns[2])


def collect_mountpoint_used_bytes(mountpoint):
    """通过 df 获取挂载点的已用字节数，失败时返回 None。"""
    if not (mountpoint or "").startswith("/"):
        return None
    return parse_df_used_bytes(run_command(["df", "-B1", "-P", mountpoint]))


def collect_disk_used_bytes(rows):
    """按物理磁盘汇总 lsblk 所列挂载点的已用字节数。"""
    disk_used_bytes = {}
    for fields in rows:
        device_name = fields.get("NAME")
        if fields.get("TYPE") == "disk":
            parent_device_name = device_name
        else:
            parent_device_name = get_partition_parent_device_name(device_name)
        if not is_physical_block_device(parent_device_name):
            continue
        used_bytes = collect_mountpoint_used_bytes(fields.get("MOUNTPOINT"))
        if used_bytes is None:
            continue
        disk_used_bytes[parent_device_name] = (
            disk_used_bytes.get(parent_device_name, 0) + used_bytes
        )
    return disk_used_bytes


def collect_disk_health(device_name, disk_type):
    """SSD 优先返回剩余健康度百分比，其他情况返回 PASSED、FAILED 或 UNKNOWN。"""
    if disk_type == "SSD":
        output = run_command(
            ["smartctl", "-a", "/dev/%s" % device_name],
            allow_nonzero=True,
        )
        health_percentage = parse_ssd_health_percentage(output)
        if health_percentage is not None:
            return health_percentage
    output = run_command(
        ["smartctl", "-H", "/dev/%s" % device_name],
        allow_nonzero=True,
    )
    return parse_smart_health(output)


def collect_disk_info():
    """汇总 SSD/HDD 数量和容量，并采集各磁盘的容量、占用、读写 IOPS 和健康度。"""
    disk_kind_output = run_command(
        ["lsblk", "-dn", "-o", LSBLK_DISK_KIND_COLUMNS]
    )
    disk_kinds = parse_lsblk_disk_kinds(disk_kind_output)
    lsblk_output = run_command(
        ["lsblk", "-P", "-b", "-n", "-o", LSBLK_DISK_COLUMNS]
    )
    if not lsblk_output:
        lsblk_output = run_command(
            ["lsblk", "-P", "-b", "-n", "-o", LSBLK_COMPAT_DISK_COLUMNS]
        )
    if not disk_kind_output or not lsblk_output:
        return {
            "ssdTotalDisk": None,
            "hddTotalDisk": None,
            "ssdCount": None,
            "hddCount": None,
            "diskDetails": [],
        }
    rows = [parse_lsblk_pairs(line) for line in lsblk_output.splitlines()]
    disk_info = parse_lsblk_disk_info(rows, disk_kinds, collect_disk_used_bytes(rows))
    disk_iops = collect_disk_iops()
    for disk_detail in disk_info["diskDetails"]:
        current_disk_iops = disk_iops.get(disk_detail["name"], {})
        disk_detail["readIops"] = current_disk_iops.get("readIops")
        disk_detail["writeIops"] = current_disk_iops.get("writeIops")
        disk_detail["health"] = collect_disk_health(
            disk_detail["name"],
            disk_detail["type"],
        )
    return disk_info


def read_lscpu_fields():
    """执行 lscpu 并返回字段字典，失败时返回空字典。"""
    return parse_lscpu_fields(run_command(["/bin/sh", "-c", "LC_ALL=C lscpu"]))


def read_lscpu_positive_int(fields, field_name):
    """按小写字段名读取 lscpu 正整数值，缺失或无效时返回 None。"""
    try:
        value = int(fields.get(field_name, ""))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def read_cpu_architecture(lscpu_fields):
    """将 CPU 架构名规范为后端使用的名称，未知架构保留小写原名。"""
    machine_arch = lscpu_fields.get("architecture")
    if not machine_arch:
        return None
    normalized_arch = machine_arch.strip().lower()
    arch_aliases = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "i386": "386",
        "i486": "386",
        "i586": "386",
        "i686": "386",
        "armv7l": "arm",
        "armv6l": "arm",
    }
    return arch_aliases.get(normalized_arch, normalized_arch)


def read_cpu_thread_count(lscpu_fields):
    """从 lscpu 的 CPU(s) 字段读取线程数，无效时返回 None。"""
    return read_lscpu_positive_int(lscpu_fields, "cpu(s)")


def read_cpu_core_count(lscpu_fields):
    """按插槽数和每插槽核心数计算物理核心数，拓扑信息不足时返回线程数。"""
    socket_count = read_lscpu_positive_int(lscpu_fields, "socket(s)")
    cores_per_socket = read_lscpu_positive_int(lscpu_fields, "core(s) per socket")
    if socket_count is not None and cores_per_socket is not None:
        return socket_count * cores_per_socket
    return read_cpu_thread_count(lscpu_fields)


def parse_proc_net_dev_interfaces(content):
    """从 /proc/net/dev 内容解析网络接口名称。"""
    interfaces = []
    if not content:
        return interfaces
    for line in content.splitlines():
        if ":" not in line:
            continue
        interface_name = line.split(":", 1)[0].strip()
        if interface_name:
            interfaces.append(interface_name)
    return interfaces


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
    for name in parse_proc_net_dev_interfaces(read_text_file(PROC_NET_DEV_PATH)):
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
    content = read_text_file("/proc/net/if_inet6")
    if not content:
        return {}
    addresses = {}
    for line in content.splitlines():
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


def read_public_ip_with_interface(interface_name, ip_version):
    """通过指定接口查询公网 IPv4 或 IPv6，失败时返回 None。"""
    if interface_name in IGNORED_PUBLIC_IP_INTERFACE_NAMES:
        return None
    curl_flag = "-4" if ip_version == 4 else "-6"
    for lookup_url in PUBLIC_IP_LOOKUP_URLS.get(ip_version, ()):
        public_ip = run_command(
            [
                "curl",
                curl_flag,
                "--interface",
                interface_name,
                "-s",
                "--max-time",
                str(PUBLIC_IP_LOOKUP_TIMEOUT_SECONDS),
                lookup_url,
            ]
        )
        if not public_ip:
            continue
        public_ip = public_ip.strip()
        try:
            socket.inet_pton(
                socket.AF_INET if ip_version == 4 else socket.AF_INET6, public_ip
            )
        except (AttributeError, socket.error):
            continue
        return public_ip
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
            "publicIpv4": read_public_ip_with_interface(name, 4),
            "publicIpv6": read_public_ip_with_interface(name, 6),
        })
    return interfaces


def collect_public_ipv4():
    """查询主机公网 IPv4，失败时返回 None。"""
    lookup_urls = PUBLIC_IP_LOOKUP_URLS.get(4, ())
    if not lookup_urls:
        return None
    return run_command(
        [
            "curl",
            "-4",
            "--max-time",
            str(PUBLIC_IP_LOOKUP_TIMEOUT_SECONDS),
            lookup_urls[0],
        ]
    )


def collect_system_info():
    """汇总系统镜像、内存、磁盘、CPU、MAC 地址和公网 IPv4 信息。"""
    lscpu_fields = read_lscpu_fields()
    disk_info = collect_disk_info()
    memory_info = read_memory_info_kb()
    return {
        "osImageVersion": read_os_image_version(),
        "totalMemory": read_total_memory_bytes(memory_info),
        "usedMemory": read_used_memory_bytes(memory_info),
        "ssdTotalDisk": disk_info.get("ssdTotalDisk"),
        "hddTotalDisk": disk_info.get("hddTotalDisk"),
        "ssdCount": disk_info.get("ssdCount"),
        "hddCount": disk_info.get("hddCount"),
        "diskDetails": disk_info.get("diskDetails", []),
        "cpuArchitecture": read_cpu_architecture(lscpu_fields),
        "cpuThreads": read_cpu_thread_count(lscpu_fields),
        "cpuCores": read_cpu_core_count(lscpu_fields),
        "macAddresses": collect_network_interface_mac_addresses(),
        "publicIpv4": collect_public_ipv4(),
    }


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
INSTALLER_VERSION = "0.7.24"
INSTALLER_NAME = "installer-%s.tar.gz" % INSTALLER_VERSION
INSTALLER_DIR = "/root/installer-amd64-%s" % INSTALLER_VERSION
INSTALLER_URL = "https://pcdn-tx-1327241258.cos.ap-guangzhou.myqcloud.com/" + INSTALLER_NAME
INSTALLER_NETWORK_WAIT_SECONDS = 300
NETWORK_PROBE_INTERVAL_SECONDS = 5

# 清理路径固定，不拼接请求参数。
SWITCH_CLEANUP = r"""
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


def prepare_business_acceptance(read_protected):
    """采集带出口保护标记的接口与 SSH 端口，预生成验收 MAC。"""
    interfaces = collect_business_interfaces(read_protected)
    for item in interfaces:
        item["plannedMac"] = generate_business_mac()
    return {"networkInterfaces": interfaces, "sshPort": read_ssh_port(),
            "supportsCompanyCheck": True}


def change_business_mac(name, confirmed, mac, read_protected):
    """每次改址前重新查询首选默认出口和管理出口，改址后回读校验。"""
    ensure_business_route_safe(name, confirmed, read_protected())
    run_command(["ip", "link", "set", "dev", name, "address", mac],
                error_label="在线修改 MAC")
    if read_network_interface_mac(name) != mac:
        raise RuntimeError("网卡 MAC 校验失败")
    return mac


def change_business_macs(interfaces, read_protected):
    """独立在线换 MAC，遇错停止并返回已回读确认的接口和新地址。"""
    names, confirmed = validate_business_interfaces(interfaces, read_protected)
    used = set(collect_network_interface_mac_addresses())
    changes = []
    for name in names:
        mac = generate_business_mac()
        while mac in used:
            mac = generate_business_mac()
        used.add(mac)
        try:
            change_business_mac(name, confirmed, mac, read_protected)
        except Exception as exc:
            return {"macChanges": changes, "error": u"%s 改址未确认：%s" % (
                name, exception_text(exc))}
        changes.append({"name": name, "macAddress": mac})
    return {"macChanges": changes}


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


def join_business(message, read_protected, results, check_websocket):
    """按验收 MAC 改址，确认网络恢复后优先复用本地安装包接入业务。"""
    def report(stage):
        """通过任务结果队列上报当前阶段，由主线程串行发送。"""
        if results is not None:
            results.put({"type": "command_progress", "requestId": message.get("requestId"),
                         "stage": stage})

    report("validate")
    mode = message.get("mode")
    token = BUSINESS_TOKENS.get(message.get("businessType"))
    if mode not in ("join", "switch") or not token:
        raise ValueError("业务模式或类型无效")
    interfaces = message["interfaces"]
    names, confirmed = validate_business_interfaces(interfaces, read_protected)
    if message.get("command") == "join_business_accepted":
        macs = [item["plannedMac"] for item in interfaces]
        if (len(set(macs)) != len(names)
                or set(macs).intersection(item["macAddress"] for item in interfaces)
                or not all(re.match(r"^[0-9a-f][26ae](:[0-9a-f]{2}){5}\Z", mac) for mac in macs)):
            raise ValueError("验收单 MAC 不合法或重复")
    else:
        macs = [generate_business_mac() for name in names]
    if mode == "switch":
        report("cleanup")
        run_command(["bash", "-c", SWITCH_CLEANUP], error_label="清理旧业务")
    report("mac")
    verified = []
    for name, mac in zip(names, macs):
        try:
            change_business_mac(name, confirmed, mac, read_protected)
        except Exception as exc:
            detail = u"%s 改址未确认：%s" % (name, exception_text(exc))
            if verified:
                detail += u"。已确认修改：" + u"、".join(verified)
            raise RuntimeError(detail)
        verified.append(u"%s (%s)" % (name, mac))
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
    report("verifyCompany")
    verify_business_company()
    return {"joined": True, "companyVerified": True}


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
    """分发设备指令，改址沿用原会话出口保护，接入时检查当前管理连接。"""
    request_id = command_message.get("requestId")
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
            response["data"] = {"networkInterfaces": collect_business_interfaces(read_protected)}
        elif command == "prepare_business_acceptance":
            response["data"] = prepare_business_acceptance(read_protected)
        elif command == "change_business_macs":
            response["data"] = change_business_macs(command_message["interfaces"], read_protected)
        elif command in ("join_business", "join_business_protected", "join_business_accepted"):
            response["data"] = join_business(command_message, read_protected, results, check_websocket)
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
        """创建伪终端并启动 SHELL 指定的程序，默认使用 /bin/bash。"""
        import pty

        pid, fd = pty.fork()
        if pid == 0:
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


def parse_terminal_size(value, default_value):
    """将终端行数或列数解析为正整数，无效时使用默认值。"""
    try:
        numeric_value = int(value)
    except (TypeError, ValueError):
        return default_value
    if numeric_value <= 0:
        return default_value
    return numeric_value


def build_terminal_message(message_type, terminal_id, **kwargs):
    """根据消息类型、终端标识和附加字段构造上报消息。"""
    payload = {"type": message_type, "terminalId": terminal_id}
    payload.update(kwargs)
    return payload


def handle_terminal_message(sock, payload, terminal_sessions):
    """处理终端启动、输入、尺寸调整和关闭指令，并上报结果。"""
    message_type = payload.get("type")
    terminal_id = payload.get("terminalId")
    if not isinstance(terminal_id, TEXT_TYPE) or not terminal_id:
        return
    if message_type == "terminal_start":
        if terminal_id in terminal_sessions:
            return
        session = TerminalSession(
            terminal_id,
            parse_terminal_size(payload.get("cols"), DEFAULT_TERMINAL_COLUMNS),
            parse_terminal_size(payload.get("rows"), DEFAULT_TERMINAL_ROWS),
        )
        try:
            session.start()
            terminal_sessions[terminal_id] = session
        except Exception as exc:
            send_json_message(
                sock,
                build_terminal_message(
                    "terminal_error", terminal_id, error=exception_text(exc)
                ),
            )
    elif message_type == "terminal_input":
        session = terminal_sessions.get(terminal_id)
        if session is not None:
            session.write(payload.get("data") or "")
    elif message_type == "terminal_resize":
        session = terminal_sessions.get(terminal_id)
        if session is not None:
            session.resize(
                parse_terminal_size(payload.get("cols"), DEFAULT_TERMINAL_COLUMNS),
                parse_terminal_size(payload.get("rows"), DEFAULT_TERMINAL_ROWS),
            )
    elif message_type == "terminal_close":
        session = terminal_sessions.pop(terminal_id, None)
        if session is not None:
            session.close()
            send_json_message(
                sock,
                build_terminal_message("terminal_closed", terminal_id),
            )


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
            send_json_message(
                sock,
                build_terminal_message(
                    "terminal_output", session.terminal_id, data=output
                ),
            )
            continue
        terminal_sessions.pop(session.terminal_id, None)
        session.close()
        send_json_message(
            sock,
            build_terminal_message("terminal_closed", session.terminal_id),
        )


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
        if payload.get("resumable") is True and payload.get("command") in (
                "change_business_macs", "join_business_accepted"):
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
