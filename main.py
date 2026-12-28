import sys
import os
import time
import configparser
import subprocess
import traceback
import socket
from pathlib import Path
from PyQt6.QtCore import QEvent, QTimer
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QTabWidget, QStatusBar, QPushButton, QMessageBox,
    QLabel, QWidget)

# Cross-package import targets matching your project layout schema
from ui.adaptive_ui import AdaptiveDashboard, EnvironmentSourcesPage
from ui.cbus_floor_page import CbusFloorPage
from ui.charger_page import ChargerStatusPage
from ui.soil_moisture_page import SoilMoisturePage
from libraries.mqtt_engine import MqttTelemetryListener

HOME_CONTROLLER_CONFIG_PATH = (
    Path(__file__).resolve().parent / "config" / "home-controller-host-config.yml"
)
HEARTBEAT_PATH = Path("/run/home-controller/heartbeat")


def _load_power_chart_grid_interval(hostname):
    if not HOME_CONTROLLER_CONFIG_PATH.exists():
        return 1

    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError(
            "PyYAML is required for home-controller-host-config.yml"
        ) from exc

    try:
        with HOME_CONTROLLER_CONFIG_PATH.open("r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        settings = config.get(hostname)
        if settings is None:
            return 1
        if not isinstance(settings, dict):
            raise ValueError(f"{hostname} must contain a mapping of settings")
        interval = int(settings.get("power-chart-grid-interval-hours", 1))
        if interval < 1 or interval > 24 or 24 % interval:
            raise ValueError(
                "power-chart-grid-interval-hours must be a divisor of 24"
            )
        return interval
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        raise RuntimeError(
            f"Invalid home controller configuration in "
            f"{HOME_CONTROLLER_CONFIG_PATH}: {exc}"
        ) from exc


# Open main.py and locate the __init__ constructor inside the MainWindow class:

class MainWindow(QMainWindow):
    DISPLAY_IDLE_TIMEOUT_MS = 5 * 60 * 1000
    SCREENSAVER_EXTENSION_MS = 10 * 60 * 1000
    SCREENSAVER_MAX_TIMEOUT_MS = 2 * 60 * 60 * 1000

    # Open main.py and place this stylesheet assignment right inside MainWindow.__init__:

    def __init__(self, broker_ip="localhost", power_chart_grid_interval_hours=1):
        super().__init__()
        self.setWindowTitle("Smart Automation Terminal Node")
        self._display_is_sleeping = False
        self._idle_timeout_ms = self.DISPLAY_IDLE_TIMEOUT_MS
        self._sleep_overlay = QWidget(self)
        self._sleep_overlay.setStyleSheet("background-color: black;")
        self._sleep_overlay.hide()
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.timeout.connect(self._sleep_display)
        QApplication.instance().installEventFilter(self)
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.timeout.connect(self._write_heartbeat)
        self._heartbeat_timer.start(30_000)
        self._write_heartbeat()

        self.tabs = QTabWidget()

        # FIXED: Enforce a thumb-friendly touchscreen tab footprint with a fatter layout style sheet
        self.tabs.setStyleSheet("""
                QTabBar::tab {
                    height: 55px;
                    min-width: 60px;
                    font-size: 13pt;
                    font-weight: bold;
                    padding: 5px 8px;
                }
            """)
        self.tabs.setUsesScrollButtons(False)

        self.dashboard = AdaptiveDashboard(power_chart_grid_interval_hours)
        self.tabs.addTab(self.dashboard, "Power")
        self.environment_page = EnvironmentSourcesPage()
        self.tabs.addTab(self.environment_page, "Environment")
        self.soil_page = SoilMoisturePage()
        self.tabs.addTab(self.soil_page, "Soil")
        self.ground_floor_page = CbusFloorPage(
            "Ground", self._set_cbus_device
        )
        self.tabs.addTab(self.ground_floor_page, "Ground")
        self.first_floor_page = CbusFloorPage(
            "First", self._set_cbus_device
        )
        self.tabs.addTab(self.first_floor_page, "First")
        self.charger_page = ChargerStatusPage()
        self.tabs.addTab(self.charger_page, "Charger")
        self.setCentralWidget(self.tabs)

        # ... Rest of your main.py constructor lines continue exactly as before ...

        # 2. Append the structural status bar elements
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.hvac_status_label = QLabel("System State: Idle (OFF)")
        self.status_bar.addWidget(self.hvac_status_label, 1)
        self.connection_status_label = QLabel("Initializing system connection profile...")
        self.status_bar.addPermanentWidget(self.connection_status_label)
        self.screensaver_button = QPushButton()
        self.screensaver_button.setToolTip(
            "Add 10 minutes to the screensaver delay until it next activates"
        )
        self.screensaver_button.clicked.connect(self._extend_screensaver_delay)
        self._update_screensaver_button()
        self.status_bar.addPermanentWidget(self.screensaver_button)
        if sys.platform == "win32":
            self.exit_button = QPushButton("Exit")
            self.exit_button.setToolTip("Exit the testing display")
            self.exit_button.clicked.connect(QApplication.instance().quit)
            self.status_bar.addPermanentWidget(self.exit_button)
        else:
            self.reboot_button = QPushButton("Reboot system")
            self.reboot_button.setToolTip("Restart this Raspberry Pi")
            self.reboot_button.setStyleSheet(
                "background-color: #b00020; color: white; font-weight: bold;"
            )
            self.reboot_button.clicked.connect(self._confirm_reboot)
            self.status_bar.addPermanentWidget(self.reboot_button)

        # 3. FIXED: Force the application frame to draw without window borders in full screen
        self.showFullScreen()  # <--- REMOVE ANY LATER .show() AND CALL THIS INSIDE THE CONSTRUCTOR

        # 4. Initialize and bind the environment-aware listener engine
        self.mqtt_listener = MqttTelemetryListener(
            broker=broker_ip,
            location=socket.gethostname(),
        )
        self.mqtt_listener.telemetry_received.connect(self._handle_telemetry_routing)
        self.charger_page.override_changed.connect(
            self.mqtt_listener.set_charger_override
        )
        self.dashboard.hvac_settings_changed.connect(
            self.mqtt_listener.set_hvac_settings
        )
        self.dashboard.hvac_command_requested.connect(
            self.mqtt_listener.set_hvac_command
        )
        if self.dashboard.hvac_config_tab:
            self.dashboard.hvac_config_tab.status_changed.connect(
                self.hvac_status_label.setText
            )
        self.mqtt_listener.start()

        # Query the operational mode flag state immediately to update the footer message
        if self.mqtt_listener.is_windows:
            self.connection_status_label.setText("Simulated Data Mode (Offline Testing)")
            self.connection_status_label.setStyleSheet(
                "background-color: #fff3cd; color: #856404; font-weight: bold;"
            )
        else:
            self.connection_status_label.setText("Live Data Mode (Connected to MQ)")
            self.connection_status_label.setStyleSheet(
                "background-color: #d4edda; color: #155724; font-weight: bold;"
            )
        self._reset_idle_timer()

    def showEvent(self, event):
        super().showEvent(event)
        screen_geom = QApplication.primaryScreen().geometry()
        self.dashboard.apply_hardware_profile(screen_geom.width(), screen_geom.height(), parent_tab_widget=self.tabs)

    def _handle_telemetry_routing(self, data: dict):
        self.dashboard.refresh_telemetry_ui(data)
        self.environment_page.refresh_sources(data.get("environment_sources", {}))
        self.soil_page.refresh_sources(data.get("environment_sources", {}))
        cbus_devices = data.get("cbus_devices", {})
        self.ground_floor_page.refresh_devices(cbus_devices)
        self.first_floor_page.refresh_devices(cbus_devices)
        self.charger_page.refresh_status(data.get("charger_status", {}))
        if self.dashboard.hvac_config_tab:
            current_run_state = data.get("hvac_state", "OFF")
            is_resting = data.get("hvac_in_rest", False)
            sequence_state = data.get("hvac_sequence_state", "OFF")
            self.dashboard.hvac_config_tab.update_status_from_mqtt(
                current_run_state,
                is_resting,
                sequence_state,
                data.get("heater_relay_on", False),
                data.get("cooler_relay_on", False),
                data.get("fan_relay_on", False),
                data.get("hvac_pending_state"),
                data.get("hvac_transition_ends_at"),
            )
            self.dashboard.hvac_config_tab.apply_settings(
                data.get("hvac_settings", {})
            )
            self.dashboard.hvac_config_tab.update_climate_telemetry(data)

    def _set_cbus_device(self, address, is_on, brightness):
        return self.mqtt_listener.set_cbus_device(address, is_on, brightness)

    def _write_heartbeat(self):
        try:
            HEARTBEAT_PATH.touch(exist_ok=True)
        except OSError as error:
            print(f"[WATCHDOG ERROR] Unable to update heartbeat: {error}")

    def _confirm_reboot(self):
        choice = QMessageBox.question(
            self,
            "Restart Raspberry Pi",
            "Restart the Raspberry Pi now? All home automation services will stop briefly.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return

        self.reboot_button.setEnabled(False)
        self.status_bar.showMessage("Restarting Raspberry Pi...")
        try:
            subprocess.run(
                ["sudo", "-n", "/usr/bin/systemctl", "reboot"],
                check=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as error:
            self.reboot_button.setEnabled(True)
            QMessageBox.critical(
                self,
                "Restart failed",
                f"Unable to restart the Raspberry Pi: {error}",
            )

    def eventFilter(self, watched, event):
        input_events = {
            QEvent.Type.MouseButtonPress,
            QEvent.Type.TouchBegin,
            QEvent.Type.KeyPress,
        }
        if event.type() in input_events:
            if self._display_is_sleeping:
                self._wake_display()
                return True
            else:
                self._reset_idle_timer()
        return super().eventFilter(watched, event)

    def _reset_idle_timer(self):
        if not self._display_is_sleeping:
            self._idle_timer.start(self._idle_timeout_ms)

    def _extend_screensaver_delay(self):
        self._idle_timeout_ms = min(
            self._idle_timeout_ms + self.SCREENSAVER_EXTENSION_MS,
            self.SCREENSAVER_MAX_TIMEOUT_MS,
        )
        self._update_screensaver_button()
        self._reset_idle_timer()

    def _update_screensaver_button(self):
        minutes = self._idle_timeout_ms // 60_000
        extended = self._idle_timeout_ms != self.DISPLAY_IDLE_TIMEOUT_MS
        self.screensaver_button.setText(f"Screensaver: {minutes} min")
        self.screensaver_button.setStyleSheet(
            "background-color: #ffc107; font-weight: bold;" if extended else ""
        )

    def _sleep_display(self):
        # The extended delay has expired: return to the default for the next period.
        self._idle_timeout_ms = self.DISPLAY_IDLE_TIMEOUT_MS
        self._update_screensaver_button()
        self._display_is_sleeping = True
        self._sleep_overlay.setGeometry(self.rect())
        self._sleep_overlay.raise_()
        self._sleep_overlay.show()

    def _wake_display(self):
        self._sleep_overlay.hide()
        self._display_is_sleeping = False
        hvac_tab = self.dashboard.hvac_config_tab
        if hvac_tab is not None and self.tabs.indexOf(hvac_tab) >= 0:
            self.tabs.setCurrentWidget(hvac_tab)
        self._reset_idle_timer()

    def closeEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        self._idle_timer.stop()
        self._heartbeat_timer.stop()
        self.mqtt_listener.stop()
        super().closeEvent(event)


def main():
    os.environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"

    config_file = Path(__file__).resolve().parent / "config.ini"
    broker_ip = "localhost"
    if config_file.exists():
        try:
            config = configparser.ConfigParser()
            config.read(str(config_file))
            broker_ip = config.get("MQTT", "broker", fallback="localhost")
        except Exception:
            pass
    power_chart_grid_interval_hours = _load_power_chart_grid_interval(
        socket.gethostname()
    )

    max_restart_attempts = 10
    restart_count = 0
    restart_delay = 5  # seconds

    while restart_count < max_restart_attempts:
        try:
            app = QApplication(sys.argv)
            window = MainWindow(
                broker_ip=broker_ip,
                power_chart_grid_interval_hours=power_chart_grid_interval_hours,
            )
            window.show()
            
            # If exec() returns normally, exit without restart
            result = app.exec()
            sys.exit(result)
            
        except Exception as e:
            restart_count += 1
            error_msg = f"UI crashed (attempt {restart_count}/{max_restart_attempts}): {str(e)}"
            print(f"[ERROR] {error_msg}")
            print(f"[TRACEBACK] {traceback.format_exc()}")
            
            if restart_count < max_restart_attempts:
                print(f"[RESTART] Attempting to restart UI in {restart_delay} seconds...")
                time.sleep(restart_delay)
                # Increase delay with each restart to prevent rapid crash loops
                restart_delay = min(restart_delay * 2, 60)
            else:
                print(f"[FATAL] Max restart attempts reached. Exiting.")
                sys.exit(1)


if __name__ == "__main__":
    main()
