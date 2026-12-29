#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Author: wenhao
"""
网络接口流量采集上报探针（Python 2.7 / CentOS 7 兼容）。

功能模块
1. 流量采集：每五分钟统计平均上下行速率，扣除重复的 VLAN 流量并过滤异常数据。
2. 本地存储：按月将接口流量和公网 IPv4 写入 SQLite。
3. 流量上报：仅上报绑定公网 IPv4 的接口，普通模式按 MAC 汇总，算力模式用 --ip 上报 eth0 流量。
4. 日志管理：记录 API 响应和失败明细，在终端提示平台忽略的记录。
5. 失败补报：请求失败时重试，下次上报前按异常日志补报。
6. 历史重报：普通模式支持用 --replay 按时间范围重报，不读写 API 日志。
"""

import sqlite3
import subprocess
import time
import sys
import logging
import socket
import struct
import math
import os
import argparse
import json
import random
import ast
import re
import calendar
from contextlib import closing, contextmanager
from itertools import groupby
from operator import itemgetter
import threading

try:
    import Queue as queue
except ImportError:
    import queue

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import urllib2 as urllib_request
except ImportError:
    import urllib.request as urllib_request


# ── 日志配置 ────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)


# ── 常量 ─────────────────────────────────────────────────────────────────────
DB_PATH = 'net_traffic.db'          # SQLite 文件名模板，按北京时间自然月生成实际文件
DB_DIR = 'net_traffic_data'         # 月度 SQLite 文件保存目录
API_LOG_DIR = 'api_log'             # API 请求响应日志目录
INTERVAL = 300                      # 统计周期：300 秒（整五分钟）
MIN_STARTUP_WINDOW_REMAINING_SECONDS = 5.0  # 首次窗口允许采集的最短剩余时间
NET_DEV_PATH = '/proc/net/dev'      # Linux 网络统计文件
NET_VLAN_CONFIG_PATH = '/proc/net/vlan/config'  # Linux VLAN 与父接口映射文件
SIOCGIFHWADDR = 0x8927              # ioctl 获取 MAC 地址的请求码
DEFAULT_MAC = '00:00:00:00:00:00'   # MAC 获取失败时的兜底值
BEIJING_UTC_OFFSET = 8 * 60 * 60    # 北京时间固定为 UTC+8
TRAFFIC_UPLOAD_API_KEY = 'xiaohe666'
TRAFFIC_UPLOAD_TIMEOUT = 5         # 流量上报接口请求超时时间，单位：秒
TRAFFIC_UPLOAD_MAX_RETRIES = 3     # 流量上报失败后的最大重试次数
TRAFFIC_UPLOAD_RETRY_BASE_DELAY = 1.0  # 流量上报重试基础等待时间，单位：秒
TRAFFIC_UPLOAD_RETRY_MAX_DELAY = 16.0  # 流量上报单次重试最大等待时间，单位：秒
TRAFFIC_UPLOAD_SPREAD_WINDOW = 10.0  # 窗口结束后上报分散时间范围，单位：秒
TRAFFIC_UPLOAD_BUCKET_SECONDS = 0.1  # 上报分散桶大小，单位：秒
COMPUTE_SERVER_TRAFFIC_UPLOAD_PATH_SUFFIX = 'compute-server-upload'
COMPUTE_SERVER_TRAFFIC_IFACE = 'eth0'
API_ERROR_LOG_SUFFIX = '_error.log'  # API 异常日志文件后缀
API_LOG_SUFFIX = '.log'              # API 普通日志文件后缀

# CentOS 7 的 Python 2.7 无内置 ipaddress，按网络前缀排除非公网地址。
NON_PUBLIC_IPV4 = (
    ("0.0.0.0", 8), ("10.0.0.0", 8), ("100.64.0.0", 10), ("127.0.0.0", 8),
    ("169.254.0.0", 16), ("172.16.0.0", 12), ("192.0.0.0", 24),
    ("192.0.2.0", 24), ("192.88.99.0", 24), ("192.168.0.0", 16),
    ("198.18.0.0", 15), ("198.51.100.0", 24), ("203.0.113.0", 24),
    ("224.0.0.0", 3),
)

TABLE_NAME = 'net_speed'  # 每个自然月的 SQLite 表名
try:
    LONG_TYPE = long
except NameError:
    LONG_TYPE = int

EXPECTED_COLUMNS = [
    ('time_id', 'BIGINT'),
    ('iface', 'TEXT'),
    ('mac', 'TEXT'),
    ('rx_speed', 'BIGINT'),
    ('tx_speed', 'BIGINT'),
    ('public_ipv4', 'TEXT')
]

MAX_NET_COUNTER_VALUE = (1 << 64) - 1  # Linux 网络累计计数器的 unsigned 64-bit 上限
MAX_TRAFFIC_SPEED_GBPS = 1000  # 单接口上行或下行速率上限
MAX_TRAFFIC_SPEED_BPS = MAX_TRAFFIC_SPEED_GBPS * 10 ** 9

INITIALIZED_DB_PATHS = set()  # 记录当前进程已初始化的数据库路径，避免重复初始化


def get_beijing_time_tuple(timestamp):
    """将 Unix 时间戳转换为北京时间元组。"""
    return time.gmtime(timestamp + BEIJING_UTC_OFFSET)


# Python 2.7 中普通函数作为类属性会被绑定为实例方法，需显式声明为静态方法。
logging.Formatter.converter = staticmethod(get_beijing_time_tuple)


# ── 启动参数 ────────────────────────────────────────────────────────────────

def parse_bool(value):
    """将命令行字符串解析为布尔值。"""
    if isinstance(value, bool):
        return value

    value_text = str(value).strip().lower()
    if value_text in ('true', '1', 'yes', 'y', 'on'):
        return True
    if value_text in ('false', '0', 'no', 'n', 'off'):
        return False

    raise argparse.ArgumentTypeError(
        "traffic_api_post 仅支持 true/false、1/0、yes/no"
    )


def parse_args(argv):
    """解析启动参数，校验普通模式重报的 Unix 秒闭区间。"""
    parser = argparse.ArgumentParser(
        description='按整五分钟窗口统计网卡流量并写入本地数据库。'
    )
    parser.add_argument(
        '--TRAFFIC_UPLOAD_URL',
        '--traffic_upload_url',
        dest='traffic_upload_url',
        required=True,
        help='流量上报接口 URL，必须填写。'
    )
    parser.add_argument(
        '--traffic_api_post',
        type=parse_bool,
        default=False,
        help='是否将每个五分钟窗口的数据 POST 到流量接口，默认 false。'
    )
    parser.add_argument(
        '--ip',
        default=None,
        help='算力服务器流量上报接口使用的当前主机 IP。'
    )
    parser.add_argument(
        '--replay', nargs=2, type=LONG_TYPE, metavar=('START', 'END'),
        help='普通模式按 time_id 重报，起止 Unix 秒均包含在内。'
    )
    args = parser.parse_args(argv)
    if args.replay:
        if not args.traffic_api_post or args.ip is not None or is_compute_server_upload_url(args.traffic_upload_url):
            parser.error('--replay 仅适用于开启上报的普通模式。')
        start, end = args.replay
        if not 0 <= start <= end < 253402300800 - BEIJING_UTC_OFFSET:
            parser.error('请按先后顺序传入有效的 Unix 秒，不能使用毫秒。')
    return args


def is_compute_server_upload_url(traffic_upload_url):
    """根据上报 URL 判断当前是否使用算力服务器流量上报接口。"""
    if not traffic_upload_url:
        return False
    normalized_url = str(traffic_upload_url).split('?', 1)[0].rstrip('/')
    return normalized_url.endswith('/' + COMPUTE_SERVER_TRAFFIC_UPLOAD_PATH_SUFFIX)


class UploadConfig(object):
    """采集与上报共用的启动配置，接口路径决定上报模式。"""

    def __init__(self, enabled, url, ip_address=None):
        """校验算力服务器 IP，并保存请求配置。"""
        self.enabled = enabled
        self.url = url
        self.ip_address = ip_address
        self.is_compute_server = is_compute_server_upload_url(url)
        if self.is_compute_server and not ip_address:
            raise ValueError("使用 compute-server-upload 上报接口时必须传入 --ip 参数。")
        self.api_key = TRAFFIC_UPLOAD_API_KEY
        self.timeout = TRAFFIC_UPLOAD_TIMEOUT
        self.max_retries = TRAFFIC_UPLOAD_MAX_RETRIES


# ── 北京时间与月度数据库路径 ────────────────────────────────────────────────

def format_beijing_time(timestamp):
    """格式化 Unix 时间戳对应的北京时间。"""
    return time.strftime('%Y-%m-%d %H:%M:%S', get_beijing_time_tuple(timestamp))


def get_monthly_db_path(timestamp):
    """根据北京时间自然月生成 SQLite 数据库文件路径。"""
    beijing_time = get_beijing_time_tuple(timestamp)
    db_name = os.path.basename(DB_PATH)
    db_stem, db_ext = os.path.splitext(db_name)

    if not db_ext:
        db_ext = '.db'

    monthly_name = '{0}_{1:04d}{2:02d}{3}'.format(
        db_stem,
        beijing_time.tm_year,
        beijing_time.tm_mon,
        db_ext
    )

    return os.path.join(DB_DIR, monthly_name)


def ensure_dir(dir_path, dir_desc):
    """确保指定目录存在。"""
    if os.path.isdir(dir_path):
        return

    if os.path.exists(dir_path):
        raise OSError("{0}已存在但不是目录: {1}".format(dir_desc, dir_path))

    os.makedirs(dir_path)


def ensure_monthly_db(timestamp):
    """确保指定时间戳所属北京时间自然月的数据库可用。"""
    db_path = get_monthly_db_path(timestamp)
    if db_path not in INITIALIZED_DB_PATHS:
        ensure_dir(DB_DIR, '数据库保存目录')
        init_db(db_path)
        INITIALIZED_DB_PATHS.add(db_path)

    return db_path


def get_monthly_api_log_path(timestamp, suffix=''):
    """按北京时间自然月和文件后缀生成 API 日志路径。"""
    beijing_time = get_beijing_time_tuple(timestamp)
    log_name = 'traffic_api_{0:04d}{1:02d}{2}.log'.format(
        beijing_time.tm_year,
        beijing_time.tm_mon,
        suffix
    )
    return os.path.join(API_LOG_DIR, log_name)


def get_monthly_api_error_log_path(timestamp):
    """根据北京时间自然月生成 API 异常日志文件路径。"""
    return get_monthly_api_log_path(timestamp, '_error')


def is_public_ipv4(address):
    """沿用设备代理的公网 IPv4 规则，排除私网、共享地址及其他特殊网段。"""
    if address in ('192.0.0.9', '192.0.0.10'):
        return True
    try:
        value = struct.unpack('!I', socket.inet_pton(socket.AF_INET, address))[0]
    except socket.error:
        return False
    for network, bits in NON_PUBLIC_IPV4:
        start = struct.unpack('!I', socket.inet_aton(network))[0]
        if value >> (32 - bits) == start >> (32 - bits):
            return False
    return True


def read_public_ipv4_by_iface():
    """按接口保留 ip 命令列出的首个公网 IPv4，查询失败时返回 None。"""
    try:
        output = subprocess.check_output(
            ['ip', '-o', '-4', 'addr', 'show', 'scope', 'global'],
            stderr=subprocess.STDOUT
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        logger.warning("无法查询网卡 IPv4：%s", exc)
        return None

    addresses = {}
    for line in output.decode('utf-8', 'replace').splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] != 'inet':
            continue
        if 'tentative' in fields or 'dadfailed' in fields:
            continue
        address = fields[3].split('/')[0]
        if is_public_ipv4(address):
            addresses.setdefault(fields[1].split('@')[0], address)
    return addresses


class UploadFilter(object):
    """同轮上报共用地址快照，每个缺少公网 IPv4 的接口只提示一次。"""

    def __init__(self, config, public_ifaces):
        """保存上报模式、本机公网接口及本轮已提示的接口。"""
        self.config = config
        self.public_ifaces = public_ifaces
        self.reported = set()

    def select(self, records, retry=False):
        """依次检查接口模式和公网 IPv4 绑定，日志补报额外剔除负速率。"""
        selected = []
        negative_ifaces = []
        skipped = set()
        for record in records:
            iface = record[1]
            if self.config.is_compute_server and iface != COMPUTE_SERVER_TRAFFIC_IFACE:
                continue
            if iface not in self.public_ifaces:
                skipped.add(iface)
                continue
            if retry and (record[3] < 0 or record[4] < 0):
                negative_ifaces.append(iface)
                continue
            selected.append(record)
        new_skips = skipped - self.reported
        if new_skips:
            logger.info("未绑定公网 IPv4，跳过上报：%s", ', '.join(sorted(new_skips)))
            self.reported.update(new_skips)
        if negative_ifaces:
            logger.warning("补报已剔除负速率接口：%s", ','.join(negative_ifaces))
        return selected


def build_traffic_payload(records, config):
    """普通模式按窗口和 MAC 汇总速率，算力模式按主机 IP 构造上报项。"""
    identity_key = 'ip' if config.is_compute_server else 'mac'
    payload = [
        {
            'time_id': LONG_TYPE(record[0]),
            identity_key: config.ip_address if config.is_compute_server else record[2],
            'rx_speed': LONG_TYPE(record[3]),
            'tx_speed': LONG_TYPE(record[4])
        }
        for record in records
    ]
    if config.is_compute_server:
        return payload

    items_by_key = {}
    merged_payload = []
    for item in payload:
        item['mac'] = item['mac'].strip().lower()
        key = (item['time_id'], item['mac'])
        existing_item = items_by_key.get(key)
        if existing_item is None:
            items_by_key[key] = item
            merged_payload.append(item)
        else:
            existing_item['rx_speed'] += item['rx_speed']
            existing_item['tx_speed'] += item['tx_speed']
    return merged_payload


def decode_response_body(response_body):
    """将 HTTP 响应体转换为日志可写入的文本。"""
    if isinstance(response_body, str):
        return response_body

    try:
        return response_body.decode('utf-8')
    except UnicodeDecodeError:
        return response_body.decode('utf-8', 'replace')


def append_api_log(timestamp, status_code, response_body):
    """将一次 API 请求响应内容追加写入北京时间月度日志文件。"""
    ensure_dir(API_LOG_DIR, 'API 日志目录')
    log_path = get_monthly_api_log_path(timestamp)
    log_time = format_beijing_time(time.time())
    window_time = format_beijing_time(timestamp)
    body_text = decode_response_body(response_body)

    with open(log_path, 'a') as file_obj:
        file_obj.write(
            '[{0}] window_time={1} status={2}\n{3}\n\n'.format(
                log_time,
                window_time,
                status_code,
                body_text
            )
        )


def format_records_for_api_error_log(records):
    """将入库记录格式化为 API 异常日志文本。"""
    if not records:
        return '(无入库数据)'

    return '\n'.join(repr(record) for record in records)


def append_api_error_log(timestamp, error_message, records, response_body=None):
    """将一次 API 上报异常及对应入库数据追加写入月度异常日志文件。"""
    ensure_dir(API_LOG_DIR, 'API 日志目录')
    log_path = get_monthly_api_error_log_path(timestamp)
    log_time = format_beijing_time(time.time())
    window_time = format_beijing_time(timestamp)
    body_text = ''
    if response_body is not None:
        body_text = decode_response_body(response_body)

    with open(log_path, 'a') as file_obj:
        file_obj.write(
            '[{0}] window_time={1} time_id={2} error={3}\n'.format(
                log_time,
                window_time,
                LONG_TYPE(timestamp),
                error_message
            )
        )
        if body_text:
            file_obj.write('response_body:\n{0}\n'.format(body_text))
        file_obj.write('records:\n{0}\n\n'.format(
            format_records_for_api_error_log(records)
        ))


def list_api_error_log_paths():
    """按文件名升序列出 API 月度异常日志。"""
    if not os.path.isdir(API_LOG_DIR):
        return []
    return [
        os.path.join(API_LOG_DIR, name)
        for name in sorted(os.listdir(API_LOG_DIR))
        if name.startswith('traffic_api_') and name.endswith(API_ERROR_LOG_SUFFIX)
    ]


def split_api_error_log_entries(log_text):
    """按异常日志头切分记录，保留多行响应和流量明细。"""
    header_markers = (' window_time=', ' time_id=', ' error=')
    entries = []
    current_lines = []

    for line in log_text.splitlines():
        is_entry_header = (
            line.startswith('[')
            and all(marker in line for marker in header_markers)
        )
        if is_entry_header and current_lines:
            entry_text = '\n'.join(current_lines).strip()
            if entry_text:
                entries.append(entry_text)
            current_lines = [line]
            continue

        current_lines.append(line)

    entry_text = '\n'.join(current_lines).strip()
    if entry_text:
        entries.append(entry_text)

    return entries


def parse_api_error_log_records(entry_lines):
    """从单条异常日志中解析已入库记录列表。"""
    records_index = None
    for index, line in enumerate(entry_lines):
        if line == 'records:':
            records_index = index

    if records_index is None:
        raise ValueError("异常日志缺少 records 段。")

    records = []
    for line in entry_lines[records_index + 1:]:
        line = line.strip()
        if not line or line == '(无入库数据)':
            continue
        record = ast.literal_eval(re.sub(r'(?<=\d)L\b', '', line))
        records.append(record)

    return records


def parse_api_error_log_entry(entry_text):
    """从异常日志条目解析窗口时间戳和流量记录。"""
    entry_lines = entry_text.splitlines()
    if not entry_lines:
        raise ValueError("异常日志记录为空。")

    match = re.search(r' time_id=(\d+) error=', entry_lines[0])
    if not match:
        raise ValueError("异常日志头缺少有效的 time_id。")
    timestamp = LONG_TYPE(match.group(1))
    records = parse_api_error_log_records(entry_lines)
    return timestamp, records


def retry_api_error_log_entry(entry_text, log_path, upload_filter):
    """补报一条异常记录，成功或无有效数据时返回 True 以清理原条目。"""
    try:
        window_start, records = parse_api_error_log_entry(entry_text)
        selected = upload_filter.select(records, retry=True)
        if not selected:
            return True
        return submit_window(selected, window_start, upload_filter.config, retry=True)
    except Exception as exc:
        logger.warning("补报失败，保留原记录，文件=%s，原因: %s", log_path, exc)
        return False


def retry_failed_upload_records_from_logs(upload_filter):
    """仅补报 API 异常日志中的记录，保留解析或上报失败的条目。"""
    try:
        log_paths = list_api_error_log_paths()
    except OSError as exc:
        logger.warning("读取 API 异常日志目录失败，跳过补报: %s", exc)
        return

    for log_path in log_paths:
        try:
            with open(log_path, 'r') as file_obj:
                entries = split_api_error_log_entries(file_obj.read())
            remaining = [
                entry for entry in entries
                if not retry_api_error_log_entry(entry, log_path, upload_filter)
            ]
            if len(remaining) == len(entries):
                continue
            with open(log_path, 'w') as file_obj:
                for entry in remaining:
                    file_obj.write(entry + '\n\n')
            logger.info(
                "已清理 API 异常日志，文件=%s，清理数=%d，保留数=%d",
                log_path, len(entries) - len(remaining), len(remaining)
            )
        except (IOError, OSError, UnicodeError) as exc:
            logger.error("读写 API 异常日志失败，文件=%s，原因: %s", log_path, exc)


def calculate_upload_bucket_count(spread_window, bucket_seconds):
    """计算上报分散窗口内可用的 100ms 桶数量。"""
    if bucket_seconds <= 0:
        return 1

    bucket_count = int(spread_window / bucket_seconds)
    if bucket_count <= 0:
        return 1

    return bucket_count


def calculate_random_upload_delay():
    """随机选择上报桶，返回延迟秒数、桶序号和总桶数。"""
    bucket_count = calculate_upload_bucket_count(
        TRAFFIC_UPLOAD_SPREAD_WINDOW,
        TRAFFIC_UPLOAD_BUCKET_SECONDS
    )
    bucket_index = random.SystemRandom().randrange(bucket_count)
    delay_seconds = bucket_index * TRAFFIC_UPLOAD_BUCKET_SECONDS
    return delay_seconds, bucket_index, bucket_count


def sleep_until_upload_bucket(window_end, delay_seconds):
    """等待到当前窗口结束后的指定上报桶时间点。"""
    upload_ts = window_end + delay_seconds
    remaining = upload_ts - time.time()
    if remaining <= 0:
        return

    logger.info(
        "等待流量 API 上报分散桶，预计北京时间: %s，剩余 %.3f 秒",
        format_beijing_time(upload_ts),
        remaining
    )
    sleep_until(upload_ts)


def post_json(config, payload):
    """发送 JSON 请求，保留 HTTP 错误响应的状态码和正文。"""
    body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    request_headers = {
        'Content-Type': 'application/json',
        'x-api-key': config.api_key
    }

    try:
        request = urllib_request.Request(config.url, data=body, headers=request_headers)
        response = urllib_request.urlopen(request, timeout=config.timeout)
    except Exception as exc:
        # HTTPError 仍然带有接口响应体，需要作为一次有效请求响应写入日志。
        if hasattr(exc, 'read') and hasattr(exc, 'code'):
            with closing(exc):
                return exc.code, exc.read()
        raise

    with closing(response):
        return response.getcode(), response.read()


def parse_status_code(status_code):
    """将 HTTP 状态码转为整数，无法转换时返回 None。"""
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return None


def is_retryable_status(status_code):
    """判断 HTTP 响应状态码是否适合重试。"""
    status_code_int = parse_status_code(status_code)
    if status_code_int is None:
        return False

    return status_code_int == 429 or status_code_int >= 500


def is_success_status(status_code):
    """判断 HTTP 状态码是否为 2xx。"""
    status_code_int = parse_status_code(status_code)
    if status_code_int is None:
        return False

    return 200 <= status_code_int < 300


def calculate_upload_retry_delay(retry_index):
    """计算流量上报重试前的等待时间。"""
    if retry_index <= 0:
        retry_index = 1

    delay_seconds = TRAFFIC_UPLOAD_RETRY_BASE_DELAY * (2 ** (retry_index - 1))
    return min(delay_seconds, TRAFFIC_UPLOAD_RETRY_MAX_DELAY)


def post_upload_records(records, config):
    """构造请求并按退避策略重试，返回状态码、响应体和请求次数。"""
    payload = build_traffic_payload(records, config)
    attempts_limit = max(0, config.max_retries) + 1
    for attempt in range(1, attempts_limit + 1):
        try:
            status_code, response_body = post_json(config, payload)
            if not is_retryable_status(status_code) or attempt >= attempts_limit:
                return status_code, response_body, attempt

            delay_seconds = calculate_upload_retry_delay(attempt)
            logger.warning(
                "流量 API 上报返回可重试状态，status=%s，第 %d/%d 次请求失败，"
                "将在 %.1f 秒后重试。",
                status_code,
                attempt,
                attempts_limit,
                delay_seconds
            )
        except Exception as exc:
            if attempt >= attempts_limit:
                raise

            delay_seconds = calculate_upload_retry_delay(attempt)
            logger.warning(
                "流量 API 上报请求异常，第 %d/%d 次请求失败: %s，将在 %.1f 秒后重试。",
                attempt,
                attempts_limit,
                exc,
                delay_seconds
            )

        time.sleep(delay_seconds)


def log_ignored_upload_items(response_body):
    """在终端提示平台忽略的记录，兼容未返回明细的旧版接口。"""
    try:
        response = json.loads(response_body)
    except (ValueError, TypeError):
        return
    data = response.get('data') if isinstance(response, dict) else None
    items = data.get('ignored_items') if isinstance(data, dict) else None
    if isinstance(items, list) and items:
        logger.warning("平台忽略了 %d 条流量记录，明细=%s", len(items), json.dumps(items))


def submit_window(records, window_start, config, retry=False):
    """处理实时上报与日志补报结果，补报失败时保留原条目，避免重复写入异常日志。"""
    action = '补报' if retry else '上报'
    try:
        status, body, attempts = post_upload_records(records, config)
    except Exception as exc:
        status, body, success = 'ERROR', str(exc), False
        logger.error("流量 API %s异常，time_id=%d，原因: %s", action, window_start, exc)
        if retry:
            return False
    else:
        success = is_success_status(status)
        if success and not config.is_compute_server:
            log_ignored_upload_items(body)
        log_result = logger.info if success else logger.warning
        log_result(
            "流量 API %s完成，time_id=%d，status=%s，记录数=%d，请求次数=%d",
            action, window_start, status, len(records), attempts
        )

    try:
        append_api_log(window_start, status, body)
    except Exception as exc:
        logger.error("写入 API 响应日志失败: %s", exc)

    if not success and not retry:
        error = body if status == 'ERROR' else 'HTTP status {0}'.format(status)
        response = None if status == 'ERROR' else body
        try:
            append_api_error_log(window_start, error, records, response)
        except Exception as exc:
            logger.error("写入 API 异常日志失败: %s", exc)
    return success


def upload_traffic_records(records, window_start, config):
    """先补报历史失败记录，再上报当前窗口的有效接口。"""
    public_ifaces = read_public_ipv4_by_iface()
    if public_ifaces is None:
        return
    upload_filter = UploadFilter(config, public_ifaces)
    retry_failed_upload_records_from_logs(upload_filter)
    selected = upload_filter.select(records)
    if selected:
        submit_window(selected, window_start, config)


# ── 数据库操作 ────────────────────────────────────────────────────────────────

def create_table(cursor):
    """创建目标数据表。"""
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS {table_name} (
            time_id         BIGINT NOT NULL,
            iface           TEXT   NOT NULL,
            mac             TEXT   NOT NULL,
            rx_speed        BIGINT NOT NULL,
            tx_speed        BIGINT NOT NULL,
            public_ipv4     TEXT,
            PRIMARY KEY (time_id, iface)
        )
    '''.format(table_name=TABLE_NAME))


def get_table_columns(cursor, table_name):
    """读取表的原始列定义，供统一标准化后比对。"""
    cursor.execute("PRAGMA table_info({0})".format(table_name))
    return [(row[1], row[2]) for row in cursor.fetchall()]


def normalize_columns(columns):
    """统一列类型的空值和大小写，便于比对表结构。"""
    return [(name, (col_type or '').upper()) for name, col_type in columns]


def ensure_table_schema(cursor):
    """校验月库表结构，为旧版五列表原地添加可空的公网 IPv4 列。"""
    current_columns = normalize_columns(get_table_columns(cursor, TABLE_NAME))
    expected_columns = normalize_columns(EXPECTED_COLUMNS)

    if not current_columns:
        create_table(cursor)
        return

    if current_columns == expected_columns:
        return

    if current_columns == expected_columns[:-1]:
        cursor.execute('ALTER TABLE {0} ADD COLUMN public_ipv4 TEXT'.format(TABLE_NAME))
        return

    backup_table = '{0}_legacy_{1}'.format(TABLE_NAME, int(time.time()))
    logger.warning("检测到旧表结构不匹配，旧表将重命名为 %s", backup_table)
    cursor.execute(
        'ALTER TABLE {0} RENAME TO {1}'.format(TABLE_NAME, backup_table)
    )
    create_table(cursor)


@contextmanager
def database_cursor(db_path):
    """统一 SQLite 文本读取和事务管理，退出时关闭连接。"""
    with closing(sqlite3.connect(db_path)) as conn:
        # Python 2 的 str 保留 UTF-8 字节，避免接口名和 MAC 与中文日志混用时触发 ASCII 解码。
        conn.text_factory = str
        with conn:
            yield conn.cursor()


def init_db(db_path):
    """初始化数据库并校验表结构。"""
    with database_cursor(db_path) as cursor:
        ensure_table_schema(cursor)
    logger.info("数据库已就绪: %s", db_path)


def save_records(db_path, records):
    """入库前一次获取各接口公网 IPv4，未绑定或查询失败时写入 NULL。"""
    if not records:
        return

    addresses = read_public_ipv4_by_iface() or {}
    with database_cursor(db_path) as cursor:
        cursor.executemany(
            '''
            INSERT OR REPLACE INTO {table_name} (
                time_id, iface, mac, rx_speed, tx_speed, public_ipv4
            ) VALUES (?, ?, ?, ?, ?, ?)
            '''.format(table_name=TABLE_NAME),
            (record + (addresses.get(record[1]),) for record in records)
        )


def load_records_in_range(db_path, start, end):
    """查询单个月库中闭区间内的记录，按窗口和接口排序，上报前释放数据库连接。"""
    with database_cursor(db_path) as cursor:
        cursor.execute(
            '''
            SELECT time_id, iface, mac, rx_speed, tx_speed
            FROM {table_name}
            WHERE time_id BETWEEN ? AND ?
            ORDER BY time_id, iface
            '''.format(table_name=TABLE_NAME),
            (LONG_TYPE(start), LONG_TYPE(end))
        )
        return cursor.fetchall()


def iter_monthly_db_paths(start, end):
    """按北京时间依次生成起止 Unix 秒覆盖的月库路径。"""
    while start <= end:
        yield get_monthly_db_path(start)
        current = get_beijing_time_tuple(start)
        days = calendar.monthrange(current.tm_year, current.tm_mon)[1]
        start = calendar.timegm((current.tm_year, current.tm_mon, days, 0, 0, 0)) + 86400 - BEIJING_UTC_OFFSET


def replay_traffic(config, start, end):
    """按时间顺序重报普通流量，仅向终端输出结果，读取或上报失败时返回非零退出码。"""
    public_ifaces = read_public_ipv4_by_iface()
    if public_ifaces is None:
        return 1
    upload_filter = UploadFilter(config, public_ifaces)
    succeeded = failed = read_errors = 0
    for db_path in iter_monthly_db_paths(start, end):
        if not os.path.isfile(db_path):
            logger.warning("跳过不存在的月库 %s", db_path)
            continue
        try:
            records = load_records_in_range(db_path, start, end)
        except sqlite3.Error as exc:
            logger.error("读取月库 %s 失败: %s", db_path, exc)
            read_errors += 1
            continue
        for time_id, rows in groupby(records, itemgetter(0)):
            upload_records = upload_filter.select(rows)
            if not upload_records:
                continue
            try:
                status, body, _ = post_upload_records(upload_records, config)
            except Exception as exc:
                logger.error("重报失败，time_id=%d: %s", time_id, exc)
                failed += 1
                continue
            if is_success_status(status):
                log_ignored_upload_items(body)
                succeeded += 1
            else:
                logger.error("重报失败，time_id=%d，status=%s", time_id, status)
                failed += 1
    logger.info("重报完成，成功窗口=%d，失败窗口=%d，读取失败月库=%d", succeeded, failed, read_errors)
    return 1 if failed or read_errors else 0


# ── 网络数据读取 ──────────────────────────────────────────────────────────────

def read_net_dev():
    """解析 /proc/net/dev，返回各网卡的收发字节数。"""
    counters = {}
    try:
        with open(NET_DEV_PATH, 'r') as file_obj:
            lines = file_obj.readlines()
    except IOError as exc:
        logger.error("读取 %s 失败: %s", NET_DEV_PATH, exc)
        return counters

    # 前两行是表头，从第三行开始。
    for line in lines[2:]:
        line = line.strip()
        if not line:
            continue

        parts = line.split()
        iface = parts[0].rstrip(':')
        if iface == 'lo':
            continue

        try:
            rx_bytes = LONG_TYPE(parts[1])
            tx_bytes = LONG_TYPE(parts[9])
        except (IndexError, ValueError):
            logger.warning("跳过无法解析的网卡统计行: %s", line)
            continue

        counters[iface] = {
            'rx_bytes': rx_bytes,
            'tx_bytes': tx_bytes
        }

    return counters


def parse_vlan_children_by_parent(lines):
    """解析 VLAN 配置并按父接口归集直属 VLAN 子接口。"""
    children_by_parent = {}
    for line in lines:
        parts = [part.strip() for part in line.split('|')]
        if len(parts) < 3 or parts[0] == 'VLAN Dev name':
            continue

        child_iface = parts[0]
        parent_iface = parts[2]
        if not child_iface or not parent_iface:
            continue

        children_by_parent.setdefault(parent_iface, []).append(child_iface)

    for parent_iface in children_by_parent:
        children_by_parent[parent_iface] = sorted(set(
            children_by_parent[parent_iface]
        ))
    return children_by_parent


def read_vlan_children_by_parent():
    """读取父接口到直属 VLAN 子接口的映射，无法读取时返回空字典。"""
    if not os.path.exists(NET_VLAN_CONFIG_PATH):
        return {}

    try:
        with open(NET_VLAN_CONFIG_PATH, 'r') as file_obj:
            return parse_vlan_children_by_parent(file_obj.readlines())
    except IOError as exc:
        logger.warning("读取 %s 失败，将保留父接口原始流量: %s", NET_VLAN_CONFIG_PATH, exc)
        return {}


def get_mac_address(iface):
    """通过 ioctl(SIOCGIFHWADDR) 获取网卡 MAC 地址。"""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ifreq = struct.pack('16sH14s', iface.encode('utf-8')[:15], 0, b'\x00' * 14)
        response = fcntl.ioctl(sock.fileno(), SIOCGIFHWADDR, ifreq)
        mac_bytes = struct.unpack('16sH6B8s', response)[2:8]
        return ':'.join('%02x' % item for item in mac_bytes)
    except Exception as exc:
        logger.warning("获取 %s MAC 失败: %s", iface, exc)
        return DEFAULT_MAC
    finally:
        if sock is not None:
            sock.close()


def get_collectible_mac(iface):
    """获取可用于统计的 MAC 地址。"""
    mac = get_mac_address(iface)
    if mac == DEFAULT_MAC:
        return None

    return mac


def find_counter_window_anomaly(prev_counters, cur_counters):
    """检查两次采样的接口及计数器，返回异常原因，正常时返回 None。"""
    if not prev_counters or not cur_counters:
        return "窗口起点或终点的网络计数器采样为空"

    prev_ifaces = set(prev_counters.keys())
    cur_ifaces = set(cur_counters.keys())
    if prev_ifaces != cur_ifaces:
        missing_ifaces = sorted(prev_ifaces - cur_ifaces)
        added_ifaces = sorted(cur_ifaces - prev_ifaces)
        return "窗口内网卡集合发生变化，缺失={0}，新增={1}".format(
            missing_ifaces,
            added_ifaces
        )

    for iface in sorted(prev_ifaces):
        prev_values = prev_counters.get(iface)
        cur_values = cur_counters.get(iface)
        if not isinstance(prev_values, dict) or not isinstance(cur_values, dict):
            return "网卡 {0} 的计数器结构异常".format(iface)

        for counter_name in ('rx_bytes', 'tx_bytes'):
            if counter_name not in prev_values or counter_name not in cur_values:
                return "网卡 {0} 缺少 {1} 计数器".format(
                    iface,
                    counter_name
                )

            prev_value = prev_values[counter_name]
            cur_value = cur_values[counter_name]
            if (
                isinstance(prev_value, bool)
                or isinstance(cur_value, bool)
                or not isinstance(prev_value, (int, LONG_TYPE))
                or not isinstance(cur_value, (int, LONG_TYPE))
            ):
                return "网卡 {0} 的 {1} 计数器不是整数".format(
                    iface,
                    counter_name
                )

            if (
                prev_value < 0
                or cur_value < 0
                or prev_value > MAX_NET_COUNTER_VALUE
                or cur_value > MAX_NET_COUNTER_VALUE
            ):
                return "网卡 {0} 的 {1} 计数器超出有效范围".format(
                    iface,
                    counter_name
                )

            if cur_value < prev_value:
                return (
                    "网卡 {0} 的 {1} 计数器下降，prev={2}，cur={3}"
                ).format(iface, counter_name, prev_value, cur_value)

    return None


def round_half_up(value):
    """对数值执行传统意义上的四舍五入，并返回整数。"""
    if value >= 0:
        return LONG_TYPE(math.floor(value + 0.5))

    return LONG_TYPE(math.ceil(value - 0.5))


def build_adjusted_counter_deltas(
    prev_counters,
    cur_counters,
    vlan_children_by_parent
):
    """根据已校验的计数器计算增量，并直接扣除 VLAN 子接口增量。"""
    raw_deltas = {}
    for iface in prev_counters:
        prev_values = prev_counters[iface]
        cur_values = cur_counters[iface]
        raw_deltas[iface] = {
            'rx_delta': cur_values['rx_bytes'] - prev_values['rx_bytes'],
            'tx_delta': cur_values['tx_bytes'] - prev_values['tx_bytes']
        }

    adjusted_deltas = dict(
        (iface, dict(values)) for iface, values in raw_deltas.items()
    )
    for parent_iface, child_ifaces in vlan_children_by_parent.items():
        if parent_iface not in raw_deltas:
            continue

        child_rx_delta = sum(
            raw_deltas[child_iface]['rx_delta']
            for child_iface in child_ifaces
            if child_iface in raw_deltas
        )
        child_tx_delta = sum(
            raw_deltas[child_iface]['tx_delta']
            for child_iface in child_ifaces
            if child_iface in raw_deltas
        )
        parent_rx_delta = raw_deltas[parent_iface]['rx_delta']
        parent_tx_delta = raw_deltas[parent_iface]['tx_delta']

        adjusted_deltas[parent_iface] = {
            'rx_delta': parent_rx_delta - child_rx_delta,
            'tx_delta': parent_tx_delta - child_tx_delta
        }

    return adjusted_deltas


def build_record(window_start, iface, counter_deltas, elapsed):
    """按实际采样秒数计算平均速率，MAC 无效或速率越界时返回 None。"""
    mac = get_collectible_mac(iface)
    if mac is None:
        logger.info("跳过网卡 %s：无法获取有效 MAC 信息", iface)
        return None

    rx_delta = counter_deltas.get('rx_delta', 0)
    tx_delta = counter_deltas.get('tx_delta', 0)

    rx_speed = (float(rx_delta) * 8.0) / elapsed
    tx_speed = (float(tx_delta) * 8.0) / elapsed
    if rx_speed < 0 or tx_speed < 0:
        logger.warning(
            "跳过网卡 %s 负速率记录，不入库且不上报："
            "rx_speed=%.2f bps，tx_speed=%.2f bps。",
            iface,
            rx_speed,
            tx_speed
        )
        return None

    if (
        rx_speed > MAX_TRAFFIC_SPEED_BPS
        or tx_speed > MAX_TRAFFIC_SPEED_BPS
    ):
        logger.warning(
            "跳过网卡 %s 异常流量记录，不入库且不上报："
            "rx_speed=%.2f bps，tx_speed=%.2f bps，上限=%d Gbps。",
            iface,
            rx_speed,
            tx_speed,
            MAX_TRAFFIC_SPEED_GBPS
        )
        return None

    rx_speed_rounded = round_half_up(rx_speed)
    tx_speed_rounded = round_half_up(tx_speed)
    return (
        LONG_TYPE(window_start),
        iface,
        mac,
        rx_speed_rounded,
        tx_speed_rounded
    )


def resolve_window_ifaces(counters, is_compute_server_upload):
    """普通模式记录所有接口，算力模式仅记录指定接口。"""
    if is_compute_server_upload:
        if COMPUTE_SERVER_TRAFFIC_IFACE not in counters:
            logger.warning(
                "算力服务器流量上报模式未找到 %s 网卡，本窗口不会生成记录。",
                COMPUTE_SERVER_TRAFFIC_IFACE
            )
            return []
        return [COMPUTE_SERVER_TRAFFIC_IFACE]
    return sorted(counters)


# ── 整五分钟对齐 ──────────────────────────────────────────────────────────────

def current_aligned_window_start(timestamp, interval):
    """计算指定时间戳所在的 interval 对齐窗口开始时间。"""
    return int(timestamp // interval) * interval


def should_skip_startup_window(startup_sample_time, window_end):
    """判断程序启动时是否应跳过当前剩余窗口。"""
    remaining_seconds = window_end - startup_sample_time
    return remaining_seconds < MIN_STARTUP_WINDOW_REMAINING_SECONDS


def sleep_until(target_ts):
    """阻塞等待直到目标 Unix 时间戳到达。"""
    while True:
        remaining = target_ts - time.time()
        if remaining <= 0:
            break
        time.sleep(min(remaining, 1.0))


def log_iface_snapshot(counters):
    """输出当前识别到的网卡基础信息。"""
    logger.info("=== 当前主机网卡信息 ===")
    for iface in sorted(counters.keys()):
        mac = get_collectible_mac(iface)
        if mac is None:
            logger.info("  %-12s 已跳过：无法获取有效 MAC 信息", iface)
            continue
        logger.info(
            "  %-12s MAC: %s",
            iface, mac
        )
    logger.info("========================")


# ── 主循环 ───────────────────────────────────────────────────────────────────

def run_upload_worker(upload_queue, config):
    """在单个后台线程中串行执行窗口上报及历史补报。"""
    while True:
        records, window_start, window_end = upload_queue.get()
        try:
            upload_delay_seconds, upload_bucket_index, upload_bucket_count = (
                calculate_random_upload_delay()
            )
            logger.info(
                "当前窗口流量 API 上报随机分桶：bucket=%d/%d，窗口结束后延迟 %.3f 秒。",
                upload_bucket_index,
                upload_bucket_count,
                upload_delay_seconds
            )
            sleep_until_upload_bucket(window_end, upload_delay_seconds)
            upload_traffic_records(records, window_start, config)
        except Exception:
            logger.exception("后台流量上报任务异常，time_id=%d", window_start)
        finally:
            upload_queue.task_done()


def process_window_records(
    window_start, prev_counters, cur_counters, elapsed, window_end, upload_queue, config
):
    """校验采样窗口，保存并返回各接口记录，启用上报时将有效记录入队。"""
    if elapsed <= 0:
        logger.warning(
            "跳过异常流量窗口，time_id=%d，不入库且不上报："
            "采样耗时 elapsed=%.6f 秒。",
            window_start,
            elapsed
        )
        return []

    anomaly_reason = find_counter_window_anomaly(prev_counters, cur_counters)
    if anomaly_reason is not None:
        logger.warning(
            "跳过异常流量窗口，time_id=%d，不入库且不上报：%s",
            window_start,
            anomaly_reason
        )
        return []

    vlan_children_by_parent = read_vlan_children_by_parent()
    adjusted_counter_deltas = build_adjusted_counter_deltas(
        prev_counters,
        cur_counters,
        vlan_children_by_parent
    )
    records = []
    for iface in resolve_window_ifaces(prev_counters, config.is_compute_server):
        record = build_record(
            window_start,
            iface,
            adjusted_counter_deltas[iface],
            elapsed
        )
        if record is None:
            continue
        records.append(record)

        logger.info(
            "  %-12s MAC: %s  下行速率: %.2f bps  上行速率: %.2f bps",
            record[1], record[2], record[3], record[4]
        )

    monthly_db_path = ensure_monthly_db(window_start)
    save_records(monthly_db_path, records)
    logger.info(
        "已保存 %d 条记录，time_id=%d，数据库: %s",
        len(records),
        window_start,
        monthly_db_path
    )

    if upload_queue is not None:
        if not records:
            logger.info(
                "当前窗口无有效流量记录，跳过流量 API 上报，time_id=%d。",
                window_start
            )
            return records

        upload_queue.put_nowait((records, window_start, window_end))
        logger.info("流量 API 上报任务已入队，time_id=%d", window_start)

    return records


def main(config):
    """启动可选后台上报线程，按整五分钟窗口持续采样。"""
    logger.info("程序启动，统计周期 %d 秒，数据库模板: %s", INTERVAL, DB_PATH)
    logger.info("启动参数 traffic_api_post=%s", config.enabled)
    logger.info("启动参数 TRAFFIC_UPLOAD_URL=%s", config.url)
    upload_queue = None
    if config.is_compute_server:
        logger.info(
            "算力服务器流量上报模式已启用，仅记录并上报 %s，ip=%s",
            COMPUTE_SERVER_TRAFFIC_IFACE,
            config.ip_address
        )
    if config.enabled:
        logger.info(
            "已开启流量 API 上报：每个五分钟窗口完成后 POST 到 %s，请求超时时间 %d 秒。",
            config.url,
            config.timeout
        )
        logger.info("流量 API 上报将在每个统计窗口重新随机选择分散桶。")
        upload_queue = queue.Queue()
        upload_thread = threading.Thread(
            target=run_upload_worker,
            args=(upload_queue, config),
            name='traffic-upload'
        )
        upload_thread.daemon = True
        upload_thread.start()
    else:
        logger.info("未开启流量 API 上报；如需开启，请使用 --traffic_api_post true。")

    startup_sample_time = time.time()
    window_start = current_aligned_window_start(startup_sample_time, INTERVAL)
    baseline_ts = int(window_start + INTERVAL)
    if should_skip_startup_window(startup_sample_time, baseline_ts):
        logger.info(
            "程序启动时当前窗口剩余时间不足 %.1f 秒，"
            "跳过该窗口的流量记录和上报，等待下一窗口基线点（北京时间）: %s",
            MIN_STARTUP_WINDOW_REMAINING_SECONDS,
            format_beijing_time(baseline_ts)
        )
        sleep_until(baseline_ts)
        window_start = baseline_ts

    prev_counters = read_net_dev()
    prev_sample_time = time.time()
    log_iface_snapshot(prev_counters)

    while True:
        target_ts = window_start + INTERVAL
        logger.info(
            "采样等待：当前统计窗口 %s ~ %s（北京时间），将在窗口结束时采样，time_id=%d",
            format_beijing_time(window_start),
            format_beijing_time(target_ts),
            window_start
        )
        sleep_until(target_ts)

        cur_counters = read_net_dev()
        cur_sample_time = time.time()
        elapsed = cur_sample_time - prev_sample_time
        process_window_records(
            window_start,
            prev_counters,
            cur_counters,
            elapsed,
            target_ts,
            upload_queue,
            config
        )

        prev_counters = cur_counters
        prev_sample_time = cur_sample_time
        window_start = target_ts


if __name__ == '__main__':
    try:
        args = parse_args(sys.argv[1:])
        config = UploadConfig(args.traffic_api_post, args.traffic_upload_url, args.ip)
        if args.replay:
            sys.exit(replay_traffic(config, *args.replay))
        main(config)
    except KeyboardInterrupt:
        logger.info("程序已手动终止。")
        sys.exit(0)
