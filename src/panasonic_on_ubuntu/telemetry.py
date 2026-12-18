"""Read-only live desktop metrics. Network names stay in the local session."""
import json
import math
import os
from pathlib import Path
import time
import shutil
import gi

gi.require_version('NM', '1.0')
from gi.repository import NM, Gio, GLib
from .battery import snapshot, history
from .firmware import status as firmware_status
from .desktop import backlight
from .power import status as power_status
from .optical import status as optical_status
from .peripherals import status as peripheral_status
from .power_profiles import current_or_none
from .proc_metrics import cpu_counters, memory_usage


def network():
    from .session_metrics import desktop
    return desktop('network',network_snapshot)


def network_snapshot(client):
    result = {'enabled': client.wireless_get_enabled(), 'hardware': client.wireless_hardware_get_enabled(), 'available': False, 'connected': False, 'nearby': []}
    devices = [d for d in client.get_devices() if isinstance(d, NM.DeviceWifi)]
    if not devices:
        return result
    device = next((d for d in devices if d.get_active_access_point()), devices[0])
    interface = device.get_iface()
    result.update(available=True, interface=interface)
    ap = device.get_active_access_point()
    def name(point):
        ssid = point.get_ssid()
        return NM.utils_ssid_to_utf8(ssid.get_data()) if ssid else '隐藏网络'
    if ap:
        result.update(connected=True, ssid=name(ap), signal=ap.get_strength(), frequency=ap.get_frequency(), rate_mbps=round(device.get_bitrate()/1000, 1), secure=bool(ap.get_flags() or ap.get_wpa_flags() or ap.get_rsn_flags()))
    ip = device.get_ip4_config()
    result['addresses'] = [a.get_address() for a in ip.get_addresses()] if ip else []
    result['gateway'] = ip.get_gateway() if ip else None
    points = sorted(device.get_access_points(), key=lambda a: a.get_strength(), reverse=True)
    seen = set()
    for point in points:
        ssid = name(point)
        if ssid in seen:
            continue
        seen.add(ssid)
        result['nearby'].append({'name': ssid, 'signal': point.get_strength(), 'secure': bool(point.get_flags() or point.get_wpa_flags() or point.get_rsn_flags())})
        if len(result['nearby']) == 7:
            break
    for key in ('rx_bytes', 'tx_bytes'):
        try:
            result[key] = int((Path('/sys/class/net') / interface / 'statistics' / key).read_text())
        except (OSError, ValueError):
            result[key] = None
    return result


def bluetooth():
    from .session_metrics import desktop, bluez_objects
    return desktop('bluetooth',lambda manager:bluetooth_snapshot(bluez_objects(manager)))


def bluetooth_snapshot(objects):
    adapters = [v['org.bluez.Adapter1'] for v in objects.values() if 'org.bluez.Adapter1' in v]
    result = {'available': bool(adapters), 'enabled': any(a.get('Powered') for a in adapters), 'devices': []}
    for interfaces in objects.values():
        device = interfaces.get('org.bluez.Device1')
        if not device or not (device.get('Paired') or device.get('Connected')):
            continue
        result['devices'].append({'name': device.get('Alias', device.get('Name', '蓝牙设备')), 'connected': bool(device.get('Connected')), 'paired': bool(device.get('Paired')), 'icon': device.get('Icon'), 'battery': interfaces.get('org.bluez.Battery1', {}).get('Percentage')})
    result['devices'].sort(key=lambda d: (not d['connected'], d['name']))
    return result


def audio():
    from .session_metrics import audio as read_audio
    return read_audio()


def system():
    total_ticks, idle_ticks = cpu_counters()
    memory_kib, memory_percent = memory_usage()
    temperatures = []
    for zone in Path('/sys/class/thermal').glob('thermal_zone*'):
        try:
            if (zone / 'type').read_text().strip() in ('x86_pkg_temp', 'acpitz'):
                temperatures.append(int((zone / 'temp').read_text()) / 1000)
        except (OSError, ValueError):
            pass
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        reply = bus.call_sync('org.freedesktop.systemd1', '/org/freedesktop/systemd1/unit/pou_2dwheelpad_2eservice',
                              'org.freedesktop.DBus.Properties', 'Get',
                              GLib.Variant('(ss)', ('org.freedesktop.systemd1.Unit', 'ActiveState')),
                              None, Gio.DBusCallFlags.NO_AUTO_START, 1500, None)
        pad_active = reply.unpack()[0] == 'active'
    except GLib.Error as exc:
        missing = Gio.DBusError.get_remote_error(exc) in (
            'org.freedesktop.DBus.Error.UnknownObject', 'org.freedesktop.systemd1.NoSuchUnit')
        pad_active = False if missing else None
    return {'cpu_total': total_ticks, 'cpu_idle': idle_ticks, 'memory_total_gb': round(memory_kib/1048576, 1), 'memory_percent': round(memory_percent), 'temperature': max(temperatures) if temperatures else None, 'profile': current_or_none(), 'pad_active': pad_active}


def optical():
    from .optical_info import collect as details
    value = optical_status()
    try:value['details'] = details(value)
    except (OSError, ValueError, TypeError):value['details'] = {}
    return value


def hardware():
    disk=shutil.disk_usage('/')
    return {'model':Path('/sys/class/dmi/id/product_name').read_text().strip(),'kernel':os.uname().release,'root_total_gb':round(disk.total/1e9,1),'root_used_gb':round(disk.used/1e9,1)}


def brightness():
    try:
        _, monitor = backlight()
        return round((monitor['value']-monitor['min'])*100/(monitor['max']-monitor['min']))
    except Exception:
        return None


SCOPES = {
    'home': ('battery', 'care', 'power', 'firmware', 'network', 'bluetooth', 'audio', 'system', 'brightness'),
    'overview': ('battery', 'power', 'network', 'system', 'hardware'),
    'battery': ('battery', 'care'),
    'cpu': ('power', 'peripherals', 'system', 'ssd_power', 'optical'),
    'power': ('power', 'system', 'firmware', 'peripherals', 'ssd_power', 'optical'),
    'fan': ('power', 'firmware'),
    'network': ('network', 'peripherals'),
    'bluetooth': ('bluetooth',),
    'audio': ('audio',),
    'display': ('brightness',),
    'touchpad': ('system',),
    'storage': ('hardware', 'peripherals', 'ssd_power'),
    'face': ('face',),
}


def history_points(data, samples):
    from .power_summary import number
    points = []
    charge_points = []
    discharge_points = []
    for sample in samples:
        packs = sample.get('batteries')
        stamp = sample.get('timestamp')
        if not packs or not isinstance(stamp, (float, int)) or not data['timestamp']-86400 <= stamp <= data['timestamp']:
            continue
        battery = packs[0]
        fields = battery.get('fields', {})
        capacity = number(fields, 'capacity')
        if capacity is not None and 0 <= capacity <= 100:
            points.append([stamp, capacity])
        if stamp >= data['timestamp'] - 3600:
            watts = battery.get('metrics', {}).get('battery_power_w')
            status = fields.get('status', {}).get('value')
            if isinstance(watts, (float, int)) and math.isfinite(watts) and status in ('Charging','Full','Discharging','Not charging'):
                charge_points.append([stamp, abs(watts) if status == 'Charging' else 0])
                discharge_points.append([stamp, abs(watts) if status == 'Discharging' else 0])
    stride = max(1, (len(points)+179)//180)
    data['battery_history'] = points[::stride]
    if points and data['battery_history'][-1] != points[-1]:
        data['battery_history'].append(points[-1])
    data['charge_power_history'] = charge_points
    data['discharge_power_history'] = discharge_points


class Collector:
    """Collect only visible sections; retain history in the panel between refreshes."""
    def __init__(self):
        self.history_cache = {}

    def cached_history(self, hours):
        now = time.monotonic()
        cached = self.history_cache.get(hours)
        if cached is None or not 0 <= now - cached[0] < 30:
            cached = (now, history(hours=hours))
            self.history_cache[hours] = cached
        return cached[1]

    def collect(self, scope='all'):
        if scope != 'all' and scope not in SCOPES:
            raise ValueError('Unknown telemetry scope')
        from .ssd_power import status as ssd_status
        from .care import status as care_status
        from .face import status as face_status
        functions = dict(battery=snapshot, firmware=firmware_status, power=power_status,
                         optical=optical, peripherals=peripheral_status, ssd_power=ssd_status,
                         care=care_status, face=face_status, hardware=hardware, network=network,
                         bluetooth=bluetooth, audio=audio, system=system, brightness=brightness)
        data = {'timestamp': time.time(), 'errors': {}, 'scope': scope}
        for name in functions if scope == 'all' else SCOPES[scope]:
            try:
                if name == 'firmware' and scope != 'all':
                    names = ('fan_profile', 'power_limits_enabled') if scope == 'power' else ('fan_profile',)
                    data[name] = firmware_status(names=names, include_rpm=scope in ('power', 'fan'))
                else:
                    data[name] = functions[name]()
            except Exception as exc:
                data[name] = None if name == 'brightness' else {}
                data['errors'][name] = str(exc)[:200]
        if scope in ('all', 'home', 'battery'):
            from .power_summary import describe
            try:
                # The home menu only estimates remaining time over five minutes.
                # Battery charts need the full day, including after a page change.
                samples = self.cached_history(0.1 if scope == 'home' else 24)
            except Exception as exc:
                samples = []
                data['errors']['history'] = str(exc)[:200]
            data['power_summary'] = describe(data['battery'], data['care'], samples)
            if scope != 'home':history_points(data, samples)
        return data


_collector = Collector()


def collect(scope='all'):
    return _collector.collect(scope)


def stream():
    """One unprivileged reader while a menu is open; EOF ends the process."""
    import sys
    while True:
        line = sys.stdin.readline(80)
        if not line:return
        scope = line.strip()
        if not line.endswith('\n') or scope not in SCOPES:
            raise ValueError('Invalid telemetry request')
        print(json.dumps(collect(scope), ensure_ascii=False), flush=True)
