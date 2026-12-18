import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from panasonic_on_ubuntu import statusbar
from panasonic_on_ubuntu.proc_metrics import cpu_counters, memory_usage


class StatusbarTests(unittest.TestCase):
    def test_preferences_round_trip_and_five_item_limit(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,XDG_CONFIG_HOME=directory):
            self.assertEqual(statusbar.load(),['battery'])
            items=['cpu','battery','remaining','cpu_power','memory']
            statusbar.save(items)
            self.assertEqual(statusbar.load(),items)
            for invalid in (items+['temperature'],['bad'],['cpu','cpu'],'cpu'):
                with self.assertRaises(ValueError):statusbar.save(invalid)
                self.assertEqual(statusbar.load(),items)
            self.assertEqual(list(statusbar.path().parent.glob('.statusbar-*')),[])
            statusbar.save([])
            self.assertEqual(statusbar.load(),[])

    def test_corrupt_preferences_recover_and_ignore_unknown_items(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,XDG_CONFIG_HOME=directory):
            statusbar.path().parent.mkdir(parents=True)
            for value in ('broken','null','[]','{"items":null}'):
                statusbar.path().write_text(value)
                self.assertEqual(statusbar.load(),['battery'])
            statusbar.path().write_text(json.dumps({'items':['bad',{},'cpu','cpu','battery']}))
            self.assertEqual(statusbar.load(),['cpu','battery'])
            statusbar.path().write_text(json.dumps({'items':list(statusbar.KEYS)}))
            self.assertEqual(len(statusbar.load()),5)

    def test_compact_values_hide_missing_and_keep_zero(self):
        values={'battery':85,'cpu':20,'remaining':10800,'battery_power':10,'cpu_power':0,'discharging':True}
        self.assertEqual(statusbar.render(list(values),values),'85% · CPU 20.0% · 剩余 3h · 放电 10.0W · CPU 0.0W')
        self.assertEqual(statusbar.render(['battery_power'],values,True),'充电 10.0W')
        self.assertEqual(statusbar.render(['temperature','cpu_power'],{'temperature':float('nan'),'cpu_power':None}),'')
        self.assertEqual(statusbar.render([],values),'')

    def test_external_power_estimate_requires_platform_power(self):
        self.assertEqual(statusbar.render(['remaining'],{'energy':30,'platform_power':10}),'约 3h')
        self.assertEqual(statusbar.render(['remaining'],{'energy':30,'cpu_power':2}),'')

    def test_remaining_time_only_reads_platform_power_when_needed(self):
        fields = {'status': {'value': 'Discharging'}, 'energy_now': {'value': '20000000'},
                  'time_to_empty_now': {'value': '3600'}}
        snapshot = {'batteries': [{'fields': fields}]}
        readout = statusbar.FallbackReadout()
        with patch.object(statusbar, 'load', return_value=['remaining']), \
                patch('panasonic_on_ubuntu.power.status', return_value={'sample': {'platform_w': 10}}) as power:
            self.assertEqual(readout.collect(snapshot), '剩余 1h')
            power.assert_not_called()
            del fields['time_to_empty_now']
            self.assertEqual(readout.collect(snapshot), '剩余 2h')
            power.assert_called_once()
            self.assertEqual(readout.collect(snapshot, power={'sample': {'platform_w': 20}}), '剩余 1h')
            power.assert_called_once()

    def test_cpu_and_memory_parsers_ignore_unrelated_rows_and_guest_ticks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'stat'
            path.write_text('cpu  10 2 3 20 4 2 2 1 5 1\ncpu0 99999\n')
            self.assertEqual(cpu_counters(path), (44, 24))
            path.write_text('cpu0  1 2 3 4\n')
            with self.assertRaises(ValueError):
                cpu_counters(path)
            path.write_text('MemTotal: 1000 kB\nMemFree: 50 kB\nMemAvailable: 250 kB\nOther: unknown\n')
            self.assertEqual(memory_usage(path), (1000, 75))
            path.write_text('MemTotal: 100 kB\nMemAvailable: 101 kB\n')
            with self.assertRaises(ValueError):
                memory_usage(path)

    def test_icon_choice_defaults_on_and_survives_item_changes(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,XDG_CONFIG_HOME=directory):
            self.assertTrue(statusbar.icon_enabled())
            statusbar.save(['battery'],touchpad_icon=False)
            statusbar.save(['cpu'])
            self.assertFalse(statusbar.icon_enabled())
            self.assertEqual(statusbar.load(),['cpu'])
            statusbar.save(['cpu'],touchpad_icon=True)
            self.assertTrue(statusbar.icon_enabled())
