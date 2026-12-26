"""Capture synthetic samples through real Breeze HTTP; never opens mic/Chat or writes voices."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import time
import wave

import numpy as np
from breeze_client import stream_speech_pcm, list_voices, validate_preset_voice
from relay_bridge import proto_relay

SAMPLES = {
    "short": "春天到了，今天适合出门走走。",
    "poem": "两个黄鹂鸣翠柳，一行白鹭上青天。窗含西岭千秋雪，门泊东吴万里船。",
    "numbers": "上午九点十分出发，沿河走三点五公里，在第二座桥前停一下。请带上水和雨伞；到达以后，记得先休息十分钟。",
}


def metrics(pcm):
    samples = np.frombuffer(pcm, dtype="<i2").astype(float) / 32768
    frames = len(samples) // 480
    rms = np.sqrt(np.mean(samples[:frames * 480].reshape(-1, 480) ** 2, axis=1))
    intervals = []
    start = None
    for i, quiet in enumerate([*(rms < 0.004), False]):
        if quiet and start is None:
            start = i
        elif not quiet and start is not None:
            if i - start >= 6:
                intervals.append([round(start * .02, 2), round(i * .02, 2)])
            start = None
    return {"seconds": len(samples) / 24000, "silence_rms_lt_0.004_ge_120ms": intervals,
            "first_half_rms_windows_active": int(sum(rms[:frames // 2] >= .004)),
            "second_half_rms_windows_active": int(sum(rms[frames // 2:] >= .004)),
            "sha256": hashlib.sha256(pcm).hexdigest()}


def replay_on_audio_context(output, baseline):
    """Replay captured arrival times and exact PCM into both actual Chromium schedulers."""
    from playwright.sync_api import sync_playwright
    captures = json.loads((output / "capture.json").read_text(encoding="utf-8"))
    tests = []
    for name in SAMPLES:
        for variant, model in (("B_v5_serial", "v5"), ("B_v5_serial", "candidate"), ("C_same_params_whole", "candidate")):
            key = f"{name}_{variant}"
            with wave.open(str(output / (key + ".wav")), "rb") as w:
                raw = w.readframes(w.getnframes())
            tests.append({"name": f"{key}/{model}", "model": model,
                          "pcm": base64.b64encode(raw).decode("ascii"),
                          "arrivals": captures[key]["arrivals_s_and_bytes"]})
    files = {"/v5.js": baseline.read_text(encoding="utf-8"),
             "/candidate.js": Path(__file__).with_name("web").joinpath("audio-player.js").read_text(encoding="utf-8")}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="msedge", args=["--autoplay-policy=no-user-gesture-required"])
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.route("http://127.0.0.1:18991/**", lambda route: route.fulfill(
            body=files.get("/" + route.request.url.rsplit("/", 1)[-1], "<!doctype html><title>PCM playback probe</title>"),
            content_type="text/javascript" if route.request.url.endswith(".js") else "text/html"))
        page.goto("http://127.0.0.1:18991/")
        result = page.evaluate(r"""async tests => {
            const mods = { v5: await import('/v5.js'), candidate: await import('/candidate.js') };
            const byContext = new Map();
            const make = AudioContext.prototype.createBufferSource;
            AudioContext.prototype.createBufferSource = function () {
                const node = make.call(this);
                const start = node.start;
                node.start = (dest, ...args) => {
                    const events = byContext.get(this) || [];
                    events.push([dest, node.buffer.duration, node.playbackRate.value, this.currentTime, performance.now()]);
                    byContext.set(this, events);
                    return start.call(node, dest, ...args);
                };
                return node;
            };
            const sleep = ms => new Promise(ok => setTimeout(ok, Math.max(0, ms)));
            function frame(pcm, from, len, seq, generation=7) {
                const b = new Uint8Array(len+10);
                const header = new DataView(b.buffer);
                header.setUint32(0, generation); header.setUint32(4, seq); header.setUint8(8, 2);
                b.set(pcm.subarray(from, from+len), 10);
                return b.buffer;
            }
            const replay = async t => {
                const player = mods[t.model].createPcmAudioPlayer();
                // Identify contexts from AudioNode scheduling; production player stays unmodified.
                const AC = window.AudioContext;
                let ctx;
                window.AudioContext = class extends AC { constructor(opts) { super(opts); ctx=this; } };
                player.unlock(); window.AudioContext = AC;
                player.setActiveGeneration(7);
                const pcm = Uint8Array.from(atob(t.pcm), c=>c.charCodeAt(0));
                let from=0, seq=0;
                const t0=performance.now();
                for (const [sec,n] of t.arrivals) {
                    const left=t0+sec*1000-performance.now();
                    if (left>0) await sleep(left);
                    player.enqueuePcmFrame(frame(pcm,from,n,++seq)); from+=n;
                }
                player.markStreamEnded(7);
                const events=byContext.get(ctx) || [];
                const gaps=events.slice(1).map((e,i)=> Math.max(0,(e[0]-events[i][0]-events[i][1])*1000)).filter(x=>x>1);
                const total=events.reduce((a,e)=>a+e[1],0);
                await ctx.close();
                return {name:t.name, destinations:events.map(e=>[e[0],e[1]]), started_nodes: events.length, first_scheduled_relative_ms: events[0][4]-t0,
                        onset_audiocontext_s: events[0][0], gaps_ms:gaps, total_gap_ms:gaps.reduce((a,g)=>a+g,0),
                        audio_s:total, input_s:pcm.length / 48000, unity_rate:events.every(e=>e[2]===1),
                        underruns:player.getStats().underrunCount ?? null};
            };
            const res=[];
            for (const t of tests) res.push(await replay(t));
            const player=mods.candidate.createPcmAudioPlayer();
            player.setActiveGeneration(7);
            player.enqueuePcmFrame(frame(new Uint8Array(3840),0,3840,1));
            const before=player.getStats();
            player.stop(8);
            const stale=player.enqueuePcmFrame(frame(new Uint8Array(3840),0,3840,2));
            player.markStreamEnded(7);
            const after=player.getStats();
            return {res, cancel_ok:before.pendingSamples===1920 && before.activeNodeCount===0 &&
                after.pendingSamples===0 && after.activeNodeCount===0 && stale===false};
        }""", tests)
        browser.close()
    assert not errors and result["cancel_ok"], (errors, result)
    for item in result["res"]:
        print(f"{item['name']}: {item['total_gap_ms']:.1f}ms gap; {item['first_scheduled_relative_ms']:.0f}ms first schedule; {item['started_nodes']} buffers")
        assert abs(item["audio_s"] - item["input_s"]) < .001 and item["unity_rate"], item
        if "/candidate" in item["name"]:
            assert item["total_gap_ms"] < 10, item
        if item["name"].startswith("numbers_"):
            capture, model = item["name"].split("/")
            with wave.open(str(output / (capture + ".wav")), "rb") as source:
                pcm = source.readframes(source.getnframes())
            prev_end = item["destinations"][0][0]
            offset = 0
            with wave.open(str(output / (capture + "_" + model + "_timeline.wav")), "wb") as f:
                f.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                for start, duration in item["destinations"]:
                    gap = max(0, round((start - prev_end) * 24000))
                    n = round(duration * 24000) * 2
                    f.writeframes(b"\x00\x00" * gap + pcm[offset:offset + n])
                    offset += n
                    prev_end = start + duration
                assert offset == len(pcm)
    result["console_errors"] = errors
    (output / "audiocontext.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--replay-baseline", type=Path, help="Replay existing capture against the supplied v5 audio-player.js and current candidate")
    args = parser.parse_args()
    if args.replay_baseline:
        replay_on_audio_context(args.output, args.replay_baseline)
        return
    args.output.mkdir(parents=True, exist_ok=True)
    path = Path(__file__).with_name("presets.json")
    before = path.read_bytes()
    snapshot = json.loads(before)
    preset = next(p for p in snapshot["presets"] if p["id"] == snapshot["active_id"])
    voice = str(preset.get("voice_id") or "").strip()
    assert voice and validate_preset_voice(preset, voices_res=list_voices())["valid"]
    web_defaults = {"voice_id": voice, "seed": 42, "cfg_scale": 1, "instruction": "Speak clearly and naturally."}
    report = {}
    for name, text in SAMPLES.items():
        for label, params, pieces in (("A_web_params", web_defaults, [text]),
                                      ("B_v5_serial", preset, list(proto_relay.sentences(text))),
                                      ("C_same_params_whole", preset, [text])):
            # Same HTTP route for A/B/C; only known non-sensitive synthetic text is submitted.
            t0 = time.perf_counter()
            all_pcm = bytearray()
            chunks, requests = [], []
            for piece in pieces:
                start = time.perf_counter() - t0
                entry = {"chars": len(piece), "client_request_start_s": round(start, 4), "bytes": 0}
                for block in stream_speech_pcm(piece, params, skip_voice_check=True):
                    at = time.perf_counter() - t0
                    if not entry["bytes"]:
                        entry["first_pcm_since_request_s"] = round(at - start, 4)
                    entry["bytes"] += len(block)
                    chunks.append([round(at, 4), len(block)])
                    all_pcm.extend(block)
                entry["end_s"] = round(time.perf_counter() - t0, 4)
                entry["audio_seconds"] = round(entry["bytes"] / 48000, 4)
                entry["audio_seconds_per_wall_second"] = round(entry["audio_seconds"] / (entry["end_s"] - start), 3)
                requests.append(entry)
            key = f"{name}_{label}"
            with wave.open(str(args.output / (key + ".wav")), "wb") as w:
                w.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                w.writeframes(bytes(all_pcm))
            report[key] = {"text": text, "requests": requests, "arrivals_s_and_bytes": chunks,
                           "pcm": metrics(all_pcm)}
            print(f"{key}: {len(requests)} requests; first PCM {chunks[0][0]:.3f}s; audio {len(all_pcm)/48000:.2f}s; capture {requests[-1]['end_s']:.2f}s", flush=True)
            (args.output / "capture.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert path.read_bytes() == before


if __name__ == "__main__":
    main()
