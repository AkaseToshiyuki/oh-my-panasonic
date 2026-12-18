"""Headless GTK smoke test, exits nonzero on missing widgets/activation."""
import os
import sys
os.environ['POU_NO_TRAY'] = '1'
from panasonic_on_ubuntu.gui import App
from gi.repository import GLib, Gio

EXPECTED_PAGES = {
    'overview', 'battery', 'cpu', 'fan', 'network', 'bluetooth', 'audio',
    'display', 'touchpad', 'storage', 'indicator', 'face',
}
app = App()
app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
passed = False


def callback_error(kind, value, trace):
    sys.__excepthook__(kind, value, trace)
    app.quit()


def inspect():
    global passed
    assert app.get_active_window() is not None
    assert set(app.page_ids) == EXPECTED_PAGES and len(app.page_ids) == len(EXPECTED_PAGES), app.page_ids
    for index, page in enumerate(app.page_ids):
        assert app.nav.get_row_at_index(index) is not None, page
        assert app.stack.get_child_by_name(page) is not None, page
    if not app.data.get('timestamp'):
        return True
    print('GUI_SMOKE_OK', flush=True)
    passed = True
    app.quit()
    return False


sys.excepthook = callback_error
GLib.timeout_add_seconds(1, inspect)
GLib.timeout_add_seconds(45, lambda: app.quit() or False)
app.run(None)
if not passed:
    raise SystemExit('GUI smoke did not complete')
