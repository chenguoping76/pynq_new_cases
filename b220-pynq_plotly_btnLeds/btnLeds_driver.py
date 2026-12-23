# -*- coding: utf-8 -*-
"""btnLeds_driver.py —— btnLeds 工程 PYNQ **驱动层**（无 UI 依赖）

分层职责
--------
* **驱动层**（本文件）：Overlay 加载、MMIO 寄存器访问、PL 中断（UIO）异步监听、
  按键状态机、LED 输出引擎、50 ms 闪烁引擎。以**回调 + 版本号**对外暴露事件。
* **前面板层**（``btnLeds_panel.py``）：ipywidgets 交互控件、plotly 动态图形、
  显示刷新循环。只消费驱动层的数据，不直接碰硬件。
* **Notebook**（``btn_key_irq_plotly.ipynb``）：编排与自检，把两层接起来。

本层刻意**不导入** ipywidgets / plotly，可脱离 Jupyter 单独运行与单元测试。

板卡资源（来自 ``btnLeds_wrapper.xsa`` / ``btnLeds.bd``）
---------------------------------------------------
=========  ============  ==========================  ================================
外设       基地址        参数                        板级接口
=========  ============  ==========================  ================================
axi_gpio_0 0x41200000    4 位输入 + 中断             ``btns_4bits_tri_i[3:0]``
axi_gpio_1 0x41210000    4 位输出（无中断）          ``leds_4bits_tri_o[3:0]``
=========  ============  ==========================  ================================

极性（均为板卡实测结论，勿凭文档反例臆断）
----------------------------------------
* 按键：高有效 —— 空闲 ``GPIO_DATA=0x0``，按下对应位为 1。
* LED：高电平点亮 —— 写 ``0xF`` 时 4 个物理 LED 全亮，写 ``0x0`` 全灭。
  同板 ``logic_dut`` 工程 RTL ``leds = ~(sw_btns | 板载btns)`` 亦为 1=亮。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections import deque

os.environ.setdefault("XILINX_XRT", "/usr")

try:
    import asyncio
except ImportError:  # pragma: no cover
    asyncio = None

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
BTN_MASK = 0xF
ACTIVE_LOW = False       # 按键：高有效（板卡实测空闲 0x0 -> 按下=1）
LED_MASK = 0xF
LED_ACTIVE_HIGH = True   # LED：高电平点亮（板卡实测写 0xF 全亮）
LED_ALL_ON = LED_MASK    # 全亮：写 0x0F
LED_ALL_OFF = 0x0        # 全灭：写 0x00

# ── 闪烁参数 ──────────────────────────────────────────────────────
BLINK_PERIOD_MS = 50     # 相位时长：亮 50 ms、灭 50 ms
BLINK_TIMES = 10         # 完整闪烁次数，总时长 2×10×50 = 1000 ms

DEFAULT_BIT = "/home/xilinx/jupyter_notebooks/btnLeds/pynq_10ms/btnLeds_wrapper.bit"


# ══════════════════════════════════════════════════════════════════
# 按键状态机
# ══════════════════════════════════════════════════════════════════
class ButtonState:
    """按键输入状态机：记录原始值、按压状态、按下沿与变化事件。"""

    def __init__(self, max_events=400):
        self._lock = threading.Lock()
        self.raw = 0
        self.value = 0
        self.pressed = [0, 0, 0, 0]
        self.just_pressed = []        # 本次更新中「刚刚按下」的按键下标
        self.irq_count = 0
        self.change_count = 0
        self.t0 = time.monotonic()
        self.events = deque(maxlen=max_events)   # [(t_ms, value)]
        self.last_change_ms = 0.0

    def update(self, raw, irq=False):
        """写入新的按键原始值，返回是否发生变化。"""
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
            return dict(raw=self.raw, value=self.value, pressed=list(self.pressed),
                        just_pressed=list(self.just_pressed),
                        irq_count=self.irq_count, change_count=self.change_count,
                        events=list(self.events), last_change_ms=self.last_change_ms)


# ══════════════════════════════════════════════════════════════════
# LED 输出引擎（含 50 ms 闪烁）
# ══════════════════════════════════════════════════════════════════
class LedEngine:
    """axi_gpio_1 输出引擎：维护 4 路亮灭状态、写入硬件、驱动闪烁。

    ``bits[i]`` 即硬件位（1=亮，0=灭）。闪烁由独立线程精确定时，
    线程内**只写 MMIO**，绝不触碰任何 UI 对象（避免 comm 阻塞拖慢节奏）。
    """

    def __init__(self, mmio, max_events=400):
        self._lock = threading.RLock()
        self._mmio = mmio
        self.bits = [0, 0, 0, 0]
        self.t0 = time.monotonic()
        self.events = deque(maxlen=max_events)     # [(t_ms, GPIO_DATA[3:0])]
        self.write_count = 0
        self.version = 0          # 每次写入自增，前面板据此判断是否刷新
        self._last_written = None
        self._blink_threads = {}  # {idx: threading.Thread}
        self._blink_stop = {}     # {idx: threading.Event}

    # ── 读 / 写 ───────────────────────────────────────────────────
    def read(self):
        """回读 GPIO_DATA（低 4 位有效）。"""
        with self._lock:
            return self._mmio.read(GPIO_DATA) & LED_MASK

    def write_hw(self, record=True):
        """仅写硬件（线程安全，不触碰 UI）：供闪烁线程使用。"""
        with self._lock:
            val = self.value
            self._mmio.write(GPIO_DATA, val)
            self.write_count += 1
            self.version += 1
            if record and val != self._last_written:
                self.events.append(((time.monotonic() - self.t0) * 1000.0, val))
            self._last_written = val
            return val

    def set_bit(self, idx, bit, record=True):
        """设置单路状态并写硬件。"""
        with self._lock:
            self.bits[idx] = 1 if bit else 0
        return self.write_hw(record=record)

    def set_all(self, bit, record=True):
        """设置全部 4 路状态并写硬件。"""
        with self._lock:
            self.bits = [1 if bit else 0] * 4
        return self.write_hw(record=record)

    @property
    def value(self):
        """4 位硬件值（= GPIO_DATA[3:0]）。"""
        with self._lock:
            return sum((self.bits[i] << i) for i in range(4))

    def snapshot(self):
        with self._lock:
            hw = self.read()
            bits = [(hw >> i) & 1 for i in range(4)]
            return dict(bits=bits, on=bits, value=hw & LED_MASK, hw=hw,
                        events=list(self.events), write_count=self.write_count,
                        version=self.version, t0=self.t0)

    # ── 闪烁 ──────────────────────────────────────────────────────
    def start_blink(self, idx, times=BLINK_TIMES):
        """启动 idx 路闪烁：每 50 ms 亮/灭翻转，共 times 次完整闪烁。"""
        with self._lock:
            old = self._blink_stop.get(idx)
            if old is not None:
                old.set()
            stop_evt = threading.Event()
            self._blink_stop[idx] = stop_evt
            base = list(self.bits)          # 结束后恢复的目标状态
        th = threading.Thread(target=self._blink_worker,
                              args=(idx, base, times, stop_evt),
                              name="blink-led%d" % idx, daemon=True)
        with self._lock:
            self._blink_threads[idx] = th
        th.start()
        return th

    def _blink_worker(self, idx, base, times, stop_evt):
        """闪烁线程：亮→灭 记 1 次，共 times 次。"""
        period = BLINK_PERIOD_MS / 1000.0
        try:
            for _ in range(times):
                if stop_evt.is_set():
                    break
                with self._lock:
                    self.bits[idx] = 1
                self.write_hw(record=True)
                if stop_evt.wait(period):
                    break
                with self._lock:
                    self.bits[idx] = 0
                self.write_hw(record=True)
                if stop_evt.wait(period):
                    break
        finally:
            with self._lock:
                self.bits[idx] = base[idx]
            self.write_hw(record=True)

    def stop_blink(self, idx=None):
        """停止指定（或全部）LED 的闪烁。"""
        with self._lock:
            targets = list(range(4)) if idx is None else [idx]
            for i in targets:
                evt = self._blink_stop.get(i)
                if evt is not None:
                    evt.set()
        return targets

    def blinking(self):
        """当前正在闪烁的路号列表。"""
        with self._lock:
            return [i for i, th in self._blink_threads.items() if th.is_alive()]


# ══════════════════════════════════════════════════════════════════
# 驱动门面
# ══════════════════════════════════════════════════════════════════
class BtnLedsDriver:
    """btnLeds 驱动门面：Overlay + 中断 + 按键状态机 + LED 引擎。

    对外只暴露「读状态 / 下命令 / 回调」三类接口，UI 层无需了解寄存器细节。
    """

    def __init__(self, bit_path=DEFAULT_BIT, hwh_path=None, uio_dev=UIO_DEV,
                 max_events=400):
        self.bit_path = bit_path
        self.hwh_path = hwh_path or (os.path.splitext(bit_path)[0] + ".hwh")
        self.uio_dev = uio_dev

        self.overlay = None
        self.gpio_mmio = None
        self.led_mmio = None
        self.gpio_base = None
        self.led_base = None

        self.buttons = ButtonState(max_events=max_events)
        self.led = None                      # LedEngine（load() 后创建）

        self._inject = None                  # 自检用按键注入值
        self._irq_task = None
        self._irq_stop = None
        self._irq_event = None
        self._uio = None

        self._btn_callbacks = []
        self._led_callbacks = []

    # ── 回调注册 ──────────────────────────────────────────────────
    def on_button_event(self, cb):
        """注册按键事件回调：cb(event_dict)。"""
        self._btn_callbacks.append(cb)
        return cb

    def on_led_event(self, cb):
        """注册 LED 事件回调：cb(event_dict)。"""
        self._led_callbacks.append(cb)
        return cb

    def _emit_button(self, payload):
        for cb in list(self._btn_callbacks):
            try:
                cb(payload)
            except Exception as exc:
                print("[驱动·按键回调异常]", exc)

    def _emit_led(self, payload):
        for cb in list(self._led_callbacks):
            try:
                cb(payload)
            except Exception as exc:
                print("[驱动·LED 回调异常]", exc)

    # ── Overlay / 硬件 ────────────────────────────────────────────
    def _clear_metadata_cache(self):
        """清除 PYNQ 的 PL 元数据缓存（命中旧位流缓存会导致解析/地址错乱）。

        PYNQ 3.x 会把 HWH 解析结果缓存到 ``pl_server/_current_metadata.pkl`` 与
        ``global_pl_state.json``；换位流后若未清缓存，会出现
        ``Unable to parse metadata`` 或 ``ip_dict`` 缺少新外设。
        """
        d = "/home/xilinx/pynq/pl_server"
        for fn in ("_current_metadata.pkl", "global_pl_state.json"):
            p = os.path.join(d, fn)
            if os.path.exists(p):
                try:
                    shutil.copy2(p, p + ".bak_btnleds")
                    os.remove(p)
                    print("已清除 PL 元数据缓存:", p)
                except OSError as exc:
                    print("清除缓存失败（可能只读）:", exc)

    def _resolve_hwh(self):
        """定位与位流匹配的 HWH。

        PYNQ 按「同名 .hwh」规则查找（`x.bit` -> `x.hwh`），但工程里位流常叫
        ``btnLeds_wrapper.bit`` 而 HWH 叫 ``btnLeds.hwh``。这里按序探测：
        同名 -> 同目录任意 ``*.hwh`` -> 板卡默认目录。
        """
        cands = [self.hwh_path,
                 os.path.splitext(self.bit_path)[0] + ".hwh"]
        d = os.path.dirname(os.path.abspath(self.bit_path))
        if os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                if fn.lower().endswith(".hwh"):
                    cands.append(os.path.join(d, fn))
        cands.append("/home/xilinx/jupyter_notebooks/btnLeds/btnLeds_wrapper.hwh")
        for c in cands:
            if c and os.path.exists(c):
                if os.path.abspath(c) != os.path.abspath(self.hwh_path):
                    print("HWH 自动匹配:", c)
                return c
        return None

    def load(self, max_events=400):
        """加载 Overlay，建立 MMIO 通道。返回资源信息字典。"""
        if not os.path.exists(self.bit_path):
            raise FileNotFoundError("缺少位流文件: %s" % self.bit_path)

        # PYNQ 依赖「同名 .hwh」解析元数据：必要时做一份同名副本
        self.hwh_path = self._resolve_hwh()
        if self.hwh_path is None:
            raise FileNotFoundError("未找到与位流匹配的 HWH 文件（期望与 .bit 同名或同目录）")
        same_name = os.path.splitext(self.bit_path)[0] + ".hwh"
        if os.path.abspath(self.hwh_path) != os.path.abspath(same_name):
            try:
                shutil.copyfile(self.hwh_path, same_name)
                print("已复制 HWH 为同名文件:", same_name)
            except OSError as exc:
                print("复制同名 HWH 失败（可能只读目录）:", exc)

        ol = Overlay(self.bit_path, download=False)

        try:
            _ip = ol.ip_dict
        except Exception as exc:
            # 命中旧位流的元数据缓存：清缓存后重试
            print("Overlay 元数据解析失败（%s），尝试清除 PL 元数据缓存后重试" % exc)
            self._clear_metadata_cache()
            ol = Overlay(self.bit_path, download=False)

        ps_key = next((k for k in ol.parser.ip_dict
                       if k.endswith("processing_system7_0")), None)
        if ps_key is None:
            raise RuntimeError("未在 HWH 中找到 processing_system7 的 ip_dict 键")
        if ol.parser.ps_name != ps_key:
            print("修正 ps_name:", ol.parser.ps_name, "->", ps_key)
            ol.parser.ps_name = ps_key

        if "axi_gpio_1" not in ol.ip_dict:
            raise RuntimeError(
                "HWH 元数据中缺少 axi_gpio_1（PYNQ 命中了旧位流缓存）。"
                "请删除 /home/xilinx/pynq/pl_server/_current_metadata.pkl 与 "
                "global_pl_state.json（建议先备份），然后重启内核重试。"
            )

        ol.download()
        self.overlay = ol
        self.gpio_base = int(ol.ip_dict["axi_gpio_0"]["phys_addr"])
        self.led_base = int(ol.ip_dict["axi_gpio_1"]["phys_addr"])
        self.gpio_mmio = MMIO(self.gpio_base, 0x1000)
        self.led_mmio = MMIO(self.led_base, 0x1000)

        self.led = LedEngine(self.led_mmio, max_events=max_events)
        self.led.set_all(0 if LED_ACTIVE_HIGH else 1, record=False)
        self.buttons.update(self.read_buttons(), irq=False)
        return self.info()

    def info(self):
        """返回当前硬件资源信息。"""
        return dict(
            pl_loaded=bool(self.overlay is not None and self.overlay.is_loaded()),
            gpio_base=self.gpio_base, led_base=self.led_base,
            gpio_tri=("0x%08x" % self.gpio_mmio.read(GPIO_TRI)) if self.gpio_mmio else None,
            gpio_data=("0x%08x" % self.gpio_mmio.read(GPIO_DATA)) if self.gpio_mmio else None,
            led_data=("0x%08x" % self.led_mmio.read(GPIO_DATA)) if self.led_mmio else None,
            uio_dev=self.uio_dev,
            btn_active_low=ACTIVE_LOW, led_active_high=LED_ACTIVE_HIGH,
            blink_period_ms=BLINK_PERIOD_MS, blink_times=BLINK_TIMES,
        )

    # ── 按键 ──────────────────────────────────────────────────────
    def read_buttons(self):
        """读取按键原始值（自检注入时返回注入值）。"""
        if self._inject is not None:
            return self._inject
        return self.gpio_mmio.read(GPIO_DATA)

    def inject_buttons(self, value):
        """注入按键值（仅供自检）。"""
        self._inject = int(value) & BTN_MASK
        return self._inject

    def clear_inject(self):
        """切回硬件直读。"""
        self._inject = None

    def handle_interrupt(self, simulated=False):
        """处理一次 PL 中断：读值 → 清 ISR → 更新状态 → 触发 LED 闪烁。

        由 UIO 回调在 Jupyter 主线程调用。
        """
        raw = self.read_buttons()
        if not simulated:
            self.clear_irq()
        changed = self.buttons.update(raw, irq=True)
        s = self.buttons.snapshot()

        if changed:
            self._emit_button(dict(s, tag="PL中断·模拟" if simulated else "PL中断"))

        # 按键按下沿 → 对应 LED 闪烁
        for idx in s["just_pressed"]:
            self.led.start_blink(idx, BLINK_TIMES)
            self._emit_led(dict(self.led.snapshot(), tag="闪烁触发·LED%d" % idx))
        return s

    # ── 中断 ──────────────────────────────────────────────────────
    def clear_irq(self):
        """写 1 清 IP_ISR，撤低 ip2intc_irpt。"""
        self.gpio_mmio.write(IP_ISR, CH1_IRQ)

    def enable_irq(self):
        """清状态 → 使能通道中断 → 使能全局中断。"""
        self.clear_irq()
        self.gpio_mmio.write(IP_IER, CH1_IRQ)
        self.gpio_mmio.write(GIER, GIER_EN)

    def disable_irq(self):
        self.gpio_mmio.write(GIER, 0)
        self.gpio_mmio.write(IP_IER, 0)
        self.clear_irq()

    def irq_regs(self):
        return ("GIER=0x%08x  IP_ISR=0x%08x  IP_IER=0x%08x"
                % (self.gpio_mmio.read(GIER),
                   self.gpio_mmio.read(IP_ISR),
                   self.gpio_mmio.read(IP_IER)))

    def fabric_irq_line(self):
        """返回 /proc/interrupts 中 fabric 中断行，便于核对计数。"""
        for line in open("/proc/interrupts"):
            if line.strip().endswith("fabric"):
                return line.strip()
        return "(未找到 fabric 中断行)"

    def uio_event_count(self):
        """UIO 中断计数（/sys/class/uio/uio0/event）。"""
        try:
            return open("/sys/class/uio/uio0/event").read().strip()
        except OSError:
            return "(不可读)"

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
        """停止 UIO 监听。"""
        if self._irq_stop is not None:
            self._irq_stop.set()
        if self._irq_event is not None:
            self._uio.add_event(self._irq_event, 0)       # 唤醒挂起的 wait
        if self._irq_task is not None:
            self._irq_task.cancel()
            self._irq_task = None
        self.disable_irq()

    def irq_listener_alive(self):
        return self._irq_task is not None and not self._irq_task.done()

    # ── LED ───────────────────────────────────────────────────────
    def set_led(self, idx, on):
        """设置单路 LED（on=True 表示亮）。"""
        val = self.led.set_bit(idx, 1 if on else 0)
        self._emit_led(dict(self.led.snapshot(), tag="LED%d" % idx))
        return val

    def set_all_leds(self, on):
        """设置全部 LED。"""
        val = self.led.set_all(1 if on else 0)
        self._emit_led(dict(self.led.snapshot(), tag="全部点亮" if on else "全部熄灭"))
        return val

    def blink_led(self, idx, times=BLINK_TIMES):
        """启动某路 LED 闪烁。"""
        return self.led.start_blink(idx, times)

    def status(self):
        """汇总状态（供前面板/CLI 打印）。"""
        b = self.buttons.snapshot()
        l = self.led.snapshot() if self.led else {}
        return dict(
            linux_irq=self.fabric_irq_line(),
            uio_event=self.uio_event_count(),
            irq_regs=self.irq_regs() if self.gpio_mmio else "",
            irq_count=b["irq_count"], change_count=b["change_count"],
            btns=format(b["value"], "04b"), pressed=b["pressed"],
            led_value=format(l.get("value", 0), "04b"), led_bits=l.get("bits", []),
            led_data="0x%08x" % l.get("hw", 0),
            write_count=l.get("write_count", 0),
            blinking=self.led.blinking() if self.led else [],
        )
