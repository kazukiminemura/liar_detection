from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException as HTTPClientError
import json
import multiprocessing as mp
import os
from pathlib import Path
import sys
from threading import Lock
import psutil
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


def configure_cuda():
    if os.name == "nt":
        root = Path(sys.prefix) / "Lib/site-packages/nvidia"
        paths = [str(p) for p in root.glob("*/bin")]
        os.environ["PATH"] = os.pathsep.join([*paths, os.environ["PATH"]])
        return [os.add_dll_directory(p) for p in paths]
    return []


def transcribe(path, duration, report, gpu):
    dlls = configure_cuda() if gpu else []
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
    model = WhisperModel(
        "small",
        device="cuda" if gpu else "cpu",
        compute_type="float16" if gpu else "int8",
    )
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
    for handle in dlls:
        handle.close()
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


lock = Lock()
futures = {}


def enqueue(kind, folder, title, steps, task, *args):
    job = folder.name
    with lock:
        jobs[job] = dict(
            kind=kind,
            title=title,
            steps=steps,
            step=-1,
            start=time.monotonic(),
            cancellable=True,
        )
        futures[job] = pools[kind].submit(run_job, folder, task, args)
    return {"job": job}


def worker(pipe, folder, task, args):
    def report(
        message, current=None, total=None, *, step=None, media=False, device=None
    ):
        percent = (
            min(99.9, max(0, round(100 * current / total, 1)))
            if total and current is not None
            else None
        )
        update = dict(
            message=message,
            percent=percent,
            position=[current, total] if media else None,
        )
        if step is not None:
            update["step"] = step
        if device:
            update["device"] = device
        pipe.send(update)

    try:
        task(folder, report, *args)
    finally:
        pipe.close()


def stop_worker(process):
    # This process belongs exclusively to one job, including any ffmpeg children.
    if process.is_alive():
        try:
            children = psutil.Process(process.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            children = []
        process.terminate()
        for child in children:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
        process.join()


def cancel_finished(folder):
    job = folder.name
    # Only remove our own staging files. A hard link here never owns the source.
    for item in folder.iterdir():
        if item.is_file() and (
            item.name in {"upload", "source.mp4", "motion.js", "info.tmp", "video.tmp"}
            or item.name.startswith("input.")
        ):
            try:
                item.unlink()
            except OSError as exc:
                print(exc)
    (folder / "cancelled").touch()
    jobs[job] = {
        **jobs[job],
        "cancelled": True,
        "cancelling": False,
        "cancellable": False,
        "message": "キャンセル済み",
        "end": time.monotonic(),
        "percent": None,
        "position": None,
    }
    futures.pop(job, None)


def run_job(folder, task, args):
    job = folder.name
    context = mp.get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=worker, args=(writer, folder, task, args))
    try:
        with lock:
            if jobs[job].get("cancelling"):
                return
            jobs[job] = {**jobs[job], "step": 0, "message": "処理を準備中"}
        process.start()
        writer.close()
        while not jobs[job].get("cancelling"):
            if reader.poll(0.15):
                try:
                    update = reader.recv()
                except EOFError:
                    break
                with lock:
                    if not jobs[job].get("cancelling"):
                        jobs[job] = {**jobs[job], **update}
            elif not process.is_alive():
                break
        if jobs[job].get("cancelling"):
            return
        process.join()
        if process.exitcode != 0:
            raise RuntimeError(f"Worker exited with {process.exitcode}")
        with lock:
            if jobs[job].get("cancelling"):
                return
            download = jobs[job]["kind"] == "download"
            temp, final = (
                ("video.tmp", "video.json") if download else ("info.tmp", "info.js")
            )
            (folder / temp).replace(folder / final)
            jobs[job] = {
                **jobs[job],
                "done": True,
                "cancellable": False,
                "percent": 100,
                "message": "保存完了" if download else "解析完了",
                "end": time.monotonic(),
            }
    except Exception as exc:
        print(exc)
        with lock:
            state = jobs[job]
            stage = state["steps"][max(0, state["step"])]
            jobs[job] = {
                **state,
                "cancellable": False,
                "error": stage + "に失敗しました。動画と空き容量を確認してください。",
                "end": time.monotonic(),
            }
    finally:
        if process.pid is not None:
            stop_worker(process)
        reader.close()
        writer.close()
        process.close()
        with lock:
            futures.pop(job, None)
            if jobs[job].get("cancelling"):
                cancel_finished(folder)


@app.post("/jobs/{job}/cancel")
def cancel(job: str, request: Request):
    check_origin(request)
    with lock:
        state = jobs.get(job)
        if not state:
            raise HTTPException(404, "この処理は個別停止に対応していません。")
        if state.get("cancelled") or state.get("cancelling"):
            return {"accepted": True}
        if "end" in state:
            raise HTTPException(409, "すでに終了しています。")
        jobs[job] = {
            **state,
            "cancellable": False,
            "cancelling": True,
            "message": "キャンセル中",
        }
        if futures[job].cancel():
            cancel_finished(DATA / job)
    return {"accepted": True}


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


def analyze_video(folder, report, source, meta, subtitles, use_gpu):
    target = folder / "source.mp4"
    try:
        target.hardlink_to(source)
    except OSError:
        shutil.copyfile(source, target)
    devices = {}
    for gpu in [True, False] if use_gpu else [False]:
        device = (
            "GPU · MediaPipe" if gpu else ("CPU · GPU利用不可" if use_gpu else "CPU")
        )
        report("顔・手・姿勢のモデルを準備中", step=0, device=device)
        try:
            duration = analyze(
                folder,
                lambda current, total: report(
                    "顔・手・姿勢を解析中", current, total, media=True
                ),
                gpu=gpu,
            )
            devices["motion"] = device
            break
        except RuntimeError as exc:
            if not gpu:
                raise
            print("MediaPipe GPU unavailable", exc)
    rows = []
    if subtitles:
        for gpu in [True, False] if use_gpu else [False]:
            device = (
                "GPU · CUDA" if gpu else ("CPU · GPU利用不可" if use_gpu else "CPU")
            )
            report("音声を抽出中", step=1, device=device)
            try:
                rows = transcribe(target, duration, report, gpu)
                devices["speech"] = device
                break
            except Exception as exc:
                print("Transcription failed", exc)
                if isinstance(exc, subprocess.CalledProcessError):
                    break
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
    result = dict(**meta, duration=duration, rows=rows, devices=devices)
    temp = folder / "info.tmp"
    temp.write_text("const info=" + json.dumps(result) + ";", encoding="utf8")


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


def read_previous(job):
    """The earlier worker owns its in-memory queue until those jobs finish."""
    connection = HTTPConnection("127.0.0.1", 8769, timeout=1)
    try:
        connection.request("GET", f"/jobs/{job}")
        response = connection.getresponse()
        if response.status == 200:
            state = json.loads(response.read(8192))
            if isinstance(state, dict) and (
                "message" in state or "done" in state or "error" in state
            ):
                return state
    except (OSError, ValueError, HTTPClientError):
        pass
    finally:
        connection.close()
    return None


def previous_queue():
    if not DATA.is_dir():
        return []
    folders = sorted(
        (
            folder
            for folder in DATA.iterdir()
            if re.fullmatch("[a-f0-9]{32}", folder.name)
            and not (folder / "info.js").exists()
            and not (folder / "video.json").exists()
        ),
        key=lambda folder: folder.stat().st_ctime,
    )
    pending = []
    for folder in folders:
        state = read_previous(folder.name)
        if (
            state
            and "message" in state
            and not state.get("done")
            and not state.get("error")
        ):
            pending.append(folder.name)
    return pending


previous = previous_queue() if mp.current_process().name == "MainProcess" else []


def previous_status(job):
    state = read_previous(job)
    if not state:
        raise HTTPException(503, "以前の処理に接続できません")
    index = previous.index(job)
    created = (DATA / job).stat().st_ctime
    if state.get("message") == "解析待ち":
        ahead = 0
        for earlier in previous[:index]:
            other = read_previous(earlier)
            if other and not other.get("done") and not other.get("error"):
                ahead += 1
        state["message"] = f"解析待ち · 前に {ahead} 件"
        state["step"] = -1
    return {
        **state,
        "previous": True,
        "title": f"引き継いだ動画 {index + 1} · {time.strftime('%H:%M', time.localtime(created))} 受付",
        "elapsed": int(time.time() - created),
        "kind": "analysis",
    }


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
    active = [job for job in previous if not (DATA / job / "info.js").is_file()]
    active.extend(job for job, state in list(jobs.items()) if "end" not in state)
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
def start_analysis(
    video: str, request: Request, subtitles: bool = Form(False), gpu: bool = Form(True)
):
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
        gpu,
    )


@app.get("/jobs/{job}")
def status(job: str):
    state = jobs.get(job)
    if not state:
        if re.fullmatch("[a-f0-9]{32}", job) and (DATA / job / "cancelled").is_file():
            return {"cancelled": True, "message": "キャンセル済み"}
        if re.fullmatch("[a-f0-9]{32}", job) and (DATA / job / "info.js").is_file():
            return {"done": True, "kind": "analysis", "message": "解析完了"}
        if re.fullmatch("[a-f0-9]{32}", job) and (DATA / job / "video.json").is_file():
            return {"done": True, "kind": "download", "message": "保存完了"}
        if job in previous:
            return previous_status(job)
        return {"error": "処理状態が見つかりません"}
    result = state.copy()
    result["elapsed"] = int(result.pop("end", time.monotonic()) - result.pop("start"))
    if state["step"] == -1 and "end" not in state and not state.get("cancelling"):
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
