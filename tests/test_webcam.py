import shutil

import pytest

import boti.media
from boti.media import render, run, webcam_box

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

CAM = (40, 30, 200, 130)  # x0, y0, x1, y1 in a 640x360 frame


def stream(frames=8, cam_alive=True, seed=1):
    """Static UI on the left, busy game on the right, a bordered webcam in the top-left corner."""
    rng = np.random.default_rng(seed)
    still = rng.integers(80, 160, (CAM[3] - CAM[1], CAM[2] - CAM[0]))
    grays = []
    for _ in range(frames):
        image = np.full((360, 640), 40, np.uint8)
        image[160:360:24, 10:240] = 200  # sidebar menu lines never change
        image[:, 260:] = rng.integers(0, 255, (360, 380))
        x0, y0, x1, y1 = CAM
        image[y0:y1, x0:x1] = rng.integers(80, 160, (y1 - y0, x1 - x0)) if cam_alive else still
        cv2.rectangle(image, (x0 - 2, y0 - 2), (x1 + 1, y1 + 1), 230, 2)
        grays.append(image)
    return grays


def test_finds_the_bordered_webcam_around_a_steady_face():
    box = webcam_box(stream(), [(i, 120.0, 75.0, 30.0) for i in range(8)])
    assert box is not None
    x0, y0, x1, y1 = CAM
    assert box["x"] == pytest.approx(x0 / 640, abs=0.012) and box["y"] == pytest.approx(y0 / 360, abs=0.02)
    assert box["w"] == pytest.approx((x1 - x0) / 640, abs=0.02)
    assert box["h"] == pytest.approx((y1 - y0) / 360, abs=0.03)


def test_people_in_the_webcam_need_not_all_be_detected_every_frame():
    # Two people, one turning away half the time: still one webcam.
    faces = [(i, 90.0, 75.0, 28.0) for i in range(8)] + [(i, 165.0, 72.0, 26.0) for i in range(0, 8, 2)]
    assert webcam_box(stream(), faces) is not None


@pytest.mark.parametrize(
    "faces, cam_alive",
    [
        ([(i, 120.0, 75.0, 30.0) for i in range(8)], False),  # a painted face in still artwork
        ([(i, 120.0, 75.0, 30.0) for i in range(2)], True),  # a face glimpsed in two frames only
        ([(i, 60.0 + 70 * i, 75.0, 30.0) for i in range(8)], True),  # faces moving across the screen
        ([], True),
    ],
)
def test_any_doubt_keeps_the_full_frame(faces, cam_alive):
    assert webcam_box(stream(cam_alive=cam_alive), faces) is None


def test_a_face_in_a_still_ui_panel_is_not_a_webcam():
    # Bordered box around the face, but its pixels never change (a thumbnail or avatar).
    grays = stream()
    for image in grays:
        image[30:130, 40:200] = grays[0][30:130, 40:200]
    assert webcam_box(grays, [(i, 120.0, 75.0, 30.0) for i in range(8)]) is None


@pytest.fixture
def two_tone_source(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg not installed")
    source = tmp_path / "source.mp4"
    run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=red:s=1280x720:r=30,drawbox=x=0:y=0:w=320:h=180:color=lime:t=fill",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(source),
        ]
    )  # fmt: skip
    return source


def pixel(video, at, tmp_path):
    frame = tmp_path / "frame.png"
    run(["ffmpeg", "-v", "error", "-y", "-ss", "3", "-i", str(video), "-frames:v", "1", str(frame)])
    image = cv2.imread(str(frame))
    b, g, r = (int(v) for v in image[at[1], at[0]])
    return r, g, b


def test_detected_webcam_goes_on_top_and_screen_fills_the_rest(two_tone_source, tmp_path, monkeypatch):
    monkeypatch.setattr(boti.media, "find_webcam", lambda _: {"x": 0, "y": 0, "w": 0.25, "h": 0.25})
    payload = {"start": 0, "end": 6, "content_type": "talk", "rules": {"min_seconds": 5, "max_seconds": 20}}
    destination = tmp_path / "split.mp4"
    result = render(two_tone_source, destination, payload)
    assert result["layout"] == "camera_game" and result["camera"]["source"] == "auto"
    assert result["width"] == 1080 and result["height"] == 1920
    top, bottom = pixel(destination, (540, 300), tmp_path), pixel(destination, (540, 1500), tmp_path)
    assert top[1] > 200 and top[0] < 60  # webcam (green) fills the top
    assert bottom[0] > 200 and bottom[1] < 60  # the screen (red), not the webcam again, fills the bottom


def test_full_screen_profile_and_quality_repair_never_split(two_tone_source, tmp_path, monkeypatch):
    def unexpected(_):
        raise AssertionError("webcam search must not run")

    monkeypatch.setattr(boti.media, "find_webcam", unexpected)
    rules = {"min_seconds": 5, "max_seconds": 20}
    for extra in ({"profile": {"mode": "fit"}}, {"force_fit": True, "profile": {"camera": CAM_BOX}}):
        result = render(
            two_tone_source, tmp_path / "fit.mp4", {"start": 0, "end": 6, "rules": rules, **extra}
        )
        assert result["layout"] == "fit" and "camera" not in result


CAM_BOX = {"x": 0, "y": 0, "w": 0.25, "h": 0.25}


def test_manual_camera_from_the_profile_wins_in_any_mode(two_tone_source, tmp_path, monkeypatch):
    monkeypatch.setattr(boti.media, "find_webcam", lambda _: pytest.fail("profile camera is enough"))
    payload = {
        "start": 0,
        "end": 6,
        "content_type": "mixed",
        "profile": {"mode": "auto", "camera": CAM_BOX},
        "rules": {"min_seconds": 5, "max_seconds": 20},
    }
    result = render(two_tone_source, tmp_path / "manual.mp4", payload)
    assert result["layout"] == "camera_game" and result["camera"]["source"] == "profile"
