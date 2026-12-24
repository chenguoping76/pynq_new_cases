# -*- coding: utf-8 -*-
"""adder_panel.py —— adder2bits 工程 PYNQ **前面板层**（只消费驱动层数据）

分层
----
* **驱动层** ``adder_hw.py``：Overlay / MMIO / PL 中断（UIO）/ 按键状态机 / sum 读回。
* **前面板层**（本文件）：ipywidgets 控件 + plotly 动态图形 + 显示刷新循环。
  本层**不直接访问寄存器**，只调用驱动层接口与回调。
* **Notebook** ``adder2bit_hw.ipynb``：编排与自检。

显示内容
--------
1. **按键状态卡**：4 个 PL 按键（A[0]、A[1]、B[0]、B[1]）按下/弹起
2. **LED 状态卡**：`sum[2:0]` 三位对应板上 LED0~LED2 的亮灭
3. **加法器运算卡**：当前 A、B、sum、期望值、是否一致
4. **波形**：按键拼接值 `raw[3:0]`、`sum[2:0]` 的阶梯波

显示刷新策略
------------
与硬件案例同样的纪律：驱动层只更新状态，**UI 一律在 Jupyter 主事件循环刷新**，
按 ``version`` 变化节流合并。
"""

from __future__ import annotations

import asyncio
import time

import ipywidgets as widgets
import plotly.graph_objects as go
from IPython.display import display

try:
    from adder_hw import A_WIDTH, B_WIDTH, SUM_WIDTH
except ImportError:  # pragma: no cover
    A_WIDTH, B_WIDTH, SUM_WIDTH = 2, 2, 3

# ── 板级引脚（仅用于界面标注）────────────────────────────────────
BTN_PIN = ["R18", "T17", "R14", "P14"]        # A[0], A[1], B[0], B[1]
LED_PIN = ["W13", "V12", "W19"]               # sum[0], sum[1], sum[2]

C_BTN_OFF = "#dfe6e9"
C_BTN_ON = "#e74c3c"
C_LED_OFF = "#dfe6e9"
C_LED_ON = "#f1c40f"
C_TEXT = "#2c3e50"
C_MUTED = "#7f8c8d"
C_RAW = "#3498db"
C_SUM = "#9b59b6"
C_OK = "#2ecc71"
C_BAD = "#e74c3c"


def build_step_xy(events, now_ms, bit=None):
    """由变化事件 [(t_ms, value)] 生成阶梯波 x/y。"""
    if not events:
        return [], []
    conv = (lambda v: (v >> bit) & 1) if bit is not None else (lambda v: v)
    xs_, ys_ = [], []
    prev_t, prev_v = events[0]
    xs_.append(prev_t)
    ys_.append(conv(prev_v))
    for t, v in events[1:]:
        xs_.append(t)
        ys_.append(conv(prev_v))
        xs_.append(t)
        ys_.append(conv(v))
        prev_t, prev_v = t, v
    xs_.append(max(now_ms, prev_t))
    ys_.append(conv(prev_v))
    return xs_, ys_


class AdderPanel:
    """adder2bits 前面板：按键 + LED + 运算结果 + 波形。"""

    def __init__(self, driver, window_sec=10.0):
        self.driver = driver
        self.window_sec = window_sec
        self.xs = list(range(4))
        self._display_task = None
        self._last_version = -1
        self._last_sum = -1

        self._build_widgets()
        self._build_btn_panel()
        self._build_led_panel()
        self._build_wave()

        try:
            self.driver.on_button_event(self._on_button_event)
            self.driver.on_sum_event(self._on_sum_event)
        except AttributeError:
            pass

    # ══════════════════════════════════════════════════════════════
    # 控件
    # ══════════════════════════════════════════════════════════════
    def _build_widgets(self):
        self.status = widgets.HTML(value="", layout=widgets.Layout(margin="6px 0 0 0"))

        # A / B 取值读数（输入由物理按键驱动，这里只读）
        self.a_readout = widgets.HTML(value="", layout=widgets.Layout(margin="2px 0 0 0"))
        self.b_readout = widgets.HTML(value="", layout=widgets.Layout(margin="2px 0 0 0"))
        self.sum_readout = widgets.HTML(value="", layout=widgets.Layout(margin="2px 0 0 0"))

        # LED 指示（sum[2:0] -> LED0..LED2）
        self.sum_leds = []
        for i in range(SUM_WIDTH):
            self.sum_leds.append(widgets.HTML(
                value="<span style='font-size:22px;color:%s'>●</span>" % C_MUTED,
                layout=widgets.Layout(width="34px")))

        self.box = widgets.VBox([
            widgets.HBox([
                widgets.VBox([widgets.HTML("<b>A[1:0]</b>"), self.a_readout]),
                widgets.VBox([widgets.HTML("<b>B[1:0]</b>"), self.b_readout]),
                widgets.VBox([widgets.HTML("<b>sum[2:0]</b>"), widgets.HBox(self.sum_leds),
                              self.sum_readout]),
            ]),
            self.status,
        ])

    # ══════════════════════════════════════════════════════════════
    # plotly：按键状态卡
    # ══════════════════════════════════════════════════════════════
    def _build_btn_panel(self):
        self.fig_btn = go.FigureWidget(
            data=[
                go.Scatter(x=self.xs, y=[0.5] * 4, mode="markers",
                           marker=dict(symbol="square", size=92,
                                       color=["rgba(231,76,60,0)"] * 4,
                                       line=dict(color="rgba(231,76,60,0)", width=0)),
                           showlegend=False, hoverinfo="skip"),
                go.Scatter(x=self.xs, y=[0.5] * 4, mode="markers+text",
                           marker=dict(symbol="square", size=56, color=[C_BTN_OFF] * 4,
                                       line=dict(color=C_TEXT, width=2)),
                           text=["弹起"] * 4, textposition="middle center",
                           textfont=dict(size=13, color=C_TEXT),
                           showlegend=False, hoverinfo="skip"),
            ],
            layout=go.Layout(
                title="4 路 PL 按键状态（中断驱动）",
                xaxis=dict(tickmode="array", tickvals=self.xs,
                           ticktext=["%s[%d]\n%s" % (("A", "B")[i >= 2], i % 2, BTN_PIN[i])
                                     for i in self.xs],
                           range=[-0.6, 3.6], showgrid=False, zeroline=False),
                yaxis=dict(tickmode="array", tickvals=[0.5], ticktext=["按键"],
                           range=[0.0, 1.0], showgrid=False, zeroline=False),
                height=250, plot_bgcolor="white",
                margin=dict(l=70, r=20, t=48, b=40),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # plotly：LED 状态卡
    # ══════════════════════════════════════════════════════════════
    def _build_led_panel(self):
        n = SUM_WIDTH
        self.fig_led = go.FigureWidget(
            data=[
                go.Scatter(x=list(range(n)), y=[0.5] * n, mode="markers",
                           marker=dict(symbol="circle", size=98,
                                       color=["rgba(241,196,15,0)"] * n,
                                       line=dict(color="rgba(241,196,15,0)", width=0)),
                           showlegend=False, hoverinfo="skip"),
                go.Scatter(x=list(range(n)), y=[0.5] * n, mode="markers+text",
                           marker=dict(symbol="circle", size=58, color=[C_LED_OFF] * n,
                                       line=dict(color=C_TEXT, width=2)),
                           text=["灭"] * n, textposition="middle center",
                           textfont=dict(size=13, color=C_TEXT),
                           showlegend=False, hoverinfo="skip"),
            ],
            layout=go.Layout(
                title="板上 LED 状态（sum[2:0]，高电平点亮）",
                xaxis=dict(tickmode="array", tickvals=list(range(n)),
                           ticktext=["LED%d\nsum[%d]\n%s" % (i, i, LED_PIN[i]) for i in range(n)],
                           range=[-0.6, n - 0.4], showgrid=False, zeroline=False),
                yaxis=dict(tickmode="array", tickvals=[0.5], ticktext=["LED"],
                           range=[0.0, 1.0], showgrid=False, zeroline=False),
                height=250, plot_bgcolor="white",
                margin=dict(l=70, r=20, t=48, b=48),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # plotly：波形
    # ══════════════════════════════════════════════════════════════
    def _build_wave(self):
        traces = [
            go.Scatter(x=[], y=[], mode="lines", name="按键拼接值 raw[3:0]",
                       line=dict(color=C_RAW, width=2.4, shape="hv"), xaxis="x", yaxis="y"),
            go.Scatter(x=[], y=[], mode="lines", name="sum[2:0]",
                       line=dict(color=C_SUM, width=2.4, shape="hv"), xaxis="x", yaxis="y2"),
            go.Scatter(x=[], y=[], mode="markers", name="中断点",
                       marker=dict(color=C_BTN_ON, size=8, symbol="triangle-up"),
                       showlegend=False, xaxis="x", yaxis="y3"),
        ]
        self.fig_wave = go.FigureWidget(
            data=traces,
            layout=go.Layout(
                title="中断响应波形：按键变化触发 PL 中断 → 读回 sum",
                xaxis=dict(title="相对时间 (ms)", range=[0, self.window_sec * 1000],
                           showgrid=True, domain=[0.0, 1.0]),
                yaxis=dict(title="raw", range=[-0.3, 16.3], tickvals=[0, 4, 8, 12, 15],
                           domain=[0.58, 0.94], showgrid=True),
                yaxis2=dict(title="sum", range=[-0.5, 7.5], tickvals=[0, 2, 4, 6],
                            domain=[0.14, 0.50], showgrid=True),
                yaxis3=dict(range=[-0.3, 1.3], visible=False, domain=[0.58, 0.94]),
                height=460, plot_bgcolor="white",
                legend=dict(orientation="h", y=1.16, x=0.0),
                margin=dict(l=70, r=20, t=70, b=48),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # 回调
    # ══════════════════════════════════════════════════════════════
    def _on_button_event(self, payload):
        self._on_driver_change(payload)

    def _on_sum_event(self, payload):
        self._on_driver_change(payload)

    def _on_driver_change(self, payload):
        """驱动层回调：只标记，UI 由显示循环统一刷新。"""
        self._dirty = True

    _dirty = False

    # ══════════════════════════════════════════════════════════════
    # 刷新
    # ══════════════════════════════════════════════════════════════
    def refresh(self):
        """按驱动层当前状态刷新全部界面元素。"""
        s = self.driver.buttons.snapshot()
        sm = self.driver.read_sum()
        a, b = s["a"], s["b"]
        expect = (a + b) & ((1 << SUM_WIDTH) - 1)
        match = (sm == expect)

        # 按键状态卡
        p = s["pressed"]
        with self.fig_btn.batch_update():
            self.fig_btn.data[0].marker.color = [
                "rgba(231,76,60,0.35)" if x else "rgba(231,76,60,0)" for x in p]
            self.fig_btn.data[1].marker.color = [C_BTN_ON if x else C_BTN_OFF for x in p]
            self.fig_btn.data[1].text = ["按下" if x else "弹起" for x in p]
            self.fig_btn.data[1].textfont.color = ["white" if x else C_TEXT for x in p]
            self.fig_btn.layout.title.text = (
                "4 路 PL 按键状态（中断驱动）  raw=0x%08x  irq#%d  变化 %d 次"
                % (s["raw"], s["irq_count"], s["change_count"]))

        # LED 状态卡（sum[2:0] -> LED，高电平点亮）
        on = [(sm >> i) & 1 for i in range(SUM_WIDTH)]
        with self.fig_led.batch_update():
            self.fig_led.data[0].marker.color = [
                "rgba(241,196,15,0.38)" if x else "rgba(241,196,15,0)" for x in on]
            self.fig_led.data[1].marker.color = [C_LED_ON if x else C_LED_OFF for x in on]
            self.fig_led.data[1].text = ["亮" if x else "灭" for x in on]
            self.fig_led.data[1].textfont.color = [C_TEXT if x else C_MUTED for x in on]
            self.fig_led.layout.title.text = (
                "板上 LED 状态  sum=%d (3'b%s)  期望=%d  %s"
                % (sm, format(sm, "03b"), expect, "一致" if match else "不一致"))

        # 读数与状态栏
        self.a_readout.value = "A = %d (2'b%s)" % (a, format(a, "02b"))
        self.b_readout.value = "B = %d (2'b%s)" % (b, format(b, "02b"))
        self.sum_readout.value = "sum = %d (3'b%s)" % (sm, format(sm, "03b"))
        self.status.value = (
            "<b>adder_input @ 0x%08x</b>（A[1:0] &amp; B[1:0]） &nbsp; "
            "<b>axi_gpio_sum @ 0x%08x</b> &nbsp; "
            "A=%d B=%d sum=%d 期望=%d &nbsp; %s &nbsp; irq#%d"
            % (self.driver.input_base, self.driver.sum_base, a, b, sm, expect,
               "<span style='color:%s'>%s</span>" % (C_OK if match else C_BAD,
                                                     "结果一致" if match else "结果不一致"),
               s["irq_count"]))

        self._update_wave(s, sm)
        return s

    def _update_wave(self, s, sm):
        now_ms = max(s["last_change_ms"], (time.monotonic() - s["buttons"].t0) * 1000.0
                     if hasattr(s, "buttons") else (time.monotonic() - s["last_change_ms"]) * 1000.0)
        now_ms = max(now_ms, (time.monotonic() - self.driver.buttons.t0) * 1000.0)
        events = s["events"]
        x_val, y_val = build_step_xy(events, now_ms, bit=None)
        x_range = [max(0.0, now_ms - self.window_sec * 1000.0),
                   max(self.window_sec * 1000.0, now_ms)]
        with self.fig_wave.batch_update():
            self.fig_wave.data[0].x = x_val
            self.fig_wave.data[0].y = y_val
            # sum 轨迹：由按键变化点推出（sum 在每次中断后被读回）
            sx, sy = [], []
            for t, v in events:
                a = v & 0x3
                b = (v >> 2) & 0x3
                sx.append(t)
                sy.append((a + b) & 0x7)
            if sx:
                sx.append(max(now_ms, sx[-1]))
                sy.append(sy[-1])
            self.fig_wave.data[1].x = sx
            self.fig_wave.data[1].y = sy
            self.fig_wave.data[2].x = [t for t, _ in events]
            self.fig_wave.data[2].y = [1] * len(events)
            self.fig_wave.layout.xaxis.range = x_range
            self.fig_wave.layout.title.text = (
                "中断响应波形  irq#%d  变化 %d 次  当前 raw=0x%08x sum=%d"
                % (s["irq_count"], s["change_count"], s["raw"], sm))
        return

    # ══════════════════════════════════════════════════════════════
    # 显示循环
    # ══════════════════════════════════════════════════════════════
    async def display_loop(self):
        """按变化节流刷新（主事件循环，comm 更新可靠）。"""
        last_irq = -1
        last_change = -1
        last_sum = -1
        while True:
            s = self.driver.buttons.snapshot()
            sm = self.driver.read_sum()
            key = (s["irq_count"], s["change_count"], sm)
            if key != (last_irq, last_change, last_sum) or self._dirty:
                last_irq, last_change, last_sum = key
                self._dirty = False
                try:
                    self.refresh()
                except Exception as exc:
                    print("[前面板] 刷新异常:", exc)
            await asyncio.sleep(0.05)

    def start(self):
        self.refresh()
        if self._display_task is None or self._display_task.done():
            self._display_task = asyncio.ensure_future(self.display_loop())
        return self._display_task

    def stop(self):
        if self._display_task is not None:
            self._display_task.cancel()
            self._display_task = None

    # ══════════════════════════════════════════════════════════════
    # 展示
    # ══════════════════════════════════════════════════════════════
    def show(self):
        """显式 display 所有组件以建立前端 comm。"""
        display(self.box)
        display(self.fig_btn)
        display(self.fig_led)
        display(self.fig_wave)
