#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Puppet Warp: ARAP-based non-destructive deform filter for GIMP 3."""

import ctypes
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import time
import traceback

sys.dont_write_bytecode = True

import gi

gi.require_version("Gimp", "3.0")
gi.require_version("GimpUi", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gegl", "0.4")

from gi.repository import Gimp, GimpUi, Gtk, Gdk, Gegl, GLib, Gio

try:
    import cairo
except ImportError:
    from gi.repository import cairo

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


_PW_HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.path.expanduser("~/.config/GIMP/3.2/plug-ins/puppet-warp")
if _PW_HERE not in sys.path:
    sys.path.insert(0, _PW_HERE)

from puppet_warp_native import (
    _pw_lib_handle,
    _pw_op_fresh,
    GEGL_OP_NAME,
    GEGL_USER_DIR,
    MAX_PINS,
    PLUGIN_DIR,
    PLUG_IN_BINARY,
    PLUG_IN_PROC,
    _PW_DEBUG,
    _as_list,
    _dialog_lock_acquire,
    _dialog_lock_release,
    _hug_default_size,
    _layer_index,
    _load_arap_lib,
    _unpack_offsets,
    ensure_op,
)
from puppet_warp_resize import (
    _resize_drawable_plan,
    apply_filter_to_drawable,
    remove_filter_from_drawable,
)
from puppet_warp_extras import PuppetWarpExtrasMixin


class Pin:
    __slots__ = ("sx", "sy", "dx", "dy", "theta", "scale", "qx", "qy", "taper", "depth")

    def __init__(self, sx, sy):
        self.sx = float(sx)
        self.sy = float(sy)
        self.dx = float(sx)
        self.dy = float(sy)
        self.theta = 0.0
        self.scale = 1.0
        self.qx = float(sx)
        self.qy = float(sy)
        self.taper = 0.0
        self.depth = 0


def load_existing_params(drawable):
    try:
        for f in list(drawable.get_filters() or []):
            try:
                if f.get_operation_name() == GEGL_OP_NAME:
                    cfg = f.get_config()
                    if cfg is not None:
                        s = cfg.get_property("params-json")
                        if s:
                            return json.loads(s)
            except Exception:
                pass
    except Exception:
        pass

    return None


class PuppetWarpDialog(Gtk.Dialog, PuppetWarpExtrasMixin):
    _dead = False
    extend_on = False
    _extend_supported = True
    pad_left = 0
    pad_top = 0
    pad_right = 0
    pad_bottom = 0
    preview_pad_left = 0
    preview_pad_top = 0
    preview_pad_right = 0
    preview_pad_bottom = 0
    _open_pad_left = 0
    _open_pad_top = 0
    _open_pad_right = 0
    _open_pad_bottom = 0
    max_extend = 8192

    def __init__(self, image, drawable):
        super().__init__(
            title="Puppet Warp (ARAP)",
            modal=False,
            destroy_with_parent=True,
        )

        self._dead = False
        self.image = image
        self.drawable = drawable

        cw = drawable.get_width()
        ch = drawable.get_height()

        ww, wh = _hug_default_size(cw, ch)
        self.set_default_size(ww, wh)
        # Real window maximize button (title bar) + auto-fit on maximize/restore
        self.set_resizable(True)
        try:
            self.set_type_hint(Gdk.WindowTypeHint.NORMAL)
        except Exception:
            pass
        self._was_maximized = False
        self.connect("window-state-event", self._on_window_state)

        self.pad_left = 0
        self.pad_top = 0
        self.canvas_w = cw
        self.canvas_h = ch

        # Square-ish default grid matching image aspect ratio
        if cw > 0 and ch > 0:
            if cw <= ch:
                self.cols = 16
                self.rows = max(16, min(48, int(round(16.0 * ch / cw))))
            else:
                self.rows = 16
                self.cols = max(16, min(48, int(round(16.0 * cw / ch))))
        else:
            self.cols = 16
            self.rows = 16

        self.puppet_x = 0.0
        self.puppet_y = 0.0
        self.puppet_w = float(cw)
        self.puppet_h = float(ch)

        # Reopening an extended filter: the editor only needs the original
        # (un-padded) rect, so fetch just that instead of the whole padded
        # layer and re-reading it later in _heal_reopen_pad().
        _hit, prev = _params_cache_take(drawable)
        if not _hit:
            prev = load_existing_params(drawable)
        fx, fy, fw, fh = 0, 0, cw, ch
        self._prefetch_rect = None
        try:
            if prev:
                _ow = int(prev.get("orig_width", 0) or 0)
                _oh = int(prev.get("orig_height", 0) or 0)
                _pl = max(0, int(prev.get("pad_left", 0) or 0))
                _pt = max(0, int(prev.get("pad_top", 0) or 0))
                if (_ow > 0 and _oh > 0 and _ow <= cw and _oh <= ch
                        and _pl + _ow <= cw and _pt + _oh <= ch
                        and (_ow, _oh, _pl, _pt) != (cw, ch, 0, 0)):
                    fx, fy, fw, fh = _pl, _pt, _ow, _oh
                    self._prefetch_rect = (fx, fy, fw, fh)
        except Exception:
            fx, fy, fw, fh = 0, 0, cw, ch
            self._prefetch_rect = None

        rect = Gegl.Rectangle.new(fx, fy, fw, fh)
        raw = bytes(
            drawable.get_buffer().get(
                rect,
                1.0,
                "cairo-ARGB32",
                Gegl.AbyssPolicy.NONE,
            )
        )

        self.src_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, fw, fh)
        self.src_surface.get_data()[:] = raw
        self.src_surface.mark_dirty()

        self._alpha = None
        if HAS_NUMPY:
            alpha_byte = 3 if sys.byteorder == "little" else 0
            self._alpha = (
                np.frombuffer(raw, dtype=np.uint8)
                .reshape(fh, fw, 4)[:, :, alpha_byte]
                .copy()
            )
        del raw

        self._bg_surface = None
        self._bg_off_x = 0
        self._bg_off_y = 0
        self._bg_alpha = 1.0
        self._bg_bounds = None
        self.bg_mode = "below"
        self._bg_keys = ("off", "below", "composite")
        self._mesh_keys = ("off", "cells", "triangles", "both")
        self._deform_modes = (
            ("normal",  "Normal — Balanced"),
            ("rigid",   "Rigid — Preserve"),
            ("distort", "Distort — Flexible"),
            ("organic", "Organic — Hữu cơ"),
            ("hybrid",  "Hybrid ARAP"),
        )
        self._deform_keys = tuple(k for k, _ in self._deform_modes)
        self.deform_mode = "normal"

        self._bg_layers = None
        self._bg_pos = None
        self._bg_ox = 0
        self._bg_oy = 0
        self._bg_mip = None
        self._bg_ver = 0
        self._src_mip = None
        self._css_provider = None

        try:
            self._bg_layers = _as_list(self.image.get_layers())
            self._bg_pos = _layer_index(self._bg_layers, drawable)
            self._bg_ox, self._bg_oy = _unpack_offsets(drawable.get_offsets())
        except Exception as e:
            print(f"[puppet-warp] bg: layer lookup failed ({e})")

        self._cw_list_cache = {}
        self._cw_payload_cache = {}
        self._cell_active_cache = {}
        self._bounds_np_cache = None

        self.pins = []
        self.active_pin_index = None
        self.hovered_pin_index = None

        self.is_dragging_pin = False
        self.is_rotating = False
        self.is_scaling = False
        self.is_moving_pivot = False
        self.rot_grab = 0.0
        self.scale_grab = 1.0
        self.scale_grab_dist = 1.0
        self.scale_pin0 = (0.0, 0.0)

        self.selected = set()
        self.multi_orig = None
        self.multi_anchor = None
        self.mesh_style = "cells"
        self.mesh_color = (0.2, 0.9, 1.0)

        self.drag_offset = (0.0, 0.0)
        self.puppet_radius = max(400.0, math.hypot(cw, ch))

        self.pan_x = 25.0
        self.pan_y = 25.0
        self.zoom = 1.0

        self.is_panning = False
        self.pan_start = (0.0, 0.0)

        self._update_timer = None
        self._draft_solve = False
        self._rz_timer = None
        self._motion_timer = None
        self._motion_pending = False
        self._last_drag_world = None
        self._drag_min_step = 0.5

        self.deformed_verts = None
        self._last_good_verts = None

        self._tri_stat = {
            "draw": 0,
            "det": 0,
            "scale": 0,
            "mdet": 0,
            "cairo": 0,
        }

        self._checker = None
        self._checker_surf = None
        self._checker_w = 0
        self._checker_h = 0

        self._dst_surface = None
        self._dst_scaled = None
        self._raster_key = None
        self._raster_zoom = None

        self._solve_seq = 0

        self._grid = None
        self._grid_sig = None
        self._grid_cw_sig = None

        self._last_solve_sig = None
        self._tick_ms = 40.0
        self._render_ms = 0.0
        self._idle_iters = 30
        self._drag_iters = int(os.environ.get("PW_DRAG_ITERS", "28"))
        self._drag_tol = float(os.environ.get("PW_DRAG_TOL", "0.08"))
        self._warm_solve = False

        self._verts_raw = None
        self._verts_raw_n = 0
        self._verts_raw_np = None
        self._verts_raw_seq = -1

        self._undo_stack = []
        self._redo_stack = []
        self._drag_pushed = False

        self.pin_edge = False
        self.rotate_on = True
        self.taper = 0.0
        self.use_stiffness = True
        self._updating_panel = False
        self._edit_burst_pending = False

        self.restored_pins = 0

        if prev:
            try:
                self.cols = max(2, min(64, int(prev.get("cols", self.cols))))
                self.rows = max(2, min(64, int(prev.get("rows", self.rows))))
                self.pin_edge = bool(prev.get("pin_edge", False))
                self.rotate_on = bool(prev.get("rotate_on", True))
                self.use_stiffness = bool(prev.get("use_stiffness", True))

                dm = str(prev.get("deform_mode", "normal")).strip().lower()
                if dm in self._deform_keys:
                    self.deform_mode = dm

                bm = str(prev.get("bg_mode", "below")).strip().lower()
                if bm == "full":
                    bm = "composite"
                if bm not in self._bg_keys:
                    bm = "below"
                self.bg_mode = bm

                ms = str(prev.get("mesh_style", self.mesh_style)).strip().lower()
                if ms in self._mesh_keys:
                    self.mesh_style = ms

                mc = prev.get("mesh_color")
                if isinstance(mc, (list, tuple)) and len(mc) >= 3:
                    try:
                        self.mesh_color = tuple(
                            max(0.0, min(1.0, float(x))) for x in mc[:3]
                        )
                    except Exception:
                        pass
            except Exception:
                pass

            pf = prev.get("pins_flat") or []
            truncated = False
            for i in range(0, len(pf) - 3, 4):
                if len(self.pins) >= MAX_PINS:
                    truncated = True
                    break
                p = Pin(pf[i], pf[i + 1])
                p.dx = pf[i] + pf[i + 2]
                p.dy = pf[i + 1] + pf[i + 3]
                p.qx = p.dx
                p.qy = p.dy
                self.pins.append(p)

            if truncated:
                print(f"[puppet-warp] loaded pins truncated to {MAX_PINS}")

            pr = prev.get("pin_rot") or []
            ps = prev.get("pin_scale") or []
            pt = prev.get("pin_taper") or []
            pd = prev.get("pin_depth") or []

            for i, p in enumerate(self.pins):
                if i < len(pr):
                    try:
                        p.theta = float(pr[i])
                    except Exception:
                        pass
                if i < len(ps):
                    try:
                        p.scale = float(ps[i])
                    except Exception:
                        pass
                if i < len(pt):
                    try:
                        p.taper = max(0.0, min(1.0, float(pt[i])))
                    except Exception:
                        pass
                if i < len(pd):
                    try:
                        nd = int(pd[i])
                        p.depth = -999 if nd < -999 else (999 if nd > 999 else nd)
                    except Exception:
                        pass

            if pt:
                try:
                    self.taper = max(0.0, min(1.0, float(pt[0])))
                except Exception:
                    self.taper = 0.0

            self.restored_pins = len(self.pins)

        if not hasattr(self, "extend_on"):
            self.extend_on = False
        if not hasattr(self, "_extend_supported"):
            self._extend_supported = True

        for _attr, _val in (
            ("pad_left", 0),
            ("pad_top", 0),
            ("pad_right", 0),
            ("pad_bottom", 0),
            ("preview_pad_left", 0),
            ("preview_pad_top", 0),
            ("preview_pad_right", 0),
            ("preview_pad_bottom", 0),
            ("_open_pad_left", 0),
            ("_open_pad_top", 0),
            ("_open_pad_right", 0),
            ("_open_pad_bottom", 0),
            ("max_extend", 8192),
        ):
            if not hasattr(self, _attr):
                setattr(self, _attr, _val)

        self._heal_reopen_pad(prev)
        if self._prefetch_rect is not None or (
            self.src_surface.get_width() != self.canvas_w
            or self.src_surface.get_height() != self.canvas_h
        ):
            # heal did not consume the prefetched sub-rect: reload the whole
            # canvas so the surface always matches the canvas size
            self._prefetch_rect = None
            _raw = bytes(
                drawable.get_buffer().get(
                    Gegl.Rectangle.new(0, 0, self.canvas_w, self.canvas_h),
                    1.0, "cairo-ARGB32", Gegl.AbyssPolicy.NONE,
                )
            )
            self.src_surface = cairo.ImageSurface(
                cairo.FORMAT_ARGB32, self.canvas_w, self.canvas_h
            )
            self.src_surface.get_data()[:] = _raw
            self.src_surface.mark_dirty()
            self._alpha = None
            if HAS_NUMPY:
                _ab = 3 if sys.byteorder == "little" else 0
                self._alpha = (
                    np.frombuffer(_raw, dtype=np.uint8)
                    .reshape(self.canvas_h, self.canvas_w, 4)[:, :, _ab]
                    .copy()
                )
            del _raw
        self._refresh_bg_preview()
        self._init_extras(prev)
        self._build_ui()
        self._sync_extras_ui()
        self._sync_pin_panel()

        self.connect("key-press-event", self._on_dialog_key)
        self.connect("destroy", self._on_destroy)

        if self.restored_pins:
            self.status_label.set_label(
                f"Restored {self.restored_pins} pins from the active Puppet Warp filter. "
                "Use Clear Pins to start a new session."
            )

        self.fit_to_view()
        self._solve_preview()

    def _on_dialog_key(self, w, e):
        kv = e.keyval
        focus = self.get_focus()

        if isinstance(focus, Gtk.Entry):
            return False

        if kv == Gdk.KEY_Escape:
            if e.state & (Gdk.ModifierType.MOD1_MASK
                          | Gdk.ModifierType.CONTROL_MASK
                          | Gdk.ModifierType.SHIFT_MASK):
                return self._on_key_press(w, e)
            self.response(Gtk.ResponseType.CANCEL)
            return True

        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.response(Gtk.ResponseType.OK)
            return True

        arrows = (
            Gdk.KEY_Left,
            Gdk.KEY_Right,
            Gdk.KEY_Up,
            Gdk.KEY_Down,
            Gdk.KEY_KP_Left,
            Gdk.KEY_KP_Right,
            Gdk.KEY_KP_Up,
            Gdk.KEY_KP_Down,
        )
        if kv in arrows and isinstance(focus, (Gtk.Scale, Gtk.ComboBox)):
            return False

        return self._on_key_press(w, e)

    def _on_destroy(self, w):
        self._dead = True
        for _m in ("_src_mip", "_bg_mip", "_fg_mip"):
            if hasattr(self, _m):
                self._free_mip(_m)

        for _s in (
            "_vp_surface",
            "_dst_surface",
            "_dst_scaled",
            "_bg_surface",
            "_fg_surface",
            "src_surface",
            "_checker_surf",
        ):
            surf = getattr(self, _s, None)
            if surf is not None:
                try:
                    surf.finish()
                except Exception:
                    pass
                setattr(self, _s, None)

        self._checker = None
        self._mesh_path_cache = None
        self._alpha = None
        self._verts_raw = None
        self._verts_raw_np = None
        self.deformed_verts = None
        self._last_good_verts = None
        self._cw_list_cache.clear()
        self._cw_payload_cache.clear()
        self._cell_active_cache.clear()
        self._undo_stack.clear()
        self._redo_stack.clear()
        if hasattr(self, "_snapshots") and isinstance(self._snapshots, dict):
            self._snapshots.clear()

        prov = getattr(self, "_css_provider", None)
        if prov is not None:
            try:
                screen = Gdk.Screen.get_default()
                if screen is not None:
                    Gtk.StyleContext.remove_provider_for_screen(screen, prov)
            except Exception:
                pass
            self._css_provider = None

        for attr in ("_update_timer", "_rz_timer", "_motion_timer"):
            tid = getattr(self, attr, None)
            if tid:
                try:
                    GLib.source_remove(tid)
                except Exception:
                    pass
                setattr(self, attr, None)

        g = getattr(self, "_grid", None)
        if g is not None:
            try:
                lib = _load_arap_lib()
                if lib is not None:
                    lib.arap_grid_free(g)
            except Exception:
                pass

            self._grid = None
            self._grid_sig = None
            self._grid_cw_sig = None

    def cell_weights(self, cols, rows):
        key = (cols, rows)
        hit = self._cw_list_cache.get(key)
        if hit is not None:
            return hit

        w = [1.0] * (cols * rows)

        if self._alpha is not None:
            h, wd = self._alpha.shape

            for r in range(rows):
                y0 = int(r * h / rows)
                y1 = max(y0 + 1, int((r + 1) * h / rows))

                for c in range(cols):
                    x0 = int(c * wd / cols)
                    x1 = max(x0 + 1, int((c + 1) * wd / cols))

                    blk = self._alpha[y0:y1, x0:x1]
                    m = float(blk.mean()) / 255.0
                    if m <= 0.02:
                        w[r * cols + c] = 0.0
                    else:
                        w[r * cols + c] = max(0.25, min(1.0, m * 2.5))

        if len(self._cw_list_cache) >= 4:
            self._cw_list_cache.clear()
        self._cw_list_cache[key] = w
        return w

    def cell_active_payload(self, cols, rows):
        key = (cols, rows)
        hit = self._cell_active_cache.get(key)
        if hit is not None:
            return hit

        n = cols * rows
        if self._alpha is not None:
            h, wd = self._alpha.shape
            flags = [0] * n
            for r in range(rows):
                y0 = max(0, int(r * h / rows) - 1)
                y1 = min(h, max(y0 + 1, int((r + 1) * h / rows) + 1))
                for c in range(cols):
                    x0 = max(0, int(c * wd / cols) - 1)
                    x1 = min(wd, max(x0 + 1, int((c + 1) * wd / cols) + 1))
                    if int(self._alpha[y0:y1, x0:x1].max()) > 0:
                        flags[r * cols + c] = 1
            arr = (ctypes.c_uint8 * n)(*flags)
        else:
            arr = (ctypes.c_uint8 * n)(*([1] * n))

        if len(self._cell_active_cache) >= 4:
            self._cell_active_cache.clear()
        self._cell_active_cache[key] = arr
        return arr

    def _build_ui(self):
        ca = self.get_content_area()
        ca.set_spacing(2)
        ca.set_border_width(3)

        try:
            self.get_style_context().add_class("pw-compact")

            provider = Gtk.CssProvider()
            provider.load_from_data(b"""
.pw-compact {
    padding: 0;
}

.pw-compact box {
    spacing: 3px;
}

.pw-compact label {
    padding: 0 1px;
}

.pw-compact button {
    min-height: 0;
    padding: 1px 5px;
}

.pw-compact spinbutton {
    min-height: 0;
    padding: 0;
}

.pw-compact spinbutton entry {
    min-height: 0;
    min-width: 0;
    padding: 0 2px;
}

.pw-compact spinbutton button {
    min-height: 0;
    min-width: 13px;
    padding: 0;
    margin: 0;
    border-width: 0;
}

.pw-compact combobox {
    min-height: 0;
    padding: 0;
}

.pw-compact checkbutton {
    padding: 0 2px;
}
""")

            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.add_provider_for_screen(
                    screen,
                    provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
                )

            self._css_provider = provider
        except Exception:
            pass

        def sep():
            s = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
            s.set_margin_top(2)
            s.set_margin_bottom(2)
            return s

        def small_spin(lo, hi, step, digits, chars):
            sp = Gtk.SpinButton.new_with_range(lo, hi, step)
            sp.set_digits(digits)
            sp.set_width_chars(chars)
            try:
                sp.set_alignment(0.5)
            except Exception:
                pass
            try:
                sp.set_numeric(True)
            except Exception:
                pass
            try:
                sp.set_max_width_chars(chars)
            except Exception:
                pass

            return sp

        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)

        row1.pack_start(Gtk.Label(label="Grid"), False, False, 0)

        self.cols_spin = small_spin(2, 64, 1, 0, 3)
        self.cols_spin.set_value(self.cols)
        self.cols_spin.set_tooltip_text("Mesh columns.")
        self._cols_id = self.cols_spin.connect("value-changed", self._on_grid_changed)
        row1.pack_start(self.cols_spin, False, False, 0)

        row1.pack_start(Gtk.Label(label="×"), False, False, 0)

        self.rows_spin = small_spin(2, 64, 1, 0, 3)
        self.rows_spin.set_value(self.rows)
        self.rows_spin.set_tooltip_text("Mesh rows.")
        self._rows_id = self.rows_spin.connect("value-changed", self._on_grid_changed)
        row1.pack_start(self.rows_spin, False, False, 0)

        row1.pack_start(sep(), False, False, 0)

        clear = Gtk.Button(label="Clear")
        clear.set_tooltip_text("Remove all pins.")
        clear.connect("clicked", lambda b: self._clear_pins())
        row1.pack_start(clear, False, False, 0)

        fit = Gtk.Button(label="Fit")
        fit.set_tooltip_text("Zoom view to fit the layer.")
        fit.connect("clicked", lambda b: self.fit_to_view())
        row1.pack_start(fit, False, False, 0)

        self.max_btn = Gtk.Button(label="Maximize")
        self.max_btn.set_tooltip_text("Maximize / restore this window (view auto-fits).")
        self.max_btn.connect("clicked", lambda b: self._toggle_maximize())
        row1.pack_start(self.max_btn, False, False, 0)

        reset = Gtk.Button(label="Reset")
        reset.set_tooltip_text("Reset deformation but keep pins.")
        reset.connect("clicked", lambda b: self._reset_warp())
        row1.pack_start(reset, False, False, 0)

        row1.pack_start(sep(), False, False, 0)

        row1.pack_start(Gtk.Label(label="Mode"), False, False, 0)

        self.deform_combo = Gtk.ComboBoxText()
        for _k, _lab in self._deform_modes:
            self.deform_combo.append_text(_lab)
        self.deform_combo.set_active(self._deform_keys.index(self.deform_mode))
        self.deform_combo.set_tooltip_text(
            "Deformation mode:\n"
            "• Normal — Balanced ARAP\n"
            "• Rigid — Preserve Structure (smoothed rigid rotations)\n"
            "• Distort — Flexible Deformation (high stretch/shear)\n"
            "• Organic — Biến dạng hữu cơ (smooth curvature + soft volume)\n"
            "• Hybrid ARAP — Adaptive ARAP/ASAP blend"
        )
        self._deform_id = self.deform_combo.connect("changed", self._on_deform_mode_changed)
        row1.pack_start(self.deform_combo, False, False, 0)

        row1.pack_start(sep(), False, False, 0)

        self.pin_count_label = Gtk.Label(label=f"0/{MAX_PINS}")
        self.pin_count_label.set_tooltip_text(f"Pin count / hard limit ({MAX_PINS}).")
        row1.pack_end(self.pin_count_label, False, False, 0)

        ca.pack_start(row1, False, False, 0)

        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)

        row2.pack_start(Gtk.Label(label="Mesh"), False, False, 0)

        self.mesh_combo = Gtk.ComboBoxText()
        for _lab in ("Off", "Cells", "Triangles", "Both"):
            self.mesh_combo.append_text(_lab)
        self.mesh_combo.set_active(self._mesh_keys.index(self.mesh_style))
        self.mesh_combo.set_size_request(86, -1)
        self.mesh_combo.set_tooltip_text(
            "Mesh display only. Soft cells are red when Alpha stiffness is on."
        )
        self._mesh_id = self.mesh_combo.connect("changed", self._on_mesh_changed)
        row2.pack_start(self.mesh_combo, False, False, 0)

        self.mesh_color_btn = Gtk.ColorButton()
        _mc = Gdk.RGBA()
        _mc.red, _mc.green, _mc.blue, _mc.alpha = (
            self.mesh_color[0],
            self.mesh_color[1],
            self.mesh_color[2],
            1.0,
        )
        self.mesh_color_btn.set_rgba(_mc)
        self.mesh_color_btn.set_size_request(28, -1)
        self.mesh_color_btn.set_tooltip_text("Mesh line color.")
        self._mesh_color_id = self.mesh_color_btn.connect("color-set", self._on_mesh_color)
        row2.pack_start(self.mesh_color_btn, False, False, 0)

        row2.pack_start(sep(), False, False, 0)

        options_btn = Gtk.MenuButton()
        options_btn.set_label("Options")
        options_btn.set_tooltip_text("Solver, presets, and extend settings.")

        options_pop = Gtk.Popover.new(options_btn)
        options_pop.set_position(Gtk.PositionType.BOTTOM)
        options_pop.set_modal(True)

        try:
            options_pop.get_style_context().add_class("pw-compact")
        except Exception:
            pass

        options_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        options_box.set_border_width(6)

        try:
            options_box.get_style_context().add_class("pw-compact")
        except Exception:
            pass

        self.stiff_check = Gtk.CheckButton(label="Alpha stiffness")
        self.stiff_check.set_active(self.use_stiffness)
        self.stiff_check.set_tooltip_text(
            "Use layer alpha as solver stiffness. Off makes the mesh uniform."
        )
        self._stiff_id = self.stiff_check.connect("toggled", self._on_stiffness_toggled)
        options_box.pack_start(self.stiff_check, False, False, 0)

        self.pin_edge_check = Gtk.CheckButton(label="Pin edge")
        self.pin_edge_check.set_active(self.pin_edge)
        self.pin_edge_check.set_tooltip_text("Keep the outer mesh border fixed.")
        self._pin_edge_id = self.pin_edge_check.connect("toggled", self._on_pin_edge_toggled)
        options_box.pack_start(self.pin_edge_check, False, False, 0)

        self.rotate_check = Gtk.CheckButton(label="Rotate/scale")
        self.rotate_check.set_active(self.rotate_on)
        self.rotate_check.set_tooltip_text(
            "Allow pins to rotate/scale. Values are kept when off."
        )
        self._rotate_id = self.rotate_check.connect("toggled", self._on_rotate_toggled)
        options_box.pack_start(self.rotate_check, False, False, 0)

        self.extend_check = Gtk.CheckButton(label="Extend image")
        self.extend_check.set_active(bool(getattr(self, "extend_on", False)))
        if getattr(self, "_extend_supported", True):
            self.extend_check.set_tooltip_text(
                "Grow the layer when pins pull pixels outside bounds."
            )
        else:
            self.extend_check.set_sensitive(False)
            self.extend_check.set_active(False)
            self.extend_check.set_tooltip_text(
                "Mask is padded along with the layer."
            )
        self._extend_id = self.extend_check.connect("toggled", self._on_extend_toggled)
        options_box.pack_start(self.extend_check, False, False, 0)

        self.merge_on = False
        self.merge_check = Gtk.CheckButton(label="Apply & merge")
        self.merge_check.set_active(False)
        self.merge_check.set_tooltip_text(
            "On OK, bake the warp into the layer instead of leaving an editable "
            "filter. No GEGL entry remains on the layer, but the pins cannot be "
            "re-edited afterwards (use Undo)."
        )
        self.merge_check.connect(
            "toggled", lambda b: setattr(self, "merge_on", bool(b.get_active()))
        )
        options_box.pack_start(self.merge_check, False, False, 0)

        options_box.pack_start(
            Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL),
            False,
            False,
            2,
        )

        preset_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        preset_row.pack_start(Gtk.Label(label="Presets"), False, False, 0)

        save_btn = Gtk.Button(label="Save")
        save_btn.set_tooltip_text("Save pins and settings as a reusable JSON preset.")
        save_btn.connect("clicked", self._on_preset_save)
        preset_row.pack_start(save_btn, False, False, 0)

        load_btn = Gtk.Button(label="Load")
        load_btn.set_tooltip_text("Load pins and settings from a JSON preset.")
        load_btn.connect("clicked", self._on_preset_load)
        preset_row.pack_start(load_btn, False, False, 0)

        options_box.pack_start(preset_row, False, False, 0)

        options_box.show_all()
        options_pop.add(options_box)
        options_btn.set_popover(options_pop)

        self.options_popover = options_pop

        row2.pack_start(options_btn, False, False, 0)

        ca.pack_start(row2, False, False, 0)
        self._build_extras_ui(ca, row2, options_box, sep, small_spin)

        row3 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        self.pin_row = row3

        row3.pack_start(Gtk.Label(label="Pin"), False, False, 0)
        row3.pack_start(sep(), False, False, 0)

        row3.pack_start(Gtk.Label(label="R°"), False, False, 0)
        self.pin_rot_spin = small_spin(-180.0, 180.0, 1.0, 0, 4)
        self.pin_rot_spin.set_value(0.0)
        self.pin_rot_spin.set_tooltip_text("Selected pin rotation.")
        self.pin_rot_spin.connect("value-changed", self._on_pin_rot_changed)
        row3.pack_start(self.pin_rot_spin, False, False, 0)

        row3.pack_start(Gtk.Label(label="S%"), False, False, 0)
        self.pin_scale_spin = small_spin(25.0, 400.0, 1.0, 0, 4)
        self.pin_scale_spin.set_value(100.0)
        self.pin_scale_spin.set_tooltip_text("Selected pin scale.")
        self.pin_scale_spin.connect("value-changed", self._on_pin_scale_changed)
        row3.pack_start(self.pin_scale_spin, False, False, 0)

        row3.pack_start(Gtk.Label(label="T"), False, False, 0)
        self.pin_taper_spin = small_spin(0.0, 1.0, 0.05, 2, 4)
        self.pin_taper_spin.set_value(0.0)
        self.pin_taper_spin.set_tooltip_text("Selected pin taper.")
        self.pin_taper_spin.connect("value-changed", self._on_pin_taper_changed)
        row3.pack_start(self.pin_taper_spin, False, False, 0)

        row3.pack_start(sep(), False, False, 0)

        row3.pack_start(Gtk.Label(label="D"), False, False, 0)
        self.pin_depth_spin = small_spin(-999.0, 999.0, 1.0, 0, 4)
        self.pin_depth_spin.set_value(0.0)
        self.pin_depth_spin.set_tooltip_text(
            "Selected pin depth. Higher draws in front. Keys [ and ]"
        )
        self.pin_depth_spin.connect("value-changed", self._on_pin_depth_changed)
        row3.pack_start(self.pin_depth_spin, False, False, 0)

        row3.pack_start(sep(), False, False, 0)

        row3.pack_start(Gtk.Label(label="Pivot"), False, False, 0)

        row3.pack_start(Gtk.Label(label="X"), False, False, 0)
        self.pin_pivot_x_spin = small_spin(-1000000.0, 1000000.0, 1.0, 0, 6)
        self.pin_pivot_x_spin.set_value(0.0)
        self.pin_pivot_x_spin.set_tooltip_text("Pivot X of selected pin. Runtime only.")
        self.pin_pivot_x_spin.connect("value-changed", self._on_pin_pivot_x_changed)
        row3.pack_start(self.pin_pivot_x_spin, False, False, 0)

        row3.pack_start(Gtk.Label(label="Y"), False, False, 0)
        self.pin_pivot_y_spin = small_spin(-1000000.0, 1000000.0, 1.0, 0, 6)
        self.pin_pivot_y_spin.set_value(0.0)
        self.pin_pivot_y_spin.set_tooltip_text("Pivot Y of selected pin. Runtime only.")
        self.pin_pivot_y_spin.connect("value-changed", self._on_pin_pivot_y_changed)
        row3.pack_start(self.pin_pivot_y_spin, False, False, 0)

        self.pin_reset_pivot_btn = Gtk.Button(label="Reset")
        self.pin_reset_pivot_btn.set_tooltip_text(
            "Move the pivot back onto the selected pin."
        )
        self.pin_reset_pivot_btn.connect("clicked", self._on_reset_pivot_clicked)
        row3.pack_start(self.pin_reset_pivot_btn, False, False, 0)

        ca.pack_start(row3, False, False, 0)

        row3.show_all()

        self.drawing_area = Gtk.DrawingArea()
        self.drawing_area.set_can_focus(True)
        self.drawing_area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )

        self.drawing_area.connect("draw", self._on_draw)
        self.drawing_area.connect("button-press-event", self._on_button_press)
        self.drawing_area.connect("button-release-event", self._on_button_release)
        self.drawing_area.connect("motion-notify-event", self._on_motion)
        self.drawing_area.connect("scroll-event", self._on_scroll)
        self.drawing_area.connect("leave-notify-event", self._on_leave)

        fr = Gtk.Frame()
        fr.set_shadow_type(Gtk.ShadowType.IN)
        fr.add(self.drawing_area)
        ca.pack_start(fr, True, True, 0)

        self.status_label = Gtk.Label(label="""Click add · drag move · Shift axis · right/Alt delete · double-click reset · \\ Before/After · Ctrl+; Guides.
Ring: dot rotate, body scale · Ctrl pivot · wheel: Ctrl zoom (over pin in rotate mode: scale), Shift pan ←→, Alt rot, Ctrl+Alt taper.
Shift click multi · Ctrl+A all · Del remove · arrows nudge · Alt+Esc clear · Enter apply · Esc cancel.
Options > Extend image grows the layer (and its mask) when needed · Pin depth: [ back / ] front.""")

        self.status_label.set_line_wrap(True)
        self.status_label.set_max_width_chars(112)
        self.status_label.set_xalign(0.0)
        self.status_label.set_hexpand(False)

        ca.pack_start(self.status_label, False, False, 0)

        self.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        self.add_button("_OK", Gtk.ResponseType.OK)

        self.show_all()

    def _deform_mode_id(self):
        try:
            return self._deform_keys.index(getattr(self, "deform_mode", "normal"))
        except ValueError:
            return 0

    def _on_deform_mode_changed(self, combo):
        idx = combo.get_active()
        if 0 <= idx < len(self._deform_keys):
            nm = self._deform_keys[idx]
            if nm == self.deform_mode:
                return
            self._exit_compare_modes(keep_shown=True)
            self._push_undo()
            self.deform_mode = nm
            self._warm_solve = False
            self._solve_preview()
            self._last_solve_sig = self._solve_sig()
            self.drawing_area.queue_draw()

    def _cw_payload(self):
        sig = (self.cols, self.rows, bool(self.use_stiffness))

        hit = self._cw_payload_cache.get(sig)
        if hit is not None:
            return hit

        if self.use_stiffness:
            cw = [round(x, 4) for x in self.cell_weights(self.cols, self.rows)]
        else:
            cw = [1.0] * (self.cols * self.rows)

        arr = (ctypes.c_float * len(cw))(*cw)

        hit = (arr, len(cw), sig)
        if len(self._cw_payload_cache) >= 4:
            self._cw_payload_cache.clear()
        self._cw_payload_cache[sig] = hit

        return hit

    def _get_deformed_verts(self):
        n_expect = (self.cols + 1) * (self.rows + 1)
        if self.deformed_verts is not None and len(self.deformed_verts) == n_expect:
            return self.deformed_verts
        if HAS_NUMPY and self._verts_raw_np is not None and self._verts_raw_n == n_expect:
            vv = self._verts_raw_np.tolist()
            self.deformed_verts = vv
            self._last_good_verts = vv
            return vv
        return self._last_good_verts

    def get_params_json(self):
        pins_flat = []

        for p in self.pins:
            sx = round(p.sx, 3)
            sy = round(p.sy, 3)
            ddx = round(p.dx - p.sx, 3)
            ddy = round(p.dy - p.sy, 3)
            pins_flat.extend([sx, sy, ddx, ddy])

        verts_flat = []
        n_expect = (self.cols + 1) * (self.rows + 1)
        verts = self._get_deformed_verts()

        if verts and len(verts) == n_expect:
            for vx, vy in verts:
                verts_flat.extend([round(vx, 4), round(vy, 4)])

        params = {
            "cols": int(self.cols),
            "rows": int(self.rows),
            "pin_edge": bool(self.pin_edge),
            "rotate_on": bool(self.rotate_on),
            "use_stiffness": bool(self.use_stiffness),
            "deform_mode": str(getattr(self, "deform_mode", "normal")),
            "extend": bool(getattr(self, "extend_on", False)),
            "pad_left": int(getattr(self, "pad_left", 0)),
            "pad_top": int(getattr(self, "pad_top", 0)),
            "pad_right": int(getattr(self, "pad_right", 0)),
            "pad_bottom": int(getattr(self, "pad_bottom", 0)),
            "bg_mode": str(self.bg_mode),
            "fg_mode": str(getattr(self, "fg_mode", "off")),
            "fg_on": bool(getattr(self, "fg_mode", "off") != "off"),
            "guides_on": bool(getattr(self, "guides_on", True)),
            "align_grid_on": bool(getattr(self, "align_grid_on", False)),
            "align_grid_step": int(getattr(self, "align_grid_step", 50)),
            "snap_on": bool(getattr(self, "snap_on", False)),
            "guides_local": [
                [g[0], round(float(g[1]), 2)]
                for g in getattr(self, "_local_guides", [])
            ],
            "mesh_style": str(self.mesh_style),
            "mesh_color": [
                round(float(self.mesh_color[0]), 4),
                round(float(self.mesh_color[1]), 4),
                round(float(self.mesh_color[2]), 4),
            ],
            "pin_rot": [round(p.theta, 4) for p in self.pins],
            "pin_scale": [round(p.scale, 4) for p in self.pins],
            "pin_taper": [round(p.taper, 3) for p in self.pins],
            "pin_depth": [int(p.depth) for p in self.pins],
            "orig_width": int(self.canvas_w),
            "orig_height": int(self.canvas_h),
            "pins_flat": pins_flat,
            "mask_flat": [round(x, 4) for x in self._cw_list()],
            "verts_flat": verts_flat,
        }

        return json.dumps(params, separators=(",", ":"), sort_keys=True)

    def _cw_list(self):
        if self.use_stiffness:
            return self.cell_weights(self.cols, self.rows)
        return [1.0] * (self.cols * self.rows)

    def _snap(self):
        return [(p.sx, p.sy, p.dx, p.dy, p.theta, p.scale, p.taper, p.depth, p.qx, p.qy)
                for p in self.pins]

    def _push_undo(self, state=None):
        entry = state if state is not None else self._snapshot_capture()
        self._undo_stack.append(entry)
        if len(self._undo_stack) > 64:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _restore_snapshot(self, snap):
        self.pins = []

        for t in snap:
            p = Pin(t[0], t[1])
            p.dx = t[2]
            p.dy = t[3]
            p.theta = t[4] if len(t) > 4 else 0.0
            p.scale = t[5] if len(t) > 5 else 1.0
            p.taper = t[6] if len(t) > 6 else 0.0
            p.depth = t[7] if len(t) > 7 else 0
            p.qx = t[8] if len(t) > 8 else p.dx
            p.qy = t[9] if len(t) > 9 else p.dy
            self.pins.append(p)

        self.active_pin_index = None
        self.hovered_pin_index = None
        self.is_dragging_pin = False
        self.is_rotating = False
        self.is_scaling = False
        self.is_moving_pivot = False
        self._drag_pushed = False
        self.selected = set()
        self.multi_orig = None
        self.multi_anchor = None

        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self._update_pin_count()
        self._sync_pin_panel()
        self.drawing_area.queue_draw()

    def _do_undo(self):
        if self._undo_stack:
            self._redo_stack.append(self._snapshot_capture())
            item = self._undo_stack.pop()
            if isinstance(item, dict):
                self._snapshot_apply_state(item, push_undo=False)
            else:
                self._restore_snapshot(item)
        return True

    def _do_redo(self):
        if self._redo_stack:
            self._undo_stack.append(self._snapshot_capture())
            item = self._redo_stack.pop()
            if isinstance(item, dict):
                self._snapshot_apply_state(item, push_undo=False)
            else:
                self._restore_snapshot(item)
        return True

    def _on_key_press(self, w, e):
        st = e.state
        ctrl = bool(st & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(st & Gdk.ModifierType.MOD1_MASK)
        shift = bool(st & Gdk.ModifierType.SHIFT_MASK)
        kv = e.keyval

        if kv == Gdk.KEY_backslash and not ctrl and not alt:
            if hasattr(self, "compare_orig_btn"):
                self.compare_orig_btn.set_active(not self.compare_orig_btn.get_active())
                return True

        if kv == Gdk.KEY_grave and not ctrl and not alt:
            if hasattr(self, "_on_compare_cycle"):
                return self._on_compare_cycle()

        if kv == Gdk.KEY_semicolon and ctrl:
            if hasattr(self, "guides_btn"):
                self.guides_btn.set_active(not self.guides_btn.get_active())
                return True

        if kv == Gdk.KEY_Escape:
            if alt and self.selected:
                self.selected = set()
                self._sync_pin_panel()
                self.drawing_area.queue_draw()
                return True
            return False

        if kv == Gdk.KEY_Delete:
            if not self.selected and self.active_pin_index is not None:
                if 0 <= self.active_pin_index < len(self.pins):
                    self.selected = {self.active_pin_index}

            if self.selected:
                self._delete_selected_pins()
                return True

            return False

        arrows = (
            Gdk.KEY_Left,
            Gdk.KEY_Right,
            Gdk.KEY_Up,
            Gdk.KEY_Down,
            Gdk.KEY_KP_Left,
            Gdk.KEY_KP_Right,
            Gdk.KEY_KP_Up,
            Gdk.KEY_KP_Down,
        )

        if kv in arrows:
            if not self.selected and self.active_pin_index is not None:
                if 0 <= self.active_pin_index < len(self.pins):
                    self.selected = {self.active_pin_index}

            if not self.selected:
                return False

            step = 10.0 if shift else 1.0
            dx = 0.0
            dy = 0.0

            if kv in (Gdk.KEY_Left, Gdk.KEY_KP_Left):
                dx = -step
            elif kv in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
                dx = step
            elif kv in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
                dy = -step
            elif kv in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
                dy = step

            self._nudge_selected(dx, dy)
            return True

        if kv == Gdk.KEY_bracketright:
            self._change_depth_selected(1)
            return True

        if kv == Gdk.KEY_bracketleft:
            self._change_depth_selected(-1)
            return True

        if not ctrl:
            return False

        if kv in (Gdk.KEY_a, Gdk.KEY_A):
            self.selected = set(range(len(self.pins)))
            if self.pins and self.active_pin_index is None:
                self.active_pin_index = 0
            self._sync_pin_panel()
            self.drawing_area.queue_draw()
            return True

        if kv in (Gdk.KEY_z, Gdk.KEY_Z):
            if shift:
                return self._do_redo()
            return self._do_undo()

        if kv in (Gdk.KEY_y, Gdk.KEY_Y):
            return self._do_redo()

        return False

    def _rot_handle_world(self, p):
        r = 28.0 / self.zoom
        return (p.qx + r * math.cos(p.theta), p.qy + r * math.sin(p.theta))

    def _find_handle_at(self, sx, sy, rad=12.0):
        if not self.rotate_on:
            return None

        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return None

        hx, hy = self._rot_handle_world(self.pins[i])
        px, py = self._world_to_screen(hx, hy)

        return i if (sx - px) ** 2 + (sy - py) ** 2 <= rad * rad else None

    def _ring_hit(self, sx, sy):
        i = self.active_pin_index
        if i is None or not (0 <= i < len(self.pins)):
            return None
        p = self.pins[i]
        qx, qy = self._world_to_screen(p.qx, p.qy)
        d = math.hypot(sx - qx, sy - qy)
        if abs(d - 28.0) <= 7.0 and d > 12.0:
            return i
        return None

    def _reset_warp(self):
        self._exit_compare_modes(keep_shown=False)
        self._push_undo()

        for p in self.pins:
            p.dx = p.sx
            p.dy = p.sy
            p.theta = 0.0
            p.scale = 1.0
            p.qx = p.sx
            p.qy = p.sy

        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self._sync_pin_panel()
        self.drawing_area.queue_draw()

    def _update_pin_count(self):
        lab = getattr(self, "pin_count_label", None)
        if lab is None:
            return

        n = len(self.pins)

        if n >= MAX_PINS:
            lab.set_markup(f'<span foreground="#ff6666">{n}/{MAX_PINS}</span>')
        else:
            lab.set_text(f"{n}/{MAX_PINS}")

    def _sync_pin_panel(self):
        if getattr(self, "_updating_panel", False):
            return

        i = self.active_pin_index
        valid = i is not None and 0 <= i < len(self.pins)

        rot = getattr(self, "pin_rot_spin", None)
        scale = getattr(self, "pin_scale_spin", None)
        taper = getattr(self, "pin_taper_spin", None)
        depth = getattr(self, "pin_depth_spin", None)
        px = getattr(self, "pin_pivot_x_spin", None)
        py = getattr(self, "pin_pivot_y_spin", None)
        rbtn = getattr(self, "pin_reset_pivot_btn", None)

        self._updating_panel = True
        try:
            for wdg in (rot, scale, taper, depth, px, py):
                if wdg is not None:
                    wdg.set_sensitive(valid)

            if rbtn is not None:
                rbtn.set_sensitive(valid)

            if valid:
                p = self.pins[i]

                if rot is not None:
                    rot.set_value(math.degrees(p.theta))
                if scale is not None:
                    scale.set_value(p.scale * 100.0)
                if taper is not None:
                    taper.set_value(p.taper)
                if depth is not None:
                    depth.set_value(float(p.depth))
                if px is not None:
                    px.set_value(p.qx)
                if py is not None:
                    py.set_value(p.qy)
            else:
                if rot is not None:
                    rot.set_value(0.0)
                if scale is not None:
                    scale.set_value(100.0)
                if taper is not None:
                    taper.set_value(0.0)
                if depth is not None:
                    depth.set_value(0.0)
                if px is not None:
                    px.set_value(0.0)
                if py is not None:
                    py.set_value(0.0)
        finally:
            self._updating_panel = False

        self._update_pin_count()

    def _begin_edit_burst(self):
        if getattr(self, "_dead", False):
            return

        if not getattr(self, "_edit_burst_pending", False):
            self._push_undo()
            self._edit_burst_pending = True
            GLib.timeout_add(350, self._end_edit_burst)

    def _end_edit_burst(self):
        self._edit_burst_pending = False
        return False

    def _on_pin_rot_changed(self, spin):
        if getattr(self, "_updating_panel", False):
            return

        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return

        self._begin_edit_burst()

        p = self.pins[i]
        rad = math.radians(spin.get_value())

        while rad > math.pi:
            rad -= 2 * math.pi
        while rad < -math.pi:
            rad += 2 * math.pi

        delta = rad - p.theta
        c, s = math.cos(delta), math.sin(delta)
        rx, ry = p.dx - p.qx, p.dy - p.qy

        p.dx = p.qx + c * rx - s * ry
        p.dy = p.qy + s * rx + c * ry
        p.theta = rad

        self._schedule_update()
        self.drawing_area.queue_draw()

    def _on_pin_scale_changed(self, spin):
        if getattr(self, "_updating_panel", False):
            return

        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return

        self._begin_edit_burst()

        p = self.pins[i]
        ns = max(0.25, min(4.0, spin.get_value() / 100.0))
        k = ns / p.scale if p.scale else 1.0

        p.dx = p.qx + (p.dx - p.qx) * k
        p.dy = p.qy + (p.dy - p.qy) * k
        p.scale = ns

        self._schedule_update()
        self.drawing_area.queue_draw()

    def _on_pin_taper_changed(self, spin):
        if getattr(self, "_updating_panel", False):
            return

        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return

        self._begin_edit_burst()

        p = self.pins[i]
        p.taper = max(0.0, min(1.0, spin.get_value()))

        self._schedule_update()
        self.drawing_area.queue_draw()

    def _on_pin_pivot_x_changed(self, spin):
        if getattr(self, "_updating_panel", False):
            return

        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return

        p = self.pins[i]
        p.qx = spin.get_value()
        self.drawing_area.queue_draw()

    def _on_pin_pivot_y_changed(self, spin):
        if getattr(self, "_updating_panel", False):
            return

        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return

        p = self.pins[i]
        p.qy = spin.get_value()
        self.drawing_area.queue_draw()

    def _on_reset_pivot_clicked(self, b):
        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return

        self._begin_edit_burst()

        p = self.pins[i]
        p.qx = p.dx
        p.qy = p.dy

        self._sync_pin_panel()
        self.drawing_area.queue_draw()

    def _delete_selected_pins(self):
        sel = {i for i in self.selected if 0 <= i < len(self.pins)}
        if not sel:
            return

        self._push_undo()

        old_active = self.active_pin_index
        new_pins = []

        for i, p in enumerate(self.pins):
            if i not in sel:
                new_pins.append(p)

        self.pins = new_pins

        if old_active is not None and old_active not in sel:
            self.active_pin_index = old_active - sum(1 for d in sel if d < old_active)
        else:
            self.active_pin_index = None

        self.selected = set()

        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self._update_pin_count()
        self._sync_pin_panel()
        self.drawing_area.queue_draw()

    def _nudge_selected(self, dx, dy):
        sel = {i for i in self.selected if 0 <= i < len(self.pins)}
        if not sel:
            return

        self._begin_edit_burst()

        for i in sel:
            p = self.pins[i]
            p.dx += dx
            p.dy += dy
            p.qx += dx
            p.qy += dy

        self._panel_sync_t = time.monotonic()
        self._sync_pin_panel()
        self._schedule_update()
        self.drawing_area.queue_draw()

    def _bg_index(self):
        keys = getattr(self, "_bg_keys", ("off", "below", "composite"))
        mode = getattr(self, "bg_mode", "below")
        try:
            return keys.index(mode)
        except Exception:
            return 1

    def _refresh_bg_preview(self):
        if hasattr(self, "_free_mip"):
            self._free_mip("_bg_mip")
        old_bg = getattr(self, "_bg_surface", None)
        if old_bg is not None:
            try:
                old_bg.finish()
            except Exception:
                pass
        self._bg_surface = None
        self._bg_off_x = 0
        self._bg_off_y = 0
        self._bg_alpha = 1.0
        self._bg_bounds = None
        self._bg_ver = getattr(self, "_bg_ver", 0) + 1

        keys = getattr(self, "_bg_keys", ("off", "below", "composite"))
        mode = getattr(self, "bg_mode", "below")
        if mode not in keys:
            mode = "below"
            self.bg_mode = mode

        if os.environ.get("PW_NO_BG") == "1" or mode == "off":
            da = getattr(self, "drawing_area", None)
            if da is not None:
                da.queue_draw()
            return

        layers = getattr(self, "_bg_layers", None)
        pos = getattr(self, "_bg_pos", None)
        if layers is None or pos is None:
            return

        ox = getattr(self, "_bg_ox", 0)
        oy = getattr(self, "_bg_oy", 0)

        if mode == "composite":
            self._build_bg_composite(layers, pos, ox, oy)
        else:
            self._build_bg_below(layers, pos, ox, oy)

        if self._bg_surface is not None and hasattr(self, "_build_mip_for_surface"):
            self._bg_mip = self._build_mip_for_surface(self._bg_surface)

        da = getattr(self, "drawing_area", None)
        if da is not None:
            da.queue_draw()

    def _build_bg_below(self, layers, pos, ox, oy):
        below_idx = None

        for i in range(pos + 1, len(layers)):
            try:
                if layers[i].get_visible():
                    below_idx = i
                    break
            except Exception:
                continue

        if below_idx is None:
            return

        try:
            bl = layers[below_idx]
            lx, ly = _unpack_offsets(bl.get_offsets())
            lw, lh = bl.get_width(), bl.get_height()
            op = max(0.0, min(1.0, bl.get_opacity() / 100.0))

            if lw <= 0 or lh <= 0 or op <= 0.0:
                return

            braw = bytes(
                bl.get_buffer().get(
                    Gegl.Rectangle.new(0, 0, lw, lh),
                    1.0,
                    "cairo-ARGB32",
                    Gegl.AbyssPolicy.NONE,
                )
            )

            bs = cairo.ImageSurface(cairo.FORMAT_ARGB32, lw, lh)
            bs.get_data()[:] = braw
            del braw
            bs.mark_dirty()

            self._bg_surface = bs
            self._bg_off_x = lx - ox
            self._bg_off_y = ly - oy
            self._bg_alpha = op
            self._bg_bounds = (
                float(self._bg_off_x),
                float(self._bg_off_y),
                float(lw),
                float(lh),
            )

        except Exception as e:
            print(f"[puppet-warp] bg below unavailable ({e})")
            self._bg_surface = None

    def _build_bg_composite(self, layers, pos, ox, oy):
        items = []
        minx = 1e18
        miny = 1e18
        maxx = -1e18
        maxy = -1e18

        for i in range(pos + 1, len(layers)):
            try:
                l = layers[i]
                if not l.get_visible():
                    continue

                lx, ly = _unpack_offsets(l.get_offsets())
                lw, lh = l.get_width(), l.get_height()
                op = max(0.0, min(1.0, l.get_opacity() / 100.0))
            except Exception:
                continue

            if lw <= 0 or lh <= 0 or op <= 0.0:
                continue

            x = float(lx - ox)
            y = float(ly - oy)

            items.append((l, x, y, lw, lh, op))

            minx = min(minx, x)
            miny = min(miny, y)
            maxx = max(maxx, x + float(lw))
            maxy = max(maxy, y + float(lh))

        if not items:
            return

        w = int(math.ceil(maxx - minx))
        h = int(math.ceil(maxy - miny))

        if w <= 0 or h <= 0:
            return

        MAX_BG_DIM = 8192
        MAX_BG_PIXELS = 64_000_000

        if w > MAX_BG_DIM or h > MAX_BG_DIM or w * h > MAX_BG_PIXELS:
            self._build_bg_below(layers, pos, ox, oy)
            return

        try:
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            ctx = cairo.Context(surf)

            for l, x, y, lw, lh, op in reversed(items):
                ls = None
                raw = None
                try:
                    raw = bytes(
                        l.get_buffer().get(
                            Gegl.Rectangle.new(0, 0, lw, lh),
                            1.0,
                            "cairo-ARGB32",
                            Gegl.AbyssPolicy.NONE,
                        )
                    )

                    ls = cairo.ImageSurface(cairo.FORMAT_ARGB32, lw, lh)
                    ls.get_data()[:] = raw
                    del raw
                    raw = None
                    ls.mark_dirty()

                    ctx.save()
                    ctx.translate(x - minx, y - miny)
                    ctx.set_source_surface(ls, 0, 0)
                    ctx.paint_with_alpha(op)
                    ctx.restore()

                except Exception:
                    continue
                finally:
                    raw = None
                    if ls is not None:
                        try:
                            ls.finish()
                        except Exception:
                            pass

            surf.flush()

            self._bg_surface = surf
            self._bg_off_x = minx
            self._bg_off_y = miny
            self._bg_alpha = 1.0
            self._bg_bounds = (float(minx), float(miny), float(w), float(h))

        except Exception as e:
            print(f"[puppet-warp] bg composite unavailable ({e})")
            self._bg_surface = None

    def _on_bg_mode_changed(self, combo):
        if getattr(self, "_updating_extras", False):
            return

        keys = getattr(self, "_bg_keys", ("off", "below", "composite"))
        idx = combo.get_active()

        if 0 <= idx < len(keys):
            self.bg_mode = keys[idx]

        self._refresh_bg_preview()

    def _set_blocked(self, widget, handler_id, setter, value):
        if widget is None:
            return

        if handler_id:
            try:
                widget.handler_block(handler_id)
            except Exception:
                pass

        try:
            setter(value)
        finally:
            if handler_id:
                try:
                    widget.handler_unblock(handler_id)
                except Exception:
                    pass

    def _preset_dir(self):
        base = os.path.join(
            GLib.get_user_config_dir(),
            "GIMP",
            "3.2",
            "puppet-warp",
            "presets",
        )

        try:
            os.makedirs(base, exist_ok=True)
            return base
        except Exception:
            fallback = os.path.join(PLUGIN_DIR, "presets")
            os.makedirs(fallback, exist_ok=True)
            return fallback

    def _preset_json(self):
        pins_flat = []

        for p in self.pins:
            sx = round(p.sx, 3)
            sy = round(p.sy, 3)
            ddx = round(p.dx - p.sx, 3)
            ddy = round(p.dy - p.sy, 3)
            pins_flat.extend([sx, sy, ddx, ddy])

        return json.dumps(
            {
                "preset": "puppet-warp",
                "version": 1,
                "cols": int(self.cols),
                "rows": int(self.rows),
                "pin_edge": bool(self.pin_edge),
                "rotate_on": bool(self.rotate_on),
                "extend": bool(self.extend_on),
                "use_stiffness": bool(self.use_stiffness),
                "deform_mode": str(getattr(self, "deform_mode", "normal")),
                "bg_mode": str(self.bg_mode),
                "fg_mode": str(getattr(self, "fg_mode", "off")),
                "fg_on": bool(getattr(self, "fg_mode", "off") != "off"),
                "guides_on": bool(getattr(self, "guides_on", True)),
                "align_grid_on": bool(getattr(self, "align_grid_on", False)),
                "align_grid_step": int(getattr(self, "align_grid_step", 50)),
                "snap_on": bool(getattr(self, "snap_on", False)),
                "guides_local": [
                    [g[0], round(float(g[1]), 2)]
                    for g in getattr(self, "_local_guides", [])
                ],
                "mesh_style": str(self.mesh_style),
                "mesh_color": [
                    round(float(self.mesh_color[0]), 4),
                    round(float(self.mesh_color[1]), 4),
                    round(float(self.mesh_color[2]), 4),
                ],
                "orig_width": int(self.canvas_w),
                "orig_height": int(self.canvas_h),
                "pins_flat": pins_flat,
                "pin_rot": [round(p.theta, 4) for p in self.pins],
                "pin_scale": [round(p.scale, 4) for p in self.pins],
                "pin_taper": [round(p.taper, 3) for p in self.pins],
                "pin_depth": [int(p.depth) for p in self.pins],
            },
            indent=2,
            sort_keys=True,
        )

    def _on_preset_save(self, b):
        try:
            d = self._preset_dir()
        except Exception as e:
            self.status_label.set_label(f"Preset save failed: {e}")
            return

        chooser = Gtk.FileChooserDialog(
            title="Save Puppet Warp Preset",
            parent=self,
            action=Gtk.FileChooserAction.SAVE,
        )
        chooser.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Save",
            Gtk.ResponseType.ACCEPT,
        )
        chooser.set_current_name(time.strftime("puppet-warp-%Y%m%d-%H%M%S.json"))
        chooser.set_do_overwrite_confirmation(True)

        try:
            chooser.set_current_folder(d)
        except Exception:
            pass

        flt = Gtk.FileFilter()
        flt.set_name("JSON presets")
        flt.add_pattern("*.json")
        chooser.add_filter(flt)

        resp = chooser.run()
        fname = chooser.get_filename() if resp == Gtk.ResponseType.ACCEPT else None
        chooser.destroy()

        if not fname:
            return

        if not fname.lower().endswith(".json"):
            fname += ".json"

        try:
            with open(fname, "w", encoding="utf-8") as fh:
                fh.write(self._preset_json())

            self.status_label.set_label(f"Saved preset: {os.path.basename(fname)}")

        except Exception as e:
            self.status_label.set_label(f"Preset save failed: {e}")

    def _on_preset_load(self, b):
        try:
            d = self._preset_dir()
        except Exception:
            d = None

        chooser = Gtk.FileChooserDialog(
            title="Load Puppet Warp Preset",
            parent=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        chooser.add_buttons(
            "Cancel",
            Gtk.ResponseType.CANCEL,
            "Load",
            Gtk.ResponseType.ACCEPT,
        )

        if d:
            try:
                chooser.set_current_folder(d)
            except Exception:
                pass

        flt = Gtk.FileFilter()
        flt.set_name("JSON presets")
        flt.add_pattern("*.json")
        chooser.add_filter(flt)

        resp = chooser.run()
        fname = chooser.get_filename() if resp == Gtk.ResponseType.ACCEPT else None
        chooser.destroy()

        if not fname:
            return

        try:
            with open(fname, "r", encoding="utf-8") as fh:
                pkg = json.load(fh)

            if self._apply_preset_dict(pkg):
                self.status_label.set_label(f"Loaded preset: {os.path.basename(fname)}")
            else:
                self.status_label.set_label("Preset file is not valid.")

        except Exception as e:
            self.status_label.set_label(f"Preset load failed: {e}")

    def _apply_preset_dict(self, pkg):
        if not isinstance(pkg, dict):
            return False

        self._exit_compare_modes(keep_shown=False)
        self._push_undo()

        keys = getattr(self, "_bg_keys", ("off", "below", "composite"))
        mesh_keys = getattr(self, "_mesh_keys", ("off", "cells", "triangles", "both"))

        try:
            nc = max(2, min(64, int(pkg.get("cols", self.cols))))
        except Exception:
            nc = self.cols

        try:
            nr = max(2, min(64, int(pkg.get("rows", self.rows))))
        except Exception:
            nr = self.rows

        self.cols = nc
        self.rows = nr

        self._set_blocked(
            getattr(self, "cols_spin", None),
            getattr(self, "_cols_id", None),
            lambda v: self.cols_spin.set_value(v),
            float(nc),
        )
        self._set_blocked(
            getattr(self, "rows_spin", None),
            getattr(self, "_rows_id", None),
            lambda v: self.rows_spin.set_value(v),
            float(nr),
        )

        self.use_stiffness = bool(pkg.get("use_stiffness", self.use_stiffness))
        self._set_blocked(
            getattr(self, "stiff_check", None),
            getattr(self, "_stiff_id", None),
            lambda v: self.stiff_check.set_active(v),
            self.use_stiffness,
        )

        dm = str(pkg.get("deform_mode", self.deform_mode)).strip().lower()
        if dm not in self._deform_keys:
            dm = "normal"
        self.deform_mode = dm
        self._set_blocked(
            getattr(self, "deform_combo", None),
            getattr(self, "_deform_id", None),
            lambda v: self.deform_combo.set_active(v),
            self._deform_keys.index(dm),
        )

        self.pin_edge = bool(pkg.get("pin_edge", self.pin_edge))
        self._set_blocked(
            getattr(self, "pin_edge_check", None),
            getattr(self, "_pin_edge_id", None),
            lambda v: self.pin_edge_check.set_active(v),
            self.pin_edge,
        )

        self.rotate_on = bool(pkg.get("rotate_on", self.rotate_on))
        self._set_blocked(
            getattr(self, "rotate_check", None),
            getattr(self, "_rotate_id", None),
            lambda v: self.rotate_check.set_active(v),
            self.rotate_on,
        )

        ex = bool(pkg.get("extend", self.extend_on))
        if not getattr(self, "_extend_supported", True):
            ex = False
        self.extend_on = ex
        self._set_blocked(
            getattr(self, "extend_check", None),
            getattr(self, "_extend_id", None),
            lambda v: self.extend_check.set_active(v),
            self.extend_on,
        )

        bm = str(pkg.get("bg_mode", self.bg_mode)).strip().lower()
        was_full = (bm == "full")
        if was_full:
            bm = "composite"
        if bm not in keys:
            bm = "below"
        self.bg_mode = bm

        fm = str(pkg.get("fg_mode", "")).strip().lower()
        if fm not in getattr(self, "_fg_keys", ("off", "above", "composite")):
            fm = "composite" if (was_full or pkg.get("fg_on", False)) else "off"
        self.fg_mode = fm

        self.guides_on = bool(pkg.get("guides_on", self.guides_on))
        self.align_grid_on = bool(pkg.get("align_grid_on", self.align_grid_on))
        try:
            self.align_grid_step = max(
                4, min(512, int(pkg.get("align_grid_step", self.align_grid_step)))
            )
        except Exception:
            pass
        self.snap_on = bool(pkg.get("snap_on", self.snap_on))
        if isinstance(pkg.get("guides_local"), list):
            gl = []
            for item in pkg.get("guides_local"):
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    ori = str(item[0]).upper()
                    if ori in ("H", "V"):
                        try:
                            pos = float(item[1])
                            if math.isfinite(pos):
                                gl.append([ori, pos])
                        except Exception:
                            pass
            self._local_guides = gl

        ms = str(pkg.get("mesh_style", self.mesh_style)).strip().lower()
        if ms in mesh_keys:
            self.mesh_style = ms
            self._set_blocked(
                getattr(self, "mesh_combo", None),
                getattr(self, "_mesh_id", None),
                lambda v: self.mesh_combo.set_active(v),
                mesh_keys.index(ms),
            )

        mc = pkg.get("mesh_color")
        if isinstance(mc, (list, tuple)) and len(mc) >= 3:
            try:
                r, g, b = (
                    max(0.0, min(1.0, float(mc[0]))),
                    max(0.0, min(1.0, float(mc[1]))),
                    max(0.0, min(1.0, float(mc[2]))),
                )
                self.mesh_color = (r, g, b)

                rgba = Gdk.RGBA()
                rgba.red = r
                rgba.green = g
                rgba.blue = b
                rgba.alpha = 1.0

                self._set_blocked(
                    getattr(self, "mesh_color_btn", None),
                    getattr(self, "_mesh_color_id", None),
                    lambda v: self.mesh_color_btn.set_rgba(v),
                    rgba,
                )
            except Exception:
                pass

        pf = pkg.get("pins_flat") or []

        try:
            ow = float(pkg.get("orig_width", self.canvas_w) or self.canvas_w)
        except Exception:
            ow = float(self.canvas_w)

        try:
            oh = float(pkg.get("orig_height", self.canvas_h) or self.canvas_h)
        except Exception:
            oh = float(self.canvas_h)

        sx_scale = float(self.canvas_w) / ow if ow > 0.0 else 1.0
        sy_scale = float(self.canvas_h) / oh if oh > 0.0 else 1.0

        new_pins = []

        for i in range(0, len(pf) - 3, 4):
            if len(new_pins) >= MAX_PINS:
                break

            try:
                sx0 = float(pf[i])
                sy0 = float(pf[i + 1])
                ddx = float(pf[i + 2])
                ddy = float(pf[i + 3])
            except Exception:
                continue

            p = Pin(sx0 * sx_scale, sy0 * sy_scale)
            p.dx = p.sx + ddx * sx_scale
            p.dy = p.sy + ddy * sy_scale
            p.qx = p.dx
            p.qy = p.dy
            new_pins.append(p)

        pr = pkg.get("pin_rot") or []
        ps = pkg.get("pin_scale") or []
        pt = pkg.get("pin_taper") or []
        pd = pkg.get("pin_depth") or []

        for i, p in enumerate(new_pins):
            if i < len(pr):
                try:
                    p.theta = float(pr[i])
                except Exception:
                    pass

            if i < len(ps):
                try:
                    p.scale = float(ps[i])
                except Exception:
                    pass

            if i < len(pt):
                try:
                    p.taper = max(0.0, min(1.0, float(pt[i])))
                except Exception:
                    pass
            if i < len(pd):
                try:
                    nd = int(pd[i])
                    p.depth = -999 if nd < -999 else (999 if nd > 999 else nd)
                except Exception:
                    pass

        self.pins = new_pins
        self.active_pin_index = None
        self.hovered_pin_index = None
        self.selected = set()
        self.multi_orig = None
        self.multi_anchor = None

        self.is_dragging_pin = False
        self.is_rotating = False
        self.is_scaling = False
        self.is_moving_pivot = False
        self._drag_pushed = False

        self._sync_extras_ui()
        self._refresh_bg_preview()
        self._refresh_fg_preview()
        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self._sync_pin_panel()

        da = getattr(self, "drawing_area", None)
        if da is not None:
            da.queue_draw()

        return True

    def _on_extend_toggled(self, b):
        self.extend_on = b.get_active()
        self._update_preview_pad()
        self._raster_key = None
        da = getattr(self, "drawing_area", None)
        if da is not None:
            da.queue_draw()

    def _depth_on(self):
        return any(p.depth for p in self.pins)

    def _change_depth_selected(self, delta):
        sel = {i for i in self.selected if 0 <= i < len(self.pins)}
        if not sel and self.active_pin_index is not None:
            if 0 <= self.active_pin_index < len(self.pins):
                sel = {self.active_pin_index}
        if not sel:
            return
        self._begin_edit_burst()
        for i in sel:
            p = self.pins[i]
            nd = p.depth + delta
            if nd > 999:
                nd = 999
            elif nd < -999:
                nd = -999
            p.depth = nd
        self.drawing_area.queue_draw()
        self._sync_pin_panel()

    def _compute_vertex_depths(self):
        cols, rows = self.cols, self.rows
        nverts = (cols + 1) * (rows + 1)
        sig = (
            cols, rows,
            tuple((round(p.sx, 1), round(p.sy, 1), p.depth) for p in self.pins),
        )
        cache = getattr(self, "_vdepth_cache", None)
        if cache is not None and cache[0] == sig:
            return cache[1]

        vd = [0] * nverts
        pins = self.pins
        if pins:
            pw = self.puppet_w / max(1, cols)
            ph = self.puppet_h / max(1, rows)
            px0 = self.puppet_x
            py0 = self.puppet_y
            for r in range(rows + 1):
                vy = py0 + r * ph
                base = r * (cols + 1)
                for c in range(cols + 1):
                    vx = px0 + c * pw
                    best_d = None
                    best_dep = 0
                    for i, p in enumerate(pins):
                        ddx = vx - p.sx
                        ddy = vy - p.sy
                        d2 = ddx * ddx + ddy * ddy
                        if best_d is None or d2 < best_d:
                            best_d = d2
                            best_dep = p.depth
                    vd[base + c] = best_dep
        self._vdepth_cache = (sig, vd)
        return vd

    def _on_pin_depth_changed(self, spin):
        if getattr(self, "_updating_panel", False):
            return
        i = self.active_pin_index
        if i is None or i < 0 or i >= len(self.pins):
            return
        self._begin_edit_burst()
        try:
            nd = int(spin.get_value())
        except Exception:
            nd = 0
        if nd > 999:
            nd = 999
        elif nd < -999:
            nd = -999
        self.pins[i].depth = nd
        self.drawing_area.queue_draw()

    def _bounds_now(self):
        """Fast bounds directly from numpy C-buffer view; zero Python list conversion."""
        if (
            HAS_NUMPY
            and self._verts_raw_np is not None
            and self._verts_raw_seq == self._solve_seq
        ):
            cache = getattr(self, "_bounds_np_cache", None)
            if cache is not None and cache[0] == self._solve_seq:
                return cache[1]

            arr = self._verts_raw_np
            res = None
            if arr.size:
                x0 = float(arr[:, 0].min())
                y0 = float(arr[:, 1].min())
                x1 = float(arr[:, 0].max())
                y1 = float(arr[:, 1].max())
                if (
                    math.isfinite(x0) and math.isfinite(y0)
                    and math.isfinite(x1) and math.isfinite(y1)
                ):
                    res = (x0, y0, x1, y1)
                else:
                    fin = arr[np.isfinite(arr).all(axis=1)]
                    if fin.size:
                        res = (
                            float(fin[:, 0].min()),
                            float(fin[:, 1].min()),
                            float(fin[:, 0].max()),
                            float(fin[:, 1].max()),
                        )

            self._bounds_np_cache = (self._solve_seq, res)
            return res

        return self._bounds_of(self.deformed_verts)

    def _bounds_of(self, verts):
        if not verts:
            return None

        cache = getattr(self, "_bounds_cache", None)
        if cache is not None and cache[0] is verts:
            return cache[1]

        res = None
        try:
            if HAS_NUMPY:
                arr = np.asarray(verts, dtype=np.float32).reshape(-1, 2)
                if arr.size:
                    x0 = float(arr[:, 0].min())
                    y0 = float(arr[:, 1].min())
                    x1 = float(arr[:, 0].max())
                    y1 = float(arr[:, 1].max())
                    if (
                        math.isfinite(x0) and math.isfinite(y0)
                        and math.isfinite(x1) and math.isfinite(y1)
                    ):
                        res = (x0, y0, x1, y1)
                    else:
                        arr = arr[np.isfinite(arr).all(axis=1)]
                        if arr.size:
                            res = (float(arr[:, 0].min()), float(arr[:, 1].min()),
                                   float(arr[:, 0].max()), float(arr[:, 1].max()))
            else:
                pts = [(float(x), float(y)) for x, y in verts]
                pts = [(x, y) for x, y in pts if math.isfinite(x) and math.isfinite(y)]
                if pts:
                    xs = [q[0] for q in pts]
                    ys = [q[1] for q in pts]
                    res = (min(xs), min(ys), max(xs), max(ys))
        except Exception:
            res = None

        self._bounds_cache = (verts, res)
        return res

    def _pad_from_bounds(self, b):
        if not getattr(self, "extend_on", False) or b is None:
            return (0, 0, 0, 0)

        minx, miny, maxx, maxy = b

        margin = 1.0
        cap = max(0, int(getattr(self, "max_extend", 8192)))

        def side(v):
            if v <= 0.0:
                return 0
            n = int(math.ceil(v + margin))
            if n < 0:
                n = 0
            if n > cap:
                n = cap
            return n

        pl = side(-minx)
        pt = side(-miny)
        pr = side(maxx - float(self.canvas_w))
        pb = side(maxy - float(self.canvas_h))

        return (pl, pt, pr, pb)

    def _update_preview_pad(self):
        if not getattr(self, "_extend_supported", True):
            self.preview_pad_left = getattr(self, "_open_pad_left", 0)
            self.preview_pad_top = getattr(self, "_open_pad_top", 0)
            self.preview_pad_right = getattr(self, "_open_pad_right", 0)
            self.preview_pad_bottom = getattr(self, "_open_pad_bottom", 0)
            return

        if not getattr(self, "extend_on", False):
            self.preview_pad_left = 0
            self.preview_pad_top = 0
            self.preview_pad_right = 0
            self.preview_pad_bottom = 0
            return

        pl, pt, pr, pb = self._pad_from_bounds(self._bounds_now())
        self.preview_pad_left = pl
        self.preview_pad_top = pt
        self.preview_pad_right = pr
        self.preview_pad_bottom = pb

    def finalize_extend_pad(self):
        if not getattr(self, "_extend_supported", True):
            self.pad_left = getattr(self, "_open_pad_left", 0)
            self.pad_top = getattr(self, "_open_pad_top", 0)
            self.pad_right = getattr(self, "_open_pad_right", 0)
            self.pad_bottom = getattr(self, "_open_pad_bottom", 0)
            self._update_preview_pad()
            return

        pl, pt, pr, pb = self._pad_from_bounds(self._bounds_now())
        self.pad_left = pl
        self.pad_top = pt
        self.pad_right = pr
        self.pad_bottom = pb
        self._update_preview_pad()

    def get_resize_plan(self):
        old = (
            getattr(self, "_open_pad_left", 0),
            getattr(self, "_open_pad_top", 0),
            getattr(self, "_open_pad_right", 0),
            getattr(self, "_open_pad_bottom", 0),
        )
        new = (
            int(self.pad_left),
            int(self.pad_top),
            int(self.pad_right),
            int(self.pad_bottom),
        )

        if old == new:
            return {"needs_resize": False}

        try:
            ox, oy = _unpack_offsets(self.drawable.get_offsets())
        except Exception:
            ox = oy = 0

        try:
            cur_w = self.drawable.get_width()
            cur_h = self.drawable.get_height()
        except Exception:
            cur_w = self.canvas_w + old[0] + old[2]
            cur_h = self.canvas_h + old[1] + old[3]

        content_x = ox + old[0]
        content_y = oy + old[1]

        nw = self.canvas_w + new[0] + new[2]
        nh = self.canvas_h + new[1] + new[3]
        nox = content_x - new[0]
        noy = content_y - new[1]

        ax = new[0] - old[0]
        ay = new[1] - old[1]

        needs = (nw != cur_w or nh != cur_h or nox != ox or noy != oy)

        return {
            "needs_resize": bool(needs),
            "new_w": int(nw),
            "new_h": int(nh),
            "new_off_x": int(nox),
            "new_off_y": int(noy),
            "anchor_x": int(ax),
            "anchor_y": int(ay),
        }

    def build_snapshot_export_data(self, st):
        self._snapshot_apply_state(st, push_undo=False)
        self.finalize_extend_pad()
        return (
            self.get_params_json(),
            self.get_resize_plan(),
            len(self.pins),
        )

    def _heal_reopen_pad(self, prev=None):
        draw_w = self.drawable.get_width()
        draw_h = self.drawable.get_height()
        try:
            dox, doy = _unpack_offsets(self.drawable.get_offsets())
        except Exception:
            dox = doy = 0

        if prev is None:
            prev = load_existing_params(self.drawable)
        dbg = bool(os.environ.get("PW_DEBUG"))

        if prev is None:
            return

        try:
            ow = int(prev.get("orig_width", 0) or 0)
            oh = int(prev.get("orig_height", 0) or 0)
            pl = max(0, int(prev.get("pad_left", 0) or 0))
            pt = max(0, int(prev.get("pad_top", 0) or 0))
            pr = max(0, int(prev.get("pad_right", 0) or 0))
            pb = max(0, int(prev.get("pad_bottom", 0) or 0))
            ext_flag = bool(prev.get("extend", False))
        except Exception:
            return

        if ow <= 0 or oh <= 0:
            return

        if not (ow <= draw_w and oh <= draw_h and pl + ow <= draw_w and pt + oh <= draw_h):
            return

        pr = min(pr, max(0, draw_w - pl - ow))
        pb = min(pb, max(0, draw_h - pt - oh))

        if (self.canvas_w == ow and self.canvas_h == oh and self.pad_left == pl
                and self.pad_top == pt and self.pad_right == pr and self.pad_bottom == pb):
            return

        self.canvas_w = ow
        self.canvas_h = oh
        self.pad_left = pl
        self.pad_top = pt
        self.pad_right = pr
        self.pad_bottom = pb
        self.puppet_x = 0.0
        self.puppet_y = 0.0
        self.puppet_w = float(ow)
        self.puppet_h = float(oh)
        self.puppet_radius = max(400.0, math.hypot(ow, oh))
        self.extend_on = bool(ext_flag or pl or pt or pr or pb)

        if getattr(self, "_prefetch_rect", None) == (pl, pt, ow, oh):
            # __init__ already fetched exactly this rect (surface + alpha)
            self._prefetch_rect = None
        else:
            rect = Gegl.Rectangle.new(pl, pt, ow, oh)
            raw = bytes(
                self.drawable.get_buffer().get(
                    rect, 1.0, "cairo-ARGB32", Gegl.AbyssPolicy.NONE,
                )
            )
            old_src = getattr(self, "src_surface", None)
            if old_src is not None:
                try:
                    old_src.finish()
                except Exception:
                    pass
            self.src_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, ow, oh)
            self.src_surface.get_data()[:] = raw
            self.src_surface.mark_dirty()

            self._alpha = None
            if HAS_NUMPY:
                try:
                    alpha_byte = 3 if sys.byteorder == "little" else 0
                    self._alpha = (
                        np.frombuffer(raw, dtype=np.uint8)
                        .reshape(oh, ow, 4)[:, :, alpha_byte]
                        .copy()
                    )
                except Exception:
                    self._alpha = None
            del raw

        self._cw_list_cache = {}
        self._cw_payload_cache = {}
        self._cell_active_cache = {}
        self._raster_key = None

        self._bg_ox = dox + pl
        self._bg_oy = doy + pt
        self._open_pad_left = pl
        self._open_pad_top = pt
        self._open_pad_right = pr
        self._open_pad_bottom = pb
        self.preview_pad_left = pl
        self.preview_pad_top = pt
        self.preview_pad_right = pr
        self.preview_pad_bottom = pb

        if dbg:
            print("[pw-reopen] HEALED draw=%dx%d -> canvas=%dx%d pad=(%d,%d,%d,%d) extend=%d"
                  % (draw_w, draw_h, ow, oh, pl, pt, pr, pb, int(self.extend_on)))

    def _raster_zoom_now(self):
        rz = getattr(self, "_raster_zoom", None)
        return self.zoom if rz is None else rz

    def _schedule_raster_zoom(self):
        if getattr(self, "_dead", False):
            return

        tid = getattr(self, "_rz_timer", None)
        if tid:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass

        self._rz_timer = GLib.timeout_add(150, self._raster_zoom_settle)

    def _raster_zoom_settle(self):
        self._rz_timer = None

        if getattr(self, "_dead", False):
            return False

        try:
            if abs(self._raster_zoom_now() - self.zoom) > 1e-4:
                self._raster_zoom = self.zoom
                da = getattr(self, "drawing_area", None)
                if da is not None:
                    da.queue_draw()
        except Exception:
            pass

        return False

    def _preview_scale(self):
        try:
            env_s = float(os.environ.get("PW_PREVIEW_SCALE", ""))
        except Exception:
            env_s = 0.0

        if env_s > 0:
            return min(1.0, env_s)

        return min(1.0, max(0.25, self._raster_zoom_now()))

    def _raster_geometry(self):
        if not bool(getattr(self, "extend_on", False)):
            return (0.0, 0.0, float(self.canvas_w), float(self.canvas_h),
                    self._preview_scale())

        b = self._bounds_now()
        if b is None:
            return (0.0, 0.0, float(self.canvas_w), float(self.canvas_h),
                    self._preview_scale())

        minx, miny, maxx, maxy = b
        m = 2.0
        cx0 = min(0.0, minx - m)
        cy0 = min(0.0, miny - m)
        cx1 = max(float(self.canvas_w), maxx + m)
        cy1 = max(float(self.canvas_h), maxy + m)

        area = max(1.0, (cx1 - cx0) * (cy1 - cy0))
        scale = self._preview_scale()

        MAX_PX = 4_000_000
        if area * scale * scale > MAX_PX:
            scale = max(0.1, (MAX_PX / area) ** 0.5)

        return (cx0, cy0, cx1, cy1, scale)

    def _view_rect(self):
        a = self.drawing_area.get_allocation()
        dw = a.width if a.width > 50 else 800
        dh = a.height if a.height > 50 else 600

        z = self.zoom if self.zoom > 1e-3 else 1.0
        m = 24.0

        vx0 = -self.pan_x / z - m
        vy0 = -self.pan_y / z - m
        vx1 = vx0 + dw / z + 2.0 * m
        vy1 = vy0 + dh / z + 2.0 * m

        if bool(getattr(self, "extend_on", False)):
            b = self._bounds_now()
            if b is not None:
                minx, miny, maxx, maxy = b
                pad = 2.0
                vx0 = min(vx0, minx - pad)
                vy0 = min(vy0, miny - pad)
                vx1 = max(vx1, maxx + pad)
                vy1 = max(vy1, maxy + pad)
        else:
            vx0 = max(0.0, min(vx0, float(self.canvas_w - 1)))
            vy0 = max(0.0, min(vy0, float(self.canvas_h - 1)))
            vx1 = max(vx0 + 1.0, min(vx1, float(self.canvas_w)))
            vy1 = max(vy0 + 1.0, min(vy1, float(self.canvas_h)))

        s = max(0.25, min(1.0, z))

        if (self.is_dragging_pin or self.is_rotating
                or self.is_scaling or self.is_moving_pivot):
            area = max(1.0, (vx1 - vx0) * (vy1 - vy0))
            MAX_DRAG_PX = 2_000_000
            if area * s * s > MAX_DRAG_PX:
                s = max(0.25, (MAX_DRAG_PX / area) ** 0.5)

        return (vx0, vy0, vx1, vy1, s)

    def _taper_base_radius(self):
        cw = self.puppet_w / max(1, self.cols)
        ch = self.puppet_h / max(1, self.rows)
        r = 3.0 * math.sqrt(cw * ch)
        if r < 24.0:
            r = 24.0
        return r

    def _on_mesh_changed(self, combo):
        idx = combo.get_active()
        if 0 <= idx < len(self._mesh_keys):
            self.mesh_style = self._mesh_keys[idx]
        self.drawing_area.queue_draw()

    def _on_mesh_color(self, btn):
        c = btn.get_rgba()
        self.mesh_color = (c.red, c.green, c.blue)
        self.drawing_area.queue_draw()

    def _on_stiffness_toggled(self, b):
        self.use_stiffness = b.get_active()
        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self.drawing_area.queue_draw()

    def _on_pin_edge_toggled(self, b):
        self.pin_edge = b.get_active()
        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self.drawing_area.queue_draw()

    def _on_rotate_toggled(self, b):
        self.rotate_on = b.get_active()
        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self.drawing_area.queue_draw()

    def _solve_preview(self, iters=None, tol=0.05, draft=False):
        self._draft_solve = draft
        lib = _load_arap_lib()
        if lib is None:
            self.deformed_verts = None
            return

        if iters is None:
            iters = self._idle_iters

        can_reuse = hasattr(lib, "arap_grid_reset_pins")
        grid = None
        _tm = time.perf_counter
        _t0 = _tm()
        _t1 = _t2 = _t3 = _t0

        try:
            cw_arr, ncw, cw_sig = self._cw_payload()
            grid_sig = (
                self.cols, self.rows,
                float(self.puppet_x), float(self.puppet_y),
                float(self.puppet_w), float(self.puppet_h),
            )

            if can_reuse:
                grid = self._grid

                if grid is not None and self._grid_sig != grid_sig:
                    try:
                        lib.arap_grid_free(grid)
                    except Exception:
                        pass

                    grid = None
                    self._grid = None
                    self._grid_sig = None
                    self._grid_cw_sig = None

                if grid is None:
                    grid = lib.arap_grid_new(
                        ctypes.c_float(self.puppet_x),
                        ctypes.c_float(self.puppet_y),
                        ctypes.c_float(self.puppet_w),
                        ctypes.c_float(self.puppet_h),
                        ctypes.c_int(self.cols),
                        ctypes.c_int(self.rows),
                    )

                    if not grid:
                        self.deformed_verts = None
                        return

                    self._grid = grid
                    self._grid_sig = grid_sig
                    self._grid_cw_sig = None
            else:
                grid = lib.arap_grid_new(
                    ctypes.c_float(self.puppet_x),
                    ctypes.c_float(self.puppet_y),
                    ctypes.c_float(self.puppet_w),
                    ctypes.c_float(self.puppet_h),
                    ctypes.c_int(self.cols),
                    ctypes.c_int(self.rows),
                )

                if not grid:
                    self.deformed_verts = None
                    return

            if hasattr(lib, "arap_grid_set_cell_weights"):
                if (not can_reuse) or self._grid_cw_sig != cw_sig:
                    lib.arap_grid_set_cell_weights(grid, cw_arr, ncw)

                if can_reuse:
                    self._grid_cw_sig = cw_sig

            if hasattr(lib, "arap_grid_set_pin_edge"):
                lib.arap_grid_set_pin_edge(grid, 1 if self.pin_edge else 0)

            if hasattr(lib, "arap_grid_set_mode"):
                lib.arap_grid_set_mode(grid, self._deform_mode_id())

            if can_reuse:
                lib.arap_grid_reset_pins(grid)

            has_taper = hasattr(lib, "arap_grid_add_pin_taper")
            for p in self.pins:
                th = p.theta if self.rotate_on else 0.0
                sc = p.scale if self.rotate_on else 1.0
                tp = p.taper
                if has_taper:
                    lib.arap_grid_add_pin_taper(
                        grid,
                        float(p.sx),
                        float(p.sy),
                        float(p.dx - p.sx),
                        float(p.dy - p.sy),
                        float(th),
                        float(sc),
                        float(tp),
                    )
                elif self.rotate_on and (p.theta != 0.0 or p.scale != 1.0) \
                        and hasattr(lib, "arap_grid_add_pin_sim"):
                    lib.arap_grid_add_pin_sim(
                        grid,
                        float(p.sx),
                        float(p.sy),
                        float(p.dx - p.sx),
                        float(p.dy - p.sy),
                        float(p.theta),
                        float(p.scale),
                    )
                else:
                    lib.arap_grid_add_pin(
                        grid,
                        float(p.sx),
                        float(p.sy),
                        float(p.dx - p.sx),
                        float(p.dy - p.sy),
                    )

            _t1 = _tm()
            if draft and hasattr(lib, "arap_grid_solve_budget"):
                lib.arap_grid_solve_budget(
                    grid,
                    int(iters),
                    12000,
                    float(tol),
                    1 if self._warm_solve else 0,
                )
            else:
                lib.arap_grid_solve(
                    grid,
                    int(iters),
                    150,
                    float(tol),
                    1 if self._warm_solve else 0,
                )

            _t2 = _tm()
            n = ctypes.c_int(0)
            verts_ptr = lib.arap_grid_verts(grid, ctypes.byref(n))

            if verts_ptr and n.value > 0:
                n_val = n.value

                if self._verts_raw is None or self._verts_raw_n != n_val:
                    self._verts_raw = (ctypes.c_float * (2 * n_val))()
                    self._verts_raw_n = n_val

                    if HAS_NUMPY:
                        self._verts_raw_np = np.frombuffer(
                            self._verts_raw, dtype=np.float32
                        ).reshape(n_val, 2)
                    else:
                        self._verts_raw_np = None

                ctypes.memmove(
                    self._verts_raw,
                    verts_ptr,
                    2 * n_val * ctypes.sizeof(ctypes.c_float),
                )

                self._solve_seq += 1
                self._verts_raw_seq = self._solve_seq
                self._bounds_np_cache = None

                if HAS_NUMPY:
                    self.deformed_verts = None
                else:
                    vv = [
                        (self._verts_raw[2 * i], self._verts_raw[2 * i + 1])
                        for i in range(n_val)
                    ]
                    self.deformed_verts = vv
                    if len(vv) == (self.cols + 1) * (self.rows + 1):
                        self._last_good_verts = vv
            else:
                self.deformed_verts = None
                self._verts_raw = None
                self._verts_raw_n = 0
                self._verts_raw_np = None
                self._verts_raw_seq = -1

            _t3 = _tm()
            self._update_preview_pad()
            if os.environ.get("PW_DEBUG"):
                _t4 = _tm()
                print("[pw-py] setup+pins=%.2f c_solve=%.2f verts=%.2f pad=%.2f ms"
                      % ((_t1 - _t0) * 1e3, (_t2 - _t1) * 1e3,
                         (_t3 - _t2) * 1e3, (_t4 - _t3) * 1e3))

        except Exception:
            traceback.print_exc()
            self.deformed_verts = None
            self._update_preview_pad()

        finally:
            if not can_reuse and grid is not None:
                try:
                    lib.arap_grid_free(grid)
                except Exception:
                    pass

    def _solve_sig(self):
        return (
            self.cols,
            self.rows,
            str(getattr(self, "deform_mode", "normal")),
            bool(self.pin_edge),
            bool(self.rotate_on),
            bool(self.use_stiffness),
            tuple(
                (
                    round(p.dx, 1),
                    round(p.dy, 1),
                    round(p.theta, 3),
                    round(p.scale, 3),
                    round(p.taper, 3),
                )
                for p in self.pins
            ),
        )

    def _cancel_update_timer(self):
        tid = getattr(self, "_update_timer", None)
        if tid:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
            self._update_timer = None

    def _deferred_update(self):
        self._update_timer = None

        if self._dead:
            return False

        sig = self._solve_sig()
        if sig == self._last_solve_sig:
            return False

        dbg = os.environ.get("PW_DEBUG")
        t0 = time.monotonic()

        try:
            self._warm_solve = True
            self._solve_preview(self._drag_iters, self._drag_tol, draft=True)

            dt = (time.monotonic() - t0) * 1000.0
            loop_ms = dt + getattr(self, "_render_ms", 0.0)

            old = self._tick_ms
            self._tick_ms = 0.65 * old + 0.35 * max(1.0, loop_ms)

            if dbg:
                print(
                    "[pw-perf] solve=%.1fms render~%.1fms tick_next=%dms"
                    % (
                        dt,
                        self._render_ms,
                        int(max(16, min(100, self._tick_ms * 1.25))),
                    )
                )

            self.drawing_area.queue_draw()
            now = time.monotonic()
            if now - getattr(self, "_panel_sync_t", 0.0) > 0.2:
                self._panel_sync_t = now
                self._sync_pin_panel()

        except Exception:
            traceback.print_exc()

        finally:
            self._last_solve_sig = self._solve_sig()

        return False

    def _schedule_update(self):
        if self._dead:
            return

        if self._update_timer is None:
            interval = int(max(16, min(100, self._tick_ms * 1.25)))
            self._update_timer = GLib.timeout_add(interval, self._deferred_update)

    def _screen_to_world(self, sx, sy):
        return ((sx - self.pan_x) / self.zoom, (sy - self.pan_y) / self.zoom)

    def _world_to_screen(self, wx, wy):
        return (wx * self.zoom + self.pan_x, wy * self.zoom + self.pan_y)

    def _find_pin_at(self, sx, sy, rad=14.0):
        best = None
        bd = rad * rad

        for i, p in enumerate(self.pins):
            px, py = self._world_to_screen(p.dx, p.dy)
            d = (sx - px) ** 2 + (sy - py) ** 2

            if d <= bd:
                bd = d
                best = i

        return best

    def _delete_pin_at(self, h):
        if h is None or h < 0 or h >= len(self.pins):
            return

        self._push_undo()
        del self.pins[h]

        if self.active_pin_index == h:
            self.active_pin_index = None
        elif self.active_pin_index is not None and self.active_pin_index > h:
            self.active_pin_index -= 1

        ns = set()
        for i in self.selected:
            if i == h:
                continue
            ns.add(i - 1 if i > h else i)
        self.selected = ns

        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self._update_pin_count()
        self._sync_pin_panel()
        self.drawing_area.queue_draw()

    def _on_button_press(self, w, e):
        self.drawing_area.grab_focus()

        if e.button == 2:
            self.is_panning = True
            self.pan_start = (e.x - self.pan_x, e.y - self.pan_y)
            return True

        if e.button == 3:
            gh = self._guide_handle_hit(e.x, e.y)
            if gh is None and (e.state & Gdk.ModifierType.CONTROL_MASK) and (e.state & Gdk.ModifierType.MOD1_MASK):
                gh = self._guide_line_hit(e.x, e.y)
            if gh is not None:
                del self._local_guides[gh]
                self._hovered_guide = None
                self.drawing_area.queue_draw()
                return True

            if getattr(self, "_compare_orig_on", False):
                self._exit_compare_modes(keep_shown=False)
                return True

            h = self._find_pin_at(e.x, e.y)
            if h is not None:
                self._exit_compare_modes(keep_shown=True)
                self._delete_pin_at(h)
            return True

        ctrl = bool(e.state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(e.state & Gdk.ModifierType.MOD1_MASK)
        shift = bool(e.state & Gdk.ModifierType.SHIFT_MASK)
        wx, wy = self._screen_to_world(e.x, e.y)

        if e.button == 1:
            gh = self._guide_handle_hit(e.x, e.y)
            if gh is None and ctrl and alt:
                gh = self._guide_line_hit(e.x, e.y)
            if gh is not None:
                self._dragging_guide = gh
                self.drawing_area.queue_draw()
                return True

            if getattr(self, "_compare_orig_on", False):
                self._exit_compare_modes(keep_shown=False)
                return True
            if getattr(self, "_compare_ab_on", False):
                self._exit_compare_modes(keep_shown=True)

        if e.button == 1 and e.type == Gdk.EventType.DOUBLE_BUTTON_PRESS:
            self.is_rotating = False
            self.is_scaling = False
            self.is_moving_pivot = False
            self.is_dragging_pin = False
            self._drag_pushed = False

            hh = self._find_handle_at(e.x, e.y)
            if hh is not None:
                p = self.pins[hh]
                if p.theta != 0.0 or p.scale != 1.0:
                    self._push_undo()
                    p.theta = 0.0
                    p.scale = 1.0
                self.active_pin_index = hh
                self.selected = {hh}
                self._solve_preview()
                self._last_solve_sig = self._solve_sig()
                self._sync_pin_panel()
                self.drawing_area.queue_draw()
                return True

            h = self._find_pin_at(e.x, e.y)
            if h is not None:
                p = self.pins[h]
                if p.dx != p.sx or p.dy != p.sy or p.theta != 0.0 or p.scale != 1.0 or p.qx != p.sx or p.qy != p.sy:
                    self._push_undo()
                    p.dx, p.dy = p.sx, p.sy
                    p.theta = 0.0
                    p.scale = 1.0
                    p.qx, p.qy = p.sx, p.sy
                self.active_pin_index = h
                self.selected = {h}
                self._solve_preview()
                self._last_solve_sig = self._solve_sig()
                self._sync_pin_panel()
                self.drawing_area.queue_draw()
                return True

            return True

        if e.button == 1:
            if (
                ctrl
                and self.rotate_on
                and self.active_pin_index is not None
                and 0 <= self.active_pin_index < len(self.pins)
            ):
                p = self.pins[self.active_pin_index]
                wx_s, wy_s = self._snap_world(wx, wy)
                if wx_s != p.qx or wy_s != p.qy:
                    self._push_undo()
                    p.qx, p.qy = wx_s, wy_s
                    self._drag_pushed = True
                else:
                    self._drag_pushed = False
                self.is_moving_pivot = True
                self.selected = {self.active_pin_index}
                self.drawing_area.queue_draw()
                return True

            hh = self._find_handle_at(e.x, e.y)
            if hh is not None and not alt:
                p = self.pins[hh]
                self.is_rotating = True
                self._drag_pushed = False
                self.rot_grab = math.atan2(wy - p.qy, wx - p.qx) - p.theta
                self.active_pin_index = hh
                self.selected = {hh}
                self.drawing_area.queue_draw()
                return True

            if self.rotate_on and not alt:
                si = self._ring_hit(e.x, e.y)
                if si is not None:
                    p = self.pins[si]
                    self.is_scaling = True
                    self._drag_pushed = False
                    self.scale_grab_dist = max(1e-3, math.hypot(wx - p.qx, wy - p.qy))
                    self.scale_grab = p.scale
                    self.scale_pin0 = (p.dx, p.dy)
                    self.active_pin_index = si
                    self.selected = {si}
                    self.drawing_area.queue_draw()
                    return True

            h = self._find_pin_at(e.x, e.y)

            if alt and h is not None:
                self._delete_pin_at(h)
                return True

            if shift and h is not None:
                if h in self.selected:
                    self.selected.discard(h)
                else:
                    self.selected.add(h)
                self.active_pin_index = h
                self._sync_pin_panel()
                self.drawing_area.queue_draw()
                return True

            if h is None:
                if len(self.pins) >= MAX_PINS:
                    self._update_pin_count()
                    return True

                self._push_undo()
                wx_s, wy_s = self._snap_world(wx, wy)
                sx = round(wx_s * 2.0) / 2.0
                sy = round(wy_s * 2.0) / 2.0
                self.pins.append(Pin(sx, sy))
                self.active_pin_index = len(self.pins) - 1
                self.selected = {self.active_pin_index}
                self.drag_offset = (0.0, 0.0)
                self.is_dragging_pin = True
                self._drag_pushed = True
                self.multi_orig = None
                self.multi_anchor = None
                self._update_pin_count()
                self._sync_pin_panel()
                self.drawing_area.queue_draw()
                return True

            p = self.pins[h]
            self.active_pin_index = h

            if h not in self.selected:
                self.selected = {h}

            self.drag_offset = (p.dx - wx, p.dy - wy)
            self.is_dragging_pin = True
            self._drag_pushed = False

            if len(self.selected) > 1:
                self.multi_orig = {
                    i: (
                        self.pins[i].dx,
                        self.pins[i].dy,
                        self.pins[i].qx - self.pins[i].dx,
                        self.pins[i].qy - self.pins[i].dy,
                    )
                    for i in self.selected
                }
                self.multi_anchor = (wx, wy)
            else:
                self.multi_orig = None
                self.multi_anchor = None

            self._sync_pin_panel()
            self.drawing_area.queue_draw()
            return True

        return False

    def _on_button_release(self, w, e):
        tid = getattr(self, "_motion_timer", None)
        if tid is not None:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
            self._motion_timer = None

        self._motion_pending = False
        self._last_drag_world = None
        self.multi_orig = None
        self.multi_anchor = None
        self._active_snap_guides = (None, None)

        if getattr(self, "_dragging_guide", None) is not None:
            self._dragging_guide = None
            self.drawing_area.queue_draw()
            return True

        if e.button == 2:
            self.is_panning = False
            return True

        if e.button == 1 and self.is_moving_pivot:
            self.is_moving_pivot = False
            self._drag_pushed = False
            self._sync_pin_panel()
            self.drawing_area.queue_draw()
            return True

        if e.button == 1 and self.is_scaling:
            self._cancel_update_timer()
            self.is_scaling = False
            self._drag_pushed = False
            self._solve_preview()
            self._last_solve_sig = self._solve_sig()
            self._sync_pin_panel()
            self.drawing_area.queue_draw()
            return True

        if e.button == 1 and self.is_rotating:
            self._cancel_update_timer()
            self.is_rotating = False
            self._drag_pushed = False
            self._solve_preview()
            self._last_solve_sig = self._solve_sig()
            self._sync_pin_panel()
            self.drawing_area.queue_draw()
            return True

        if e.button == 1 and self.is_dragging_pin:
            self._cancel_update_timer()
            self.is_dragging_pin = False
            self._drag_pushed = False
            self._solve_preview()
            self._last_solve_sig = self._solve_sig()
            self._sync_pin_panel()
            self.drawing_area.queue_draw()
            return True

        return False

    def _on_motion(self, w, e):
        if self.is_panning:
            self.pan_x = e.x - self.pan_start[0]
            self.pan_y = e.y - self.pan_start[1]
            self.drawing_area.queue_draw()
            return True

        wx, wy = self._screen_to_world(e.x, e.y)

        if getattr(self, "_dragging_guide", None) is not None:
            idx = self._dragging_guide
            if 0 <= idx < len(self._local_guides):
                ori = self._local_guides[idx][0]
                self._local_guides[idx][1] = round(wy if ori == "H" else wx, 1)
                self.drawing_area.queue_draw()
                return True

        if self.is_moving_pivot and self.active_pin_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True
            p = self.pins[self.active_pin_index]
            wx_s, wy_s = self._snap_world(wx, wy)
            p.qx, p.qy = wx_s, wy_s
            self.drawing_area.queue_draw()
            return True

        if self.is_scaling and self.active_pin_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True
            p = self.pins[self.active_pin_index]
            r = math.hypot(wx - p.qx, wy - p.qy) / self.scale_grab_dist
            ns = max(0.25, min(4.0, self.scale_grab * r))

            if e.state & Gdk.ModifierType.SHIFT_MASK:
                ns = math.floor(ns / 0.05 + 0.5) * 0.05
                ns = max(0.25, min(4.0, ns))

            k = ns / self.scale_grab if self.scale_grab else 1.0
            p.dx = p.qx + (self.scale_pin0[0] - p.qx) * k
            p.dy = p.qy + (self.scale_pin0[1] - p.qy) * k
            p.scale = ns

            self.drawing_area.queue_draw()
            self._queue_drag_solve()
            return True

        if self.is_rotating and self.active_pin_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True
            p = self.pins[self.active_pin_index]
            ang = math.atan2(wy - p.qy, wx - p.qx) - self.rot_grab

            while ang > math.pi:
                ang -= 2 * math.pi
            while ang < -math.pi:
                ang += 2 * math.pi

            if e.state & Gdk.ModifierType.SHIFT_MASK:
                step = math.pi / 12.0
                ang = math.floor(ang / step + 0.5) * step

                while ang > math.pi:
                    ang -= 2 * math.pi
                while ang < -math.pi:
                    ang += 2 * math.pi

            delta = ang - p.theta
            c, s = math.cos(delta), math.sin(delta)
            rx, ry = p.dx - p.qx, p.dy - p.qy
            p.dx = p.qx + c * rx - s * ry
            p.dy = p.qy + s * rx + c * ry
            p.theta = ang

            self.drawing_area.queue_draw()
            self._queue_drag_solve()
            return True

        if self.is_dragging_pin and self.active_pin_index is not None:
            if not self._drag_pushed:
                self._push_undo()
                self._drag_pushed = True

            if self.multi_orig is not None and len(self.selected) > 1:
                ax, ay = self.multi_anchor
                ddx = wx - ax
                ddy = wy - ay

                for i, (ox, oy, oqx, oqy) in self.multi_orig.items():
                    if 0 <= i < len(self.pins):
                        p = self.pins[i]
                        p.dx = ox + ddx
                        p.dy = oy + ddy
                        p.qx = p.dx + oqx
                        p.qy = p.dy + oqy

                self.drawing_area.queue_draw()
                self._queue_drag_solve()
                return True

            p = self.pins[self.active_pin_index]
            ndx = wx + self.drag_offset[0]
            ndy = wy + self.drag_offset[1]

            lock_x = False
            lock_y = False
            if e.state & Gdk.ModifierType.SHIFT_MASK:
                ddx0 = ndx - p.sx
                ddy0 = ndy - p.sy
                if abs(ddx0) >= abs(ddy0):
                    ndy = p.sy
                    lock_y = True
                else:
                    ndx = p.sx
                    lock_x = True

            ndx, ndy = self._snap_world(
                ndx,
                ndy,
                exclude={self.active_pin_index},
                lock_x=lock_x,
                lock_y=lock_y,
            )

            maxd = 3.0 * self.puppet_radius
            ddx = ndx - p.sx
            ddy = ndy - p.sy
            rr = math.hypot(ddx, ddy)

            if rr > maxd:
                ndx = p.sx + ddx / rr * maxd
                ndy = p.sy + ddy / rr * maxd

            min_step = self._drag_min_step / max(1.0, self.zoom)
            if self._last_drag_world is not None:
                lx, ly = self._last_drag_world
                if abs(ndx - lx) < min_step and abs(ndy - ly) < min_step:
                    return True

            self._last_drag_world = (ndx, ndy)
            ddx = ndx - p.dx
            ddy = ndy - p.dy
            p.dx = ndx
            p.dy = ndy
            p.qx += ddx
            p.qy += ddy

            self.drawing_area.queue_draw()
            self._queue_drag_solve()
            return True

        if (
            not self.is_panning
            and not self.is_dragging_pin
            and not self.is_rotating
            and not self.is_scaling
            and not self.is_moving_pivot
        ):
            redraw = False
            h = self._find_pin_at(e.x, e.y)
            if h != self.hovered_pin_index:
                self.hovered_pin_index = h
                redraw = True

            hg = self._guide_handle_hit(e.x, e.y)
            if hg != getattr(self, "_hovered_guide", None):
                self._hovered_guide = hg
                redraw = True

            if redraw:
                self.drawing_area.queue_draw()

        return False

    def _scroll_delta(self, e):
        if e.direction == Gdk.ScrollDirection.UP:
            return 1.0
        if e.direction == Gdk.ScrollDirection.DOWN:
            return -1.0
        if e.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = e.get_scroll_deltas()
            if ok and dy != 0.0:
                return -float(dy)
        return 0.0

    def _on_scroll(self, w, e):
        st = e.state
        ctrl = bool(st & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(st & Gdk.ModifierType.MOD1_MASK)
        shift = bool(st & Gdk.ModifierType.SHIFT_MASK)

        delta = self._scroll_delta(e)

        # smooth (touchpad / some compositors) horizontal component
        hdelta = 0.0
        if e.direction == Gdk.ScrollDirection.SMOOTH:
            ok, sdx, _sdy = e.get_scroll_deltas()
            if ok:
                hdelta = -float(sdx)
        elif e.direction == Gdk.ScrollDirection.LEFT:
            hdelta = 1.0
        elif e.direction == Gdk.ScrollDirection.RIGHT:
            hdelta = -1.0

        PAN_STEP = 60.0

        # Shift + wheel: horizontal pan (like the GIMP main window)
        if shift and not ctrl and not alt:
            d = delta if delta != 0.0 else hdelta
            if d == 0.0:
                return True
            self.pan_x += PAN_STEP * d
            self.drawing_area.queue_draw()
            return True

        # plain wheel: vertical pan (+ horizontal on touchpads)
        if not ctrl and not alt:
            if delta == 0.0 and hdelta == 0.0:
                return True
            self.pan_y += PAN_STEP * delta
            self.pan_x += PAN_STEP * hdelta
            self.drawing_area.queue_draw()
            return True

        if delta == 0.0:
            return True

        # Ctrl + Alt + wheel: pin taper (was Shift + wheel)
        if ctrl and alt and not shift:
            h = self._find_pin_at(e.x, e.y)
            if h is None:
                h = self.active_pin_index
            if h is not None and 0 <= h < len(self.pins):
                self._begin_edit_burst()
                p = self.pins[h]
                p.taper = max(0.0, min(1.0, p.taper + 0.05 * delta))
                self.active_pin_index = h
                self.selected = {h}
                self._panel_sync_t = time.monotonic()
                self._sync_pin_panel()
                self._schedule_update()
                self.drawing_area.queue_draw()
                return True

        # Ctrl + wheel: scale the pin under the cursor (rotate mode), else zoom
        if self.rotate_on and ctrl and not alt:
            h = self._find_pin_at(e.x, e.y)

            if h is not None and 0 <= h < len(self.pins):
                step = (0.10 if shift else 0.02) * delta
                self._begin_edit_burst()
                p = self.pins[h]
                ns = max(0.25, min(4.0, p.scale + step))
                k = ns / p.scale if p.scale else 1.0
                p.dx = p.qx + (p.dx - p.qx) * k
                p.dy = p.qy + (p.dy - p.qy) * k
                p.scale = ns
                self.active_pin_index = h
                self._panel_sync_t = time.monotonic()
                self._sync_pin_panel()
                self._schedule_update()
                self.drawing_area.queue_draw()
                return True

        if self.rotate_on and alt:
            h = self._find_pin_at(e.x, e.y)
            if h is None:
                h = self.active_pin_index

            if h is not None and 0 <= h < len(self.pins):
                deg = (15.0 if shift else 2.0) * delta
                step = math.radians(deg)
                self._begin_edit_burst()
                p = self.pins[h]
                c, s = math.cos(step), math.sin(step)
                rx, ry = p.dx - p.qx, p.dy - p.qy
                p.dx = p.qx + c * rx - s * ry
                p.dy = p.qy + s * rx + c * ry
                a = p.theta + step
                while a > math.pi:
                    a -= 2 * math.pi
                while a < -math.pi:
                    a += 2 * math.pi
                p.theta = a
                self.active_pin_index = h

                self._panel_sync_t = time.monotonic()
                self._sync_pin_panel()
                self._schedule_update()
                self.drawing_area.queue_draw()
                return True

        if not ctrl:
            return True

        s = 1.15 ** delta
        nz = max(0.05, min(10.0, self.zoom * s))

        self.pan_x = e.x - (e.x - self.pan_x) * (nz / self.zoom)
        self.pan_y = e.y - (e.y - self.pan_y) * (nz / self.zoom)
        self.zoom = nz

        try:
            self._schedule_raster_zoom()
        except Exception:
            pass

        self.drawing_area.queue_draw()
        return True

    def _on_leave(self, w, e):
        self.hovered_pin_index = None
        self._hovered_guide = None
        self.drawing_area.queue_draw()
        return False

    def _on_grid_changed(self, spin):
        nc = int(self.cols_spin.get_value())
        nr = int(self.rows_spin.get_value())

        if nc == self.cols and nr == self.rows:
            return

        self.cols = nc
        self.rows = nr

        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self.drawing_area.queue_draw()

    def _clear_pins(self):
        self._exit_compare_modes(keep_shown=False)
        self._push_undo()
        self.pins = []
        self.active_pin_index = None
        self.selected = set()

        self._warm_solve = False
        self._solve_preview()
        self._last_solve_sig = self._solve_sig()
        self._update_pin_count()
        self._sync_pin_panel()
        self.drawing_area.queue_draw()

    def _toggle_maximize(self):
        if self._was_maximized:
            self.unmaximize()
        else:
            self.maximize()

    def _on_window_state(self, w, e):
        if not (e.changed_mask & Gdk.WindowState.MAXIMIZED):
            return False

        mx = bool(e.new_window_state & Gdk.WindowState.MAXIMIZED)
        if mx == self._was_maximized:
            return False
        self._was_maximized = mx

        try:
            self.max_btn.set_label("Restore" if mx else "Maximize")
        except Exception:
            pass

        # wait for the drawing area to get its new size, then fit
        def _fit():
            self._fit_timer = None
            if not getattr(self, "_dead", False):
                self.fit_to_view()
            return False

        old = getattr(self, "_fit_timer", None)
        if old:
            try:
                GLib.source_remove(old)
            except Exception:
                pass
        self._fit_timer = GLib.timeout_add(120, _fit)
        return False

    def fit_to_view(self):
        a = self.drawing_area.get_allocation()
        dw = a.width if a.width > 50 else 800
        dh = a.height if a.height > 50 else 600

        x0, y0 = 0.0, 0.0
        x1, y1 = float(self.canvas_w), float(self.canvas_h)

        b = getattr(self, "_bg_bounds", None)
        if b is not None:
            bx, by, bw, bh = b
            x0 = min(x0, float(bx))
            y0 = min(y0, float(by))
            x1 = max(x1, float(bx) + float(bw))
            y1 = max(y1, float(by) + float(bh))

        fb = getattr(self, "_fg_bounds", None)
        if fb is not None:
            fx, fy, fw, fh = fb
            x0 = min(x0, float(fx))
            y0 = min(y0, float(fy))
            x1 = max(x1, float(fx) + float(fw))
            y1 = max(y1, float(fy) + float(fh))

        if getattr(self, "extend_on", False):
            x0 = min(x0, -float(getattr(self, "preview_pad_left", 0)))
            y0 = min(y0, -float(getattr(self, "preview_pad_top", 0)))
            x1 = max(x1, float(self.canvas_w) + float(getattr(self, "preview_pad_right", 0)))
            y1 = max(y1, float(self.canvas_h) + float(getattr(self, "preview_pad_bottom", 0)))

        bw = max(1.0, x1 - x0)
        bh = max(1.0, y1 - y0)

        self.zoom = min(
            (dw - 20) / bw,
            (dh - 20) / bh,
            2.0,
        )

        self.pan_x = (dw - bw * self.zoom) / 2.0 - x0 * self.zoom
        self.pan_y = (dh - bh * self.zoom) / 2.0 - y0 * self.zoom
        self._raster_zoom = self.zoom

        self.drawing_area.queue_draw()

    def _queue_drag_solve(self):
        if getattr(self, "_dead", False):
            return

        if getattr(self, "_motion_timer", None) is not None:
            return

        self._motion_pending = False
        self._schedule_update()

    def _flush_drag_solve(self):
        self._motion_timer = None
        self._motion_pending = False

        if getattr(self, "_dead", False):
            return False

        self._schedule_update()
        return False

    def _ensure_verts_raw(self, verts, nverts):
        seq = getattr(self, "_solve_seq", 0)

        if (
            getattr(self, "_verts_raw", None) is not None
            and getattr(self, "_verts_raw_n", 0) == nverts
            and getattr(self, "_verts_raw_seq", -1) == seq
        ):
            return self._verts_raw

        if verts is None or nverts <= 0 or len(verts) != nverts:
            return None

        arr = (ctypes.c_float * (2 * nverts))()

        if HAS_NUMPY:
            nparr = np.asarray(verts, dtype=np.float32).reshape(nverts, 2)
            ctypes.memmove(
                arr,
                ctypes.c_void_p(nparr.ctypes.data),
                2 * nverts * ctypes.sizeof(ctypes.c_float),
            )
            self._verts_raw_np = np.frombuffer(arr, dtype=np.float32).reshape(nverts, 2)
        else:
            for i, pt in enumerate(verts):
                x, y = pt
                arr[2 * i] = float(x)
                arr[2 * i + 1] = float(y)
            self._verts_raw_np = None

        self._verts_raw = arr
        self._verts_raw_n = nverts
        self._verts_raw_seq = seq

        return arr

    def _weight_bucket(self, wgt):
        try:
            w = float(getattr(wgt, "value", wgt))
        except Exception:
            w = 0.0

        if w < 0.0:
            w = 0.0
        elif w > 1.0:
            w = 1.0

        return 0 if w <= 0.02 else 1 + min(3, int(w * 4))

    def _on_draw(self, w, cr):
        if not getattr(self, "_first_draw_logged", False):
            self._first_draw_logged = True
            _pwlog("dialog: first draw")
            _watch_ack()
        alloc = self.drawing_area.get_allocation()
        dw = max(1, alloc.width)
        dh = max(1, alloc.height)

        used_c_vp = self._vp_render(cr, dw, dh)

        cr.save()
        cr.translate(self.pan_x, self.pan_y)
        cr.scale(self.zoom, self.zoom)

        if not used_c_vp:
            cr.set_source_rgb(0.13, 0.13, 0.14)
            cr.paint()

            cr.save()
            cr.rectangle(0, 0, self.canvas_w, self.canvas_h)
            cr.clip()
            cr.set_source(self._ensure_checker())
            cr.paint()
            cr.restore()

            if self._bg_surface is not None:
                cr.save()
                cr.translate(
                    getattr(self, "_bg_off_x", 0.0),
                    getattr(self, "_bg_off_y", 0.0),
                )
                cr.set_source_surface(self._bg_surface, 0, 0)

                a = getattr(self, "_bg_alpha", 1.0)
                if a >= 0.999:
                    cr.paint()
                else:
                    cr.paint_with_alpha(a)

                cr.restore()

            self._warp_preview_cairo(cr)

            if getattr(self, "_fg_surface", None) is not None:
                cr.save()
                cr.translate(
                    getattr(self, "_fg_off_x", 0.0),
                    getattr(self, "_fg_off_y", 0.0),
                )
                cr.set_source_surface(self._fg_surface, 0, 0)
                fa = getattr(self, "_fg_alpha", 1.0)
                if fa >= 0.999:
                    cr.paint()
                else:
                    cr.paint_with_alpha(fa)
                cr.restore()

        style = self.mesh_style
        if (
            not getattr(self, "_compare_orig_on", False)
            and not self.is_dragging_pin
            and not self.is_rotating
            and not self.is_scaling
            and style != "off"
        ):
            mesh_sig = (
                self._solve_seq,
                self.cols,
                self.rows,
                style,
                bool(self.use_stiffness),
                self.mesh_color,
            )
            cache = getattr(self, "_mesh_path_cache", None)
            if cache is not None and cache[0] == mesh_sig:
                cached_paths = cache[1]
            else:
                ws = self.cell_weights(self.cols, self.rows) if self.use_stiffness else None
                verts = self._get_deformed_verts()

                if verts is None:
                    verts = [
                        (
                            self.puppet_x + cc * self.puppet_w / self.cols,
                            self.puppet_y + rr * self.puppet_h / self.rows,
                        )
                        for rr in range(self.rows + 1)
                        for cc in range(self.cols + 1)
                    ]

                mr, mg, mb = self.mesh_color
                groups = {}
                for rr in range(self.rows):
                    for cc in range(self.cols):
                        i00 = rr * (self.cols + 1) + cc
                        i10 = i00 + 1
                        i01 = i00 + (self.cols + 1)
                        i11 = i01 + 1
                        if ws is None:
                            rgba = (mr, mg, mb, 0.25)
                        else:
                            b = self._weight_bucket(ws[rr * self.cols + cc])
                            if b == 0:
                                rgba = (1.0, 0.25, 0.20, 0.12)
                            else:
                                rgba = (mr, mg, mb, 0.12 + 0.28 * ((b - 0.5) / 4.0))
                        groups.setdefault(rgba, []).append((i00, i10, i11, i01))

                tmp_surf = cairo.ImageSurface(cairo.FORMAT_A8, 1, 1)
                tmp_cr = cairo.Context(tmp_surf)
                cached_paths = []
                for rgba, quads in groups.items():
                    tmp_cr.new_path()
                    for i00, i10, i11, i01 in quads:
                        if style in ("cells", "both"):
                            tmp_cr.move_to(verts[i00][0], verts[i00][1])
                            tmp_cr.line_to(verts[i10][0], verts[i10][1])
                            tmp_cr.line_to(verts[i11][0], verts[i11][1])
                            tmp_cr.line_to(verts[i01][0], verts[i01][1])
                            tmp_cr.close_path()
                        if style in ("triangles", "both"):
                            tmp_cr.move_to(verts[i10][0], verts[i10][1])
                            tmp_cr.line_to(verts[i01][0], verts[i01][1])
                    cached_paths.append((rgba, tmp_cr.copy_path()))
                tmp_cr = None
                tmp_surf.finish()
                self._mesh_path_cache = (mesh_sig, cached_paths)

            cr.set_line_width(max(0.75, 1.0 / self.zoom))
            for rgba, path in cached_paths:
                cr.set_source_rgba(*rgba)
                cr.new_path()
                cr.append_path(path)
                cr.stroke()

            mr, mg, mb = self.mesh_color
            cr.set_source_rgba(mr, mg, mb, 0.5)
            cr.set_line_width(max(1.0, 1.5 / self.zoom))
            cr.rectangle(self.puppet_x, self.puppet_y, self.puppet_w, self.puppet_h)
            cr.stroke()

        pr = max(5.0, 8.0 / self.zoom)

        for i, p in enumerate(self.pins):
            if (
                not getattr(self, "_compare_orig_on", False)
                and not self.is_dragging_pin
                and not self.is_rotating
                and (abs(p.dx - p.sx) > 0.5 or abs(p.dy - p.sy) > 0.5)
            ):
                cr.save()
                cr.set_source_rgba(1, 1, 1, 0.45)
                cr.set_line_width(max(1.0, 1.5 / self.zoom))
                cr.set_dash([5 / self.zoom, 5 / self.zoom])
                cr.move_to(p.sx, p.sy)
                cr.line_to(p.dx, p.dy)
                cr.stroke()
                cr.restore()

            px_draw = p.sx if getattr(self, "_compare_orig_on", False) else p.dx
            py_draw = p.sy if getattr(self, "_compare_orig_on", False) else p.dy

            if not getattr(self, "_compare_orig_on", False) and p.taper > 0.01 and (i == self.active_pin_index or i == self.hovered_pin_index):
                rt = self._taper_base_radius() * (1.0 + p.taper * 3.0)
                cr.save()
                cr.set_source_rgba(0.75, 0.45, 1.0, 0.28)
                cr.set_line_width(max(1.0, 1.5 / self.zoom))
                cr.arc(px_draw, py_draw, rt, 0, 6.2832)
                cr.stroke()
                cr.restore()

            cr.set_source_rgba(0, 0, 0, 0.85)
            cr.arc(px_draw, py_draw, pr + 1.5 / self.zoom, 0, 6.2832)
            cr.fill()

            if i == self.active_pin_index:
                cr.set_source_rgb(0.2, 1.0, 0.3)
            elif i in self.selected:
                cr.set_source_rgb(0.2, 0.9, 1.0)
            elif i == self.hovered_pin_index:
                cr.set_source_rgb(0.6, 0.95, 1.0)
            else:
                cr.set_source_rgb(1.0, 0.9, 0.2)

            cr.arc(px_draw, py_draw, pr, 0, 6.2832)
            cr.fill()

            if i in self.selected and i != self.active_pin_index:
                cr.save()
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.85)
                cr.set_line_width(max(1.0, 1.5 / self.zoom))
                cr.arc(px_draw, py_draw, pr + 2.5 / self.zoom, 0, 6.2832)
                cr.stroke()
                cr.restore()

            if i == self.hovered_pin_index and i != self.active_pin_index and (p.taper > 0.005 or p.depth):
                cr.save()
                z = self.zoom
                cr.set_font_size(max(10.0, 12.0 / z))
                cr.set_source_rgba(0.75, 0.45, 1.0, 0.95)
                lbl = ""
                if p.taper > 0.005:
                    lbl += f"t={p.taper:.2f}"
                if p.depth:
                    lbl += (f"  d={p.depth:+d}" if lbl else f"d={p.depth:+d}")
                cr.move_to(px_draw + pr + 4.0 / z, py_draw - pr - 2.0 / z)
                cr.show_text(lbl)
                cr.restore()

        i = self.active_pin_index

        if (
            not getattr(self, "_compare_orig_on", False)
            and self.rotate_on
            and i is not None
            and 0 <= i < len(self.pins)
            and not self.is_dragging_pin
        ):
            p = self.pins[i]
            rr = 28.0 / self.zoom

            if abs(p.qx - p.dx) > 0.5 or abs(p.qy - p.dy) > 0.5:
                cr.save()
                cr.set_source_rgba(0.7, 0.4, 1.0, 0.5)
                cr.set_line_width(max(0.8, 1.0 / self.zoom))
                cr.set_dash([4 / self.zoom, 4 / self.zoom])
                cr.move_to(p.dx, p.dy)
                cr.line_to(p.qx, p.qy)
                cr.stroke()
                cr.restore()

                cr.set_source_rgba(0.0, 0.0, 0.0, 0.7)
                cr.arc(p.qx, p.qy, max(3.0, 4.5 / self.zoom) + 1.0 / self.zoom, 0, 6.2832)
                cr.fill()
                cr.set_source_rgb(0.75, 0.45, 1.0)
                cr.arc(p.qx, p.qy, max(3.0, 4.5 / self.zoom), 0, 6.2832)
                cr.fill()
                arm = 7.0 / self.zoom
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.9)
                cr.set_line_width(max(1.0, 1.2 / self.zoom))
                cr.move_to(p.qx - arm, p.qy)
                cr.line_to(p.qx + arm, p.qy)
                cr.move_to(p.qx, p.qy - arm)
                cr.line_to(p.qx, p.qy + arm)
                cr.stroke()

            cr.set_line_width(max(1.0, 1.5 / self.zoom))
            cr.set_source_rgba(1.0, 0.6, 0.1, 0.9)
            cr.arc(p.qx, p.qy, rr, 0, 6.2832)
            cr.stroke()

            hx, hy = self._rot_handle_world(p)
            hr = max(4.0, 6.0 / self.zoom)

            cr.set_source_rgba(0.0, 0.0, 0.0, 0.85)
            cr.arc(hx, hy, hr + 1.2 / self.zoom, 0, 6.2832)
            cr.fill()

            cr.set_source_rgba(1.0, 0.6, 0.1, 1.0)
            cr.arc(hx, hy, hr, 0, 6.2832)
            cr.fill()

            z = self.zoom
            cr.set_font_size(max(12.0, 15.0 / z))

            txt = f"θ={math.degrees(p.theta):.0f}°"
            if abs(p.scale - 1.0) > 0.005:
                txt += f"  s={p.scale:.2f}"
            if p.taper > 0.005:
                txt += f"  t={p.taper:.2f}"
            if p.depth:
                txt += f"  d={p.depth:+d}"

            tx = p.dx + rr + 6.0 / z
            ty = p.dy - rr - 4.0 / z

            ext = cr.text_extents(txt)
            padx = 4.0 / z
            pady = 2.0 / z
            crn = 3.0 / z

            bx = tx + ext.x_bearing - padx
            by = ty + ext.y_bearing - pady
            bw = ext.width + 2.0 * padx
            bh = ext.height + 2.0 * pady

            cr.save()
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.60)
            cr.new_sub_path()
            cr.arc(bx + bw - crn, by + crn, crn, -math.pi / 2, 0)
            cr.arc(bx + bw - crn, by + bh - crn, crn, 0, math.pi / 2)
            cr.arc(bx + crn, by + bh - crn, crn, math.pi / 2, math.pi)
            cr.arc(bx + crn, by + crn, crn, math.pi, 3 * math.pi / 2)
            cr.close_path()
            cr.fill()
            cr.restore()

            cr.set_source_rgba(1.0, 0.6, 0.1, 1.0)
            cr.move_to(tx, ty)
            cr.show_text(txt)

        cr.restore()

        alloc = self.drawing_area.get_allocation()
        self._draw_extras_overlay(cr, max(1, alloc.width), max(1, alloc.height))

    def _warp_preview_cairo(self, cr):
        for k in self._tri_stat:
            self._tri_stat[k] = 0

        op = float(getattr(self, "preview_opacity", 1.0))
        if op <= 0.001:
            return

        if getattr(self, "_compare_orig_on", False):
            cr.save()
            cr.set_source_surface(self.src_surface, 0, 0)
            if op < 0.999:
                cr.paint_with_alpha(op)
            else:
                cr.paint()
            cr.restore()
            return

        n_expect = (self.cols + 1) * (self.rows + 1)
        has_raw = (
            self._verts_raw is not None
            and self._verts_raw_n == n_expect
            and self._verts_raw_seq == self._solve_seq
        )

        if not has_raw:
            verts_chk = self._get_deformed_verts()
            if verts_chk is None or len(verts_chk) != n_expect:
                cr.set_source_surface(self.src_surface, 0, 0)
                cr.paint_with_alpha(0.55 * op)
                return

        lib = _pw_lib_handle()
        depth_on = self._depth_on()
        has_ex = lib is not None and hasattr(lib, "pw_render_preview_view_ex")
        use_depth_preview = bool(
            depth_on
            and lib is not None
            and (has_ex or hasattr(lib, "pw_render_preview_view_depth"))
        )

        if (
            lib is not None
            and (has_ex or hasattr(lib, "pw_render_preview_view"))
            and os.environ.get("PW_NO_C_PREVIEW") != "1"
            and (not depth_on or use_depth_preview)
        ):
            dragging = bool(
                self.is_dragging_pin
                or self.is_rotating
                or self.is_scaling
                or self.is_moving_pivot
            )

            if dragging:
                vx0, vy0, vx1, vy1, scale_now = self._view_rect()
                vkey = (
                    "v",
                    round(vx0, 1),
                    round(vy0, 1),
                    round(vx1, 1),
                    round(vy1, 1),
                )
            else:
                vx0, vy0, vx1, vy1, scale_now = self._raster_geometry()
                vkey = ("c",)

            dkey = tuple(int(p.depth) for p in self.pins) if depth_on else ()
            key = (
                self._solve_seq,
                self.cols,
                self.rows,
                self.canvas_w,
                self.canvas_h,
                round(scale_now, 4),
                vkey,
                dkey,
            )

            dst = self._dst_surface

            if self._raster_key == key and dst is not None and dst.get_width() > 0:
                cr.save()
                cr.translate(vx0, vy0)
                cr.scale(1.0 / scale_now, 1.0 / scale_now)
                cr.set_source_surface(dst, 0, 0)
                if op < 0.999:
                    cr.paint_with_alpha(op)
                else:
                    cr.paint()
                cr.restore()
                return

            if self._c_render(
                lib,
                cr,
                vx0,
                vy0,
                vx1,
                vy1,
                scale_now,
                dragging,
                depth_on,
                use_depth_preview,
            ):
                self._raster_key = key
                return

        verts = self._get_deformed_verts()
        if verts is None or len(verts) != n_expect:
            cr.set_source_surface(self.src_surface, 0, 0)
            cr.paint_with_alpha(0.55 * op)
            return

        cols, rows = self.cols, self.rows

        pattern = cairo.SurfacePattern(self.src_surface)
        pattern.set_filter(cairo.FILTER_BILINEAR)
        pattern.set_extend(cairo.EXTEND_PAD if getattr(self, "extend_on", False) else cairo.EXTEND_NONE)

        use_group = op < 0.999
        if use_group:
            cr.push_group()

        try:
            if self._depth_on():
                vd = self._compute_vertex_depths()
                tris = []
                for r in range(rows):
                    base = r * (cols + 1)
                    for c in range(cols):
                        i00 = base + c
                        i10 = i00 + 1
                        i01 = i00 + (cols + 1)
                        i11 = i01 + 1
                        a0, a1, a2 = vd[i00], vd[i10], vd[i01]
                        b0, b1, b2 = vd[i10], vd[i11], vd[i01]
                        td0 = a0 if a0 >= a1 and a0 >= a2 else (a1 if a1 >= a2 else a2)
                        td1 = b0 if b0 >= b1 and b0 >= b2 else (b1 if b1 >= b2 else b2)
                        tris.append((td0, r, c, 0))
                        tris.append((td1, r, c, 1))
                tris.sort()
                for td, r, c, which in tris:
                    i00 = r * (cols + 1) + c
                    i10 = i00 + 1
                    i01 = i00 + (cols + 1)
                    i11 = i01 + 1
                    s00 = (self.puppet_x + c * self.puppet_w / cols,
                           self.puppet_y + r * self.puppet_h / rows)
                    s10 = (self.puppet_x + (c + 1) * self.puppet_w / cols,
                           self.puppet_y + r * self.puppet_h / rows)
                    s01 = (self.puppet_x + c * self.puppet_w / cols,
                           self.puppet_y + (r + 1) * self.puppet_h / rows)
                    s11 = (self.puppet_x + (c + 1) * self.puppet_w / cols,
                           self.puppet_y + (r + 1) * self.puppet_h / rows)
                    if which == 0:
                        self._warp_tri(cr, pattern, s00, s10, s01,
                                       verts[i00], verts[i10], verts[i01])
                    else:
                        self._warp_tri(cr, pattern, s10, s11, s01,
                                       verts[i10], verts[i11], verts[i01])
            else:
                for r in range(rows):
                    for c in range(cols):
                        i00 = r * (cols + 1) + c
                        i10 = i00 + 1
                        i01 = i00 + (cols + 1)
                        i11 = i01 + 1

                        s00 = (
                            self.puppet_x + c * self.puppet_w / cols,
                            self.puppet_y + r * self.puppet_h / rows,
                        )
                        s10 = (
                            self.puppet_x + (c + 1) * self.puppet_w / cols,
                            self.puppet_y + r * self.puppet_h / rows,
                        )
                        s01 = (
                            self.puppet_x + c * self.puppet_w / cols,
                            self.puppet_y + (r + 1) * self.puppet_h / rows,
                        )
                        s11 = (
                            self.puppet_x + (c + 1) * self.puppet_w / cols,
                            self.puppet_y + (r + 1) * self.puppet_h / rows,
                        )

                        d00 = verts[i00]
                        d10 = verts[i10]
                        d01 = verts[i01]
                        d11 = verts[i11]

                        self._warp_tri(cr, pattern, s00, s10, s01, d00, d10, d01)
                        self._warp_tri(cr, pattern, s10, s11, s01, d10, d11, d01)

        except Exception:
            pass
        finally:
            if use_group:
                cr.pop_group_to_source()
                cr.paint_with_alpha(op)

        if _PW_DEBUG:
            print("[pw-py-tri]", self._tri_stat)

    def _warp_tri(self, cr, pattern, s0, s1, s2, d0, d1, d2):
        u0, v0 = d0
        u1, v1 = d1
        u2, v2 = d2

        x0, y0 = s0
        x1, y1 = s1
        x2, y2 = s2

        det = (u1 - u0) * (v2 - v0) - (v1 - v0) * (u2 - u0)

        if not math.isfinite(det):
            return

        dsq01 = (u1 - u0) ** 2 + (v1 - v0) ** 2
        dsq12 = (u2 - u1) ** 2 + (v2 - v1) ** 2
        dsq20 = (u0 - u2) ** 2 + (v0 - v2) ** 2

        ssq01 = (x1 - x0) ** 2 + (y1 - y0) ** 2
        ssq12 = (x2 - x1) ** 2 + (y2 - y1) ** 2
        ssq20 = (x0 - x2) ** 2 + (y0 - y2) ** 2

        if dsq01 > 1024.0 * ssq01 or dsq12 > 1024.0 * ssq12 or dsq20 > 1024.0 * ssq20:
            self._tri_stat["scale"] += 1
            return

        inv = 1.0 / det

        a = inv * ((v2 - v0) * (x1 - x0) - (v1 - v0) * (x2 - x0))
        b = inv * ((v2 - v0) * (y1 - y0) - (v1 - v0) * (y2 - y0))
        c = inv * (-(u2 - u0) * (x1 - x0) + (u1 - u0) * (x2 - x0))
        d = inv * (-(u2 - u0) * (y1 - y0) + (u1 - u0) * (y2 - y0))
        e = x0 - a * u0 - c * v0
        f = y0 - b * u0 - d * v0

        sc = max(abs(a), abs(b), abs(c), abs(d))

        if sc > 1e4 or sc < 1e-6:
            self._tri_stat["scale"] += 1
            return

        m_det = a * d - b * c

        if not math.isfinite(m_det) or abs(m_det) < 1e-12:
            self._tri_stat["mdet"] += 1
            return

        if not all(math.isfinite(v) for v in (a, b, c, d, e, f)):
            self._tri_stat["mdet"] += 1
            return

        pattern.set_matrix(
            cairo.Matrix(xx=a, yx=b, xy=c, yy=d, x0=e, y0=f)
        )

        self._tri_stat["draw"] += 1

        try:
            cr.set_source(pattern)
            cr.new_path()
            cr.move_to(d0[0], d0[1])
            cr.line_to(d1[0], d1[1])
            cr.line_to(d2[0], d2[1])
            cr.close_path()
            cr.fill()
        except cairo.Error:
            self._tri_stat["cairo"] += 1

    def _ensure_checker(self):
        if self._checker is not None:
            return self._checker

        size = 16
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size * 2, size * 2)
        crc = cairo.Context(surf)
        crc.set_source_rgb(0.85, 0.85, 0.85)
        crc.paint()
        crc.set_source_rgb(0.65, 0.65, 0.65)
        crc.rectangle(size, 0, size, size)
        crc.rectangle(0, size, size, size)
        crc.fill()
        surf.flush()

        pat = cairo.SurfacePattern(surf)
        pat.set_extend(cairo.EXTEND_REPEAT)
        pat.set_filter(cairo.FILTER_NEAREST)
        self._checker_surf = surf
        self._checker = pat
        return pat

    def _dst_has_content(self):
        try:
            mv = self._dst_surface.get_data()
            stride = self._dst_surface.get_stride()
            w = self._dst_surface.get_width()
            h = self._dst_surface.get_height()

            cnt = 0
            y = 0

            while y < h:
                base = y * stride
                x = 0

                while x < w:
                    if mv[base + x * 4 + 3] != 0:
                        cnt += 1
                        if cnt >= 30:
                            return True
                    x += 16

                y += 16

            return False

        except Exception:
            return False

    def _c_render(self, lib, cr, vx0, vy0, vx1, vy1, scale, dragging,
                  depth_on=False, use_depth_preview=False):
        try:
            nverts = (self.cols + 1) * (self.rows + 1)

            if (
                self._verts_raw is not None
                and self._verts_raw_n == nverts
                and self._verts_raw_seq == self._solve_seq
            ):
                raw = self._verts_raw
            else:
                raw = self._ensure_verts_raw(self._get_deformed_verts(), nverts)

            if raw is None:
                return False

            sw = max(1, int((vx1 - vx0) * scale))
            sh = max(1, int((vy1 - vy0) * scale))

            if scale <= 0.0:
                return False

            dst = getattr(self, "_dst_scaled", None)

            if dst is None or dst.get_width() != sw or dst.get_height() != sh:
                if dst is not None:
                    try:
                        dst.finish()
                    except Exception:
                        pass
                dst = cairo.ImageSurface(cairo.FORMAT_ARGB32, sw, sh)
                self._dst_scaled = dst

            self._dst_surface = dst

            dst.flush()
            src_mv = self.src_surface.get_data()
            dst_mv = dst.get_data()

            src_ptr = ctypes.addressof(ctypes.c_char.from_buffer(src_mv))
            dst_ptr = ctypes.addressof(ctypes.c_char.from_buffer(dst_mv))

            t0 = time.monotonic()

            common_args = (
                ctypes.c_void_p(src_ptr),
                ctypes.c_int(self.canvas_w),
                ctypes.c_int(self.canvas_h),
                ctypes.c_int(self.src_surface.get_stride()),
                ctypes.c_void_p(dst_ptr),
                ctypes.c_int(sw),
                ctypes.c_int(sh),
                ctypes.c_int(dst.get_stride()),
                ctypes.c_int(self.cols),
                ctypes.c_int(self.rows),
                ctypes.cast(raw, ctypes.POINTER(ctypes.c_float)),
                ctypes.c_int(nverts),
                ctypes.c_float(self.puppet_x),
                ctypes.c_float(self.puppet_y),
                ctypes.c_float(self.puppet_w),
                ctypes.c_float(self.puppet_h),
                ctypes.c_float(vx0),
                ctypes.c_float(vy0),
                ctypes.c_float(scale),
                ctypes.c_int(1 if bool(getattr(self, "extend_on", False)) else 0),
            )

            if hasattr(lib, "pw_render_preview_view_ex"):
                active_arr = self.cell_active_payload(self.cols, self.rows)
                if use_depth_preview:
                    vd = self._compute_vertex_depths()
                    if len(vd) != nverts:
                        return False
                    varr = (ctypes.c_int * nverts)(*vd)
                    ret = lib.pw_render_preview_view_ex(
                        *common_args,
                        ctypes.c_int(1),
                        ctypes.cast(varr, ctypes.POINTER(ctypes.c_int)),
                        ctypes.cast(active_arr, ctypes.POINTER(ctypes.c_uint8)),
                    )
                else:
                    ret = lib.pw_render_preview_view_ex(
                        *common_args,
                        ctypes.c_int(0),
                        ctypes.POINTER(ctypes.c_int)(),
                        ctypes.cast(active_arr, ctypes.POINTER(ctypes.c_uint8)),
                    )
            elif use_depth_preview:
                vd = self._compute_vertex_depths()
                if len(vd) != nverts:
                    return False

                varr = (ctypes.c_int * nverts)(*vd)
                ret = lib.pw_render_preview_view_depth(
                    *common_args,
                    ctypes.c_int(1),
                    ctypes.cast(varr, ctypes.POINTER(ctypes.c_int)),
                )
            else:
                if not hasattr(lib, "pw_render_preview_view"):
                    return False
                ret = lib.pw_render_preview_view(*common_args)

            rt = (time.monotonic() - t0) * 1000.0
            self._render_ms = 0.65 * getattr(self, "_render_ms", 0.0) + 0.35 * max(1.0, rt)

            if ret <= 0:
                if os.environ.get("PW_DEBUG"):
                    print("[pw-c-prev] ret<=0 -> fallback python")
                return False

            dst.mark_dirty()

            if not dragging and not self._dst_has_content():
                if os.environ.get("PW_DEBUG"):
                    print("[pw-c-prev] dst empty -> fallback python (draw=%d)" % ret)
                return False

            cr.save()
            cr.translate(vx0, vy0)
            cr.scale(1.0 / scale, 1.0 / scale)
            cr.set_source_surface(dst, 0, 0)
            op = float(getattr(self, "preview_opacity", 1.0))
            if op < 0.999:
                cr.paint_with_alpha(op)
            else:
                cr.paint()
            cr.restore()

            stat = getattr(self, "_tri_stat", None)
            if stat is None:
                stat = {"draw": 0, "det": 0, "scale": 0, "mdet": 0, "cairo": 0}
                self._tri_stat = stat

            stat["draw"] = ret

            if os.environ.get("PW_DEBUG"):
                print(
                    "[pw-c-prev] draw=", ret,
                    "scale=", round(scale, 3),
                    "dst=", sw, "x", sh,
                    "drag=", int(dragging),
                    "view_fn=", 1,
                    "depth=", int(use_depth_preview),
                )

            return True

        except Exception as e:
            print(f"[puppet-warp] c-preview failed, fallback python: {e}")
            return False


def _pwlog(msg):
    """Timestamped debug line (PW_DEBUG); stamps match the C side's [t=]."""
    if os.environ.get("PW_DEBUG"):
        print(f"[t={int(time.time() * 1000) % 1000000}] [pw-py] {msg}", flush=True)


# The watcher already asked GIMP for the target layer's filter params; the
# editor reuses them (valid for a few seconds, same drawable) instead of a
# second PDB round trip through a busy GIMP.
_PARAMS_CACHE = {"id": None, "prev": None, "t": 0.0}


def _params_cache_put(drawable, prev):
    try:
        _PARAMS_CACHE["id"] = drawable.get_id()
        _PARAMS_CACHE["prev"] = prev
        _PARAMS_CACHE["t"] = time.monotonic()
    except Exception:
        _PARAMS_CACHE["id"] = None


def _params_cache_take(drawable):
    """Return (True, params) if a fresh entry exists for this drawable."""
    try:
        ok = (
            _PARAMS_CACHE["id"] is not None
            and _PARAMS_CACHE["id"] == drawable.get_id()
            and time.monotonic() - _PARAMS_CACHE["t"] < 5.0
        )
        prev = _PARAMS_CACHE["prev"]
    except Exception:
        ok, prev = False, None
    _PARAMS_CACHE["id"] = None
    _PARAMS_CACHE["prev"] = None
    return (True, prev) if ok else (False, None)


WATCH_ACK = os.path.join(GLib.get_tmp_dir(), "puppet-warp-ack")
_WATCH_PENDING = [False]


def _watch_ack():
    """Tell the C side the editor is up so it can cancel the hidden GEGL
    dialog (which triggers GIMP's expensive re-render) now, not before."""
    if not _WATCH_PENDING[0]:
        return
    _WATCH_PENDING[0] = False
    try:
        with open(WATCH_ACK, "w") as fh:
            fh.write("1")
    except Exception:
        pass
    _pwlog("watcher: ack")


WATCH_PROC = "plug-in-puppet-warp-watcher"
WATCH_TRIGGER = os.path.join(GLib.get_tmp_dir(), "puppet-warp-trigger")


def _watch_enabled():
    """On by default; PW_WATCH=0 disables it."""
    return os.environ.get("PW_WATCH", "1") != "0"


def _walk_layers(layers):
    for l in layers:
        yield l
        try:
            if l.is_group():
                yield from _walk_layers(l.get_children())
        except Exception:
            pass


def _read_watch_hint():
    """Title of the GIMP image window the clicked filter belongs to (written
    by the C hook after the first line of the trigger file), or ""."""
    try:
        with open(WATCH_TRIGGER, "r", encoding="utf-8", errors="replace") as fh:
            parts = fh.read().split("\n", 1)
        return parts[1].strip() if len(parts) > 1 else ""
    except Exception:
        return ""


def _editing_layer(img):
    """Layer whose filter GIMP's own tool is editing right now.

    The tool adds a fresh preview filter (highest id) to that layer, so the
    layer owning the newest filter of this op, with 2+ of them, is the one
    whose fx entry was clicked - even if it is not the selected layer."""
    best = None            # (filter id, layer, count on that layer)
    for l in _walk_layers(list(img.get_layers() or [])):
        ids = []
        for f in list(l.get_filters() or []):
            try:
                if f.get_operation_name() != GEGL_OP_NAME:
                    continue
                ids.append(int(f.get_property("id")))
            except Exception:
                continue
        if ids and (best is None or max(ids) > best[0]):
            best = (max(ids), l, len(ids))
    if best is not None and best[2] >= 2:
        return best[1]
    return None


def _find_watch_target(hint=""):
    """Pick (image, drawable): a selected layer that already has the filter,
    else any layer with it, else the first image's selected layer."""
    try:
        images = list(Gimp.get_images() or [])
    except Exception:
        images = []

    fallback = None
    any_with_filter = None

    # The image window title looks like "*[name]-<id>.<n> (...) WxH - GIMP":
    # scan the image whose fx entry was clicked first, and prefer it.
    _matched = False
    if hint:
        try:
            _m = [i for i in images
                  if ("%s-%d." % (i.get_name(), i.get_id())) in hint]
            if _m:
                images = _m + [i for i in images if i not in _m]
                _matched = True
        except Exception:
            pass
    _pwlog(f"target: image matched={_matched}")

    if _matched:
        try:
            _el = _editing_layer(images[0])
        except Exception:
            _el = None
        if _el is not None:
            _pwlog(f"target: editing layer id={_el.get_id()} (preview filter)")
            _params_cache_put(_el, load_existing_params(_el))
            return images[0], _el

    for _i, img in enumerate(images):
        try:
            sel = list(img.get_selected_drawables() or [])
        except Exception:
            sel = []

        for d in sel:
            _pp = load_existing_params(d)
            if _pp is not None:
                _params_cache_put(d, _pp)
                return img, d

        if fallback is None and len(sel) == 1 and isinstance(sel[0], Gimp.Layer):
            fallback = (img, sel[0])

        if any_with_filter is None:
            try:
                for l in _walk_layers(list(img.get_layers() or [])):
                    _pp = load_existing_params(l)
                    if _pp is not None:
                        _params_cache_put(l, _pp)
                        any_with_filter = (img, l)
                        break
            except Exception:
                pass

        if _matched and _i == 0 and any_with_filter:
            return any_with_filter

    return any_with_filter or fallback


class PuppetWarpPlugin(Gimp.PlugIn):
    def do_set_i18n(self, procname):
        return True, None, None

    def do_query_procedures(self):
        procs = [PLUG_IN_PROC]
        if _watch_enabled():
            procs.append(WATCH_PROC)
        return procs

    def do_init_procedures(self):
        return [WATCH_PROC] if _watch_enabled() else []

    # Experimental: background procedure that re-opens the Python window when
    # the GEGL op's own options dialog was cancelled (see puppet-warp.c).
    def watch_run(self, procedure, config, data):
        try:
            procedure.persistent_ready()
            self.persistent_enable()
        except Exception as e:
            print(f"[puppet-warp] watcher init failed: {e}")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        state = {"busy": False, "retries": 0}

        def fire():
            if state["busy"]:
                return
            if os.environ.get("PW_DEBUG"):
                _pwlog("watcher: trigger event")
            hint = _read_watch_hint()
            try:
                os.unlink(WATCH_TRIGGER)
            except FileNotFoundError:
                return
            except Exception:
                # Windows: the C side may still hold the file open for a
                # moment. Retry shortly instead of losing the trigger.
                if state["retries"] < 40:
                    state["retries"] += 1
                    GLib.timeout_add(
                        25, lambda: (fire(), False)[1]
                    )
                return
            state["retries"] = 0

            _WATCH_PENDING[0] = True
            target = _find_watch_target(hint)
            _pwlog("watcher: target found" if target else "watcher: no target")
            if target is None:
                _watch_ack()
                return

            img, drw = target
            try:
                _pwlog(f"watcher: chosen image id={img.get_id()} name={img.get_name()!r} layer id={drw.get_id()}")
            except Exception:
                pass
            state["busy"] = True
            try:
                # Run the editor in this (persistent) process. Gimp.ObjectArray
                # is not exposed to Python, so calling the PDB procedure with a
                # drawables array is not possible from here.
                self._watch_mode = True
                self.run(
                    procedure, Gimp.RunMode.INTERACTIVE, img, [drw], None, None
                )
            except Exception:
                traceback.print_exc()
            finally:
                self._watch_mode = False
                state["busy"] = False
                _watch_ack()  # no-op if already sent on first draw
                target = img = drw = None
                # persistent process: give memory back after each session
                try:
                    import gc
                    gc.collect()
                    if sys.platform.startswith("linux"):
                        ctypes.CDLL("libc.so.6").malloc_trim(0)
                except Exception:
                    pass

        def on_event(_mon, gfile, other, event):
            # g_file_set_contents() writes a temp file then renames it, so the
            # trigger can arrive as CREATED, MOVED_IN or RENAMED (target is
            # `other`). Accept any event that involves the trigger name.
            names = {
                f.get_basename() for f in (gfile, other) if f is not None
            }
            if "puppet-warp-trigger" not in names:
                return
            if event in (Gio.FileMonitorEvent.CREATED,
                         Gio.FileMonitorEvent.CHANGES_DONE_HINT,
                         Gio.FileMonitorEvent.CHANGED,
                         Gio.FileMonitorEvent.RENAMED,
                         Gio.FileMonitorEvent.MOVED_IN):
                GLib.idle_add(lambda: (fire(), False)[1], priority=GLib.PRIORITY_HIGH)

        # Pre-load the native op and GTK once, shortly after startup, so the
        # first editor open does not pay for it (~300 ms). PW_WATCH_PREWARM=0
        # skips this (saves the GTK memory until first use).
        def _prewarm():
            try:
                ensure_op()
                GimpUi.init(PLUG_IN_BINARY)
                _pwlog("watcher: prewarmed")
            except Exception:
                traceback.print_exc()
            return False

        if os.environ.get("PW_WATCH_PREWARM", "1") != "0":
            GLib.timeout_add_seconds(3, _prewarm)

        # Event driven (inotify): zero wakeups while idle. Falls back to a
        # slow 500 ms poll only if the monitor cannot be created.
        try:
            monitor = Gio.File.new_for_path(
                os.path.dirname(WATCH_TRIGGER)
            ).monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
            monitor.connect("changed", on_event)
            self._watch_monitor = monitor  # keep alive
            try:
                os.unlink(WATCH_TRIGGER)  # drop stale trigger from a crashed run
            except OSError:
                pass
        except Exception as e:
            print(f"[puppet-warp] file monitor unavailable ({e}); polling")
            GLib.timeout_add(
                500,
                lambda: (os.path.exists(WATCH_TRIGGER) and fire(), True)[1],
            )

        GLib.MainLoop().run()
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

    def do_create_procedure(self, name):
        if name == WATCH_PROC:
            proc = Gimp.Procedure.new(
                self, name, Gimp.PDBProcType.PERSISTENT, self.watch_run, None
            )
            proc.set_documentation(
                "Puppet Warp background watcher (experimental)",
                "Re-opens the Puppet Warp window when the GEGL options dialog "
                "of the Puppet Warp filter is opened.",
                name,
            )
            proc.set_attribution("Hexsian", "Hexsian", "2026")
            return proc

        proc = Gimp.ImageProcedure.new(
            self,
            name,
            Gimp.PDBProcType.PLUGIN,
            self.run,
            None,
        )

        proc.set_image_types("RGB*, GRAY*, INDEXED*")
        proc.set_sensitivity_mask(
            Gimp.ProcedureSensitivityMask.DRAWABLE
            | Gimp.ProcedureSensitivityMask.DRAWABLES
        )
        proc.set_menu_label("_Puppet Warp (ARAP)...")
        proc.add_menu_path("<Image>/Filters/Deform")
        proc.add_menu_path("<Image>/Tools/Transform Tools")
        proc.set_attribution("Hexsian", "Hexsian", "2026")
        proc.set_documentation(
            "ARAP-based puppet warp. Non-destructive and re-editable. "
            "Isolate your selection to its own layer before warping.",
            "Click to add pins, drag to move, right-click to delete, "
            "double-click to reset a pin, drag the orange ring to rotate, "
            "Ctrl+wheel to scale. Enter applies, Esc cancels.",
            name,
        )

        return proc

    def run(self, procedure, run_mode, image, drawables, config, data):
        if run_mode == Gimp.RunMode.NONINTERACTIVE:
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        if len(drawables) != 1 or not isinstance(drawables[0], Gimp.Drawable):
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        if not isinstance(drawables[0], Gimp.Layer) or (
            hasattr(drawables[0], "is_group") and drawables[0].is_group()
        ):
            Gimp.message(
                "Puppet Warp: please select a regular layer (not a layer group or mask)."
            )
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        try:
            ensure_op()
            GimpUi.init(PLUG_IN_BINARY)
        except Exception as e:
            traceback.print_exc()
            print(f"[puppet-warp] init failed: {e}")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        lock = _dialog_lock_acquire()

        if lock is None:
            Gimp.message(
                "Puppet Warp: the dialog is already open in another GIMP instance."
            )
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        try:
            try:
                _pwlog("dialog: constructing")
                dlg = PuppetWarpDialog(image, drawables[0])
                _pwlog("dialog: constructed")
            except Exception as e:
                traceback.print_exc()
                Gimp.message("Puppet Warp: " + str(e))
                return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

            # In watcher mode the process was started at GIMP startup, so the
            # "parent window" handle is stale; on Wayland setting it is a fatal
            # protocol error (Error 22) that kills the plug-in.
            if not getattr(self, "_watch_mode", False):
                GimpUi.window_set_transient(dlg)

            _pwlog("dialog: run()")
            resp = dlg.run()
            _pwlog("dialog: closed")

            if resp == Gtk.ResponseType.OK:
                dlg._exit_compare_modes(keep_shown=False)
                if getattr(dlg, "_update_timer", None):
                    dlg._cancel_update_timer()
                    dlg._solve_preview()
                elif getattr(dlg, "_draft_solve", False):
                    # last drag solve used fewer iterations: converge fully before commit
                    dlg._warm_solve = True
                    dlg._solve_preview()

            dlg.finalize_extend_pad()

            params_json = dlg.get_params_json()
            pin_count = len(dlg.pins)
            plan = dlg.get_resize_plan()
            drawable = drawables[0]
            merge_on = bool(getattr(dlg, "merge_on", False))

            export_items = []
            if resp == Gtk.ResponseType.OK and getattr(dlg, "export_snaps_on", False):
                for slot in ("A", "B", "C"):
                    st = dlg._snapshots.get(slot)
                    if st is not None:
                        s_json, s_plan, s_pins = dlg.build_snapshot_export_data(st)
                        export_items.append((slot, s_json, s_plan, s_pins))

            dlg.destroy()

            if resp != Gtk.ResponseType.OK:
                return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

            undo_started = False
            try:
                if image is not None and hasattr(image, "undo_group_start"):
                    image.undo_group_start()
                    undo_started = True
            except Exception:
                undo_started = False

            try:
                if export_items:
                    parent = drawable.get_parent() if hasattr(drawable, "get_parent") else None
                    base_pos = image.get_item_position(drawable)
                    base_name = drawable.get_name() or "Layer"

                    for idx, (slot, s_json, s_plan, s_pins) in enumerate(export_items):
                        try:
                            copy_layer = drawable.copy()
                        except Exception:
                            copy_layer = Gimp.Layer.copy(drawable)

                        if copy_layer is None:
                            continue

                        copy_layer.set_name(f"{base_name} [Warp {slot}]")
                        image.insert_layer(copy_layer, parent, base_pos + idx)
                        remove_filter_from_drawable(copy_layer)

                        if s_plan and s_plan.get("needs_resize"):
                            _resize_drawable_plan(copy_layer, s_plan)

                        if s_pins > 0:
                            apply_filter_to_drawable(copy_layer, s_json)

                if pin_count == 0:
                    remove_filter_from_drawable(drawable)
                    if plan and plan.get("needs_resize"):
                        if not _resize_drawable_plan(drawable, plan):
                            Gimp.message("Puppet Warp: could not restore the original layer size.")
                    try:
                        Gimp.displays_flush()
                    except Exception:
                        pass
                    return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

                if plan and plan.get("needs_resize"):
                    remove_filter_from_drawable(drawable)
                    if not _resize_drawable_plan(drawable, plan):
                        Gimp.message("Puppet Warp: could not resize the layer for Extend Image.")
                        return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

                filt = apply_filter_to_drawable(drawable, params_json)

                if merge_on and filt is not None:
                    try:
                        drawable.merge_filter(filt)
                    except Exception as e:
                        print(f"[puppet-warp] merge_filter failed: {e}")
                        Gimp.message(
                            "Puppet Warp: could not merge the filter; it was left "
                            "as an editable filter instead."
                        )
            finally:
                if undo_started and image is not None:
                    try:
                        image.undo_group_end()
                    except Exception:
                        pass

            try:
                Gimp.displays_flush()
            except Exception:
                pass

            print(f"[puppet-warp] applied filter, pins={pin_count}")

            if _pw_op_fresh():
                Gimp.message(
                    "Puppet Warp: the GEGL operation was installed into "
                    f"{GEGL_USER_DIR}. Restart GIMP once so the filter can render."
                )

            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, None)

        except Exception as e:
            traceback.print_exc()
            print(f"[puppet-warp] run failed: {e}")
            return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, None)

        finally:
            _dialog_lock_release(lock)


if __name__ == "__main__":
    Gimp.main(PuppetWarpPlugin.__gtype__, sys.argv)
