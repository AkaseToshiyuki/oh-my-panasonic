import unittest
from unittest.mock import Mock

from panasonic_on_ubuntu.dashboard import App, Chart, chart_points, chart_summary


class DashboardTests(unittest.TestCase):
    def test_brightness_without_session_bus_does_not_block_other_controls(self):
        app, parent = Mock(), Mock()
        app.get_dbus_connection.return_value = None
        App.brightness_control(app, parent)
        parent.append.assert_not_called()

    def test_history_keeps_zero_after_activity_and_hides_idle_flow(self):
        self.assertEqual(chart_summary([], 'W'), '')
        self.assertEqual(chart_summary([[1, 0]], 'W', True), '')
        self.assertEqual(chart_summary([[1, 0]], 'W'), '最近 0 W')
        self.assertEqual(chart_summary([[1, 10], [2, 0]], 'W', True), '最近 0 W　峰值 10 W')

    def test_chart_tooltip_uses_time_instead_of_sample_index(self):
        area, tooltip = Mock(), Mock()
        area.axis_left = 30
        area.unit = "W"
        area.get_width.return_value = 130
        area.points = [[1, 10], [5, 20], [101, 30]]
        self.assertFalse(Chart.point_tooltip(area, area, 20, 50, False, tooltip))
        self.assertTrue(Chart.point_tooltip(area, area, 90, 50, False, tooltip))
        self.assertTrue(tooltip.set_text.call_args.args[0].endswith('30 W'))

    def test_old_chart_rows_preserve_available_columns(self):
        rows = [[1, 0], [2, 8, 2200], None, [], [3, 9, None, 60, 14], [4, float('nan')]]
        self.assertEqual(chart_points(rows), [[1, 0], [2, 8], [3, 9]])
        self.assertEqual(chart_points(rows, 2), [[2, 2200]])
        self.assertEqual(chart_points(rows, 4), [[3, 14]])

    def setUp(self):
        self.app = App()
        self.app.stack = Mock()
        self.app.stack.get_visible_child_name.return_value = 'network'
        self.app.message = Mock()

    def sample(self, stamp, rx, tx=0, interface='wifi0'):
        self.app.apply({'timestamp': stamp, 'network': {
            'interface': interface, 'rx_bytes': rx, 'tx_bytes': tx}})

    def test_pages_without_network_keep_history_and_baseline(self):
        self.sample(1, 0)
        self.sample(2, 1024)
        self.app.stack.get_visible_child_name.return_value = 'battery'
        self.app.apply({'timestamp': 3, 'scope': 'battery'})
        self.app.stack.get_visible_child_name.return_value = 'network'
        self.sample(4, 5120)
        self.assertEqual(self.app.rx_points, [[2, 1], [4, 2]])
        self.assertEqual(self.app.tx_points, [[2, 0], [4, 0]])

    def test_device_loss_change_and_clock_gaps_clear_rates(self):
        for stamp, interface in ((3, None), (3, 'wifi1'), (303, 'wifi0'), (1, 'wifi0'), (2, 'wifi0')):
            with self.subTest(stamp=stamp, interface=interface):
                self.sample(1, 0)
                self.sample(2, 1024, 512)
                self.sample(stamp, 2048, 1024, interface)
                self.assertEqual(self.app.rx_points, [])
                self.assertEqual(self.app.tx_points, [])

    def test_missing_or_reset_counter_only_breaks_that_direction(self):
        self.sample(1, 0)
        self.sample(2, 1024, 1024)
        self.sample(3, 0, 2048)
        self.assertEqual(self.app.rx_points, [])
        self.assertEqual(self.app.tx_points, [[2, 1], [3, 1]])
        self.sample(4, 512, None)
        self.sample(5, 512, 3072)
        self.assertEqual(self.app.rx_points, [[4, .5], [5, 0]])
        self.assertEqual(self.app.tx_points, [])

    def test_five_minute_window_includes_boundary(self):
        self.sample(0, 0)
        self.sample(1, 1024)
        self.sample(301, 1024)
        self.assertEqual(self.app.rx_points, [[1, 1], [301, 0]])
        self.sample(302, 2048)
        self.assertEqual(self.app.rx_points, [[301, 0], [302, 1]])
        self.app.apply({'timestamp': 303, 'network': {}})
        self.assertIsNone(self.app.net_previous)
        self.assertEqual(self.app.rx_points, [])

    def test_failed_widget_refresh_does_not_block_user_input(self):
        self.app.page_updates['network'] = [Mock(side_effect=RuntimeError('widget'))]
        with self.assertRaisesRegex(RuntimeError, 'widget'):
            self.app.render_values()
        self.assertFalse(self.app.updating)
