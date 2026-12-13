"""Run MediaPipe locally and store compact, timestamped landmarks for Echo."""

import json
from pathlib import Path
import urllib.request
from contextlib import ExitStack

import cv2
import mediapipe as mp
import numpy as np

v = mp.tasks.vision

DATA = Path("data")
LIPS = [
    61,
    185,
    40,
    39,
    37,
    0,
    267,
    269,
    270,
    409,
    291,
    375,
    321,
    405,
    314,
    17,
    84,
    181,
    91,
    146,
    61,
]
EYES = [(33, 133, 159, 145, 468), (362, 263, 386, 374, 473)]


def model(name, gpu):
    path = DATA / f"{name}.task"
    if not path.exists():
        kind = name.removesuffix("_lite")
        temp = path.with_suffix(".part")
        urllib.request.urlretrieve(
            f"https://storage.googleapis.com/mediapipe-models/{kind}/{name}/float16/1/{name}.task",
            temp,
        )
        temp.replace(path)
    delegate = mp.tasks.BaseOptions.Delegate
    return mp.tasks.BaseOptions(
        model_asset_path=str(path), delegate=delegate.GPU if gpu else delegate.CPU
    )


def pixels(points, size):
    return np.array([(p.x, p.y) for p in points]) * size


def coords(points):
    return points.round(1).tolist()


def measure_face(result, size):
    if not result.face_landmarks:
        return None
    p = pixels(result.face_landmarks[0], size)

    def distance(a, b):
        return np.linalg.norm(p[a] - p[b])

    mouth = round(100 * distance(13, 14) / max(1, distance(61, 291)))
    r = result.facial_transformation_matrixes[0]
    yaw = round(np.degrees(np.arctan2(r[0, 2], r[2, 2])))
    roll = round(np.degrees(np.arctan2(-r[1, 0], r[0, 0])))
    scores = {s.category_name: s.score for s in result.face_blendshapes[0]}
    blink = max(scores["eyeBlinkLeft"], scores["eyeBlinkRight"])
    iris = []
    offsets = []
    for left, right, top, bottom, center in EYES:
        axis = p[right] - p[left]
        width = distance(left, right)
        if width < 9 or distance(top, bottom) < 0.14 * width or blink > 0.48:
            continue
        fraction = float((p[center] - p[left]) @ axis / (axis @ axis))
        if 0.12 < fraction < 0.88:
            offsets.append(fraction)
            iris.append(center)
    gaze = None
    if len(offsets) == 2 and abs(offsets[0] - offsets[1]) < 0.19 and abs(yaw) < 40:
        gaze = round(100 * sum(offsets) / 2)
    return dict(
        lips=coords(p[LIPS]),
        iris=coords(p[iris]),
        nose=coords(p[1]),
        mouth=mouth,
        yaw=yaw,
        roll=roll,
        gaze=gaze,
        closed=bool(blink > 0.48),
    )


def analyze(folder=DATA, progress=lambda current, total: None, *, gpu=True):
    cap = cv2.VideoCapture(str(folder / "source.mp4"))
    if not cap.isOpened():
        raise FileNotFoundError("data/source.mp4")
    size = [int(cap.get(3)), int(cap.get(4))]
    duration = cap.get(7) / cap.get(5)
    frames = []
    with ExitStack() as stack:
        stack.callback(cap.release)
        mode = v.RunningMode.VIDEO
        face = stack.enter_context(
            v.FaceLandmarker.create_from_options(
                v.FaceLandmarkerOptions(
                    base_options=model("face_landmarker", gpu),
                    running_mode=mode,
                    output_face_blendshapes=True,
                    output_facial_transformation_matrixes=True,
                )
            )
        )
        hands = stack.enter_context(
            v.HandLandmarker.create_from_options(
                v.HandLandmarkerOptions(
                    base_options=model("hand_landmarker", gpu),
                    running_mode=mode,
                    num_hands=2,
                )
            )
        )
        pose = stack.enter_context(
            v.PoseLandmarker.create_from_options(
                v.PoseLandmarkerOptions(
                    base_options=model("pose_landmarker_lite", gpu), running_mode=mode
                )
            )
        )
        while cap.grab():
            if cap.get(1) % 2 == 0:
                continue
            ok, frame = cap.retrieve()
            if not ok:
                raise RuntimeError("Frame decode failed")
            t = round((cap.get(1) - 1) * 1000 / cap.get(5))
            image = mp.Image(
                image_format=mp.ImageFormat.SRGB,
                data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB),
            )
            f = measure_face(face.detect_for_video(image, t), size)
            h = [
                coords(pixels(hand, size))
                for hand in hands.detect_for_video(image, t).hand_landmarks
            ]
            body = pose.detect_for_video(image, t).pose_landmarks
            shoulders = []
            if (
                f
                and abs(f["lips"][0][0] - f["lips"][10][0]) < size[0] * 0.15
                and body
                and all(
                    p.visibility > 0.75 and 0 < p.x < 1 and 0 < p.y < 1
                    for p in body[0][11:13]
                )
            ):
                shoulders = coords(pixels(body[0][11:13], size))
            frames.append(dict(t=t, face=f, hands=h, shoulders=shoulders))
            if len(frames) % 10 == 1:
                progress(cap.get(1) / cap.get(5), duration)
    print(
        len(frames),
        frames[-1]["t"],
        {key: sum(bool(a[key]) for a in frames) for key in frames[0]},
        sum(bool(a["face"] and a["face"]["gaze"] is not None) for a in frames),
    )
    (folder / "motion.js").write_text(
        "const motion="
        + json.dumps(dict(size=size, frames=frames), separators=(",", ":"))
        + ";",
        encoding="utf8",
    )

    return duration


if __name__ == "__main__":
    analyze()
