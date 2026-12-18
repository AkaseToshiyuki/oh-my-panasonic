"""Battery care policy. Hardware writes use only the expiring kernel interface."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import select
import socket
import subprocess
import tempfile
import time
from .diagnostics import StateLog

CONFIG = Path('/etc/panasonic-on-ubuntu/battery-care.json')
STATE = Path('/var/lib/panasonic-on-ubuntu/battery-care.json')
RUNTIME = Path('/run/panasonic-on-ubuntu/battery-care.json')
FIRMWARE = Path('/sys/devices/platform/pou-battery')
SUPPLIES = Path('/sys/class/power_supply')
ESRT = Path('/sys/firmware/efi/esrt/entries')
S2IDLE_HOLD_85 = 8
S2IDLE_CUSTOM = 16
HIBERNATE_HOLD = 4
LOG_DIR = Path('/var/log/panasonic-on-ubuntu')
DEFAULT = {'mode': 'care', 'limit': 80, 'maintenance_days': 60, 'sleep_hold': True, 'poweroff_hold': True}
REQUEST_LIFETIME = 24 * 3600
PHASES = {'system':'由系统管理充电', 'charging':'充电至保养上限', 'holding':'已暂停充电',
          'holding-pending':'正在暂停充电', 'recovery-failed':'自动恢复尚未确认',
          'battery':'使用电池', 'full':'本次充满', 'maintenance-full':'维护：充至满电',
          'maintenance-drain':'维护：缓慢放电', 'maintenance-pause':'维护：等待低负载',
          'unsupported':'电池控制不可用', 'error':'已恢复自动充电'}

class VerificationError(RuntimeError):
    pass

def read(path, default=None):
    try: return Path(path).read_text().strip()
    except OSError: return default

def load(path, default):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else dict(default)
    except (OSError, ValueError): return dict(default)

def load_config():
    try:
        with CONFIG.open(encoding='utf-8') as stream:
            value = json.load(stream)
            # The last command remains in the preferences after it is consumed.
            # If the separate state file is lost, do not restart an expired cycle.
            if isinstance(value, dict) and value.get('action') in ('full', 'maintain'):
                age = time.time() - os.fstat(stream.fileno()).st_mtime
                if age >= REQUEST_LIFETIME:
                    value['action'] = 'configure'
    except FileNotFoundError:
        value = {}
    if not isinstance(value, dict):
        raise ValueError('电池配置格式无效')
    return config_valid(value)

def upgrade_defaults():
    # load_config fills missing keys. An explicit zero disables scheduled cycles.
    config = load_config()
    if config.get('care_defaults_version') != 2:
        config['care_defaults_version'] = 2
        atomic(CONFIG, config, 0o644)

def atomic(path, data, mode=0o600, gid=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '-')
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            if gid is not None:
                os.fchown(out.fileno(), -1, gid)
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def save_prediction(prediction):
    import grp
    destination = RUNTIME.with_name('departure-prediction.json')
    if not prediction:
        destination.unlink(missing_ok=True)
        return
    try:
        gid = grp.getgrnam('sudo').gr_gid
    except KeyError:
        gid = None
    atomic(destination, prediction, 0o640 if gid is not None else 0o600, gid)

def config_valid(value):
    result = {**DEFAULT, **value}
    if result['mode'] not in ('system', 'care'): raise ValueError('Invalid battery policy')
    if type(result['limit']) is not int or not 50 <= result['limit'] <= 100: raise ValueError('Charge limit must be 50..100')
    if type(result['maintenance_days']) is not int or result['maintenance_days'] not in (0, 14, 30, 60, 90): raise ValueError('Invalid maintenance interval')
    if any(type(result[key]) is not bool for key in ('sleep_hold', 'poweroff_hold')):
        raise ValueError('Invalid offline charge setting')
    return result

def sample():
    fields = dict(line.split('=',1) for line in (SUPPLIES/'BAT1/uevent').read_text().splitlines())
    ports = [read(p/'online') for p in SUPPLIES.glob('ucsi-source-psy-*') if read(p/'scope') == 'System']
    usb_online = any(p in ('1','2') for p in ports) if ports and all(p in ('0','1','2') for p in ports) else None
    data = {'capacity':int(fields['POWER_SUPPLY_CAPACITY']), 'present':int(fields['POWER_SUPPLY_PRESENT']) == 1,
            'ac':read(SUPPLIES/'AC/online') == '1', 'status':fields['POWER_SUPPLY_STATUS'],
            'usb_online':usb_online,
            'watts':int(fields['POWER_SUPPLY_POWER_NOW']) / 1e6,
            'energy_wh':int(fields['POWER_SUPPLY_ENERGY_NOW']) / 1e6}
    if not data['present'] or not 0 <= data['capacity'] <= 100 or not 0 <= data['watts'] <= 150:
        raise ValueError('Invalid battery sample')
    return data

class Policy:
    """Pure state machine. Returns 0=auto, 1=hold, 2=forced battery."""
    def __init__(self, state=None):
        self.state = dict(state or {})
        self.phase = 'system'
        self.reason = ''

    def cancel(self):
        self.state.pop('override_until', None)
        self.state.pop('maintenance_phase', None)
        self.state.pop('maintenance_started', None)
        self.state.pop('maintenance_origin', None)
        self.state.pop('pause_until', None)
        self.state.pop('usb_drain', None)

    def request(self, config, now):
        if config['maintenance_days'] == 0 and self.state.get('maintenance_origin') == 'scheduled':
            self.cancel()
        request_id = config.get('request_id')
        if not request_id or request_id == self.state.get('request_id'): return
        action = config.get('action', 'configure')
        if action not in ('configure','limit','full','cancel-full','maintain','cancel-maintenance'):
            raise ValueError('Invalid battery request')
        self.state.pop('verification_error', None)
        if config['mode'] == 'system':
            self.cancel()
        elif action == 'full':
            self.cancel(); self.state['override_until'] = now + REQUEST_LIFETIME
        elif action == 'maintain':
            self.cancel(); self.state['maintenance_phase'] = 'full'; self.state['maintenance_started'] = now
            self.state['maintenance_origin'] = 'manual'
        elif action == 'cancel-full':
            self.state.pop('override_until', None)
        elif action == 'limit' or (action == 'cancel-maintenance' and self.state.get('maintenance_phase')):
            if self.state.get('maintenance_phase'):
                self.state['last_maintenance'] = now
            self.cancel()
        self.state['request_id'] = request_id

    def tick(self, config, data, driver_mode, now):
        config = config_valid(config)
        self.request(config, now)
        if self.state.get('verification_error') and config['mode'] != 'system':
            raise ValueError(self.state['verification_error']+'；请重新应用设置后重试')
        self.reason = ''
        if self.state.get('limit') != config['limit']:
            self.state.pop('holding', None)
            self.state['limit'] = config['limit']
        if not data['present'] or not 0 <= data['capacity'] <= 100: raise ValueError('Battery unavailable')
        # Forced battery mode deliberately makes Linux AC/online report zero.
        usb_removed = self.state.get('usb_drain') and data.get('usb_online') is False
        connected = data['ac'] or data.get('usb_online') is True or (driver_mode == 2 and not usb_removed)
        if not connected:
            self.cancel(); self.state.pop('ac_since', None); self.state.pop('holding', None)
            self.phase = 'battery'; return 0
        if 'ac_since' not in self.state or now < self.state['ac_since']: self.state['ac_since'] = now
        if 'last_maintenance' not in self.state: self.state['last_maintenance'] = now
        near_full = ('满充后等待电量降至 94% 或以下再重新充电。'
                     if data['status']=='Not charging' and 95 <= data['capacity'] < 100 else '')
        if config['mode'] == 'system':
            self.reason = near_full
            self.cancel(); self.state.pop('holding', None); self.phase = 'system'; return 0
        if self.state.get('override_until', 0) > now:
            if data['capacity'] == 100 and data['status'] in ('Full','Not charging'):
                self.state.pop('override_until', None)
                self.state['last_maintenance'] = now
                self.state['holding'] = config['limit'] < 100
                self.phase = 'holding' if self.state['holding'] else 'charging'
                return int(self.state['holding'])
            self.reason = near_full
            self.phase = 'full'; return 0
        self.state.pop('override_until', None)
        interval = config['maintenance_days'] * 86400
        from .charge_habits import soon
        if (interval and config['limit'] < 100 and now-self.state['last_maintenance'] >= interval and
                now-self.state['ac_since'] >= 72*3600 and not self.state.get('maintenance_phase')
                and not soon(data.get('departure_prediction'),now)):
            self.state['maintenance_phase'] = 'full'; self.state['maintenance_started'] = now
            self.state['maintenance_origin'] = 'scheduled'
        maintenance = self.state.get('maintenance_phase')
        if maintenance and now-self.state.get('maintenance_started', now) > 24*3600:
            self.cancel(); self.state['last_maintenance'] = now
            self.reason = '维护超过 24 小时，已结束并恢复限充。'; maintenance = None
        if maintenance == 'full':
            if data['capacity'] >= 100 and data['status'] in ('Full','Not charging'):
                self.state['maintenance_phase'] = 'drain'; maintenance = 'drain'
            else:
                self.reason = near_full
                self.phase = 'maintenance-full'; return 0
        if maintenance == 'drain':
            if data['capacity'] <= config['limit']:
                self.cancel(); self.state['last_maintenance'] = now; self.state['holding'] = True
            else:
                # No synthetic workload: use normal idle consumption. Pause at
                # sustained high battery power instead of accelerating cycling.
                if driver_mode == 2 and data['watts'] > 12:
                    self.state['pause_until'] = now+120
                if self.state.get('pause_until', 0) > now:
                    self.phase = 'maintenance-pause'; return 1
                if driver_mode != 2:
                    self.state['usb_drain'] = data.get('usb_online') is True
                self.phase = 'maintenance-drain'; return 2
        limit = config['limit']
        if limit == 100:
            self.state.pop('holding', None); self.phase = 'charging'; return 0
        if data['capacity'] >= limit: self.state['holding'] = True
        elif data['capacity'] <= limit-3: self.state['holding'] = False
        self.phase = 'holding' if self.state.get('holding') else 'charging'
        if self.phase=='charging' and not self.reason: self.reason = near_full
        return 1 if self.state.get('holding') else 0

def status():
    data = load(RUNTIME, {})
    data['departure_prediction'] = load(RUNTIME.with_name('departure-prediction.json'), {}) or None
    data['supported'] = read(FIRMWARE/'interface_version') == '1'
    data['offline_capabilities'] = int(read(FIRMWARE/'offline_capabilities') or 0)
    data['stale'] = not data.get('timestamp') or not 0 <= time.time()-data['timestamp'] < 15
    if (data['stale'] or not data.get('prediction_synced') or data.get('config',{}).get('mode') != 'care'
            or (data['departure_prediction'] or {}).get('departure_at', 0) <= time.time()):
        data['departure_prediction'] = None
    if data['stale']:
        data.update(phase='unsupported' if not data['supported'] else 'error', label='电池服务未运行', driver_mode=None)
    return data

def restore():
    if (FIRMWARE/'mode').exists(): (FIRMWARE/'mode').write_text('0')


def offline_requested(config, state, now, setting):
    return (config['mode'] == 'care' and config['limit'] < 100 and config.get(setting) is True
            and state.get('override_until', 0) <= now and state.get('maintenance_phase') != 'full'
            and not state.get('verification_error'))


def offline_sample():
    """Compare the last observable samples without inferring when charging stopped."""
    import hashlib
    fields = dict(line.split('=', 1) for line in (SUPPLIES/'BAT1/uevent').read_text().splitlines())
    capacity = int(fields['POWER_SUPPLY_CAPACITY'])
    energy = int(fields['POWER_SUPPLY_ENERGY_NOW'])
    full = int(fields['POWER_SUPPLY_ENERGY_FULL'])
    if (fields['POWER_SUPPLY_PRESENT'] != '1' or not 0 <= capacity <= 100
            or not 0 <= energy <= full or full <= 0):
        raise ValueError('Invalid battery transition sample')
    serial = fields.get('POWER_SUPPLY_SERIAL_NUMBER', '')
    return dict(boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                asleep=time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic(),
                capacity=capacity, energy=energy, full=full,
                pack=hashlib.sha256(serial.encode()).hexdigest())


def save_offline_start(action):
    # Diagnostic only. Never let a missing reading alter the kernel charge request.
    try:
        config = load_config()
        state = load(STATE, {})
        policy = Policy(state)
        now = time.time()
        policy.request(config, now)
        setting = 'poweroff_hold' if action == 'poweroff' else 'sleep_hold'
        if not offline_requested(config, policy.state, now, setting):
            return
        state['offline_start'] = dict(offline_sample(), action=action, limit=config['limit'],
                                      request_id=config.get('request_id'), at=now)
        atomic(STATE, state)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.getLogger('pou-battery-care').warning('Offline sample unavailable: %s', exc)


def comparable_transition(before, after, config):
    if (config['mode'] != 'care' or before['limit'] != config['limit']
            or before['request_id'] != config.get('request_id')
            or before['full'] != after['full'] or before['pack'] != after['pack']):
        return None
    if before['action'] not in ('suspend', 'hibernate', 'poweroff'):
        return None
    if before['action'] == 'poweroff':
        if before['boot'] == after['boot']:
            return None
    elif before['boot'] != after['boot'] or after['asleep'] - before['asleep'] < 3:
        return None
    return True


def transition_summary(before, after, config):
    if not comparable_transition(before, after, config):
        return ''
    name = {'suspend': '睡眠', 'hibernate': '休眠', 'poweroff': '关机'}[before['action']]
    seconds = (time.time() - before['at'] if before['action'] == 'poweroff'
               else after['asleep'] - before['asleep'])
    if not 3 <= seconds < 365 * 86400:
        return ''
    duration = f'{round(seconds / 60)} 分钟' if seconds >= 60 else f'{int(seconds)} 秒'
    delta = (after['energy'] - before['energy']) / 1e6
    change = f'{delta:+.2f} Wh' if abs(delta) >= .005 else '0.00 Wh'
    return f"{name} {duration} · {before['capacity']}% → {after['capacity']}% · {change}"


def offline_change(before, after, config):
    if not comparable_transition(before, after, config):
        return None
    if (after['capacity'] <= before['limit'] or after['capacity'] <= before['capacity']
            or after['energy'] - before['energy'] <= 20_000):
        return None
    return dict(action=before['action'], limit=before['limit'], before=before['capacity'],
                after=after['capacity'], start_uwh=before['energy'], end_uwh=after['energy'])


def finish_offline_check(state, log):
    before = state.pop('offline_start', None)
    if before is None:
        return
    state.pop('offline_excess', None)
    try:
        after, config = offline_sample(), load_config()
        summary = transition_summary(before, after, config)
        if summary:
            state['last_offline'] = summary
        result = offline_change(before, after, config)
        if result:
            state['offline_excess'] = result
            log.warning('Battery above limit after transition: %s', result)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning('Offline comparison unavailable: %s', exc)


def offline_notice(state, config):
    result = state.get('offline_excess')
    if not isinstance(result, dict) or config['mode'] != 'care' or result.get('limit') != config['limit']:
        return ''
    name = {'suspend': '睡眠后', 'hibernate': '休眠后', 'poweroff': '开机后'}.get(str(result.get('action')))
    if (not name or type(result.get('after')) is not int
            or not config['limit'] < result['after'] <= 100):
        return ''
    return f"{name}电量 {result['after']}%，超过 {result['limit']}% 上限"


def sr3_sleep_ec_supported():
    """Only the L27 driver advertises the event bit. Verify its EC separately."""
    for entry in ESRT.glob('entry*'):
        if (read(entry/'fw_class') or '').lower() != '2735351d-0812-5b6d-bb33-8e24e7d88847':
            continue
        try:
            return int(read(entry/'fw_version') or '', 0) == 0x01001800
        except ValueError:
            return False
    return False


def arm_offline(action):
    caps = int(read(FIRMWARE/'offline_capabilities') or 0)
    if not caps:
        return
    arm = FIRMWARE/'arm_transition'
    # A previous transition may have been abandoned.
    arm.write_text('0')
    if action == 'disarm':
        return
    bit, setting = {'suspend': (1, 'sleep_hold'), 'poweroff': (2, 'poweroff_hold'),
                    'hibernate': (HIBERNATE_HOLD, 'sleep_hold')}[action]
    if not caps & bit:
        return
    if action == 'hibernate' and ('[platform]' not in (read(Path('/sys/power/disk')) or '').split()
                                  or not sr3_sleep_ec_supported()):
        return
    if action == 'suspend':
        sleep_mode = read(Path('/sys/power/mem_sleep')) or ''
        if '[deep]' not in sleep_mode:
            from .hardware import selection
            if '[s2idle]' not in sleep_mode or selection()[0] != 'sr3':
                return
    config = load_config()
    policy = Policy(load(STATE, {}))
    now = time.time()
    policy.request(config, now)
    if not offline_requested(config, policy.state, now, setting):
        return
    battery = SUPPLIES/'BAT1'
    if read(battery/'present') != '1':
        return
    try:
        capacity = int(read(battery/'capacity'))
    except (TypeError, ValueError):
        return
    if config['limit'] <= capacity <= 100:
        arm.write_text(str(bit))
    elif (action == 'suspend' and caps & S2IDLE_HOLD_85 and '[s2idle]' in sleep_mode
          and 0 <= capacity < config['limit']
          and not policy.state.get('maintenance_phase') and sr3_sleep_ec_supported()):
        if config['limit'] == 85:
            arm.write_text(str(S2IDLE_HOLD_85))
        elif caps & S2IDLE_CUSTOM:
            arm.write_text(str(0x100 + config['limit']))


def service_stop():
    try:
        restore()
    except OSError:
        arm_offline('disarm')
        raise
    try:
        # ExecStopPost also runs on ordinary stops and restarts. The manager
        # reports "stopping" with a nonzero exit code during shutdown. Only
        # SYS_POWER_OFF consumes the arm in the kernel, never a reboot.
        result = subprocess.run(['systemctl', 'is-system-running'], capture_output=True,
                                text=True, timeout=3)
        shutdown = result.stdout.strip() == 'stopping'
    except (OSError, subprocess.TimeoutExpired):
        shutdown = False
    if shutdown:
        save_offline_start('poweroff')
    arm_offline('poweroff' if shutdown else 'disarm')

def notify(text):
    address = os.environ.get('NOTIFY_SOCKET')
    if not address: return
    if address.startswith('@'): address = '\0'+address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        client.connect(address); client.sendall(text.encode())


def poll_interval(output):
    # Active EC leases, verification and charge-limit transitions stay on the
    # short cadence. The local socket wakes either interval on a user request.
    if (not output['error'] and output['driver_mode'] == 1 and output['phase'] == 'holding'
            and output['sample'].get('status') == 'Not charging'
            and output['sample'].get('watts') == 0):
        return 7
    if output['error'] or output['driver_mode'] != 0:
        return 5
    if output['phase'] == 'system':
        return 9
    if (output['phase'] in ('charging', 'battery')
            and output['sample']['capacity'] < output['config']['limit'] - 5):
        return 9
    return 5


class Wakeup:
    def __init__(self):
        self.path = RUNTIME.with_name('battery-wakeup.sock')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.unlink(missing_ok=True)
        self.receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.receiver.bind(str(self.path))
        self.path.chmod(0o600)
        self.sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sender.setblocking(False)
        self.events = None
        self.last_event = -1
        try:
            self.events = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, 15)
            self.events.bind((0, 1))
            self.events.setblocking(False)
        except OSError:
            self.close_events()

    def close_events(self):
        if self.events is not None:
            self.events.close()
            self.events = None

    def set(self):
        try:
            self.sender.sendto(b'w', str(self.path))
        except BlockingIOError:
            pass

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            listeners = [self.receiver] + ([self.events] if self.events else [])
            ready, _, _ = select.select(listeners, [], [], left)
            if self.receiver in ready:
                self.receiver.recv(8)
                return
            if not ready:
                return
            try:
                message, (sender, _) = self.events.recvfrom(8192)
            except BlockingIOError:
                continue
            except OSError:
                self.close_events()
                return
            now = time.monotonic()
            if (sender == 0 and b'\0SUBSYSTEM=power_supply\0' in message
                    and b'\0POWER_SUPPLY_ONLINE=' in message and now-self.last_event >= 1):
                self.last_event = now
                return

    def close(self):
        self.close_events()
        self.receiver.close()
        self.sender.close()
        self.path.unlink(missing_ok=True)

def record_maintenance(state, output):
    """Keep the first verified phases of a cycle beyond rotation of the sample log."""
    started = state.get('maintenance_started')
    cycle = state.get('maintenance_observation', {})
    if started is None and (not cycle or 'end' in cycle):
        return
    data = output['sample']
    entry = dict(at=output['timestamp'], phase=output['phase'], mode=output['driver_mode'],
                 capacity=data.get('capacity'), status=data.get('status'), watts=data.get('watts'),
                 ac=data.get('ac'), usb_online=data.get('usb_online'), error=output['error'])
    if started is None:
        cycle['end'] = entry
        return
    if cycle.get('started') != started:
        cycle = dict(started=started, origin=state.get('maintenance_origin', 'unknown'),
                     last_maintenance=state.get('last_maintenance'), ac_since=state.get('ac_since'),
                     limit=output['config']['limit'], interval_days=output['config']['maintenance_days'])
        state['maintenance_observation'] = cycle
    if entry['error']:
        cycle.setdefault('first_error', entry)
    elif entry['phase'] in ('maintenance-full', 'maintenance-drain', 'maintenance-pause'):
        cycle.setdefault(entry['phase'], entry)


def run():
    previous_prediction = object()
    prediction_retry_log = 0
    log = logging.getLogger('pou-battery-care'); log.setLevel(logging.INFO)
    LOG_DIR.mkdir(parents=True,exist_ok=True,mode=0o750)
    handler=RotatingFileHandler(LOG_DIR/'battery-care.log',maxBytes=1024*1024,backupCount=2)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s')); log.addHandler(handler)
    policy=Policy(load(STATE, {}))
    finish_offline_check(policy.state, log)
    from .care_session import Session
    session = Session(RUNTIME.with_name('ac-session.json'))
    from .charge_habits import Habits
    habits = Habits()
    stopping=False
    wake = Wakeup()
    def stop(*unused):
        nonlocal stopping
        stopping=True
        wake.set()
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, lambda *_: wake.set())
    previous_state=None; mismatch_since=None
    records = StateLog()
    restore()
    if (FIRMWARE/'arm_transition').exists():
        (FIRMWARE/'arm_transition').write_text('0')
    notify('READY=1')
    try:
        while not stopping:
            now=time.time(); error=''; data={}; desired=0; driver=0
            config=DEFAULT.copy()
            try:
                session.prepare(policy.state, now)
                config=load_config()
                # Consume explicit cancellation even if the optional module was
                # removed. A later reinstall must not replay an old cycle.
                policy.request(config,now)
                if read(FIRMWARE/'interface_version')!='1':
                    policy.phase='system' if config['mode']=='system' else 'unsupported'
                    policy.reason=''
                    if config['mode']!='system': error='本机没有已验证的电池控制模块'
                else:
                    data=sample(); driver=int(read(FIRMWARE/'mode','-1'))
                    try:
                        data['departure_prediction']=habits.observe(data,driver,now,config['mode']=='care')
                    except (OSError, ValueError, OverflowError) as learning_error:
                        # Optional history must never release the charge cap.
                        data['departure_prediction']=None
                        log.warning('departure learning unavailable: %s',learning_error)
                    desired=policy.tick(config,data,driver,now)
                    (FIRMWARE/'mode').write_text(str(desired))
                    driver=int((FIRMWARE/'mode').read_text())
                    # An external AC override belongs to its owner in system mode.
                    if driver!=desired or (config['mode'] != 'system'
                            and int((FIRMWARE/'ac_override').read_text()) != (65 if desired == 2 else 0)):
                        raise VerificationError('电池固件状态读回不匹配')
                    # Firmware acknowledgement is not an electrical measurement.
                    mismatch=(desired==1 and data['status']=='Charging' and data['watts']>0.5)
                    mismatch_since=(mismatch_since or now) if mismatch else None
                    if mismatch_since and now-mismatch_since>20:
                        raise VerificationError('暂停充电后仍检测到充电电流')
                    if mismatch and policy.phase=='holding': policy.phase='holding-pending'
            except Exception as exc:
                error=str(exc); policy.phase='error'
                if isinstance(exc,VerificationError): policy.state['verification_error']=error
                try: restore(); driver=0
                except OSError as recovery:
                    error += '; 恢复失败: '+str(recovery)
                    policy.phase='recovery-failed'
                    actual_mode=read(FIRMWARE/'mode')
                    driver=int(actual_mode) if actual_mode in ('0','1','2') else None
                log.warning('%s',error)
            label = PHASES.get(policy.phase, policy.phase)
            if policy.phase == 'charging' and data.get('status') != 'Charging':
                label = '等待充电'
            prediction = data.pop('departure_prediction', None)
            if prediction != previous_prediction:
                try:
                    save_prediction(prediction)
                except OSError as exc:
                    if now >= prediction_retry_log:
                        log.warning('departure prediction write deferred: %s', exc)
                        prediction_retry_log = now + 300
                else:
                    previous_prediction = prediction
            offline_caps = int(read(FIRMWARE/'offline_capabilities') or 0)
            at_limit = not error and data.get('present') and data['capacity'] >= config['limit']
            output={'timestamp':now,'config':{k:config[k] for k in DEFAULT},'phase':policy.phase,
                    'label':label,'error':error,'note':policy.reason,
                    'request_id':policy.state.get('request_id'),'driver_mode':driver,'sample':data,
                    'override_until':policy.state.get('override_until'),
                    'last_maintenance':policy.state.get('last_maintenance'),
                    'next_maintenance':policy.state.get('last_maintenance',now)+config['maintenance_days']*86400 if config['maintenance_days'] else None,
                    'sleep_hold':bool(at_limit and offline_caps & 1) and offline_requested(config,policy.state,now,'sleep_hold'),
                    'poweroff_hold':bool(at_limit and offline_caps & 2) and offline_requested(config,policy.state,now,'poweroff_hold')}
            session.checkpoint(policy.state, now, bool(data) and not error)
            record_maintenance(policy.state, output)
            serialized=json.dumps(policy.state,sort_keys=True)
            if serialized!=previous_state:
                atomic(STATE,policy.state); previous_state=serialized
            output['prediction_synced'] = prediction == previous_prediction
            output['last_transition'] = read(FIRMWARE/'last_transition')
            output['offline_notice'] = offline_notice(policy.state, config)
            output['last_offline'] = policy.state.get('last_offline', '')
            atomic(RUNTIME,output,0o644)
            record_key = (output['phase'], error, output['request_id'], driver,
                          config['mode'], config['limit'], data.get('ac'), data.get('usb_online'))
            if records.due(record_key, time.monotonic()):
                log.info('%s',json.dumps(output,ensure_ascii=False))
            notify('WATCHDOG=1')
            if not stopping:
                wake.wait(poll_interval(output))
    finally:
        wake.close()
        try:
            restore(); log.info('service stopped; automatic charging restored')
        finally:
            log.removeHandler(handler); handler.close()

def main(args):
    if args == ['upgrade-defaults']:
        from panasonic_on_ubuntu.private_lock import private_lock
        with private_lock('pou-battery-control'):
            upgrade_defaults()
    elif args == ['restore']:
        restore()
    elif args == ['service-stop']:
        service_stop()
    elif args == ['arm-suspend']:
        save_offline_start('suspend')
        arm_offline('suspend')
    elif args == ['arm-hibernate']:
        save_offline_start('hibernate')
        arm_offline('hibernate')
    elif not args:
        run()
    else:
        raise SystemExit('Unknown battery service action')

if __name__=='__main__':
    import sys
    main(sys.argv[1:])
