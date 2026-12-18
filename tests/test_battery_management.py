from contextlib import nullcontext
from pathlib import Path
import json
import os
import runpy
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from panasonic_on_ubuntu.care import Policy


PACKAGING = Path(__file__).resolve().parents[1]/'packaging'
LOCK_STUB = {'panasonic_on_ubuntu.private_lock': SimpleNamespace(private_lock=lambda name: nullcontext())}


class ManagementTests(unittest.TestCase):
    def test_missing_state_cannot_replay_expired_one_shot(self):
        from panasonic_on_ubuntu import care
        with tempfile.TemporaryDirectory() as directory, patch.object(care, 'CONFIG', Path(directory)/'care.json'):
            for action in ('full', 'maintain'):
                with self.subTest(action=action):
                    saved = {'action': action, 'request_id': 'previous', 'mode': 'care', 'limit': 85}
                    care.CONFIG.write_text(json.dumps(saved))
                    stamp = care.CONFIG.stat().st_mtime
                    now = stamp + 24 * 3600
                    with patch.object(care.time, 'time', return_value=now):
                        cfg = care.load_config()
                    policy = Policy()
                    data = dict(present=True, capacity=85, status='Charging', ac=True, watts=10)
                    self.assertEqual(policy.tick(cfg, data, 0, now), 1)
                    self.assertEqual(policy.phase, 'holding')
                    self.assertEqual(json.loads(care.CONFIG.read_text()), saved)
                    self.assertEqual(care.load_config()['action'], action)

    def test_recorded_full_override_survives_an_old_config(self):
        from panasonic_on_ubuntu import care
        with tempfile.TemporaryDirectory() as directory, patch.object(care, 'CONFIG', Path(directory)/'care.json'):
            care.CONFIG.write_text(json.dumps({'action': 'full', 'request_id': 'a', 'limit': 85}))
            now = care.CONFIG.stat().st_mtime + 24 * 3600
            with patch.object(care.time, 'time', return_value=now):
                cfg = care.load_config()
            policy = Policy({'request_id': 'a', 'override_until': now + 20})
            data = dict(present=True, capacity=85, status='Charging', ac=True, watts=10)
            self.assertEqual(policy.tick(cfg, data, 0, now), 0)
            self.assertEqual(policy.phase, 'full')
            self.assertEqual(policy.tick(cfg, data, 0, now + 21), 1)

    def test_default_upgrade_keeps_disabled_interval_and_explicit_system_mode(self):
        from panasonic_on_ubuntu import care
        postinst = (PACKAGING/'postinst').read_text()
        action = next(line.split('panasonic_on_ubuntu.care ')[1].split() for line in postinst.splitlines()
                      if 'panasonic_on_ubuntu.care ' in line)
        with tempfile.TemporaryDirectory() as directory, patch.object(care, 'CONFIG', Path(directory)/'care.json'), \
                patch.dict('sys.modules', LOCK_STUB), \
                patch.object(os,'fchmod',getattr(os,'fchmod',lambda *_: None),create=True):
            care.main(action)
            self.assertEqual(care.load_config()['maintenance_days'], 60)
            for mode in ('system','care'):
                for interval in (0, 14, 30, 60, 90):
                    saved = {'mode':mode, 'limit':85, 'maintenance_days':interval, 'poweroff_hold':False}
                    care.CONFIG.write_text(json.dumps(saved))
                    care.main(action)
                    with patch.object(care, 'atomic') as write:
                        care.main(action)
                        write.assert_not_called()
                    self.assertEqual(json.loads(care.CONFIG.read_text()), care.DEFAULT | saved | {'care_defaults_version':2})
            for malformed in ('[1]', '{', '{"maintenance_days":false}'):
                care.CONFIG.write_text(malformed)
                with self.assertRaises(ValueError):
                    care.main(action)
                self.assertEqual(care.CONFIG.read_text(), malformed)

    def test_control_round_trip_preserves_saved_preferences(self):
        from panasonic_on_ubuntu import care
        with patch.dict('sys.modules', LOCK_STUB):
            main=runpy.run_path(str(PACKAGING/'pou-control'))['main']
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);config=root/'battery-care.json';runtime=root/'runtime.json'
            firmware=root/'firmware';firmware.mkdir();(firmware/'interface_version').write_text('1')
            saved={'mode':'care','limit':85,'maintenance_days':0,'sleep_hold':True,'poweroff_hold':False}
            config.write_text(json.dumps(saved))
            def load(path,default):
                value=json.loads(config.read_text())
                return value if path==config else {'request_id':value['request_id'],'timestamp':time.time(),'phase':'system' if value['mode']=='system' else 'holding','error':''}
            with patch.dict(main.__globals__,BASE=root), \
                    patch.multiple(care,CONFIG=config,RUNTIME=runtime,FIRMWARE=firmware,load=load), \
                    patch('os.geteuid',return_value=0,create=True),patch('socket.socket'),patch('socket.AF_UNIX',1,create=True):
                for action, mode in [('system','system'),('cancel-full','system'),('cancel-maintenance','system'),('care','care')]:
                    with patch('sys.argv',['pou-control','battery',action]):main()
                    actual=json.loads(config.read_text())
                    self.assertEqual(actual['mode'],mode)
                    for key in ('limit','maintenance_days','sleep_hold','poweroff_hold'):
                        self.assertEqual(actual[key],saved[key])

    def test_narrow_helper_allows_resume_and_rejects_unrelated_actions(self):
        arguments=runpy.run_path(str(Path(__file__).resolve().parents[1]/'packaging/pou-adjust'))['arguments']
        for mode in ('system','care','full'):
            self.assertEqual(arguments(['battery',mode]),['battery',mode])
        for value in (['battery','maintain'], ['battery','care','85'], ['battery','unknown']):
            with self.assertRaises(ValueError):arguments(value)

    def test_resume_preserves_limit_and_does_not_restore_full_override(self):
        policy=Policy()
        sample={'present':True,'capacity':85,'ac':True,'status':'Not charging','watts':0}
        saved={'mode':'care','limit':85,'maintenance_days':60,'sleep_hold':True,'poweroff_hold':True}
        self.assertEqual(policy.tick(dict(saved,action='full',request_id='full'),sample,1,100),0)
        self.assertEqual(policy.tick(dict(saved,mode='system',action='configure',request_id='system'),sample,0,105),0)
        self.assertNotIn('override_until',policy.state)
        self.assertEqual(policy.tick(dict(saved,action='configure',request_id='resume'),sample,0,110),1)
        self.assertEqual(policy.phase,'holding')
        self.assertEqual(policy.state['limit'],85)
        self.assertNotIn('maintenance_phase',policy.state)
