#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""modbus_stream_splitter.py 的标准库单元测试。

三种核心场景直接用常量字节流模拟：
* 单帧；
* 两帧粘连（TCP 粘包）；
* 半包（帧尾被截断）。

其余用例覆盖十六进制输入规范化、MBAP 边界值、错误定位、JSON 契约与
命令行行为。运行方式（在 day4 目录下）：

    python -m unittest -v test_modbus_stream_splitter.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import modbus_stream_splitter as mss

# 单帧：事务 ID=0x0001，协议 ID=0，长度=6，单元 ID=1，功能码=0x03（读保持寄存器）
# 整帧 = 6 + 6 = 12 字节。
F1_HEX = "000100000006010300000001"

# 第二帧（用于粘连）：事务 ID=0x0002，长度=9，单元 ID=1，功能码=0x10（写多个寄存器）
# 整帧 = 6 + 9 = 15 字节，故意与第一帧长度不同，用来验证按长度字段而不是固定步长前进。
F2_HEX = "000200000009011000000001021234"

# 第三帧（异常响应）：事务 ID=0x0003，长度=3，单元 ID=1，功能码=0x83（0x03 | 0x80）
# 整帧 = 6 + 3 = 9 字节，功能码十进制为 131。
F3_HEX = "000300000003018302"

SCRIPT_PATH = Path(__file__).resolve().with_name("modbus_stream_splitter.py")


def complete_entry(frame_hex: str, transaction_id: int, function_code: int) -> dict:
    """构造完整帧的期望 JSON 对象。"""
    return {
        "frame_hex": frame_hex,
        "transaction_id": transaction_id,
        "function_code": function_code,
        "incomplete": False,
        "remaining_length": 0,
    }


def incomplete_entry(
    frame_hex: str,
    transaction_id,
    function_code,
    remaining_length: int,
) -> dict:
    """构造半包条目的期望 JSON 对象。"""
    return {
        "frame_hex": frame_hex,
        "transaction_id": transaction_id,
        "function_code": function_code,
        "incomplete": True,
        "remaining_length": remaining_length,
    }


class HexInputTests(unittest.TestCase):
    """十六进制文本规范化与校验。"""

    def test_contiguous_lower_and_upper_case(self):
        expected = bytes.fromhex(F1_HEX)
        self.assertEqual(mss.parse_hex_stream(F1_HEX), expected)
        self.assertEqual(mss.parse_hex_stream(F1_HEX.upper()), expected)

    def test_whitespace_and_common_separators(self):
        text = "00 01\n00\t00,00;06:01_03-00 00 00 01"
        self.assertEqual(mss.parse_hex_stream(text), bytes.fromhex(F1_HEX))

    def test_0x_prefixed_fragments(self):
        text = "0x00 0X01 0x0000 0x0006 0x01 0x03 0x0000 0x0001"
        self.assertEqual(mss.parse_hex_stream(text), bytes.fromhex(F1_HEX))

    def test_empty_or_separator_only_is_empty_byte_stream(self):
        for text in ("", "   ", "\t\r\n", " , : ; _ - "):
            with self.subTest(text=text):
                self.assertEqual(mss.parse_hex_stream(text), b"")

    def test_odd_number_of_digits_rejected(self):
        for text in ("000", "0 0 0", "0x001"):
            with self.subTest(text=text):
                with self.assertRaises(mss.ModbusStreamError) as ctx:
                    mss.parse_hex_stream(text)
                self.assertIn("奇数", str(ctx.exception))

    def test_illegal_character_rejected(self):
        with self.assertRaises(mss.ModbusStreamError) as ctx:
            mss.parse_hex_stream("00 0G 00")
        message = str(ctx.exception)
        self.assertIn("非法字符", message)
        self.assertIn("'G'", message)

    def test_dangling_0x_prefix_rejected(self):
        for text in ("0x", "00 0X", "0x 01"):
            with self.subTest(text=text):
                with self.assertRaises(mss.ModbusStreamError) as ctx:
                    mss.parse_hex_stream(text)
                self.assertIn("缺少数字", str(ctx.exception))

    def test_non_string_input_rejected(self):
        with self.assertRaises(TypeError):
            mss.parse_hex_stream(b"0001")  # type: ignore[arg-type]


class SingleFrameTests(unittest.TestCase):
    """场景一：输入恰好一帧。"""

    def test_single_standard_frame_exact_schema(self):
        frames = mss.split_modbus_stream(bytes.fromhex(F1_HEX))
        self.assertEqual(frames, [complete_entry(F1_HEX, 1, 3)])

        # 字段顺序固定，便于人读和逐行比对。
        self.assertEqual(
            list(frames[0].keys()),
            ["frame_hex", "transaction_id", "function_code", "incomplete", "remaining_length"],
        )
        # 输出必须能无损往返标准 JSON。
        self.assertEqual(json.loads(mss.format_frames(frames)), frames)

    def test_single_exception_response_frame(self):
        frames = mss.split_modbus_stream(bytes.fromhex(F3_HEX))
        self.assertEqual(frames, [complete_entry(F3_HEX, 3, 0x83)])
        self.assertEqual(frames[0]["function_code"], 131)
        self.assertEqual(len(frames[0]["frame_hex"]), 9 * 2)

    def test_minimum_length_field_is_two_bytes(self):
        # 长度字段=2：单元 ID(01) + 功能码(07)，整帧 8 字节，是合法的最短帧。
        frame_hex = "0005000000020107"
        self.assertEqual(mss.MIN_LENGTH_FIELD, 2)
        self.assertEqual(len(bytes.fromhex(frame_hex)), 8)
        frames = mss.split_modbus_stream(bytes.fromhex(frame_hex))
        self.assertEqual(frames, [complete_entry(frame_hex, 5, 0x07)])

    def test_maximum_length_field_builds_260_byte_frame(self):
        # 长度字段=254：单元 ID(1) + 功能码(1) + 数据(252)，整帧 = 6 + 254 = 260 字节。
        self.assertEqual(mss.MAX_LENGTH_FIELD, 254)
        frame = (
            bytes.fromhex("12340000")
            + mss.MAX_LENGTH_FIELD.to_bytes(2, "big")
            + bytes([0x11, 0x10])
            + bytes(range(252))
        )
        self.assertEqual(len(frame), 260)

        frames = mss.split_modbus_stream(frame)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["frame_hex"], frame.hex())
        self.assertEqual(frames[0]["transaction_id"], 0x1234)
        self.assertEqual(frames[0]["function_code"], 0x10)
        self.assertFalse(frames[0]["incomplete"])
        self.assertEqual(frames[0]["remaining_length"], 0)

    def test_empty_stream_returns_empty_json_array(self):
        frames = mss.split_modbus_stream(b"")
        self.assertEqual(frames, [])
        self.assertEqual(mss.format_frames(frames), "[]")
        self.assertEqual(mss.format_frames(frames, compact=True), "[]")

    def test_bytearray_and_memoryview_inputs_supported(self):
        expected = mss.split_modbus_stream(bytes.fromhex(F1_HEX))
        self.assertEqual(mss.split_modbus_stream(bytearray.fromhex(F1_HEX)), expected)
        self.assertEqual(mss.split_modbus_stream(memoryview(bytes.fromhex(F1_HEX))), expected)

    def test_non_byte_input_rejected(self):
        with self.assertRaises(TypeError):
            mss.split_modbus_stream("0001")  # type: ignore[arg-type]


class StickyFrameTests(unittest.TestCase):
    """场景二：两帧（或多帧）粘在一起到达。"""

    def test_two_concatenated_frames(self):
        stream = bytes.fromhex(F1_HEX + F2_HEX)
        self.assertEqual(len(stream), 12 + 15)

        frames = mss.split_modbus_stream(stream)
        self.assertEqual(
            frames,
            [
                complete_entry(F1_HEX, 1, 0x03),
                complete_entry(F2_HEX, 2, 0x10),
            ],
        )

    def test_three_concatenated_frames_with_different_lengths(self):
        stream = bytes.fromhex(F1_HEX + F2_HEX + F3_HEX)
        frames = mss.split_modbus_stream(stream)

        self.assertEqual(len(frames), 3)
        self.assertEqual([f["transaction_id"] for f in frames], [1, 2, 3])
        self.assertEqual([f["function_code"] for f in frames], [3, 16, 131])
        self.assertEqual([len(f["frame_hex"]) // 2 for f in frames], [12, 15, 9])
        self.assertTrue(all(f["incomplete"] is False for f in frames))
        self.assertTrue(all(f["remaining_length"] == 0 for f in frames))
        # 三帧首尾相接，拼回去必须等于原始字节流。
        self.assertEqual("".join(f["frame_hex"] for f in frames), F1_HEX + F2_HEX + F3_HEX)

    def test_identical_transaction_ids_are_still_two_frames(self):
        # 事务 ID 相同也不能合并；帧边界只由长度字段决定。
        stream = bytes.fromhex(F1_HEX + F1_HEX)
        frames = mss.split_modbus_stream(stream)
        self.assertEqual(frames, [complete_entry(F1_HEX, 1, 3), complete_entry(F1_HEX, 1, 3)])

    def test_non_default_unit_id_is_allowed(self):
        # 单元 ID=0xFF 只是从站地址，不参与长度计算，也不要求等于 1。
        frame_hex = "000900000006FF0304D20001"
        frames = mss.split_modbus_stream(bytes.fromhex(frame_hex))
        # 输入的十六进制大写字母会被规范化为小写输出。
        self.assertEqual(frames, [complete_entry(frame_hex.lower(), 9, 0x03)])


class HalfPacketTests(unittest.TestCase):
    """场景三：半包（剩余字节不足一整帧）。"""

    def test_partial_body_after_complete_header(self):
        # F1 共 12 字节，只收到前 9 字节：MBAP 头、单元 ID、功能码都在，缺后 3 字节。
        partial = bytes.fromhex(F1_HEX)[:9]
        frames = mss.split_modbus_stream(partial)

        self.assertEqual(
            frames,
            [incomplete_entry(F1_HEX[:18], 1, 3, remaining_length=9)],
        )
        self.assertTrue(frames[0]["incomplete"])
        self.assertEqual(frames[0]["remaining_length"], len(partial))

    def test_partial_mbap_header_keeps_transaction_id_only(self):
        partial = bytes.fromhex(F1_HEX)[:4]  # 00 01 00 00
        frames = mss.split_modbus_stream(partial)
        self.assertEqual(
            frames,
            [incomplete_entry("00010000", 1, None, remaining_length=4)],
        )

    def test_header_only_seven_bytes_has_no_function_code_yet(self):
        partial = bytes.fromhex(F1_HEX)[:7]  # 00 01 00 00 00 06 01
        frames = mss.split_modbus_stream(partial)
        self.assertEqual(
            frames,
            [incomplete_entry("00010000000601", 1, None, remaining_length=7)],
        )

    def test_single_byte_tail_has_null_transaction_id(self):
        frames = mss.split_modbus_stream(b"\xab")
        self.assertEqual(
            frames,
            [incomplete_entry("ab", None, None, remaining_length=1)],
        )

    def test_complete_frame_followed_by_half_packet(self):
        # 第一帧完整；第二帧 F2 共 15 字节，只收到前 9 字节（含功能码 0x10）。
        stream = bytes.fromhex(F1_HEX + F2_HEX)[: 12 + 9]
        frames = mss.split_modbus_stream(stream)

        self.assertEqual(
            frames,
            [
                complete_entry(F1_HEX, 1, 0x03),
                incomplete_entry(F2_HEX[:18], 2, 0x10, remaining_length=9),
            ],
        )
        # 完整帧长度 + 半包剩余长度 = 输入总字节数，没有字节丢失或被重复计算。
        consumed = sum(
            len(f["frame_hex"]) // 2 if not f["incomplete"] else f["remaining_length"]
            for f in frames
        )
        self.assertEqual(consumed, len(stream))

    def test_two_complete_frames_followed_by_partial_header(self):
        stream = bytes.fromhex(F1_HEX + F2_HEX + F3_HEX)[: 12 + 15 + 3]
        frames = mss.split_modbus_stream(stream)

        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[0], complete_entry(F1_HEX, 1, 3))
        self.assertEqual(frames[1], complete_entry(F2_HEX, 2, 0x10))
        self.assertEqual(
            frames[2],
            incomplete_entry("000300", 3, None, remaining_length=3),
        )

    def test_every_proper_prefix_of_a_frame_is_incomplete(self):
        full = bytes.fromhex(F1_HEX)
        for cut in range(1, len(full)):
            with self.subTest(cut=cut):
                prefix = full[:cut]
                frames = mss.split_modbus_stream(prefix)
                self.assertEqual(
                    frames,
                    [
                        incomplete_entry(
                            prefix.hex(),
                            1 if cut >= 2 else None,
                            3 if cut >= 8 else None,
                            remaining_length=cut,
                        )
                    ],
                )

    def test_incomplete_max_length_frame_is_not_rejected(self):
        # 长度字段=254 合法，只是数据远未收齐（整帧 260 字节，这里只有 18 字节）。
        partial = (
            bytes.fromhex("12340000")
            + mss.MAX_LENGTH_FIELD.to_bytes(2, "big")
            + bytes([0x11, 0x10])
            + bytes(10)
        )
        frames = mss.split_modbus_stream(partial)
        self.assertEqual(
            frames,
            [incomplete_entry(partial.hex(), 0x1234, 0x10, remaining_length=18)],
        )


class ValidationTests(unittest.TestCase):
    """非半包的格式错误：应报错并尽量给出出错字节偏移。"""

    def test_nonzero_protocol_id_rejected(self):
        bad = bytes.fromhex("000112340006010300000001")
        with self.assertRaises(mss.ModbusStreamError) as ctx:
            mss.split_modbus_stream(bad)
        message = str(ctx.exception)
        self.assertIn("偏移 0", message)
        self.assertIn("0x1234", message)
        self.assertIn("0x0000", message)

    def test_error_reports_offset_of_second_frame(self):
        first = bytes.fromhex(F1_HEX)
        second = bytes.fromhex("0002ABCD0006010300000001")
        with self.assertRaises(mss.ModbusStreamError) as ctx:
            mss.split_modbus_stream(first + second)
        message = str(ctx.exception)
        self.assertIn(f"偏移 {len(first)}", message)
        self.assertIn("0xABCD", message)

    def test_length_field_below_minimum_rejected(self):
        for length_field in (0, 1):
            with self.subTest(length_field=length_field):
                bad = bytes.fromhex("00010000") + length_field.to_bytes(2, "big") + bytes.fromhex("0103")
                with self.assertRaises(mss.ModbusStreamError) as ctx:
                    mss.split_modbus_stream(bad)
                message = str(ctx.exception)
                self.assertIn(f"长度字段为 {length_field}", message)
                self.assertIn("2..254", message)

    def test_length_field_above_maximum_rejected(self):
        bad = bytes.fromhex("0001000000FF0103")  # 长度字段 255 > 254，即使后面字节也不够
        with self.assertRaises(mss.ModbusStreamError) as ctx:
            mss.split_modbus_stream(bad)
        message = str(ctx.exception)
        self.assertIn("长度字段为 255", message)
        self.assertIn("254", message)

    def test_truncated_frame_with_bad_protocol_is_error_not_half_packet(self):
        # 只要 MBAP 头完整就立即校验协议 ID；协议非法不能当成半包放过。
        bad = bytes.fromhex("0001000100060103")
        with self.assertRaises(mss.ModbusStreamError) as ctx:
            mss.split_modbus_stream(bad)
        self.assertIn("0x0001", str(ctx.exception))


class CliTests(unittest.TestCase):
    """命令行入口：位置参数、stdin、紧凑 JSON、错误输出与退出码。"""

    @staticmethod
    def run_cli(*args: str, stdin_text=None):
        env = os.environ.copy()
        # 固定子进程文本编码，避免 Windows 控制台代码页影响 JSON 中的中文错误信息。
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT_PATH), *args],
            input=stdin_text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            check=False,
        )

    def test_cli_single_frame_pretty_json(self):
        result = self.run_cli(F1_HEX)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), [complete_entry(F1_HEX, 1, 3)])
        self.assertTrue(result.stdout.startswith("[\n  {"))
        self.assertTrue(result.stdout.endswith("]\n"))

    def test_cli_two_space_separated_frames_without_quotes(self):
        # 不写引号时 argparse 会收到多个十六进制片段，程序用空格把它们重新拼接。
        joined = F1_HEX + F2_HEX
        tokens = [joined[i : i + 2] for i in range(0, len(joined), 2)]
        self.assertGreater(len(tokens), 2)
        result = self.run_cli(*tokens)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            [complete_entry(F1_HEX, 1, 3), complete_entry(F2_HEX, 2, 0x10)],
        )

    def test_cli_half_packet(self):
        partial_hex = F1_HEX[:18]
        result = self.run_cli(partial_hex)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            [incomplete_entry(partial_hex, 1, 3, remaining_length=9)],
        )

    def test_cli_two_frames_plus_half_packet_from_stdin(self):
        # 前两帧完整；第三帧 F3 共 9 字节，只收到前 8 字节（已含功能码 0x83）。
        stream = bytes.fromhex(F1_HEX + F2_HEX + F3_HEX)[: 12 + 15 + 8]
        result = self.run_cli(stdin_text=stream.hex() + "\n")
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        frames = json.loads(result.stdout)
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[0], complete_entry(F1_HEX, 1, 3))
        self.assertEqual(frames[1], complete_entry(F2_HEX, 2, 0x10))
        self.assertEqual(frames[2]["incomplete"], True)
        self.assertEqual(frames[2]["transaction_id"], 3)
        self.assertEqual(frames[2]["function_code"], 0x83)
        self.assertEqual(frames[2]["remaining_length"], 8)
        self.assertEqual(frames[2]["frame_hex"], F3_HEX[:16])

    def test_cli_dash_reads_stdin(self):
        result = self.run_cli("-", stdin_text="0x" + " 0x".join(F1_HEX[i : i + 2] for i in range(0, len(F1_HEX), 2)) + "\n")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(json.loads(result.stdout), [complete_entry(F1_HEX, 1, 3)])

    def test_cli_compact_output_is_single_line(self):
        result = self.run_cli("--compact", F1_HEX)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        expected = mss.format_frames([complete_entry(F1_HEX, 1, 3)], compact=True) + "\n"
        self.assertEqual(result.stdout, expected)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn('"incomplete":false', result.stdout)

    def test_cli_empty_stdin_returns_empty_array(self):
        result = self.run_cli(stdin_text="")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(result.stdout, "[]\n")
        self.assertEqual(result.stderr, "")

    def test_cli_separators_and_0x_prefix(self):
        text = "00:01 00,00 00;06 01_03 0x00 0x00 0x00 0x01"
        result = self.run_cli(text)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual(json.loads(result.stdout), [complete_entry(F1_HEX, 1, 3)])

    def test_cli_invalid_hex_returns_json_error_and_exit_2(self):
        result = self.run_cli("000")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1)
        payload = json.loads(result.stderr)
        self.assertEqual(list(payload.keys()), ["error"])
        self.assertIn("奇数", payload["error"])
        self.assertNotIn("Traceback", result.stderr)

    def test_cli_illegal_hex_character_returns_json_error(self):
        result = self.run_cli("00GG")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        payload = json.loads(result.stderr)
        self.assertIn("非法字符", payload["error"])

    def test_cli_bad_protocol_returns_json_error(self):
        result = self.run_cli("000112340006010300000001")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        payload = json.loads(result.stderr)
        self.assertIn("0x1234", payload["error"])
        self.assertIn("偏移 0", payload["error"])

    def test_cli_unknown_option_returns_json_error(self):
        result = self.run_cli("--no-such-option")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        payload = json.loads(result.stderr)
        self.assertIn("命令行参数错误", payload["error"])
        self.assertNotIn("Traceback", result.stderr)

    def test_cli_dash_cannot_be_mixed_with_other_tokens(self):
        result = self.run_cli("-", F1_HEX)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("只能单独使用", json.loads(result.stderr)["error"])

    def test_cli_version(self):
        result = self.run_cli("--version")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertIn("modbus_stream_splitter.py", result.stdout)
        self.assertIn(mss.__version__, result.stdout)

    def test_cli_help(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertIn("usage:", result.stdout)
        self.assertIn("--compact", result.stdout)
        self.assertIn("MBAP", result.stdout)

    def test_main_without_args_in_interactive_terminal_reports_usage_error(self):
        class _InteractiveStdin(StringIO):
            def isatty(self) -> bool:
                return True

        out, err = StringIO(), StringIO()
        with mock.patch.object(sys, "stdin", _InteractiveStdin("")), redirect_stdout(out), redirect_stderr(err):
            code = mss.main([])

        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        payload = json.loads(err.getvalue())
        self.assertIn("未提供十六进制字节流", payload["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
