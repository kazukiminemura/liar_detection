const el = (id) => document.getElementById(id);
const form = el("importer");
const file = el("file");
const field = form.elements.url;
const progress = el("progress");
file.onchange = () => {
	field.value = "";
	submit.textContent = file.files.length ? "取り込む" : "ダウンロード";
	field.required = !file.files.length;
	field.placeholder = file.files[0]?.name ?? "YouTube の動画URLを貼り付け";
};
field.oninput = () => {
	file.value = "";
	submit.textContent = "ダウンロード";
	field.required = true;
	field.placeholder = "YouTube の動画URLを貼り付け";
};
const submit = form.querySelector("button");
const params = new URLSearchParams(location.search);
const monitored = params
	.getAll("job")
	.filter((id) => /^[a-f0-9]{32}$/.test(id));
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function createCard(name) {
	const card = el("job-card").content.firstElementChild.cloneNode(true);
	card.querySelector(".job-name").textContent = name;
	el("jobs").append(card);
	return card;
}

function mediaTime(seconds) {
	return [Math.floor(seconds / 60), Math.floor(seconds % 60)]
		.map((n) => String(n).padStart(2, "0"))
		.join(":");
}

function renderJob(card, state) {
	const bar = card.querySelector("progress");
	const legacy = state.message?.match(/^(.*?)\s*(\d+)%$/);
	const percent = state.done
		? 100
		: (state.percent ?? (legacy ? Number(legacy[2]) : null));
	const step = state.step ?? -1;
	const steps = state.steps ?? [];
	const prefix =
		step >= 0 && !state.done ? `${step + 1} / ${steps.length}　` : "";
	const message = state.error ?? legacy?.[1] ?? state.message ?? "解析完了";
	const label = card.querySelector(".job-message");
	if (label.textContent !== prefix + message)
		label.textContent = prefix + message;
	card.classList.toggle("failed", Boolean(state.error));
	const waiting = state.step === -1 || message.includes("解析待ち");
	const stopped = state.cancelled || state.cancelling;
	bar.hidden = Boolean(state.error) || waiting || stopped;
	card.querySelector(".cancel").hidden = !state.cancellable;
	const note = card.querySelector(".job-note");
	if (state.error || state.done || stopped) note.textContent = "";
	else if (waiting)
		note.textContent = "前の処理が終わると自動で始まります。再送は不要です。";
	else if (state.position)
		note.textContent = `解析済み ${mediaTime(state.position[0])} / ${mediaTime(state.position[1])}`;
	else if (legacy) note.textContent = "この動画は1%ごとに進捗が更新されます。";
	else note.textContent = "";
	if (state.device && !stopped)
		note.textContent = [state.device, note.textContent]
			.filter(Boolean)
			.join("　");
	if (state.previous) note.textContent += " 旧版のため個別停止できません。";
	if (percent === null) bar.removeAttribute("value");
	else bar.value = percent;
	card.querySelector(".percent").textContent =
		percent === null || state.error || stopped ? "" : `${percent}%`;
	if (state.elapsed != null) {
		const seconds = state.elapsed;
		card.querySelector(".elapsed").textContent =
			`経過 ${Math.floor(seconds / 60)}分 ${String(seconds % 60).padStart(2, "0")}秒`;
	}
	const strip = card.querySelector(".steps");
	strip.replaceChildren(
		...(stopped ? [] : steps).map((title, index) => {
			const item = document.createElement("li");
			const done = index < step || state.done;
			item.textContent = (done ? "✓ " : "") + title;
			if (done) item.className = "passed";
			else if (index === step) item.setAttribute("aria-current", "step");
			return item;
		}),
	);
}

async function monitor(id, card) {
	const cancel = card.querySelector(".cancel");
	const notice = card.querySelector(".cancel-notice");
	cancel.onclick = async () => {
		cancel.disabled = true;
		notice.textContent = "キャンセルを依頼しています…";
		try {
			const response = await fetch(`/jobs/${id}/cancel`, {
				method: "POST",
				signal: AbortSignal.timeout(10000),
			});
			if (!response.ok) throw new Error();
			notice.textContent = "";
		} catch {
			notice.textContent =
				"キャンセルできませんでした。状態を確認してください。";
			cancel.disabled = false;
		}
	};
	let failures = 0;
	while (true) {
		let job;
		try {
			const response = await fetch(`/jobs/${id}`, {
				cache: "no-store",
				signal: AbortSignal.timeout(10000),
			});
			if (!response.ok) throw new Error();
			job = await response.json();
			failures = 0;
		} catch {
			card.querySelector(".job-message").textContent =
				"接続が途切れました。進捗を再取得しています…";
			await pause(Math.min(15000, 2000 * ++failures));
			continue;
		}
		if (job.title) card.querySelector(".job-name").textContent = job.title;
		renderJob(card, job);
		if (job.cancelled || job.done || job.error) notice.textContent = "";
		if (job.cancelled) return;
		if (job.done) {
			const link = card.querySelector("a");
			if (job.kind === "download") {
				link.href = `/media/${id}/source.mp4`;
				link.textContent = "保存した動画を確認 ↗";
				link.target = "_blank";
			} else link.href = `?id=${id}`;
			link.hidden = false;
			if (!el("importer").hidden)
				await refreshLibrary(job.kind === "download" ? id : null);
			return;
		}
		if (job.error) return;
		await pause(1000);
	}
}

const saved = el("saved");
const analysis = el("analysis");
const analyzeButton = analysis.querySelector("button");
const watching = new Set();

function watch(id, card) {
	if (watching.has(id)) return;
	watching.add(id);
	monitor(id, card ?? createCard(`処理 ${watching.size}`));
}

function selectVideo() {
	const result = saved.selectedOptions[0]?.dataset.result;
	analyzeButton.disabled = !saved.value;
	el("library-links").hidden = !saved.value;
	el("preview").href = `/media/${saved.value}/source.mp4`;
	el("latest").hidden = !result;
	if (result) el("latest").href = `?id=${result}`;
}
saved.onchange = selectVideo;

async function refreshLibrary(preferred) {
	try {
		const response = await fetch("/videos", { cache: "no-store" });
		if (response.status === 404) {
			form.hidden = true;
			analysis.hidden = true;
			el("legacy").hidden = false;
			el("legacy").querySelector("a").textContent =
				"実行中の動画と待ち順をまとめて見る ↗";
			return;
		}
		if (!response.ok) throw new Error();
		const { videos, active } = await response.json();
		const previous = preferred ?? saved.value;
		saved.replaceChildren(
			...videos.map((item) => {
				const date = new Date(item.saved * 1000).toLocaleString("ja-JP");
				const option = new Option(`${item.title}  ·  ${date}`, item.id);
				if (item.result) option.dataset.result = item.result;
				return option;
			}),
		);
		if (!videos.length)
			saved.add(new Option("動画を保存するとここに表示されます", ""));
		if (videos.some((item) => item.id === previous)) saved.value = previous;
		selectVideo();
		submit.disabled = false;
		for (const id of active) watch(id);
	} catch {
		progress.textContent =
			"保存済み動画の一覧を取得できません。再読み込みしてください。";
	}
}

async function enqueue(url, data, name, button) {
	button.disabled = true;
	progress.textContent = "";
	const card = createCard(name);
	renderJob(card, { message: "処理を受け付けています…" });
	try {
		const response = await fetch(url, { method: "POST", body: data });
		const result = await response.json();
		if (!response.ok) throw new Error(result.detail);
		const search = new URLSearchParams(location.search);
		search.delete("job");
		search.append("job", result.job);
		history.replaceState(null, "", `?${search}`);
		watch(result.job, card);
	} catch (error) {
		renderJob(card, { error: error.message });
	} finally {
		button.disabled = false;
	}
}

form.onsubmit = (event) => {
	event.preventDefault();
	const data = new FormData(form);
	if (file.files[0]) data.set("file", file.files[0]);
	enqueue("/videos", data, file.files[0]?.name ?? field.value, submit);
};
analysis.onsubmit = (event) => {
	event.preventDefault();
	if (saved.value)
		enqueue(
			`/videos/${saved.value}/analyze`,
			new FormData(analysis),
			saved.selectedOptions[0].text,
			analyzeButton,
		);
};
for (const id of monitored) watch(id);
refreshLibrary();
function loadScript(url) {
	return new Promise((resolve, reject) => {
		const script = document.createElement("script");
		script.src = url;
		script.onload = resolve;
		script.onerror = reject;
		document.body.append(script);
	});
}
async function openVideo() {
	const id = new URLSearchParams(location.search).get("id");
	const custom = /^[a-f0-9]{32}$/.test(id);
	const root = custom ? `media/${id}/` : "data/";
	await loadScript(custom ? `${root}info.js` : "example.js");
	document.querySelector("h1").textContent = info.title;
	if (info.devices) {
		el("devices").hidden = false;
		el("devices").textContent = [
			`映像　${info.devices.motion}`,
			info.devices.speech && `音声　${info.devices.speech}`,
		]
			.filter(Boolean)
			.join("　／　");
	}
	if (info.key) {
		const link = document.querySelector(".title a");
		link.href = `https://www.youtube.com/watch?v=${info.key}`;
		link.hidden = false;
	}
	if (custom)
		document.querySelector("aside h2").textContent = info.rows.some(
			(row) => row[1] === "自動字幕",
		)
			? "自動字幕"
			: "再生位置";
	await loadScript(`${root}motion.js`);
	el("video").src = `${root}source.mp4`;
	await loadScript("app.js");
	drawMotion(motion);
}
openVideo().catch(() => {
	progress.textContent =
		"解析データを読み込めません。上の欄から動画を解析してください。";
});

function drawMotion({ size, frames }) {
	const player = el("video");
	const canvas = el("overlay");
	const ctx = canvas.getContext("2d");
	const [w, h] = size;
	canvas.width = w * 2;
	canvas.height = h * 2;
	ctx.scale(2, 2);
	ctx.lineWidth = Math.max(w, h) / 285;
	ctx.lineJoin = "round";
	ctx.lineCap = "round";
	ctx.shadowColor = "#102020";
	ctx.shadowBlur = 3;
	const line = (points, color) => {
		if (!points.length) return;
		ctx.beginPath();
		ctx.strokeStyle = color;
		for (const [x, y] of points) ctx.lineTo(x, y);
		ctx.stroke();
	};
	const dot = ([x, y]) => {
		ctx.beginPath();
		ctx.arc(x, y, ctx.lineWidth * 1.7, 0, Math.PI * 2);
		ctx.strokeStyle = "#67edff";
		ctx.stroke();
	};
	function render(seconds) {
		const i = Math.max(
			0,
			Math.min(
				frames.length - 1,
				Math.round(
					(seconds * 1000 * (frames.length - 1)) / (frames.at(-1).t || 1),
				),
			),
		);
		const frame = frames[i] ?? frames[0];
		const { face: f, hands, shoulders } = frame;
		ctx.clearRect(0, 0, w, h);
		if (f) {
			line(f.lips, "#64ffc4");
			for (const eye of f.iris) dot(eye);
		}
		const shoulderVisible =
			f &&
			Math.abs(f.lips[0][0] - f.lips[10][0]) < w * 0.15 &&
			shoulders.length > 0;
		if (shoulderVisible) line(shoulders, "#ffe08b");
		for (const hand of hands) {
			for (const finger of [
				[0, 1, 2, 3, 4],
				[0, 5, 6, 7, 8],
				[5, 9, 10, 11, 12],
				[9, 13, 14, 15, 16],
				[13, 17, 18, 19, 20],
				[17, 0],
			])
				line(
					finger.map((n) => hand[n]),
					"#ffcb72",
				);
		}
		const old = frames[i - 3]?.hands ?? [];
		const shifts = hands.map((hand) =>
			Math.min(
				...old.map(
					(prev) =>
						Math.hypot(hand[9][0] - prev[9][0], hand[9][1] - prev[9][1]) / w,
				),
			),
		);
		const travel = Math.max(...shifts);
		el("hand").textContent =
			travel < 0.5 && travel >= 0
				? `${(travel * 100).toFixed(1)} %`
				: hands.length
					? "検出"
					: "—";
		el("mouth").textContent = f ? `${f.mouth} %` : "—";
		el("gaze").textContent = f?.closed
			? "閉じ気味"
			: f?.gaze == null
				? "—"
				: f.gaze > 56
					? "右寄り"
					: f.gaze < 44
						? "左寄り"
						: "中央付近";
		el("yaw").textContent = f
			? Math.abs(f.yaw) < 7
				? "正面"
				: `${(f.yaw > 0 ? "右 " : "左 ") + Math.abs(f.yaw)}°`
			: "—";
		el("body").textContent = [
			f ? "顔" : "顔なし",
			shoulderVisible ? "両肩" : "",
			hands.length ? `手 × ${hands.length}` : "",
		]
			.filter(Boolean)
			.join("  /  ");
	}
	function next(_, meta) {
		render(meta.mediaTime);
		player.requestVideoFrameCallback(next);
	}
	if (player.requestVideoFrameCallback) player.requestVideoFrameCallback(next);
	else player.addEventListener("timeupdate", () => render(player.currentTime));
	player.addEventListener("seeked", () => render(player.currentTime));
	el("show").onchange = (event) => {
		canvas.hidden = !event.target.checked;
	};
	el("speed").onchange = (event) => {
		player.playbackRate = Number(event.target.value);
	};
	render(player.currentTime);
}
