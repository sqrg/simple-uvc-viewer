"""Let the compositor show new frames immediately (wp_tearing_control_v1).

Normally a new frame waits for the monitor's next refresh (vblank). With the
"async" hint, a fullscreen window's frame replaces the current one right away:
up to one refresh less latency, at the cost of a visible tear line. KWin honours
it when "Allow tearing in fullscreen apps" is on (Display settings, on by
default); other compositors ignore the hint or don't offer the protocol.

GTK has no API for this, so the protocol is spoken directly through
libwayland-client on GTK's own connection and toplevel surface. Everything
happens on the main thread, like GTK's own Wayland calls.
"""

from __future__ import annotations

import ctypes
from ctypes import CFUNCTYPE, POINTER, Structure, c_char_p, c_int, c_uint32, c_void_p

_MANAGER = b"wp_tearing_control_manager_v1"
_HINT_VSYNC, _HINT_ASYNC = 0, 1
_MARSHAL_FLAG_DESTROY = 1
# Request opcodes
_DISPLAY_GET_REGISTRY = 1
_REGISTRY_BIND = 0
_MANAGER_GET_TEARING_CONTROL = 1
_CONTROL_SET_PRESENTATION_HINT = 0
_CONTROL_DESTROY = 1


class _Message(Structure):
    _fields_ = [("name", c_char_p), ("signature", c_char_p), ("types", POINTER(c_void_p))]


class _Interface(Structure):
    _fields_ = [("name", c_char_p), ("version", c_int),
                ("method_count", c_int), ("methods", POINTER(_Message)),
                ("event_count", c_int), ("events", POINTER(_Message))]


_GLOBAL = CFUNCTYPE(None, c_void_p, c_void_p, c_uint32, c_char_p, c_uint32)
_GLOBAL_REMOVE = CFUNCTYPE(None, c_void_p, c_void_p, c_uint32)


class _Wayland:
    """libwayland-client + the two tearing-control interfaces, built by hand."""

    def __init__(self) -> None:
        wl = self.wl = ctypes.CDLL("libwayland-client.so.0")
        gtk = self.gtk = ctypes.CDLL("libgtk-4.so.1")
        wl.wl_proxy_marshal_flags.restype = c_void_p  # variadic: arguments passed as ctypes objects
        for name, res, args in (
            ("wl_display_create_queue", c_void_p, [c_void_p]),
            ("wl_event_queue_destroy", None, [c_void_p]),
            ("wl_proxy_create_wrapper", c_void_p, [c_void_p]),
            ("wl_proxy_wrapper_destroy", None, [c_void_p]),
            ("wl_proxy_set_queue", None, [c_void_p, c_void_p]),
            ("wl_proxy_add_listener", c_int, [c_void_p, c_void_p, c_void_p]),
            ("wl_proxy_get_version", c_uint32, [c_void_p]),
            ("wl_proxy_destroy", None, [c_void_p]),
            ("wl_display_roundtrip_queue", c_int, [c_void_p, c_void_p]),
            ("wl_display_flush", c_int, [c_void_p]),
        ):
            fn = getattr(wl, name)
            fn.restype, fn.argtypes = res, args
        for name in ("gdk_wayland_display_get_wl_display", "gdk_wayland_surface_get_wl_surface"):
            fn = getattr(gtk, name)
            fn.restype, fn.argtypes = c_void_p, [c_void_p]

        self.registry_iface = _Interface.in_dll(wl, "wl_registry_interface")
        surface_iface = _Interface.in_dll(wl, "wl_surface_interface")
        self._no_types = (c_void_p * 2)()
        no_types = ctypes.cast(self._no_types, POINTER(c_void_p))
        self._control_methods = (_Message * 2)(
            _Message(b"set_presentation_hint", b"u", no_types),
            _Message(b"destroy", b"", no_types))
        self.control_iface = _Interface(b"wp_tearing_control_v1", 1,
                                        2, ctypes.cast(self._control_methods, POINTER(_Message)),
                                        0, None)
        self._get_types = (c_void_p * 2)(ctypes.addressof(self.control_iface),
                                         ctypes.addressof(surface_iface))
        self._manager_methods = (_Message * 2)(
            _Message(b"destroy", b"", no_types),
            _Message(b"get_tearing_control", b"no",
                     ctypes.cast(self._get_types, POINTER(c_void_p))))
        self.manager_iface = _Interface(_MANAGER, 1,
                                        2, ctypes.cast(self._manager_methods, POINTER(_Message)),
                                        0, None)

    def marshal(self, proxy: int, opcode: int, interface: _Interface | None, flags: int,
                *args) -> int | None:
        iface = ctypes.byref(interface) if interface is not None else None
        version = self.wl.wl_proxy_get_version(proxy)
        return self.wl.wl_proxy_marshal_flags(c_void_p(proxy), c_uint32(opcode), iface,
                                              c_uint32(version), c_uint32(flags), *args)

    def bind_manager(self, display: int) -> int | None:
        """Look up and bind wp_tearing_control_manager_v1 on a private queue."""
        wl = self.wl
        queue = wl.wl_display_create_queue(display)
        wrapper = wl.wl_proxy_create_wrapper(display)
        wl.wl_proxy_set_queue(wrapper, queue)
        registry = self.marshal(wrapper, _DISPLAY_GET_REGISTRY, self.registry_iface, 0, c_void_p(None))
        wl.wl_proxy_wrapper_destroy(wrapper)

        found: list[int] = []

        def on_global(_data, _registry, name, interface, _version):
            if interface == _MANAGER:
                found.append(name)

        callbacks = (_GLOBAL(on_global), _GLOBAL_REMOVE(lambda *_: None))
        listener = (c_void_p * 2)(*(ctypes.cast(cb, c_void_p) for cb in callbacks))
        wl.wl_proxy_add_listener(registry, listener, None)
        manager = None
        if wl.wl_display_roundtrip_queue(display, queue) >= 0 and found:
            manager = self.marshal(registry, _REGISTRY_BIND, self.manager_iface, 0,
                                   c_uint32(found[0]), c_char_p(_MANAGER), c_uint32(1),
                                   c_void_p(None))
            # It has no events; move it off the private queue so the queue can go.
            wl.wl_proxy_set_queue(manager, None)
        wl.wl_proxy_destroy(registry)
        wl.wl_event_queue_destroy(queue)
        return manager


def _gobject_pointer(obj) -> int:
    get = ctypes.pythonapi.PyCapsule_GetPointer
    get.restype, get.argtypes = c_void_p, [ctypes.py_object, c_char_p]
    return get(obj.__gpointer__, None)


class TearingControl:
    """The presentation hint of one window. ``error`` says why tearing can't be offered."""

    def __init__(self) -> None:
        self.error: str | None = None
        self.active = False          # the async hint is currently set
        self._wl: _Wayland | None = None
        self._display: int | None = None
        self._manager: int | None = None
        self._surface: int | None = None   # wl_surface that _control belongs to
        self._control: int | None = None

    def set(self, window, allow: bool) -> bool:
        """Ask for async (tearing) or vsync presentation. False if it couldn't be done."""
        if self.error is not None:
            return False
        if not allow and self._control is None:
            return True  # vsync is what we have without asking
        surface = window.get_surface()
        if surface is None:
            return False
        if "Wayland" not in surface.__gtype__.name:
            self.error = "needs Wayland"
            return False
        try:
            if self._wl is None:
                self._wl = _Wayland()
                self._display = self._wl.gtk.gdk_wayland_display_get_wl_display(
                    _gobject_pointer(surface.get_display()))
                self._manager = self._wl.bind_manager(self._display)
            if not self._manager:
                self.error = "the compositor doesn't support it"
                return False
            wl_surface = self._wl.gtk.gdk_wayland_surface_get_wl_surface(_gobject_pointer(surface))
            if wl_surface != self._surface:
                # One tearing control per wl_surface: a second one is a protocol error.
                if self._control is not None:
                    self._wl.marshal(self._control, _CONTROL_DESTROY, None, _MARSHAL_FLAG_DESTROY)
                self._control = self._wl.marshal(self._manager, _MANAGER_GET_TEARING_CONTROL,
                                                 self._wl.control_iface, 0,
                                                 c_void_p(None), c_void_p(wl_surface))
                self._surface = wl_surface
            # Double-buffered: takes effect with GTK's next commit (every video frame).
            self._wl.marshal(self._control, _CONTROL_SET_PRESENTATION_HINT, None, 0,
                             c_uint32(_HINT_ASYNC if allow else _HINT_VSYNC))
            self._wl.wl.wl_display_flush(self._display)
        except (OSError, AttributeError, ValueError, TypeError) as e:
            self.error = f"unavailable ({e})"
            return False
        self.active = allow
        return True
