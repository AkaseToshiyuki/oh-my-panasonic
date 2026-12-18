import json
import shutil
import subprocess
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from panasonic_on_ubuntu import care


class SleepChargeTests(unittest.TestCase):
    def test_sleep_event_requires_supported_firmware_policy_and_transition(self):
        from panasonic_on_ubuntu import hardware
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = root/'entry0'
            entry.mkdir()
            (entry/'fw_class').write_text('2735351D-0812-5B6D-BB33-8E24E7D88847')
            (entry/'fw_version').write_text('0x01001800')
            bat = root/'BAT1'
            bat.mkdir()
            (bat/'present').write_text('1')
            (bat/'capacity').write_text('84')
            (root/'offline_capabilities').write_text('11')
            real_read = care.read

            def read(path):
                return '[s2idle]' if path.name == 'mem_sleep' else real_read(path)

            def arm(action='suspend', state=None, **config):
                settings = care.config_valid({'limit':85, **config})
                with patch.object(care, 'load_config', return_value=settings), \
                        patch.object(care, 'load', return_value=state or {}):
                    care.arm_offline(action)
                    return (root/'arm_transition').read_text()

            with patch.multiple(care, ESRT=root, SUPPLIES=root, FIRMWARE=root, read=read), \
                    patch.object(hardware, 'selection', return_value=('sr3', [])):
                self.assertEqual(arm(), '8')
                for action in ('disarm', 'hibernate', 'poweroff'):
                    self.assertEqual(arm(action), '0')
                for settings in [dict(limit=90), dict(mode='system'), dict(limit=100),
                                 dict(sleep_hold=False), dict(state={'maintenance_phase':'drain'}),
                                 dict(state={'maintenance_phase':'full'}),
                                 dict(state={'verification_error':'failed'})]:
                    self.assertEqual(arm(**settings), '0')
                (root/'offline_capabilities').write_text('31')
                self.assertEqual(arm(limit=86), str(256+86))
                self.assertEqual(arm(limit=99), str(256+99))
                self.assertEqual(arm(limit=100), '0')
                self.assertEqual(arm(limit=86,state={'override_until':10**11}), '0')
                self.assertEqual(arm(limit=86,state={'maintenance_phase':'full'}), '0')
                (root/'disk').write_text('[platform] shutdown')
                with patch.object(care, 'read', side_effect=lambda path: real_read(root/'disk') if path.name=='disk' else read(path)):
                    self.assertEqual(arm('hibernate'), '0')
                    self.assertEqual(arm('hibernate',limit=80), '4')
                    (root/'disk').write_text('platform [shutdown]')
                    self.assertEqual(arm('hibernate',limit=80), '0')
                for version in ('bad', '0x01001700', ''):
                    (entry/'fw_version').write_text(version)
                    self.assertEqual(arm(), '0')
                (entry/'fw_version').unlink()
                self.assertEqual(arm(), '0')
                (bat/'capacity').write_text('85')
                self.assertEqual(arm(), '1')
                self.assertEqual(arm('poweroff'), '2')

    @unittest.skipUnless(shutil.which('cc'), 'C compiler')
    def test_live_sleep_callback_and_restore_with_simulated_ec(self):
        code = (Path(__file__).resolve().parents[1]/'kernel/pou_battery.c').read_text()
        begin = code.index('static int transition_begin')
        end = code.index('static int reboot_event', begin)
        arm = code[code.index('static ssize_t arm_transition_store'):code.index('static DEVICE_ATTR_WO(arm_transition)')]
        body = code[begin:end]
        body = body[:body.index('static int sr3_read(')] + body[body.index('static bool read_sleep_charge('):]
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder)/'event.c'
            src.write_text(r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <string.h>
typedef unsigned char u8;
enum { PM_SUSPEND_PREPARE=1, PM_HIBERNATION_PREPARE, PM_RESTORE_PREPARE,
       PM_POST_SUSPEND, PM_POST_HIBERNATION, PM_POST_RESTORE, PM_SUSPEND_TO_IDLE,
       POWER_SUPPLY_PROP_PRESENT, POWER_SUPPLY_PROP_ENERGY_FULL };
struct acpi_bus_event { int type; const char *bus_id; };
struct notifier_block { int (*notifier_call)(struct notifier_block*, unsigned long, void*); };
#define NOTIFY_DONE 0
#define NOTIFY_BAD 1
#define NOTIFY_OK 0
#define S2IDLE_HOLD_85 8
#define HIBERNATE_HOLD 4
#define S2IDLE_CUSTOM 16
#define HZ 1
#include <sys/types.h>
#include <stdio.h>
struct device;
struct device_attribute;
static unsigned int offline_caps=11;
#define kstrtouint(s,b,v) (sscanf(s, "%u", v)==1 ? 0 : -EINVAL)
static unsigned int sleep_percent=85;
#define time_before(a,b) ((a)<(b))
#define pr_info(...) ((void)0)
#define pr_warn(...) ((void)0)
#define READ_ONCE(a) (a)
#define WRITE_ONCE(a,b) ((a)=(b))
#define DIV_ROUND_CLOSEST(a,b) (((a)+(b)/2)/(b))
#define mutex_trylock(x) (!busy)
#define mutex_lock(x) ((void)0)
#define mutex_unlock(x) ((void)0)
#define mod_delayed_work(...) ((void)0)
static int armed_transition, jiffies, arm_deadline=100, pm_suspend_target_state;
static int online=1, writes, restores, busy, failed, reply=1, full=50450, energy=42430, state=2;
static bool owned, blocked, offline_held, unloading;
static const char *last_transition, *reason;
static int restore_retry_locked(void){restores+=owned;owned=false;return 0;}
static bool external_supply_online(void){return online;}
static int supply_value(const char *s,int p){return p==POWER_SUPPLY_PROP_PRESENT?1:50450000;}
static int sr3_read(const char *name,unsigned int *v){
  *v=strstr(name,"EC10")?state:strstr(name,"EC05")?full:energy;
  return failed;
}
static int battery_command(int a,int b,int c,u8 *value){
  assert(a==7 && b==1 && !c); ++writes; *value=reply; return 0;
}
""" + arm + body + r"""
static struct acpi_bus_event bat={0x80,"BAT1"};
static void fire(void){battery_nb.notifier_call(0,0,&bat);}
static void prepare(void){
  pm_suspend_target_state=0;
  armed_transition=8;
  assert(!pm_event(0,PM_SUSPEND_PREPARE,0));
  assert(armed_transition==0);
}
static void resume(void){assert(!pm_event(0,PM_POST_SUSPEND,0));assert(!listen_for_charge && !offline_held);}
int main(void){
  prepare(); assert(listen_for_charge);
  energy=42640; fire();
  pm_suspend_target_state=PM_SUSPEND_TO_IDLE;
  bat.bus_id="BAT2";fire();bat.bus_id="BAT1";bat.type=1;fire();bat.type=0x80;
  busy=1;fire();busy=0;failed=1;fire();failed=0;
  state=1;fire();state=0;fire();state=2;
  full=50449;fire();full=50450;energy=50451;fire();
  energy=42630;fire();assert(writes==0);
  energy=42640;fire();fire();assert(writes==1 && offline_held);
  assert(!strcmp(last_transition,"suspend-limit-held"));
  resume();fire();assert(restores==1 && writes==1);
  online=0;prepare();resume();online=1;
  jiffies=101;prepare();resume();jiffies=0;
  armed_transition=8;pm_event(0,PM_HIBERNATION_PREPARE,0);fire();
  pm_event(0,PM_POST_HIBERNATION,0);assert(writes==1);
  prepare();assert(writes==2 && !strcmp(last_transition,"suspend-held"));resume();
  energy=42430;prepare();reply=0;energy=42640;pm_suspend_target_state=PM_SUSPEND_TO_IDLE;
  fire();fire();assert(writes==3 && !strcmp(last_transition,"failed"));resume();
  assert(restores==3);
  reply=1;
  assert(arm_transition_store(0,0,"342",3)==-EINVAL);
  offline_caps=31;
  assert(arm_transition_store(0,0,"305",3)==-EINVAL);
  assert(arm_transition_store(0,0,"356",3)==-EINVAL);
  assert(arm_transition_store(0,0,"7",1)==-EINVAL);
  assert(arm_transition_store(0,0,"342",3)==3 && sleep_percent==86 && armed_transition==8);
  energy=42640; prepare();
  pm_suspend_target_state=PM_SUSPEND_TO_IDLE;
  fire();assert(writes==3);energy=43140;fire();assert(writes==4);resume();
  assert(arm_transition_store(0,0,"8",1)==1 && sleep_percent==85);
  assert(arm_transition_store(0,0,"4",1)==1 && armed_transition==4);
  pm_event(0,PM_HIBERNATION_PREPARE,0);assert(writes==5);
  assert(!strcmp(last_transition,"hibernate-held"));
  pm_event(0,PM_POST_HIBERNATION,0);assert(restores==5);
  armed_transition=4;pm_event(0,PM_RESTORE_PREPARE,0);assert(writes==5);
  return 0;
}
""")
            exe = src.with_suffix('.out')
            subprocess.run(['cc', '-std=c11', '-Werror', str(src), '-o', str(exe)], check=True)
            subprocess.run([exe], check=True)

    def test_crossing_a_limit_is_reported_only_after_a_real_transition(self):
        config = care.config_valid({'limit':85})
        before = dict(action='suspend', capacity=83, energy=41830000, full=50450000,
                      pack='pack', limit=85, request_id=None, asleep=0, boot='A')
        after = dict(before, capacity=87, energy=43890000, asleep=500)
        for action, boot in [('suspend', 'A'), ('hibernate', 'A'), ('poweroff', 'B')]:
            with self.subTest(action=action):
                result = care.offline_change(dict(before, action=action), dict(after, boot=boot), config)
                self.assertEqual(result['after'], 87)
                self.assertEqual(result['action'], action)
                self.assertIn('87%', care.offline_notice({'offline_excess':result}, config))
                self.assertFalse(care.offline_notice({'offline_excess':result}, dict(config, mode='system')))
        for changes in [dict(asleep=0), dict(boot='B'), dict(capacity=85),
                        dict(energy=41850000), dict(pack='changed'), dict(full=49000000)]:
            self.assertIsNone(care.offline_change(before, {**after, **changes}, config))
        self.assertIsNone(care.offline_change(dict(before, action='poweroff'), after, config))
        self.assertIsNone(care.offline_change(before, after, dict(config, request_id='changed')))
        self.assertIsNone(care.offline_change(before, after, dict(config, limit=80)))

    def test_offline_observation_preserves_policy_and_ignores_full_charge(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bat = root/'BAT1'
            bat.mkdir()
            def sample(capacity, energy):
                (bat/'uevent').write_text(
                    f'POWER_SUPPLY_CAPACITY={capacity}\nPOWER_SUPPLY_ENERGY_NOW={energy}\n'
                    'POWER_SUPPLY_PRESENT=1\nPOWER_SUPPLY_ENERGY_FULL=50450000\n'
                    'POWER_SUPPLY_SERIAL_NUMBER=never-store-raw\n')
            with patch.multiple(care, CONFIG=root/'config', STATE=root/'state', SUPPLIES=root):
                care.CONFIG.write_text(json.dumps(dict(limit=85, mode='care')))
                sample(83, 41830000)
                original = dict(holding=False, last_maintenance=123)
                care.atomic(care.STATE, original)
                care.save_offline_start('hibernate')
                self.assertNotIn('never-store-raw', care.STATE.read_text())
                state = care.load(care.STATE, {})
                state['offline_start']['asleep'] -= 200
                sample(88, 44400000)
                logger = Mock()
                care.finish_offline_check(state, logger)
                logger.warning.assert_called_once()
                self.assertEqual(state.pop('offline_excess')['after'], 88)
                self.assertIn('88% · +', state.pop('last_offline'))
                self.assertEqual(state, original)
                care.CONFIG.write_text(json.dumps(dict(limit=85, mode='care', request_id='new', action='full')))
                care.atomic(care.STATE, original)
                care.save_offline_start('hibernate')
                self.assertEqual(care.load(care.STATE, {}), original)

    def test_offline_sample_failure_does_not_block_a_hold(self):
        with patch.object(care, 'load_config', return_value=care.config_valid({})), \
                patch.object(care, 'load', return_value={}), \
                patch.object(care, 'offline_sample', side_effect=OSError('missing')), \
                patch.object(care, 'arm_offline') as arm, self.assertLogs('pou-battery-care'):
            care.main(['arm-suspend'])
            arm.assert_called_once_with('suspend')

    def test_s2idle_requires_sr3_and_verified_driver_capability(self):
        from panasonic_on_ubuntu import hardware
        config = care.config_valid({'mode':'care','limit':85})
        for model,caps,capacity,expected in [('sr3','0','85',[]),('sr3','3','85',['0','1']),
                                             ('sr3','3','20',['0']),('sv7','3','85',['0'])]:
            def read(path, *args):
                return {'offline_capabilities':caps,'mem_sleep':'[s2idle]','present':'1','capacity':capacity}[path.name]
            with patch.object(care,'read',side_effect=read),patch.object(hardware,'selection',return_value=(model,[])),patch.object(care,'load_config',return_value=config),patch.object(care,'load',return_value={}),patch.object(Path,'write_text') as write:
                care.arm_offline('suspend')
                self.assertEqual([c.args[0] for c in write.call_args_list],expected)

    def test_offline_decision_uses_live_battery_and_clears_stale_poweroff_arm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); bat=root/'BAT1';bat.mkdir()
            arm=root/'arm_transition'
            (root/'offline_capabilities').write_text('3')
            config=care.config_valid({'limit':85})
            for action,capacity,present,settings,state,want in [
                ('poweroff','20','1',{}, {'holding':True},'0'),
                ('poweroff','84','1',{}, {},'0'),
                ('poweroff','85','1',{}, {},'2'),
                ('poweroff','99','1',{'action':'full','request_id':'new'}, {},'0'),
                ('poweroff','88','1',{}, {'maintenance_phase':'full'},'0'),
                ('poweroff','99','0',{}, {},'0'),
                ('poweroff',None,'1',{}, {},'0'),
                ('poweroff','bad','1',{}, {},'0'),
                ('poweroff','101','1',{}, {},'0'),
                ('hibernate','90','1',{}, {},'0'),
                ('hibernate','17','1',{}, {},'0'),
            ]:
                with self.subTest(action=action,capacity=capacity,settings=settings,state=state):
                    arm.write_text('2');(bat/'present').write_text(present)
                    if capacity is None:(bat/'capacity').unlink(missing_ok=True)
                    else:(bat/'capacity').write_text(capacity)
                    with patch.object(care,'FIRMWARE',root),patch.object(care,'SUPPLIES',root),patch.object(care,'load_config',return_value=config|settings),patch.object(care,'load',return_value=state):
                        care.arm_offline(action)
                    self.assertEqual(arm.read_text(),want)

    def test_manual_service_stop_disarms_and_shutdown_uses_live_policy(self):
        unit = (Path(__file__).resolve().parents[1]/'packaging/pou-battery.service').read_text()
        stop = next(line for line in unit.splitlines() if line.startswith('ExecStopPost='))
        action = stop.split('panasonic_on_ubuntu.care ')[1].split()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'BAT1').mkdir()
            (root/'BAT1/present').write_text('1')
            (root/'offline_capabilities').write_text('3')
            arm = root/'arm_transition'
            mode = root/'mode'
            with patch.multiple(care,FIRMWARE=root,SUPPLIES=root,CONFIG=root/'config',STATE=root/'state'), \
                    patch.object(care.subprocess, 'run') as query:
                for state,capacity,settings,expected in [
                        ('running',90,{},'0'), ('degraded',90,{},'0'), ('stopping',85,{},'2'),
                        ('stopping',84,{},'0'), ('stopping',90,{'mode':'system'},'0'),
                        ('stopping',90,{'poweroff_hold':False},'0')]:
                    with self.subTest(state=state,capacity=capacity,settings=settings):
                        mode.write_text('1')
                        arm.write_text('2')
                        care.CONFIG.write_text(json.dumps({'limit':85, **settings}))
                        (root/'BAT1/capacity').write_text(str(capacity))
                        query.return_value = subprocess.CompletedProcess([], int(state!='running'), state+'\n')
                        care.main(action)
                        self.assertEqual(mode.read_text(), '0')
                        self.assertEqual(arm.read_text(), expected)
                for error in (OSError(), subprocess.TimeoutExpired('systemctl',3)):
                    query.side_effect = error
                    arm.write_text('2')
                    care.main(action)
                    self.assertEqual(arm.read_text(), '0')
                arm.write_text('2')
                with patch.object(care,'restore',side_effect=OSError()), self.assertRaises(OSError):
                    care.main(action)
                self.assertEqual(arm.read_text(), '0')

    def test_only_active_care_with_a_real_limit_arms_hold(self):
        config = care.config_valid({'mode':'care', 'limit':80})
        self.assertTrue(care.offline_requested(config, {}, 123, 'sleep_hold'))
        for patch in [{'mode':'system'}, {'limit':100}, {'sleep_hold':False}]:
            self.assertFalse(care.offline_requested({**config, **patch}, {}, 123, 'sleep_hold'))

    def test_full_override_and_recovery_take_precedence(self):
        config = care.config_valid({'mode':'care'})
        for state in [{'override_until':124}, {'maintenance_phase':'full'}, {'verification_error':'EC readback'}]:
            self.assertFalse(care.offline_requested(config, state, 123, 'sleep_hold'))
        self.assertTrue(care.offline_requested(config, {'override_until':122}, 123, 'sleep_hold'))
