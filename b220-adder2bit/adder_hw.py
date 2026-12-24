# -*- coding: utf-8 -*-
"""adder_hw.py —— adder2bits 工程 PYNQ **硬件驱动层**（无 UI 依赖）

硬件来源：本地 Vivado 工程 ``adder2bits``（BD 名沿用 ``btnLeds``）
板卡：bkb220（xc7z020clg400-1）

资源
----
========================  ============  ==================================  =========================
外设                      基地址        参数                                  板级接口
========================  ============  ==================================  =========================
``adder_input``           0x41200000    4 位全输入 + 中断                   A[1:0]+B[1:0] 拼接
``axi_gpio_sum``          0x41210000    3 位全输入（读回加法器输出）         c_addsub_0/S
========================  ============  ==================================  =========================

数据通路（来自 BD 实测连线）
--------------------------
::

    A[1:0] ─┐
             ├─> xlconcat_0.dout[3:0] ─> adder_input/gpio_io_i ─(PS 读)─> A[1:0], B[1:0]
    B[1:0] ─┘                │
                              └─> adder_input/ip2intc_irpt ─> PS IRQ_F2P[0] ─> /dev/uio0

    A[1:0],B[1:0] ─> c_addsub_0(A,B) ─> S[2:0] ─> axi_gpio_sum/gpio_io_i ─(PS 读)─> sum[2:0]
                   └─> 顶层 sum[2:0] 输出端口 ─> 板上 LED (W13/V12/W19)

极性（板卡实测结论，勿凭文档反例臆断）
------------------------------------
* 按键：高有效 —— 空闲 ``GPIO_DATA=0x0``，按下对应位为 1
* LED ：高电平点亮 —— 写 ``0xF`` 时 4 个物理 LED 全亮（与 btnLeds 案例同引脚）

本层刻意**不导入** ipywidgets / plotly，可脱离 Jupyter 单独运行与单元测试。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import threading
import time
from collections import deque

os.environ.setdefault("XILINX_XRT", "/usr")

from pynq import MMIO, Overlay

try:
    from pynq.uio import UioController
except ImportError:  # pragma: no cover
    UioController = None


# ── AXI GPIO 寄存器与中断参数 ────────────────────────────────────
GPIO_DATA = 0x00
GPIO_TRI = 0x04
GIER = 0x11C        # Global Interrupt Enable：bit31
IP_ISR = 0x120      # Interrupt Status：bit0，写 1 清除
IP_IER = 0x128      # Interrupt Enable：bit0
GIER_EN = 1 << 31
CH1_IRQ = 1 << 0
UIO_DEV = "/dev/uio0"

# ── 位宽与极性 ────────────────────────────────────────────────────
A_WIDTH = 2
B_WIDTH = 2
SUM_WIDTH = 3          # 2+2 位相加最大 3+3=6，需要 3 位
BTN_MASK = 0xF         # adder_input 拼接后 4 位：A[1:0] + B[1:0]
A_MASK = (1 << A_WIDTH) - 1
B_MASK = (1 << B_WIDTH) - 1
SUM_MASK = (1 << SUM_WIDTH) - 1
ACTIVE_LOW = False     # 按键：高有效（板卡实测空闲 0x0 -> 按下=1）

# LED 极性（板卡实测：写 0xF 全亮 -> 高电平点亮）
LED_ACTIVE_HIGH = True

DEFAULT_BIT = "/home/xilinx/jupyter_notebooks/adder2bit/adder2bits_wrapper.bit"


def split_inputs(raw):
    """把 adder_input 的 4 位拼接值拆成 (A, B)。

    BD 中 ``xlconcat_0`` 把 A 接 In0、B 接 In1，``dout[3:0]`` = {B[1:0], A[1:0]}，
    即 **A 在低 2 位、B 在高 2 位**。
    """
    v = int(raw) & BTN_MASK
    return v & A_MASK, (v >> A_WIDTH) & B_MASK


class ButtonState:
    """按键状态机：记录原始值、按压状态、按下沿与变化事件。"""

    def __init__(self, max_events=400):
        self._lock = threading.Lock()
        self.raw = 0
        self.value = 0
        self.pressed = [0, 0, 0, 0]
        self.just_pressed = []        # 本次更新中「刚刚按下」的按键下标
        self.irq_count = 0
        self.change_count = 0
        self.t0 = time.monotonic()
        self.events = deque(maxlen=max_events)      # [(t_ms, value)]
        self.last_change_ms = 0.0

    def update(self, raw, irq=False):
        cur = int(raw) & BTN_MASK
        with self._lock:
            self.raw = int(raw)
            if irq:
                self.irq_count += 1
            changed = (cur != self.value)
            self.just_pressed = []
            if changed:
                t_ms = (time.monotonic() - self.t0) * 1000.0
                self.value = cur
                new_pressed = [
                    (1 - ((cur >> i) & 1)) if ACTIVE_LOW else ((cur >> i) & 1)
                    for i in range(4)
                ]
                self.just_pressed = [i for i in range(4)
                                     if new_pressed[i] and not self.pressed[i]]
                self.pressed = new_pressed
                self.change_count += 1
                self.last_change_ms = t_ms
                self.events.append((t_ms, cur))
            return changed

    def snapshot(self):
        with self._lock:
            a, b = split_inputs(self.value)
            return dict(raw=self.raw, value=self.value, pressed=list(self.pressed),
                        just_pressed=list(self.just_pressed), a=a, b=b,
                        irq_count=self.irq_count, change_count=self.change_count,
                        events=list(self.events), last_change_ms=self.last_change_ms)


class AdderDriver:
    """adder2bits 驱动门面：Overlay + 中断 + 按键状态机 + sum 读回。

    对外只暴露「读状态 / 回调」两类接口，UI 层无需了解寄存器细节。
    """

    def __init__(self, bit_path=DEFAULT_BIT, hwh_path=None, uio_dev=UIO_DEV,
                 max_events=400):
        self.bit_path = bit_path
        self.hwh_path = hwh_path or (os.path.splitext(bit_path)[0] + ".hwh")
        self.uio_dev = uio_dev

        self.overlay = None
        self.input_mmio = None      # adder_input  @ 0x41200000
        self.sum_mmio = None        # axi_gpio_sum @ 0x41210000
        self.input_base = None
        self.sum_base = None

        self.buttons = ButtonState(max_events=max_events)
        self._inject = None
        self._irq_task = None
        self._irq_stop = None
        self._irq_event = None
        self._uio = None
        self._btn_callbacks = []
        self._sum_callbacks = []

    # ── 回调注册 ──────────────────────────────────────────────────
    def on_button_event(self, cb):
        """注册按键事件回调：cb(event_dict)。"""
        self._btn_callbacks.append(cb)
        return cb

    def on_sum_event(self, cb):
        """注册 sum 变化回调：cb(event_dict)。"""
        self._sum_callbacks.append(cb)
        return cb

    def _emit_button(self, payload):
        for cb in list(self._btn_callbacks):
            try:
                cb(payload)
            except Exception as exc:
                print("[驱动·按键回调异常]", exc)

    def _emit_sum(self, payload):
        for cb in list(self._sum_callbacks):
            try:
                cb(payload)
            except Exception as exc:
                print("[驱动·sum 回调异常]", exc)

    # ── Overlay / 硬件 ────────────────────────────────────────────
    def _clear_metadata_cache(self):
        """清除 PYNQ 的 PL 元数据缓存（命中旧位流缓存会导致解析/地址错乱）。"""
        d = "/home/xilinx/pynq/pl_server"
        for fn in ("_current_metadata.pkl", "global_pl_state.json"):
            p = os.path.join(d, fn)
            if os.path.exists(p):
                try:
                    shutil.copy2(p, p + ".bak_adder")
                    os.remove(p)
                    print("已清除 PL 元数据缓存:", p)
                except OSError as exc:
                    print("清除缓存失败（可能只读）:", exc)

    def _resolve_hwh(self):
        """定位与位流匹配的 HWH（PYNQ 按同名规则查找）。"""
        cands = [self.hwh_path, os.path.splitext(self.bit_path)[0] + ".hwh"]
        d = os.path.dirname(os.path.abspath(self.bit_path))
        if os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                if fn.lower().endswith(".hwh"):
                    cands.append(os.path.join(d, fn))
        for c in cands:
            if c and os.path.exists(c):
                return c
        return None

    def load(self, max_events=400):
        """加载 Overlay，建立 MMIO 通道。返回资源信息字典。"""
        if not os.path.exists(self.bit_path):
            raise FileNotFoundError("缺少位流文件: %s" % self.bit_path)

        self.hwh_path = self._resolve_hwh()
        if self.hwh_path is None:
            raise FileNotFoundError("未找到与位流匹配的 HWH 文件")
        same_name = os.path.splitext(self.bit_path)[0] + ".hwh"
        if os.path.abspath(self.hwh_path) != os.path.abspath(same_name):
            try:
                shutil.copyfile(self.hwh_path, same_name)
                print("已复制 HWH 为同名文件:", same_name)
            except OSError as exc:
                print("复制同名 HWH 失败:", exc)

        ol = Overlay(self.bit_path, download=False)
        try:
            _ = ol.ip_dict
        except Exception as exc:
            print("Overlay 元数据解析失败（%s），清缓存后重试" % exc)
            self._clear_metadata_cache()
            ol = Overlay(self.bit_path, download=False)

        ps_key = next((k for k in ol.parser.ip_dict
                       if k.endswith("processing_system7_0")), None)
        if ps_key is None:
            raise RuntimeError("未在 HWH 中找到 processing_system7 的 ip_dict 键")
        if ol.parser.ps_name != ps_key:
            print("修正 ps_name:", ol.parser.ps_name, "->", ps_key)
            ol.parser.ps_name = ps_key

        # 兼容 PYNQ 解析出的键名（adder_input / axi_gpio_sum，或旧名 axi_gpio_0/1）
        keys = list(ol.ip_dict.keys())
        in_key = next((k for k in keys if "adder_input" in k or k.endswith("axi_gpio_0")), None)
        sum_key = next((k for k in keys if "axi_gpio_sum" in k or k.endswith("axi_gpio_1")), None)
        if in_key is None or sum_key is None:
            raise RuntimeError(
                "HWH 中未找到 adder_input / axi_gpio_sum，当前 ip_dict=%s。"
                "可能是命中了旧位流的元数据缓存，请清缓存后重试。" % keys)

        ol.download()
        self.overlay = ol
        self.input_base = int(ol.ip_dict[in_key]["phys_addr"])
        self.sum_base = int(ol.ip_dict[sum_key]["phys_addr"])
        self.input_mmio = MMIO(self.input_base, 0x1000)
        self.sum_mmio = MMIO(self.sum_base, 0x1000)

        self.buttons.update(self.read_inputs(), irq=False)
        return self.info()

    def info(self):
        return dict(
            pl_loaded=bool(self.overlay is not None and self.overlay.is_loaded()),
            input_base=self.input_base, sum_base=self.sum_base,
            input_tri=("0x%08x" % self.input_mmio.read(GPIO_TRI)) if self.input_mmio else None,
            input_data=("0x%08x" % self.input_mmio.read(GPIO_DATA)) if self.input_mmio else None,
            sum_data=("0x%08x" % self.sum_mmio.read(GPIO_DATA)) if self.sum_mmio else None,
            uio_dev=self.uio_dev,
            btn_active_low=ACTIVE_LOW, led_active_high=LED_ACTIVE_HIGH,
        )

    # ── 输入 ──────────────────────────────────────────────────────
    def read_inputs(self):
        """读取 adder_input 的 4 位拼接值（自检注入时返回注入值）。"""
        if self._inject is not None:
            return self._inject
        return self.input_mmio.read(GPIO_DATA)

    def inject_inputs(self, a, b):
        """注入 A/B（仅供自检），按 xlconcat 顺序拼回 4 位。

        注入值同时更新按键状态机，这样 ``buttons.snapshot()`` 能立即反映注入值
        （否则 snapshot 仍是上一次 update 时的旧值）。
        """
        self._inject = ((int(b) & B_MASK) << A_WIDTH) | (int(a) & A_MASK)
        self.buttons.update(self._inject, irq=False)
        return self._inject

    def clear_inject(self):
        """切回硬件直读（并同步状态机到当前硬件值）。"""
        self._inject = None
        self.buttons.update(self.read_inputs(), irq=False)

    def read_sum(self):
        """读回加法器输出 sum[2:0]。"""
        return self.sum_mmio.read(GPIO_DATA) & SUM_MASK

    def read_a(self):
        return split_inputs(self.read_inputs())[0]

    def read_b(self):
        return split_inputs(self.read_inputs())[1]

    # ── 中断 ──────────────────────────────────────────────────────
    def clear_irq(self):
        """写 1 清 IP_ISR，撤低 ip2intc_irpt。"""
        self.input_mmio.write(IP_ISR, CH1_IRQ)

    def enable_irq(self):
        """清状态 → 使能通道中断 → 使能全局中断。"""
        self.clear_irq()
        self.input_mmio.write(IP_IER, CH1_IRQ)
        self.input_mmio.write(GIER, GIER_EN)

    def disable_irq(self):
        self.input_mmio.write(GIER, 0)
        self.input_mmio.write(IP_IER, 0)
        self.clear_irq()

    def irq_regs(self):
        return ("GIER=0x%08x  IP_ISR=0x%08x  IP_IER=0x%08x"
                % (self.input_mmio.read(GIER),
                   self.input_mmio.read(IP_ISR),
                   self.input_mmio.read(IP_IER)))

    def fabric_irq_line(self):
        for line in open("/proc/interrupts"):
            if line.strip().endswith("fabric"):
                return line.strip()
        return "(未找到 fabric 中断行)"

    def uio_event_count(self):
        try:
            return open("/sys/class/uio/uio0/event").read().strip()
        except OSError:
            return "(不可读)"

    def handle_interrupt(self, simulated=False):
        """处理一次 PL 中断：读输入 → 清 ISR → 更新状态 → 读回 sum 并通知。

        由 UIO 回调在 Jupyter 主线程调用。
        """
        raw = self.read_inputs()
        if not simulated:
            self.clear_irq()
        changed = self.buttons.update(raw, irq=True)
        s = self.buttons.snapshot()
        s["sum"] = self.read_sum()
        s["sum_expected"] = (s["a"] + s["b"]) & SUM_MASK

        if changed:
            self._emit_button(dict(s, tag="PL中断·模拟" if simulated else "PL中断"))
        else:
            self._emit_sum(dict(s, tag="sum刷新"))
        return s

    def start_irq_listener(self):
        """使能中断并启动 UIO 异步监听（零轮询）。"""
        if self._uio is None:
            if UioController is None:
                raise RuntimeError("pynq.uio.UioController 不可用")
            self._uio = UioController(self.uio_dev)
            self._irq_event = asyncio.Event()
            self._irq_stop = asyncio.Event()

        self.enable_irq()
        if self._irq_task is not None and not self._irq_task.done():
            return self._irq_task

        self._irq_stop.clear()

        async def _listener():
            while not self._irq_stop.is_set():
                self._irq_event.clear()
                self._uio.add_event(self._irq_event, 0)   # 使能 UIO 中断并注册事件
                await self._irq_event.wait()              # 无中断时完全挂起
                if self._irq_stop.is_set():
                    break
                self.handle_interrupt()

        self._irq_task = asyncio.ensure_future(_listener())
        return self._irq_task

    def stop_irq_listener(self):
        if self._irq_stop is not None:
            self._irq_stop.set()
        if self._irq_event is not None and self._uio is not None:
            self._uio.add_event(self._irq_event, 0)
        if self._irq_task is not None:
            self._irq_task.cancel()
            self._irq_task = None
        self.disable_irq()

    def irq_listener_alive(self):
        return self._irq_task is not None and not self._irq_task.done()

    # ── 状态 ──────────────────────────────────────────────────────
    def status(self):
        b = self.buttons.snapshot()
        s = self.read_sum()
        return dict(
            linux_irq=self.fabric_irq_line(),
            uio_event=self.uio_event_count(),
            irq_regs=self.irq_regs() if self.input_mmio else "",
            irq_count=b["irq_count"], change_count=b["change_count"],
            raw="0x%08x" % b["raw"], a=b["a"], b=b["b"],
            pressed=b["pressed"], sum=s,
            sum_expected=(b["a"] + b["b"]) & SUM_MASK,
        )
