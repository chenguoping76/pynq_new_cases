# -*- coding: utf-8 -*-
"""soft_adder.py —— 纯软件实现的时钟驱动 2 位加法器（驱动层）

设计意图
--------
本模块**不访问任何硬件**，用 Python 精确模拟一段 RTL 的语义：

    always @(posedge clk) sum <= A + B;

* 输入 ``A[1:0]`` / ``B[1:0]``：可随时置入（相当于驱动组合逻辑的输入端）
* 输出 ``sum[2:0]``：**仅在 clk 上升沿**更新（寄存器行为，不是组合逻辑）
* ``clk``：由后台线程产生（自动模式），或由外部手动打拍（单步模式）

做成"带时钟"的纯软件模型，是为了让 RTL 的两个关键语义显式化（教学重点）：

1. 输入变化**不会**立刻改变输出 —— 必须等下一个上升沿被采样
2. 输出是**寄存器**而非组合逻辑 —— 建立/保持时间是 RTL 的约束对象

同时记录完整波形轨迹（clk / A / B / sum），供前面板层绘图。

分层
----
* 驱动层（本文件）：纯软件状态机 + 时钟线程 + 波形轨迹，**零 UI 依赖**
* 前面板层 ``soft_panel.py``：ipywidgets 控件 + plotly 图形，只消费本层数据
* 编排层 ``adder2bit.ipynb``：把两层接起来 + 自检 + 教学讲解

参考 RTL（仅供对照，本章不综合、不下载）
--------------------------------------
::

    module adder2bit (
        input  wire       clk,
        input  wire [1:0] A,
        input  wire [1:0] B,
        output reg  [2:0] sum
    );
        always @(posedge clk)
            sum <= A + B;      // 3 位，可容纳 3+3=6
    endmodule
"""

from __future__ import annotations

import threading
import time
from collections import deque

# ── 位宽与掩码 ────────────────────────────────────────────────────
A_WIDTH = 2
B_WIDTH = 2
SUM_WIDTH = 3          # 2+2 位相加最大 3+3=6，需要 3 位
A_MASK = (1 << A_WIDTH) - 1
B_MASK = (1 << B_WIDTH) - 1
SUM_MASK = (1 << SUM_WIDTH) - 1

DEFAULT_HALF_PERIOD_MS = 50.0     # clk 半周期（高/低各占一半）


class SoftAdder:
    """时钟驱动的 2 位加法器（纯软件模型）。

    参数
    ----
    half_period_ms : clk 半周期（毫秒）。上升沿间隔 = 2 × half_period_ms。
    max_events     : 波形轨迹缓冲长度（事件数）。
    auto_start     : 是否启动自动时钟线程。
    """

    def __init__(self, half_period_ms=DEFAULT_HALF_PERIOD_MS,
                 max_events=1200, auto_start=False):
        self._lock = threading.RLock()
        self._callbacks = []

        self.half_period_ms = float(half_period_ms)
        self.a = 0                       # 输入寄存器 A[1:0]
        self.b = 0                       # 输入寄存器 B[1:0]
        self.sum = 0                     # 输出寄存器 sum[2:0]（仅上升沿更新）
        self.clk = 0                     # 当前时钟电平
        self.cycle = 0                   # 上升沿计数
        self.version = 0                 # 每次状态变化自增，供显示层节流判断

        # 输出锁存时对应的输入，用于判断"是否有未采样的输入变化"
        self.sum_src_a = 0
        self.sum_src_b = 0
        self._input_version = 0     # 输入每次变化自增
        self._sampled_version = 0   # 最近一次上升沿采样到的输入版本

        self.t0 = time.monotonic()
        self.trace = deque(maxlen=max_events)    # [(t_ms, clk, a, b, sum)]
        self.rises = deque(maxlen=max_events)    # 上升沿 [(t_ms, a, b, sum)]

        self._auto = False
        self._thread = None
        self._stop = threading.Event()
        self._pending_reset = False

        self._record()
        if auto_start:
            self.start_clock()

    # ══════════════════════════════════════════════════════════════
    # 回调
    # ══════════════════════════════════════════════════════════════
    def on_change(self, cb):
        """注册状态变化回调 cb(payload)。回调运行在触发线程里，不要做 UI 操作。"""
        self._callbacks.append(cb)
        return cb

    def _emit(self, tag):
        payload = self.snapshot()
        payload["tag"] = tag
        for cb in list(self._callbacks):
            try:
                cb(payload)
            except Exception as exc:
                print("[soft_adder 回调异常]", exc)

    # ══════════════════════════════════════════════════════════════
    # 内部：记录与计算
    # ══════════════════════════════════════════════════════════════
    def _now_ms(self):
        return (time.monotonic() - self.t0) * 1000.0

    def _record(self):
        """把当前状态追加到波形轨迹。"""
        self.trace.append((self._now_ms(), self.clk, self.a, self.b, self.sum))

    def _rising_edge(self):
        """clk 上升沿：执行 ``sum <= A + B``。"""
        self.sum = (self.a + self.b) & SUM_MASK
        self.sum_src_a = self.a
        self.sum_src_b = self.b
        self._sampled_version = self._input_version
        self.cycle += 1
        self.version += 1
        t = self._now_ms()
        self.rises.append((t, self.a, self.b, self.sum))
        self._record()
        self._emit("上升沿")

    # ══════════════════════════════════════════════════════════════
    # 输入 / 控制
    # ══════════════════════════════════════════════════════════════
    def set_a(self, value):
        """置入输入 A（立即生效，但不影响 sum）。"""
        v = int(value) & A_MASK
        with self._lock:
            changed = (v != self.a)
            self.a = v
            if changed:
                self._input_version += 1
                self.version += 1
                self._record()
                self._emit("输入A")
        return v

    def set_b(self, value):
        """置入输入 B（立即生效，但不影响 sum）。"""
        v = int(value) & B_MASK
        with self._lock:
            changed = (v != self.b)
            self.b = v
            if changed:
                self._input_version += 1
                self.version += 1
                self._record()
                self._emit("输入B")
        return v

    def set_inputs(self, a, b):
        """同时置入 A、B。"""
        with self._lock:
            self.set_a(a)
            self.set_b(b)
        return self.a, self.b

    def reset(self):
        """复位：sum 清零（对应 RTL 的 reset）。"""
        with self._lock:
            self.sum = 0
            self.sum_src_a = self.a
            self.sum_src_b = self.b
            self.version += 1
            self._record()
            self._emit("复位")
        return self.sum

    def manual_tick(self):
        """手动打一拍：产生一次完整的 clk 脉冲（低→高→低），上升沿完成一次加法。

        用于"单步执行"教学：每次点击只加一次，能看清每个上升沿的结果。
        """
        with self._lock:
            self.clk = 1
            self._rising_edge()
            self.clk = 0
            self._record()
            self.version += 1
        self._emit("单步")
        return self.snapshot()

    # ══════════════════════════════════════════════════════════════
    # 时钟线程
    # ══════════════════════════════════════════════════════════════
    def start_clock(self):
        """启动自动时钟线程（幂等）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._thread
            self._stop.clear()
            self._auto = True
            self._thread = threading.Thread(target=self._clock_worker,
                                            name="soft-clk", daemon=True)
            self._thread.start()
        print(f"[soft_adder] 自动时钟已启动：半周期 {self.half_period_ms:g} ms "
              f"（上升沿间隔 {2 * self.half_period_ms:g} ms）")
        return self._thread

    def stop_clock(self):
        """停止自动时钟线程。"""
        with self._lock:
            self._auto = False
            self._stop.set()
        th = self._thread
        if th is not None:
            th.join(timeout=2.0)
        with self._lock:
            self._thread = None
        print("[soft_adder] 自动时钟已停止")
        return True

    def set_half_period(self, ms):
        """设置 clk 半周期（毫秒）。"""
        v = max(1.0, float(ms))
        with self._lock:
            self.half_period_ms = v
        return v

    @property
    def auto_running(self):
        with self._lock:
            return bool(self._auto and self._thread is not None
                        and self._thread.is_alive())

    def _clock_worker(self):
        """时钟线程：低电平 → 上升沿（计算）→ 高电平 → 下降沿 → 循环。"""
        try:
            while not self._stop.is_set():
                period = self.half_period_ms / 1000.0
                # 低电平
                with self._lock:
                    self.clk = 0
                    self._record()
                if self._stop.wait(period):
                    break
                # 上升沿：此刻采样输入并更新输出
                with self._lock:
                    self.clk = 1
                    self._rising_edge()
                if self._stop.wait(period):
                    break
                # 下降沿
                with self._lock:
                    self.clk = 0
                    self._record()
                    self.version += 1
        except Exception as exc:                      # 线程内异常不应静默
            print("[soft_adder] 时钟线程异常:", exc)

    # ══════════════════════════════════════════════════════════════
    # 状态查询
    # ══════════════════════════════════════════════════════════════
    def snapshot(self):
        """返回当前完整状态快照。"""
        with self._lock:
            # pending：输入在上一个上升沿之后发生过变化（尚未被采样）
            pending = (self._input_version != self._sampled_version)
            return dict(
                a=self.a, b=self.b, sum=self.sum, clk=self.clk,
                cycle=self.cycle, version=self.version,
                half_period_ms=self.half_period_ms,
                auto=self.auto_running,
                pending=pending,                 # 有输入变化尚未被上升沿采样
                expected=(self.a + self.b) & SUM_MASK,
                sum_src_a=self.sum_src_a, sum_src_b=self.sum_src_b,
                trace=list(self.trace), rises=list(self.rises),
                t0=self.t0,
            )

    def truth_table(self):
        """返回真值表 [(A, B, sum)]，用于界面高亮当前单元格。

        A、B 的取值范围严格受位宽约束：A ∈ [0, 2**A_WIDTH-1]（[1:0] -> 0~3），
        B ∈ [0, 2**B_WIDTH-1]（[1:0] -> 0~3），共 16 行。
        """
        return [(a, b, (a + b) & SUM_MASK)
                for a in range(1 << A_WIDTH) for b in range(1 << B_WIDTH)]

    @staticmethod
    def clamp_a(value):
        """把任意输入截断到 A[1:0] 的合法范围（0~3）。"""
        return int(value) & A_MASK

    @staticmethod
    def clamp_b(value):
        """把任意输入截断到 B[1:0] 的合法范围（0~3）。"""
        return int(value) & B_MASK
