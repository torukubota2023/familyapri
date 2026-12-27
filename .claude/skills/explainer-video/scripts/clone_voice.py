#!/usr/bin/env python3
"""本人の録音2本から、動画で使う「声の鍵」を作る（Gemini Voice Replication）。

  clone_voice.py 声の見本.wav 同意の宣言.wav --store "本人の声"   Googleに登録（使うたびに期限が1年後へ延びる）
  clone_voice.py 声の見本.wav 同意の宣言.wav -o my.voicekey     Googleに保存しない（鍵は7日で切れる）

どちらも録音はGoogleに送信される。
見本が長いときは、音割れのない10〜15秒を自動で選ぶ。
"""
import argparse, array, base64, io, math, os, shutil, subprocess, wave
from pathlib import Path

import make_video as mv

RATE, HOP = 24000, 480  # 20ミリ秒きざみ


def read(path):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(RATE),
                        "-f", "s16le", "-"], capture_output=True)
    if r.returncode or not r.stdout:
        mv.die(f"録音を読めません: {path}\n{r.stderr.decode(errors='replace')[-400:]}")
    return array.array("h", r.stdout)


def phrases(a):
    """声のある区間を (開始, 終了) のきざみ番号で返す。0.3秒未満の間はつなぐ。"""
    db = [10 * math.log10(sum(x * x for x in a[i:i + HOP]) / HOP + 1e-3)
          for i in range(0, len(a) - HOP + 1, HOP)]
    if not db or max(db) < 35:
        mv.die("録音の音が小さすぎます。録り直してください")
    floor = sorted(db)[int(len(db) * .95)] - 28
    out = []
    for i, v in enumerate(db):
        if v < floor:
            continue
        if out and i - out[-1][1] < 15:
            out[-1][1] = i + 1
        else:
            out.append([i, i + 1])
    return [p for p in out if p[1] - p[0] > 7]


def cut(a, start, end):
    return a[max(0, start * HOP - RATE * 15 // 100):end * HOP + RATE // 5]


def best_sample(a):
    ps, best = phrases(a), None
    if (ps[-1][1] - ps[0][0]) * HOP / RATE <= 15:
        return cut(a, ps[0][0], ps[-1][1])
    for i in range(len(ps)):
        for j in range(i, len(ps)):
            n = ps[j][1] - ps[i][0]
            if not 10 <= n * HOP / RATE <= 15:
                continue
            clip = cut(a, ps[i][0], ps[j][1])
            if max(map(abs, clip)) > 29500:
                continue
            density = sum(e - s for s, e in ps[i:j + 1]) / n
            if not best or density > best[0]:
                best = (density, clip)
    if not best:
        mv.die("音割れのない10〜15秒が見つかりません。10〜15秒で録り直してください")
    return best[1]


def encode(a):
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", ""))
        w.writeframes(a.tobytes())
    return {"data": base64.b64encode(f.getvalue()).decode(), "mime_type": "audio/wav"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sample", type=Path, help="声の見本")
    ap.add_argument("consent", type=Path, help="同意の宣言（同じ人・同じ場所の録音）")
    ap.add_argument("-o", "--out", type=Path, default=Path("my.voicekey"))
    ap.add_argument("--store", metavar="名前", help="この表示名でGoogleに登録し、声のIDを出す")
    ap.add_argument("--model", default=mv.MODEL)
    a = ap.parse_args()
    if not shutil.which("ffmpeg"):
        mv.die("ffmpeg が見つかりません")
    sample, consent = best_sample(read(a.sample)), read(a.consent)
    ps = phrases(consent)
    consent = cut(consent, ps[0][0], ps[-1][1])
    print(f"送信する長さ: 見本{len(sample) / RATE:.1f}秒 / 宣言{len(consent) / RATE:.1f}秒")
    res = mv.call_api({"store": bool(a.store), "voice": {
        "model": a.model, "type": "replicated", "display_name": a.store or "narrator",
        "replicated": {"source_audio": encode(sample), "consent_audio": encode(consent)},
    }}, mv.api_key(), mv.API.rsplit("/", 1)[0] + "/voices")
    if a.store:
        if not res.get("id"):
            mv.die("声のIDが返りませんでした")
        print(f"登録しました: {res['id']}（期限: {res.get('expire_time') or '記載なし'}）")
        return
    if not res.get("key"):
        mv.die("声の鍵が返りませんでした")
    a.out.unlink(missing_ok=True)
    with os.fdopen(os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(res["key"])
    print(f"完成: {a.out}（期限: {res.get('expire_time') or '記載なし'}）")


if __name__ == "__main__":
    main()
