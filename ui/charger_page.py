"""Shared EV charger status and decision-history page."""

import datetime
import time

from PyQt6.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from libraries.chart_history import charger_samples
from libraries.power_metrics import grid_power_for_display


class ChargerDecisionChart(QWidget):
    """Plots the live inputs used by the charger controller over four hours."""

    HISTORY_SECONDS = 4 * 60 * 60

    def __init__(self, history_root=None):
        super().__init__()
        end = datetime.datetime.now()
        self.samples = charger_samples(
            end - datetime.timedelta(seconds=self.HISTORY_SECONDS), end, history_root
        )
        self.limits = {}
        self.setMinimumHeight(180)

    def add_status(self, status):
        try:
            timestamp = float(status.get("timestamp", time.time()))
            grid_flow = float(status["grid_flow_watts"])
            battery_soc = float(status["battery_soc"])
            target_amps = int(status.get("target_amps", 0))
            vehicle_soc = status.get("vehicle_soc")
            vehicle_soc = None if vehicle_soc is None else float(vehicle_soc)
        except (KeyError, TypeError, ValueError):
            return
        self.limits = dict(status.get("limits") or self.limits)
        self.samples.append((timestamp, grid_flow, battery_soc, target_amps, vehicle_soc))
        cutoff = timestamp - self.HISTORY_SECONDS
        self.samples = [sample for sample in self.samples if sample[0] >= cutoff]
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        if not self.samples:
            painter.setPen(QColor("#606060"))
            painter.setFont(QFont("Arial", 10))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "Waiting for charger status",
            )
            return

        left, right, top, bottom = 58, 54, 38, 42
        plot = QRectF(
            left,
            top,
            max(1, self.width() - left - right),
            max(1, self.height() - top - bottom),
        )
        painter.setPen(QColor("#202020"))
        painter.setFont(QFont("Arial", 10, QFont.Weight.Bold))
        painter.drawText(
            8,
            16,
            "Charging decision inputs (last 4 hours)",
        )
        painter.setFont(QFont("Arial", 8))
        painter.drawText(
            8,
            31,
            "Grid flow: blue (negative = import) | House battery: purple | "
            "Car battery: orange | Charging: green strip | Target grid flow: zero",
        )
        painter.setPen(QPen(QColor("#202020"), 1))
        painter.drawRect(plot)

        target_grid_watts = 0.0
        grid_values = [grid_power_for_display(sample[1]) for sample in self.samples] + [
            0.0,
            target_grid_watts,
        ]
        grid_min = min(grid_values)
        grid_max = max(grid_values)
        grid_padding = max(300.0, (grid_max - grid_min) * 0.1)
        grid_min -= grid_padding
        grid_max += grid_padding

        window_end = self.samples[-1][0] if self.samples else time.time()
        window_start = window_end - self.HISTORY_SECONDS

        def point_for(timestamp, grid_flow):
            x = plot.left() + (
                (timestamp - window_start) / self.HISTORY_SECONDS * plot.width()
            )
            y = plot.bottom() - (
                (grid_flow - grid_min) / (grid_max - grid_min) * plot.height()
            )
            return QPointF(x, y)

        for offset in range(5):
            x = plot.left() + plot.width() * offset / 4
            painter.setPen(QPen(QColor("#e0e0e0"), 1))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(QColor("#505050"))
            painter.drawText(
                int(x - 16),
                self.height() - 8,
                datetime.datetime.fromtimestamp(
                    window_start + offset * self.HISTORY_SECONDS / 4
                ).strftime("%H:%M"),
            )

        for value in (grid_min, 0.0, grid_max):
            y = point_for(window_start, value).y()
            painter.setPen(QPen(QColor("#d8d8d8"), 1))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor("#505050"))
            painter.drawText(
                QRectF(0, y - 8, left - 5, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{value / 1000:.2f}",
            )

        self._draw_threshold(
            painter,
            plot,
            point_for,
            target_grid_watts,
            QColor("#28a745"),
            "Grid target",
        )

        painter.setPen(QColor("#9467bd"))
        painter.drawText(
            QRectF(plot.right() + 4, plot.top() - 8, right - 6, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "SOC",
        )
        for percent in (0, 50, 100):
            y = plot.bottom() - percent / 100 * plot.height()
            painter.setPen(QColor("#9467bd"))
            painter.drawText(
                QRectF(plot.right() + 4, y - 8, right - 6, 16),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{percent}%",
            )

        for first, second in zip(self.samples, self.samples[1:]):
            painter.setPen(QPen(QColor("#1f5fbf"), 2))
            painter.drawLine(
                point_for(first[0], grid_power_for_display(first[1])),
                point_for(second[0], grid_power_for_display(second[1])),
            )
            painter.setPen(QPen(QColor("#9467bd"), 2))
            painter.drawLine(
                QPointF(
                    point_for(first[0], 0).x(),
                    plot.bottom() - first[2] / 100 * plot.height(),
                ),
                QPointF(
                    point_for(second[0], 0).x(),
                    plot.bottom() - second[2] / 100 * plot.height(),
                ),
            )

            if first[4] is not None and second[4] is not None:
                painter.setPen(QPen(QColor("#fd7e14"), 2))
                painter.drawLine(
                    QPointF(
                        point_for(first[0], 0).x(),
                        plot.bottom() - first[4] / 100 * plot.height(),
                    ),
                    QPointF(
                        point_for(second[0], 0).x(),
                        plot.bottom() - second[4] / 100 * plot.height(),
                    ),
                )

            if first[3] > 0:
                start = point_for(first[0], 0).x()
                end = point_for(second[0], 0).x()
                painter.setPen(QPen(QColor("#28a745"), 5))
                painter.drawLine(
                    QPointF(start, plot.bottom() - 4),
                    QPointF(end, plot.bottom() - 4),
                )

        if not self.samples:
            painter.setPen(QColor("#606060"))
            painter.drawText(
                plot,
                Qt.AlignmentFlag.AlignCenter,
                "Waiting for charger status",
            )

    def _number(self, key, fallback):
        try:
            return float(self.limits.get(key, fallback))
        except (TypeError, ValueError):
            return fallback

    @staticmethod
    def _draw_threshold(painter, plot, point_for, watts, color, label):
        y = point_for(0, watts).y()
        painter.setPen(QPen(color, 1.5, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        painter.setPen(color)
        painter.drawText(
            int(plot.left() + 4),
            int(y - 4),
            f"{label}: {watts / 1000:.2f} kW",
        )


class ChargerStatusPage(QWidget):
    """Shows EV charger limits, its current command, and decision history."""

    override_changed = pyqtSignal(bool)

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)

        self.state_label = QLabel("Charger: Waiting for status")
        self.state_label.setFont(QFont("Arial", 18, QFont.Weight.Bold))
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.state_label)

        self.current_label = QLabel()
        self.current_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.current_label.setFont(QFont("Arial", 11, QFont.Weight.Bold))
        layout.addWidget(self.current_label)

        self.override_button = QPushButton("Enable Charge Override")
        self.override_button.setCheckable(True)
        self.override_button.setMinimumHeight(42)
        self.override_button.setFont(QFont("Arial", 11, QFont.Weight.Bold))
        self.override_button.setToolTip(
            "Charge at the configured override current regardless of solar supply"
        )
        self.override_button.clicked.connect(self.override_changed.emit)
        layout.addWidget(self.override_button)

        self.limits_label = QLabel()
        self.limits_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.limits_label.setWordWrap(True)
        layout.addWidget(self.limits_label)

        self.chart = ChargerDecisionChart()
        layout.addWidget(self.chart, 1)

    def refresh_status(self, status):
        if not status:
            return
        try:
            target_amps = int(status.get("target_amps", 0))
            grid_flow = float(status.get("grid_flow_watts", 0.0))
            battery_soc = float(status.get("battery_soc", 0.0))
            vehicle_soc = status.get("vehicle_soc")
            vehicle_text = "--" if vehicle_soc is None else f"{float(vehicle_soc):.0f}%"
        except (TypeError, ValueError):
            self.state_label.setText("Charger: Invalid status received")
            return

        is_override = bool(status.get("is_override", False))
        solar_charging_active = bool(status.get("solar_charging_active", False))
        state = "Charging" if target_amps > 0 else "Off"
        color = "#28a745" if target_amps > 0 else "#606060"
        self.state_label.setText(f"Charger: {state}")
        self.state_label.setStyleSheet(f"color: {color};")
        if is_override:
            mode = "Manual override"
        elif solar_charging_active:
            mode = (
                "Solar-following"
                if target_amps > 0
                else "Waiting for sufficient solar export"
            )
        else:
            mode = "Waiting for battery to reach full threshold"
        self.current_label.setText(
            f"Command: {target_amps} A ({mode})  |  "
            f"Grid: {grid_power_for_display(grid_flow) / 1000:+.2f} kW  |  "
            f"House battery: {battery_soc:.0f}%  |  "
            f"Car battery: {vehicle_text}"
        )
        self.override_button.setChecked(is_override)
        self.override_button.setText(
            "Disable Charge Override" if is_override else "Enable Charge Override"
        )
        self.override_button.setStyleSheet(
            "background-color: #b00020; color: white;"
            if is_override
            else "background-color: #1f5fbf; color: white;"
        )

        limits = status.get("limits") or {}
        self.limits_label.setText(
            "Limits: "
            f"Solar current {limits.get('minimum_solar_amps', '--')}–"
            f"{limits.get('maximum_solar_amps', '--')} A | "
            f"Start at {limits.get('battery_full_soc', '--')}% battery | "
            f"Stop below {limits.get('battery_stop_soc', '--')}% battery | "
            f"Override {limits.get('override_amps', '--')} A | "
            f"Start export {float(limits.get('minimum_start_export_watts', 0)) / 1000:.2f} kW | "
            f"Change interval {limits.get('rate_change_interval_seconds', '--')} s"
        )
        self.chart.add_status(status)
