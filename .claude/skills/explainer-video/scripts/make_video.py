#!/usr/bin/env python3
"""台本JSONから、Gemini TTSのナレーション付き解説動画(MP4)と字幕(SRT)を作る。

  make_video.py script.json -o out/            本番（Gemini APIを呼ぶ）
  make_video.py script.json -o out/ --preview  無音の下見（APIを呼ばない・無料）

必要なもの: Python 3.10+ / ffmpeg / Chrome か Chromium。追加のPythonパッケージは不要。
"""
import argparse, array, base64, difflib, hashlib, html, io, json, os, re, shutil
import subprocess, sys, tempfile, time, urllib.error, urllib.request, wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

API = "https://generativelanguage.googleapis.com/v1beta/interactions"
MODEL = "gemini-3.8-flash-tts"
CHECK = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"
RATE, FPS, W, H = 24000, 30, 1920, 1080
MAX_CHARS = 300          # 長文は途中で声が変わる報告があるため、1セリフを短く保つ
LINE_GAP, SCENE_GAP = 0.35, 0.8
BATCH_FROM = 60          # 新しく作るセリフがこれより多ければ、まとめて合成する（1日の回数制限のため）
BATCH_LINES, BATCH_CHARS = 6, 280
TAG = re.compile(r"<(?:laugh|chuckle|sigh|gasp|whisper|short pause|long pause)>|\|(?:uh-huh|mm-hmm)\|")


def die(msg):
    sys.exit(f"エラー: {msg}")


def spoken(text):
    return TAG.sub("", text).strip()


# ---------- 台本 ----------
def load(path):
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        die(f"台本を読めません: {e}")
    speakers = doc.get("speakers") or {}
    if not speakers:
        die('speakers がありません（例: {"解説": {"voice": "Kore", "style": "..."}}）')
    for who, sp in speakers.items():
        if sp.get("voice_file"):  # clone_voice.py が作った「声の鍵」
            try:
                sp["voice"] = (path.parent / sp["voice_file"]).read_text(encoding="utf-8").strip()
            except OSError as e:
                die(f"話者「{who}」の声の鍵を読めません: {e}")
    first, lines = next(iter(speakers)), []
    if not doc.get("scenes"):
        die("scenes がありません")
    for i, sc in enumerate(doc["scenes"], 1):
        if not sc.get("lines"):
            die(f"場面{i}: lines がありません")
        image = None
        if sc.get("image"):
            image = (path.parent / sc["image"]).resolve()
            if not image.is_file():
                die(f"場面{i}: 画像がありません: {image}")
        for j, ln in enumerate(sc["lines"], 1):
            at, text = f"場面{i} セリフ{j}", ln.get("text", "").strip()
            who = ln.get("speaker", first)
            if who not in speakers:
                die(f"{at}: 話者「{who}」が speakers にありません")
            if not speakers[who].get("voice"):
                die(f"話者「{who}」に voice か voice_file がありません")
            if not spoken(text):
                die(f"{at}: text が空です")
            if len(text) > MAX_CHARS:
                die(f"{at}: {len(text)}字あります。{MAX_CHARS}字以内に分けてください")
            lines.append(dict(
                at=at, scene=i, sc=sc, image=image, who=who, text=text,
                caption=ln.get("caption") or spoken(text), show=ln.get("show"),
                voice=speakers[who]["voice"],
                style=ln.get("style") or speakers[who].get("style", "")))
    return doc, len(speakers) > 1, lines


# ---------- 音声 ----------
def api_key():
    key = os.environ.get("GEMINI_API_KEY", "")
    if key:
        return key
    if os.environ.get("CLAUDE_CODE_REMOTE"):
        return "injected-by-proxy"  # クラウド環境では保存済みの鍵をプロキシが差し込む
    die("環境変数 GEMINI_API_KEY がありません（下見だけなら --preview）")


def call_api(body, key, url=None, tries=8):
    req = urllib.request.Request(
        url or API, json.dumps(body).encode(),
        {"Content-Type": "application/json", "x-goog-api-key": key})
    for n in range(tries):
        wait = min(2 ** (n + 1), 30)
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            msg = f"HTTP {e.code}: {e.read().decode(errors='replace')[:600]}"
            if e.code != 429 and e.code < 500:
                die(f"Gemini APIに拒否されました。{msg}")
            if e.code == 429:  # 1分あたりの回数制限は、枠が空くまで待てば通る
                wait = 20
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            msg = str(e)
        if n < tries - 1:
            print(f"  再試行します（{msg[:120]}）", file=sys.stderr)
            time.sleep(wait)
    die(f"Gemini APIの呼び出しに繰り返し失敗しました。時間をおいて再実行してください。{msg}")


def extract_pcm(res):
    data = [c["data"] for s in res.get("steps", []) if s.get("type") == "model_output"
            for c in s.get("content") or [] if c.get("type") == "audio" and c.get("data")]
    if not data:
        return b""
    raw = base64.b64decode(data[-1])
    if raw[:4] != b"RIFF":
        return raw
    with wave.open(io.BytesIO(raw)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
            die(f"想定外の音声形式です: {w.getparams()}")
        return w.readframes(w.getnframes())


def problem(pcm, text):
    """読み上げのループ・途切れ・無音を、長さと音量から検出する。"""
    sec, n = len(pcm) / 2 / RATE, len(spoken(text))
    if not pcm:
        return "音声が返りませんでした"
    if sec > n * 0.45 + 6:
        return f"長すぎます（{n}字で{sec:.1f}秒）"
    if sec < n * 0.06:
        return f"短すぎます（{n}字で{sec:.1f}秒）"
    if max(map(abs, array.array("h", pcm))) < 300:
        return "ほぼ無音です"


def request(text, ln, model):
    meta = {"type": "speech_metadata"}
    if ln["style"]:
        meta["style"] = ln["style"]
    return {
        "model": model,
        "input": [{"type": "user_input", "content": [{"type": "text", "text": text, "annotations": [meta]}]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": ln["voice"]}]},
    }


def cache_file(ln, model, cache):
    """内容が同じセリフは再利用し、直した行だけ課金されるようにする。"""
    body = json.dumps(request(ln["text"], ln, model), sort_keys=True)
    return cache / (hashlib.sha256(body.encode()).hexdigest()[:20] + ".pcm")


def synth(ln, model, cache, key):
    f = cache_file(ln, model, cache)
    if f.exists():
        return f.read_bytes(), True
    for _ in range(3):
        pcm = extract_pcm(call_api(request(ln["text"], ln, model), key))
        bad = problem(pcm, ln["text"])
        if not bad:
            f.write_bytes(pcm)
            return pcm, False
        print(f"  {ln['at']}: {bad}。作り直します", file=sys.stderr)
    die(f"{ln['at']}: 3回とも音声が異常でした（{bad}）。文を短くするか言い換えてください")


# ---------- まとめ合成 ----------
def split(pcm, texts):
    """まとめて読ませた音声を、文字数に見合う長さになる無音の位置で切り分ける。

    短い文の後は間も短いので、長い無音から順に選ぶと文の途中で切れることがある。
    """
    x, step = array.array("h", pcm), RATE // 100
    loud = [max(map(abs, x[k:k + step])) for k in range(0, len(x), step)]
    limit = max(loud, default=0) * .03
    voiced = [k for k, y in enumerate(loud) if y > limit]
    if not voiced:
        return None
    gaps = [(a + 1, b) for a, b in zip(voiced, voiced[1:]) if b - a > 20]  # 0.2秒以上の無音
    first, last = voiced[0], voiced[-1] + 1
    if len(gaps) < len(texts) - 1:
        return None
    size = [len(spoken(t)) + 2 for t in texts]
    rate = (last - first - sum(sorted(b - a for a, b in gaps)[-(len(texts) - 1):])) / sum(size)
    # best[g] = (ずれの合計, 選んだ無音)。g番目の無音の直前で文が終わる
    best = {-1: (0.0, [])}
    ends = gaps + [(last, last)]
    for n, chars in enumerate(size):
        want, new = chars * rate, {}
        for g, (stop, resume) in enumerate(ends):
            if (g == len(gaps)) != (n == len(size) - 1):
                continue
            for prev, (cost, picked) in best.items():
                if prev >= g:
                    continue
                length = stop - (first if prev < 0 else gaps[prev][1])
                c = cost + abs(length - want) / want ** .5 - min(resume - stop, 150) / 10
                if g not in new or c < new[g][0]:
                    new[g] = (c, picked + [g])
        best = new
    if not best:
        return None
    parts, start = [], first
    for g in best[len(gaps)][1]:
        stop, resume = ends[g]
        parts.append(x[max(0, start - 8) * step:(stop + 12) * step].tobytes())
        start = resume
    return parts


def plain(text):
    return re.sub(r"[\W_]", "", spoken(text))


def transcribe(parts, key):
    """切り分けた音声を文字に起こし、{何個目か: 聞き取り} を返す。聞き取れなかったものは含めない。"""
    content = [{"text": f"日本語の音声が{len(parts)}個あります。それぞれを、聞こえたとおりに省略や補足をせず"
                        "文字に起こし、番号を付けて全部返してください。短い返事だけの音声も飛ばさないでください。"}]
    for i, pcm in enumerate(parts, 1):
        f = io.BytesIO()
        with wave.open(f, "wb") as w:
            w.setparams((1, 2, RATE, 0, "NONE", ""))
            w.writeframes(pcm)
        content += [{"text": f"音声{i}:"},
                    {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(f.getvalue()).decode()}}]
    item = {"type": "OBJECT", "required": ["number", "text"],
            "properties": {"number": {"type": "INTEGER"}, "text": {"type": "STRING"}}}
    body = {"contents": [{"parts": content}], "generationConfig": {
        "responseMimeType": "application/json", "responseSchema": {"type": "ARRAY", "items": item}}}
    heard = {}
    for _ in range(2):  # まれに個数が足りない答えが返る
        try:
            res = call_api(body, key, CHECK, tries=3)
            got = json.loads("".join(p.get("text", "") for p in res["candidates"][0]["content"]["parts"]))
            heard = {x["number"]: x["text"] for x in got}
        except (SystemExit, KeyError, IndexError, TypeError, ValueError) as e:
            print(f"  聞き取りに失敗しました（{str(e)[:120]}）", file=sys.stderr)
            continue
        if set(heard) == set(range(1, len(parts) + 1)):
            break
    return heard


def matches(heard, ln):
    """隣の文の混入・抜け・二重読みがないか。漢字とかなの違いがあるので字幕とも比べる。"""
    h = plain(heard)
    for want in (plain(ln["text"]), plain(ln["caption"])):
        if want and difflib.SequenceMatcher(None, h, want, False).ratio() >= .75 \
                and abs(len(h) - len(want)) <= max(2, len(want) * .2):
            return True
    return False


def batch(lines, model, cache, key):
    """同じ声・同じ話し方のセリフを数個ずつ1回で合成し、照合できたものだけ cache に入れる。"""
    groups, seen = [], set()
    room = {}  # (声, 話し方) → 追加中の組
    for ln in lines:
        f = cache_file(ln, model, cache)
        if f in seen or f.exists() or "<long pause>" in ln["text"]:
            continue
        seen.add(f)
        k = ln["voice"], ln["style"]
        g = room.get(k)
        if g is None or len(g) == BATCH_LINES or sum(len(y["text"]) for y in g) + len(ln["text"]) > BATCH_CHARS:
            g = room[k] = []
            groups.append(g)
        g.append(ln)
    groups, sec = [g for g in groups if len(g) > 1], 0.0
    for n, g in enumerate(groups, 1):
        pcm = extract_pcm(call_api(request(" <long pause> ".join(ln["text"] for ln in g), g[0], model), key))
        sec += len(pcm) / 2 / RATE
        parts = split(pcm, [ln["text"] for ln in g])
        heard = transcribe(parts, key) if parts else {}
        good = 0
        for i, (ln, part) in enumerate(zip(g, parts or []), 1):
            h = heard.get(i, "")
            if not problem(part, ln["text"]) and matches(h, ln):
                cache_file(ln, model, cache).write_bytes(part)
                good += 1
            else:
                print(f"  {ln['at']}: 照合が合わないため、1文で作り直します（聞き取り: {h[:40]}）", file=sys.stderr)
        print(f"まとめ合成 [{n}/{len(groups)}] {len(g)}セリフ中{good}セリフを採用", flush=True)
    return sec


# ---------- 画面 ----------
CSS = """
*{box-sizing:border-box;margin:0}
body{width:1920px;height:1080px;overflow:hidden;background:#f7f5f0;color:#1d2a35;position:relative;
 font-family:"Noto Sans JP","Noto Sans CJK JP","Hiragino Sans","Yu Gothic","Meiryo","IPAexGothic","IPAGothic",sans-serif;
 line-break:strict;overflow-wrap:anywhere}
.bar{position:absolute;left:0;top:0;height:10px;background:var(--a)}
main{position:absolute;left:120px;right:120px;top:90px;height:740px;display:flex;flex-direction:column}
h1{font-size:68px;line-height:1.3;margin-bottom:44px;padding-left:32px;border-left:14px solid var(--a)}
.row{flex:1;min-height:0;display:flex;gap:64px;align-items:center}
ul{flex:1;min-width:0;list-style:none;padding:0}
li{font-size:48px;line-height:1.45;margin:.54em 0;padding-left:56px;position:relative}
li:before{content:"";position:absolute;left:4px;top:.5em;width:22px;height:22px;border-radius:50%;background:var(--a)}
li.off{visibility:hidden}
.pic{flex:1;height:100%;min-width:0;display:flex;align-items:center;justify-content:center}
.pic img{max-width:100%;max-height:100%;object-fit:contain}
.src{font-size:26px;color:#5b6770;margin-top:16px}
.title{justify-content:center;text-align:center}
.title h1{font-size:100px;border:0;padding:0;margin:0}
.title p{font-size:46px;margin-top:36px;color:#5b6770}
.cap{position:absolute;left:0;right:0;bottom:0;height:200px;background:#1d2a35;color:#fff;
 display:flex;align-items:center;justify-content:center;padding:0 120px;line-height:1.4;text-align:center;text-wrap:balance}
.who{color:#ffd479;margin-right:28px;font-weight:bold;white-space:nowrap}
"""
# 箇条書きが枠からはみ出すときだけ、収まるまで文字を縮める
FIT = """<script>
const row=document.querySelector(".row"),ul=document.querySelector("ul");
if(ul)for(let s=46;s>=24&&ul.offsetHeight>row.clientHeight;s-=2)
 ul.querySelectorAll("li").forEach(e=>e.style.fontSize=s+"px");
</script>"""


def page(ln, accent, show_who, progress):
    e, sc = html.escape, ln["sc"]
    head, bullets = e(sc.get("title", "")), sc.get("bullets") or []
    if not bullets and not ln["image"]:
        main = f'<main class="title"><h1>{head}</h1><p>{e(sc.get("subtitle", ""))}</p></main>'
    else:
        n = len(bullets) if ln["show"] is None else ln["show"]
        lis = "".join(f'<li{"" if k < n else " class=off"}>{e(b)}</li>' for k, b in enumerate(bullets))
        row = f"<ul>{lis}</ul>" if bullets else ""
        if ln["image"]:
            row += f'<div class="pic"><img src="{e(ln["image"].as_uri())}"></div>'
        src = f'<div class="src">出典: {e(sc["source"])}</div>' if sc.get("source") else ""
        main = f'<main><h1>{head}</h1><div class="row">{row}</div>{src}</main>'
    cap, who = ln["caption"], f'<span class="who">{e(ln["who"])}</span>' if show_who else ""
    size = 44 if len(cap) <= 70 else 36 if len(cap) <= 130 else 27
    return (f'<!doctype html><meta charset="utf-8"><style>:root{{--a:{accent}}}{CSS}</style>'
            f'<div class="bar" style="width:{progress:.2%}"></div>{main}'
            f'<div class="cap" style="font-size:{size}px">{who}<span>{e(cap)}</span></div>{FIT}')


def find_chrome():
    for c in (os.environ.get("CHROME"), "/opt/pw-browsers/chromium", "google-chrome", "chromium",
              "chromium-browser", "chrome",
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        p = c and shutil.which(c)
        if p:
            return p
    die("Chrome / Chromium が見つかりません。環境変数 CHROME に場所を指定してください")


def run(cmd):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, errors="replace")
    if r.returncode:
        die(f"{Path(str(cmd[0])).name} が失敗しました:\n{r.stderr[-1500:]}")


def shoot(chrome, src, png):
    png.unlink(missing_ok=True)
    # 窓の高さ=表示領域とは限らないので、大きめに撮って後で切り抜く
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:  # 並列実行で衝突させない
        run([chrome, "--headless", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
             "--no-first-run", "--disable-background-networking", "--disable-component-update",
             f"--user-data-dir={profile}", "--allow-file-access-from-files",
             f"--window-size={W},{H + 300}", f"--screenshot={png}", src.as_uri()])
    if not png.exists():
        die(f"画面を描画できませんでした: {src}")


def stamp(t):
    ms = round(t * 1000)
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("script", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("out"))
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--preview", action="store_true", help="APIを呼ばず、無音で見た目と尺の目安を確認")
    ap.add_argument("--batch", action=argparse.BooleanOptionalAction, default=None,
                    help=f"数セリフを1回で合成する（省略時は、新しいセリフが{BATCH_FROM}を超えると自動）")
    a = ap.parse_args()
    doc, multi, lines = load(a.script.resolve())
    accent = doc.get("accent", "#0f766e")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        die("accent は #0f766e の形で指定してください")
    if not shutil.which("ffmpeg"):
        die("ffmpeg が見つかりません")
    chrome = find_chrome()
    key = None if a.preview else api_key()
    out = a.out.resolve()
    work, cache = out / "work", out / "cache"
    work.mkdir(parents=True, exist_ok=True)
    cache.mkdir(exist_ok=True)

    fresh = 0.0
    todo = 0 if a.preview else len({f for f in (cache_file(ln, a.model, cache) for ln in lines) if not f.exists()})
    if todo and (a.batch or (a.batch is None and todo > BATCH_FROM)):
        fresh = batch(lines, a.model, cache, key)

    audio, clips, srt, t, fresh = bytearray(), [], [], 0.0, fresh
    for i, ln in enumerate(lines):
        if a.preview:
            pcm = bytes(2 * int(RATE * max(1.2, len(spoken(ln["text"])) / 6)))
        else:
            pcm, cached = synth(ln, a.model, cache, key)
            fresh += 0 if cached else len(pcm) / 2 / RATE
            print(f"[{i + 1}/{len(lines)}] {ln['at']} {len(pcm) / 2 / RATE:.1f}秒{'（再利用）' if cached else ''}")
        last = i + 1 == len(lines) or lines[i + 1]["scene"] != ln["scene"]
        # 1セリフの長さを映像フレームに揃え、長い動画でも音と画をずらさない
        voice = len(pcm) / 2 / RATE
        frames = -(-int((voice + (SCENE_GAP if last else LINE_GAP)) * 1000) * FPS // 1000)
        audio += pcm + bytes(2 * (frames * RATE // FPS) - len(pcm))
        srt.append(f"{i + 1}\n{stamp(t)} --> {stamp(t + voice)}\n"
                   f"{ln['who'] + ': ' if multi else ''}{ln['caption']}\n")
        clips.append(frames)
        t += frames / FPS

    print("画面を描画しています…")

    def render(i):
        ln = lines[i]
        src = work / f"{i:04}.html"
        src.write_text(page(ln, accent, multi, (i + 1) / len(lines)), encoding="utf-8")
        shoot(chrome, src, work / f"{i:04}.png")
        # 静止画を必要フレーム数だけ並べた部品にする
        run(["ffmpeg", "-y", "-loop", "1", "-framerate", FPS, "-i", work / f"{i:04}.png",
             "-vf", f"crop={W}:{H}:0:0,format=yuv420p", "-frames:v", clips[i],
             "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "20", work / f"{i:04}.mp4"])

    with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        list(pool.map(render, range(len(lines))))

    wav = work / "voice.wav"
    with wave.open(str(wav), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(bytes(audio))
    listing = work / "list.txt"
    listing.write_text("".join(f"file '{i:04}.mp4'\n" for i in range(len(lines))), encoding="utf-8")
    name = "preview" if a.preview else "video"
    af = [] if a.preview else ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", listing, "-i", wav, "-map", "0:v", "-map", "1:a",
         "-c:v", "copy", *af, "-ar", "48000", "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", out / f"{name}.mp4"])
    (out / f"{name}.srt").write_text("\n".join(srt), encoding="utf-8")
    print(f"完成: {out / (name + '.mp4')}（{int(t // 60)}分{t % 60:.0f}秒）")
    if a.preview:
        print("※無音の下見です。尺は1秒6字の概算です")
    else:
        print(f"今回新しく合成した音声: {fresh:.0f}秒 ≒ 出力{fresh * 25:.0f}トークン")


if __name__ == "__main__":
    main()
