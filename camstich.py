"""CamStich — stereo USB camera -> stitched panorama -> Windows virtual camera.

Subcommands:
    calibrate   Solve the left/right homography from a textured scene on the laser bed.
    run         Live loop: capture, stitch, publish to "OBS Virtual Camera".
    snapshot    Save left / right / stitched stills for debugging.

See vision.md for the full design.
"""

import argparse
import json
import mmap
import os
import struct
import sys
import threading
import time
from pathlib import Path

# MSMF hardware (D3D11) MJPEG decode wedges on this camera: 12 s opens and
# cap.read() blocks forever at 3840x1080. CPU decode is fast (30 fps) and
# reliable. Must be set before cv2 is imported.
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")

import cv2
import numpy as np

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
CALIB_PATH = BASE / "calibration.json"

DEFAULT_CONFIG = {
    "camera_index": None,       # null = auto-detect by resolution probe
    "capture_width": 3840,
    "capture_height": 1080,
    "capture_fps": 30,
    "blend_width_px": 120,
    "output_width": 1920,       # output height derived from crop aspect
    "output_fps": 15,
    "output": "native",         # "native" = CamStich Camera (MF), "obs" = OBS Virtual Camera
    "letterbox": True,          # fixed 16:9 output with bars; resolution survives recalibration
}

# shared-memory protocol with CamStichVCam.dll (see vision.md §5.1)
VCAM_SHM_NAME = "Global\\CamStichVCamFrame"
VCAM_JSON = Path(r"C:\ProgramData\CamStich\vcam.json")
VCAM_MAGIC = 0x43565343                        # 'CSVC'
VCAM_FOURCC = int.from_bytes(b"BGRA", "little")
VCAM_HEADER_SIZE = 64

MIN_INLIERS = 30


def die(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------- config

def load_config():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2))
        print(f"Created default config: {CONFIG_PATH}")
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


# ---------------------------------------------------------------- capture

PROBE_TIMEOUT_S = 10.0


def _try_open(index, backend, cfg):
    # probe on a worker thread: a wedged device can block cap.read() (or even
    # VideoCapture()) forever, which would silently hang the tray app
    result = {"abandoned": False}

    def probe():
        cap = cv2.VideoCapture(index, backend)
        if not cap.isOpened():
            return
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, cfg["capture_width"])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, cfg["capture_height"])
        cap.set(cv2.CAP_PROP_FPS, cfg["capture_fps"])
        ok, frame = cap.read()
        good = ok and frame is not None and frame.shape[1] == cfg["capture_width"] \
            and frame.shape[0] == cfg["capture_height"]
        if good and not result["abandoned"]:
            result["cap"] = cap
        else:
            cap.release()

    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t.join(PROBE_TIMEOUT_S)
    if t.is_alive():
        # leave the thread to leak — releasing under a blocked read can crash
        result["abandoned"] = True
        t.join(0.1)  # probe may have finished storing cap just as we timed out
        if "cap" in result:
            result["cap"].release()  # safe: only stored after read returned
        print(f"Camera probe at index {index} hung >{PROBE_TIMEOUT_S:.0f}s, skipping",
              flush=True)
        return None
    return result.get("cap")


def open_capture(cfg, fatal=True):
    """Open the stereo camera. Auto-detects by probing for the side-by-side mode."""
    # try the remembered index first, but always fall back to a full scan —
    # replugging the camera can move it to a different index
    indices = list(range(10))
    if cfg["camera_index"] is not None and cfg["camera_index"] in indices:
        indices.remove(cfg["camera_index"])
        indices.insert(0, cfg["camera_index"])
    # MSMF only: it negotiates MJPEG properly (30 fps). DSHOW silently falls back
    # to YUY2 at ~1.4 fps on this camera — never use it.
    for i in indices:
        cap = _try_open(i, cv2.CAP_MSMF, cfg)
        if cap is not None:
            if cfg["camera_index"] != i:
                cfg["camera_index"] = i
                save_config(cfg)
                print(f"Detected stereo camera at index {i} (saved to config)")
            return cap
    if fatal:
        die(f"no camera delivering {cfg['capture_width']}x{cfg['capture_height']} found. "
            "Is the 3D USB Camera plugged in and not in use by another program?")
    return None


def grab_frame(cap, flush=5):
    """Read past stale buffered frames, return a fresh one."""
    frame = None
    for _ in range(flush):
        ok, frame = cap.read()
        if not ok:
            die("camera stopped delivering frames")
    return frame


def split_eyes(frame):
    half = frame.shape[1] // 2
    return frame[:, :half], frame[:, half:]


# ---------------------------------------------------------------- stitcher

class Stitcher:
    """Applies the calibrated homography and a precomputed feather blend."""

    def __init__(self, calib, blend_width):
        self.eye_w, self.eye_h = calib["eye_size"]
        self.canvas_w, self.canvas_h = calib["canvas_size"]
        self.tx, self.ty = calib["translation"]
        self.crop = calib["crop"]  # x0, y0, x1, y1
        # combined transform: translation @ homography
        T = np.array([[1, 0, self.tx], [0, 1, self.ty], [0, 0, 1]], dtype=np.float64)
        self.M = T @ np.array(calib["homography"], dtype=np.float64)

        # coverage masks on the canvas
        left_mask = np.zeros((self.canvas_h, self.canvas_w), np.uint8)
        left_mask[self.ty:self.ty + self.eye_h, self.tx:self.tx + self.eye_w] = 1
        ones = np.full((self.eye_h, self.eye_w), 1, np.uint8)
        right_mask = cv2.warpPerspective(ones, self.M, (self.canvas_w, self.canvas_h))
        overlap = (left_mask > 0) & (right_mask > 0)
        if not overlap.any():
            die("calibration has no overlap region — recalibrate")

        # horizontal feather ramp across the overlap, oriented so each eye
        # dominates on its own exclusive side
        xs = np.nonzero(overlap.any(axis=0))[0]
        cx = 0.5 * (xs[0] + xs[-1])
        bw = max(2.0, min(float(blend_width), float(xs[-1] - xs[0])))
        col = np.arange(self.canvas_w, dtype=np.float32)
        ramp = np.clip(0.5 - (col - cx) / bw, 0.0, 1.0)  # 1 on the left of seam
        left_cols = np.nonzero((left_mask > 0) & ~(right_mask > 0))[1]
        if left_cols.size and left_cols.mean() > cx:
            ramp = 1.0 - ramp  # left eye actually lands on the right side
        wl = np.broadcast_to(ramp, (self.canvas_h, self.canvas_w)).copy()
        wl[right_mask == 0] = 1.0
        wl[left_mask == 0] = 0.0
        self.wl = wl.astype(np.float32)
        self.wr = (1.0 - self.wl)
        self.wr[right_mask == 0] = 0.0

    def stitch(self, left, right):
        canvas_r = cv2.warpPerspective(right, self.M, (self.canvas_w, self.canvas_h))
        canvas_l = np.zeros_like(canvas_r)
        canvas_l[self.ty:self.ty + self.eye_h, self.tx:self.tx + self.eye_w] = left
        out = cv2.blendLinear(canvas_l, canvas_r, self.wl, self.wr)
        x0, y0, x1, y1 = self.crop
        return out[y0:y1, x0:x1]


def load_calibration():
    if not CALIB_PATH.exists():
        die("no calibration.json — run:  python camstich.py calibrate")
    return json.loads(CALIB_PATH.read_text())


# ---------------------------------------------------------------- calibrate

def largest_covered_rect(mask):
    """Largest axis-aligned rect inside the coverage mask, by edge shrinking."""
    ys, xs = np.nonzero(mask)
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    while x1 - x0 > 2 and y1 - y0 > 2:
        sub = mask[y0:y1, x0:x1]
        holes = [
            np.count_nonzero(sub[0] == 0),    # top
            np.count_nonzero(sub[-1] == 0),   # bottom
            np.count_nonzero(sub[:, 0] == 0), # left
            np.count_nonzero(sub[:, -1] == 0) # right
        ]
        worst = int(np.argmax(holes))
        if holes[worst] == 0:
            if sub.all():
                break
            worst = 0 if (y1 - y0) > (x1 - x0) else 2  # interior hole: shrink long side
        if worst == 0:
            y0 += 1
        elif worst == 1:
            y1 -= 1
        elif worst == 2:
            x0 += 1
        else:
            x1 -= 1
    return [x0, y0, x1, y1]


class CalibrationError(Exception):
    pass


def solve_calibration(left, right):
    """ORB + RANSAC homography from one stereo pair. Returns calib dict."""
    gray_l = cv2.cvtColor(left, cv2.COLOR_BGR2GRAY)
    gray_r = cv2.cvtColor(right, cv2.COLOR_BGR2GRAY)
    orb = cv2.ORB_create(nfeatures=4000)
    kp_l, des_l = orb.detectAndCompute(gray_l, None)
    kp_r, des_r = orb.detectAndCompute(gray_r, None)
    if des_l is None or des_r is None or len(kp_l) < MIN_INLIERS or len(kp_r) < MIN_INLIERS:
        raise CalibrationError("too few features. Place textured material (e.g. a grid "
                               "cutting mat) on the bed, ensure good lighting, and retry.")

    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    pairs = matcher.knnMatch(des_r, des_l, k=2)
    good = [m for m, n in (p for p in pairs if len(p) == 2) if m.distance < 0.75 * n.distance]
    print(f"Features: {len(kp_l)} left / {len(kp_r)} right, {len(good)} good matches")
    if len(good) < MIN_INLIERS:
        raise CalibrationError("too few matches between eyes. Add texture and retry.")

    src = np.float32([kp_r[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([kp_l[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    H, inlier_mask = cv2.findHomography(src, dst, cv2.RANSAC, 3.0)
    inliers = int(inlier_mask.sum()) if inlier_mask is not None else 0
    print(f"RANSAC inliers: {inliers}")
    if H is None or inliers < MIN_INLIERS:
        raise CalibrationError("homography unreliable. Add texture / improve lighting.")

    # canvas: union of left rect and H-warped right corners, shifted positive
    h, w = left.shape[:2]
    corners = np.float32([[0, 0], [w, 0], [w, h], [0, h]]).reshape(-1, 1, 2)
    warped = cv2.perspectiveTransform(corners, H).reshape(-1, 2)
    all_pts = np.vstack([warped, [[0, 0], [w, 0], [w, h], [0, h]]])
    x_min, y_min = np.floor(all_pts.min(axis=0)).astype(int)
    x_max, y_max = np.ceil(all_pts.max(axis=0)).astype(int)
    tx, ty = -x_min, -y_min
    canvas_w, canvas_h = x_max - x_min, y_max - y_min

    T = np.array([[1, 0, tx], [0, 1, ty], [0, 0, 1]], dtype=np.float64)
    ones = np.full((h, w), 1, np.uint8)
    right_mask = cv2.warpPerspective(ones, T @ H, (canvas_w, canvas_h))
    coverage = right_mask.copy()
    coverage[ty:ty + h, tx:tx + w] = 1
    # erode so the crop stays clear of the warp's interpolation fringe (dark
    # jagged pixels right at the warped image boundary)
    coverage = cv2.erode(coverage, np.ones((5, 5), np.uint8), iterations=2)
    crop = largest_covered_rect(coverage)

    return {
        "homography": H.tolist(),
        "translation": [int(tx), int(ty)],
        "canvas_size": [int(canvas_w), int(canvas_h)],
        "eye_size": [int(w), int(h)],
        "crop": crop,
        "inliers": inliers,
    }


def cmd_calibrate(cfg):
    cap = open_capture(cfg)
    print("Letting auto-exposure settle...")
    frame = grab_frame(cap, flush=45)
    cap.release()
    left, right = split_eyes(frame)

    try:
        calib = solve_calibration(left, right)
    except CalibrationError as e:
        die(str(e))
    CALIB_PATH.write_text(json.dumps(calib, indent=2))
    print(f"Saved {CALIB_PATH}")
    canvas_w, canvas_h = calib["canvas_size"]
    crop = calib["crop"]

    stitcher = Stitcher(calib, cfg["blend_width_px"])
    preview = stitcher.stitch(left, right).copy()
    full = np.zeros((canvas_h, canvas_w, 3), np.uint8)
    x0, y0, x1, y1 = crop
    full[y0:y1, x0:x1] = preview
    cv2.rectangle(full, (x0, y0), (x1 - 1, y1 - 1), (0, 255, 0), 3)
    cv2.imwrite(str(BASE / "calib_preview.jpg"), full)
    print(f"Preview (crop box in green): {BASE / 'calib_preview.jpg'}")
    print(f"Stitched output size: {x1 - x0}x{y1 - y0}")


# ---------------------------------------------------------------- tray icon

class TrayIcon:
    """Notification-area icon (pure ctypes, no dependencies).

    Shows that CamStich is running; right-click menu offers Quit. Runs its own
    message-pump thread. Call stop() to remove; poll .quit_requested in the
    main loop.
    """

    WM_TRAY = 0x8000 + 25  # WM_APP + 25
    ID_QUIT = 1025
    ID_RECAL = 1026

    def __init__(self, tooltip="CamStich"):
        import ctypes
        import threading
        self._ct = ctypes
        self.quit_requested = False
        self.recalibrate_requested = False
        self._tooltip = tooltip
        self._hwnd = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        self._ready.wait(5)

    # --- win32 plumbing -------------------------------------------------
    def _pump(self):
        import ctypes
        from ctypes import wintypes as wt
        u32, s32, k32 = ctypes.windll.user32, ctypes.windll.shell32, ctypes.windll.kernel32

        # 64-bit handles get truncated by ctypes' default int return type —
        # prototypes are mandatory, not optional
        u32.CreateWindowExW.restype = wt.HWND
        u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        u32.LoadImageW.restype = wt.HANDLE
        u32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT,
                                   ctypes.c_int, ctypes.c_int, wt.UINT]
        u32.LoadIconW.restype = wt.HICON
        u32.LoadIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
        u32.DefWindowProcW.restype = ctypes.c_longlong
        u32.DefWindowProcW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
        u32.PostMessageW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
        u32.TrackPopupMenu.restype = ctypes.c_int
        u32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wt.HWND, wt.LPVOID]
        u32.CreatePopupMenu.restype = wt.HMENU
        u32.SetForegroundWindow.argtypes = [wt.HWND]
        u32.DestroyMenu.argtypes = [wt.HMENU]
        u32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
        k32.GetModuleHandleW.restype = wt.HMODULE
        k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, ctypes.c_uint,
                                     wt.WPARAM, wt.LPARAM)

        class NOTIFYICONDATA(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
                        ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT),
                        ("hIcon", wt.HICON), ("szTip", ctypes.c_wchar * 128),
                        ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
                        ("szInfo", ctypes.c_wchar * 256), ("uVersion", wt.UINT),
                        ("szInfoTitle", ctypes.c_wchar * 64), ("dwInfoFlags", wt.DWORD),
                        ("guidItem", ctypes.c_char * 16), ("hBalloonIcon", wt.HICON)]

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == self.WM_TRAY and lparam in (0x0205, 0x0202):  # WM_RBUTTONUP/WM_LBUTTONUP
                menu = u32.CreatePopupMenu()
                u32.AppendMenuW(menu, 0, self.ID_RECAL, "Recalibrate now")
                u32.AppendMenuW(menu, 0, self.ID_QUIT, "Quit CamStich")
                pt = wt.POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                u32.SetForegroundWindow(hwnd)
                # TPM_RETURNCMD | TPM_NONOTIFY = 0x0180
                cmd = u32.TrackPopupMenu(menu, 0x0180, pt.x, pt.y, 0, hwnd, None)
                u32.DestroyMenu(menu)
                if cmd == self.ID_QUIT:
                    self.quit_requested = True
                elif cmd == self.ID_RECAL:
                    self.recalibrate_requested = True
                return 0
            if msg == 2:  # WM_DESTROY
                u32.PostQuitMessage(0)
                return 0
            return u32.DefWindowProcW(hwnd, msg, wt.WPARAM(wparam), wt.LPARAM(lparam))

        self._wndproc_ref = WNDPROC(wndproc)  # keep alive

        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", wt.INT),
                        ("cbWndExtra", wt.INT), ("hInstance", wt.HINSTANCE),
                        ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]

        u32.DefWindowProcW.restype = ctypes.c_longlong
        wc = WNDCLASS()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = k32.GetModuleHandleW(None)
        wc.lpszClassName = "CamStichTray"
        u32.RegisterClassW(ctypes.byref(wc))
        self._hwnd = u32.CreateWindowExW(0, wc.lpszClassName, "CamStich", 0,
                                         0, 0, 0, 0, None, None, wc.hInstance, None)

        # icon: camstich.ico next to this script, else stock application icon
        ico = BASE / "camstich.ico"
        hicon = None
        if ico.exists():
            hicon = u32.LoadImageW(None, str(ico), 1, 0, 0, 0x0010 | 0x0040)  # IMAGE_ICON, LOADFROMFILE|DEFAULTSIZE
        if not hicon:
            hicon = u32.LoadIconW(None, 32512)  # IDI_APPLICATION

        self._nid = NOTIFYICONDATA()
        self._nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        self._nid.hWnd = self._hwnd
        self._nid.uID = 1
        self._nid.uFlags = 0x1 | 0x2 | 0x4  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        self._nid.uCallbackMessage = self.WM_TRAY
        self._nid.hIcon = hicon
        self._nid.szTip = self._tooltip
        ok = s32.Shell_NotifyIconW(0, ctypes.byref(self._nid))  # NIM_ADD
        try:  # pythonw has no console — leave a breadcrumb for debugging
            (BASE / "tray.log").write_text(
                f"NIM_ADD ok={ok} hwnd={self._hwnd} hicon={hicon} "
                f"gle={k32.GetLastError()}\n")
        except OSError:
            pass
        self._ready.set()

        msg = wt.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        s32.Shell_NotifyIconW(2, ctypes.byref(self._nid))  # NIM_DELETE

    def set_tooltip(self, text):
        if self._hwnd:
            self._nid.szTip = text[:127]
            self._ct.windll.shell32.Shell_NotifyIconW(1, self._ct.byref(self._nid))  # NIM_MODIFY

    def stop(self):
        if self._hwnd:
            # WM_CLOSE; DefWindowProc destroys the window on its own thread
            self._ct.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)
            self._thread.join(2)


# ---------------------------------------------------------------- native vcam output

class NativeVCam:
    """Publishes BGRA frames into the shared-memory section read by CamStichVCam.dll.

    The section is created by the DLL inside the Frame Server (it needs
    SeCreateGlobalPrivilege for Global\\ names), and only exists while some
    application has "CamStich Camera" open. We therefore retry until a consumer
    starts the camera.
    """

    def __init__(self, width, height):
        self.w, self.h = width, height
        self.stride = width * 4
        self.frame_bytes = self.stride * height
        self.total = VCAM_HEADER_SIZE + 2 * self.frame_bytes
        self.mm = None
        self.seq = 0

    def try_open(self):
        if self.mm is not None:
            return True
        try:
            self.mm = mmap.mmap(-1, self.total, tagname=VCAM_SHM_NAME)
        except (OSError, PermissionError):
            return False
        # header first, then frames; the DLL ignores everything until magic is valid
        self.seq = struct.unpack_from("<Q", self.mm, 24)[0]  # resume if section survived
        struct.pack_into("<6I", self.mm, 0, VCAM_MAGIC, 1, self.w, self.h,
                         self.stride, VCAM_FOURCC)
        return True

    def send(self, bgra):
        idx = (self.seq + 1) & 1
        off = VCAM_HEADER_SIZE + idx * self.frame_bytes
        self.mm[off:off + self.frame_bytes] = bgra.tobytes()
        self.seq += 1
        struct.pack_into("<QQ", self.mm, 24, self.seq, time.time_ns() // 100)

    def close(self):
        if self.mm is not None:
            self.mm.close()
            self.mm = None


def write_vcam_json(width, height, fps):
    """Publish output geometry where the Frame Server (LocalService) can read it."""
    payload = json.dumps({"width": width, "height": height, "fps": fps}, indent=2)
    try:
        VCAM_JSON.parent.mkdir(parents=True, exist_ok=True)
        if not VCAM_JSON.exists() or VCAM_JSON.read_text() != payload:
            VCAM_JSON.write_text(payload)
            print(f"Wrote {VCAM_JSON} ({width}x{height}@{fps})")
    except PermissionError:
        die(f"cannot write {VCAM_JSON} — run 'vcamctl install' once (it creates the folder)")


_abandoned_captures = []  # keep refs: releasing a cap with a blocked read can crash


class CaptureThread:
    """Reads frames on a worker thread. cap.read() blocks *forever* when the USB
    camera is unplugged mid-stream (MSMF), so the main loop must never call it
    directly — it watches this thread's freshness instead."""

    STALL_S = 3.0

    def __init__(self, cap):
        self._cap = cap
        self.frame = None
        self.stamp = time.monotonic()  # start the stall clock at launch
        self.dead = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self.dead:
            ok, f = self._cap.read()
            if not ok:
                self.dead = True
                break
            self.frame = f
            self.stamp = time.monotonic()

    def stalled(self):
        return self.dead or (time.monotonic() - self.stamp) > self.STALL_S

    def abandon(self):
        # don't release: the reader may be blocked inside cap.read(); freeing the
        # capture under it can crash. The daemon thread + handle leak until exit.
        self.dead = True
        _abandoned_captures.append(self)


def run_native(cfg, cap, stitcher, out_w, out_h, tray=None):
    """Returns 'quit' (user stop) or 'lost' (camera vanished, tray mode retries)."""
    vcam = NativeVCam(out_w, out_h)
    fps = cfg["output_fps"]
    print(f"Streaming {out_w}x{out_h}@{fps} to 'CamStich Camera'. Ctrl+C to stop.", flush=True)
    source = CaptureThread(cap)
    waiting_told = False
    frames, t0 = 0, time.time()
    next_t = time.monotonic()
    try:
        while True:
            if tray is not None and tray.quit_requested:
                print("Quit from tray.")
                break
            if source.stalled():
                if tray is None:
                    die("camera stopped delivering frames")
                print("Camera lost, will retry.", flush=True)
                source.abandon()
                return "lost"
            frame = source.frame
            if frame is None:  # first frame not in yet
                time.sleep(0.05)
                continue
            if tray is not None and tray.recalibrate_requested:
                tray.recalibrate_requested = False
                tray.set_tooltip("CamStich — recalibrating...")
                l, r = split_eyes(frame)
                try:
                    calib = solve_calibration(l, r)
                    new_stitcher = Stitcher(calib, cfg["blend_width_px"])  # may die() on no overlap
                    CALIB_PATH.write_text(json.dumps(calib, indent=2))
                    stitcher = new_stitcher
                    print(f"Recalibrated: {calib['inliers']} inliers", flush=True)
                    tray.set_tooltip("CamStich — recalibrated ok")
                except (CalibrationError, SystemExit) as e:
                    print(f"Recalibration failed: {e}", flush=True)
                    tray.set_tooltip("CamStich — recalibration failed (add texture, retry)")
            if not vcam.try_open():
                if not waiting_told:
                    print("Waiting for a consumer to open 'CamStich Camera' "
                          "(LightBurn, Windows Camera, ffmpeg...) — retrying.", flush=True)
                    waiting_told = True
                time.sleep(0.5)
                continue
            if waiting_told:
                print("Consumer connected.", flush=True)
                waiting_told = False
            left, right = split_eyes(frame)
            pano = stitcher.stitch(left, right)
            out = fit_output(pano, out_w, out_h, cfg.get("letterbox", True))
            vcam.send(cv2.cvtColor(out, cv2.COLOR_BGR2BGRA))
            frames += 1
            next_t += 1.0 / fps
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.monotonic()
            if time.time() - t0 >= 5:
                rate = frames / (time.time() - t0)
                print(f"{rate:.1f} fps", flush=True)
                if tray is not None:
                    tray.set_tooltip(f"CamStich — streaming {out_w}x{out_h} @ {rate:.0f} fps")
                frames, t0 = 0, time.time()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        vcam.close()
        if not source.dead:  # never release a capture whose reader may be blocked
            source.dead = True
            source._thread.join(1)
            if not source._thread.is_alive():
                cap.release()
    return "quit"


# ---------------------------------------------------------------- run

def output_size(cfg, crop):
    if cfg.get("letterbox", True):
        # fixed 16:9 frame: recalibrating never changes the camera resolution,
        # so connected apps (LightBurn) keep working without reopening
        out_w = cfg["output_width"] // 2 * 2
        return out_w, round(out_w * 9 / 16) // 2 * 2
    crop_w, crop_h = crop[2] - crop[0], crop[3] - crop[1]
    out_w = min(cfg["output_width"], crop_w)
    out_h = round(crop_h * out_w / crop_w)
    return out_w // 2 * 2, out_h // 2 * 2  # even dims for consumers' sake


def fit_output(pano, out_w, out_h, letterbox):
    if not letterbox:
        return cv2.resize(pano, (out_w, out_h), interpolation=cv2.INTER_AREA)
    ph, pw = pano.shape[:2]
    scale = min(out_w / pw, out_h / ph)
    w, h = max(2, int(pw * scale) // 2 * 2), max(2, int(ph * scale) // 2 * 2)
    resized = cv2.resize(pano, (w, h), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((out_h, out_w, 3), np.uint8)
    x, y = (out_w - w) // 2, (out_h - h) // 2
    canvas[y:y + h, x:x + w] = resized
    return canvas


def cmd_run(cfg, tray_enabled=False):
    calib = load_calibration()
    stitcher = Stitcher(calib, cfg["blend_width_px"])
    out_w, out_h = output_size(cfg, calib["crop"])
    write_vcam_json(out_w, out_h, cfg["output_fps"])

    tray = TrayIcon("CamStich — starting...") if tray_enabled else None
    try:
        if tray is not None and cfg.get("output", "native") == "native":
            # launcher mode: survive an unplugged/busy camera, keep retrying
            while not tray.quit_requested:
                cap = open_capture(cfg, fatal=False)
                if cap is None:
                    tray.set_tooltip("CamStich — stereo camera not found, retrying...")
                    print("Stereo camera not found, retrying in 5 s.", flush=True)
                    time.sleep(5)
                    continue
                if run_native(cfg, cap, stitcher, out_w, out_h, tray) == "quit":
                    break
                tray.set_tooltip("CamStich — camera lost, retrying...")
            return

        cap = open_capture(cfg)
        if cfg.get("output", "native") == "native":
            run_native(cfg, cap, stitcher, out_w, out_h, tray)
            return
    finally:
        if tray is not None:
            tray.stop()

    import pyvirtualcam
    try:
        cam = pyvirtualcam.Camera(width=out_w, height=out_h, fps=cfg["output_fps"],
                                  fmt=pyvirtualcam.PixelFormat.BGR)
    except RuntimeError as e:
        cap.release()
        die(f"could not open virtual camera: {e}\n"
            "If OBS is running with its own virtual camera started, stop it — "
            "only one producer can use the driver at a time.")

    print(f"Streaming {out_w}x{out_h}@{cfg['output_fps']} to '{cam.device}'. Ctrl+C to stop.",
          flush=True)
    frames, t0 = 0, time.time()
    try:
        with cam:
            while True:
                ok, frame = cap.read()
                if not ok:
                    die("camera stopped delivering frames")
                left, right = split_eyes(frame)
                pano = stitcher.stitch(left, right)
                out = cv2.resize(pano, (out_w, out_h), interpolation=cv2.INTER_AREA)
                cam.send(out)
                cam.sleep_until_next_frame()
                frames += 1
                if time.time() - t0 >= 5:
                    print(f"{frames / (time.time() - t0):.1f} fps", flush=True)
                    frames, t0 = 0, time.time()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        cap.release()


# ---------------------------------------------------------------- snapshot

def cmd_snapshot(cfg):
    cap = open_capture(cfg)
    frame = grab_frame(cap, flush=40)
    cap.release()
    left, right = split_eyes(frame)
    cv2.imwrite(str(BASE / "snap_left.jpg"), left)
    cv2.imwrite(str(BASE / "snap_right.jpg"), right)
    print(f"Saved snap_left.jpg / snap_right.jpg in {BASE}")
    if CALIB_PATH.exists():
        stitcher = Stitcher(load_calibration(), cfg["blend_width_px"])
        cv2.imwrite(str(BASE / "snap_stitched.jpg"), stitcher.stitch(left, right))
        print("Saved snap_stitched.jpg")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("calibrate", help="solve left/right homography from the current scene")
    runp = sub.add_parser("run", help="stitch live and publish to the virtual camera")
    runp.add_argument("--tray", action="store_true", help="show a notification-area icon while running")
    sub.add_parser("snapshot", help="save left/right/stitched stills for debugging")
    args = ap.parse_args()
    cfg = load_config()
    if args.cmd == "run":
        cmd_run(cfg, tray_enabled=args.tray)
    else:
        {"calibrate": cmd_calibrate, "snapshot": cmd_snapshot}[args.cmd](cfg)


if __name__ == "__main__":
    main()
