"""Check responsive dashboard layout using local sample readings."""
import sys
from unittest.mock import patch
import cairo
from gi.repository import GLib, Gio
from panasonic_on_ubuntu import statusbar
from panasonic_on_ubuntu.dashboard import App, Adw, Chart, Gtk
from panasonic_on_ubuntu import fan, power
from panasonic_on_ubuntu.fan_page import Curve


def children(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from children(child)
        child = child.get_next_sibling()


class LayoutApp(App):
    def build_page(self, key, page):
        if key in ('overview', 'indicator', 'cpu', 'fan'):
            super().build_page(key, page)

    def update(self, force=False):
        return False

    def execute(self, argv, on_done=None):
        raise AssertionError(f'Unexpected action during layout check: {argv}')


app = LayoutApp()
app.data = {'battery': {'batteries': [{'fields': {'capacity': 82}}]},
            'network': {'ssid': 'test-network-with-a-long-name-01'},
            'power': {'sample': {'watts': 7.5, 'temperature': 48},
                      'history': [[1700000000, 2.5], [1700000060, 7.5]]}}
app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
widths = []
charts = []
errors = []
complete = False


def callback_error(kind, value, trace):
    # Exceptions from drawing and signal callbacks normally only go to stderr.
    errors.append(repr(value))
    sys.__excepthook__(kind, value, trace)
    app.quit()


def check_scroll(page):
    adj = page.get_hadjustment()
    assert 0 < adj.get_page_size() and adj.get_upper() <= adj.get_page_size() + 1, (
        adj.get_upper(), adj.get_page_size())


def check_power_and_fan():
    app.nav.select_row(app.nav.get_row_at_index(app.page_ids.index('cpu')))
    power_data = app.data['power']
    cpu_page = app.stack.get_visible_child()
    for presets, selected, other in [(power.SR3_PRESETS, '最高性能 35 W', '增强性能 25 W'),
                                     (power.PRESETS, '温控性能 20 W', '最高性能 35 W')]:
        power_data.update(mode='adaptive', presets=presets)
        app.render_values()
        shown = [b for b in children(cpu_page) if isinstance(b, Gtk.Button) and b.get_parent().get_visible()]
        assert [b.get_label() for b in shown if b.has_css_class('pou-current')] == [selected]
        assert all(b.get_label() != other for b in shown)
    app.nav.select_row(app.nav.get_row_at_index(app.page_ids.index('fan')))
    curve = next(w for w in children(app.stack.get_visible_child()) if isinstance(w, Curve))
    for mode in ('standard', 'quiet', 'performance', 'manual', 'custom'):
        config = dict(fan.DEFAULT, mode=mode, available=True)
        power_data['fan'] = dict(config, plot=fan.plot(config, 0, software_quiet=True))
        app.render_values()
        assert curve.editable == (mode == 'custom')
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 260, 244)
        curve.draw(curve, cairo.Context(surface), 260, 244)
        assert any(bytes(surface.get_data()))
        curve.begin(None, *curve.position(1))
        curve.move(None, 0, -12)
        assert (curve.values[1] > fan.DEFAULT['curve'][1]) == curve.editable
        fan.validate(dict(config, curve=curve.values))
    edited = list(curve.values)
    curve.begin(None, *curve.position(-1))
    curve.move(None, 0, 60)
    assert curve.values == edited
    curve.set_editable(False)
    curve.series = [{'label': 'A', 'points': [(10, 20), (100, 100)]}]
    curve.draw(curve, cairo.Context(surface), 260, 244)
    assert 0 < curve.point(10, 20)[0] < curve.point(100, 100)[0] < 260


def check_expanded():
    global complete
    if app.window.get_width() < 900 or app.stack.get_transition_running():
        return True
    assert not app.split_view.get_collapsed()
    assert app.nav.get_can_focus()
    assert app.stack.get_visible_child_name() == 'fan'
    assert app.nav.get_selected_row().get_index() == app.page_ids.index('fan')
    check_scroll(app.stack.get_visible_child())
    assert app.nav.get_selected_row().grab_focus()
    complete = True
    app.quit()
    return False


def check_indicator():
    page = app.stack.get_visible_child()
    if app.stack.get_transition_running() or page.get_width() == 0:
        return True
    check_scroll(page)
    buttons = [w for w in children(page) if isinstance(w, Gtk.CheckButton)
               and isinstance(w.get_parent(), Gtk.FlowBoxChild)]
    assert len(buttons) == len(statusbar.OPTIONS)
    assert buttons[0].grab_focus()
    flow = buttons[0].get_parent().get_parent()
    assert flow.child_focus(Gtk.DirectionType.TAB_FORWARD)
    assert app.window.get_focus() == buttons[1]
    assert flow.child_focus(Gtk.DirectionType.TAB_BACKWARD)
    assert app.window.get_focus() == buttons[0]
    icon = next(w for w in children(page) if isinstance(w, Gtk.CheckButton)
                and w.get_label() == '触控板动态图标')
    with patch.object(statusbar, 'save', side_effect=OSError('无法保存')) as save:
        icon.set_active(False)
        assert icon.get_active() and app.message.get_label() == '无法保存'
        save.assert_called_once_with(['battery'], touchpad_icon=False)
        buttons[0].set_active(False)
        assert buttons[0].get_active() and save.call_count == 2
    check_power_and_fan()
    app.window.set_default_size(1020, 720)
    GLib.timeout_add(800, check_expanded)
    return False


def measure():
    global complete
    page = app.stack.get_child_by_name('overview')
    # A resize can take multiple frames under software rendering.
    expected = (800, 1200, 360)[len(widths)]
    if abs(app.window.get_width() - expected) > 40 or page.get_width() == 0:
        return True
    check_scroll(page)
    buttons = [w for w in children(page) if isinstance(w, Gtk.Button) and w.get_label() in ('显示图标','隐藏图标')]
    assert len(buttons) == 2
    cells = [b.get_parent() for b in buttons]
    flow = cells[0].get_parent()
    values = [b.get_width() for b in buttons]
    assert min(values) >= 65 and abs(values[0]-values[1]) < 3, values
    # Gtk.Button.get_width excludes CSS padding and border. Compare row allocations.
    valid, bounds = cells[-1].compute_bounds(flow)
    assert valid and bounds.get_x() + bounds.get_width() >= flow.get_width() - 12
    widths.append((app.window.get_width(),values[0]))
    chart = next(w for w in children(page) if isinstance(w, Chart))
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 240, 135)
    chart.draw(chart, cairo.Context(surface), 240, 135)
    charts.append(bytes(surface.get_data()))
    assert any(charts[-1]), 'Empty chart'
    if len(widths) == 1:
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        app.window.set_default_size(1200,720)
        return True
    if len(widths) == 2:
        assert charts[0] != charts[1], 'Chart colors did not change with the theme'
        assert widths[1][0] > widths[0][0] and widths[1][1] > widths[0][1], widths
        if app.split_view is not None:
            app.window.set_default_size(360, 580)
            return True
        complete = True
        app.quit()
        return False
    assert widths[-1][0] <= 400, widths
    assert app.stack.get_visible_child_name() == 'overview'
    assert app.split_view.get_collapsed() and not app.split_view.get_show_sidebar()
    readings = [w for w in children(page) if w.has_css_class('pou-metric')]
    tiles = [w.get_parent() for w in readings]
    assert len(tiles) == 3 and all(w.get_visible() for w in tiles)
    valid, bounds = tiles[-1].compute_bounds(tiles[0])
    assert valid and bounds.get_y() > 0
    assert not tiles[0].get_parent().child_focus(Gtk.DirectionType.TAB_FORWARD)
    assert buttons[0].grab_focus()
    assert flow.child_focus(Gtk.DirectionType.TAB_FORWARD)
    assert app.window.get_focus() == buttons[1]
    del app.data['power']['sample']['watts']
    app.render_values()
    assert [w.get_visible() for w in tiles] == [True, False, True]
    toggle = next(w for w in children(app.window) if isinstance(w, Gtk.ToggleButton)
                  and w.get_tooltip_text() == '页面导航')
    assert toggle.get_visible()
    toggle.set_active(True)
    assert app.split_view.get_show_sidebar()
    target = app.nav.get_row_at_index(app.page_ids.index('indicator'))
    app.nav.select_row(target)
    app.nav.emit('row-activated', target)
    assert app.stack.get_visible_child_name() == 'indicator'
    assert not app.split_view.get_show_sidebar() and not toggle.get_active()
    GLib.timeout_add(650, check_indicator)
    return False


def start():
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    app.window.set_default_size(800,720)
    GLib.timeout_add(650,measure)
    return False

GLib.timeout_add_seconds(2,start)
GLib.timeout_add_seconds(40,lambda: app.quit() or False)
with patch.object(sys, 'excepthook', callback_error), patch.object(statusbar, 'load', return_value=['battery']), \
        patch.object(statusbar, 'save'), patch.object(statusbar, 'icon_enabled', return_value=True):
    app.run(None)
if errors or not complete:
    raise SystemExit(f'Layout check failed: {errors}, {widths}')
print('GUI_LAYOUT_OK', widths, flush=True)
