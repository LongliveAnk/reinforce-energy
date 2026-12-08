from __future__ import annotations

from collections import deque
import json
import math
import os
from pathlib import Path
import sys
import time

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QEasingCurve, QPointF, QPropertyAnimation, QRectF, Qt, QUrl, QSignalBlocker
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QFont, QPainter, QPen, QPicture
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QMainWindow, QPushButton, QSlider, QToolButton,
    QVBoxLayout, QScrollArea, QTabWidget, QWidget, QSizePolicy,
)

from engine import ENERGY_LEVELS, ModelConfig, Metrics, app_data_dir, breakout_estimate
from okx_worker import OkxWorker

SYMBOLS = {"BTC": "BTC-USDT-SWAP", "ETH": "ETH-USDT-SWAP", "SOL": "SOL-USDT-SWAP"}
SCORE_AVERAGE_WINDOW = 10


class SmoothScrollArea(QScrollArea):
    """A compact, web-like vertical scroller with animated wheel movement."""

    def __init__(self) -> None:
        super().__init__()
        self._scroll_animation = QPropertyAnimation(self.verticalScrollBar(), b"value", self)
        self._scroll_animation.setDuration(150)
        self._scroll_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.verticalScrollBar().setSingleStep(24)
        self.setStyleSheet("""
            QScrollArea { background:#101416; border:0; }
            QScrollBar:vertical { background:transparent; width:8px; margin:3px 2px 3px 1px; }
            QScrollBar::handle:vertical { background:#4a575b; min-height:28px; border-radius:4px; }
            QScrollBar::handle:vertical:hover { background:#89989a; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; border:0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
        """)

    def wheelEvent(self, event) -> None:
        delta = event.pixelDelta().y()
        if not delta:
            delta = int(event.angleDelta().y() * 0.65)
        if not delta:
            super().wheelEvent(event)
            return
        bar = self.verticalScrollBar()
        target = max(bar.minimum(), min(bar.maximum(), bar.value() - delta))
        self._scroll_animation.stop()
        self._scroll_animation.setStartValue(bar.value())
        self._scroll_animation.setEndValue(target)
        self._scroll_animation.start()
        event.accept()


def shown(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "N/A"
    return f"{value:,.{digits}f}{suffix}"


def trailing_mean(values: deque[float], window: int = SCORE_AVERAGE_WINDOW) -> float | None:
    """Causal moving average; require a full, uninterrupted valid window."""
    if len(values) < window:
        return None
    recent = list(values)[-window:]
    if any(not math.isfinite(value) for value in recent):
        return None
    return sum(recent) / window


class ScoreCard(QFrame):
    def __init__(self, title: str, color: str) -> None:
        super().__init__()
        self.setObjectName("scoreCard")
        self.setStyleSheet(f"QFrame#scoreCard {{ background:#171c20; border:1px solid #30383d; border-radius:12px; }} QLabel#score {{ color:{color}; font-size:34px; font-weight:700; }} QLabel#energy {{ color:{color}; font-size:16px; font-weight:600; }}")
        layout = QVBoxLayout(self)
        self.title = QLabel(title); self.title.setObjectName("muted")
        self.score = QLabel("N/A"); self.score.setObjectName("score")
        self.average = QLabel("均值（10点）：N/A"); self.average.setObjectName("muted")
        self.energy = QLabel("势能  N/A"); self.energy.setObjectName("energy")
        layout.addWidget(self.title); layout.addWidget(self.score); layout.addWidget(self.average); layout.addWidget(self.energy)

    def update_score(self, score: float | None, energy: float | None, average: float | None) -> None:
        self.score.setText("N/A" if score is None else f"{score:.1f}")
        self.average.setText("均值（10点）：N/A" if average is None else f"均值（10点）：{average:.1f}")
        self.energy.setText("势能  N/A" if energy is None else f"势能  {energy:.3f}")


class CandlestickItem(pg.GraphicsObject):
    def __init__(self) -> None:
        super().__init__()
        self.picture = QPicture()

    def set_candles(self, candles: list[dict[str, float]]) -> None:
        self.prepareGeometryChange()
        picture = QPicture()
        painter = QPainter(picture)
        width = 0.64
        for index, candle in enumerate(candles):
            up = candle["close"] >= candle["open"]
            color = QColor("#39b997" if up else "#e57868")
            painter.setPen(QPen(color, 1.0))
            painter.drawLine(QPointF(index, candle["low"]), QPointF(index, candle["high"]))
            painter.setBrush(QBrush(color))
            bottom = min(candle["open"], candle["close"])
            height = max(abs(candle["close"] - candle["open"]), candle["close"] * 0.00001)
            painter.drawRect(QRectF(index - width / 2, bottom, width, height))
        painter.end()
        self.picture = picture
        self.update()

    def paint(self, painter, *args) -> None:
        painter.drawPicture(0, 0, self.picture)

    def boundingRect(self):
        return self.picture.boundingRect()


class DragLabel(QLabel):
    def __init__(self, text: str, window: QMainWindow) -> None:
        super().__init__(text)
        self.window = window
        self.offset = None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.offset = event.globalPosition().toPoint() - self.window.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton and self.offset is not None:
            self.window.move(event.globalPosition().toPoint() - self.offset)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("REINFORCE ENERGY · 雷弗势能监测器")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.resize(460, 780)
        self.setMinimumSize(380, 420)
        self.setStyleSheet("""
            QMainWindow, QWidget { background:#101416; color:#e8e5dd; font-family:'Segoe UI','Microsoft YaHei UI'; font-size:13px; }
            QLabel#muted { color:#8c9698; } QLabel#title { color:#d6b878; font-size:19px; font-weight:700; }
            QLabel#price { font-size:27px; font-weight:600; color:#f0eee8; }
            QLabel#status { color:#92b9a1; } QLabel#warning { color:#d5ae67; font-size:11px; }
            QComboBox, QDoubleSpinBox { background:#1b2225; border:1px solid #394347; border-radius:6px; padding:6px 8px; min-width:76px; }
            QPushButton, QToolButton { background:#232a2d; border:1px solid #3d474a; border-radius:7px; padding:7px 11px; }
            QPushButton:hover, QToolButton:hover { background:#30393b; }
            QCheckBox { spacing:6px; } QSlider::groove:horizontal {height:4px;background:#394347;} QSlider::handle:horizontal {background:#d6b878;width:13px;margin:-5px 0;border-radius:6px;}
            QFrame#metricPanel { background:#171c20; border:1px solid #30383d; border-radius:10px; }
        """)
        self.worker: OkxWorker | None = None
        self.config = self._load_config()
        self.chart_x: deque[float] = deque(maxlen=600)
        self.chart_long: deque[float] = deque(maxlen=600)
        self.chart_short: deque[float] = deque(maxlen=600)
        self.chart_long_mean: deque[float] = deque(maxlen=600)
        self.chart_short_mean: deque[float] = deque(maxlen=600)
        self.started_at = time.time()

        root = QWidget(); self.setCentralWidget(root)
        shell = QVBoxLayout(root); shell.setContentsMargins(0, 0, 0, 0); shell.setSpacing(0)
        self.page_scroll = SmoothScrollArea()
        self.page_content = QWidget(); self.page_content.setMinimumWidth(0)
        self.page_content.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.page_scroll.setWidget(self.page_content)
        shell.addWidget(self.page_scroll, 1)
        layout = QVBoxLayout(self.page_content); layout.setContentsMargins(12, 10, 12, 10); layout.setSpacing(8)
        top = QHBoxLayout()
        brand = DragLabel("REINFORCE ENERGY", self); brand.setObjectName("title")
        brand.setToolTip("雷弗势能监测器 · 拖动这里移动窗口")
        top.addWidget(brand); top.addStretch()
        self.symbol = QComboBox(); self.symbol.addItems(SYMBOLS.keys()); self.symbol.currentTextChanged.connect(self._switch_symbol)
        self.symbol.setMaximumWidth(78); top.addWidget(self.symbol)
        self.pin = QCheckBox("置顶"); self.pin.setChecked(True); self.pin.toggled.connect(self._set_topmost); top.addWidget(self.pin)
        controls = QHBoxLayout()
        self.startup = QCheckBox("开机启动"); self.startup.setChecked(self._autostart_enabled()); self.startup.toggled.connect(self._set_autostart); controls.addWidget(self.startup)
        self.opacity = QSlider(Qt.Orientation.Horizontal); self.opacity.setToolTip("浮窗透明度"); self.opacity.setRange(65, 100); self.opacity.setValue(94); self.opacity.setFixedWidth(52); self.opacity.valueChanged.connect(lambda v: self.setWindowOpacity(v / 100))
        controls.addWidget(self.opacity); controls.addStretch()
        minimize_button = QPushButton("—"); minimize_button.setFixedSize(26, 26); minimize_button.clicked.connect(self.showMinimized); top.addWidget(minimize_button)
        close_button = QPushButton("×"); close_button.setFixedSize(26, 26); close_button.clicked.connect(self.close); top.addWidget(close_button)
        layout.addLayout(top)
        layout.addLayout(controls)

        headline = QHBoxLayout()
        pricebox = QVBoxLayout(); pricebox.setSpacing(2)
        self.price = QLabel("N/A"); self.price.setObjectName("price")
        self.instrument_label = QLabel(SYMBOLS["BTC"]); self.instrument_label.setObjectName("muted")
        pricebox.addWidget(self.price); pricebox.addWidget(self.instrument_label)
        headline.addLayout(pricebox); headline.addStretch()
        self.cg_button = QToolButton(); self.cg_button.setText("CG \u2197")
        self.cg_button.setToolTip("\u5728\u6d4f\u89c8\u5668\u4e2d\u6253\u5f00\u5f53\u524d\u5e01\u79cd\u7684 CoinGlass \u6e05\u7b97\u5730\u56fe")
        self.cg_button.setFixedWidth(48); self.cg_button.clicked.connect(self._open_coinglass); headline.addWidget(self.cg_button)
        self.connection = QLabel("连接中…"); self.connection.setObjectName("status"); headline.addWidget(self.connection)
        layout.addLayout(headline)
        self.connection_detail = QLabel(""); self.connection_detail.setObjectName("warning"); self.connection_detail.setWordWrap(True); layout.addWidget(self.connection_detail)

        trend_row = QHBoxLayout(); trend_row.setSpacing(5)
        self.trend_values: dict[str, QLabel] = {}
        trend_titles = (("1W", "巨趋势 · 周线"), ("1D", "大趋势 · 日线"), ("4H", "中趋势 · 4小时"), ("15m", "小趋势 · 15分钟"))
        for frame, title_text in trend_titles:
            cell = QFrame(); cell.setObjectName("metricPanel")
            cell_layout = QVBoxLayout(cell); cell_layout.setContentsMargins(6, 4, 6, 4); cell_layout.setSpacing(1)
            title = QLabel(title_text); title.setObjectName("muted"); title.setWordWrap(True); title.setStyleSheet("font-size:10px")
            value = QLabel("N/A"); value.setAlignment(Qt.AlignmentFlag.AlignCenter); value.setStyleSheet("font-size:14px; font-weight:700; color:#8c9698")
            cell_layout.addWidget(title); cell_layout.addWidget(value)
            trend_row.addWidget(cell); self.trend_values[frame] = value
        layout.addLayout(trend_row)

        cards = QHBoxLayout(); self.long_card = ScoreCard("多头势能 · 实验评分", "#7ec9a3"); self.short_card = ScoreCard("空头势能 · 实验评分", "#e58c78")
        cards.addWidget(self.long_card); cards.addWidget(self.short_card); layout.addLayout(cards)
        tier_grid = QGridLayout(); tier_grid.setHorizontalSpacing(6); tier_grid.setVerticalSpacing(1)
        self.tier_markers: list[QLabel] = []
        self.energy_levels = ENERGY_LEVELS
        tier_colors = ("#46515a", "#4e6067", "#596f73", "#657e82", "#788a83", "#8c947e", "#9e9670", "#a39465", "#718a74", "#31a889")
        for i, (level, color) in enumerate(zip(self.energy_levels, tier_colors)):
            marker = QLabel(""); marker.setAlignment(Qt.AlignmentFlag.AlignCenter); marker.setStyleSheet("color:#f0eee8; font-size:9px; font-weight:700;")
            bar = QFrame(); bar.setFixedHeight(12); bar.setStyleSheet(f"background:{color}; border-radius:4px;")
            caption = QLabel(f"{level:.3f}"); caption.setAlignment(Qt.AlignmentFlag.AlignCenter); caption.setStyleSheet("font-size:9px; color:#d7d8d6;")
            tier_grid.addWidget(marker, 0, i); tier_grid.addWidget(bar, 1, i); tier_grid.addWidget(caption, 2, i)
            self.tier_markers.append(marker)
        layout.addLayout(tier_grid)

        factor_panel = QFrame(); factor_panel.setObjectName("metricPanel"); factor_grid = QGridLayout(factor_panel); factor_grid.setContentsMargins(10, 6, 10, 6); factor_grid.setHorizontalSpacing(12); factor_grid.setVerticalSpacing(3)
        self.factor_values: dict[str, QLabel] = {}
        factor_names = ("OFI / D · 1秒", "CVD · 5分钟", "买卖一档差", "OI · 合约量", "ATR(14) · 1m", "RVOL(20) · 1m")
        for i, name in enumerate(factor_names):
            col = (i % 2) * 2; row = i // 2
            title = QLabel(name); title.setObjectName("muted")
            value = QLabel("N/A"); self.factor_values[name] = value
            factor_grid.addWidget(title, row * 2, col); factor_grid.addWidget(value, row * 2 + 1, col)
        layout.addWidget(factor_panel)
        self.model_note = QLabel("0–100 原始综合评分 · 10档 Fibonacci 势能等级 · 未经校准的实验模型 · 无有效行情时不输出评分")
        self.model_note.setObjectName("warning"); layout.addWidget(self.model_note)

        self.chart_tabs = QTabWidget()
        score_page = QWidget(); score_layout = QVBoxLayout(score_page); score_layout.setContentsMargins(2, 2, 2, 2); score_layout.setSpacing(3)
        score_legend = QHBoxLayout(); score_legend.setSpacing(9)
        for caption, color in (("\u591a\u5934\u539f\u59cb", "#426b5b"), ("\u591a\u5934\u5747\u503c", "#7ec9a3"), ("\u7a7a\u5934\u539f\u59cb", "#80534b"), ("\u7a7a\u5934\u5747\u503c", "#e58c78")):
            key = QLabel(f"\u2501 {caption}"); key.setStyleSheet(f"color:{color}; font-size:10px;")
            score_legend.addWidget(key)
        score_legend.addStretch(); score_layout.addLayout(score_legend)
        self.plot = pg.PlotWidget(); self.plot.setBackground("#121719"); self.plot.showGrid(x=True, y=True, alpha=0.16)
        self.plot.setYRange(0, 100, padding=0.03); self.plot.setLabel("left", "\u5b9e\u9a8c\u8bc4\u5206"); self.plot.setLabel("bottom", "\u8fd0\u884c\u540e\u79d2\u6570\uff08\u6700\u8fd15\u5206\u949f\uff09")
        self.plot.getAxis("left").setTextPen("#899395"); self.plot.getAxis("bottom").setTextPen("#899395")
        self.long_line = self.plot.plot([], [], pen=pg.mkPen("#426b5b", width=1), name="\u591a\u5934\u539f\u59cb")
        self.short_line = self.plot.plot([], [], pen=pg.mkPen("#80534b", width=1), name="\u7a7a\u5934\u539f\u59cb")
        self.long_mean_line = self.plot.plot([], [], pen=pg.mkPen("#7ec9a3", width=3), name="\u591a\u5934\u5747\u503c\uff0810\u70b9\uff09")
        self.short_mean_line = self.plot.plot([], [], pen=pg.mkPen("#e58c78", width=3), name="\u7a7a\u5934\u5747\u503c\uff0810\u70b9\uff09")
        self.plot.setMinimumHeight(160); score_layout.addWidget(self.plot, stretch=1)
        self.chart_tabs.addTab(score_page, "\u52bf\u80fd\u66f2\u7ebf")

        kline_page = QWidget(); kline_layout = QVBoxLayout(kline_page); kline_layout.setContentsMargins(2, 2, 2, 2); kline_layout.setSpacing(4)
        kline_controls = QHBoxLayout(); kline_controls.addWidget(QLabel("K \u7ebf\u5468\u671f"))
        self.kline_frame = QComboBox(); self.kline_frame.addItems(("1m", "15m", "4H", "1D", "1W")); self.kline_frame.currentTextChanged.connect(self._render_kline)
        kline_controls.addWidget(self.kline_frame); kline_controls.addStretch(); kline_layout.addLayout(kline_controls)
        self.breakout_label = QLabel("\u6ce2\u52a8\u6536\u7f29 N/A \u00b7 \u4e0a\u7834 N/A \u00b7 \u4e0b\u7834 N/A \u00b7 \u4e0d\u7834 N/A")
        self.breakout_label.setObjectName("warning"); self.breakout_label.setWordWrap(True); kline_layout.addWidget(self.breakout_label)
        self.kline_plot = pg.PlotWidget(); self.kline_plot.setBackground("#121719"); self.kline_plot.showGrid(x=True, y=True, alpha=0.16)
        self.kline_plot.setLabel("left", "\u4ef7\u683c"); self.kline_plot.setLabel("bottom", "\u771f\u5b9e K \u7ebf")
        self.kline_plot.getAxis("left").setTextPen("#899395"); self.kline_plot.getAxis("bottom").setTextPen("#899395")
        self.kline_item = CandlestickItem(); self.kline_plot.addItem(self.kline_item); self.kline_plot.setMinimumHeight(160)
        kline_layout.addWidget(self.kline_plot, stretch=1)
        self.chart_tabs.addTab(kline_page, "K \u7ebf / \u7a81\u7834\u6536\u7f29")
        self.candle_data: dict[str, list[dict[str, float]]] = {}
        layout.addWidget(self.chart_tabs, stretch=1)

        self.details_button = QToolButton(); self.details_button.setText("⌄  详细指标与模型参数"); self.details_button.setCheckable(True); self.details_button.toggled.connect(self._toggle_details); layout.addWidget(self.details_button)
        self.details = QFrame(); self.details.setObjectName("metricPanel"); detail = QGridLayout(self.details); detail.setContentsMargins(14, 10, 14, 10)
        self.metric_values: dict[str, QLabel] = {}
        metrics = [("OFI · 1秒", "—"), ("D · 买一+卖一合约量", "—"), ("OFI / D", "—"), ("CVD · 5分钟", "—"), ("OI · 合约量", "—"), ("ATR(14) · 1m", "—"), ("RVOL(20) · 1m", "—"), ("Bid / Ask", "—")]
        for i, (name, _) in enumerate(metrics):
            col = (i % 2) * 2; row = i // 2
            title = QLabel(name); title.setObjectName("muted"); title.setWordWrap(True)
            value = QLabel("N/A"); self.metric_values[name] = value
            detail.addWidget(title, row * 2, col); detail.addWidget(value, row * 2 + 1, col)

        details_note = QLabel("OFI：best-level 逐快照事件公式（1秒滚动）；盘口源 books5 五档、用买一/卖一。OKX 文档采样精度：盘口有变化时每100ms推送（非逐笔订单事件）。CVD 为最近5分钟主动买卖合约量差；OI 通道约3秒更新。评分使用 OFI/D、CVD、买卖一档深度差、OI变化方向；各可用项按权重归一化。ATR/RVOL 使用真实1分钟K线；历史不足显示 N/A。")
        details_note.setWordWrap(True); details_note.setObjectName("warning"); detail.addWidget(details_note, 8, 0, 1, 4)
        trend_note = QLabel("\u8d8b\u52bf\u5206\u7c7b\u4e3a\u5c0f\u725b/\u4e2d\u725b/\u5927\u725b\u3001\u5c0f\u718a/\u4e2d\u718a/\u5927\u718a\u548c\u4e09\u79cd\u9707\u8361\uff1b\u6309EMA20/EMA50\u6392\u5217\u3001EMA20\u659c\u7387\u53ca\u8fd1\u671f\u6ce2\u52a8\u5f3a\u5ea6\u5206\u7c7b\uff0c\u5386\u53f2\u4e0d\u8db3\u663e\u793aN/A\u3002")
        trend_note.setWordWrap(True); trend_note.setObjectName("warning"); detail.addWidget(trend_note, 9, 0, 1, 4)

        params_title = QLabel("实验模型参数（权重会按可用项重新归一化）"); params_title.setObjectName("muted"); detail.addWidget(params_title, 10, 0, 1, 4)
        self.param_widgets: dict[str, QDoubleSpinBox] = {}
        self.threshold_widgets: list[QDoubleSpinBox] = []
        params = [("ofi_weight", "OFI权重", 0, 1, .01), ("cvd_weight", "CVD权重", 0, 1, .01), ("depth_weight", "深度权重", 0, 1, .01), ("oi_weight", "OI权重", 0, 1, .01)]
        for i, (key, caption, low, high, step) in enumerate(params):
            row, col = 11 + i // 2, (i % 2) * 2
            detail.addWidget(QLabel(caption), row, col)
            spin = QDoubleSpinBox(); spin.setRange(low, high); spin.setSingleStep(step); spin.setDecimals(2); spin.setValue(getattr(self.config, key)); spin.valueChanged.connect(lambda value, k=key: self._change_config(k, value))
            detail.addWidget(spin, row, col + 1); self.param_widgets[key] = spin
        threshold_caption = "评分分档阈值（超过此分数进入下一档）"
        detail.addWidget(QLabel(threshold_caption), 13, 0, 1, 4)
        for i, (level, threshold) in enumerate(zip(self.energy_levels[:-1], self.config.energy_thresholds)):
            row, col = 14 + i // 2, (i % 2) * 2
            next_level = self.energy_levels[i + 1]
            detail.addWidget(QLabel(f"{level:.3f} → {next_level:.3f}"), row, col)
            spin = QDoubleSpinBox(); spin.setDecimals(0); spin.setSingleStep(1)
            lower = 1 if i == 0 else self.config.energy_thresholds[i - 1] + 1
            upper = 99 if i == len(self.energy_levels) - 2 else self.config.energy_thresholds[i + 1] - 1
            spin.setRange(lower, upper); spin.setValue(threshold); spin.valueChanged.connect(lambda value, index=i: self._change_energy_threshold(index, value))
            detail.addWidget(spin, row, col + 1); self.threshold_widgets.append(spin)
        self.details.hide(); layout.addWidget(self.details)

        footer = QLabel("采样：OKX 公共 WebSocket · 实际推送频率随频道变化　|　记录：%LOCALAPPDATA%/REINFORCE_ENERGY/data")
        footer.setObjectName("muted"); footer.setWordWrap(True); footer.setStyleSheet("font-size:10px")
        layout.addWidget(footer)
        if self.startup.isChecked():
            self._set_autostart(True)
        self._install_resize_filters(self)
        self._start_worker()

    def _install_resize_filters(self, widget: QWidget) -> None:
        widget.setMouseTracking(True)
        widget.installEventFilter(self)
        for child in widget.findChildren(QWidget):
            child.setMouseTracking(True)
            child.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
            position = self.mapFromGlobal(event.globalPosition().toPoint())
            x, y, width, height = position.x(), position.y(), self.width(), self.height()
            edge_size = 8
            edges = Qt.Edges()
            if x <= edge_size:
                edges |= Qt.Edge.LeftEdge
            elif x >= width - edge_size:
                edges |= Qt.Edge.RightEdge
            if y <= edge_size:
                edges |= Qt.Edge.TopEdge
            elif y >= height - edge_size:
                edges |= Qt.Edge.BottomEdge

            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton and edges:
                window_handle = self.windowHandle()
                if window_handle and window_handle.startSystemResize(edges):
                    return True
            if event.type() == QEvent.Type.MouseMove and not event.buttons():
                left = bool(edges & Qt.Edge.LeftEdge)
                right = bool(edges & Qt.Edge.RightEdge)
                top = bool(edges & Qt.Edge.TopEdge)
                bottom = bool(edges & Qt.Edge.BottomEdge)
                if (left and top) or (right and bottom):
                    self.setCursor(Qt.CursorShape.SizeFDiagCursor)
                elif (right and top) or (left and bottom):
                    self.setCursor(Qt.CursorShape.SizeBDiagCursor)
                elif left or right:
                    self.setCursor(Qt.CursorShape.SizeHorCursor)
                elif top or bottom:
                    self.setCursor(Qt.CursorShape.SizeVerCursor)
                else:
                    self.unsetCursor()
        return super().eventFilter(watched, event)

    def _load_config(self) -> ModelConfig:
        path = app_data_dir().parent / "model.json"
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            legacy = [saved.pop(f"score_threshold_{index}", None) for index in (1, 2, 3)]
            if "energy_thresholds" not in saved and any(value is not None for value in legacy):
                first, second, third = (float(value) if value is not None else default for value, default in zip(legacy, (25, 50, 75)))
                saved["energy_thresholds"] = [first * 0.4, first, (first + second) / 2, second, (second + third) / 2, third, third + (100 - third) * 0.25, third + (100 - third) * 0.5, third + (100 - third) * 0.75]
            return ModelConfig(**saved)
        except (OSError, ValueError, TypeError):
            return ModelConfig()

    def _save_config(self) -> None:
        (app_data_dir().parent / "model.json").write_text(json.dumps(self.config.__dict__, indent=2), encoding="utf-8")

    def _change_config(self, key: str, value: float) -> None:
        setattr(self.config, key, value); self._save_config()
        if self.worker:
            self.worker.state.config = self.config

    def _change_energy_threshold(self, index: int, value: float) -> None:
        self.config.energy_thresholds[index] = value
        for i, (threshold, widget) in enumerate(zip(self.config.energy_thresholds, self.threshold_widgets)):
            blocker = QSignalBlocker(widget)
            lower = 1 if i == 0 else self.config.energy_thresholds[i - 1] + 1
            upper = 99 if i == len(self.config.energy_thresholds) - 1 else self.config.energy_thresholds[i + 1] - 1
            widget.setRange(lower, upper); widget.setValue(threshold)
            del blocker
        self._save_config()
        if self.worker:
            self.worker.state.config = self.config

    def _update_trends(self, values: dict) -> None:
        labels = {
            "small_bull": ("\u5c0f\u725b", "#7ec9a3"),
            "medium_bull": ("\u4e2d\u725b", "#64c7a0"),
            "large_bull": ("\u5927\u725b", "#44d2a4"),
            "small_bear": ("\u5c0f\u718a", "#e58c78"),
            "medium_bear": ("\u4e2d\u718a", "#e57868"),
            "large_bear": ("\u5927\u718a", "#f05d57"),
            "range": ("\u6a2a\u76d8\u9707\u8361", "#c1b77b"),
            "chop_up": ("\u9707\u8361\u4e0a\u884c", "#9bc77b"),
            "chop_down": ("\u9707\u8361\u4e0b\u884c", "#d39a71"),
        }
        for frame, widget in self.trend_values.items():
            state = values.get(frame)
            if state not in labels:
                widget.setText("N/A"); widget.setStyleSheet("font-size:14px; font-weight:700; color:#8c9698")
            else:
                text, color = labels[state]
                widget.setText(text); widget.setStyleSheet(f"font-size:14px; font-weight:700; color:{color}")

    def _toggle_details(self, visible: bool) -> None:
        self.details.setVisible(visible)
        self.details_button.setText("⌃  收起详细指标与模型参数" if visible else "⌄  详细指标与模型参数")
        if visible:
            self.page_scroll.ensureWidgetVisible(self.details, 0, 24)

    def _set_topmost(self, enabled: bool) -> None:
        flags = self.windowFlags()
        if enabled:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.show()

    def _set_autostart(self, enabled: bool) -> None:
        if os.name != "nt":
            return
        try:
            import winreg
            run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key) as key:
                winreg.SetValueEx(key, "REINFORCE ENERGY StartupChoiceSet", 0, winreg.REG_SZ, "1")
                if enabled:
                    if getattr(sys, "frozen", False):
                        command = f'"{Path(sys.executable).resolve()}"'
                    else:
                        pythonw = Path(sys.executable).with_name("pythonw.exe")
                        command = f'"{pythonw if pythonw.exists() else sys.executable}" "{Path(__file__).resolve()}"'
                    winreg.SetValueEx(key, "REINFORCE ENERGY", 0, winreg.REG_SZ, command)
                else:
                    try:
                        winreg.DeleteValue(key, "REINFORCE ENERGY")
                    except FileNotFoundError:
                        pass
        except OSError as exc:
            self.startup.setToolTip(f"无法设置开机启动：{exc}")

    @staticmethod
    def _autostart_enabled() -> bool:
        if os.name != "nt":
            return False
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
                try:
                    winreg.QueryValueEx(key, "REINFORCE ENERGY StartupChoiceSet")
                    try:
                        winreg.QueryValueEx(key, "REINFORCE ENERGY")
                        return True
                    except FileNotFoundError:
                        return False
                except FileNotFoundError:
                    return True
        except FileNotFoundError:
            return True
        except OSError:
            return True

    def _switch_symbol(self, symbol: str) -> None:
        if self.worker and self.worker.instrument == SYMBOLS[symbol]:
            return
        self._stop_worker(); self.instrument_label.setText(SYMBOLS[symbol]); self.started_at = time.time()
        self.chart_x.clear(); self.chart_long.clear(); self.chart_short.clear()
        self.chart_long_mean.clear(); self.chart_short_mean.clear()
        self.candle_data.clear(); self.kline_item.set_candles([])
        self._render_kline()
        self._update_trends({})
        self._start_worker()

    def _open_coinglass(self) -> None:
        coin = (self.symbol.currentText() or "BTC").upper()
        url = QUrl(f"https://www.coinglass.com/pro/futures/LiquidationMap?coin={coin}")
        QDesktopServices.openUrl(url)

    def _start_worker(self) -> None:
        symbol = self.symbol.currentText() or "BTC"
        self.worker = OkxWorker(SYMBOLS[symbol], self.config)
        self.worker.metrics_ready.connect(self._update_metrics)
        self.worker.trend_ready.connect(self._update_trends)
        self.worker.candles_ready.connect(self._update_candles)
        self.worker.candle_status.connect(self.connection_detail.setText)
        self.worker.status.connect(self.connection.setText)
        self.worker.error.connect(self._show_error)
        self.worker.start()

    def _update_candles(self, candles: dict[str, list[dict[str, float]]]) -> None:
        self.candle_data = candles
        self._render_kline()

    def _render_kline(self, _frame: str | None = None) -> None:
        frame = self.kline_frame.currentText()
        candles = self.candle_data.get(frame, [])
        self.kline_item.set_candles(candles)
        if not candles:
            self.breakout_label.setText("\u771f\u5b9e K \u7ebf\u8f7d\u5165\u4e2d\u2026 \u7a81\u7834\u4f30\u8ba1 N/A")
            return
        estimate = breakout_estimate(candles)
        if estimate is None:
            self.breakout_label.setText(
                f"\u6ce2\u52a8\u6536\u7f29\uff1a\u9700\u8981\u66f4\u591a\u771f\u5b9e\u5386\u53f2 K \u7ebf ({len(candles)}/75)\uff1b\u6982\u7387 N/A"
            )
        else:
            self.breakout_label.setText(
                f"\u6ce2\u52a8{estimate.contraction} (ATR \u00d7 {estimate.contraction_ratio:.2f}) \u00b7 \u672a\u6765{estimate.horizon_bars}\u6839 K \u7ebf\uff1a"
                f"\u4e0a\u7834 {estimate.up_probability:.0f}% / \u4e0b\u7834 {estimate.down_probability:.0f}% / \u672a\u7834 {estimate.no_break_probability:.0f}%"
                f"\uff08\u672a\u6821\u51c6\u5b9e\u9a8c\u4f30\u8ba1\uff09"
            )
        visible = candles[-80:]
        start = max(0, len(candles) - len(visible))
        low = min(item["low"] for item in visible)
        high = max(item["high"] for item in visible)
        padding = max((high - low) * 0.08, high * 0.0005)
        self.kline_plot.setXRange(start - 1, len(candles), padding=0)
        self.kline_plot.setYRange(low - padding, high + padding, padding=0)

    def _stop_worker(self) -> None:
        if self.worker:
            self.worker.stop(); self.worker.wait(4000)
            self.worker = None

    def _show_error(self, message: str) -> None:
        self.connection_detail.setText(message[:120])
        self.connection.setToolTip(message)

    def _update_metrics(self, metric: Metrics) -> None:
        self.price.setText(shown(metric.price, 2) if metric.valid else "N/A")
        self.chart_long.append(metric.long_score if metric.long_score is not None else float("nan"))
        self.chart_short.append(metric.short_score if metric.short_score is not None else float("nan"))
        long_mean = trailing_mean(self.chart_long)
        short_mean = trailing_mean(self.chart_short)
        self.chart_long_mean.append(long_mean if long_mean is not None else float("nan"))
        self.chart_short_mean.append(short_mean if short_mean is not None else float("nan"))
        self.long_card.update_score(metric.long_score, metric.long_energy, long_mean)
        self.short_card.update_score(metric.short_score, metric.short_energy, short_mean)
        for level, marker in zip(self.energy_levels, self.tier_markers):
            labels = []
            if metric.long_energy == level:
                labels.append("▲多")
            if metric.short_energy == level:
                labels.append("▼空")
            marker.setText(" / ".join(labels))
        depth_delta = None if metric.best_bid_size is None or metric.best_ask_size is None else metric.best_bid_size - metric.best_ask_size
        factors = {
            "OFI / D · 1秒": shown(metric.ofi_depth, 3),
            "CVD · 5分钟": shown(metric.cvd, 2),
            "买卖一档差": shown(depth_delta, 2),
            "OI · 合约量": shown(metric.oi, 2),
            "ATR(14) · 1m": shown(metric.atr, 2),
            "RVOL(20) · 1m": shown(metric.rvol, 2, "×"),
        }
        for name, value in factors.items():
            self.factor_values[name].setText(value)
        vals = {"OFI · 1秒": shown(metric.ofi, 4), "D · 买一+卖一合约量": shown(metric.depth, 4), "OFI / D": shown(metric.ofi_depth, 4), "CVD · 5分钟": shown(metric.cvd, 4), "OI · 合约量": shown(metric.oi, 4), "ATR(14) · 1m": shown(metric.atr, 2), "RVOL(20) · 1m": shown(metric.rvol, 2, "×"), "Bid / Ask": f"{shown(metric.best_bid, 2)} / {shown(metric.best_ask, 2)}"}
        for name, value in vals.items(): self.metric_values[name].setText(value)
        if not metric.connected:
            self.connection.setText("已断开 · 评分暂停")
        elif not metric.valid:
            self.connection.setText("已连接 · 等待有效盘口")
        else:
            self.connection.setText("实时 · 数据有效")
            if not self.connection_detail.text():
                self.connection_detail.setText("OKX 公共行情已连接")
        self.connection.setToolTip(metric.validity_reason or "OKX 公共行情")
        x = max(0.0, metric.timestamp - self.started_at)
        self.chart_x.append(x)
        self.long_line.setData(list(self.chart_x), list(self.chart_long)); self.short_line.setData(list(self.chart_x), list(self.chart_short))
        self.long_mean_line.setData(list(self.chart_x), list(self.chart_long_mean)); self.short_mean_line.setData(list(self.chart_x), list(self.chart_short_mean))
        self.plot.setXRange(max(0.0, x - 300), max(300.0, x), padding=0)

    def closeEvent(self, event) -> None:
        self._stop_worker(); super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("REINFORCE ENERGY")
    app.setFont(QFont("Segoe UI", 10))
    window = MainWindow(); window.show()
    screens = app.screens()
    if screens:
        rightmost = max(screens, key=lambda screen: screen.availableGeometry().right())
        area = rightmost.availableGeometry()
        window.move(area.right() - window.width() - 18, area.top() + 42)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
