from concurrent.futures import ThreadPoolExecutor
import json
import re
import shutil
import subprocess
from urllib.parse import urlparse, parse_qs
from uuid import uuid4

from fastapi import FastAPI, HTTPException, UploadFile, Form, Request
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
import imageio_ffmpeg
import numpy as np
import yt_dlp
from analyze import DATA, analyze

app = FastAPI(docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
pool = ThreadPoolExecutor(1)
jobs = {}
ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()


def video_id(url):
    u = urlparse(url.strip() if "://" in url else "https://" + url.strip())
    parts = u.path.strip("/").split("/")
    if u.hostname == "youtu.be":
        key = parts[0]
    elif u.hostname in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "www.youtube-nocookie.com",
    }:
        key = (
            parts[1]
            if len(parts) > 1 and parts[0] in ("shorts", "embed", "live", "v")
            else parse_qs(u.query).get("v", [""])[0]
        )
    else:
        key = ""
    if not re.fullmatch(r"[\w-]{11}", key, re.ASCII):
        raise HTTPException(400, "YouTube の動画URLを入力してください。")
    return key


def download(folder, key):
    options = dict(
        outtmpl=str(folder / "input.%(ext)s"),
        format="bv[height<=720][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv+ba/b",
        noplaylist=True,
        js_runtimes={"node": {}},
        ffmpeg_location=ffmpeg,
        quiet=True,
        noprogress=True,
        match_filter=lambda info, *, incomplete=False: "Live stream"
        if info.get("is_live")
        else None,
    )
    with yt_dlp.YoutubeDL(options) as client:
        info = client.extract_info("https://www.youtube.com/watch?v=" + key)
    files = list(folder.glob("input.*"))
    if len(files) != 1 or info.get("is_live"):
        raise ValueError("動画を取得できません")
    return files[0], info["title"]


def transcribe(path, duration):
    from faster_whisper import WhisperModel

    audio = subprocess.check_output(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "-",
        ]
    )
    model = WhisperModel("small", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(
        np.frombuffer(audio, dtype=np.float32),
        beam_size=2,
        condition_on_previous_text=False,
    )
    rows = []
    end = 0
    for s in segments:
        if s.start >= duration or not s.text.strip() or s.no_speech_prob > 0.7:
            continue
        if s.start > end + 0.5:
            rows.append(
                [
                    end,
                    "映像",
                    "発言の検出なし",
                    "この区間は映像の動きだけを表示します。",
                ]
            )
        rows.append(
            [
                s.start if rows else 0,
                "自動字幕",
                s.text.strip(),
                "Whisper の認識結果です。発言の真偽や意図は確認できません。",
            ]
        )
        end = s.end
    if rows and end < duration - 0.5:
        rows.append([end, "映像", "発言の検出なし", "音声は聞き取れませんでした。"])
    return rows


def process(job, folder, key, title, subtitles):
    def update(message):
        jobs[job] = {"message": message}

    try:
        if key:
            update("YouTube から取得中")
            source, title = download(folder, key)
        else:
            source = folder / "upload"
        update("再生用に変換中")
        path = folder / "source.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,asf",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                "fps=30,scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-preset",
                "veryfast",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(path),
            ],
            check=True,
        )
        source.unlink()
        duration = analyze(folder, lambda p: update(f"顔・手・姿勢を解析中　{p}%"))
        rows = []
        if subtitles:
            update("音声を文字起こし中")
            try:
                rows = transcribe(path, duration)
            except Exception as exc:
                print("Transcription failed", exc)
        if not rows:
            rows = [
                [
                    i,
                    "映像",
                    f"{i // 60}分{i % 60}秒からの動き",
                    "自動字幕なし。映像から検出した動きを表示しています。",
                ]
                for i in range(0, int(duration) + 1, 10)
                if i < duration
            ]
        meta = dict(title=title, key=key, duration=duration, rows=rows)
        (folder / "info.js").write_text(
            "const info=" + json.dumps(meta) + ";", encoding="utf8"
        )
        jobs[job] = {"done": True}
    except Exception as exc:
        print(exc)
        jobs[job] = {
            "error": jobs[job]["message"]
            + "に失敗しました。公開済みの動画または手元のMP4をお試しください。"
        }


@app.post("/jobs")
def start(
    request: Request,
    url: str = Form(""),
    file: UploadFile | None = None,
    subtitles: bool = Form(False),
):
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403)
    key = None if file else video_id(url)
    job = uuid4().hex
    folder = DATA / job
    folder.mkdir(parents=True)
    if file:
        with (folder / "upload").open("wb") as dest:
            shutil.copyfileobj(file.file, dest)
    jobs[job] = {"message": "解析待ち"}
    pool.submit(process, job, folder, key, file.filename if file else "", subtitles)
    return {"job": job}


@app.get("/jobs/{job}")
def status(job: str):
    return jobs.get(job, {"error": "処理状態が見つかりません"})


@app.get("/")
def home():
    return FileResponse("index.html")


@app.get("/{name}")
def asset(name: str):
    if name not in {"app.js", "style.css", "viewer.js", "example.js"}:
        raise HTTPException(404)
    return FileResponse(name)


@app.get("/data/{name}")
def sample(name: str):
    if name not in {"motion.js", "source.mp4"}:
        raise HTTPException(404)
    return FileResponse(DATA / name)


@app.get("/media/{job}/{name}")
def media(job: str, name: str):
    if not re.fullmatch("[a-f0-9]{32}", job) or name not in {
        "motion.js",
        "source.mp4",
        "info.js",
    }:
        raise HTTPException(404)
    path = DATA / job / name
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)
