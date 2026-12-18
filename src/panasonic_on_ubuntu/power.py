"""Root power policy and bounded live CPU history. No raw MSR writes."""
import errno
from functools import lru_cache
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import time
from . import power_profiles
from .hardware import capabilities
from .diagnostics import StateLog
from .state_writer import JsonWriter

CONFIG = Path('/etc/panasonic-on-ubuntu/power.json')
RUNTIME = Path('/run/panasonic-on-ubuntu')
FIRMWARE = Path('/sys/devices/platform/pou-firmware')
RAPL = Path('/sys/class/powercap/intel-rapl-mmio:0')
PROCESSOR_RAPL = Path('/sys/class/powercap/intel-rapl:0')
PSTATE = Path('/sys/devices/system/cpu/intel_pstate')
PRESETS = {
    'eco': dict(pl1=6, pl2=10, turbo=1, fan=1, profile='power-saver'),
    'balanced': dict(pl1=12, pl2=20, turbo=0, fan=0, profile='balanced'),
    'performance': dict(pl1=20, pl2=30, turbo=0, fan=0, profile='performance'),
    'adaptive': dict(pl1=20, pl2=30, turbo=0, fan=0, profile='performance'),
    'boost': dict(pl1=25, pl2=44, turbo=0, fan=0, profile='performance'),
}
SR3_PRESETS = {
    'eco': dict(pl1=8, pl2=12, turbo=1, fan=1, profile='power-saver', cutoff_c=85),
    'balanced': dict(pl1=15, pl2=28, turbo=0, fan=0, profile='balanced', cutoff_c=85),
    'performance': dict(pl1=28, pl2=55, turbo=0, fan=0, profile='performance', cutoff_c=85),
    'adaptive': dict(pl1=35, pl2=55, turbo=0, fan=0, profile='performance',
                     label='最高性能', processor_guard=True,
                     target_c=83, cutoff_c=85, fan_policy='performance'),
}


def model_presets():
    dmi = Path('/sys/class/dmi/id')
    model, bios = read(dmi/'product_name'), read(dmi/'bios_version')
    info = capabilities({'product_name':model, 'bios_version':bios,
                         'product_sku':read(dmi/'product_sku')})
    return {'sv7':PRESETS, 'sr3':SR3_PRESETS}.get(info['model'], {})


def read(path, default=None):
    try:
        return path.read_text().strip()
    except OSError:
        return default


def processor_limits():
    """Read the separate processor RAPL constraints without changing them."""
    limits = {}
    for index, key in ((0, 'pl1_w'), (1, 'pl2_w')):
        try:
            value = int(read(PROCESSOR_RAPL / f'constraint_{index}_power_limit_uw')) / 1e6
        except (TypeError, ValueError):
            continue
        if 0 < value <= 200:
            limits[key] = value
    return limits


def boot_ceiling(current, short_limit, limits):
    """Allow only this boot's verified envelope over the stock MMIO baseline."""
    if current != 28 or short_limit != 55 or limits != {'pl1_w':35,'pl2_w':55}:
        return current
    try:
        path=RUNTIME/'boot-power-envelope.json'
        stat=path.stat()
        if stat.st_uid!=0 or stat.st_mode & 0o022:
            return current
        value=json.loads(path.read_text())
        dmi=Path('/sys/class/dmi/id')
        from .boot_unlock import supported
        if (value.get('boot_id')==read(Path('/proc/sys/kernel/random/boot_id'))
                and value.get('sku')==read(dmi/'product_sku')
                and value.get('bios')==read(dmi/'bios_version')
                and read(dmi/'product_name')=='CFSR3-1'
                and supported(value['sku'],value['bios'])
                and value.get('generation',0)>0
                and (value.get('pl1_w'),value.get('pl2_w'),value.get('baseline_pl1_w'),
                     value.get('baseline_pl2_w'))==(35,55,28,55)):
            return 35
    except (OSError,ValueError,TypeError,KeyError):
        pass
    return current


@lru_cache(maxsize=16)
def writer(path, mode):
    return JsonWriter(path,mode)


def atomic(path, value, mode=0o644):
    writer(path,mode).write(value)


def status():
    try:
        data = json.loads((RUNTIME / 'power.json').read_text(), parse_constant=lambda _: None)
        if not isinstance(data, dict):
            raise ValueError('Invalid power snapshot')
        now = time.time()
        stamp = data.get('timestamp')
        sample = data.get('sample')
        received = sample.get('received') if isinstance(sample, dict) else None
        data['stale'] = (type(stamp) not in (float, int) or not -2 <= now - stamp <= 12
                         or type(received) not in (float, int)
                         or not 0 <= time.monotonic() - received <= 8)
        # A sample count alone cannot bound the time window across suspend.
        rows = data.get('history')
        data['history'] = [
            row for row in rows if isinstance(row, list) and len(row) >= 2
            and type(row[0]) in (int, float) and now - 300 <= row[0] <= now + 2
        ] if isinstance(rows, list) else []
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return {'mode': 'system', 'stale': True, 'history': [], 'error': '监控服务尚未启动'}


THERMAL = Path('/sys/class/thermal')


@lru_cache(maxsize=1)
def package_zones(root, generation):
    # Thermal zone registration changes the directory metadata. Never cache a temperature.
    return tuple(zone for zone in root.glob('thermal_zone*')
                 if read(zone / 'type') == 'x86_pkg_temp')


def temperature():
    try:
        info = THERMAL.stat()
        zones = package_zones(THERMAL, (info.st_ino, info.st_mtime_ns))
        if zones and all(read(zone / 'type') == 'x86_pkg_temp' for zone in zones):
            return max(int(read(zone / 'temp')) for zone in zones) / 1000
    except (OSError, TypeError, ValueError):
        pass
    package_zones.cache_clear()
    return None


def thermal_target(current, ceiling, temp, target_c=90, cutoff_c=94):
    """Use model-specific hysteresis while retaining silicon and thermald limits."""
    if temp is None or temp >= cutoff_c:
        return min(6,ceiling)
    if temp >= target_c:
        return min(ceiling,max(min(6,ceiling),current-2))
    if temp <= target_c-4:
        return min(ceiling, current + 1)
    return min(current,ceiling)


def fixed_overheated(temp, measured, cutoff):
    if temp is None or not 0 < temp < cutoff:
        return True
    sampled = (measured or {}).get('temperature')
    return (sampled is not None and 0 <= time.monotonic() - measured['received'] < 8
            and sampled >= cutoff)


def valid_counters(values):
    limits={'PkgWatt':(0,200),'Bzy_MHz':(0,10000),'Avg_MHz':(0,10000),'Busy%':(0,100.1),'PkgTmp':(0,110)}
    return all(key in values and math.isfinite(values[key]) and low<=values[key]<=high for key,(low,high) in limits.items())


def counter_sample(header, row):
    fields = dict(zip(header, row))
    values = {k: float(fields[k]) for k in ('PkgWatt', 'Bzy_MHz', 'Avg_MHz', 'Busy%', 'PkgTmp')}
    if not valid_counters(values):
        return None
    try:
        platform = float(fields.get('SysWatt', 'nan'))
    except ValueError:
        platform = None
    return {'received': time.monotonic(), 'watts': values['PkgWatt'], 'busy_mhz': values['Bzy_MHz'],
            'average_mhz': values['Avg_MHz'], 'busy_percent': values['Busy%'], 'temperature': values['PkgTmp'],
            'platform_w': platform if platform is not None and math.isfinite(platform) and 0 < platform <= 1000 else None}


def permit_ec_lease(temp, fresh, active, cooling):
    return bool(fresh and temp is not None and not cooling and temp < (92 if active else 86))


def boost_ceiling(current, msr_limit):
    # Only the validated stock 20 W or higher policy is overridden. A lower
    # external limit remains authoritative; Intel's 25 W cTDP-up is the ceiling.
    return min(25, msr_limit, current if current < 20 else 25)


def notify(message):
    address = os.environ.get('NOTIFY_SOCKET')
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect('\0' + address[1:] if address.startswith('@') else address)
            sock.sendall(message.encode())


class SupplyGuard:
    """Reduce high-performance requests only on repeated measured battery assist."""
    def __init__(self):
        self.stamp = self.limit = None
        self.count = self.stable = 0

    def update(self, record, now, ceiling, current):
        try:
            stamp = record['timestamp']
            sample = record['sample']
            watts = sample['watts']
            valid = (type(stamp) in (float, int) and 0 <= now-stamp <= 12
                     and not record['error'] and record['driver_mode'] in (0, 1)
                     and record['phase'] not in ('maintenance-drain', 'maintenance-pause')
                     and sample['present'] is True
                     and (sample.get('ac') is True or sample.get('usb_online') is True)
                     and type(watts) in (float, int) and 0 <= watts <= 150
                     and sample['status'] in ('Charging','Discharging','Full','Not charging'))
        except (KeyError, TypeError, OverflowError):
            valid = False
        if not valid:
            self.__init__()
            return ceiling
        if self.stamp is not None and not 0 <= stamp-self.stamp <= 12:
            self.__init__()
        if stamp != self.stamp:
            self.stamp = stamp
            draining = sample['status'] == 'Discharging'
            if draining and watts >= 2:
                self.stable = 0
                self.count += 1
                if self.count >= 2:
                    self.limit = max(10, min(current, self.limit or ceiling)-min(5, math.ceil(watts)))
            else:
                self.count = 0
                # Battery assist often stops for just one sample after a cut.
                # Do not restore short bursts until the input has settled.
                self.stable = 0 if draining and watts >= 0.5 else min(2, self.stable + 1)
                if self.limit is not None and self.stable >= 2:
                    self.limit = self.limit + 1 if self.limit + 1 < ceiling else None
        return min(ceiling, self.limit or ceiling)


class Controller:
    def __init__(self):
        self.baseline = None
        self.last = {}
        self.mode = 'system'
        self.ceiling = self.target = 0
        self.short_ceiling = None
        self.error = ''
        self.cool_until = 0
        self.guard_tripped = False
        self.presets = {}
        self.temperature_target = 90
        self.temperature_cutoff = 94
        self.guard_short_burst = False
        self.supply = SupplyGuard()
        self.limit_reason = ''
        self.fixed_cool_samples = 0
        self.fixed_clamped = False
        self.last_ramp_sample = None

    def write(self, path, value):
        # Persist ownership before changing hardware, including a process kill
        # between the sysfs write and its readback.
        name = str(path)
        previous = self.last.get(name)
        if self.baseline:
            pending = self.baseline.setdefault('previous', {})
            if name in self.baseline['files'] and previous is not None and previous != str(value):
                pending[name] = previous
            atomic(RUNTIME / 'baseline.json', {**self.baseline, 'last': {**self.last, name: str(value)}}, 0o600)
        self.last[name] = str(value)
        path.write_text(str(value) + '\n')
        actual = read(path)
        if actual != str(value):
            if actual is None:
                raise OSError(f'{path.name}: 暂时无法读回')
            raise RuntimeError(f'{path.name}: 请求 {value}，读回 {actual}')
        if self.baseline:
            pending.pop(name, None)

    def restore(self):
        # A partially restored policy must never renew EC leases on the next tick.
        self.mode = 'system'
        # Always release the EC lease, even if earlier writes only partly succeeded.
        if self.baseline:
            errors = []
            try:
                if read(FIRMWARE / 'performance_lease') == '1':
                    self.write(FIRMWARE / 'performance_lease', 0)
                elif read(FIRMWARE / 'power_limits_enabled') == '0':
                    self.write(FIRMWARE / 'power_limits_enabled', 1)
            except OSError as exc:
                errors.append(str(exc))
            for name, old in self.baseline['files'].items():
                try:
                    # Do not overwrite a stricter limit imposed externally.
                    current = read(Path(name))
                    if current is None and name in self.last:
                        raise OSError(f'{name}: 设备暂时不可读')
                    if current is not None and current in (self.last.get(name), self.baseline.get('previous', {}).get(name)):
                        Path(name).write_text(old + '\n')
                except OSError as exc:
                    errors.append(str(exc))
            profile_error = None
            try:
                current_profile = power_profiles.get_active()
                if current_profile == self.baseline.get('last_profile'):
                    power_profiles.set_active(self.baseline['profile'])
            except power_profiles.ProfileError as exc:
                profile_error = exc
            if errors:
                raise OSError('; '.join(errors))
            if profile_error:
                raise profile_error
            (RUNTIME / 'baseline.json').unlink(missing_ok=True)
            self.baseline = None
            self.last = {}
        self.mode = 'system'

    def active_performance_limit(self):
        if (self.mode != 'performance' or self.error or not self.baseline
                or not self.presets.get('adaptive', {}).get('processor_guard')):
            return None
        nominal = self.presets['performance']['pl1']
        path = RAPL / 'constraint_0_power_limit_uw'
        expected = str(int(nominal * 1e6))
        if self.target == nominal and self.last.get(str(path)) == expected and read(path) == expected:
            return nominal
        return None

    def apply(self, mode, measured=None):
        previous_limit = self.active_performance_limit() if mode == 'adaptive' else None
        if previous_limit is None:
            self.restore()
        try:
            self.apply_preset(mode, measured, previous_limit)
        except Exception:
            self.restore()
            raise

    def apply_preset(self, mode, measured, previous_limit):
        self.fixed_cool_samples = 0
        self.fixed_clamped = False
        self.last_ramp_sample = None
        self.error = ''
        if mode == 'system':
            return
        if mode == 'thermal':
            raise RuntimeError('EC 解限温控档暂停：正在排查光驱切换与负载测试期间的系统无响应。')
        if mode not in PRESETS:
            raise ValueError('未知 CPU 预设')
        self.presets = model_presets()
        if mode not in self.presets:
            raise ValueError('高级功耗预设尚未在此机型验证')
        temp = temperature()
        enabled = read(RAPL / 'enabled')
        if enabled == '0':
            raise RuntimeError('外部策略已关闭 MMIO RAPL')
        if enabled != '1' or (temp is None and previous_limit is None):
            raise OSError('缺少已启用的 MMIO RAPL 或 CPU 温度接口')
        if mode == 'boost' and read(FIRMWARE / 'performance_lease_version') != '1':
            raise RuntimeError('增强性能需要带独立温度保护的固件模块 0.4.0 或更新版')
        if mode == 'boost' and 'i5-8250U' not in Path('/proc/cpuinfo').read_text():
            raise RuntimeError('25 W 增强档目前只验证了本机的 i5-8250U')
        paths = [RAPL / f'constraint_{i}_power_limit_uw' for i in (0, 1)]
        paths += [PSTATE / 'no_turbo', FIRMWARE / 'fan_profile']
        files = {str(p): p.read_text().strip() for p in paths}
        active_profile = power_profiles.get_active()
        profile = active_profile
        if previous_limit is not None:
            # Carry the rollback baseline forward only for settings we still own.
            if files[str(paths[0])] != self.last.get(str(paths[0])):
                previous_limit = None
            for name, current in files.items():
                if self.last.get(name) == current:
                    files[name] = self.baseline['files'][name]
            if active_profile == self.baseline.get('last_profile'):
                profile = self.baseline['profile']
        preset = self.presets[mode]
        self.supply = SupplyGuard()
        self.limit_reason = ''
        self.temperature_target = preset.get('target_c', 90)
        self.temperature_cutoff = preset.get('cutoff_c', 94)
        self.guard_short_burst = mode == 'adaptive' and 'cutoff_c' in preset
        if any(not files[str(p)].isdecimal() for p in paths[:2]):
            raise OSError('RAPL 接口暂时不可读')
        if any(int(files[str(p)]) <= 0 for p in paths[:2]):
            raise RuntimeError('RAPL 功率限制未启用或不可用，未接管 CPU')
        ceiling = int(files[str(paths[0])])/1e6
        short_limit = min(preset['pl2'], int(files[str(paths[1])])/1e6)
        if preset.get('processor_guard'):
            limits = processor_limits()
            if len(limits) != 2:
                raise OSError('处理器功率上限暂时不可读')
            ceiling = boot_ceiling(ceiling, short_limit, limits)
            ceiling = min(ceiling, limits['pl1_w'])
            short_limit = min(short_limit, limits['pl2_w'])
            ceiling = min(ceiling, short_limit)
        if mode == 'boost':
            msr = int(read(Path('/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw'),'0'))/1e6
            if msr <= 0:
                raise RuntimeError('没有有效的处理器功率上限读数，未开启增强档')
            ceiling = min(boost_ceiling(ceiling,msr),int(files[str(paths[1])])/1e6)
            msr_short = int(read(Path('/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw'),'0'))/1e6
            if msr_short <= 0:
                raise RuntimeError('短时功率上限不可用')
            short_limit = min(short_limit,msr_short)
            ceiling = min(ceiling,short_limit)
        self.ceiling = min(preset['pl1'], ceiling)
        self.target = min(12,self.ceiling) if mode in ('adaptive','boost') else self.ceiling
        fixed_mode = mode not in ('adaptive', 'boost')
        self.short_ceiling = short_limit if fixed_mode or self.guard_short_burst else None
        if fixed_mode and fixed_overheated(temp, measured, self.temperature_cutoff):
            self.fixed_clamped = True
            self.last_ramp_sample = (measured or {}).get('received')
            self.target = min(6, self.ceiling)
            short_limit = min(short_limit, self.target)
        if mode == 'boost':
            self.short_ceiling = short_limit
            fresh = measured and time.monotonic() - measured['received'] < 8
            if permit_ec_lease(temp, fresh, False, False):
                self.target = self.ceiling
            else:
                self.target = thermal_target(self.target, self.ceiling, temp if fresh else None)
            # Unlock the short burst only after the first guarded lease succeeds.
            short_limit = self.target
        self.cool_until = 0
        self.guard_tripped = False
        self.baseline = dict(files=files, profile=profile, last_profile=preset['profile'])
        atomic(RUNTIME / 'baseline.json', {**self.baseline, 'last': self.last}, 0o600)
        if previous_limit is None or active_profile != preset['profile']:
            power_profiles.set_active(preset['profile'])
        self.write(FIRMWARE / 'fan_profile', 0 if self.fixed_clamped else preset['fan'])
        self.write(PSTATE / 'no_turbo', preset['turbo'])
        if self.guard_short_burst:
            live = temperature()
            sampled = (measured or {}).get('temperature')
            fresh = measured and 0 <= time.monotonic() - measured['received'] < 8
            cool_max = self.temperature_target - 4
            if (previous_limit is not None and previous_limit <= self.ceiling and fresh
                    and live is not None and 0 < live <= cool_max
                    and sampled is not None and 0 < sampled <= cool_max):
                self.target = previous_limit
                self.last_ramp_sample = measured['received']
            if (live is None or live <= 0 or live >= self.temperature_cutoff
                    or (fresh and sampled is not None and sampled >= self.temperature_cutoff)):
                self.target = min(6, self.ceiling)
            short_limit = min(short_limit, self.target)
        self.write(paths[1], int(short_limit*1e6))
        self.write(paths[0], int(self.target*1e6))
        self.mode = mode

    def tick(self, measured):
        if self.mode == 'system':
            return
        temp = temperature()
        fresh = measured and 0 <= time.monotonic() - measured['received'] < 8
        if self.guard_short_burst and fresh and temp is not None:
            sampled = measured.get('temperature', temp)
            temp = max(temp, sampled) if sampled is not None and 0 < sampled and 0 < temp else None
        if self.mode in ('adaptive','boost'):
            target = thermal_target(self.target, self.ceiling, temp if fresh else None,
                                    self.temperature_target, self.temperature_cutoff)
            if self.guard_short_burst and fresh:
                if self.last_ramp_sample == measured['received']:
                    target = min(target, self.target)
                self.last_ramp_sample = measured['received']
            self.target = target
        elif fixed_overheated(temp, measured, self.temperature_cutoff):
            self.fixed_clamped = True
            self.fixed_cool_samples = 0
            self.last_ramp_sample = (measured or {}).get('received')
            self.target = min(6,self.ceiling)
            if read(FIRMWARE / 'fan_profile') != '0':
                self.write(FIRMWARE / 'fan_profile', 0)
        elif self.fixed_clamped:
            sampled = (measured or {}).get('temperature')
            cool = fresh and sampled is not None and 0 < sampled < self.temperature_cutoff - 8 and temp < self.temperature_cutoff - 8
            if not cool:
                self.fixed_cool_samples = 0
            elif self.last_ramp_sample != measured['received']:
                self.last_ramp_sample = measured['received']
                self.fixed_cool_samples += 1
                if self.fixed_cool_samples >= 2:
                    self.target = min(self.ceiling, self.target + 2)
                    if self.target == self.ceiling:
                        self.fixed_clamped = False
                        if self.presets[self.mode]['fan'] and read(FIRMWARE / 'fan_profile') == '0':
                            self.write(FIRMWARE / 'fan_profile', self.presets[self.mode]['fan'])
        path = RAPL / 'constraint_0_power_limit_uw'
        actual = limit_value(path)
        if actual <= 0:
            raise RuntimeError('检测到外部关闭 RAPL 限制，已退出 CPU 接管')
        # Respect thermald/firmware reductions instead of racing them with repeated boosts.
        if actual < int(self.last.get(str(path), actual)):
            self.baseline['files'][str(path)] = str(actual)
            self.ceiling = min(self.ceiling, actual / 1e6)
            self.target = min(self.target, self.ceiling)
            self.error = '检测到外部温控降低功耗，已遵从；重新选择模式可重新评估。'
        source = self.ceiling
        if self.mode in ('performance', 'adaptive') and self.temperature_cutoff == 85:
            try:
                care = json.loads((RUNTIME/'battery-care.json').read_text())
            except (OSError, ValueError):
                care = {}
            source = self.supply.update(care, time.time(), self.ceiling, self.target)
        desired = int(min(self.target, source)*1e6)
        self.limit_reason = ''
        if temp is None or not fresh:
            self.limit_reason = '等待温度采样'
        elif self.fixed_clamped or temp >= self.temperature_target:
            self.limit_reason = '温度保护'
        elif source < self.ceiling and source <= self.target:
            self.limit_reason = '接电时电池持续放电'
        elif self.target < self.ceiling:
            self.limit_reason = '逐步调节'
        elif self.ceiling < self.presets.get(self.mode, {}).get('pl1', 0):
            self.limit_reason = '平台上限'
        if actual != desired:
            self.write(path, desired)
        allowed = self.mode not in ('adaptive', 'boost') and not self.fixed_clamped
        if self.mode == 'boost':
            active = read(FIRMWARE / 'performance_lease') == '1'
            reason = read(FIRMWARE / 'lease_reason')
            if reason in ('temperature','sensor') and not self.guard_tripped:
                self.guard_tripped = True
                self.cool_until = time.monotonic() + 60
                self.error = '内核已恢复固件限制，冷却至少 60 秒后重新评估。'
            if reason == 'active':
                self.guard_tripped = False
            allowed = self.target > 6 and permit_ec_lease(temp, fresh, active, time.monotonic() < self.cool_until)
            if allowed:
                # Renewal changes a deadline; the kernel independently reads DTS.
                try:
                    self.write(FIRMWARE / 'performance_lease', 1)
                except OSError as exc:
                    allowed = False
                    if exc.errno == errno.EBUSY:
                        # PM notifiers block renewal before userspace is frozen.
                        # Keep the selected policy; retry after fresh wake samples.
                        self.error = '等待系统睡眠切换完成，固件限制保持开启。'
                    elif exc.errno == errno.EAGAIN:
                        self.guard_tripped = True
                        self.cool_until = time.monotonic() + 60
                        self.error = '内核已恢复固件限制，冷却至少 60 秒后重新评估。'
                    else:
                        raise
                else:
                    if self.error.startswith(('内核已恢复','等待系统睡眠')):
                        self.error = ''
            elif active:
                self.write(FIRMWARE / 'performance_lease', 0)
        if self.guard_short_burst:
            allowed = fresh and temp is not None and temp < self.temperature_target and self.target > 6
        if self.short_ceiling is not None:
            short_path = RAPL / 'constraint_1_power_limit_uw'
            actual_short = limit_value(short_path)
            if actual_short <= 0:
                raise RuntimeError('短时功率限制已关闭')
            if actual_short < int(self.last.get(str(short_path), actual_short)):
                self.short_ceiling = min(self.short_ceiling, actual_short / 1e6)
                self.baseline['files'][str(short_path)] = str(actual_short)
            limit = self.short_ceiling if allowed else min(self.short_ceiling, self.target)
            if source < self.ceiling:
                limit = min(limit, source)
            if actual_short != int(limit * 1e6):
                self.write(short_path, int(limit * 1e6))
        atomic(RUNTIME / 'baseline.json', {**self.baseline, 'last': self.last}, 0o600)


def float_or_zero(text):
    return int(text) if text and text.isdecimal() else 0


def limit_value(path):
    value = read(path)
    if value is None or not value.isdecimal():
        raise OSError(f'{path.name}: 功率接口暂时不可读')
    return int(value)


def recover(controller=None):
    try:
        recover_cpu(controller)
    finally:
        recover_devices()


def recover_devices():
    from .ssd_power import restore as restore_ssd
    from .peripherals import restore as restore_peripherals
    for restore in (restore_ssd, restore_peripherals):
        try:
            restore()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            logging.getLogger('pou-power').warning('device restore deferred: %s', exc)


def recover_cpu(controller=None):
    p = RUNTIME / 'baseline.json'
    if not p.exists():
        return
    value = json.loads(p.read_text())
    controller = controller or Controller()
    controller.baseline = value
    controller.last = value.get('last', {})
    # Older/incomplete snapshot: restore only the bounded known file whitelist.
    allowed = {str(RAPL / f'constraint_{i}_power_limit_uw') for i in (0, 1)}
    allowed |= {str(PSTATE / 'no_turbo'), str(FIRMWARE / 'fan_profile')}
    controller.baseline['files'] = {k: v for k, v in value['files'].items() if k in allowed}
    controller.restore()


def recover_on_stop():
    try:
        recover()
    except power_profiles.ProfilesUnavailable:
        state = subprocess.run(['systemctl', 'is-system-running'], capture_output=True,
                               text=True, timeout=3)
        if state.stdout.strip() != 'stopping':
            raise
        print('系统正在关机，电源配置服务已退出。', file=sys.stderr)


class ProfileRetry:
    def __init__(self):
        self.deadline = None
        self.delay = 2
        self.profiles_unavailable = False

    def failed(self, error, now):
        self.profiles_unavailable = isinstance(error, power_profiles.ProfilesUnavailable)
        if isinstance(error, OSError) or self.profiles_unavailable:
            self.deadline = now + self.delay
            self.delay = min(60, self.delay * 2)
        else:
            self.deadline = None

    def due(self, now):
        return self.deadline is not None and now >= self.deadline


def run():
    RUNTIME.mkdir(mode=0o755, exist_ok=True)
    log = logging.getLogger('pou-power')
    log.setLevel(logging.INFO)
    directory=Path('/var/log/panasonic-on-ubuntu')
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    handler=RotatingFileHandler(directory/'power.log',maxBytes=1024*1024,backupCount=2)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    log.addHandler(handler)
    log.info('service start; pid=%s',os.getpid())
    controller = Controller()
    try:
        recover(controller)
    except (OSError, power_profiles.ProfilesUnavailable) as exc:
        log.warning('startup restore deferred: %s', exc)
    from .fan import Controller as FanController
    fan = FanController()
    available_presets = model_presets()
    state_writer = JsonWriter(RUNTIME/'power.json',heartbeat=5)
    def base_fan():
        if controller.mode in controller.presets:
            if controller.fixed_clamped:
                return 0
            return controller.presets[controller.mode]['fan']
        try:
            return int(json.loads(Path('/etc/panasonic-on-ubuntu/fan.json').read_text())['profile'])
        except (OSError, ValueError, KeyError):
            return int(read(FIRMWARE / 'original_fan_profile', '0'))
    stopping = False
    from .peripherals import Controller as PeripheralController, restore as restore_peripherals
    peripherals=PeripheralController()
    from .ssd_power import Controller as SSDController, restore as restore_ssd
    ssd = SSDController()
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # turbostat uses Intel hardware counters and handles model-specific scaling.
    process = None
    selector = selectors.DefaultSelector()
    RUNTIME.mkdir(parents=True,exist_ok=True)
    wake_path = RUNTIME / 'power-wakeup.sock'
    wake_path.unlink(missing_ok=True)
    wake = socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM)
    wake.bind(str(wake_path))
    wake_path.chmod(0o600)
    selector.register(wake,selectors.EVENT_READ)
    measured, header, history, buffer = None, [], [], ''
    last_start=0
    def close_sampler():
        nonlocal process
        if process is None:return
        try:selector.unregister(process.stdout)
        except KeyError:pass
        if process.poll() is None:
            process.terminate()
            try:process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill();process.wait(timeout=1)
        process.stdout.close()
        process=None
    def start_sampler(reason):
        nonlocal process,measured,header,buffer,last_start
        close_sampler()
        measured,header,buffer=None,[],''
        last_start=time.monotonic()
        log.info('starting hardware sampler: %s',reason)
        try:
            # A missing powercap psys directory does not mean the counter is
            # unavailable. Let turbostat probe its own perf/MSR sources.
            columns = 'Busy%,Bzy_MHz,Avg_MHz,PkgWatt,PkgTmp,SysWatt'
            process=subprocess.Popen(['/usr/bin/turbostat','--quiet','--Summary','--interval','2','--show',columns,'--out','/dev/stdout'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,bufsize=0)
            selector.register(process.stdout,selectors.EVENT_READ)
        except OSError as exc:log.warning('sampler start failed: %s',exc)
    start_sampler('service start')
    from . import pd_request
    pd_stop = pd_request.start(atomic)
    previous_config = None
    retry = ProfileRetry()
    desired_mode = None
    request_id = None
    records = StateLog()
    wall_offset=time.time()-time.monotonic()
    # Optical lifecycle is managed by its independent system service.
    # A service restart can leave a recent sample from the previous instance.
    (RUNTIME/'power.json').unlink(missing_ok=True)
    notify('READY=1')
    try:
        while not stopping:
            new_offset=time.time()-time.monotonic()
            if abs(new_offset-wall_offset)>5:
                start_sampler('resume or clock change')
                package_zones.cache_clear()
                fan.temperature_reader.paths.clear()
                fan.reset_sampling()
                ssd.invalidate()
            wall_offset=new_offset
            sampling_age=time.monotonic()-(measured['received'] if measured else last_start)
            if time.monotonic()-last_start>5 and (process is None or process.poll() is not None or sampling_age>12):
                start_sampler('process exit or missing samples')
            config = read(CONFIG, '{}')
            changed = config != previous_config
            if changed or retry.due(time.monotonic()):
                if changed:
                    retry = ProfileRetry()
                previous_config = config
                retry.deadline = None
                try:
                    request = json.loads(config)
                    request_id = request.get('request_id')
                    desired_mode = request.get('mode', 'system')
                    controller.apply(desired_mode,measured)
                    log.info('mode=%s target=%s',controller.mode,controller.target)
                except (power_profiles.ProfilesUnavailable, OSError) as exc:
                    controller.error = str(exc)
                    retry.failed(exc,time.monotonic())
                    log.warning('power apply deferred: %s', exc)
                except Exception as exc:
                    controller.error = str(exc)
                    log.warning('config rejected: %s',exc)
                handler.flush()
                os.fsync(handler.stream.fileno())
            requested = changed
            for key, _ in selector.select(timeout=0 if changed else 2.05):
                if key.fileobj is wake:
                    wake.recv(64)
                    requested = True
                    continue
                chunk = os.read(key.fileobj.fileno(), 16384).decode(errors='replace')
                if not chunk:
                    selector.unregister(key.fileobj)
                buffer += chunk
                while '\n' in buffer:
                    line, buffer = buffer.split('\n', 1)
                    line = line.split()
                    if 'PkgWatt' in line:
                        header = line
                    elif len(line) == len(header) and header:
                        try:
                            new_sample = counter_sample(header, line)
                            if new_sample is None:
                                log.warning('invalid hardware-counter sample discarded')
                                continue
                            measured = new_sample
                            history.append([time.time(), measured['watts'], measured['busy_mhz'], measured['temperature'], measured['platform_w']])
                            history = history[-150:]
                        except (ValueError, KeyError):
                            pass
            try:
                controller.tick(measured)
                if controller.mode != 'system':
                    retry.delay = 2
            except Exception as exc:
                controller.error = str(exc)
                try:
                    controller.restore()
                except (OSError, RuntimeError) as restore_error:
                    log.warning('restore deferred: %s', restore_error)
                retry.failed(exc,time.monotonic())
            fresh = measured and time.monotonic() - measured['received'] < 8
            state = dict(timestamp=time.time(), mode=controller.mode, error=controller.error or ('' if fresh else '正在恢复硬件采样，暂不显示过期读数'), sample=measured if fresh else None, history=history, source='Linux turbostat · RAPL / APERF / MPERF', target_w=controller.target if controller.mode != 'system' else None, temperature_target=controller.temperature_target if controller.mode in ('adaptive','boost') else None)
            state['ec_lease'] = read(FIRMWARE / 'performance_lease') == '1'
            state['lease_reason'] = read(FIRMWARE / 'lease_reason')
            state['kernel_guard_c'] = int(read(Path('/sys/module/pou_firmware/parameters/lease_cutoff_c'),'0')) or None
            state['limit_reason'] = controller.limit_reason if controller.mode != 'system' else ''
            state['maximum_w'] = controller.ceiling if controller.mode != 'system' else None
            state['requested_mode'] = desired_mode
            state['restore_pending'] = controller.mode == 'system' and controller.baseline is not None
            state['retry_pending'] = retry.deadline is not None
            state['profile_retry_pending'] = retry.deadline is not None and retry.profiles_unavailable
            state['request_id'] = request_id
            state['presets'] = available_presets if (FIRMWARE/'fan_profile').exists() else {}
            state['processor_limits'] = processor_limits()
            state['pl1_w'] = float_or_zero(read(RAPL / 'constraint_0_power_limit_uw')) / 1e6 or None
            state['pl2_w'] = float_or_zero(read(RAPL / 'constraint_1_power_limit_uw')) / 1e6 or None
            state['no_turbo'] = read(PSTATE / 'no_turbo')
            try:
                performance_fan = controller.presets.get(controller.mode, {}).get('fan_policy') == 'performance'
                light_load = (not requested and not controller.fixed_clamped and not controller.error
                              and controller.mode in ('balanced', 'eco') and fresh
                              and 0 <= time.monotonic() - measured['received'] < 3
                              and measured['busy_percent'] < 10 and measured['watts'] < 8
                              and 0 < measured['temperature'] < 55)
                state['fan'] = fan.tick(base_fan(), performance=performance_fan, light_load=light_load)
            except (OSError, ValueError, TypeError) as exc:
                try:
                    fan.release()
                except OSError:
                    pass  # Kernel releases an unrenewed request independently.
                from .fan import CONFIG as fan_config
                try:
                    fan_id = json.loads(fan_config.read_text()).get('request_id')
                except (OSError, ValueError):
                    fan_id = None
                state['fan'] = {'error': str(exc), 'available': False, 'request_id': fan_id}
            state_writer.write(state)
            try:
                peripherals.tick(controller.mode)
            except Exception as exc:
                log.warning('peripheral policy: %s',exc)
            try:
                ssd.tick(controller.mode)
            except (OSError, ValueError, RuntimeError) as exc:
                log.warning('SSD power policy: %s', exc)
            fan_state = state.get('fan', {})
            record_key = (state['mode'], state['error'], state['request_id'], state['ec_lease'],
                          state['lease_reason'], fan_state.get('mode'), fan_state.get('error'))
            if records.due(record_key, time.monotonic()):
                log.info('%s',json.dumps({k:v for k,v in state.items() if k!='history'},ensure_ascii=False))
                handler.flush()
            notify('WATCHDOG=1')
    finally:
        if pd_stop is not None:
            pd_stop.set()
        close_sampler()
        selector.close()
        wake.close()
        wake_path.unlink(missing_ok=True)
        try:
            fan.restore(base_fan())
        except OSError as exc:
            log.warning('fan restore: %s', exc)
        try:
            controller.restore()
        except power_profiles.ProfileError as exc:
            log.warning('power profile restore deferred; snapshot retained: %s', exc)
        recover_devices()
        log.info('service stopped; pending profile restore=%s', controller.baseline is not None)


if __name__ == '__main__':
    try:
        if len(sys.argv) > 1 and sys.argv[1] == 'restore':
            recover_on_stop()
        else:
            run()
    except power_profiles.ProfileError as exc:
        # Expected service shutdown/unavailability is not an Apport exception.
        try:
            print(str(exc), file=sys.stderr)
        except BrokenPipeError:
            pass
        raise SystemExit(1)
