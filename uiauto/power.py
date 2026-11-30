"""Deckel des Laptops: was beim Zuklappen passiert, und ob er gerade zu ist.

Während eine Sequenz läuft, soll Zuklappen nichts tun, sonst Energie sparen. Windows reagiert aber nur
auf den Moment des Zuklappens: Ist der Deckel schon zu, wenn die Sequenz endet, schickt `sleep()` den
Laptop selbst schlafen. Ob er zu ist, meldet Windows einem (unsichtbaren) Fenster über
RegisterPowerSettingNotification, gleich nach der Anmeldung auch den aktuellen Stand.
"""
import ctypes
import logging
import subprocess
import threading
from ctypes import wintypes

log = logging.getLogger(__name__)
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
powrprof = ctypes.windll.powrprof

# Werte von powercfg LIDACTION (Netzschalter und Zuklappen -> Zuklappen)
LID_ACTIONS = {"nichts": 0, "energie_sparen": 1, "ruhezustand": 2, "herunterfahren": 3}
CREATE_NO_WINDOW = 0x08000000

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
WM_QUIT = 0x0012
WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
HWND_BROADCAST = 0xFFFF


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(text):
    a, b, c, d, e = text.split("-")
    tail = bytes.fromhex(d + e)
    return GUID(int(a, 16), int(b, 16), int(c, 16), (ctypes.c_ubyte * 8)(*tail))


GUID_LIDSWITCH_STATE_CHANGE = _guid("BA3E0F4D-B817-4094-A2D1-D56379E6A0F3")


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [("PowerSetting", GUID), ("DataLength", wintypes.DWORD), ("Data", ctypes.c_ubyte * 4)]


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterPowerSettingNotification.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), wintypes.DWORD]
user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DestroyWindow.argtypes = [wintypes.HWND]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
powrprof.SetSuspendState.restype = wintypes.BOOLEAN


def set_lid_action(name):
    """Zuklappen-Aktion im aktiven Energieschema setzen, am Netz und im Akku. Braucht keine Adminrechte."""
    value = str(LID_ACTIONS[name])
    for args in (["/setacvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", value],
                 ["/setdcvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", value],
                 ["/setactive", "SCHEME_CURRENT"]):    # erst damit gilt der neue Wert
        r = subprocess.run(["powercfg", *args], capture_output=True, creationflags=CREATE_NO_WINDOW)
        if r.returncode:
            raise OSError(f"powercfg {' '.join(args)} fehlgeschlagen ({r.returncode}): "
                          f"{r.stdout.decode('cp850', 'replace').strip()}")


def _modern_standby():
    """True bei Modern Standby (S0 Low Power Idle): dort gibt es kein klassisches Standby (S3)."""
    caps = (ctypes.c_ubyte * 76)()      # SYSTEM_POWER_CAPABILITIES
    if not powrprof.GetPwrCapabilities(ctypes.byref(caps)):
        return False
    return bool(caps[20])               # AoAc (Byte 20; 2 = LidPresent, 5 = SystemS3)


def sleep():
    """Laptop schlafen schicken. Bei Modern Standby geht das über "Bildschirm aus" (wie Zuklappen),
    sonst über SetSuspendState (Standby, kein Ruhezustand)."""
    if _modern_standby():
        log.info("Energie sparen: Bildschirm aus (Modern Standby)")
        user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)
    else:
        log.info("Energie sparen: SetSuspendState")
        if not powrprof.SetSuspendState(False, False, False):
            raise OSError(f"SetSuspendState fehlgeschlagen (Fehler {kernel32.GetLastError()})")


class LidWatcher:
    """Merkt sich, ob der Deckel zu ist (closed: True/False, None = noch keine Meldung)."""

    CLASS = "UiAutomationLidWatcher"

    def __init__(self):
        self.closed = None
        self._thread = None
        self._thread_id = None
        self._ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)     # Referenz halten, sonst räumt Python den Callback weg

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="lid", daemon=True)
        self._thread.start()
        self._ready.wait(2)

    def stop(self):
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread:
            self._thread.join(2)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE and lparam:
            s = POWERBROADCAST_SETTING.from_address(lparam)
            if bytes(s.PowerSetting) == bytes(GUID_LIDSWITCH_STATE_CHANGE):
                self.closed = s.Data[0] == 0       # 0 = zu, 1 = offen
                log.info("Deckel %s", "zu" if self.closed else "offen")
            return 1
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _loop(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW(lpfnWndProc=self._proc, hInstance=hinst, lpszClassName=self.CLASS)
        user32.RegisterClassW(ctypes.byref(wc))
        # normales (nie angezeigtes) Fenster: Nur-Nachrichten-Fenster bekommen keine Broadcasts
        hwnd = user32.CreateWindowExW(0, self.CLASS, "UiAutomation Deckel", 0, 0, 0, 0, 0,
                                      None, None, hinst, None)
        handle = None
        if hwnd:
            handle = user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(GUID_LIDSWITCH_STATE_CHANGE), 0)
        if not handle:
            log.error("Deckel-Überwachung nicht möglich (Fehler %d)", kernel32.GetLastError())
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if handle:
            user32.UnregisterPowerSettingNotification(handle)
        if hwnd:
            user32.DestroyWindow(hwnd)
