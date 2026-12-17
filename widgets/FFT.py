"""FFT spectrum display widget (display-only card).

Span, zoom, fit and lock controls live in the menu bar "Spectrum" menu.
"""

import dearpygui.dearpygui as dpg

from config import TARGET_MAG_THRESHOLD_DBM, THEME_COLORS
from widgets.common import card_header, line_theme


def _create_threshold_theme() -> None:
    if not dpg.does_item_exist("fft_threshold_theme"):
        d = THEME_COLORS["danger"]
        with dpg.theme(tag="fft_threshold_theme"):
            with dpg.theme_component(dpg.mvInfLineSeries):
                dpg.add_theme_color(dpg.mvPlotCol_Line, (d[0], d[1], d[2], 180), category=dpg.mvThemeCat_Plots)
                dpg.add_theme_style(dpg.mvPlotStyleVar_LineWeight, 1.3, category=dpg.mvThemeCat_Plots)


def create_fft_widget(parent, width, height):
    """Spectrum card: header with live cursor read-out + beat-frequency plot."""
    line_theme("fft_ch1_theme", THEME_COLORS["accent"], 1.6)
    line_theme("fft_ch2_theme", THEME_COLORS["accent_amber"], 1.4)
    _create_threshold_theme()

    card_header(parent, "Spectrum", "Beat frequency  ·  1 kHz = 3 m",
                readout_tag="fft_cursor_readout", readout_default="hover plot for range")

    with dpg.plot(parent=parent, height=-1, width=-1, no_title=True, no_menus=True,
                  no_mouse_pos=True, crosshairs=True, tag="fft_plot"):
        dpg.add_plot_legend(location=dpg.mvPlot_Location_NorthEast, horizontal=True)

        dpg.add_plot_axis(dpg.mvXAxis, label="kHz", tag="fft_xaxis")
        dpg.add_plot_axis(dpg.mvYAxis, label="dBm", tag="fft_yaxis", lock_min=True, lock_max=True)

        ch1 = dpg.add_line_series([], [], label="CH0", parent="fft_yaxis", tag="fft_ch1_series")
        dpg.bind_item_theme(ch1, "fft_ch1_theme")
        ch2 = dpg.add_line_series([], [], label="CH2", parent="fft_yaxis", tag="fft_ch2_series")
        dpg.bind_item_theme(ch2, "fft_ch2_theme")
        thresh = dpg.add_inf_line_series([float(TARGET_MAG_THRESHOLD_DBM)], horizontal=True,
                                         label="Threshold", parent="fft_yaxis", tag="fft_threshold_line")
        dpg.bind_item_theme(thresh, "fft_threshold_theme")


def set_threshold_line(threshold_dbm: float) -> None:
    """Move the horizontal detection threshold line on the FFT plot."""
    if dpg.does_item_exist("fft_threshold_line"):
        dpg.set_value("fft_threshold_line", [[float(threshold_dbm)]])
