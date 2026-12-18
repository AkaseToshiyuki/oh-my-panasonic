"""One resident icon, with native Linux controls grouped into submenus."""
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import threading
import uuid
import gi

gi.require_version('Gtk', '3.0')
gi.require_version('AyatanaAppIndicator3', '0.1')
from gi.repository import Gtk, GLib, AyatanaAppIndicator3 as AppIndicator
from .battery import history, snapshot
from .care import status as care_status
from .firmware import status as firmware_status
from .desktop import backlight
from .optical import status as optical_status
from .power import status as power_status
from .power_summary import describe
from .readings import text as reading
from .statusbar import icon_enabled


def query(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=3, env={**os.environ, 'LC_ALL': 'C'})
        return result.stdout.strip() if result.returncode == 0 else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


class Tray:
    @staticmethod
    def readout(item, title, value):
        value = reading(value)
        item.set_label(title+'：'+value if value else '')
        item.set_visible(bool(value))

    def __init__(self):
        self.busy = False
        self.indicator = AppIndicator.Indicator.new('panasonic-on-ubuntu', 'pou-empty-symbolic', AppIndicator.IndicatorCategory.HARDWARE)
        self.indicator.set_title('Oh My Panasonic')
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.menu = Gtk.Menu()
        self.summary = self.item(self.menu, '读取电池…', sensitive=False)
        self.menu.append(Gtk.SeparatorMenuItem())
        battery = self.submenu('电源与电池')
        self.charge_status = self.item(battery, '充电状态', sensitive=False)
        self.watts = self.item(battery, '电池功率', sensitive=False)
        self.supply = self.item(battery, '供电接口', sensitive=False)
        self.contract = self.item(battery, 'PD 协商档位', sensitive=False)
        self.pdo_choices = self.item(battery, '适配器固定档位', sensitive=False)
        self.input_power = self.item(battery, '接口实测输入功率', sensitive=False)
        self.care = self.item(battery, '电池保养状态', sensitive=False)
        self.item(battery,'立刻充满',lambda:self.control('battery','full'))
        self.battery_mode = None
        from .statusbar import FallbackReadout
        self.compact = FallbackReadout()
        self.battery_management = self.item(battery,'恢复系统电池管理',
            lambda:self.control('battery','care' if self.battery_mode=='system' else 'system'))
        self.item(battery, '电量历史与详情', lambda: self.open_app(['/usr/bin/pou', 'gui']))
        power = self.submenu('电源策略')
        self.profile = self.item(power, '电源模式', sensitive=False)
        self.profiles = {}
        for value, label in [('power-saver', '省电'), ('balanced', '均衡'), ('performance', '性能')]:
            self.profiles[value] = (self.item(power, label, lambda v=value: self.control('profile', v)), label)
        power.append(Gtk.SeparatorMenuItem())
        self.fan = self.item(power, '风扇模式', sensitive=False)
        self.fan_actions = []
        for value, label in [('standard', '标准自动曲线'), ('quiet', '静音自动曲线'), ('restore', '恢复启动时的风扇曲线')]:
            self.fan_actions.append(self.item(power, label, lambda v=value: self.control('fan', v)))
        self.performance_fan = self.item(power, '性能风扇曲线', lambda: self.control('fan', 'performance'))
        self.limits = self.item(power, '动态功率限制', sensitive=False)
        self.cpu_actions = {}
        for value, label in [('eco','极致省电'),('balanced','日常均衡'),('performance','性能'),('adaptive','温控性能'),('boost','增强性能'),('system','系统管理')]:
            self.cpu_actions[value] = (self.item(power, label, lambda v=value: self.control('cpu', v)), label)
        power.append(Gtk.SeparatorMenuItem())
        optical = power
        self.optical = self.item(optical, '读取光驱…', sensitive=False)
        self.item(optical, '开启光驱供电', lambda: self.control('optical','on'))
        self.item(optical, '关闭并启用默认省电', lambda: self.control('optical','auto'))
        self.settings(power, 'Ubuntu 电源设置', 'power')
        pad = self.submenu('触控板')
        self.pad = self.item(pad, '圆形滚动', sensitive=False)
        self.item(pad, '启用圆形滚动', lambda: self.control('enable'))
        self.item(pad, '恢复原生触控板', lambda: self.control('disable'))
        self.item(pad, '滚动速度与方向…', lambda: self.open_app(['/usr/bin/pou', 'gui']))
        self.settings(pad, '指针速度、轻触与手势', 'mouse')
        sound = self.submenu('声音')
        self.volume = self.item(sound, '输出音量', sensitive=False)
        self.item(sound, '拖动音量滑块…', lambda: self.open_app(['/usr/bin/pou','gui']))
        for label, args in [('切换扬声器静音', ['set-mute', '@DEFAULT_AUDIO_SINK@', 'toggle']),
                            ('切换麦克风静音', ['set-mute', '@DEFAULT_AUDIO_SOURCE@', 'toggle'])]:
            self.command(sound, label, ['wpctl', *args])
        self.mic = self.item(sound, '麦克风', sensitive=False)
        self.settings(sound, '输入、输出设备与音量', 'sound')
        network = self.submenu('Wi-Fi 与网络')
        self.wifi = self.item(network, 'Wi-Fi 状态', sensitive=False)
        self.item(network, '开启 Wi-Fi', lambda: self.control('wifi', 'on'))
        self.item(network, '关闭 Wi-Fi', lambda: self.control('wifi', 'off'))
        self.settings(network, '选择 Wi-Fi 网络', 'wifi')
        self.settings(network, '有线网络与 VPN', 'network')
        bluetooth = self.submenu('蓝牙')
        self.bluetooth = self.item(bluetooth, '蓝牙状态', sensitive=False)
        self.item(bluetooth, '开启蓝牙', lambda: self.control('bluetooth', 'on'))
        self.item(bluetooth, '关闭蓝牙', lambda: self.control('bluetooth', 'off'))
        self.settings(bluetooth, '连接与管理设备', 'bluetooth')
        display = self.submenu('显示与亮度')
        self.brightness = self.item(display, '内屏亮度', sensitive=False)
        self.brightness_actions = []
        for label, direction in [('提高亮度 5%', 'up'), ('降低亮度 5%', 'down')]:
            self.brightness_actions.append(self.command(display, label, ['/usr/bin/python3', '-m', 'panasonic_on_ubuntu.desktop', direction]))
        self.settings(display, '缩放、分辨率与夜灯', 'display')
        self.menu.append(Gtk.SeparatorMenuItem())
        self.settings(self.menu, '全部系统设置', None)
        self.item(self.menu, '刷新状态', self.update)
        self.menu.append(Gtk.SeparatorMenuItem())
        for title,argv in [('睡眠',['systemctl','suspend']),('休眠',['systemctl','hibernate']),
                           ('关机',['gnome-session-quit','--power-off']),
                           ('重启',['gnome-session-quit','--reboot'])]:
            self.command(self.menu,title,argv)
        self.item(self.menu,'进入面板',lambda:self.open_app(['/usr/bin/pou','gui']))
        self.menu.show_all()
        self.indicator.set_menu(self.menu)
        self.update()
        GLib.timeout_add_seconds(15, self.update)

    def item(self, menu, title, action=None, sensitive=True):
        item = Gtk.MenuItem(label=title)
        item.set_sensitive(sensitive)
        if action:
            item.connect('activate', lambda _: action())
        menu.append(item)
        return item

    def submenu(self, title):
        child = Gtk.Menu()
        self.item(self.menu, title).set_submenu(child)
        return child

    def command(self, menu, title, argv):
        return self.item(menu, title, lambda: self.execute(argv), bool(shutil.which(argv[0])))

    def settings(self, menu, title, panel):
        self.item(menu, title, lambda: self.open_app(['gnome-control-center', *([panel] if panel else [])]), bool(shutil.which('gnome-control-center')))

    def error(self, message):
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE, text='操作未完成')
        dialog.format_secondary_text(message[:1500])
        dialog.connect('response', lambda d, _: d.destroy())
        dialog.show()
        return False

    def open_app(self, argv):
        try:
            subprocess.Popen(['systemd-run', '--user', '--quiet', '--collect', '--unit=pou-open-' + uuid.uuid4().hex[:8], *argv])
        except OSError as exc:
            self.error(str(exc))

    def execute(self, argv):
        def worker():
            try:
                result = subprocess.run(argv, capture_output=True, text=True, timeout=120)
                if result.returncode:
                    GLib.idle_add(self.error, result.stderr.strip() or result.stdout.strip() or '授权被取消或服务不可用。')
            except (OSError, subprocess.TimeoutExpired) as exc:
                GLib.idle_add(self.error, str(exc))
            GLib.idle_add(self.refresh_once)
        threading.Thread(target=worker, daemon=True).start()

    def control(self, *args):
        self.execute(['/usr/bin/pkexec', '/usr/libexec/pou-control', *args])

    def refresh_once(self):
        self.update()
        return False

    def update(self):
        if self.busy:
            return True
        self.busy = True
        def worker():
            try:
                data = snapshot()
                samples = history(hours=0.1)
                values = {name: query(args) for name, args in {
                    'pad': ['systemctl', 'show', '--value', '--property=ActiveState', 'pou-wheelpad.service'],
                    'volume': ['wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@'],
                    'mic': ['wpctl', 'get-volume', '@DEFAULT_AUDIO_SOURCE@'],
                    'wifi': ['nmcli', 'radio', 'wifi'],
                    'bluetooth': ['bluetoothctl', 'show'],
                }.items()}
                values['care'] = care_status()
                values['display'] = describe(data, values['care'], samples)
                values['power'] = power_status()
                values['optical'] = optical_status()
                values['pad_icon'] = values['pad'] == 'active' and icon_enabled()
                values['compact'] = self.compact.collect(data, power=values['power'])
                from . import power_profiles
                try:
                    values['profile'] = power_profiles.get_active()
                    values['profiles'] = power_profiles.available()
                except power_profiles.ProfileError:
                    values['profile'], values['profiles'] = None, []
                try:
                    _, monitor = backlight()
                    values['brightness'] = round((monitor['value'] - monitor['min']) * 100 / (monitor['max'] - monitor['min']))
                except Exception:
                    values['brightness'] = None
                firmware = firmware_status(names=('fan_profile', 'power_limits_enabled'), include_rpm=False)
                GLib.idle_add(self.apply_status, data, values, firmware)
            except Exception:
                GLib.idle_add(self.failed_update)
        threading.Thread(target=worker, daemon=True).start()
        return True

    def failed_update(self):
        self.busy = False
        self.summary.set_label('状态暂时不可用；点击刷新重试')
        return False

    def apply_status(self, data, values, fw):
        self.busy = False
        care = values['care']
        self.battery_mode=care.get('config',{}).get('mode')
        self.battery_management.set_label('使用软件电源管理' if self.battery_mode=='system' else '恢复系统电池管理')
        source=data.get('power_input',{})
        display = values['display']
        self.supply.set_label(display['source'])
        self.charge_status.set_label(display['status'])
        watts = ('充电功率 · '+display['charge_power'] if display['charge_power'] else
                 '放电功率 · '+display['discharge_power'] if display['discharge_power'] else '')
        self.watts.set_label(watts)
        self.watts.set_visible(bool(watts))
        self.readout(self.contract, 'PD 协商档位', source.get('contract_label'))
        self.readout(self.pdo_choices, '适配器固定档位', source.get('profiles_label'))
        input_power = source.get('input_label', '')
        self.input_power.set_label('实时输入功率 · '+input_power if input_power else '')
        self.input_power.set_visible(bool(input_power))
        self.readout(self.care, '电池保养', ' · '.join(filter(None, (reading(care.get('label')), reading(care.get('config',{}).get('limit'),'%'), care.get('offline_notice')))))
        if data['batteries']:
            b = data['batteries'][0]
            capacity = b['fields']['capacity']['value']
            percent = str(int(float(capacity))) + '%' if capacity is not None else ''
            text = ' · '.join(filter(None,(percent,display['summary'])))
            self.summary.set_label(text)
        else:
            self.summary.set_label('未检测到电池')
        self.indicator.set_icon_full('pou-touchpad-symbolic' if values['pad_icon'] else 'pou-empty-symbolic',self.summary.get_label())
        self.indicator.set_label(values.get('compact',''), '')
        current = values['profile']
        power = values['power']
        system_managed = power.get('mode', 'system') == 'system'
        self.readout(self.profile, '系统电源', {'balanced': '均衡', 'performance': '性能', 'power-saver': '省电'}.get(current))
        self.profile.set_visible(system_managed)
        for value, (item, label) in self.profiles.items():
            item.set_label(('✓ ' if current == value else '') + label)
            item.set_sensitive(value in values['profiles'])
            item.set_visible(system_managed)
        presets = power.get('presets', {})
        for value, (item, label) in self.cpu_actions.items():
            preset = presets.get(value)
            item.set_visible(bool(preset) or value == 'system' and bool(presets))
            item.set_label((preset.get('label',label) if preset else label) + (f" {preset['pl1']} W" if preset else ''))
        self.readout(self.pad, '圆形滚动', {'active': '运行中', 'inactive': '未启用',
                                      'failed': '服务异常', 'activating': '正在启动',
                                      'deactivating': '正在停止'}.get(values['pad']))
        active_fan = power.get('fan', {})
        name = {'custom':'自定义曲线','performance':'性能曲线','manual':'手动输出'}.get(active_fan.get('mode'),{0:'标准自动曲线',1:'静音自动曲线'}.get(fw['fan_profile'],''))
        feedback = active_fan.get('feedback')
        self.readout(self.fan,'风扇',' · '.join(filter(None,(name,reading(feedback,'%')))))
        self.performance_fan.set_sensitive(bool(active_fan.get('available')))
        for item in self.fan_actions:
            item.set_sensitive(fw['fan_profile'] in (0, 1))
        self.readout(self.limits,'固件动态功率限制',{0: '关闭', 1: '开启'}.get(fw['power_limits_enabled']))
        optical = values['optical']
        self.readout(self.optical,'光驱',('已供电' if optical['powered'] else '已断电') if optical['supported'] else None)
        self.readout(self.volume,'输出',values['volume'].replace('Volume:', '音量').replace('[MUTED]', '（静音）'))
        self.readout(self.mic,'麦克风','已静音' if '[MUTED]' in values['mic'] else '开启' if values['mic'] else None)
        self.readout(self.wifi,'Wi-Fi',{'enabled': '开启', 'disabled': '关闭'}.get(values['wifi']))
        bt = values['bluetooth']
        self.readout(self.bluetooth,'蓝牙','开启' if 'Powered: yes' in bt else '关闭' if 'Powered: no' in bt else None)
        percent = values['brightness']
        self.readout(self.brightness,'内屏亮度',reading(percent,'%'))
        for item in self.brightness_actions:
            item.set_sensitive(percent is not None)
        return False


def run():
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}'))
    with open(runtime / 'pou-tray.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        Tray()
        Gtk.main()
