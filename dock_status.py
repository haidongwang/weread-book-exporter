"""Update the running Tk application's macOS Dock badge on the UI thread."""
import ctypes
import sys
from functools import lru_cache


@lru_cache(maxsize=1)
def _native_api():
    appkit = ctypes.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
    objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(('objc_msgSend', objc))
    send_string = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_char_p)(('objc_msgSend', objc))
    send_void = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.c_void_p)(('objc_msgSend', objc))
    return appkit, objc, send, send_string, send_void


def set_dock_running(running):
    """Return whether the badge was set; unavailable Dock APIs never block a task."""
    if sys.platform != 'darwin':
        return False
    try:
        appkit, objc, send, send_string, send_void = _native_api()
        app = ctypes.c_void_p.in_dll(appkit, 'NSApp').value
        if not app:  # No native GUI yet (CLI or a headless test).
            return False
        tile = send(app, objc.sel_registerName(b'dockTile'))
        if not tile:
            return False
        label = None
        if running:
            label = send_string(objc.objc_getClass(b'NSString'),
                                objc.sel_registerName(b'stringWithUTF8String:'),
                                '运行中'.encode('utf-8'))
        send_void(tile, objc.sel_registerName(b'setBadgeLabel:'), label)
        return True
    except (OSError, AttributeError, ValueError):
        return False
