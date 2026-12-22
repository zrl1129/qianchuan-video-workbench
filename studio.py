# -*- coding: utf-8 -*-
"""
千川视频工作台 · 混剪与包装引擎
- 多素材重组出多条不撞车成片（钩子前置、段落不重复）
- 自动字幕 + 花字高亮、顶部标签、开头钩子大字
- 自动 BGM（内置免版权合成音乐，可往 assets/bgm 放自己的 mp3/wav）
- 可选 AI 配音（edge-tts，失败自动回退原声）
- 自动封面图（PIL 生成，720x1280）
不依赖工作台 server.py，由 server 调用 configure() 注入 ffmpeg 路径。
"""
import os, sys, json, time, math, random, re, glob, wave, shutil, asyncio, subprocess
from collections import Counter

CFG = {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "base": os.path.dirname(os.path.abspath(__file__)), "log": None}


def configure(ffmpeg, ffprobe, base, log=None):
    CFG.update({"ffmpeg": ffmpeg, "ffprobe": ffprobe, "base": base, "log": log or (lambda s: None)})


def log(msg):
    try:
        CFG["log"](msg)
    except Exception:
        pass


def run(cmd, timeout=600, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="ignore", timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "")[-400:])
    return r


def ffprobe_info(path):
    try:
        out = subprocess.check_output(
            [CFG["ffprobe"], "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,width,height", "-of", "json", path],
            stderr=subprocess.DEVNULL, text=True, timeout=30)
        d = json.loads(out)
        dur = round(float(d.get("format", {}).get("duration", 0) or 0), 2)
        has_a = any(s.get("codec_type") == "audio" for s in d.get("streams", []))
        return dur, has_a
    except Exception:
        return 0.0, True


def _video_size(path):
    """读取视频流宽高（用于混剪时按源裁剪字幕带/定位水印）"""
    try:
        out = subprocess.check_output(
            [CFG["ffprobe"], "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "json", path],
            stderr=subprocess.DEVNULL, text=True, timeout=30)
        vs = json.loads(out).get("streams") or []
        if vs:
            return int(vs[0].get("width") or 0), int(vs[0].get("height") or 0)
    except Exception:
        pass
    return 0, 0


def _delogo_filters(rect, sw, sh):
    """归一化水印矩形 → ffmpeg delogo 滤镜（扩边 6px）"""
    try:
        x0, y0, x1, y1 = rect
        bx0 = max(1, int(x0 * sw) - 6)
        by0 = max(1, int(y0 * sh) - 6)
        bx1 = min(sw - 2, int(x1 * sw) + 6)
        by1 = min(sh - 2, int(y1 * sh) + 6)
        dw, dh = bx1 - bx0, by1 - by0
        if dw >= 4 and dh >= 4:
            return [f"delogo=x={bx0}:y={by0}:w={dw}:h={dh}"]
    except Exception:
        pass
    return []


# ---------------- 字体 & 文案工具 ----------------
def _font_file(bold=True):
    cands = ([r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc",
              r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\simsun.ttc"]
             if bold else
             [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf",
              r"C:\Windows\Fonts\simsun.ttc"])
    for p in cands:
        if os.path.exists(p):
            return p
    return None


def _pil_font(size, bold=True):
    from PIL import ImageFont
    fp = _font_file(bold)
    if fp:
        try:
            return ImageFont.truetype(fp, size)
        except Exception:
            pass
    try:
        return ImageFont.truetype("arial.ttf", size)
    except Exception:
        return ImageFont.load_default()


ASR_FIX = [("加厚加容", "加厚加绒"), ("加容", "加绒"), ("带护耳", "戴护耳"),
           ("带着都合适", "戴着都合适"), ("还能带吗", "还能戴吗"), ("都能带", "都能戴"),
           ("带户耳", "戴护耳"), ("戴户耳", "戴护耳")]


def clean_text(t):
    t = re.sub(r"#\S+", "", str(t or ""))
    t = re.sub(r"\s+", " ", t).strip()
    for a, b in ASR_FIX:
        t = t.replace(a, b)
    return t.strip(" ,，。.、;；:：!！?？~～")


# 通用带货卖点词（跨品类）；实际混剪时会结合本批素材文件名/话题标签/口播自动增补
HILITE = ["加绒", "加厚", "保暖", "防风", "防寒", "亲肤", "舒适", "柔软", "百搭", "显瘦", "显高",
          "显精神", "显脸小", "不勒", "不勒腿", "不紧绷", "弹力", "高弹", "透气", "吸汗", "纯棉",
          "新疆棉", "长绒棉", "羊毛", "水貂绒", "仿水貂绒", "双面", "一体", "加宽", "加高", "耐穿",
          "不起球", "抗起球", "不起静电", "不掉毛", "不臃肿", "不挑身材", "宽松", "大码", "暖和",
          "暖乎乎", "超暖", "好看", "洋气", "高级感", "划算", "实惠", "平价", "爆款", "推荐",
          "秋冬", "冬天", "降温", "送礼", "送爸爸", "送长辈", "送父亲", "儿童", "宝宝", "孩子",
          "老人", "中老年", "妈妈", "爸爸", "长辈", "老爸", "爷爷", "一帽两用", "一帽两戴",
          "两件套", "套装", "内搭", "外穿", "贴身穿", "睡眠", "出门", "遛弯", "软糯"]
HOOK_KW = ["别让", "千万", "不要", "一定", "注意", "后悔", "终于", "为什么", "谁", "怎么",
           "真的", "绝了", "这款", "天冷", "冬天", "降温", "长辈", "爸妈", "老爸",
           "送", "保暖", "护耳", "冷", "孩子", "宝宝", "儿童", "老人", "舒服", "好穿",
           "好用", "划算", "便宜", "好看", "洋气"]

# 常见品类词（用于自动推断每条成片的品类标签/封面副标题，按长度优先匹配）
PRODUCT_TERMS = sorted([
    "巴拉克拉法帽", "飞行员帽", "飞行帽", "护耳帽", "前进帽", "老头帽", "儿童帽", "宝宝帽",
    "毛毛帽", "冷帽", "针织帽", "毛线帽", "鸭舌帽", "渔夫帽", "遮阳帽", "贝雷帽",
    "雷锋帽", "棒球帽", "空顶帽", "保暖内衣", "保暖套装", "保暖衬衫", "打底裤",
    "鲨鱼裤", "棉裤", "秋裤", "秋衣", "衬衫", "马甲", "背心", "卫衣", "毛衣",
    "外套", "睡衣", "羽绒服", "围巾", "围脖", "面罩", "口罩", "眼镜", "墨镜",
    "手套", "护膝", "帽子", "袜子", "松口袜", "毛毛袜", "雪地袜", "儿童袜",
    "中筒袜", "短袜", "礼盒", "套装"
], key=len, reverse=True)


def _name_text(name):
    """去掉扩展名、处理前缀（素材01_1234567890_ / 纯数字ID）和换行，保留文件名正文"""
    b = os.path.splitext(os.path.basename(str(name)))[0]
    b = b.replace("\n", " ").replace("\r", " ")
    b = re.sub(r"_(原片|去重|已剪|混剪\d*)$", "", b)
    b = re.sub(r"^\s*(?:素材\s*\d+\s*[_\-]\s*)?\d{8,}\s*[_\-]?\s*", "", b)
    b = re.sub(r"^\s*素材\s*\d+\s*[_\-]?\s*", "", b)
    b = re.sub(r"^\d+\s*[_\-]?\s*", "", b)
    return b.strip()


def title_from_name(name):
    """从素材文件名提炼短标题（兼容 素材01_ID_正文 / 纯ID正文 / #话题 等命名，去掉句尾虚词）"""
    b = _name_text(name).replace("_", " ")
    parts = [x.strip(" -·") for x in re.split(r"[#＃！!，,。？?、\s]+", b) if x.strip(" -·")]
    t = parts[0] if parts else b
    if len(t) < 2:
        t = b
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", t):
        return "好物推荐"
    t = t[:12]
    # 截断后常会剩下“的/了/又/和…”这类尾巴，去掉更顺口
    while len(t) > 4 and t[-1] in "的了呢吗呀吧啊着得和与及又还也而且很超":
        t = t[:-1]
    return t or "好物推荐"


def product_label(*texts):
    """从素材名/口播里推断品类词（按出现次数加权，避免顺口提一句“口罩”就把一堆帽子标成口罩）"""
    s = " ".join(str(x or "") for x in texts)
    if not s.strip():
        return ""
    best, best_score = "", 0
    for kw in PRODUCT_TERMS:
        n = s.count(kw)
        if not n:
            continue
        score = n * 10 + min(len(kw), 6)
        if score > best_score:
            best, best_score = kw, score
    return best


def build_hilites(sources=None, extra="", text=""):
    """生成本批成片使用的高亮词表：通用卖点词 + 素材名话题/品类词 + 可选自定义词"""
    words = list(HILITE)
    extra_terms = []
    for src in (sources or []):
        b = _name_text(src.get("name", ""))
        extra_terms += re.findall(r"[#＃]([^#＃\s，,。！!？?]{2,8})", b)
        for kw in PRODUCT_TERMS:
            if kw in b:
                extra_terms.append(kw)
    for kw in PRODUCT_TERMS:
        if text and kw in text:
            extra_terms.append(kw)
    for x in re.split(r"[\s,，、;；|]+", str(extra or "")):
        x = x.strip()
        if 1 < len(x) <= 10:
            extra_terms.append(x)
    for x in extra_terms:
        if x and x not in words:
            words.append(x)
    return words


def short_title(text, maxlen=10):
    """从口播句里提炼简短有力的小标题（按标点/空格自然分段，不截断词语）"""
    text = clean_text(text)
    parts = [p for p in re.split(r"[，,。！!？?；;、\s]+", text) if p]
    t = ""
    for p in parts:
        if not t:
            t = p
        elif len(t) + len(p) <= maxlen:
            t += p
        else:
            break
    if not t:
        t = text
    return t[:maxlen]


def _ass_time(t):
    t = max(0.0, float(t))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _ass_escape(t):
    return str(t).replace("\\", "＼").replace("{", "｛").replace("}", "｝").replace("\n", " ")


def _wrap_text(text, maxlen=12):
    """字幕最多两行，按标点/长度拆开，避免溢出画面"""
    text = clean_text(text)
    if len(text) <= maxlen:
        return text
    # 优先在标点处断
    parts = re.split(r"(?<=[，,。！!？?；;、 ])", text)
    line1 = ""
    rest = parts
    for i, p in enumerate(parts):
        if len(line1) + len(p) <= maxlen + 1:
            line1 += p
            rest = parts[i + 1:]
        else:
            break
    if len(line1) >= 3 and rest:
        l1, l2 = line1.strip(), "".join(rest).strip()
        return l1 + "\\N" + l2[:maxlen + 2]
    mid = min(maxlen, max(4, len(text) // 2))
    return text[:mid] + "\\N" + text[mid:mid + maxlen + 2]


def _hilite_text(text, maxlen=12, hilite=None):
    t = _wrap_text(text, maxlen)
    words = [k for k in sorted(set(hilite or HILITE), key=len, reverse=True) if k]
    if not words:
        return _ass_escape_ass(t)
    # 一次扫描最长优先，避免短词把已高亮的长词再包一层控制符
    pat = re.compile("|".join(re.escape(w) for w in words))
    out, last = [], 0
    for m in pat.finditer(t):
        out.append(t[last:m.start()])
        out.append("{\\c&H4DB8FF&}" + m.group(0) + "{\\c&HFFFFFF&}")
        last = m.end()
    out.append(t[last:])
    return _ass_escape_ass("".join(out))


def _ass_escape_ass(t):
    # 保留我们主动插入的 ASS 控制符 {\...} 和 \N
    t = str(t).replace("{", "\x01").replace("}", "\x02")
    t = t.replace("\x01", "{").replace("\x02", "}")
    return t


def make_ass(events, total, out_path, tag="精选好物", hook_text="", hook_dur=2.4, hilite=None):
    """events: [(start,end,text), ...]，生成带花字高亮/顶部标签/开头钩子大字的 ASS"""
    head = """[Script Info]
ScriptType: v4.00+
PlayResX: 720
PlayResY: 1280
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Base,Microsoft YaHei,46,&H00FFFFFF,&H000000FF,&H00141414,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,2,40,40,150,1
Style: Hook,Microsoft YaHei,54,&H004DB8FF,&H000000FF,&H00141414,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,8,30,30,230,1
Style: Tag,Microsoft YaHei,28,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,3,8,0,7,34,34,64,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    if tag:
        lines.append("Dialogue: 0,0:00:00.00,%s,Tag,,0,0,0,,%s" %
                     (_ass_time(total), _ass_escape(tag)))
    if hook_text:
        lines.append("Dialogue: 0,0:00:00.00,%s,Hook,,0,0,0,,{\\fad(160,260)}%s" %
                     (_ass_time(min(hook_dur, total)), _hilite_text(hook_text[:12], 12, hilite)))
    for s, e, txt in events:
        s = max(0.0, float(s))
        e = min(float(total), float(e))
        if e - s < 0.25:
            continue
        t = _hilite_text(txt, 12, hilite)
        lines.append("Dialogue: 0,%s,%s,Base,,0,0,0,,%s" % (_ass_time(s), _ass_time(e), t))
    with open(out_path, "w", encoding="utf-8-sig") as f:
        f.write(head + "\n".join(lines) + "\n")


def make_srt(events, out_path):
    def ts(t):
        t = max(0.0, float(t))
        h = int(t // 3600); m = int((t % 3600) // 60); s = int(t % 60); ms = int((t - int(t)) * 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    lines = []
    for i, (s, e, txt) in enumerate(events, 1):
        lines.append(f"{i}\n{ts(s)} --> {ts(e)}\n{clean_text(txt)}\n")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ---------------- 内置免版权 BGM 合成 ----------------
def _midi(n):
    return 440.0 * (2 ** ((n - 69) / 12.0))


def _synth_one(path, bpm=84, prog=None, seed=1, bright=1.0, dur=30.0, sr=44100):
    import numpy as np
    rng = np.random.default_rng(seed)
    beat = 60.0 / bpm
    bar = beat * 4
    N = int(sr * dur)
    left = np.zeros(N, dtype=np.float32)
    right = np.zeros(N, dtype=np.float32)

    def add(sig, start, pan=0.5, gain=1.0):
        i0 = int(start * sr)
        if i0 >= N:
            return
        n = min(len(sig), N - i0)
        if n <= 0:
            return
        left[i0:i0 + n] += sig[:n] * gain * (1 - pan * 0.7)
        right[i0:i0 + n] += sig[:n] * gain * (0.3 + pan * 0.7)

    for bi in range(int(dur / bar) + 1):
        chord = prog[bi % len(prog)]
        t0 = bi * bar
        # 柔和 pad
        pad_len = bar * 1.15
        tt = np.arange(int(pad_len * sr)) / sr
        env = np.minimum(tt / 0.9, 1.0) * np.minimum((pad_len - tt) / 1.2, 1.0)
        env = np.clip(env, 0, 1) ** 1.2
        pad = np.zeros(len(tt), dtype=np.float32)
        for note in chord:
            f = _midi(note - 12)
            pad += (np.sin(2 * np.pi * f * tt + rng.uniform(0, 6)) * 0.35 +
                    np.sin(2 * np.pi * f * 2 * tt) * 0.08)
        pad = pad * env / max(1, len(chord)) * 0.55
        add(pad, t0, pan=0.5, gain=0.6)
        # 分解和弦 8 分音符
        seq = [chord[0] + 12, chord[1] + 12, chord[2] + 12, chord[1] + 12,
               chord[0] + 12, chord[2] + 12, chord[1] + 12, chord[2] + 12]
        for j, note in enumerate(seq):
            st = t0 + j * beat / 2
            if j % 2 == 0 or bright > 0.9:
                nt = np.arange(int(0.65 * sr)) / sr
                f = _midi(note)
                e = np.exp(-nt * 5.5) * np.minimum(nt / 0.008, 1)
                sig = (np.sin(2 * np.pi * f * nt) * 0.6 +
                       np.sin(2 * np.pi * f * 2 * nt) * 0.18 * bright) * e
                add(sig.astype(np.float32), st, pan=0.35 + 0.3 * ((j % 3) / 2), gain=0.23)
        # 轻底鼓/节拍感（很轻，不抢人声）
        for j in range(4):
            st = t0 + j * beat
            nt = np.arange(int(0.12 * sr)) / sr
            f = 55 * np.exp(-nt * 14) + 42
            sig = np.sin(2 * np.pi * np.cumsum(f) / sr) * np.exp(-nt * 22)
            add(sig.astype(np.float32), st, pan=0.5, gain=0.26 if j == 0 else 0.12)

    mix = np.stack([left, right], axis=1)
    peak = float(np.max(np.abs(mix))) or 1.0
    mix = mix / peak * 0.55
    # 整体淡入淡出
    fi = int(0.8 * sr); fo = int(1.5 * sr)
    mix[:fi] *= np.linspace(0, 1, fi)[:, None]
    mix[-fo:] *= np.linspace(1, 0, fo)[:, None]
    pcm = (np.clip(mix, -1, 1) * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def ensure_bgm():
    """确保内置 BGM 存在，返回可用 BGM 文件列表（含用户自己放进 assets/bgm 的）"""
    base = os.path.join(CFG["base"], "assets", "bgm")
    os.makedirs(base, exist_ok=True)
    presets = [
        ("builtin_warm.wav", 84, [[60, 64, 67], [55, 59, 62], [57, 60, 64], [53, 57, 60]], 11, 1.0),
        ("builtin_fresh.wav", 90, [[62, 66, 69], [57, 61, 64], [59, 62, 66], [55, 59, 62]], 22, 1.15),
        ("builtin_soft.wav", 78, [[65, 69, 72], [60, 64, 67], [62, 65, 69], [58, 62, 65]], 33, 0.85),
    ]
    for name, bpm, prog, seed, bright in presets:
        p = os.path.join(base, name)
        if not os.path.exists(p) or os.path.getsize(p) < 10000:
            try:
                _synth_one(p, bpm=bpm, prog=prog, seed=seed, bright=bright)
            except Exception as ex:
                log("  生成内置BGM失败: %s" % str(ex)[:80])
    files = []
    for ext in ("*.wav", "*.mp3", "*.m4a"):
        files += glob.glob(os.path.join(base, ext))
    return sorted(files)


# ---------------- AI 配音 ----------------
def tts_edge(text, out_mp3, voice="zh-CN-XiaoxiaoNeural", rate="+10%"):
    text = clean_text(text)
    if not text:
        return False, "空文本"
    try:
        import edge_tts
    except Exception as ex:
        return False, "未安装 edge-tts: " + str(ex)[:60]

    async def go():
        c = edge_tts.Communicate(text, voice, rate=rate)
        await c.save(out_mp3)

    try:
        env_bak = {}
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
            if k in os.environ:
                env_bak[k] = os.environ.pop(k)
        try:
            asyncio.run(go())
        finally:
            os.environ.update(env_bak)
        if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 800:
            return True, None
        return False, "生成的音频为空"
    except Exception as ex:
        return False, str(ex)[:100]


# ---------------- 封面 ----------------
def make_cover(src_video, t_sec, out_jpg, title, subtitle, tag="精选好物", W=720, H=1280):
    from PIL import Image, ImageDraw, ImageFilter
    _td = os.path.join(CFG["base"], "_tmp")
    os.makedirs(_td, exist_ok=True)
    tmp = os.path.join(_td, f"cover_{os.getpid()}_{int(time.time()*1000)}.jpg")
    try:
        run([CFG["ffmpeg"], "-v", "error", "-y", "-ss", f"{max(0.0, t_sec):.2f}",
             "-i", src_video, "-frames:v", "1", "-q:v", "2", tmp])
        with Image.open(tmp) as _im:
            im = _im.convert("RGB")
        # 按 9:16 居中裁剪铺满
        sw, sh = im.size
        scale = max(W / sw, H / sh)
        im = im.resize((int(sw * scale + 1), int(sh * scale + 1)), Image.LANCZOS)
        sw, sh = im.size
        left = (sw - W) // 2; top = int((sh - H) * 0.42)
        im = im.crop((left, top, left + W, top + H))
    except Exception:
        im = Image.new("RGB", (W, H), (236, 224, 202))
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass

    # 底部渐变压暗
    grad = Image.new("L", (1, H), 0)
    gp = grad.load()
    for y in range(H):
        if y < H * 0.5:
            v = 0
        else:
            r = (y - H * 0.5) / (H * 0.5)
            v = int(210 * (r ** 1.3))
        gp[0, y] = v
    grad = grad.resize((W, H))
    black = Image.new("RGB", (W, H), (12, 10, 8))
    im = Image.composite(black, im, grad)
    d = ImageDraw.Draw(im)

    # 顶部标签
    if tag:
        f_tag = _pil_font(30, True)
        tw = d.textlength(tag, font=f_tag)
        x0, y0 = 34, 64
        d.rounded_rectangle([x0, y0, x0 + tw + 36, y0 + 52], radius=14, fill=(184, 137, 59))
        d.text((x0 + 18, y0 + 8), tag, font=f_tag, fill=(255, 255, 255))

    # 主标题（最多 2 行）
    title = clean_text(title) or "今日好物推荐"
    max_w = W - 80
    if len(title) <= 8:
        lines = [title]
    else:
        mid = (len(title) + 1) // 2
        lines = [title[:mid], title[mid:]]
    fs = 78
    while fs > 44:
        f_big = _pil_font(fs, True)
        if all(d.textlength(ln, font=f_big) <= max_w for ln in lines):
            break
        fs -= 4
    f_big = _pil_font(fs, True)
    y = H - 340
    for line in lines:
        x = 40
        for ox in (-3, 0, 3):
            for oy in (-3, 0, 3):
                d.text((x + ox, y + oy), line, font=f_big, fill=(15, 12, 10))
        d.text((x, y), line, font=f_big, fill=(255, 255, 255))
        y += int(fs * 1.18)
    # 副标题金色
    if subtitle:
        f_sub = _pil_font(36, True)
        d.rounded_rectangle([40, y + 16, 40 + int(d.textlength(subtitle, font=f_sub)) + 40, y + 78],
                            radius=12, fill=(20, 16, 12))
        d.text((60, y + 24), subtitle, font=f_sub, fill=(255, 200, 92))
    im.save(out_jpg, "JPEG", quality=92)


# ---------------- 混剪核心 ----------------
def _split_segment(start, end, text, wt):
    """把长句按词级时间戳拆成 <=4.6s 的短句片段"""
    text = clean_text(text)
    if not text:
        return []
    dur = end - start
    if dur <= 4.6:
        return [{"start": max(0.0, start), "end": end, "text": text}]
    wt = wt or []
    # 按词级时间戳切
    clips, cur_start, cur_words, cur_end = [], None, [], None
    for w in wt:
        ws, we, ww = float(w[0]), float(w[1]), str(w[2]).strip()
        if not ww:
            continue
        if cur_start is None:
            cur_start, cur_end = ws, we
        if (we - cur_start) > 4.4 and cur_words:
            clips.append({"start": max(0.0, cur_start - 0.05), "end": cur_end + 0.08,
                          "text": clean_text("".join(cur_words))})
            cur_start, cur_words = ws, []
        cur_words.append(ww)
        cur_end = we
    if cur_words and cur_end - cur_start >= 0.8:
        clips.append({"start": max(0.0, cur_start - 0.05), "end": cur_end + 0.08,
                      "text": clean_text("".join(cur_words))})
    clips = [c for c in clips if c["text"] and (c["end"] - c["start"]) >= 0.8]
    if clips:
        joined = "".join(c["text"] for c in clips)
        # 词级时间戳覆盖不完整时（拼出的文字远少于原句）退回按字数均分，避免整句丢失
        if len(joined) >= max(2, int(len(text) * 0.5)):
            return clips
    # 无词级时间戳时按字数均分
    n = max(2, int(math.ceil(dur / 4.2)))
    step = dur / n
    size = int(math.ceil(len(text) / n))
    return [{"start": max(0.0, start + i * step), "end": min(end, start + (i + 1) * step + 0.05),
             "text": clean_text(text[i * size:(i + 1) * size])} for i in range(n)
            if clean_text(text[i * size:(i + 1) * size])]


def _hook_score(text, idx, total):
    s = 0.0
    for kw in HOOK_KW:
        if kw in text:
            s += 2.2
    if "?" in text or "？" in text:
        s += 1.5
    if "!" in text or "！" in text:
        s += 0.8
    if idx == 0:
        s += 2.5
    if idx == 1:
        s += 0.6
    s += min(len(text), 18) * 0.05
    return round(s, 2)


def build_pool(sources):
    """由各素材转写结果构建候选片段池；每个源自动补尾帧避免切到停顿"""
    pool = []
    for si, src in enumerate(sources):
        segs = src.get("segs") or []
        dur_src = float(src.get("dur") or 0)
        items = []
        for seg in segs:
            s, e, t = seg[0], seg[1], seg[2]
            wt = seg[3] if len(seg) > 3 else []
            items += _split_segment(float(s), float(e), t, wt)
        for idx, c in enumerate(items):
            cs = max(0.0, c["start"] - 0.06)
            ce = min(dur_src if dur_src else c["end"] + 0.1, c["end"] + 0.12)
            c2 = max(0.9, ce - cs)
            if cs + c2 > (dur_src or 1e9):
                cs = max(0.0, (dur_src or 1e9) - c2)
            txt = c["text"]
            if len(txt) < 2:
                continue
            pool.append({
                "id": f"{si}_{idx}", "si": si, "src": src["path"], "src_name": src["name"],
                "src_title": title_from_name(src["name"]),
                "start": round(cs, 2), "end": round(cs + c2, 2), "dur": round(c2, 2),
                "text": txt, "score": _hook_score(txt, idx, len(items)),
                "src_idx": si, "src_regions": src.get("regions") or None,
            })
    return pool


def _pick_clips(pool, hook, target_dur, seed, usage=None):
    """以 hook 开头拼够目标时长；usage 记录片段已出现次数，优先用没怎么用过的片段降重复"""
    rng = random.Random(seed)
    chosen = [hook]
    chosen_ids = {hook["id"]}
    total = hook["dur"]
    # 候选池按其他源优先打散，保证多素材混合
    tries = 0
    while total < target_dur - 1.5 and tries < 80:
        tries += 1
        srcs_used = {c["src_idx"] for c in chosen}
        cand = [c for c in pool if c["id"] not in chosen_ids]
        # 优先不同源
        diff = [c for c in cand if c["src_idx"] not in srcs_used]
        same = [c for c in cand if c["src_idx"] in srcs_used]
        rng.shuffle(diff); rng.shuffle(same)
        if usage:
            diff.sort(key=lambda c: usage.get(c["id"], 0))
            same.sort(key=lambda c: usage.get(c["id"], 0))
        pick_pool = diff + same
        if not pick_pool:
            break
        # 尽量不连续同源、不同文本
        picked = None
        for c in pick_pool:
            if c["text"] == chosen[-1]["text"]:
                continue
            if total + c["dur"] > target_dur + 2.5:
                continue
            if c["src_idx"] == chosen[-1]["src_idx"] and len(pick_pool) > 1:
                continue
            picked = c
            break
        if not picked:
            # 放宽条件
            for c in pick_pool:
                if c["id"] not in chosen_ids and c["text"] != chosen[-1]["text"]:
                    picked = c
                    break
        if not picked:
            break
        chosen.append(picked)
        chosen_ids.add(picked["id"])
        total += picked["dur"]
        if total >= target_dur:
            break
    return chosen


def make_mixes(sources, n_mix, out_dir, opts=None):
    """sources: [{"path","name","dur","segs"}]；生成 n_mix 条混剪成片，返回结果列表"""
    opts = opts or {}
    on_result = opts.get("on_result")
    should_cancel = opts.get("should_cancel")
    os.makedirs(out_dir, exist_ok=True)
    W = int(opts.get("width", 720)); H = int(opts.get("height", 1280))
    target = float(opts.get("target_dur", 22))
    use_sub = bool(opts.get("add_subtitle", True))
    use_bgm = bool(opts.get("add_bgm", True))
    make_cover_flag = bool(opts.get("make_cover", False))
    voice_mode = opts.get("voice_mode", "original")   # original / tts
    tts_voice = opts.get("tts_voice", "zh-CN-XiaoxiaoNeural")
    extra_kw = opts.get("extra_keywords", "")

    pool = build_pool(sources)
    if not pool:
        raise RuntimeError("素材里没有可用口播片段，无法混剪")
    sources = [s for s in sources if any(p["src"] == s["path"] for p in pool)]
    bgms = ensure_bgm() if use_bgm else []
    if use_bgm and not bgms:
        log("  BGM 资源为空，本次不配 BGM")

    # 本批全部文件名 + 文案：用于自动识别品类词、生成本批高亮卖点词
    all_text = " ".join(
        [s.get("name", "") for s in sources] +
        [" ".join(str(x[2]) for x in (s.get("segs") or [])) for s in sources]
    )
    hilites = build_hilites(sources, extra_kw, all_text)

    # 钩子池：分数最高的若干条，且尽量来自不同素材
    hook_pool = sorted(pool, key=lambda c: c["score"], reverse=True)
    seen_src = set(); hp = []
    for c in hook_pool:
        if c["src_idx"] in seen_src and len(hp) < max(3, n_mix):
            continue
        hp.append(c); seen_src.add(c["src_idx"])
        if len(hp) >= max(n_mix, 3):
            break
    for c in hook_pool:
        if len(hp) >= max(n_mix, 3):
            break
        if c not in hp:
            hp.append(c)

    results = []
    used_sigs = set()
    used_hooks = set()
    usage = Counter()
    for k in range(n_mix):
        if should_cancel and should_cancel():
            break
        idx = k + 1
        # 每条成片优先用没当过头图的片段做钩子，保证开头不重样
        hook = next((c for c in hp if c["id"] not in used_hooks), None)
        if hook is None:
            hook = hp[k % len(hp)] if hp else pool[k % len(pool)]
        used_hooks.add(hook["id"])

        clips = _pick_clips(pool, hook, target, 1000 + k * 37, usage)
        sig = (clips[0]["id"], tuple(sorted(c["id"] for c in clips)))
        # 组合撞车就换随机种子重选，仍重复则替换最后一个片段
        for attempt in range(1, 16):
            if sig not in used_sigs:
                break
            trial = _pick_clips(pool, hook, target, 1000 + k * 37 + attempt * 131, usage)
            tsig = (trial[0]["id"], tuple(sorted(c["id"] for c in trial)))
            if tsig not in used_sigs:
                clips, sig = trial, tsig
                break
        if sig in used_sigs:
            alt = next((c for c in pool
                        if c["id"] not in {x["id"] for x in clips}
                        and c["text"] != clips[-1]["text"]), None)
            if alt and len(clips) >= 2:
                clips = clips[:-1] + [alt]
        if len(clips) < 2:
            # 素材太短/太少时，至少补成 2 个镜头
            for c in pool:
                if c["id"] not in {x["id"] for x in clips} and c["id"] != clips[0]["id"]:
                    clips.append(c)
                if len(clips) >= 2:
                    break
        sig = (clips[0]["id"], tuple(sorted(c["id"] for c in clips)))
        used_sigs.add(sig)
        for c in clips:
            usage[c["id"]] = usage.get(c["id"], 0) + 1

        # 计算时间线
        events = []
        cur = 0.0
        for c in clips:
            events.append((cur, cur + c["dur"], c["text"]))
            cur += c["dur"]
        total_dur = cur
        hook_text = clips[0].get("src_title") or short_title(clips[0]["text"], 11)

        # 每条成片按钩子来源推断品类标签（不同品类混在一批时也不串到别的品类）
        hsrc_name = clips[0].get("src_name", "")
        hsrc = next((s for s in sources if s.get("name") == hsrc_name), None)
        label = product_label(hsrc_name)
        if not label:
            # 先看本条成片镜头里的口播（按出现次数），再退回钩子来源素材全文
            label = product_label(" ".join(c.get("text", "") for c in clips))
        if not label and hsrc:
            label = product_label(" ".join(str(x[2]) for x in (hsrc.get("segs") or [])))
        tag_line = ("精选好物 · " + label) if label else "精选好物推荐"
        base_title = re.sub(r'[\\/:*?"<>|#\s]+', "", hook_text)[:12].strip(" .") or "混剪"
        out_base = f"{base_title}_混剪{idx:02d}"
        cover_jpg = os.path.join(out_dir, out_base + "_封面.jpg")
        out_mp4 = os.path.join(out_dir, out_base + ".mp4")

        tmpd = os.path.join(CFG["base"], "_tmp", f"mix_{int(time.time()*1000)}_{k}")
        os.makedirs(tmpd, exist_ok=True)
        try:
            ass_path = os.path.join(tmpd, "sub.ass")
            if use_sub:
                make_ass(events, total_dur, ass_path, tag=tag_line,
                         hook_text=hook_text, hook_dur=min(2.6, clips[0]["dur"]),
                         hilite=hilites)
            tts_path = None
            tts_err = None
            if voice_mode == "tts":
                script = "，".join(clean_text(c["text"]) for c in clips)
                ttp = os.path.join(tmpd, "voice.mp3")
                ok, tts_err = tts_edge(script, ttp, voice=tts_voice, rate="+12%")
                if ok:
                    dur_tts, _ = ffprobe_info(ttp)
                    dur_tts = float(dur_tts or 0)
                    if dur_tts > total_dur + 0.35:
                        # 读不完就自动提速重配，避免尾巴被硬截断
                        need = max(15, min(70, int(round(12 + (dur_tts / max(total_dur, 0.1) - 1) * 100 + 6))))
                        ttp2 = os.path.join(tmpd, "voice_fast.mp3")
                        ok2, _e2 = tts_edge(script, ttp2, voice=tts_voice, rate=f"+{need}%")
                        if ok2:
                            d2, _ = ffprobe_info(ttp2)
                            if d2 and d2 < dur_tts:
                                ttp, dur_tts = ttp2, float(d2)
                    if dur_tts > total_dur + 1.2:
                        log(f"  第{idx}条 AI配音({dur_tts:.1f}s)超出成片时长({total_dur:.1f}s)，本条回退原声")
                    else:
                        tts_path = ttp
                        log(f"  第{idx}条 AI配音 {dur_tts:.1f}s（成片 {total_dur:.1f}s）")
                else:
                    log(f"  第{idx}条 AI配音失败({tts_err})，回退原声")

            bgm = bgms[(k % len(bgms))] if (use_bgm and bgms) else None
            _render_mix(clips, out_mp4, ass_path if use_sub else None, bgm,
                        tts_path, total_dur, W, H, tmpd)
        finally:
            try:
                shutil.rmtree(tmpd, ignore_errors=True)
            except BaseException:
                pass

        # 封面（取钩子镜头静帧，叠加标题）
        if make_cover_flag:
            try:
                hc = clips[0]
                ct = hc["start"] + min(0.8, hc["dur"] * 0.4)
                short_title_txt = hook_text[:12] or "今日好物推荐"
                # 副标题自动取本片素材里的 2 个卖点/品类词
                sub_terms = []
                src_name = _name_text(hc.get("src_name", ""))
                for kw in sorted(set(hilites), key=len, reverse=True):
                    if kw == label or len(kw) < 2:
                        continue
                    if kw in src_name and kw not in sub_terms:
                        sub_terms.append(kw)
                    if len(sub_terms) >= 2:
                        break
                if len(sub_terms) < 2:
                    for kw in sorted(set(hilites), key=len, reverse=True):
                        if kw == label or len(kw) < 2:
                            continue
                        if any(kw in c["text"] for c in clips) and kw not in sub_terms:
                            sub_terms.append(kw)
                        if len(sub_terms) >= 2:
                            break
                sub = " · ".join(sub_terms[:2]) if sub_terms else "今日好物推荐"
                make_cover(hc["src"], ct, cover_jpg, short_title_txt, sub, tag=tag_line, W=W, H=H)
            except Exception as ex:
                log("  封面生成失败: " + str(ex)[:80])

        res = {
            "stage": "混剪", "name": out_base, "status": "完成", "out": os.path.basename(out_mp4),
            "cover": os.path.basename(cover_jpg) if os.path.exists(cover_jpg) else "",
            "hook": hook_text, "tag": tag_line,
            "sources": sorted({c["src_name"] for c in clips}),
            "clips": len(clips), "dur": round(total_dur, 1),
            "voice": "AI配音" if (voice_mode == "tts" and tts_path) else "原声",
            "path": out_mp4,
        }
        results.append(res)
        if on_result:
            try:
                on_result(res)
            except Exception:
                pass
        log(f"  ✓ 混剪{idx:02d} 完成：{len(clips)}个镜头 / {total_dur:.1f}s / 来源{len(set(c['src_name'] for c in clips))}条素材 / {tag_line}")
    return results


def _render_mix(clips, out_mp4, ass_path, bgm, tts_path, total_dur, W, H, tmpd):
    ff = CFG["ffmpeg"]
    cmd = [ff, "-y"]
    audio_flags = []
    for c in clips:
        cmd += ["-ss", f"{c['start']:.3f}", "-t", f"{c['dur']:.3f}", "-i", c["src"]]
        _, has_a = ffprobe_info(c["src"])
        audio_flags.append(has_a)
    bgm_idx = None
    tts_idx = None
    if bgm:
        bgm_idx = len(clips) + (0 if not tts_path else 1)
        # 先占位，后面统一按输入顺序重算
    # 输入顺序：clips..., tts?, bgm?
    n_inputs = len(clips)
    tts_idx = None
    if tts_path:
        tts_idx = n_inputs
        cmd += ["-i", tts_path]
        n_inputs += 1
    bgm_idx = None
    if bgm:
        bgm_idx = n_inputs
        cmd += ["-stream_loop", "-1", "-i", bgm]
        n_inputs += 1

    parts = []
    vlabels, alabels = [], []
    size_cache = {}
    for i, c in enumerate(clips):
        vchain = ["setpts=PTS-STARTPTS", "fps=30"]
        regs = c.get("src_regions") or {}
        sub = regs.get("subtitle")
        wm = regs.get("watermark")
        if sub or wm:
            if c["src"] not in size_cache:
                size_cache[c["src"]] = _video_size(c["src"])
            sw, sh = size_cache[c["src"]]
            if sw >= 16 and sh >= 16:
                if sub:
                    # 裁掉底部旧字幕带（与原片 crop 模式同一套保留比例）
                    if wm:
                        vchain += _delogo_filters(wm, sw, sh)
                    keep_h = max(int(sh * 0.60), min(sh - 8, int((sub[1] - 0.012) * sh)))
                    keep_h = (keep_h // 2) * 2
                    keep_w = int(round(keep_h * sw / sh / 2.0) * 2)
                    keep_w = max(16, min(sw, keep_w))
                    cx = (sw - keep_w) // 2
                    vchain.append(f"crop={keep_w}:{keep_h}:{cx}:0")
                elif wm:
                    vchain += _delogo_filters(wm, sw, sh)
        vchain += [f"scale={W}:{H}:force_original_aspect_ratio=increase",
                   f"crop={W}:{H}", "setsar=1"]
        parts.append(f"[{i}:v]" + ",".join(vchain) + f"[v{i}]")
        vlabels.append(f"[v{i}]")
        if tts_idx is None:
            if audio_flags[i]:
                parts.append(f"[{i}:a]asetpts=PTS-STARTPTS,aresample=44100,"
                             f"aformat=channel_layouts=stereo,atrim=0:{c['dur']:.3f}[a{i}]")
            else:
                parts.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{c['dur']:.3f}[a{i}]")
            alabels.append(f"[a{i}]")
    if tts_idx is not None:
        parts.append("".join(vlabels) + f"concat=n={len(clips)}:v=1:a=0[vc]")
    else:
        parts.append("".join(v + a for v, a in zip(vlabels, alabels)) +
                     f"concat=n={len(clips)}:v=1:a=1[vc][ac]")
    if ass_path:
        # 使用相对文件名，cwd=tmpd，避免 Windows 冒号转义问题
        parts.append("[vc]ass=sub.ass[vout]")
    else:
        parts.append("[vc]null[vout]")

    # 音频：原声 或 AI配音 或完全静音，再叠 BGM
    if tts_idx is not None:
        parts.append(f"[{tts_idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
                     f"apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f},"
                     f"loudnorm=I=-15:TP=-1.5:LRA=11[voice]")
    elif any(audio_flags):
        parts.append(f"[ac]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
                     f"loudnorm=I=-15:TP=-1.5:LRA=11[voice]")
    else:
        parts.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{total_dur:.3f}[voice]")
    if bgm_idx is not None:
        parts.append(f"[{bgm_idx}:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
                     f"volume=0.16,afade=t=in:st=0:d=1.0,"
                     f"afade=t=out:st={max(0, total_dur-1.4):.2f}:d=1.4[bgm]")
        # normalize=0：保持人声原音量，只把 BGM 压在下面（默认 normalize=1 会把人声拉低一半）
        parts.append("[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                     "alimiter=limit=0.95[aout]")
    else:
        parts.append("[voice]alimiter=limit=0.95[aout]")

    fc = ";".join(parts)
    cmd += ["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
            "-t", f"{total_dur:.3f}", "-movflags", "+faststart", out_mp4]
    r = subprocess.run(cmd, cwd=tmpd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="ignore", timeout=600)
    if r.returncode != 0 or not os.path.exists(out_mp4):
        raise RuntimeError("混剪渲染失败: " + (r.stderr or r.stdout or "")[-300:])
