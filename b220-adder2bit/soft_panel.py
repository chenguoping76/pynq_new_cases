# -*- coding: utf-8 -*-
"""soft_panel.py —— 纯软件 2 位加法器的前面板（ipywidgets + plotly）

只消费 ``soft_adder.SoftAdder`` 的数据，**不持有任何逻辑**，不访问硬件。

界面构成
--------
1. **输入区**：A、B 各用 2 个 ``ToggleButton``（0/1）+ 十六进制/十进制读数
2. **输出区**：`sum[2:0]` 的 3 位二进制指示（黄/灰）+ 十进制读数
3. **控制区**：自动时钟开关、时钟周期滑块、单步打拍、复位
4. **plotly 图形**：
   * 真值表热力图（4×4），当前 (A,B) 行高亮
   * 时序波形图：clk / A[1:0] / B[1:0] / sum[2:0] 四条轨迹（阶梯波）
   * "输入变化 → 等待上升沿 → 输出更新"的时序对照标注

显示刷新策略
------------
与硬件案例同样的纪律：驱动层只更新状态，**UI 一律在 Jupyter 主事件循环刷新**，
按 ``version`` 变化节流合并，避免高频时钟下刷爆前端。
"""

from __future__ import annotations

import asyncio
import time

import ipywidgets as widgets
import plotly.graph_objects as go
from IPython.display import display

try:                       # 位宽常量来自驱动层（避免循环导入时的硬失败）
    from soft_adder import A_WIDTH, B_WIDTH, SUM_WIDTH
except ImportError:        # pragma: no cover
    A_WIDTH, B_WIDTH, SUM_WIDTH = 2, 2, 3

C_ON = "#f1c40f"        # 高/1
C_OFF = "#dfe6e9"       # 低/0
C_TEXT = "#2c3e50"
C_MUTED = "#7f8c8d"
C_CLK = "#e74c3c"
C_A = "#3498db"
C_B = "#2ecc71"
C_SUM = "#9b59b6"

SUM_BITS = 3            # sum[2:0]


class SoftAdderPanel:
    """纯软件 2 位加法器前面板。"""

    def __init__(self, adder, window_ms=3000.0):
        self.adder = adder
        self.window_ms = window_ms
        self._display_task = None
        self._last_version = -1

        self._build_controls()
        self._build_truth_table()
        self._build_wave()
        self.refresh()

        # 订阅驱动层变化（回调在触发线程里，只做标记，不做 UI 操作）
        try:
            self.adder.on_change(self._on_change)
        except AttributeError:
            pass

    # ══════════════════════════════════════════════════════════════
    # 控件
    # ══════════════════════════════════════════════════════════════
    def _build_controls(self):
        # ── A / B 输入按钮 ──
        self.a_buttons = []
        for i in range(2):
            btn = widgets.ToggleButton(value=False, description="A%d = 0" % i,
                                       button_style="",
                                       layout=widgets.Layout(width="92px", height="38px"))
            btn.observe(lambda ch, idx=i: self._on_input_change("a", idx, ch),
                        names="value")
            self.a_buttons.append(btn)

        self.b_buttons = []
        for i in range(2):
            btn = widgets.ToggleButton(value=False, description="B%d = 0" % i,
                                       button_style="",
                                       layout=widgets.Layout(width="92px", height="38px"))
            btn.observe(lambda ch, idx=i: self._on_input_change("b", idx, ch),
                        names="value")
            self.b_buttons.append(btn)

        self.a_readout = widgets.HTML(value="", layout=widgets.Layout(margin="2px 0 0 0"))
        self.b_readout = widgets.HTML(value="", layout=widgets.Layout(margin="2px 0 0 0"))

        # ── 输出指示 ──
        self.sum_leds = []
        for i in range(SUM_BITS):
            self.sum_leds.append(widgets.HTML(
                value="<span style='font-size:22px;color:%s'>●</span>" % C_MUTED,
                layout=widgets.Layout(width="34px")))

        self.sum_readout = widgets.HTML(value="", layout=widgets.Layout(margin="2px 0 0 0"))

        # ── 控制 ──
        self.clk_switch = widgets.ToggleButton(
            value=False, description="自动时钟", button_style="",
            tooltip="开启后由后台线程产生 clk 波形（上升沿触发加法）",
            layout=widgets.Layout(width="120px", height="38px"))
        self.clk_switch.observe(self._on_clk_switch, names="value")

        self.period_slider = widgets.IntSlider(
            value=int(self.adder.half_period_ms), min=5, max=500, step=5,
            description="半周期(ms)", continuous_update=False,
            layout=widgets.Layout(width="320px"))
        self.period_slider.observe(self._on_period, names="value")

        self.step_btn = widgets.Button(description="单步打拍", button_style="info",
                                       tooltip="产生一个完整 clk 脉冲：上升沿完成一次 A+B",
                                       layout=widgets.Layout(width="120px", height="38px"))
        self.step_btn.on_click(lambda _: self.adder.manual_tick())

        self.reset_btn = widgets.Button(description="复位 sum", button_style="warning",
                                        layout=widgets.Layout(width="110px", height="38px"))
        self.reset_btn.on_click(lambda _: self.adder.reset())

        self.status = widgets.HTML(value="", layout=widgets.Layout(margin="8px 0 0 0"))

        self.box = widgets.VBox([
            widgets.HBox([
                widgets.VBox([widgets.HTML("<b>A[1:0]</b>"), widgets.HBox(self.a_buttons),
                              self.a_readout]),
                widgets.VBox([widgets.HTML("<b>B[1:0]</b>"), widgets.HBox(self.b_buttons),
                              self.b_readout]),
                widgets.VBox([widgets.HTML("<b>sum[2:0]</b>"), widgets.HBox(self.sum_leds),
                              self.sum_readout]),
            ]),
            widgets.HBox([self.clk_switch, self.period_slider, self.step_btn, self.reset_btn]),
            self.status,
        ])

    # ══════════════════════════════════════════════════════════════
    # plotly：真值表热力图
    # ══════════════════════════════════════════════════════════════
    def _build_truth_table(self):
        tt = self.adder.truth_table()
        n_a = 1 << A_WIDTH          # A 的取值个数（[1:0] -> 4）
        n_b = 1 << B_WIDTH          # B 的取值个数（[1:0] -> 4）
        max_sum = (n_a - 1) + (n_b - 1)

        z = [[None] * n_b for _ in range(n_a)]
        text = [["" for _ in range(n_b)] for _ in range(n_a)]
        for a, b, s in tt:
            z[a][b] = s
            text[a][b] = "%d" % s

        self.fig_truth = go.FigureWidget(
            data=[go.Heatmap(
                z=z,
                x=["B=%d" % i for i in range(n_b)],
                y=["A=%d" % i for i in range(n_a)],
                colorscale=[[0, "#e8f6f3"], [1, "#f9e79f"]],
                zmin=0, zmax=max_sum, showscale=False,
                text=text, texttemplate="%{text}",
                textfont=dict(size=17, color=C_TEXT),
                hovertemplate="A=%{y}  B=%{x}<br>sum=%{z}<extra></extra>",
            )],
            layout=go.Layout(
                title="真值表：sum = A + B（行 A，列 B）",
                xaxis=dict(side="top", title="B[%d:0]" % (B_WIDTH - 1), showgrid=False),
                yaxis=dict(title="A[%d:0]" % (A_WIDTH - 1), showgrid=False,
                           autorange="reversed"),
                height=330, plot_bgcolor="white",
                margin=dict(l=70, r=20, t=60, b=50),
                annotations=[],
            ),
        )
        # 高亮当前 (A,B) 所在单元格
        # 注意：必须通过 layout.annotations[0] 修改；直接改本地 dict 不会同步到图形
        self.fig_truth.layout.annotations = [dict(
            x=0.5, y=0.5, xref="x", yref="y", text="", showarrow=False,
            font=dict(size=15, color="#ffffff"), bgcolor="rgba(52,152,219,0.85)",
            bordercolor=C_TEXT, borderwidth=2, borderpad=3,
        )]

    # ══════════════════════════════════════════════════════════════
    # plotly：时序波形
    # ══════════════════════════════════════════════════════════════
    def _build_wave(self):
        traces = [
            go.Scatter(x=[], y=[], mode="lines", name="clk",
                       line=dict(color=C_CLK, width=2), xaxis="x", yaxis="y"),
            go.Scatter(x=[], y=[], mode="lines", name="A[1:0]",
                       line=dict(color=C_A, width=2.2, shape="hv"),
                       xaxis="x", yaxis="y2"),
            go.Scatter(x=[], y=[], mode="lines", name="B[1:0]",
                       line=dict(color=C_B, width=2.2, shape="hv"),
                       xaxis="x", yaxis="y3"),
            go.Scatter(x=[], y=[], mode="lines", name="sum[2:0]",
                       line=dict(color=C_SUM, width=2.4, shape="hv"),
                       xaxis="x", yaxis="y4"),
            go.Scatter(x=[], y=[], mode="markers", name="上升沿(计算点)",
                       marker=dict(color=C_CLK, size=8, symbol="triangle-up"),
                       showlegend=False, xaxis="x", yaxis="y5"),
        ]
        self.fig_wave = go.FigureWidget(
            data=traces,
            layout=go.Layout(
                title="时序波形：sum 只在 clk 上升沿更新",
                xaxis=dict(title="时间 (ms)", range=[0, self.window_ms], showgrid=True,
                           domain=[0.0, 1.0]),
                yaxis=dict(title="clk", range=[-0.3, 1.3], tickvals=[0, 1],
                           domain=[0.80, 1.00], showgrid=True),
                yaxis2=dict(title="A", range=[-0.3, 3.3], tickvals=[0, 1, 2, 3],
                            domain=[0.56, 0.76], showgrid=True),
                yaxis3=dict(title="B", range=[-0.3, 3.3], tickvals=[0, 1, 2, 3],
                            domain=[0.34, 0.54], showgrid=True),
                yaxis4=dict(title="sum", range=[-0.5, 7.5], tickvals=[0, 2, 4, 6],
                            domain=[0.10, 0.30], showgrid=True),
                yaxis5=dict(range=[-0.3, 1.3], visible=False, domain=[0.80, 1.00]),
                height=520, plot_bgcolor="white",
                legend=dict(orientation="h", y=1.13, x=0.0),
                margin=dict(l=70, r=20, t=76, b=48),
            ),
        )

    # ══════════════════════════════════════════════════════════════
    # 回调
    # ══════════════════════════════════════════════════════════════
    def _on_input_change(self, which, idx, change):
        """输入按钮变化 -> 写驱动层。"""
        if self._syncing:
            return
        bit = 1 if change["new"] else 0
        cur = self.adder.a if which == "a" else self.adder.b
        new = (cur & ~(1 << idx)) | (bit << idx)
        if which == "a":
            self.adder.set_a(new)
        else:
            self.adder.set_b(new)
        self.refresh()

    def _on_clk_switch(self, change):
        if self._syncing:
            return
        if change["new"]:
            self.adder.start_clock()
        else:
            self.adder.stop_clock()
        self.refresh()

    def _on_period(self, change):
        self.adder.set_half_period(change["new"])
        self.refresh()

    def _on_change(self, payload):
        """驱动层回调：只标记版本号，UI 由显示循环统一刷新。"""
        self._dirty = True

    _syncing = False
    _dirty = False

    # ══════════════════════════════════════════════════════════════
    # 刷新
    # ══════════════════════════════════════════════════════════════
    def refresh(self):
        """按当前驱动层状态刷新全部界面元素。"""
        s = self.adder.snapshot()
        self._syncing = True
        try:
            # 输入按钮
            for i, btn in enumerate(self.a_buttons):
                bit = (s["a"] >> i) & 1
                btn.value = bool(bit)
                btn.description = "A%d = %d" % (i, bit)
                btn.button_style = "info" if bit else ""
            for i, btn in enumerate(self.b_buttons):
                bit = (s["b"] >> i) & 1
                btn.value = bool(bit)
                btn.description = "B%d = %d" % (i, bit)
                btn.button_style = "success" if bit else ""

            self.a_readout.value = "A = %d (2'b%s)" % (s["a"], format(s["a"], "02b"))
            self.b_readout.value = "B = %d (2'b%s)" % (s["b"], format(s["b"], "02b"))

            # 输出指示
            for i in range(SUM_BITS):
                bit = (s["sum"] >> i) & 1
                self.sum_leds[i].value = (
                    "<span style='font-size:22px;color:%s'>●</span>"
                    % (C_ON if bit else "#cfd8dc"))
            self.sum_readout.value = "sum = %d (3'b%s)" % (s["sum"], format(s["sum"], "03b"))

            # 真值表高亮：直接改 layout.annotations[0]（改本地 dict 不会同步到图形）
            mk = self.fig_truth.layout.annotations[0]
            mk.x = s["b"] + 0.5
            mk.y = s["a"] + 0.5
            mk.text = "%d" % s["sum"]

            # 状态栏
            pending_tag = ("<span style='color:#e67e22'>有未采样的输入变化</span>"
                           if s["pending"] else "输入已同步")
            self.status.value = (
                "clk=<b>%s</b> &nbsp; 周期=%d ms（上升沿间隔 %d ms） &nbsp; "
                "上升沿计数=<b>%d</b> &nbsp; 期望 A+B=<b>%d</b> &nbsp; %s"
                % ("1" if s["clk"] else "0", s["half_period_ms"],
                   int(2 * s["half_period_ms"]), s["cycle"], s["expected"], pending_tag))

            self._update_wave(s)
        finally:
            self._syncing = False
        return s

    def _update_wave(self, s):
        """由轨迹生成阶梯波并刷新波形图。"""
        trace = s["trace"]
        now_ms = max((t for t, *_ in trace), default=0.0)

        def steps(pick):
            """由 (t, clk, a, b, sum) 轨迹生成阶梯波 x/y。"""
            xs, ys = [], []
            for t, clk, a, b, sm in trace:
                v = pick(clk, a, b, sm)
                if xs and xs[-1][1] == v and xs[-1][0] != t:
                    xs[-1] = (t, v)
                else:
                    xs.append((t, v))
            return [p[0] for p in xs], [p[1] for p in xs]

        cx, cy = steps(lambda c, a, b, s: c)
        ax, ay = steps(lambda c, a, b, s: a)
        bx, by = steps(lambda c, a, b, s: b)
        sx, sy = steps(lambda c, a, b, s: s)

        with self.fig_wave.batch_update():
            self.fig_wave.data[0].x, self.fig_wave.data[0].y = cx, cy
            self.fig_wave.data[1].x, self.fig_wave.data[1].y = ax, ay
            self.fig_wave.data[2].x, self.fig_wave.data[2].y = bx, by
            self.fig_wave.data[3].x, self.fig_wave.data[3].y = sx, sy
            self.fig_wave.data[4].x = [t for t, *_ in s["rises"]]
            self.fig_wave.data[4].y = [1] * len(s["rises"])
            lo = max(0.0, now_ms - self.window_ms)
            hi = max(self.window_ms, now_ms)
            self.fig_wave.layout.xaxis.range = [lo, hi]
            self.fig_wave.layout.title.text = (
                "时序波形：sum 只在 clk 上升沿更新  上升沿 %d 次  "
                "当前 A=%d B=%d sum=%d" % (s["cycle"], s["a"], s["b"], s["sum"]))

    # ══════════════════════════════════════════════════════════════
    # 显示循环
    # ══════════════════════════════════════════════════════════════
    async def display_loop(self):
        """按 version 变化节流刷新（主事件循环，comm 更新可靠）。"""
        last = -1
        while True:
            s = self.adder.snapshot()
            if s["version"] != last or self._dirty:
                last = s["version"]
                self._dirty = False
                try:
                    self.refresh()
                except Exception as exc:
                    print("[前面板] 刷新异常:", exc)
            await asyncio.sleep(0.05)

    def start(self):
        """启动显示循环。"""
        self.refresh()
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
        """显式 display 建立前端 comm。"""
        display(self.box)
        display(self.fig_truth)
        display(self.fig_wave)
