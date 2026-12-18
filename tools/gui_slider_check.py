"""Drive the GTK slider and its worker while replacing hardware commands."""
import subprocess
import threading
from unittest.mock import patch

from panasonic_on_ubuntu.dashboard import App, box, label
from gi.repository import GLib, Gtk

Gtk.init()
app = App()
app.message = label()
parent = box()
scale = app.slider(parent, '充电上限', lambda: 80, ['mock-battery'], 50, 100)
reading = parent.get_first_child().get_last_child()
started = threading.Event()
release = threading.Event()
loop = GLib.MainLoop()
calls = []


def write(argv, **kwargs):
    calls.append(argv[-1])
    if len(calls) == 1:
        started.set()
        if not release.wait(5):
            return subprocess.CompletedProcess(argv, 1, stderr='Timed out')
    return subprocess.CompletedProcess(argv, 0)


with patch('panasonic_on_ubuntu.dashboard.subprocess.run', side_effect=write), \
        patch.object(app, 'refresh_once', side_effect=loop.quit) as refresh:
    scale.set_value(75)
    assert started.wait(5)
    try:
        scale.set_value(80)
        scale.set_value(90)
        assert reading.get_label() == '90%'
        assert calls == ['75'], 'Concurrent slider operations'
    finally:
        release.set()
    GLib.timeout_add_seconds(10, loop.quit)
    loop.run()
    refresh.assert_called_once()
    assert calls == ['75', '90'], calls
    assert not app.message.get_label()
    app.updaters[-1]()
    assert scale.get_value() == 90, 'Stale telemetry replaced the requested value'
print('GUI_SLIDER_COALESCING_OK')
