const cues = info.rows;
const get = (id) => document.getElementById(id);
const video = get("video");
const list = get("list");
const clock = (seconds) =>
	new Date(Math.floor(seconds) * 1000)
		.toISOString()
		.slice(seconds >= 3600 ? 11 : 14, 19);

function evaluate(index) {
	const [, type, , reason, topic, position] = cues[index];
	const previous = topic
		? cues.slice(0, index).findLastIndex((c) => c[4] === topic)
		: -1;
	if (previous >= 0) {
		return position === cues[previous][5]
			? ["前の発言と一貫", "match", reason, previous]
			: [
					"不一致の可能性",
					"check",
					"同じ論点で立場が変わっています。前後の文脈を確認してください。",
					previous,
				];
	}
	if (["過去の比較", "一般論", "伝聞"].includes(type))
		return ["要裏付け", "check", reason];
	return [type === "助言" ? "判定対象外" : "判定不能", "", reason];
}

function jump(index) {
	video.currentTime = cues[index][0];
	sync();
}

cues.forEach(([start, , text], index) => {
	const button = document.createElement("button");
	const time = document.createElement("time");
	time.textContent = clock(start);
	button.append(time, text);
	button.onclick = () => jump(index);
	list.append(button);
});

let active = -1;
function sync() {
	const index = cues.findLastIndex((c) => c[0] <= video.currentTime);
	if (index === active || index < 0) return;
	if (active >= 0) list.children[active].removeAttribute("aria-current");
	active = index;
	const row = list.children[index];
	row.setAttribute("aria-current", "true");
	list.scrollTop +=
		row.getBoundingClientRect().top -
		list.getBoundingClientRect().top -
		list.clientHeight / 3;
	const [start, type, text] = cues[index];
	const [label, style, reason, previous] = evaluate(index);
	get("count").textContent = `${index + 1} / ${cues.length}`;
	get("range").textContent =
		`${clock(start)} – ${clock(cues[index + 1]?.[0] ?? info.duration)}`;
	get("type").textContent = type;
	get("status").textContent = label;
	get("status").className = style;
	get("summary").textContent = text;
	get("reason").textContent = reason;
	const back = get("back");
	back.hidden = previous === undefined;
	if (!back.hidden) {
		back.textContent = `↶ ${clock(cues[previous][0])} の発言を聞き直す`;
		back.onclick = () => jump(previous);
	}
}
video.addEventListener("timeupdate", sync);
video.addEventListener("seeked", sync);
video.addEventListener("error", () => {
	get("summary").textContent =
		"動画を開けません。data/source.mp4 を確認してください。";
});
sync();
const stamp = (seconds) => new Date(seconds * 1000).toISOString().slice(11, 23);
const blocks = cues.map(([start, , text], i) =>
	[
		`${stamp(start)} --> ${stamp(cues[i + 1]?.[0] ?? info.duration)}`,
		text,
	].join("\n"),
);
const track = video.querySelector("track");
track.src = URL.createObjectURL(
	new Blob(["WEBVTT\n\n", blocks.join("\n\n"), "\n"], { type: "text/vtt" }),
);
track.track.mode = "hidden";
