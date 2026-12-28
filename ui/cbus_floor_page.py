from collections import deque
import time

from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtWidgets import (
    QGridLayout, QGroupBox, QLabel, QPushButton, QScrollArea, QSizePolicy,
    QSlider,
    QVBoxLayout, QWidget,
)


from libraries.cbus_cover import STOP_LEVEL, is_stop_command
from libraries.cbus_names import CbusNameMapper, device_type


class CoverCycle:
    """Track command direction without claiming to know the cover's position."""

    def __init__(self):
        self.feedback = None
        self.next_action = "ON"
        self.pending = deque()

    def observe(self, device):
        if "state" not in device or "brightness" not in device:
            return False
        feedback = (
            "STOP" if is_stop_command(device)
            else "ON" if str(device["state"]).upper() == "ON" and int(device["brightness"]) > 0
            else "OFF"
        )
        if self.pending and time.monotonic() - self.pending[0][1] > 30:
            self.pending.clear()
            self.feedback = None
            timed_out = True
        else:
            timed_out = False
        if self.pending:
            if feedback == self.pending[0][0]:
                self.pending.popleft()
                self.feedback = feedback
            return timed_out
        if feedback != self.feedback:
            previous = self.feedback
            self.feedback = feedback
            if previous is None:
                self.next_action = "OFF" if feedback == "ON" else "ON"
            elif feedback == "ON":
                self.next_action = "STOP_AFTER_ON"
            elif feedback == "OFF":
                self.next_action = "STOP_AFTER_OFF"
            elif previous == "ON":
                self.next_action = "OFF"
            elif previous == "OFF":
                self.next_action = "ON"
        return timed_out

    def command(self):
        action = self.next_action
        if action == "ON":
            return "ON", True, 255, "STOP_AFTER_ON"
        if action == "OFF":
            return "OFF", False, 0, "STOP_AFTER_OFF"
        if action == "STOP_AFTER_ON":
            return "STOP", True, STOP_LEVEL, "OFF"
        return "STOP", True, STOP_LEVEL, "ON"

    def sent(self, label, next_action):
        self.next_action = next_action
        self.pending.append((label, time.monotonic()))


class CbusFloorPage(QWidget):
    """Touch-friendly C-Bus lighting controls for one floor."""

    def __init__(self, floor, command_callback, parent=None, compact=False):
        super().__init__(parent)
        self.floor = floor
        self.command_callback = command_callback
        self.compact = compact
        self.names = CbusNameMapper.load()
        self.columns = 6
        self._buttons = {}
        self._colors = {}
        self._sliders = {}
        self._covers = {}
        self._devices = {}
        self._cover_timer = QTimer(self)
        self._cover_timer.timeout.connect(self._refresh_cover_labels)
        self._cover_timer.start(1000)

        layout = QVBoxLayout(self)
        if compact:
            layout.setContentsMargins(3, 3, 3, 3)
            layout.setSpacing(2)
        title = QLabel(f"{floor} Floor C-Bus")
        title.setStyleSheet(
            f"font-size: {'12' if compact else '18'}pt; font-weight: bold;"
        )
        layout.addWidget(title)

        self.status_label = QLabel("Waiting for C-Bus devices...")
        if compact:
            self.status_label.setStyleSheet("font-size: 8pt;")
        layout.addWidget(self.status_label)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        if compact:
            self.scroll.setVerticalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
        self.device_widget = QWidget()
        self.grid = QGridLayout(self.device_widget)
        if compact:
            self.grid.setContentsMargins(1, 1, 1, 1)
            self.grid.setHorizontalSpacing(2)
            self.grid.setVerticalSpacing(2)
        else:
            self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)
            self.grid.setContentsMargins(4, 4, 4, 4)
            self.grid.setHorizontalSpacing(4)
            self.grid.setVerticalSpacing(4)
        self.scroll.setWidget(self.device_widget)
        layout.addWidget(self.scroll)

    def _floor_matches(self, floor, name):
        return self.names.floor_for(name) == floor

    def _display_name(self, name):
        return self.names.display_name(name)

    def _clear_devices(self):
        self._buttons.clear()
        self._colors.clear()
        self._sliders.clear()
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def refresh_devices(self, devices):
        visible = [
            device for device in devices.values()
            if self._floor_matches(self.floor, device.get("name", ""))
        ]
        visible.sort(key=lambda item: item.get("name", "").lower())
        visible_addresses = {device["address"] for device in visible}
        self._devices = {device["address"]: device for device in visible}
        self._covers = {
            address: cycle for address, cycle in self._covers.items()
            if address in visible_addresses
        }
        if visible_addresses == set(self._buttons):
            if not visible:
                self.status_label.setText(
                    f"No {self.floor.lower()}-floor C-Bus devices found"
                )
            for device in visible:
                self._update_device(device)
            return

        self._clear_devices()

        for index, device in enumerate(visible):
            address = device["address"]
            group = QGroupBox(self._display_name(device.get("name", "")))
            group_layout = QVBoxLayout(group)
            color = self.names.color_for(device.get("name", ""))
            self._colors[address] = color
            group_color = f"background: {color}; color: black; " if color else ""
            title_height = 10 if self.compact else 14
            title_style = (
                "QGroupBox::title { subcontrol-origin: padding; "
                "subcontrol-position: top center; }"
            )
            if self.compact:
                group.setMinimumHeight(36)
                group.setStyleSheet(
                    f"QGroupBox {{ {group_color}font-size: 7pt; "
                    "border: 1px solid #909090; border-radius: 3px; "
                    f"margin-top: 0px; padding-top: {title_height}px; }}"
                    + title_style
                )
                group_layout.setContentsMargins(2, 1, 2, 1)
                group_layout.setSpacing(0)
            else:
                group.setMinimumWidth(0)
                group.setStyleSheet(
                    f"QGroupBox {{ {group_color}font-size: 8pt; "
                    "border: 1px solid #909090; border-radius: 3px; "
                    f"margin-top: 0px; padding-top: {title_height}px; }}"
                    + title_style
                )
                group_layout.setContentsMargins(4, 4, 4, 4)
                group_layout.setSpacing(2)

            button = QPushButton()
            if device_type(device.get("name", "")) in ("B", "S"):
                self._covers.setdefault(address, CoverCycle())
                button.clicked.connect(
                    lambda checked, group_address=address:
                    self._cycle_cover(group_address)
                )
            else:
                button.setCheckable(True)
                button.clicked.connect(
                    lambda checked, group_address=address:
                    self._set_state(group_address, checked)
                )
            self._buttons[address] = button
            if self.compact:
                button.setMinimumHeight(18)
                button.setSizePolicy(
                    QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding
                )
                button.setStyleSheet("font-size: 8pt;")
            else:
                button.setMinimumWidth(0)
            group_layout.addWidget(button)

            if not self.compact:
                slider = QSlider(Qt.Orientation.Horizontal)
                slider.setRange(0, 255)
                if address in self._covers:
                    slider.setToolTip("C-Bus command level, not measured cover position")
                slider.valueChanged.connect(
                    lambda value, group_address=address:
                    self._set_brightness(group_address, value)
                )
                self._sliders[address] = slider
                group_layout.addWidget(slider)
            self._update_device(device)

            row, column = divmod(index, self.columns)
            group.setSizePolicy(
                QSizePolicy.Policy.Ignored,
                QSizePolicy.Policy.Expanding if self.compact else QSizePolicy.Policy.Preferred,
            )
            self.grid.addWidget(group, row, column)
        for column in range(self.columns):
            self.grid.setColumnStretch(column, 1)

        self.status_label.setText(
            f"{len(visible)} {self.floor.lower()}-floor C-Bus devices"
            if visible else f"No {self.floor.lower()}-floor C-Bus devices found"
        )

    def _set_state(self, address, checked):
        self.command_callback(address, checked, 255 if checked else 0)

    def _cycle_cover(self, address):
        cycle = self._covers[address]
        if cycle.observe(self._devices[address]):
            self._cover_timeout(address)
            self._render_cover(address)
            return
        label, is_on, brightness, next_action = cycle.command()
        if self.command_callback(address, is_on, brightness) is False:
            self.status_label.setText(f"C-Bus command failed for {address}")
            return
        cycle.sent(label, next_action)
        self._render_cover(address)

    def _cover_timeout(self, address):
        message = f"C-Bus command for {address} was not confirmed; resynchronised"
        print(f"[CBUS ERROR] {message}")
        self.status_label.setText(message)

    def _render_cover(self, address):
        cycle = self._covers[address]
        button = self._buttons[address]
        button.setEnabled(cycle.feedback is not None)
        device = self._devices[address]
        updated_at = device.get("cover_updated_at")
        percent = device.get("cover_percent_open")
        age = time.time() - updated_at if updated_at is not None else None
        if percent is None or age is None or not -15 <= age <= 15:
            button.setText("--%")
            button.setToolTip("Estimated opening is unknown")
        else:
            button.setText(f"~{percent:.0f}%")
            button.setToolTip(f"Estimated percent open; {device.get('cover_motion', 'unknown')}")

    def _refresh_cover_labels(self):
        for address in self._covers:
            if address in self._buttons and address in self._devices:
                self._render_cover(address)

    def _set_brightness(self, address, value):
        if value > 0:
            button = self._buttons.get(address)
            if button and not button.isChecked():
                button.blockSignals(True)
                button.setChecked(True)
                button.blockSignals(False)
        self.command_callback(address, value > 0, value)

    def _update_device(self, device):
        address = device.get("address")
        button = self._buttons.get(address)
        slider = self._sliders.get(address)
        if button is None:
            return
        brightness = max(0, min(255, int(device.get("brightness", 0))))
        is_on = str(device.get("state", "OFF")).upper() == "ON" and brightness > 0
        if address in self._covers:
            self._devices[address] = device
            if self._covers[address].observe(device):
                self._cover_timeout(address)
            self._render_cover(address)
        else:
            button.blockSignals(True)
            button.setChecked(is_on)
            button.setText("ON" if is_on else "OFF")
            button.blockSignals(False)
        if slider is not None:
            slider.blockSignals(True)
            slider.setValue(brightness)
            slider.blockSignals(False)
        font_style = "font-size: 8pt; " if self.compact else ""
        color = self._colors.get(address)
        base = (
            f"QPushButton {{ background: {color}; color: black; "
            f"border: 1px solid #707070; border-radius: 3px; {font_style}}}"
            if color else ""
        )
        button.setStyleSheet(
            base
            + "QPushButton:checked { background: #28a745; color: white; "
            f"font-weight: bold; {font_style}}}"
        )

    def update_device(self, device):
        if device.get("address") in self._buttons:
            self._update_device(device)
