from concurrent.futures import ThreadPoolExecutor
import json
import re
import shutil
import subprocess
import time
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
pools = {"download": ThreadPoolExecutor(1), "analysis": ThreadPoolExecutor(1)}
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


def download(folder, key, report):
    def on_download(event):
        if event["status"] != "downloading":
            return
        amount = event.get("downloaded_bytes", 0)
        total = event.get("total_bytes") or event.get("total_bytes_estimate")
        stream = event.get("info_dict", {})
        name = "音声" if stream.get("vcodec") == "none" else "動画"
        report(f"{name}を取得中 · {amount / 1048576:.1f} MB", amount, total)

    options = dict(
        progress_hooks=[on_download],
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


def transcribe(path, duration, report):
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
    report("音声認識モデルを準備中")
    model = WhisperModel("small", device="cpu", compute_type="int8")
    report("音声を文字起こし中")
    segments, _ = model.transcribe(
        np.frombuffer(audio, dtype=np.float32),
        beam_size=2,
        condition_on_previous_text=False,
    )
    rows = []
    end = 0
    for s in segments:
        report("音声を文字起こし中", s.end, duration)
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


def convert(source, path, report):
    command = [
        ffmpeg,
        "-nostdin",
        "-nostats",
        "-progress",
        "pipe:1",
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
    ]
    duration = None
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf8",
        errors="replace",
    ) as proc:
        for line in proc.stdout:
            match = re.match(r"\s*Duration: (\d+):(\d+):([\d.]+)", line)
            if match:
                hours, minutes, seconds = map(float, match.groups())
                duration = hours * 3600 + minutes * 60 + seconds
            elif line.startswith("out_time_us="):
                value = line.partition("=")[2].strip()
                if value.isdigit():
                    report("再生用に変換中", int(value) / 1_000_000, duration)
        if proc.wait():
            raise subprocess.CalledProcessError(proc.returncode, command)


def enqueue(kind, folder, title, steps, task, *args):
    job = folder.name
    jobs[job] = dict(
        kind=kind, title=title, steps=steps, step=-1, start=time.monotonic()
    )
    pools[kind].submit(run_job, folder, task, args)
    return {"job": job}


def run_job(folder, task, args):
    job = folder.name

    def report(message, current=None, total=None, *, step=None):
        percent = (
            min(99, max(0, int(100 * current / total)))
            if total and current is not None
            else None
        )
        state = jobs[job]
        jobs[job] = {
            **state,
            "step": state["step"] if step is None else step,
            "message": message,
            "percent": percent,
        }

    try:
        task(folder, report, *args)
        message = "保存完了" if jobs[job]["kind"] == "download" else "解析完了"
        outcome = dict(done=True, percent=100, message=message)
    except Exception as exc:
        print(exc)
        state = jobs[job]
        stage = state["steps"][max(0, state["step"])]
        outcome = dict(
            error=stage + "に失敗しました。動画と空き容量を確認してください。"
        )
    jobs[job] = {**jobs[job], **outcome, "end": time.monotonic()}


def prepare_video(folder, report, key, title):
    if key:
        report("YouTube から取得中", step=0)
        source, title = download(folder, key, report)
    else:
        source = folder / "upload"
    report("再生用に変換中", step=int(bool(key)))
    convert(source, folder / "source.mp4", report)
    source.unlink()
    temp = folder / "video.tmp"
    temp.write_text(json.dumps(dict(key=key, title=title)), encoding="utf8")
    temp.replace(folder / "video.json")


def analyze_video(folder, report, source, meta, subtitles):
    report("顔・手・姿勢のモデルを準備中", step=0)
    target = folder / "source.mp4"
    try:
        target.hardlink_to(source)
    except OSError:
        shutil.copyfile(source, target)
    duration = analyze(folder, lambda p: report("顔・手・姿勢を解析中", p, 100))
    rows = []
    if subtitles:
        report("音声を抽出中", step=1)
        try:
            rows = transcribe(target, duration, report)
        except Exception as exc:
            print("Transcription failed", exc)
    report("解析結果を保存中", step=1 + int(subtitles))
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
    result = dict(**meta, duration=duration, rows=rows)
    temp = folder / "info.tmp"
    temp.write_text("const info=" + json.dumps(result) + ";", encoding="utf8")
    temp.replace(folder / "info.js")


def check_origin(request):
    if request.headers.get("origin") != str(request.base_url).rstrip("/"):
        raise HTTPException(403)


def new_folder():
    folder = DATA / uuid4().hex
    folder.mkdir(parents=True)
    return folder


def video_meta(folder):
    if (
        not re.fullmatch("[a-f0-9]{32}", folder.name)
        or not (folder / "source.mp4").is_file()
    ):
        return None
    manifest = folder / "video.json"
    if manifest.is_file():
        return json.loads(manifest.read_text(encoding="utf8"))
    # Older results stored the source alongside the transcript.
    info = folder / "info.js"
    if info.is_file():
        result = json.loads(
            info.read_text(encoding="utf8").removeprefix("const info=").rstrip(";")
        )
        return {k: result[k] for k in ("title", "key", "video") if k in result}
    return None


@app.get("/videos")
def library():
    entries = {}
    results = {}
    for folder in DATA.iterdir() if DATA.exists() else []:
        try:
            meta = video_meta(folder)
        except (ValueError, OSError):
            continue
        if not meta:
            continue
        if "video" not in meta:
            entries[folder.name] = dict(
                id=folder.name,
                title=meta["title"],
                saved=int((folder / "source.mp4").stat().st_mtime),
            )
        info = folder / "info.js"
        if info.is_file():
            parent = meta.get("video", folder.name)
            results[parent] = max(
                results.get(parent, (0, "")), (info.stat().st_mtime, folder.name)
            )
    for identity, item in entries.items():
        if identity in results:
            item["result"] = results[identity][1]
    active = [job for job, state in list(jobs.items()) if "end" not in state]
    return dict(
        videos=sorted(entries.values(), key=lambda item: item["saved"], reverse=True),
        active=active,
    )


@app.post("/videos")
def save_video(request: Request, url: str = Form(""), file: UploadFile | None = None):
    check_origin(request)
    key = None if file else video_id(url)
    folder = new_folder()
    if file:
        with (folder / "upload").open("wb") as dest:
            shutil.copyfileobj(file.file, dest)
    title = file.filename if file else url
    return enqueue(
        "download",
        folder,
        title,
        (["取得"] if key else []) + ["変換"],
        prepare_video,
        key,
        title,
    )


@app.post("/videos/{video}/analyze")
def start_analysis(video: str, request: Request, subtitles: bool = Form(False)):
    check_origin(request)
    if not re.fullmatch("[a-f0-9]{32}", video):
        raise HTTPException(404, "動画が見つかりません")
    source = DATA / video
    meta = video_meta(source)
    if not meta or "video" in meta:
        raise HTTPException(404, "保存済みの動画を選択してください。")
    steps = ["動作解析"] + (["自動字幕"] if subtitles else []) + ["保存"]
    return enqueue(
        "analysis",
        new_folder(),
        meta["title"],
        steps,
        analyze_video,
        source / "source.mp4",
        dict(**meta, video=video),
        subtitles,
    )


@app.get("/jobs/{job}")
def status(job: str):
    state = jobs.get(job)
    if not state:
        if re.fullmatch("[a-f0-9]{32}", job) and (DATA / job / "info.js").is_file():
            return {"done": True, "kind": "analysis", "message": "解析完了"}
        if re.fullmatch("[a-f0-9]{32}", job) and (DATA / job / "video.json").is_file():
            return {"done": True, "kind": "download", "message": "保存完了"}
        return {"error": "処理状態が見つかりません"}
    result = state.copy()
    result["elapsed"] = int(result.pop("end", time.monotonic()) - result.pop("start"))
    if state["step"] == -1:
        ahead = 0
        for identity, other in list(jobs.items()):
            if identity == job:
                break
            if other["kind"] == state["kind"] and "end" not in other:
                ahead += 1
        label = "保存待ち" if state["kind"] == "download" else "解析待ち"
        result["message"] = f"{label} · 前に {ahead} 件"
    return result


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
