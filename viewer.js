const el = (id) => document.getElementById(id);
const form = el("importer");
const file = el("file");
const field = form.elements.url;
const progress = el("progress");
file.onchange = () => {
	field.value = "";
	field.required = !file.files.length;
	field.placeholder = file.files[0]?.name ?? "YouTube の動画URLを貼り付け";
};
field.oninput = () => {
	file.value = "";
	field.required = true;
	field.placeholder = "YouTube の動画URLを貼り付け";
};
form.onsubmit = async (event) => {
	event.preventDefault();
	const data = new FormData(form);
	if (file.files[0]) data.set("file", file.files[0]);
	const submit = form.querySelector("button");
	submit.disabled = true;
	progress.textContent = "動画を読み込み中…";
	try {
		const response = await fetch("/jobs", { method: "POST", body: data });
		const result = await response.json();
		if (!response.ok) throw new Error(result.detail);
		for (;;) {
			const job = await (await fetch(`/jobs/${result.job}`)).json();
			if (job.error) throw new Error(job.error);
			if (job.done) {
				location.search = `?id=${result.job}`;
				return;
			}
			progress.textContent = job.message;
			await new Promise((resolve) => setTimeout(resolve, 1200));
		}
	} catch (error) {
		progress.textContent = error.message;
		submit.disabled = false;
	}
};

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
