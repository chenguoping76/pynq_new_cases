# -*- coding: utf-8 -*-
"""btnLeds_panel.py —— btnLeds 工程 PYNQ **前面板层**（只消费驱动层数据）

分层职责
--------
* **驱动层** ``btnLeds_driver.py``：Overlay / MMIO / PL 中断 / 按键状态机 / LED 引擎。
* **前面板层**（本文件）：ipywidgets 交互控件 + plotly 动态图形 + 显示刷新循环。
  本层**不直接访问寄存器**，只调用驱动层暴露的接口与回调。
* **Notebook**：编排与自检。

设计要点
--------
1. **硬件节奏与界面刷新解耦**：LED 闪烁由驱动层独立线程精确定时（板卡实测
   ``update_led_panel`` 约 13 ms、``update_led_wave`` 约 15 ms，若与写入串行会把
   50 ms 相位拉长到 100 ms 以上）。本层用 ``led_display_loop`` 按驱动层 ``version``
   变化在 Jupyter 主事件循环中节流合并刷新。
2. **不阻塞事件循环**：显示任务每轮只做一次快照 + 一次 ``batch_update``。
3. **可独立复用**：本模块不 import 驱动层，方便在其它 notebook 中复用面板。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque

import ipywidgets as widgets
import plotly.graph_objects as go
from IPython.display import display


# ── 板级引脚（仅用于界面标注）────────────────────────────────────
LED_PIN = ["W13", "V12", "W19", "W18"]
BTN_PIN = ["R18", "T17", "R14", "P14"]

# 主题色
C_BTN_OFF = "#dfe6e9"
C_BTN_ON = "#e74c3c"
C_LED_OFF = "#dfe6e9"
C_LED_ON = "#f1c40f"
C_TEXT = "#2c3e50"
C_MUTED = "#7f8c8d"
LED_COLORS = ["#f1c40f", "#2ecc71", "#3498db", "#e67e22"]
BTN_COLORS = ["#e74c3c", "#f39c12", "#3498db", "#9b59b6"]


def build_step_xy(events, now_ms, bit=None):
    """由变化事件 ``[(t_ms, value)]`` 生成阶梯波 x/y。

    ``bit=None`` 时画 4 位数值，否则画该位。
    """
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


class BtnLedsPanel:
    """btnLeds 前面板：按键状态卡 + LED 状态卡 + 波形 + ipywidgets 控件。

    参数
    ----
    driver : 驱动层对象（``BtnLedsDriver``），提供 ``set_led`` / ``set_all_leds`` /
             ``blink_led`` / ``buttons.snapshot()`` / ``led.snapshot()``。
    window_sec : 波形窗口长度（秒）。
    """

    def __init__(self, driver, window_sec=10.0):
        self.driver = driver
        self.window_sec = window_sec
        self.xs = list(range(4))

        self._display_task = None
        self._last_led_version = -1
        self._last_btn_change = -1

        self._build_widgets()
        self._build_button_panel()
        self._build_led_panel()
        self._build_led_wave()
        self._build_button_wave()

        # 订阅驱动层事件
        try:
            self.driver.on_button_event(self._on_button_event)
            self.driver.on_led_event(self._on_led_event)
        except AttributeError:
            pass

    # ══════════════════════════════════════════════════════════════
    # ipywidgets 控件
    # ══════════════════════════════════════════════════════════════
    def _build_widgets(self):
        self.status = widgets.HTML(value="", layout=widgets.Layout(margin="6px 0 0 0"))

        self.led_buttons = []
        for i in range(4):
            btn = widgets.ToggleButton(
                value=False,
                description="LED%d 灭(0)" % i,
                button_style="",
                tooltip="高电平点亮：ON(1)=亮，OFF(0)=灭；控制 axi_gpio_1 物理 LED%d（%s）"
                        % (i, LED_PIN[i]),
                layout=widgets.Layout(width="130px", height="42px"),
            )
            btn.observe(lambda ch, idx=i: self._on_led_toggle(idx, ch), names="value")
            self.led_buttons.append(btn)

        self.all_on_btn = widgets.Button(
            value=None, description="全部点亮(1)", button_style="success",
            layout=widgets.Layout(width="125px", height="42px"),
        )
        self.all_on_btn.on_click(lambda _: self.driver.set_all_leds(True))

        self.all_off_btn = widgets.Button(
            value=None, description="全部熄灭(0)", button_style="danger",
            layout=widgets.Layout(width="125px", height="42px"),
        )
        self.all_off_btn.on_click(lambda _: self.driver.set_all_leds(False))

        self.blink_all_btn = widgets.Button(
            value=None, description="全部闪烁", button_style="warning",
            layout=widgets.Layout(width="110px", height="42px"),
        )
        self.blink_all_btn.on_click(self._on_blink_all)

        self.led_box = widgets.VBox([
            widgets.HBox(self.led_buttons + [self.all_on_btn, self.all_off_btn,
                                             self.blink_all_btn]),
            self.status,
        ])

    # ══════════════════════════════════════════════════════════════
    # 按键状态卡
    # ══════════════════════════════════════════════════════════════
    def _build_button_panel(self):
        self.fig_btn_panel = go.FigureWidget(
            data=[
                go.Scatter(x=self.xs, y=[0.5] * 4, mode="markers",
                           marker=dict(symbol="square", size=92,
                                       color=["rgba(231,76,60,0)"] * 4,
                                       line=dict(color="rgba(231,76,60,0)", width=0)),
                           showlegend=False, hoverinfo="skip"),
                go.Scatter(x=self.xs, y=[0.5] * 4, mode="markers+text",
                           marker=dict(symbol="square", size=56,
                                       color=[C_BTN_OFF] * 4,
                                       line=dict(color=C_TEXT, width=2)),
                           text=["弹起"] * 4, textposition="middle center",
                           textfont=dict(size=13, color=C_TEXT),
                           showlegend=False, hoverinfo="skip"),
            ],
            layout=go.Layout(
                title="4 路按键状态（PL 中断驱动）",
                xaxis=dict(tickmode="array", tickvals=self.xs,
                           ticktext=["BTN[%d]\n%s" % (i, BTN_PIN[i]) for i in self.xs],
                           range=[-0.6, 3.6], showgrid=False, zeroline=False),
                yaxis=dict(tickmode="array", tickvals=[0.5], ticktext=["按键"],
                           range=[0.0, 1.0], showgrid=False, zeroline=False),
                height=250, plot_bgcolor="white",
                margin=dict(l=70, r=20, t=48, b=40),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # LED 状态卡
    # ══════════════════════════════════════════════════════════════
    def _build_led_panel(self):
        self.fig_led_panel = go.FigureWidget(
            data=[
                go.Scatter(x=self.xs, y=[0.5] * 4, mode="markers",
                           marker=dict(symbol="circle", size=98,
                                       color=["rgba(241,196,15,0)"] * 4,
                                       line=dict(color="rgba(241,196,15,0)", width=0)),
                           showlegend=False, hoverinfo="skip"),
                go.Scatter(x=self.xs, y=[0.5] * 4, mode="markers+text",
                           marker=dict(symbol="circle", size=58, color=[C_LED_OFF] * 4,
                                       line=dict(color=C_TEXT, width=2)),
                           text=["灭"] * 4, textposition="middle center",
                           textfont=dict(size=13, color=C_TEXT),
                           showlegend=False, hoverinfo="skip"),
            ],
            layout=go.Layout(
                title="4 路物理 LED 实时状态（高电平有效·正逻辑）",
                xaxis=dict(tickmode="array", tickvals=self.xs,
                           ticktext=["LED[%d]\n%s" % (i, LED_PIN[i]) for i in self.xs],
                           range=[-0.6, 3.6], showgrid=False, zeroline=False),
                yaxis=dict(tickmode="array", tickvals=[0.5], ticktext=["LED"],
                           range=[0.0, 1.0], showgrid=False, zeroline=False),
                height=250, plot_bgcolor="white",
                margin=dict(l=70, r=20, t=48, b=48),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # 波形
    # ══════════════════════════════════════════════════════════════
    def _build_led_wave(self):
        traces = [
            go.Scatter(x=[], y=[], mode="lines", name="LED[%d] 电平(0=灭,1=亮)" % i,
                       line=dict(color=LED_COLORS[i], width=2), xaxis="x", yaxis="y")
            for i in range(4)
        ]
        traces.append(
            go.Scatter(x=[], y=[], mode="lines", name="axi_gpio_1 GPIO_DATA[3:0]",
                       line=dict(color=C_TEXT, width=2.4), xaxis="x2", yaxis="y2")
        )
        traces.append(
            go.Scatter(x=[], y=[], mode="markers", name="操作点",
                       marker=dict(color="#f39c12", size=7, symbol="circle"),
                       showlegend=False, xaxis="x2", yaxis="y2")
        )
        self.fig_led_wave = go.FigureWidget(
            data=traces,
            layout=go.Layout(
                title="axi_gpio_1 LED 波形（1=亮 / 0=灭）",
                xaxis=dict(title="", range=[0, self.window_sec * 1000],
                           showgrid=True, domain=[0.0, 0.58], showticklabels=False),
                yaxis=dict(title="电平 0=灭/1=亮", range=[-0.15, 1.15],
                           tickvals=[0, 1], domain=[0.60, 1.0], showgrid=True),
                xaxis2=dict(title="相对时间 (ms)", range=[0, self.window_sec * 1000],
                            showgrid=True, domain=[0.0, 0.58], anchor="y2"),
                yaxis2=dict(title="GPIO[3:0]", range=[-1, 16],
                            tickvals=[0, 4, 8, 12, 15], domain=[0.0, 0.48],
                            showgrid=True, anchor="x2"),
                height=460, plot_bgcolor="white",
                legend=dict(orientation="h", y=1.16, x=0.0),
                margin=dict(l=70, r=20, t=70, b=48),
            ),
        )

    def _build_button_wave(self):
        traces = [
            go.Scatter(x=[], y=[], mode="lines", name="BTN[%d] 按下" % i,
                       line=dict(color=BTN_COLORS[i], width=2), xaxis="x", yaxis="y")
            for i in range(4)
        ]
        traces.append(
            go.Scatter(x=[], y=[], mode="lines", name="axi_gpio_0[3:0] 值",
                       line=dict(color=C_TEXT, width=2.4), xaxis="x2", yaxis="y2")
        )
        traces.append(
            go.Scatter(x=[], y=[], mode="markers", name="变化点",
                       marker=dict(color="#e74c3c", size=7, symbol="circle"),
                       showlegend=False, xaxis="x2", yaxis="y2")
        )
        self.fig_btn_wave = go.FigureWidget(
            data=traces,
            layout=go.Layout(
                title="axi_gpio_0 中断响应波形（PL 中断触发，仅变化时追加）",
                xaxis=dict(title="", range=[0, self.window_sec * 1000],
                           showgrid=True, domain=[0.0, 0.58], showticklabels=False),
                yaxis=dict(title="按下=1", range=[-0.15, 1.15], tickvals=[0, 1],
                           domain=[0.60, 1.0], showgrid=True),
                xaxis2=dict(title="相对时间 (ms)", range=[0, self.window_sec * 1000],
                            showgrid=True, domain=[0.0, 0.58], anchor="y2"),
                yaxis2=dict(title="btns[3:0]", range=[-1, 16],
                            tickvals=[0, 4, 8, 12, 15], domain=[0.0, 0.48],
                            showgrid=True, anchor="x2"),
                height=460, plot_bgcolor="white",
                legend=dict(orientation="h", y=1.16, x=0.0),
                margin=dict(l=70, r=20, t=70, b=48),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # 刷新
    # ══════════════════════════════════════════════════════════════
    def update_button_panel(self, s):
        """刷新按键状态卡。``s`` 为按键快照字典。"""
        p = s["pressed"]
        with self.fig_btn_panel.batch_update():
            self.fig_btn_panel.data[0].marker.color = [
                "rgba(231,76,60,0.35)" if x else "rgba(231,76,60,0)" for x in p]
            self.fig_btn_panel.data[1].marker.color = [
                C_BTN_ON if x else C_BTN_OFF for x in p]
            self.fig_btn_panel.data[1].text = ["按下" if x else "弹起" for x in p]
            self.fig_btn_panel.data[1].textfont.color = [
                "white" if x else C_TEXT for x in p]
            self.fig_btn_panel.layout.title.text = (
                "4 路按键实时状态（中断驱动）  btns=%s  raw=0x%08x  "
                "irq#%d  变化 %d 次"
                % (format(s["value"], "04b"), s["raw"], s["irq_count"], s["change_count"]))

    def update_button_wave(self, s):
        """刷新按键阶梯波形。"""
        now_ms = max(s["last_change_ms"],
                     (time.monotonic() - self.driver.buttons.t0) * 1000.0)
        events = s["events"]
        x_val, y_val = build_step_xy(events, now_ms, bit=None)
        x_range = [max(0.0, now_ms - self.window_sec * 1000.0),
                   max(self.window_sec * 1000.0, now_ms)]
        with self.fig_btn_wave.batch_update():
            for i in range(4):
                xb, yb = build_step_xy(events, now_ms, bit=i)
                self.fig_btn_wave.data[i].x = xb
                self.fig_btn_wave.data[i].y = yb
            self.fig_btn_wave.data[4].x = x_val
            self.fig_btn_wave.data[4].y = y_val
            self.fig_btn_wave.data[5].x = [t for t, _ in events]
            self.fig_btn_wave.data[5].y = [v for _, v in events]
            self.fig_btn_wave.layout.xaxis.range = x_range
            self.fig_btn_wave.layout.xaxis2.range = x_range
            self.fig_btn_wave.layout.title.text = (
                "axi_gpio_0 中断响应波形  irq#%d  变化 %d 次  当前值=%s"
                % (s["irq_count"], s["change_count"], format(s["value"], "04b")))

    def update_led_panel(self, s):
        """刷新 LED 状态卡。``s`` 为 LED 快照字典。"""
        on = s["on"]              # 1=点亮 -> 黄光晕；0=熄灭 -> 灰
        with self.fig_led_panel.batch_update():
            self.fig_led_panel.data[0].marker.color = [
                "rgba(241,196,15,0.38)" if x else "rgba(241,196,15,0)" for x in on]
            self.fig_led_panel.data[1].marker.color = [
                C_LED_ON if x else C_LED_OFF for x in on]
            self.fig_led_panel.data[1].text = ["亮" if x else "灭" for x in on]
            self.fig_led_panel.data[1].textfont.color = [
                C_TEXT if x else C_MUTED for x in on]
            self.fig_led_panel.layout.title.text = (
                "4 路物理 LED 实时状态  GPIO[3:0]=%s  GPIO_DATA=0x%08x  写入 %d 次"
                % (format(s["value"], "04b"), s["hw"], s["write_count"]))

    def update_led_wave(self, s):
        """刷新 LED 阶梯波形。"""
        now_ms = max((t for t, _ in s["events"]), default=0.0)
        now_ms = max(now_ms, (time.monotonic() - s["t0"]) * 1000.0)
        events = s["events"]
        x_val, y_val = build_step_xy(events, now_ms, bit=None)
        x_range = [max(0.0, now_ms - self.window_sec * 1000.0),
                   max(self.window_sec * 1000.0, now_ms)]
        with self.fig_led_wave.batch_update():
            for i in range(4):
                xb, yb = build_step_xy(events, now_ms, bit=i)   # 硬件位：1=亮, 0=灭
                self.fig_led_wave.data[i].x = xb
                self.fig_led_wave.data[i].y = yb
            self.fig_led_wave.data[4].x = x_val
            self.fig_led_wave.data[4].y = y_val
            self.fig_led_wave.data[5].x = [t for t, _ in events]
            self.fig_led_wave.data[5].y = [v for _, v in events]
            self.fig_led_wave.layout.xaxis.range = x_range
            self.fig_led_wave.layout.xaxis2.range = x_range
            self.fig_led_wave.layout.title.text = (
                "axi_gpio_1 LED 波形（1=亮/0=灭）  变化 %d 次  当前 GPIO[3:0]=%s"
                % (len(events), format(s["value"], "04b")))

    def update_status_bar(self):
        """刷新 HTML 状态栏。"""
        st = self.driver.status()
        self.status.value = (
            "<b>axi_gpio_1 @ 0x%08x</b> &nbsp; GPIO_DATA=0x%s &nbsp; "
            "GPIO[3:0]=%s &nbsp; 高电平点亮 &nbsp; 写次数=%d &nbsp; "
            "闪烁中=%s &nbsp; irq#%d"
            % (self.driver.led_base, st["led_data"], st["led_value"],
               st["write_count"], st["blinking"] or "无", st["irq_count"]))

    # ══════════════════════════════════════════════════════════════
    # 控件回调
    # ══════════════════════════════════════════════════════════════
    def _on_led_toggle(self, idx, change):
        """ToggleButton 点击 → 驱动层写硬件。"""
        if self._syncing:
            return
        self.driver.set_led(idx, bool(change["new"]))

    def _on_blink_all(self, _=None):
        """「全部闪烁」：4 路同时按 50 ms 节奏闪烁。"""
        for i in range(4):
            self.driver.blink_led(i)

    def _on_button_event(self, payload):
        """驱动层按键事件回调（主线程）。"""
        self.update_button_panel(payload)
        self.update_button_wave(payload)

    def _on_led_event(self, payload):
        """驱动层 LED 事件回调（主线程）。"""
        self.update_led_panel(payload)

    # ══════════════════════════════════════════════════════════════
    # 同步与显示循环
    # ══════════════════════════════════════════════════════════════
    _syncing = False

    def sync(self):
        """用驱动层当前状态刷新全部界面元素（初始化/恢复时调用）。"""
        self._syncing = True
        try:
            ls = self.driver.led.snapshot()
            for i, btn in enumerate(self.led_buttons):
                bit = ls["bits"][i]
                btn.value = bool(bit)
                btn.description = "LED%d %s(%d)" % (i, "亮" if bit else "灭", bit)
                btn.button_style = "" if bit else "primary"
            bs = self.driver.buttons.snapshot()
            self.update_button_panel(bs)
            self.update_button_wave(bs)
            self.update_led_panel(ls)
            self.update_led_wave(ls)
            self.update_status_bar()
        finally:
            self._syncing = False

    async def display_loop(self):
        """按驱动层版本号节流刷新 LED 界面（主事件循环，comm 更新可靠）。"""
        last_version = -1
        last_btn_change = -1
        while True:
            ls = self.driver.led.snapshot()
            bs = self.driver.buttons.snapshot()
            if ls["version"] != last_version:
                last_version = ls["version"]
                try:
                    self._syncing = True
                    for i, btn in enumerate(self.led_buttons):
                        bit = ls["bits"][i]
                        btn.value = bool(bit)
                        btn.description = "LED%d %s(%d)" % (i, "亮" if bit else "灭", bit)
                        btn.button_style = "" if bit else "primary"
                    self._syncing = False
                    self.update_led_panel(ls)
                    self.update_led_wave(ls)
                    self.update_status_bar()
                except Exception as exc:
                    print("[前面板] LED 刷新异常:", exc)
            if bs["change_count"] != last_btn_change:
                last_btn_change = bs["change_count"]
                try:
                    self.update_button_panel(bs)
                    self.update_button_wave(bs)
                except Exception as exc:
                    print("[前面板] 按键刷新异常:", exc)
            await asyncio.sleep(0.02)

    def start(self):
        """启动显示循环并同步初始状态。"""
        self.sync()
        if self._display_task is None or self._display_task.done():
            self._display_task = asyncio.ensure_future(self.display_loop())
        return self._display_task

    def stop(self):
        """停止显示循环。"""
        if self._display_task is not None:
            self._display_task.cancel()
            self._display_task = None

    # ══════════════════════════════════════════════════════════════
    # 展示
    # ══════════════════════════════════════════════════════════════
    def show(self):
        """显式 display 所有组件以建立前端 comm。"""
        display(self.led_box)
        display(self.fig_btn_panel)
        display(self.fig_led_panel)
        display(self.fig_led_wave)
        display(self.fig_btn_wave)
