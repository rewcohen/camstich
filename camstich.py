"""CamStich — stereo USB camera -> stitched panorama -> Windows virtual camera.

Subcommands:
    calibrate   Solve the left/right homography from a textured scene on the laser bed.
    run         Live loop: capture, stitch, publish to the "CamStich Camera" virtual camera.
    snapshot    Save left / right / stitched stills for debugging.
    preview     Show the last calibration result (opens automatically after calibrating).

See vision.md for the full design.
"""

import argparse
import ctypes
import json
import mmap
import os
import struct
import sys
import threading
import time
import traceback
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
    "gain_match": True,         # equalise brightness between the two eyes at the seam
    # USB id of the stereo camera. While it is unplugged no camera is opened at
    # all (probing would switch other webcams on and off). null = always probe.
    "camera_usb_id": "VID_32E4&PID_0035",
}
LOG_PATH = BASE / "camstich.log"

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

def write_json_atomic(path, obj):
    """Write via a temp file so a crash mid-write never leaves a truncated file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    os.replace(tmp, path)


def load_config():
    if not CONFIG_PATH.exists():
        write_json_atomic(CONFIG_PATH, DEFAULT_CONFIG)
        print(f"Created default config: {CONFIG_PATH}")
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    except (ValueError, TypeError) as e:
        die(f"{CONFIG_PATH} is not valid JSON ({e}). Fix or delete it.")
    return cfg


def save_config(cfg):
    write_json_atomic(CONFIG_PATH, cfg)


# ---------------------------------------------------------------- logging / instance

class _StampedLog:
    """File-like: timestamps each line, optionally echoes to a real console."""

    def __init__(self, fh, echo=None):
        self._fh, self._echo, self._bol = fh, echo, True

    def write(self, text):
        if self._echo is not None:
            self._echo.write(text)
        for part in text.splitlines(True):
            if self._bol:
                self._fh.write(time.strftime("%Y-%m-%d %H:%M:%S  "))
            self._fh.write(part)
            self._bol = part.endswith("\n")
        return len(text)

    def flush(self):
        self._fh.flush()
        if self._echo is not None:
            self._echo.flush()


def setup_log(max_bytes=200_000):
    """Tray mode runs under pythonw, where stdout/stderr are None and every
    message (and crash traceback) would vanish. Send them to camstich.log."""
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > max_bytes:
            LOG_PATH.write_bytes(LOG_PATH.read_bytes()[-max_bytes // 2:])
        fh = open(LOG_PATH, "a", buffering=1, encoding="utf-8", errors="replace")
    except OSError:
        return
    sys.stdout = _StampedLog(fh, sys.stdout)
    sys.stderr = _StampedLog(fh, sys.stderr)
    print(f"--- CamStich started (pid {os.getpid()}) ---")


_instance_mutex = None


def acquire_single_instance(name="Local\\CamStichRun"):
    """False if another `run` already holds the camera + shared memory."""
    global _instance_mutex
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return True  # cannot tell; don't block startup
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle(handle)
        return False
    _instance_mutex = handle  # held until process exit
    return True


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


def usb_device_present(usb_id):
    """Is a USB device whose instance id contains usb_id plugged in right now?

    Returns True/False, or None if Windows could not be asked (callers then
    fall back to probing). Pure SetupAPI lookup: opens no device.
    """
    from ctypes import wintypes as wt

    class SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("ClassGuid", ctypes.c_byte * 16),
                    ("DevInst", wt.DWORD), ("Reserved", ctypes.c_void_p)]

    try:
        sa = ctypes.WinDLL("setupapi", use_last_error=True)
        sa.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        sa.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, wt.LPCWSTR, wt.HWND, wt.DWORD]
        sa.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wt.DWORD,
                                             ctypes.POINTER(SP_DEVINFO_DATA)]
        sa.SetupDiGetDeviceInstanceIdW.argtypes = [ctypes.c_void_p,
                                                   ctypes.POINTER(SP_DEVINFO_DATA),
                                                   wt.LPWSTR, wt.DWORD, ctypes.c_void_p]
        sa.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        # DIGCF_PRESENT | DIGCF_ALLCLASSES, USB enumerator only
        h = sa.SetupDiGetClassDevsW(None, "USB", None, 0x2 | 0x4)
        if h is None or h == ctypes.c_void_p(-1).value:
            return None
    except (OSError, AttributeError):
        return None
    try:
        want = usb_id.upper()
        info = SP_DEVINFO_DATA()
        info.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
        buf = ctypes.create_unicode_buffer(512)
        i = 0
        while sa.SetupDiEnumDeviceInfo(h, i, ctypes.byref(info)):
            if sa.SetupDiGetDeviceInstanceIdW(h, ctypes.byref(info), buf, 512, None) \
                    and want in buf.value.upper():
                return True
            i += 1
        return False
    finally:
        sa.SetupDiDestroyDeviceInfoList(h)


def open_capture(cfg, fatal=True):
    """Open the stereo camera. Auto-detects by probing for the side-by-side mode."""
    # Probing means opening every camera in turn, which visibly switches other
    # webcams on and off. Never do that while the stereo camera is unplugged.
    usb_id = cfg.get("camera_usb_id")
    if usb_id and usb_device_present(usb_id) is False:
        if fatal:
            die(f"the stereo camera (USB {usb_id}) is not plugged in.")
        return None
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

class CalibrationError(Exception):
    pass


class Stitcher:
    """Applies the calibrated homography and a precomputed feather blend.

    Everything is precomputed in crop coordinates, so the per-frame warp and
    blend only touch pixels that end up in the output.
    """

    GAIN_EVERY = 15            # stitched frames between brightness measurements
    GAIN_LIMITS = (0.7, 1.4)   # clamp on the left/right brightness ratio
    GAIN_EMA = 0.25
    GAIN_STEP = 8              # subsampling for the measurement

    def __init__(self, calib, blend_width, gain_match=False):
        eye_w, eye_h = calib["eye_size"]
        canvas_w, canvas_h = calib["canvas_size"]
        tx, ty = calib["translation"]
        self.crop = [int(v) for v in calib["crop"]]  # x0, y0, x1, y1 on the canvas
        x0, y0, x1, y1 = self.crop
        self.out_w, self.out_h = x1 - x0, y1 - y0
        if self.out_w < 2 or self.out_h < 2:
            raise CalibrationError("calibration crop is empty — recalibrate")
        # combined transform: translation @ homography
        T = np.array([[1, 0, tx], [0, 1, ty], [0, 0, 1]], dtype=np.float64)
        M_full = T @ np.array(calib["homography"], dtype=np.float64)

        # coverage masks on the canvas
        left_mask = np.zeros((canvas_h, canvas_w), np.uint8)
        left_mask[ty:ty + eye_h, tx:tx + eye_w] = 1
        ones = np.full((eye_h, eye_w), 1, np.uint8)
        right_mask = cv2.warpPerspective(ones, M_full, (canvas_w, canvas_h))
        overlap = (left_mask > 0) & (right_mask > 0)
        if not overlap.any():
            raise CalibrationError("calibration has no overlap region — recalibrate")

        # horizontal feather ramp across the overlap, oriented so each eye
        # dominates on its own exclusive side
        xs = np.nonzero(overlap.any(axis=0))[0]
        cx = 0.5 * (xs[0] + xs[-1])
        bw = max(2.0, min(float(blend_width), float(xs[-1] - xs[0])))
        col = np.arange(canvas_w, dtype=np.float32)
        ramp = np.clip(0.5 - (col - cx) / bw, 0.0, 1.0)  # 1 on the left of seam
        left_cols = np.nonzero((left_mask > 0) & ~(right_mask > 0))[1]
        if left_cols.size and left_cols.mean() > cx:
            ramp = 1.0 - ramp  # left eye actually lands on the right side
        wl = np.broadcast_to(ramp, (canvas_h, canvas_w)).copy()
        wl[right_mask == 0] = 1.0
        wl[left_mask == 0] = 0.0
        wl = wl.astype(np.float32)
        wr = 1.0 - wl
        wr[right_mask == 0] = 0.0

        # reduce everything to the crop window
        win = np.s_[y0:y1, x0:x1]
        self.wl = np.ascontiguousarray(wl[win])
        self.wr = np.ascontiguousarray(wr[win])
        shift = np.array([[1, 0, -x0], [0, 1, -y0], [0, 0, 1]], dtype=np.float64)
        self.M = shift @ M_full
        # where the (unwarped) left eye lands inside the crop
        lx0, lx1 = max(tx, x0), min(tx + eye_w, x1)
        ly0, ly1 = max(ty, y0), min(ty + eye_h, y1)
        if lx1 <= lx0 or ly1 <= ly0:
            raise CalibrationError("calibration crop misses the left eye — recalibrate")
        self._dst = np.s_[ly0 - y0:ly1 - y0, lx0 - x0:lx1 - x0]
        self._src = np.s_[ly0 - ty:ly1 - ty, lx0 - tx:lx1 - tx]
        self._canvas_l = np.zeros((self.out_h, self.out_w, 3), np.uint8)

        # exposure matching: the two sensors auto-expose independently
        s = self.GAIN_STEP
        self._ov = np.ascontiguousarray(overlap[win][::s, ::s])
        self.gain_match = bool(gain_match) and bool(self._ov.any())
        self.gain_l = self.gain_r = 1.0
        self._ratio = None
        self._n = 0

    def _measure_gain(self, canvas_l, canvas_r):
        s = self.GAIN_STEP
        # undo the gains already applied so we always measure the raw sensors
        ml = float(canvas_l[::s, ::s][self._ov].mean()) / self.gain_l
        mr = float(canvas_r[::s, ::s][self._ov].mean()) / self.gain_r
        if ml < 8 or mr < 8:
            return  # too dark to say anything
        lo, hi = self.GAIN_LIMITS
        ratio = min(max(ml / mr, lo), hi)
        self._ratio = ratio if self._ratio is None else \
            self._ratio + self.GAIN_EMA * (ratio - self._ratio)
        g = self._ratio ** 0.5  # split the correction between the eyes
        if abs(g - 1.0) < 0.01:
            g = 1.0
        self.gain_r, self.gain_l = g, 1.0 / g

    def stitch(self, left, right):
        src_l = left[self._src]
        if self.gain_l != 1.0:
            src_l = cv2.convertScaleAbs(src_l, alpha=self.gain_l)
            right = cv2.convertScaleAbs(right, alpha=self.gain_r)
        canvas_r = cv2.warpPerspective(right, self.M, (self.out_w, self.out_h))
        canvas_l = self._canvas_l
        canvas_l[self._dst] = src_l
        if self.gain_match:
            if self._n % self.GAIN_EVERY == 0:
                self._measure_gain(canvas_l, canvas_r)
            self._n += 1
        return cv2.blendLinear(canvas_l, canvas_r, self.wl, self.wr)


def make_stitcher(calib, cfg):
    try:
        return Stitcher(calib, cfg["blend_width_px"], cfg.get("gain_match", True))
    except (KeyError, ValueError, TypeError) as e:
        raise CalibrationError(f"calibration.json is damaged ({e!r}) — recalibrate")


def load_calibration():
    if not CALIB_PATH.exists():
        raise CalibrationError("no calibration.json — run:  python camstich.py calibrate")
    try:
        return json.loads(CALIB_PATH.read_text())
    except ValueError as e:
        raise CalibrationError(f"calibration.json is damaged ({e}) — recalibrate")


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

    h, w = left.shape[:2]
    return calib_from_homography(H, w, h, inliers)


def calib_from_homography(H, w, h, inliers=0):
    """Canvas geometry + output crop for a right->left homography."""
    H = np.asarray(H, dtype=np.float64)
    # canvas: union of left rect and H-warped right corners, shifted positive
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
        stitcher = make_stitcher(calib, cfg)
    except CalibrationError as e:
        die(str(e))
    write_json_atomic(CALIB_PATH, calib)
    print(f"Saved {CALIB_PATH}")
    save_calib_preview(stitcher, calib, left, right)
    print(f"Preview (crop box in green): {PREVIEW_PATH}")
    x0, y0, x1, y1 = calib["crop"]
    print(f"Stitched output size: {x1 - x0}x{y1 - y0}")
    open_preview_window()


PREVIEW_PATH = BASE / "calib_preview.jpg"
PREVIEW_TITLE = "CamStich calibration"


def save_calib_preview(stitcher, calib, left, right):
    """Write calib_preview.jpg: full stitched canvas with the output crop in green."""
    canvas_w, canvas_h = calib["canvas_size"]
    x0, y0, x1, y1 = calib["crop"]
    full = np.zeros((canvas_h, canvas_w, 3), np.uint8)
    full[y0:y1, x0:x1] = stitcher.stitch(left, right)
    cv2.rectangle(full, (x0, y0), (x1 - 1, y1 - 1), (0, 255, 0), 3)
    cv2.imwrite(str(PREVIEW_PATH), full)


def open_preview_window():
    """Show calib_preview.jpg in a separate process so streaming never blocks."""
    import subprocess
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "preview"],
                         cwd=str(BASE), creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        print(f"Could not open preview window: {e}", flush=True)


def cmd_preview(cfg):
    """Plain window with the calibration result; only the title-bar X closes it."""
    img = cv2.imread(str(PREVIEW_PATH))
    if img is None:
        die(f"no preview found at {PREVIEW_PATH}")
    u32 = ctypes.windll.user32
    max_w = int(u32.GetSystemMetrics(0) * 0.8)
    max_h = int(u32.GetSystemMetrics(1) * 0.8)
    scale = min(max_w / img.shape[1], max_h / img.shape[0], 1.0)
    if scale < 1.0:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)

    cv2.namedWindow(PREVIEW_TITLE, cv2.WINDOW_AUTOSIZE | cv2.WINDOW_GUI_NORMAL)
    cv2.imshow(PREVIEW_TITLE, img)
    cv2.waitKey(1)
    hwnd = u32.FindWindowW(None, PREVIEW_TITLE)
    if hwnd:
        GWL_STYLE, WS_MINIMIZEBOX, WS_MAXIMIZEBOX = -16, 0x00020000, 0x00010000
        style = u32.GetWindowLongW(hwnd, GWL_STYLE)
        u32.SetWindowLongW(hwnd, GWL_STYLE, style & ~(WS_MINIMIZEBOX | WS_MAXIMIZEBOX))
        # recentre and bring to front (SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)
        x = (u32.GetSystemMetrics(0) - img.shape[1]) // 2
        y = (u32.GetSystemMetrics(1) - img.shape[0]) // 2
        u32.SetWindowPos(hwnd, 0, max(x, 0), max(y - 20, 0), 0, 0, 0x0001 | 0x0004 | 0x0020)
        u32.SetForegroundWindow(hwnd)
    while cv2.getWindowProperty(PREVIEW_TITLE, cv2.WND_PROP_VISIBLE) >= 1:
        cv2.waitKey(100)
    cv2.destroyAllWindows()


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
        if not ok:
            print(f"Tray icon could not be added (hwnd={self._hwnd} hicon={hicon} "
                  f"gle={k32.GetLastError()})", flush=True)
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

# Section DACL with LocalService added. The DLL creates the section from inside
# the Frame Server (LocalService) but its DACL omits LocalService. Because we
# keep a handle, the section outlives the consumer; when an app reopens the
# camera, the DLL's open of the existing section is denied and the camera is
# stuck on "waiting for camstich". INTERACTIVE holds WRITE_DAC, so fix it here.
SECTION_ALL_ACCESS = 0xF001F
VCAM_SHM_SDDL = "D:" + "".join(f"(A;;0x{SECTION_ALL_ACCESS:x};;;{sid})"
                               for sid in ("SY", "BA", "IU", "LS"))


def grant_frameserver_access():
    """Let the Frame Server (LocalService) reopen the shared section. Best effort."""
    from ctypes import wintypes as wt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32.OpenFileMappingW.restype = wt.HANDLE
    k32.OpenFileMappingW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    adv.SetSecurityInfo.argtypes = [wt.HANDLE, ctypes.c_int, wt.DWORD, ctypes.c_void_p,
                                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    READ_CONTROL, WRITE_DAC = 0x00020000, 0x00040000
    SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION = 6, 4
    h = k32.OpenFileMappingW(READ_CONTROL | WRITE_DAC, False, VCAM_SHM_NAME)
    if not h:
        print(f"Could not open section to fix access (error {ctypes.get_last_error()})", flush=True)
        return
    sd = ctypes.c_void_p()
    try:
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                VCAM_SHM_SDDL, 1, ctypes.byref(sd), None):
            return
        present, defaulted, dacl = wt.BOOL(), wt.BOOL(), ctypes.c_void_p()
        adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl),
                                      ctypes.byref(defaulted))
        rc = adv.SetSecurityInfo(h, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION,
                                 None, None, dacl, None)
        if rc:
            print(f"Could not grant Frame Server access to the section (error {rc})", flush=True)
    finally:
        if sd:
            k32.LocalFree(sd)
        k32.CloseHandle(h)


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
        self._bufs = None
        self.seq = 0

    def try_open(self):
        if self.mm is not None:
            return True
        try:
            mm = mmap.mmap(-1, self.total, tagname=VCAM_SHM_NAME)
        except (OSError, PermissionError):
            return False
        grant_frameserver_access()
        self.attach(mm)
        return True

    def attach(self, mm):
        """Adopt an open mapping (split out so tests can use an anonymous one)."""
        self.mm = mm
        # numpy views straight onto the two frame buffers: frames are colour-
        # converted directly into shared memory, no intermediate copies
        self._bufs = [
            np.frombuffer(mm, np.uint8, self.frame_bytes,
                          VCAM_HEADER_SIZE + i * self.frame_bytes).reshape(self.h, self.w, 4)
            for i in (0, 1)]
        # header first, then frames; the DLL ignores everything until magic is valid
        self.seq = struct.unpack_from("<Q", mm, 24)[0]  # resume if section survived
        struct.pack_into("<6I", mm, 0, VCAM_MAGIC, 1, self.w, self.h,
                         self.stride, VCAM_FOURCC)

    def send(self, bgr):
        """Publish one BGR frame (out_h x out_w x 3)."""
        buf = self._bufs[(self.seq + 1) & 1]
        res = cv2.cvtColor(bgr, cv2.COLOR_BGR2BGRA, dst=buf)
        if res is not buf and not np.shares_memory(res, buf):
            buf[...] = res  # OpenCV declined to write in place
        self.seq += 1
        struct.pack_into("<QQ", self.mm, 24, self.seq, time.time_ns() // 100)

    def close(self):
        if self.mm is not None:
            self._bufs = None  # views must go first or mmap.close() raises BufferError
            try:
                self.mm.close()
            except BufferError:
                pass  # a stray view is still alive; the mapping dies with the process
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


AUTO_CALIB_SETTLE_S = 3.0  # let auto-exposure settle before a first-run calibration


def recalibrate(frame, cfg):
    """Solve on a live frame. Saves calibration.json only if the result is usable."""
    left, right = split_eyes(frame)
    calib = solve_calibration(left, right)
    stitcher = make_stitcher(calib, cfg)
    write_json_atomic(CALIB_PATH, calib)
    try:
        save_calib_preview(stitcher, calib, left, right)
        open_preview_window()
    except Exception as e:  # never let the preview break streaming
        print(f"Preview failed: {e}", flush=True)
    return stitcher, calib


def run_native(cfg, cap, state, fit, out_w, out_h, tray=None):
    """Returns 'quit' (user stop) or 'lost' (camera vanished, tray mode retries).

    state["stitcher"] may be None (tray mode, never calibrated) and is replaced
    in place on recalibration so it survives a camera reconnect.
    """
    vcam = NativeVCam(out_w, out_h)
    fps = cfg["output_fps"]
    print(f"Streaming {out_w}x{out_h}@{fps} to 'CamStich Camera'. Ctrl+C to stop.", flush=True)
    source = CaptureThread(cap)
    waiting_told = False
    first_frame_t = None
    frames, t0 = 0, time.time()
    next_t = time.monotonic()

    def tip(text):
        if tray is not None:
            tray.set_tooltip(text)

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
            if first_frame_t is None:
                first_frame_t = time.monotonic()

            want_recal = tray is not None and tray.recalibrate_requested
            if (state["stitcher"] is None and not state["auto_tried"]
                    and time.monotonic() - first_frame_t > AUTO_CALIB_SETTLE_S):
                state["auto_tried"] = True
                want_recal = True
                print("Not calibrated yet — trying on the current view.", flush=True)
            if want_recal:
                if tray is not None:
                    tray.recalibrate_requested = False
                tip("CamStich — recalibrating...")
                try:
                    state["stitcher"], calib = recalibrate(source.frame, cfg)
                    print(f"Recalibrated: {calib['inliers']} inliers", flush=True)
                    tip("CamStich — recalibrated ok")
                except CalibrationError as e:
                    print(f"Recalibration failed: {e}", flush=True)
                    if state["stitcher"] is None:
                        tip("CamStich — not calibrated: put textured material on the bed, "
                            "then Recalibrate now")
                    else:
                        tip("CamStich — recalibration failed (add texture, retry)")
            stitcher = state["stitcher"]
            if stitcher is None:
                time.sleep(0.1)
                continue

            if not vcam.try_open():
                if not waiting_told:
                    print("Waiting for a consumer to open 'CamStich Camera' "
                          "(LightBurn, Windows Camera, ffmpeg...) — retrying.", flush=True)
                    tip("CamStich — idle (no app is using the camera)")
                    waiting_told = True
                time.sleep(0.5)
                continue
            if waiting_told:
                print("Consumer connected.", flush=True)
                waiting_told = False
                frames, t0 = 0, time.time()
                next_t = time.monotonic()
            left, right = split_eyes(frame)
            vcam.send(fit(stitcher.stitch(left, right)))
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
                tip(f"CamStich — streaming {out_w}x{out_h} @ {rate:.0f} fps")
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
    if cfg.get("letterbox", True) or crop is None:
        # fixed 16:9 frame: recalibrating never changes the camera resolution,
        # so connected apps (LightBurn) keep working without reopening
        out_w = cfg["output_width"] // 2 * 2
        return out_w, round(out_w * 9 / 16) // 2 * 2
    crop_w, crop_h = crop[2] - crop[0], crop[3] - crop[1]
    out_w = min(cfg["output_width"], crop_w)
    out_h = round(crop_h * out_w / crop_w)
    return out_w // 2 * 2, out_h // 2 * 2  # even dims for consumers' sake


class OutputFitter:
    """Scales panoramas to the fixed output size, letterboxed or stretched.
    Keeps its bar canvas between frames; rebuilt if the panorama size changes."""

    def __init__(self, out_w, out_h, letterbox):
        self.out_w, self.out_h, self.letterbox = out_w, out_h, letterbox
        self._shape = None

    def __call__(self, pano):
        if not self.letterbox:
            return cv2.resize(pano, (self.out_w, self.out_h), interpolation=cv2.INTER_AREA)
        ph, pw = pano.shape[:2]
        if (ph, pw) != self._shape:
            scale = min(self.out_w / pw, self.out_h / ph)
            self._w = min(self.out_w, max(2, int(pw * scale) // 2 * 2))
            self._h = min(self.out_h, max(2, int(ph * scale) // 2 * 2))
            self._x, self._y = (self.out_w - self._w) // 2, (self.out_h - self._h) // 2
            self._canvas = np.zeros((self.out_h, self.out_w, 3), np.uint8)
            self._shape = (ph, pw)
        w, h = self._w, self._h
        resized = cv2.resize(pano, (w, h), interpolation=cv2.INTER_AREA)
        if (w, h) == (self.out_w, self.out_h):
            return resized
        self._canvas[self._y:self._y + h, self._x:self._x + w] = resized
        return self._canvas


def fit_output(pano, out_w, out_h, letterbox):
    return OutputFitter(out_w, out_h, letterbox)(pano)


def cmd_run(cfg, tray_enabled=False):
    if not acquire_single_instance():
        die("CamStich is already running (look for its icon in the notification area).")
    native = cfg.get("output", "native") == "native"
    launcher = tray_enabled and native  # survives missing camera / missing calibration

    state = {"stitcher": None, "auto_tried": False}
    try:
        state["stitcher"] = make_stitcher(load_calibration(), cfg)
    except CalibrationError as e:
        if not launcher:
            die(str(e))
        if CALIB_PATH.exists():
            print(e, flush=True)
        print("No usable calibration yet — will calibrate from the live view once "
              "the camera is up.", flush=True)
    crop = state["stitcher"].crop if state["stitcher"] is not None else None
    out_w, out_h = output_size(cfg, crop)
    fit = OutputFitter(out_w, out_h, cfg.get("letterbox", True) or crop is None)
    if native:
        write_vcam_json(out_w, out_h, cfg["output_fps"])

    tray = TrayIcon("CamStich — starting...") if tray_enabled else None
    try:
        if launcher:
            # launcher mode: survive an unplugged/busy camera, keep retrying
            while not tray.quit_requested:
                cap = open_capture(cfg, fatal=False)
                if cap is None:
                    if not state.get("missing_told"):  # say it once, not every 5 s
                        tray.set_tooltip("CamStich — waiting for the stereo camera...")
                        print("Stereo camera not found (unplugged or in use); "
                              "checking every 5 s.", flush=True)
                        state["missing_told"] = True
                    for _ in range(50):  # stay responsive to Quit
                        if tray.quit_requested:
                            break
                        time.sleep(0.1)
                    continue
                if state.pop("missing_told", None):
                    print("Stereo camera found.", flush=True)
                if run_native(cfg, cap, state, fit, out_w, out_h, tray) == "quit":
                    break
                tray.set_tooltip("CamStich — camera lost, retrying...")
            return

        cap = open_capture(cfg)
        if native:
            run_native(cfg, cap, state, fit, out_w, out_h, tray)
            return
    finally:
        if tray is not None:
            tray.stop()

    try:
        import pyvirtualcam
    except ImportError:
        cap.release()
        die('"output": "obs" needs the optional package:  pip install pyvirtualcam')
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
    stitcher = state["stitcher"]
    frames, t0 = 0, time.time()
    try:
        with cam:
            while True:
                ok, frame = cap.read()
                if not ok:
                    die("camera stopped delivering frames")
                left, right = split_eyes(frame)
                cam.send(fit(stitcher.stitch(left, right)))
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
        try:
            stitcher = make_stitcher(load_calibration(), cfg)
        except CalibrationError as e:
            die(str(e))
        stitcher.stitch(left, right)  # first pass only measures the exposure gains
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
    sub.add_parser("preview", help="show the last calibration result")
    args = ap.parse_args()
    if args.cmd != "preview" and (sys.stdout is None or getattr(args, "tray", False)):
        setup_log()  # pythonw has no console; tray mode always keeps a log
    try:
        cfg = load_config()
        if args.cmd == "run":
            cmd_run(cfg, tray_enabled=args.tray)
        else:
            {"calibrate": cmd_calibrate, "snapshot": cmd_snapshot,
             "preview": cmd_preview}[args.cmd](cfg)
    except KeyboardInterrupt:
        print("\nStopped.")
    except Exception:
        traceback.print_exc()  # lands in camstich.log when there is no console
        sys.exit(1)


if __name__ == "__main__":
    main()
