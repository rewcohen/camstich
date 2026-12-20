"""Camera-free tests for the stitching maths and the shared-memory publisher.

Run from the repo root:  python -m pytest tests -q
"""

import mmap
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import camstich as cs  # noqa: E402  (sets the MSMF env var, then imports cv2)

cv2 = cs.cv2


def textured(w, h, seed=0):
    """Feature-rich BGR image: blurred noise plus hard-edged rectangles."""
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 256, (h, w, 3), dtype=np.uint8)
    img = cv2.GaussianBlur(img, (0, 0), 2)
    img = cv2.normalize(img, None, 0, 255, cv2.NORM_MINMAX)
    for _ in range(60):
        x, y = int(rng.integers(0, w - 40)), int(rng.integers(0, h - 40))
        colour = tuple(int(c) for c in rng.integers(0, 256, 3))
        cv2.rectangle(img, (x, y), (x + int(rng.integers(8, 40)), y + int(rng.integers(8, 40))),
                      colour, -1)
    return img


def reference_stitch(calib, blend_width, left, right):
    """The original full-canvas algorithm, kept as the ground truth."""
    eye_w, eye_h = calib["eye_size"]
    cw, ch = calib["canvas_size"]
    tx, ty = calib["translation"]
    T = np.array([[1, 0, tx], [0, 1, ty], [0, 0, 1]], dtype=np.float64)
    M = T @ np.array(calib["homography"], dtype=np.float64)
    left_mask = np.zeros((ch, cw), np.uint8)
    left_mask[ty:ty + eye_h, tx:tx + eye_w] = 1
    right_mask = cv2.warpPerspective(np.full((eye_h, eye_w), 1, np.uint8), M, (cw, ch))
    overlap = (left_mask > 0) & (right_mask > 0)
    xs = np.nonzero(overlap.any(axis=0))[0]
    cx = 0.5 * (xs[0] + xs[-1])
    bw = max(2.0, min(float(blend_width), float(xs[-1] - xs[0])))
    ramp = np.clip(0.5 - (np.arange(cw, dtype=np.float32) - cx) / bw, 0.0, 1.0)
    left_cols = np.nonzero((left_mask > 0) & ~(right_mask > 0))[1]
    if left_cols.size and left_cols.mean() > cx:
        ramp = 1.0 - ramp
    wl = np.broadcast_to(ramp, (ch, cw)).copy()
    wl[right_mask == 0] = 1.0
    wl[left_mask == 0] = 0.0
    wl = wl.astype(np.float32)
    wr = 1.0 - wl
    wr[right_mask == 0] = 0.0
    canvas_r = cv2.warpPerspective(right, M, (cw, ch))
    canvas_l = np.zeros_like(canvas_r)
    canvas_l[ty:ty + eye_h, tx:tx + eye_w] = left
    out = cv2.blendLinear(canvas_l, canvas_r, wl, wr)
    x0, y0, x1, y1 = calib["crop"]
    return out[y0:y1, x0:x1]


# ------------------------------------------------------------ geometry helpers

def test_largest_covered_rect_full_mask():
    mask = np.ones((50, 80), np.uint8)
    assert cs.largest_covered_rect(mask) == [0, 0, 80, 50]


def test_largest_covered_rect_avoids_holes():
    mask = np.ones((60, 100), np.uint8)
    mask[:10, :30] = 0   # notch in the top-left corner
    mask[:, 95:] = 0     # uncovered strip on the right
    x0, y0, x1, y1 = cs.largest_covered_rect(mask)
    assert mask[y0:y1, x0:x1].all()
    assert (x1 - x0) * (y1 - y0) >= 0.7 * mask.sum()


def test_output_size_letterbox_is_fixed_16_9():
    cfg = {"output_width": 1920, "letterbox": True}
    assert cs.output_size(cfg, [0, 0, 3000, 1000]) == (1920, 1080)
    assert cs.output_size(cfg, None) == (1920, 1080)


def test_output_size_tight_follows_crop_with_even_dims():
    cfg = {"output_width": 1920, "letterbox": False}
    w, h = cs.output_size(cfg, [10, 0, 3011, 1001])
    assert w == 1920 and h % 2 == 0
    assert abs(h / w - 1001 / 3001) < 0.002
    # never upscales past the crop
    assert cs.output_size(cfg, [0, 0, 801, 601])[0] == 800
    # uncalibrated: falls back to the fixed frame
    assert cs.output_size(cfg, None) == (1920, 1080)


def test_fit_output_letterbox_centres_with_bars():
    pano = np.full((100, 400, 3), 200, np.uint8)
    out = cs.fit_output(pano, 320, 180, True)
    assert out.shape == (180, 320, 3)
    assert (out[:50] == 0).all() and (out[-50:] == 0).all()   # bars
    assert (out[50:130] == 200).all()                         # picture


def test_output_fitter_rebuilds_bars_when_pano_changes():
    fit = cs.OutputFitter(320, 180, True)
    fit(np.full((100, 400, 3), 200, np.uint8))        # wide: bars top/bottom
    out = fit(np.full((180, 160, 3), 90, np.uint8))   # tall: bars left/right
    assert (out[:, :80] == 0).all() and (out[:, 240:] == 0).all()
    assert (out[:, 80:240] == 90).all()


def test_fit_output_stretch_mode():
    out = cs.fit_output(np.zeros((100, 400, 3), np.uint8), 320, 180, False)
    assert out.shape == (180, 320, 3)


# ------------------------------------------------------------ stitching

@pytest.fixture(scope="module")
def perspective_case():
    w, h = 640, 360
    H = np.array([[0.97, 0.015, 215.0], [-0.012, 0.99, 6.0], [-2.5e-5, 1e-5, 1.0]])
    calib = cs.calib_from_homography(H, w, h, inliers=99)
    return calib, textured(w, h, 1), textured(w, h, 2)


def test_crop_only_stitch_matches_full_canvas_reference(perspective_case):
    calib, left, right = perspective_case
    want = reference_stitch(calib, 60, left, right)
    got = cs.Stitcher(calib, 60, gain_match=False).stitch(left, right)
    assert got.shape == want.shape
    diff = cv2.absdiff(got, want)
    # identical maths; allow sub-pixel rounding noise from the shifted matrix
    assert np.percentile(diff, 99.9) <= 2
    assert diff.mean() < 0.05


def test_crop_lies_inside_coverage(perspective_case):
    calib, left, right = perspective_case
    white = np.full_like(left, 255)
    out = cs.Stitcher(calib, 60, gain_match=False).stitch(white, white)
    assert out.min() >= 250   # no black (uncovered) pixels inside the crop


def test_solve_calibration_recovers_known_shift():
    scene = textured(900, 360, 3)
    left, right = scene[:, :640].copy(), scene[:, 200:840].copy()
    calib = cs.solve_calibration(left, right)
    H = np.array(calib["homography"])
    H /= H[2, 2]
    assert np.allclose(H, [[1, 0, 200], [0, 1, 0], [0, 0, 1]], atol=0.5)
    assert calib["inliers"] >= cs.MIN_INLIERS
    pano = cs.Stitcher(calib, 60, gain_match=False).stitch(left, right)
    x0, y0, x1, y1 = calib["crop"]
    tx, ty = calib["translation"]
    truth = scene[y0 - ty:y1 - ty, x0 - tx:x1 - tx]
    assert pano.shape == truth.shape
    assert cv2.absdiff(pano, truth).mean() < 1.0


def test_solve_calibration_rejects_blank_scene():
    blank = np.full((360, 640, 3), 128, np.uint8)
    with pytest.raises(cs.CalibrationError):
        cs.solve_calibration(blank, blank)


def test_stitcher_rejects_calibration_without_overlap():
    calib = cs.calib_from_homography(np.array([[1, 0, 5000.0], [0, 1, 0], [0, 0, 1]]), 64, 48)
    with pytest.raises(cs.CalibrationError):
        cs.Stitcher(calib, 60)


def test_make_stitcher_reports_damaged_calibration():
    with pytest.raises(cs.CalibrationError):
        cs.make_stitcher({"homography": [[1, 0, 0]]}, {"blend_width_px": 60})


def test_gain_match_evens_out_exposure_step():
    scene = textured(900, 360, 4)
    left = scene[:, :640].copy()
    right = cv2.convertScaleAbs(scene[:, 200:840], alpha=0.7)  # right sensor darker
    H = np.array([[1, 0, 200.0], [0, 1, 0], [0, 0, 1]])
    st = cs.Stitcher(cs.calib_from_homography(H, 640, 360), 60, gain_match=True)
    st.stitch(left, right)                    # measures
    assert st.gain_r > 1.05 and st.gain_l < 0.95
    pano = st.stitch(left, right).astype(np.float32)
    plain = cs.Stitcher(cs.calib_from_homography(H, 640, 360), 60,
                        gain_match=False).stitch(left, right).astype(np.float32)

    def step(img):  # brightness difference between the two exclusive sides
        return abs(img[:, :150].mean() / scene[:, :150].mean()
                   - img[:, -150:].mean() / scene[:, -150:].mean())
    assert step(pano) < 0.25 * step(plain)


def test_gain_match_leaves_equal_exposure_alone():
    scene = textured(900, 360, 5)
    H = np.array([[1, 0, 200.0], [0, 1, 0], [0, 0, 1]])
    st = cs.Stitcher(cs.calib_from_homography(H, 640, 360), 60, gain_match=True)
    st.stitch(scene[:, :640], scene[:, 200:840])
    assert st.gain_l == 1.0 and st.gain_r == 1.0


# ------------------------------------------------------------ shared memory

def test_native_vcam_protocol():
    w, h = 16, 8
    vcam = cs.NativeVCam(w, h)
    mm = mmap.mmap(-1, vcam.total)
    vcam.attach(mm)
    magic, version, hw, hh, stride, fourcc = struct.unpack_from("<6I", mm, 0)
    assert (magic, version, hw, hh, stride) == (cs.VCAM_MAGIC, 1, w, h, w * 4)
    assert fourcc == int.from_bytes(b"BGRA", "little")

    def frame_at(seq):
        off = cs.VCAM_HEADER_SIZE + (seq & 1) * vcam.frame_bytes
        return np.frombuffer(mm[off:off + vcam.frame_bytes], np.uint8).reshape(h, w, 4)

    for n, value in enumerate((10, 20, 30), start=1):
        vcam.send(np.full((h, w, 3), value, np.uint8))
        seq, stamp = struct.unpack_from("<QQ", mm, 24)
        assert seq == n and stamp > 0
        got = frame_at(seq)                       # reader takes buffer seq & 1
        assert (got[..., :3] == value).all() and (got[..., 3] == 255).all()
    # the previous frame is still intact in the other buffer
    assert (frame_at(2)[..., :3] == 20).all()

    # a restarted producer resumes the sequence instead of rewinding it
    again = cs.NativeVCam(w, h)
    again.attach(mm)
    assert again.seq == 3
    again._bufs = None
    vcam.close()   # must not raise BufferError


# ------------------------------------------------------------ camera presence

def test_usb_presence_lookup():
    assert cs.usb_device_present("VID_FFFF&PID_FFFE_NO_SUCH_DEVICE") is False
    assert cs.usb_device_present("vid_") in (True, None)   # any USB device; case-insensitive


def test_open_capture_never_probes_while_stereo_camera_unplugged(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("opened a camera although the stereo camera is absent")
    monkeypatch.setattr(cs, "_try_open", boom)
    monkeypatch.setattr(cs, "usb_device_present", lambda usb_id: False)
    cfg = dict(cs.DEFAULT_CONFIG)
    assert cs.open_capture(cfg, fatal=False) is None
    with pytest.raises(SystemExit):
        cs.open_capture(cfg, fatal=True)


def test_open_capture_probes_when_present_or_check_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(cs, "_try_open", lambda i, backend, cfg: calls.append(i))
    monkeypatch.setattr(cs, "usb_device_present", lambda usb_id: True)
    assert cs.open_capture(dict(cs.DEFAULT_CONFIG), fatal=False) is None
    assert len(calls) == 10
    calls.clear()
    monkeypatch.setattr(cs, "usb_device_present", lambda usb_id: False)
    cs.open_capture(dict(cs.DEFAULT_CONFIG, camera_usb_id=None), fatal=False)
    assert len(calls) == 10
