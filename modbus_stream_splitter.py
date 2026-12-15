#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modbus TCP 字节流拆帧器（纯 Python 标准库，零第三方依赖）。

用途
====
输入一整段十六进制字节流（相当于 TCP 接收缓冲区里的原始数据），按照
Modbus TCP 的 MBAP 报文头逐帧切分，并把结果输出为 JSON 数组。

MBAP 报文头原理
===============
Modbus TCP 的一帧称为 ADU，由 7 字节 MBAP 头 + PDU 组成：

    偏移  长度  字段            说明
    0     2     事务 ID         Big-Endian，用于匹配请求与响应
    2     2     协议 ID         Modbus TCP 固定为 0x0000
    4     2     长度字段        Big-Endian，表示“它后面的字节数”
    6     1     单元 ID         从站地址，属于长度字段统计范围
    7     N     功能码 + 数据   PDU，第 1 个字节是功能码

    +----------------+-----------+--------+-----+------+----------+
    | 事务 ID (2B)   | 协议 ID(2B)| 长度(2B)|单元 | 功能码| 数据 ... |
    +----------------+-----------+--------+-----+------+----------+
    |<------------ 前 6 字节 ------------>|<--- 长度字段 N 字节 --->|
    |<------------------ 整帧 = 6 + N 字节 ------------------------->|

关键点：长度字段 N 统计的是“单元 ID + PDU”，不包含前面的 6 字节，
所以一整帧的总字节数 = 6 + N，而不是 7 + N。N 的合法范围是 2..254
（最短为“单元 ID + 功能码”，最长为 1 + 253 字节 PDU，整帧最多 260 字节）。

拆帧算法（流式思路）
====================
从偏移 0 开始循环处理缓冲区中尚未消费的字节：

1. 若剩余不足 7 字节，连 MBAP 头都不完整，整段剩余字节记为半包；
2. 否则读出事务 ID、协议 ID、长度字段 N，校验协议 ID 为 0、N 在 2..254；
3. 计算整帧长度 frame_size = 6 + N：
   * 剩余字节 >= frame_size：切出完整帧，偏移前进 frame_size，继续下一帧；
   * 剩余字节 <  frame_size：后面所有字节都属于同一帧但尚未收齐，
     记为半包并结束循环（TCP 是字节流，不能跳过缺口继续往后找帧头）。
4. 若剩余字节恰好为 0，拆帧结束。

半包条目的含义
==============
* incomplete 为 true；
* remaining_length 是这段半包当前已有的字节数（即缓冲区剩余字节数）；
* frame_hex 是这段半包目前已收到的原始字节（小写十六进制）；
* 事务 ID 已收到 2 字节即可解析，否则为 null；
* 功能码已收到第 8 个字节（偏移 7）即可解析，否则为 null。

完整帧的 incomplete 固定为 false，remaining_length 固定为 0。

不确定的异常
============
协议 ID 非 0、长度字段不在 2..254 范围内属于报文格式非法，而不是半包：
程序抛出 ModbusStreamError（命令行退出码 2，stderr 输出 JSON 错误对象）。

输入格式
========
十六进制字节流可以连续书写，也可以用空格、换行、逗号、分号、冒号、
下划线或短横线分隔；每个片段可带 0x / 0X 前缀，大小写不敏感。
例如 "0001 0000 0006 0103 0000 0001" 与 "000100000006010300000001" 等价。
空白输入表示空字节流，输出 []。

命令行用法
==========
    python modbus_stream_splitter.py 000100000006010300000001
    python modbus_stream_splitter.py "00 01 00 00 00 06 01 03 00 00 00 01"
    python modbus_stream_splitter.py --compact 000100000006010300000001
    type stream.hex | python modbus_stream_splitter.py -
    python modbus_stream_splitter.py < stream.hex

不传 --compact 时输出 2 空格缩进的 JSON 数组；加上后输出单行紧凑 JSON。
退出码：0 表示成功；2 表示输入或命令行参数非法（stdout 为空，stderr 为
{"error": "..."} 形式的 JSON）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Dict, List, Optional, Sequence

__version__ = "1.0.0"

# ---------------------------------------------------------------------------
# Modbus TCP 协议常量
# ---------------------------------------------------------------------------

# MBAP 头总长：事务 ID(2) + 协议 ID(2) + 长度字段(2) + 单元 ID(1)
MBAP_HEADER_SIZE = 7

# 整帧长度 = 前 6 字节（事务 ID、协议 ID、长度字段）+ 长度字段 N
MBAP_PREFIX_SIZE = 6

# 长度字段 N = 单元 ID(1) + PDU。PDU 至少包含 1 字节功能码、最多 253 字节
MIN_LENGTH_FIELD = 2
MAX_LENGTH_FIELD = 254  # 1 字节单元 ID + 253 字节最大 PDU

# 协议 ID 为 0x0000 才表示 Modbus 协议
MODBUS_PROTOCOL_ID = 0x0000

# 输入规范化：空白以及常见的十六进制分隔符
_SEPARATOR_RE = re.compile(r"[\s,;:_-]+")
_HEX_DIGITS_RE = re.compile(r"^[0-9a-fA-F]+$")


class ModbusStreamError(ValueError):
    """十六进制输入或 MBAP 头格式非法（不是半包）。"""


# ---------------------------------------------------------------------------
# 输入解析
# ---------------------------------------------------------------------------


def parse_hex_stream(text: str) -> bytes:
    """把十六进制文本解析为字节串。

    允许连续写法与分隔写法（空白、逗号、分号、冒号、下划线、短横线），
    每个片段可以带 0x / 0X 前缀。空文本或只有分隔符的文本表示空字节流。

    异常:
        ModbusStreamError: 出现非法字符、孤立的 0x 前缀，或十六进制数字
            总数为奇数（无法组成完整字节）。
    """
    if not isinstance(text, str):
        raise TypeError(f"十六进制输入必须是 str，实际为 {type(text).__name__}")

    pieces: List[str] = []
    for raw_token in _SEPARATOR_RE.split(text.strip()):
        if not raw_token:
            continue

        token = raw_token
        if token[:2].lower() == "0x":
            token = token[2:]
            if not token:
                raise ModbusStreamError(
                    f"十六进制片段 {raw_token!r} 的 0x 前缀后缺少数字"
                )

        if not _HEX_DIGITS_RE.fullmatch(token):
            bad_char = next(ch for ch in token if ch not in "0123456789abcdefABCDEF")
            raise ModbusStreamError(
                f"十六进制片段 {raw_token!r} 含有非法字符 {bad_char!r}；"
                "只允许 0-9、a-f、A-F，每个片段可带 0x 前缀"
            )
        pieces.append(token)

    digits = "".join(pieces)
    if not digits:
        return b""
    if len(digits) % 2 != 0:
        raise ModbusStreamError(
            f"十六进制数字共 {len(digits)} 位（奇数），无法按 2 位 1 字节组成字节流"
        )
    return bytes.fromhex(digits)


# ---------------------------------------------------------------------------
# MBAP 拆帧
# ---------------------------------------------------------------------------


def _incomplete_entry(
    tail: bytes,
    transaction_id: Optional[int],
    function_code: Optional[int],
) -> Dict[str, Any]:
    """构造一个半包条目；remaining_length 是当前已收到的剩余字节数。"""
    return {
        "frame_hex": tail.hex(),
        "transaction_id": transaction_id,
        "function_code": function_code,
        "incomplete": True,
        "remaining_length": len(tail),
    }


def split_modbus_stream(data: bytes) -> List[Dict[str, Any]]:
    """把一段原始字节流按 Modbus TCP MBAP 头切分为帧条目列表。

    参数:
        data: 原始字节流（bytes / bytearray / memoryview）。

    返回:
        字典列表，每个字典固定包含以下字段（顺序固定）：
        frame_hex、transaction_id、function_code、incomplete、remaining_length。

    异常:
        ModbusStreamError: 某个完整 MBAP 头的协议 ID 非 0，或长度字段不在
            2..254 范围内。
        TypeError: data 不是字节类对象。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"字节流必须是 bytes/bytearray/memoryview，实际为 {type(data).__name__}")

    stream = bytes(data)
    frames: List[Dict[str, Any]] = []
    offset = 0
    total = len(stream)

    while offset < total:
        # 尚未消费的字节就是当前帧（或半包）的全部候选；不复制数据，只做切片。
        tail = stream[offset:]
        remaining = len(tail)

        # 情况 1：连 7 字节 MBAP 头都没收齐，必然是一个半包。
        # 只按已到字节尽量解析事务 ID（偏移 0..1），功能码位置还不可知。
        if remaining < MBAP_HEADER_SIZE:
            transaction_id = (
                int.from_bytes(tail[0:2], "big") if remaining >= 2 else None
            )
            frames.append(_incomplete_entry(tail, transaction_id, None))
            break

        # 情况 2：MBAP 头已收齐，按大端（网络字节序）读出三个 16 位字段。
        transaction_id = int.from_bytes(tail[0:2], "big")
        protocol_id = int.from_bytes(tail[2:4], "big")
        length_field = int.from_bytes(tail[4:6], "big")

        # 协议 ID 非 0 说明这不是 Modbus TCP，不能靠猜测继续切分。
        if protocol_id != MODBUS_PROTOCOL_ID:
            raise ModbusStreamError(
                f"偏移 {offset} 处的 MBAP 协议 ID 为 0x{protocol_id:04X}，"
                f"不是 Modbus TCP 规定的 0x{MODBUS_PROTOCOL_ID:04X}"
            )

        # 长度字段包含单元 ID 与 PDU：小于 2 缺少功能码，大于 254 超过最大 ADU。
        if not (MIN_LENGTH_FIELD <= length_field <= MAX_LENGTH_FIELD):
            raise ModbusStreamError(
                f"偏移 {offset} 处的 MBAP 长度字段为 {length_field}，"
                f"合法范围是 {MIN_LENGTH_FIELD}..{MAX_LENGTH_FIELD}"
            )

        # 关键公式：长度字段只统计“单元 ID + PDU”，前面 6 字节不计入。
        frame_size = MBAP_PREFIX_SIZE + length_field

        # 情况 3：剩余字节不够一整帧 —— 半包。
        if remaining < frame_size:
            # 单元 ID 在偏移 6，功能码紧随其后在偏移 7；收到第 8 字节才能读到功能码。
            function_code = tail[7] if remaining >= 8 else None
            frames.append(_incomplete_entry(tail, transaction_id, function_code))
            break
        # 此时 frame_size >= 8，所以完整帧里一定存在功能码字节。

        # 情况 4：剩余字节足够，切出完整帧并按整帧长度前进。
        frame = tail[:frame_size]
        frames.append(
            {
                "frame_hex": frame.hex(),
                "transaction_id": transaction_id,
                "function_code": frame[7],
                "incomplete": False,
                "remaining_length": 0,
            }
        )
        offset += frame_size

    # 空字节流不会进入循环，自然返回 []。
    return frames


def format_frames(frames: Sequence[Dict[str, Any]], compact: bool = False) -> str:
    """把拆帧结果序列化为 JSON 数组文本。"""
    if compact:
        return json.dumps(
            frames, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    return json.dumps(frames, ensure_ascii=False, indent=2, allow_nan=False)


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------


class _CLIArgumentParser(argparse.ArgumentParser):
    """让参数错误也走统一的 JSON 错误输出，而不是 argparse 默认的纯文本。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise ModbusStreamError(f"命令行参数错误：{message}")


def build_parser() -> argparse.ArgumentParser:
    parser = _CLIArgumentParser(
        prog="modbus_stream_splitter.py",
        description="按 Modbus TCP MBAP 头把十六进制字节流拆分为帧，并输出 JSON 数组。",
        epilog=(
            "示例：\n"
            "  python modbus_stream_splitter.py 000100000006010300000001\n"
            "  python modbus_stream_splitter.py \"00 01 00 00 00 06 01 03 00 00 00 01\"\n"
            "  type stream.hex | python modbus_stream_splitter.py -\n"
            "  python modbus_stream_splitter.py --compact 000100000006010300000001\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "hex_stream",
        nargs="*",
        metavar="HEX",
        help=(
            "十六进制字节流。可写成一个连续字符串，也可用空格分成多段；"
            "省略或只写 - 时从标准输入读取"
        ),
    )
    parser.add_argument(
        "-c",
        "--compact",
        action="store_true",
        help="输出单行紧凑 JSON（默认 2 空格缩进美化）",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _emit_error(message: str) -> int:
    """把错误以单行 JSON 写到 stderr，返回退出码 2。"""
    error = {"error": message}
    sys.stderr.write(json.dumps(error, ensure_ascii=False, allow_nan=False) + "\n")
    return 2


def _read_hex_argument(args: argparse.Namespace) -> str:
    """从位置参数或标准输入取得十六进制文本。"""
    tokens: List[str] = args.hex_stream
    if not tokens:
        # 交互式终端下不等待输入：没给参数也没重定向 stdin 时直接报用法错误。
        if sys.stdin.isatty():
            raise ModbusStreamError(
                "未提供十六进制字节流：请把字节流作为参数传入，"
                "或通过管道/重定向从标准输入读取（用 --help 查看示例）"
            )
        return sys.stdin.read()

    if tokens == ["-"]:
        return sys.stdin.read()

    if "-" in tokens:
        raise ModbusStreamError("'-' 只能单独使用，表示从标准输入读取字节流")

    # 允许不写引号、用空格分隔的写法：00 01 00 00 ... 会被 argparse 拆成多个 token。
    return " ".join(tokens)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行主函数：成功返回 0，输入或参数错误返回 2。"""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        hex_text = _read_hex_argument(args)
        data = parse_hex_stream(hex_text)
        frames = split_modbus_stream(data)
        output = format_frames(frames, compact=args.compact)
    except ModbusStreamError as exc:
        return _emit_error(str(exc))
    except UnicodeError as exc:
        return _emit_error(f"读取十六进制输入时发生文本解码错误：{exc}")

    sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
