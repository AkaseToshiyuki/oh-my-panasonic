"""Temperature-based fan control using the selected driver's expiring lease."""
import math
from pathlib import Path
import time
from . import fan_tables
from .state_writer import ConfigReader

CONFIG = Path('/etc/panasonic-on-ubuntu/fan-control.json')
FIRMWARE = Path('/sys/devices/platform/pou-firmware')
TEMPS = (35, 50, 65, 75, 85)
PERFORMANCE = (52, 64, 80, 92, 100)
QUIET = (20, 30, 50, 76, 100)
DEFAULT = dict(mode='follow', percent=60, response=6, curve=[40, 50, 66, 82, 100])
MODES = ('follow', 'standard', 'quiet', 'performance', 'custom', 'manual')
FULL_SPEED_C = 82
CPU_GUARD = ((35, 20), (70, 20), (75, 50), (FULL_SPEED_C, 100))


def effective_mode(mode, base_profile):
    return ('quiet' if base_profile == 1 else 'standard') if mode == 'follow' else mode


def curve_points(values):
    """Use the controller's slope up to the full-speed override."""
    points = [(t, v) for t, v in zip(TEMPS, values) if t < FULL_SPEED_C]
    before = interpolate(FULL_SPEED_C, values)
    if before < 100:
        points.append((FULL_SPEED_C, before))
    return points + [(FULL_SPEED_C, 100), (TEMPS[-1], 100)]


def plot(config, base_profile, oem=None, software_quiet=False):
    mode = effective_mode(config['mode'], base_profile)
    series = []
    preset = {'standard': 'normal', 'quiet': 'slow', 'performance': 'fast'}.get(mode)
    if oem and preset:
        series = [{'label': fan_tables.SENSORS[name], 'points': points}
                  for name, points in oem[preset].items()]
        points = curve_points(PERFORMANCE) if mode == 'performance' else CPU_GUARD
        series.append({'label': 'CPU', 'points': list(points)})
    elif mode in ('custom', 'performance') or mode == 'quiet' and software_quiet:
        values = config['curve'] if mode == 'custom' else PERFORMANCE if mode == 'performance' else QUIET
        series = [{'label': 'CPU', 'points': curve_points(values)}]
    elif mode == 'manual':
        series = [{'label': 'CPU', 'points': [(TEMPS[0], config['percent']), (FULL_SPEED_C, config['percent']),
                                             (FULL_SPEED_C, 100), (TEMPS[-1], 100)]}]
    return {'mode': mode, 'editable': mode == 'custom', 'series': series,
            'firmware': not bool(series)}


def validate(config):
    data = {**DEFAULT, **config}
    if data['mode'] not in MODES:
        raise ValueError('风扇模式无效')
    for name, low, high in [('percent', 20, 100), ('response', 1, 20)]:
        if type(data[name]) is not int or not low <= data[name] <= high:
            raise ValueError('风扇设置超出范围')
    curve = data['curve']
    if (not isinstance(curve, list) or len(curve) != len(TEMPS)
            or any(type(v) is not int or not 20 <= v <= 100 for v in curve)
            or sorted(curve) != curve or curve[-1] != 100):
        raise ValueError('曲线须随温度持平或上升，85 °C 时达到 100%')
    return data


def interpolate(temp, values):
    for index in range(1, len(TEMPS)):
        if temp <= TEMPS[index]:
            low = index - 1
            fraction = max(0, (temp - TEMPS[low]) / (TEMPS[index] - TEMPS[low]))
            return values[low] + fraction * (values[index] - values[low])
    return values[-1]


class Controller:
    def __init__(self):
        self.filtered = self.stamp = self.mode = None
        self.last_percent = self.lower_since = self.renewed_at = None
        self.engaged = False
        self.profile_owned = False
        self.settings = ConfigReader()
        self.oem = fan_tables.load()
        self.sensor_filtered = {}
        self.temperature_reader = fan_tables.TemperatureReader()
        self.plot_key = self.plot_value = None
        self.reset_sampling()

    def reset_sampling(self):
        self.previous_cold = None
        self.reusable = False

    def cold_sample(self, key, points, temp, now):
        # Reuse at most one sample. Always poll the live CPU temperature.
        previous = self.previous_cold
        if not self.reusable or previous is None:
            return None
        self.reusable = False
        old_key, stamp, cpu, feedback, temperatures = previous
        if (old_key == key and 0 <= now - stamp < 3 and abs(cpu - temp) <= 4
                and self.temperature_reader.current(points)):
            return feedback, temperatures
        return None

    def remember_cold(self, key, points, temp, now, feedback, sensors):
        if not all(value < points[name][0][0] - 4 for name, value in sensors.items()):
            self.reset_sampling()
            return
        if self.previous_cold is not None:
            old_key, stamp, cpu, old_feedback, old_sensors = self.previous_cold
            self.reusable = (old_key == key and 0 < now - stamp < 5 and abs(cpu - temp) <= 4
                             and old_feedback == feedback and old_sensors.keys() == sensors.keys()
                             and all(abs(old_sensors[k] - v) <= 1 for k, v in sensors.items()))
        self.previous_cold = (key, now, temp, feedback, sensors.copy())

    def release(self):
        self.reset_sampling()
        if self.engaged:
            (FIRMWARE / 'fan_pwm').write_text('0')
            self.engaged = False
        self.filtered = self.renewed_at = None
        self.sensor_filtered.clear()

    def restore(self, base_profile):
        self.release()
        if self.profile_owned:
            (FIRMWARE / 'fan_profile').write_text(str(base_profile))
            self.profile_owned = False

    def tick(self, base_profile, performance=False, light_load=False):
        config = validate(self.settings.read(CONFIG, {}))
        if performance:
            config = {**config, 'mode': 'performance'}
        mode = config['mode']
        resolved = effective_mode(mode, base_profile)
        if resolved != self.mode:
            self.filtered = None
            self.sensor_filtered.clear()
        self.mode = resolved
        state = {**config, 'available': False, 'error': ''}
        try:
            software_quiet = (FIRMWARE / 'software_quiet_curve').read_text().strip() == '1'
        except OSError:
            software_quiet = False
        oem = self.oem if software_quiet else None
        plot_key = (config['mode'],config['percent'],tuple(config['curve']),base_profile,software_quiet)
        preset = {'standard': 'normal', 'quiet': 'slow', 'performance': 'fast'}.get(resolved)
        oem_active = bool(oem and preset)
        cached = temp = key = None
        if light_load and oem_active and resolved in ('quiet', 'standard'):
            temp = int((FIRMWARE / 'package_temperature_c').read_text())
            if 0 < temp < 55:
                key = (plot_key, config['response'], config.get('request_id'))
                # CLOCK_BOOTTIME includes time spent suspended.
                stamp = time.clock_gettime(time.CLOCK_BOOTTIME)
                cached = self.cold_sample(key, oem[preset], temp, stamp)
        if key is None:
            self.reset_sampling()
        try:
            state['feedback'] = cached[0] if cached else int((FIRMWARE / 'fan_feedback_percent').read_text())
            state['available'] = True
        except (OSError, ValueError):
            self.restore(base_profile)
            return state
        if plot_key != self.plot_key:
            self.plot_value = plot(config,base_profile,oem,software_quiet)
            self.plot_key = plot_key
        state['plot'] = self.plot_value
        quiet_curve = software_quiet and (mode == 'quiet' or mode == 'follow' and base_profile == 1)
        if mode == 'follow' and not quiet_curve and not oem_active:
            self.restore(base_profile)
            return state
        profile = 1 if resolved == 'quiet' else 0
        # The SR3 watchdog checks temperatures independently and drops PWM
        # ownership after 8 s. Never defer adjacent renewals or a target change.
        defer = (cached is not None and self.engaged and self.profile_owned
                 and self.renewed_at is not None and 0 <= stamp - self.renewed_at < 2.7
                 and self.last_percent == state['feedback'] == 20
                 and (FIRMWARE / 'fan_pwm').read_text().strip() == '20')
        if not defer and int((FIRMWARE / 'fan_profile').read_text()) != profile:
            (FIRMWARE / 'fan_profile').write_text(str(profile))
        self.profile_owned = True
        if mode in ('quiet', 'standard') and not quiet_curve and not oem_active:
            self.release()
            return state
        if temp is None:
            temp = int((FIRMWARE / 'package_temperature_c').read_text())
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        if self.filtered is None or now - self.stamp > 8:
            self.last_percent = self.lower_since = None
        fraction = 1 if self.filtered is None or now - self.stamp > 8 else 1 - math.exp(-(now - self.stamp) / config['response'])
        if self.filtered is None or now - self.stamp > 8:
            self.filtered = temp
        else:
            self.filtered += (temp - self.filtered) * fraction
        self.stamp = now
        curve = QUIET if quiet_curve else PERFORMANCE if mode == 'performance' else config['curve']
        level = config['percent'] if mode == 'manual' else interpolate(self.filtered, curve)
        if oem_active:
            sensors = cached[1] if cached else self.temperature_reader.read(oem[preset])
            state['temperatures'] = sensors
            state['policy_source'] = 'platform-acpr'
            level = interpolate(self.filtered, PERFORMANCE) if resolved == 'performance' else fan_tables.interpolate(self.filtered, CPU_GUARD)
            for name, actual in sensors.items():
                previous = self.sensor_filtered.get(name, actual)
                filtered = previous + (actual - previous) * fraction
                self.sensor_filtered[name] = filtered
                points = oem[preset][name]
                level = max(level, fan_tables.interpolate(filtered, points))
                if points[-1][1] == 100 and actual >= points[-1][0]:
                    level = 100
        if temp >= FULL_SPEED_C:
            level = 100
        percent = max(20, min(100, (math.ceil(level / 2) if oem_active else round(level / 2)) * 2))
        if (mode != 'manual' and self.last_percent is not None
                and 0 < self.last_percent - percent <= 4):
            if self.lower_since is None:
                self.lower_since = now
            if now - self.lower_since < min(6, config['response']):
                percent = self.last_percent
        else:
            self.lower_since = None
        self.engaged = True
        if not defer or percent != self.last_percent or not 0 <= now - self.renewed_at < 2.7:
            (FIRMWARE / 'fan_pwm').write_text(str(percent))
            self.renewed_at = now
        self.last_percent = percent
        if not cached and key is not None:
            self.remember_cold(key, oem[preset], temp, stamp, state['feedback'], sensors)
        state['requested'] = percent
        return state
