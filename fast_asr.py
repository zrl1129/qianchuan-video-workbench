# -*- coding: utf-8 -*-
"""
SenseVoice 极速转写封装 (sherpa-onnx)
把识别结果转换成与 server.transcribe 相同的 [(start,end,text,words)] 格式，
让违禁词检测和词级精剪逻辑可以原样复用。
模型缺失或 sherpa-onnx 未安装时，available()/transcribe() 会明确失败，由调用方回退 Whisper small。
"""
import os, subprocess, tempfile, wave

_MODEL = None
_SAMPLE_RATE = 16000
_SENT_END = set("，。！？；,!?;…")


def available(base):
    d = os.path.join(base, "models", "sensevoice")
    return (os.path.exists(os.path.join(d, "model.int8.onnx")) and
            os.path.exists(os.path.join(d, "tokens.txt")))


def _load(base):
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    import sherpa_onnx
    d = os.path.join(base, "models", "sensevoice")
    _MODEL = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=os.path.join(d, "model.int8.onnx"),
        tokens=os.path.join(d, "tokens.txt"),
        num_threads=4,
        language="zh",
        use_itn=True,
    )
    return _MODEL


def _read_wav_16k(path, ffmpeg, out_wav):
    subprocess.run([ffmpeg, "-y", "-v", "error", "-i", path, "-vn", "-ac", "1",
                    "-ar", str(_SAMPLE_RATE), "-f", "wav", out_wav],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    import numpy as np
    with wave.open(out_wav, "rb") as w:
        raw = w.readframes(w.getnframes())
    samples = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
    return samples


def _split_segments(tokens, timestamps):
    """按标点把字级 token 切成句子；无标点时按 ~8 字强行断句，避免一整句过长"""
    segs = []
    cur_text, cur_words, cur_start = "", [], None
    n = len(tokens)

    def flush(end):
        nonlocal cur_text, cur_words, cur_start
        if cur_text.strip() and cur_words:
            segs.append((round(float(cur_start or 0.0), 2), round(float(end), 2),
                         cur_text.strip(), list(cur_words)))
        cur_text, cur_words, cur_start = "", [], None

    for i, tok in enumerate(tokens):
        tok = str(tok)
        if not tok.strip():
            continue
        ws = float(timestamps[i - 1]) if i > 0 and i - 1 < len(timestamps) else float(timestamps[0]) if timestamps else 0.0
        we = float(timestamps[i]) if i < len(timestamps) else ws + 0.20
        if cur_start is None:
            cur_start = ws
        cur_text += tok
        cur_words.append((round(ws, 2), round(we, 2), tok))
        if tok.strip() in _SENT_END and len(cur_text.strip()) >= 3:
            flush(we)
        elif len(cur_words) >= 18:
            flush(we)
    flush(float(timestamps[-1]) if timestamps else 0.0)
    return segs


def transcribe(path, base, ffmpeg, log=None):
    """返回 [(start, end, text, words)]，words=[(ws,we,word)]，与 faster-whisper 兼容"""
    say = log or (lambda s: None)
    rec = _load(base)
    fd, wav = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        samples = _read_wav_16k(path, ffmpeg, wav)
        stream = rec.create_stream()
        stream.accept_waveform(_SAMPLE_RATE, samples)
        rec.decode_stream(stream)
        r = stream.result
        text = (getattr(r, "text", "") or "").strip()
        tokens = list(getattr(r, "tokens", None) or [])
        timestamps = list(getattr(r, "timestamps", None) or [])
        say("  SenseVoice 识别 %d 字 / %d 时间戳" % (len(text), len(timestamps)))
        if not text:
            return []
        if tokens and len(timestamps) == len(tokens):
            return _split_segments(tokens, timestamps)
        dur = len(samples) / float(_SAMPLE_RATE)
        return [(0.0, round(dur, 2), text, [])]
    finally:
        try:
            os.remove(wav)
        except Exception:
            pass
