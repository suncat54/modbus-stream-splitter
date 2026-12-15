# Modbus TCP 字节流拆帧器（day4）

一个零第三方依赖的纯 Python CLI 工具：把一整段十六进制字节流按 Modbus TCP 的 MBAP 报文头
逐帧切分，输出固定结构的 JSON 数组。剩余字节不足一整帧时，作为半包条目保留，并标注
`incomplete: true` 与剩余长度。

```text
$ python modbus_stream_splitter.py 000100000006010300000001
[
  {
    "frame_hex": "000100000006010300000001",
    "transaction_id": 1,
    "function_code": 3,
    "incomplete": false,
    "remaining_length": 0
  }
]
```

- 仅使用标准库：`argparse`、`json`、`re`、`sys`、`typing`、`unittest`
- 按 `6 + 长度字段` 计算整帧长度，支持任意多帧粘连
- 半包不丢弃、不猜测：无法确认的字段输出 `null`，已收到的原始字节完整保留在 `frame_hex`
- 输入支持连续写法与空格/换行/逗号/分号/冒号/下划线/短横线分隔，支持 `0x` 前缀
- 48 个单元测试，覆盖单帧、两帧粘连、半包三大场景及边界/错误路径

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `modbus_stream_splitter.py` | 主程序：十六进制解析、MBAP 拆帧、JSON 序列化、命令行入口 |
| `test_modbus_stream_splitter.py` | 标准库 `unittest` 测试集（含 CLI 子进程测试） |
| `README.md` | 原理、输出契约与使用说明 |

## MBAP 头与整帧长度

Modbus TCP 的一帧（ADU）= 7 字节 MBAP 头 + PDU：

```text
字节偏移  长度  字段
0         2     事务 ID（Transaction ID，大端）
2         2     协议 ID（Protocol ID，Modbus TCP 固定为 0x0000）
4         2     长度字段 N（大端）
6         1     单元 ID（Unit ID）
7         ...   功能码（1 字节）+ 数据

+----------+----------+--------+--------+--------+----------+
| 事务 ID  | 协议 ID  | 长度 N | 单元ID | 功能码 | 数据 ... |
+----------+----------+--------+--------+--------+----------+
|<--------- 前 6 字节 ----------->|<---- 长度字段 N 统计 --->|
|<------------------ 整帧 = 6 + N 字节 ------------------->|
```

两个容易出错的点：

1. **长度字段不包含前 6 字节**。`N` 统计的是“单元 ID + 功能码 + 数据”，所以整帧长度是
   `6 + N`，不是 `7 + N`。
2. **长度字段有合法范围**。最短 `N = 2`（单元 ID + 功能码，整帧 8 字节）；最长
   `N = 254`（1 字节单元 ID + 最多 253 字节 PDU，整帧 260 字节）。

协议 ID 必须是 `0x0000`；长度字段必须是 `2..254`。这两项不合法说明数据不是合法的
Modbus TCP 报文，程序报错，不会把它当成半包继续处理。

## 拆帧规则

从偏移 0 开始循环处理尚未消费的字节 `tail`：

| 情况 | 条件 | 处理 |
| --- | --- | --- |
| 1 | `len(tail) < 7` | 连 MBAP 头都不完整，生成一个半包条目并结束 |
| 2 | 头部完整但协议 ID ≠ 0 或 `N` 不在 `2..254` | 抛出 `ModbusStreamError`，命令行退出码 2 |
| 3 | 头部合法且 `len(tail) < 6 + N` | 剩余字节都是一帧的前缀，生成半包条目并结束 |
| 4 | 头部合法且 `len(tail) >= 6 + N` | 切出前 `6 + N` 字节为完整帧，偏移前进 `6 + N`，继续循环 |

TCP 是字节流，不保留消息边界：一次 `recv()` 可能只收到半帧，也可能一次收到多帧。
遇到情况 3 时不能跳过当前半包去后面搜索“像帧头”的字节，因为后面的字节仍属于当前帧
（功能码、寄存器数据里也可能出现任意字节）。必须等后续字节到达后，从同一位置重新拼接。

## JSON 输出契约

输出始终是一个 JSON 数组（空字节流为 `[]`）。每个元素固定包含以下 5 个字段，顺序固定：

| 字段 | 类型 | 完整帧 | 半包 |
| --- | --- | --- | --- |
| `frame_hex` | 字符串 | 整帧原始字节，小写十六进制、无分隔符 | 目前已收到的字节 |
| `transaction_id` | 整数或 `null` | 事务 ID（大端，0..65535） | 已收到至少 2 字节则给出整数，否则 `null` |
| `function_code` | 整数或 `null` | 功能码（0..255，异常响应最高位为 1） | 已收到第 8 字节（偏移 7）则给出整数，否则 `null` |
| `incomplete` | 布尔 | `false` | `true` |
| `remaining_length` | 整数 | `0` | 这段半包当前已有的字节数，即缓冲区剩余字节数 |

关于 `remaining_length`：

- 它表示**半包已经收到的字节数**（剩余在缓冲区里的长度），不是“还差多少字节”。
- 例：`000100000006010300` 有 9 字节，而头部长度字段 `N = 6` 表示整帧应为 `6 + 6 = 12`
  字节，因此输出 `remaining_length: 9`，另外 3 字节尚未到达。
- 完整帧与半包字段集合完全一致，消费方不需要用 `.get()` 猜字段是否存在。

`frame_hex` 永远输出小写：输入 `...FF03...` 时输出 `...ff03...`。

## 命令行用法

在 `day4` 目录下运行（Python 3.8+，已在 Python 3.13.14 验证）：

```text
python modbus_stream_splitter.py [--compact] [HEX ...]
python modbus_stream_splitter.py [--compact] - < stream.hex
```

| 参数 | 说明 |
| --- | --- |
| `HEX ...` | 十六进制字节流。可写成一段连续字符串，也可不写引号、用空格分成多段；省略或只写 `-` 时从标准输入读取 |
| `-c`, `--compact` | 输出单行紧凑 JSON；默认 2 空格缩进美化 |
| `-V`, `--version` | 显示版本号并退出 |
| `-h`, `--help` | 显示帮助并退出 |

输入规范化规则：

- 忽略空白、`,`、`;`、`:`、`_`、`-` 等分隔符；每个片段可带 `0x` / `0X` 前缀。
- 十六进制数字总位数必须为偶数（每 2 位组成 1 字节）。
- 空输入、空 stdin 或只有分隔符的输入表示空字节流，输出 `[]`。
- 程序不会主动等待/重试半包：半包只在本次输入内标注，补齐字节需要由调用方下次带上完整流
  或自行缓冲后重新调用。

### 场景一：单帧

```text
$ python modbus_stream_splitter.py 000100000006010300000001
[
  {
    "frame_hex": "000100000006010300000001",
    "transaction_id": 1,
    "function_code": 3,
    "incomplete": false,
    "remaining_length": 0
  }
]
```

等价的带分隔符/前缀写法：

```text
python modbus_stream_splitter.py "0x00 0x01 0x00 0x00 0x00 0x06 0x01 0x03 0x00 0x00 0x00 0x01"
python modbus_stream_splitter.py 00:01:00:00:00:06:01:03:00:00:00:01
```

### 场景二：两帧粘连（粘包）

第二帧事务 ID = 2、长度字段 = 9（整帧 15 字节）、功能码 = 0x10（十六进制，十进制 16）。
两帧长度不同，验证切分依据长度字段而不是固定步长：

```text
$ python modbus_stream_splitter.py --compact 000100000006010300000001000200000009011000000001021234
[{"frame_hex":"000100000006010300000001","transaction_id":1,"function_code":3,"incomplete":false,"remaining_length":0},{"frame_hex":"000200000009011000000001021234","transaction_id":2,"function_code":16,"incomplete":false,"remaining_length":0}]
```

也可以不写引号，直接把每个字节用空格隔开传入：

```text
python modbus_stream_splitter.py 00 01 00 00 00 06 01 03 00 00 00 01 00 02 00 00 00 09 01 10 00 00 00 01 02 12 34
```

### 场景三：半包

第一帧共 12 字节，只收到前 9 字节（头部、单元 ID、功能码 0x03 和 1 字节数据）：

```text
$ python modbus_stream_splitter.py 000100000006010300
[
  {
    "frame_hex": "000100000006010300",
    "transaction_id": 1,
    "function_code": 3,
    "incomplete": true,
    "remaining_length": 9
  }
]
```

只收到 7 字节（完整 MBAP 头，但还没有功能码字节）时，`function_code` 为 `null`；
只收到 1 字节时连事务 ID 都不完整，`transaction_id` 也是 `null`：

```text
$ python modbus_stream_splitter.py --compact 00010000000601
[{"frame_hex":"00010000000601","transaction_id":1,"function_code":null,"incomplete":true,"remaining_length":7}]

$ python modbus_stream_splitter.py --compact 00
[{"frame_hex":"00","transaction_id":null,"function_code":null,"incomplete":true,"remaining_length":1}]
```

“两帧完整 + 一帧半包”的混合输入同样按顺序输出：完整帧 `incomplete: false`，最后一项
`incomplete: true`。从 stdin 读取的示例：

```text
printf '00010000000601030000000100020000000901100000000102123400030000000301' | python modbus_stream_splitter.py --compact -
[{"frame_hex":"000100000006010300000001","transaction_id":1,"function_code":3,"incomplete":false,"remaining_length":0},{"frame_hex":"000200000009011000000001021234","transaction_id":2,"function_code":16,"incomplete":false,"remaining_length":0},{"frame_hex":"00030000000301","transaction_id":3,"function_code":null,"incomplete":true,"remaining_length":7}]
```

在 Windows `cmd` 中把 `printf ... |` 换成 `type stream.hex | python modbus_stream_splitter.py --compact -`
或 `python modbus_stream_splitter.py --compact - < stream.hex`。

## 错误处理

错误统一输出到 **stderr**，格式为单行 JSON 对象 `{"error": "..."}`，stdout 为空，退出码 `2`，
不打印 traceback。成功时退出码为 `0`，JSON 数组输出到 stdout。

```text
$ python modbus_stream_splitter.py 000112340006010300000001
{"error": "偏移 0 处的 MBAP 协议 ID 为 0x1234，不是 Modbus TCP 规定的 0x0000"}
$ echo $?
2

$ python modbus_stream_splitter.py 000
{"error": "十六进制数字共 3 位（奇数），无法按 2 位 1 字节组成字节流"}
$ echo $?
2
```

会报错的情况：

| 情况 | 示例 |
| --- | --- |
| 十六进制数字位数为奇数 | `000` |
| 含非十六进制字符 | `00GG` |
| 孤立的 `0x` 前缀 | `0x 01` |
| 协议 ID 非 0 | `000112340006...` |
| 长度字段小于 2 或大于 254 | 头部写 `0000` / `0001` / `00FF` |
| 命令行参数非法（未知选项、`-` 与其他片段混用等） | `--no-such-option` |

注意：`-` 只能单独使用（表示读取 stdin），不能和十六进制片段混在一起。

## 运行测试

测试只依赖标准库，测试文件内的 CLI 用例会启动子进程校验真实的 stdout/stderr 与退出码：

```text
$ cd day4
$ python -m unittest -v test_modbus_stream_splitter.py
...
test_two_concatenated_frames (test_modbus_stream_splitter.StickyFrameTests...) ... ok
...
----------------------------------------------------------------------
Ran 48 tests in 2.8s

OK
```

测试分组：

| 测试类 | 覆盖内容 |
| --- | --- |
| `HexInputTests` | 连续/分隔/`0x` 输入、空输入、奇数位、非法字符、孤立前缀、类型检查 |
| `SingleFrameTests` | 单帧标准请求、异常响应、最小长度 2、最大长度 254（260 字节整帧）、空流、bytes-like 输入 |
| `StickyFrameTests` | 两帧粘连、三帧不同长度粘连、相同事务 ID 不合并、非默认单元 ID |
| `HalfPacketTests` | 头完整但 PDU 截断、半截 MBAP 头、仅 7 字节头、仅 1 字节、完整帧后跟半包、两帧后跟半截头、所有前缀切点、最大长度半包 |
| `ValidationTests` | 协议 ID 非 0、长度上下界、第二帧错误偏移定位、半包 + 非法协议仍报错 |
| `CliTests` | 位置参数/多段无引号参数/stdin/`-`、美化与紧凑输出、空 stdin、错误 JSON、退出码、未知参数、版本与帮助、交互终端无参数保护 |

三大核心场景对应的测试方法：

- 单帧：`SingleFrameTests.test_single_standard_frame_exact_schema`
- 两帧粘连：`StickyFrameTests.test_two_concatenated_frames`
- 半包：`HalfPacketTests.test_partial_body_after_complete_header`
