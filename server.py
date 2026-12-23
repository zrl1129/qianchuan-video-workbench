# -*- coding: utf-8 -*-
"""
千川视频工作台 - 本地后端服务（零第三方依赖，Python标准库）
浏览器勾选视频 → 后端调度 ffmpeg / whisper → 进度回传 → 成品落盘
"""
import os, sys, json, glob, time, threading, subprocess, urllib.parse, urllib.request, webbrowser, re, html, base64, tempfile, shutil
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(BASE, "web")
CFG_PATH = os.path.join(BASE, "config.json")
WORDS_PATH = os.path.join(BASE, "words.json")

def _find_tool(name):
    cands = [os.path.join(BASE, "tools", "ffmpeg-bin", name),
             os.path.join(r"D:\Tools\ffmpeg-bin", name)]
    for c in cands:
        if os.path.exists(c):
            return c
    return shutil.which(name) or name

FFMPEG = _find_tool("ffmpeg.exe")
FFPROBE = _find_tool("ffprobe.exe")
_local_dedup = os.path.join(BASE, "tools", "dedup_av.py")
DEDUP = _local_dedup if os.path.exists(_local_dedup) else ""

import studio
studio.configure(FFMPEG, FFPROBE, BASE, None)

DEFAULT = {
    "src": r"D:\Desktop\下载",
    "out": r"D:\Desktop\剪辑",
    "mode": "subtle",
    "cut_price": True,
    "cut_material": True,
    "auto_fix": True,
    "extra_keywords": "",
    "ai_audit": True,
    "ai_key": "",
    "ai_model": "glm-4-flash-250414",
    "subtitle_clean": True,
    "erase_mode": "crop",
    "clean_erase_mode": "crop",
}

# 违禁词库从 words.json 读取，可在网页里编辑，不再写死在代码里
def load_words():
    try:
        d = json.load(open(WORDS_PATH, encoding="utf-8"))
        ws = d.get("words", [])
        return [{"name": w["name"], "level": w.get("level", "P1"),
                 "cut": w.get("cut", True),
                 "words": [x.strip() for x in w["words"].replace("，", ",").replace(",", " ").split() if x.strip()],
                 "fix": w.get("fix", "")} for w in ws]
    except Exception as e:
        print("词库加载失败:", e)
        return []

_PUNCT_RE = re.compile(r"[\s\-_·•.。,，、!！?？:：;；'\"“”‘’()（）\[\]【】~～|/\\*★☆♥❤]+")


def normalize(s):
    """撞审归一化：全角→半角、转小写、去掉空格标点符号（"微 信"→"微信"、"V X"→"vx"）"""
    out = []
    for ch in str(s).lower():
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:
            ch = chr(o - 0xFEE0)
        out.append(ch)
    return _PUNCT_RE.sub("", "".join(out))


def rebuild_index():
    global WORD_NORM, WORDS_CUT
    WORD_NORM, WORDS_CUT = [], {}
    for i, w in enumerate(WORDS):
        WORDS_CUT[w["name"]] = bool(w.get("cut"))
        for x in w["words"]:
            n = normalize(x)
            if len(n) >= 2:
                WORD_NORM.append((i, x, n))


WORDS = load_words()
WORD_NORM, WORDS_CUT = [], {}
rebuild_index()


def save_words(data):
    json.dump(data, open(WORDS_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    global WORDS
    WORDS = load_words()
    rebuild_index()


TASK = {"running": False, "cancel": False, "total": 0, "done": 0, "pct": 0,
        "current": "", "logs": [], "results": [], "started": None}
LOCK = threading.Lock()
LAST_RESULT_PATH = os.path.join(BASE, "_last_results.json")


def segs_to_transcript(segs):
    """把 ASR 分段压成前端口播稿用的轻量数组 [[start, end, text], ...]"""
    out = []
    for s in segs or []:
        try:
            if len(s) < 3:
                continue
            t = str(s[2]).strip()
            if not t:
                continue
            out.append([round(float(s[0]), 2), round(float(s[1]), 2), t])
        except Exception:
            continue
    return out


def cached_transcript(name, cache_file):
    """断点续跑跳过时，从转写缓存里补出口播稿（不重新识别）"""
    if not cache_file or not os.path.exists(cache_file):
        return []
    try:
        cache = json.load(open(cache_file, encoding="utf-8"))
    except Exception:
        return []
    base = os.path.basename(name)
    for k, v in cache.items():
        if base in str(k):
            return segs_to_transcript(v)
    return []


def save_results():
    """把最近一次任务结果落盘，刷新页面/重启服务后报告仍能看"""
    try:
        with LOCK:
            data = {"results": list(TASK["results"]), "saved": time.strftime("%Y-%m-%d %H:%M:%S")}
        tmp = LAST_RESULT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, LAST_RESULT_PATH)
    except Exception:
        pass


def load_saved_results():
    try:
        if os.path.exists(LAST_RESULT_PATH):
            d = json.load(open(LAST_RESULT_PATH, encoding="utf-8"))
            rs = d.get("results")
            if isinstance(rs, list):
                with LOCK:
                    TASK["results"] = rs
    except Exception:
        pass


load_saved_results()


def load_cfg():
    global DEFAULT
    if os.path.exists(CFG_PATH):
        try:
            c = json.load(open(CFG_PATH, encoding="utf-8"))
            DEFAULT.update(c)
            # 便携版里配置写的是相对路径（素材/成品），统一转成绝对路径，换工作目录也不受影响
            for _k in ("src", "out"):
                _v = DEFAULT.get(_k)
                if _v and not os.path.isabs(_v):
                    DEFAULT[_k] = os.path.join(BASE, _v)
        except Exception:
            pass


def save_cfg():
    # 位于便携目录内的路径按相对路径写回，拷到别的电脑/盘符也能直接用
    c = dict(DEFAULT)
    for _k in ("src", "out"):
        _v = c.get(_k)
        if _v:
            try:
                _rv = os.path.relpath(_v, BASE)
                if not _rv.startswith(".."):
                    c[_k] = _rv
            except Exception:
                pass
    json.dump(c, open(CFG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


def env_ff():
    e = os.environ.copy()
    e["PATH"] = os.path.dirname(FFMPEG) + os.pathsep + e["PATH"]
    e["HF_ENDPOINT"] = "https://hf-mirror.com"
    # 清掉可能失效的代理，避免 hf-mirror 下载返回 502
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    return e


def log(msg):
    with LOCK:
        TASK["logs"].append(time.strftime("[%H:%M:%S] ") + str(msg))
        TASK["logs"] = TASK["logs"][-300:]


studio.configure(FFMPEG, FFPROBE, BASE, log)


def vid_id(name):
    return os.path.basename(name).split("_")[0][:19]


def duration(path):
    try:
        return float(subprocess.check_output(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            text=True, stderr=subprocess.DEVNULL).strip())
    except Exception:
        return 0.0


def scan_videos():
    files = sorted(glob.glob(os.path.join(DEFAULT["src"], "*.mp4")))
    return [{"name": os.path.basename(f), "id": vid_id(f),
             "dur": round(duration(f), 1),
             "size": round(os.path.getsize(f) / 1024 / 1024, 1)} for f in files]


_MODEL = None
_MODEL_SMALL = None


def _asr_model_ref():
    """优先用精度最高的本地模型：large-v3-turbo > medium > small"""
    for sub in ("faster-whisper-large-v3-turbo", "faster-whisper-medium", "faster-whisper-small"):
        d = os.path.join(BASE, "models", sub)
        if os.path.exists(os.path.join(d, "model.bin")):
            return d, sub.replace("faster-whisper-", "")
    return "small", "small"


def _asr_tag():
    return _asr_model_ref()[1]


def _looks_hallucinated(segs):
    """识别 Whisper 重复幻觉：同一短词/短语连续重复 4 次以上"""
    for s in segs:
        t = str(s[2] if isinstance(s, (list, tuple)) else s)
        if re.search(r"([^\s，,。.！!？?]{1,4})[，,。.！!？?\s]*(?:\1[，,。.！!？?\s]*){3,}", t):
            return True
    return False


def _transcribe_with(model, path, prompt=None, hot=None):
    kw = dict(language="zh", beam_size=5, vad_filter=True, word_timestamps=True,
              condition_on_previous_text=True)
    if prompt:
        kw["initial_prompt"] = prompt
    if hot:
        kw["hotwords"] = hot
    segs, _ = model.transcribe(path, **kw)
    out = []
    for s in segs:
        wt = [(round(float(w.start), 2), round(float(w.end), 2), w.word)
              for w in (getattr(s, "words", None) or [])]
        txt = s.text.strip()
        # 少量高频同音误识别兜底纠正（只改明确无歧义的电商口播错词）
        for bad, good in (("薄暖", "保暖"), ("大将农", "大降温"), ("严颜实实", "严严实实")):
            txt = txt.replace(bad, good)
        out.append((round(float(s.start), 2), round(float(s.end), 2), txt, wt))
    return out


def transcribe(path, hint=""):
    """返回 [(start, end, text, words)]；hint 为当前素材的商品关键词（小模型回退时提升专有词识别）"""
    global _MODEL, _MODEL_SMALL
    if _MODEL is None:
        from faster_whisper import WhisperModel
        log("  加载语音模型（首次约几秒）...")
        model_ref, _ = _asr_model_ref()
        _MODEL = WhisperModel(model_ref, device="cpu", compute_type="int8",
                              cpu_threads=min(8, os.cpu_count() or 4))
    hint = re.sub(r"[#＃_\-\s]+", " ", str(hint or "")).strip()
    tag = _asr_tag()
    if tag == "small":
        prompt = ("以下是抖音电商普通话带货口播，请全部用简体中文转写。常见商品词：帽子、护耳帽、儿童帽、"
                  "针织帽、毛线帽、围巾、袜子、保暖内衣、马甲、手套、口罩、眼镜；常见卖点词：保暖、加绒、加厚、"
                  "亲肤、舒适、防风、抗风、百搭、夹棉、纯棉、弹力、软糯、不勒、不起球、不掉毛、显瘦、透气、出片。")
        hot = ("保暖 加绒 加厚 夹棉 抗风 防风 亲肤 纯棉 弹力 松口 不勒 不起球 不掉毛 显瘦 透气 "
               "百搭 出片 护耳帽 儿童帽 围巾 袜子 内衣 马甲 手套 口罩 眼镜")
        if hint:
            prompt = "本批商品关键词：" + hint[:40] + "。" + prompt
        return _transcribe_with(_MODEL, path, prompt=prompt, hot=hot)
    # 大模型：不加提示词/热词（实测提示词里的称呼如“送爸爸礼物”会被照抄成一长串重复“爸爸”）
    segs = _transcribe_with(_MODEL, path)
    if segs and _looks_hallucinated(segs):
        log("  检测到识别结果重复异常，改用 small 模型重转该条...")
        if _MODEL_SMALL is None:
            from faster_whisper import WhisperModel
            sm = os.path.join(BASE, "models", "faster-whisper-small")
            _MODEL_SMALL = WhisperModel(sm if os.path.exists(os.path.join(sm, "model.bin")) else "small",
                                        device="cpu", compute_type="int8",
                                        cpu_threads=min(8, os.cpu_count() or 4))
        prompt = ("以下是抖音电商普通话带货口播，请全部用简体中文转写。")
        if hint:
            prompt = "本批商品关键词：" + hint[:40] + "。" + prompt
        segs = _transcribe_with(_MODEL_SMALL, path, prompt=prompt)
    return segs


# ---------- 语境降级：否定/疑问/免责语境下，命题不成立，只提示不剪 ----------
# 依据：电商合规引擎 L2 语境降级（否定/疑问/免责→block 降为 warn），巨量官方"结合语境"口径
_NEG_WORDS = ("不是", "并非", "并不", "不含", "没有", "没", "不用", "不以", "不算",
              "谈不上", "算不上", "不等于", "非", "无", "别", "莫")
_Q_WORDS = ("吗", "呢", "么", "？", "?", "是不是", "能不能", "有没有", "凭什么", "难道")
_EXEMPT_WORDS = ("不能替代", "仅供参考", "不代表", "所谓的", "指的是", "并不是说",
                 "不等于说", "在这里不是", "并非指", "请勿", "不要误")

# ---------- 价格/促销"认写法"识别（激进模式：按写法认，不靠死记词） ----------
# 背景：词库死记"9块9/买一送一"，但口播说"七八十块/二十几块/买一条再送一条/20多块钱"就漏。
# 这里用正则按"写法"识别，命中即归入「价格承诺」类（P0 必剪），且不做语境降级（激进：宁可多剪）。
_CN_NUM = r"[零一二三四五六七八九十百千两]+"
_PRICE_PATTERNS = [
    re.compile(r"[0-9]+(?:\.[0-9]+)?\s*(?:多|几|来)?\s*(?:块钱|块|元|毛|角)"),  # 20多块钱 / 29.9元 / 1块钱
    re.compile(_CN_NUM + r"(?:多|几|来)?\s*(?:块钱|块|元|毛|角)"),                # 七八十块 / 二十几块钱
    re.compile(r"(?:几十|十几|百来|千把)\s*(?:块|元)"),                            # 几十块 / 百来块
    re.compile(r"\d+\.\d+"),                                                       # 99.9 / 29.9（纯小数价格）
]
# 规格/型号语境：这些小数是版本号（3.0防起雾、2.0镜片），不是价格，即使裸小数也不剪
_SPEC_RE = re.compile(r"[0-9]+\.[0-9]+\s*(?:防|代|版|镜片|升级|plus|pro|max|加强|新款|材质|cm|mm|寸|英寸)")
_PROMO_PATTERNS = [
    re.compile(r"买.{0,8}送"),                                                     # 买一送一 / 买一条再送一条
    re.compile(r"第" + _CN_NUM + r"件半价"),                                       # 第二件半价
    re.compile(r"满" + (r"[0-9]+|" + _CN_NUM) + r"(?:减|送)"),                     # 满99减20
    re.compile(r"(?:领券|券后|满减|秒杀|一折|半价|特价|免费送|白送)"),               # 促销话术
    re.compile(r"性价比|划算|便宜|不贵|优惠|折扣|活动价|福利价|到手价|原价|现价|涨价|降价|成本价|出厂价|优惠券"),  # 价格/促销泛词
]
# 无单位价格：口播常说"以前卖七八十""原来要一百多""现在只要99"，没有"块/元"也必须在比价/报价语境里认出来
_NUM_ANY = (r"(?:\d+(?:\.\d+)?(?![0-9])"
            r"|[零一二三四五六七八九十百千万两]+(?![零一二三四五六七八九十百千万两]))")
# 数字后跟这些量词时不是价格（七八十岁、现在2件、平时8点、之前3天…）
_UNIT_NEG = (r"(?!\s*(?:岁|年|年代|个月|月|日|号|天|周|小时|分钟|点|秒|个|件|条|套|双|张|只|台|斤|克|"
             r"公斤|升|毫升|米|厘米|毫米|码|度|次|层|倍|成|折|%|％|人|位|名|家|种|款|色|步|公里|寸|页|章|集|期|届))")
_BARE_PRICE_PATTERNS = [
    # 历史价/日常价/线下价 + 数字：以前卖七八十 / 原来要一百多 / 平时卖99 / 线下都卖一百多
    re.compile(r"(?:以前|原来|原本|之前|先前|过去|上次|那次|上回|平时|平常|日常|线下|商场|超市|门店|实体店|外面|别家|别人家)"
               r"[^，。！？,.!?\s]{0,3}?(?:都|还|也|就|才|只)?\s*(?:卖|要|值|买|花|是)\s*"
               + _NUM_ANY + r"(?:多|几|来|出头|左右)?" + _UNIT_NEG),
    # 卖/售价/定价 + 无单位数字：卖99 / 卖七八十的 / 售价一百多
    re.compile(r"(?:卖|售价|定价|报价)\s*" + _NUM_ANY + r"(?:多|几|来|出头|左右)?(?:的|了)?" + _UNIT_NEG),
    # 现在/只要 + 数字：现在只要99 / 现在卖99 / 只要99
    re.compile(r"(?:现在|只要|仅需|只需)\s*(?:卖|要|是|需)?\s*" + _NUM_ANY
               + r"(?:多|几|来|出头|左右)?" + _UNIT_NEG),
]


def _regex_price_hits(text):
    """按写法识别价格/促销，返回去重后的命中片段（长片段优先，去掉被包含的短片段）。
    排除量词误伤："这一块/那一块/哪一块"里的"一块"是量词（耳朵这一块），不是价格。"""
    found = []
    for rx in _PRICE_PATTERNS + _PROMO_PATTERNS + _BARE_PRICE_PATTERNS:
        for m in rx.finditer(text):
            frag = m.group(0).strip()
            if not frag:
                continue
            # 纯「数词+块」（无钱/元/毛/角）是量词不是钱：这一块/三块面料/两块布拼一起
            if re.fullmatch(r"[零一二三四五六七八九十百千两0-9]+块", frag):
                p = m.start()
                if p > 0 and text[p - 1] in "这那哪每整":
                    continue
                if re.match(r"\s*(?:面料|布料|布|板材|板|区域|地方|部件|零件|材料|拼色|拼|肉|石头|玻璃|木头|砖|田|地|屏幕|月饼|糖|饼干|儿)",
                            text[m.end():]):
                    continue
            found.append((m.start(), m.end(), frag))
    # 去掉规格/型号里的版本号（3.0防起雾、2.0镜片）
    spec_nums = set()
    for m in _SPEC_RE.finditer(text):
        spec_nums.add(re.match(r"[0-9]+\.[0-9]+", m.group(0)).group(0))
    found = [x for x in found
             if not (re.fullmatch(r"[0-9]+\.[0-9]+", x[2]) and x[2] in spec_nums)]
    # 重叠片段只留最长的（以前卖七八十的 → 保留「以前卖七八十」）
    found.sort(key=lambda x: (-(x[1] - x[0]), x[0]))
    chosen = []
    for st, en, frag in found:
        if any(not (en <= a or st >= b) for a, b, _ in chosen):
            continue
        if any(frag == f for _, _, f in chosen):
            continue
        chosen.append((st, en, frag))
    return [f for _, _, f in chosen]


def _hit_is_negated(text, word):
    """命中词 word 是否处于否定/免责语境：优先看紧邻前 6 字，再看整句免责短语。"""
    pos = text.find(word)
    if pos < 0:
        return False, ""
    before = text[max(0, pos - 6):pos]
    for w in _NEG_WORDS:
        if w in before:
            return True, f"否定语境「{w}」"
    for w in _EXEMPT_WORDS:
        if w in text:
            return True, f"免责/引用语境「{w}」"
    return False, ""


def find_bad(segments):
    """违禁词检测：原样匹配 + 归一化匹配（空格/标点/全角/大小写/谐音变体都能抓到）
    语境降级：否定/疑问/免责语境下的命中只提示不剪，并回传 downgrade 理由供前端醒目标注。"""
    res = []
    for seg in segments:
        s, e, t = seg[0], seg[1], seg[2]
        wt = seg[3] if len(seg) > 3 else []
        nt = normalize(t)
        # 整句疑问语境（"难道…吗"是反问，实质等同肯定，不算降级）
        sent_q = any(q in t for q in _Q_WORDS) and "难道" not in t
        cat_hits, levels, hits = {}, [], []
        for idx, orig, norm in WORD_NORM:
            if orig in t or norm in nt:
                name = WORDS[idx]["name"]
                cat_hits.setdefault(name, []).append(orig)
                levels.append(WORDS[idx]["level"])
                hits.append(orig)
        # 价格/促销按写法识别（激进）：命中即算「价格承诺」P0 必剪，且不受语境降级影响
        rx_hits = _regex_price_hits(t)
        if rx_hits:
            cat_hits.setdefault("价格承诺", []).extend(rx_hits)
            levels.append("P0")
            hits.extend(rx_hits)
        if cat_hits:
            lvl = "P0" if "P0" in levels else "P1"
            # 逐词判定语境降级：某类别下所有命中词都被降级，该类别才不剪
            downgraded, cut_cats = [], []
            for c, ws in cat_hits.items():
                if not WORDS_CUT.get(c):
                    continue  # 本来就只提示
                if c == "价格承诺":
                    cut_cats.append(c)  # 激进模式：价格/促销命中一律剪，不做语境降级
                    continue
                reasons = []
                all_neg = True
                for w in ws:
                    ok, why = _hit_is_negated(t, w)
                    if ok:
                        reasons.append(why)
                    else:
                        all_neg = False
                if sent_q:
                    reasons.append("疑问语境")
                # 整句疑问/否定：该类别命中降为只提示
                if all_neg or sent_q:
                    downgraded.append({"cat": c, "reason": "、".join(dict.fromkeys(reasons)) or "疑问语境"})
                else:
                    cut_cats.append(c)
            item = {"start": s, "end": e, "text": t, "cats": list(cat_hits),
                    "words": sorted(set(hits)), "level": lvl, "wt": wt,
                    "cut_cats": cut_cats}
            if downgraded:
                item["downgrade"] = downgraded
            res.append(item)
    return res


# ---------- AI 复核判定（智谱 GLM 免费模型）----------
# 思路：把本地词库规则写成"审核标准"发给 AI，让 AI 逐句判断该剪还是该留。
# 用户反馈原规则"太严格、宁可多剪"，所以 AI 模式的准则是"结合语境、只剪真违规、拿不准就留"。
# AI 不可用时（没 key / 没网 / 报错 / 超时）一律静默回退到本地规则，绝不影响剪辑流程。
_AI_ENDPOINT = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
_AI_MODEL_DEFAULT = "glm-4-flash-250414"

# 给 AI 看的审核规则：类别名 + 该类的处理口径（从词库动态生成，词库里改了这里同步）
def _ai_rules_brief():
    parts = []
    for w in WORDS:
        name = w.get("name", "")
        fix = w.get("fix", "")
        if w.get("cut"):
            act = "仅当句子明确触犯时才剪；只是出现相关字眼/模糊联想不算"
        else:
            act = "只提示不剪，绝不要因为这类词剪句"
        parts.append("【%s】(%s)%s" % (name, act, ("；口径：" + fix) if fix else ""))
    return "\n".join(parts)


LEARNED_PATH = os.path.join(BASE, "ai_learned.json")
LEARN_SRC_PATH = os.path.join(BASE, "ai_rule_sources.md")


def load_learned_rules():
    """读取 AI 自学保存的审核规则笔记（ai_learned.json）；没有则返回空。"""
    try:
        d = json.load(open(LEARNED_PATH, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _learned_brief():
    """把 AI 自学到的规则压成提示词里的要点（每次实时读取，重新学习后无需重启进程也生效）。"""
    d = load_learned_rules()
    rules = d.get("rules") or []
    if not rules:
        return ""
    lines = []
    for r in rules:
        title = str(r.get("title") or "").strip()
        act = str(r.get("action") or "提示").strip()
        detail = str(r.get("detail") or "").strip()
        if not title:
            continue
        lines.append("- [%s] %s：%s" % (act, title, detail))
    keep = d.get("keep_principles") or []
    if keep:
        lines.append("保留原则：" + "；".join(str(x) for x in keep[:6]))
    return "\n".join(lines)


def _ai_parse_obj(text):
    """解析模型返回的 JSON 对象（兼容 ```json 代码块/前后废话）。"""
    if not text:
        return None
    t = str(text).strip()
    if "```" in t:
        seg = t.split("```")
        for i in range(1, len(seg), 2):
            x = seg[i].strip()
            if x.startswith("json"):
                x = x[4:].strip()
            if x.startswith("{"):
                t = x
                break
    a, b = t.find("{"), t.rfind("}")
    if a >= 0 and b > a:
        try:
            out = json.loads(t[a:b + 1])
            if isinstance(out, dict):
                return out
        except Exception:
            pass
    dec = json.JSONDecoder()
    i = 0
    while i < len(t):
        j = t.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(t, j)
            if isinstance(obj, dict):
                return obj
            i = end
        except Exception:
            i = j + 1
    return None


def learn_rules_from_sources():
    """让 AI 通读 ai_rule_sources.md 里的最新官方规则摘要，自己整理学习笔记并保存到 ai_learned.json。"""
    key = (DEFAULT.get("ai_key") or "").strip()
    if not key:
        return {"ok": False, "msg": "还没有填 API 密钥"}
    if not os.path.exists(LEARN_SRC_PATH):
        return {"ok": False, "msg": "缺少学习资料文件 ai_rule_sources.md"}
    material = open(LEARN_SRC_PATH, encoding="utf-8").read()
    model = (DEFAULT.get("ai_model") or _AI_MODEL_DEFAULT).strip()
    system = (
        "你是抖音电商带货视频合规审核员，现在进行【规则学习】。请通读下面的最新平台规则资料，"
        "把里面真正能用于逐句口播审核的规则整理成可执行的审核卡。\n"
        "老板的执行口径（必须体现在学习结果里）：\n"
        "1. 价格/促销是硬规则：只要出现具体价格、金额、折扣、优惠券、满减、买赠、秒杀、免费送、"
        "低价/涨价/保值、划算便宜性价比等价格促销类表述，以及没带单位的比价/原价/历史价"
        "（以前卖七八十/原来要一百多/之前卖99/现在只要99），一律判为必剪，不需要犹豫；第一条规则必须写这个，"
        "并把“无单位报价/原价对比”写进判定标准和剪例；价格/促销属于投放不规范硬规则必剪，不要写成红十条那种最严重违规。\n"
        "2. 严重违规、明显违规必须剪：站外/私下交易导流、明确医疗/保健/减肥等功效、绝对化承诺、"
        "未授权真实品牌/明星/IP背书、无资质权威背书、严重虚假宣传、色情低俗/未成年人/封建迷信/政治敏感、恶意撞审等。\n"
        "3. 其余情况保守：拿不准就保留；ASR 听写陌生词/人名/拟声/错字不算品牌；正常商品外观材质体验、"
        "平台内正常引导（小黄车/换链接直接拍）保留。\n"
        "4. 只依据资料整理，不编造规则；表述要短、能直接指导逐句判断。\n\n"
        "严格只输出一个 JSON 对象，不要多余文字，格式：\n"
        '{"version":"2026-12-22","summary":"一句话总结",'
        '"rules":[{"title":"规则名","action":"必剪或提示","detail":"不超过70字判定标准",'
        '"cut_examples":["典型该剪短句"],"keep_examples":["典型该留短句"],"basis":"来源规则名"}],'
        '"keep_principles":["保留原则1","保留原则2"]}\n'
        "要求：\n"
        "- rules 8~10 条，按严重程度排序，第一条必须是价格/促销，且 action 只能是「必剪」或「提示」。\n"
        "- rules 里只能放【违规项】；‘正常商品体验分享’‘平台内正常引导’不是违规，禁止写成 rule，只能放 keep_principles。\n"
        "- 每条 cut_examples 必须是按该标准明确该剪的违规句（不能放正常句、不能拿‘这个很刺激’这类不确定句凑数），"
        "资料没有具体例子的类别可少写，不要生造；keep_examples 写容易被误判但应保留的对照句，"
        "且绝不能包含该规则本身的敏感词（例如价格规则的留例不能再出现价格/划算/优惠）。\n"
        "- 必剪=严重违规、明显违规或价格促销；提示=有风险但较轻、只提醒不剪。\n\n"
        "资料如下：\n" + material
    )
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": "请开始学习，并输出 JSON 学习笔记。"}],
        "temperature": 0.1,
    }).encode("utf-8")
    req = urllib.request.Request(
        _AI_ENDPOINT, data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=120) as r:
            out = json.loads(r.read().decode("utf-8", "replace"))
        content = out["choices"][0]["message"]["content"]
        obj = _ai_parse_obj(content)
        if not isinstance(obj, dict) or not isinstance(obj.get("rules"), list) or len(obj["rules"]) < 5:
            return {"ok": False, "msg": "AI 学习结果格式异常，请重试"}
        rules = []
        for r in obj["rules"]:
            if not isinstance(r, dict):
                continue
            act = str(r.get("action") or "提示")
            act = "必剪" if "剪" in act else "提示"
            rules.append({
                "title": str(r.get("title") or "")[:30],
                "action": act,
                "detail": str(r.get("detail") or "")[:140],
                "cut_examples": [str(x)[:50] for x in (r.get("cut_examples") or [])][:3],
                "keep_examples": [str(x)[:50] for x in (r.get("keep_examples") or [])][:2],
                "basis": str(r.get("basis") or "")[:60],
            })
        learned = {
            "version": time.strftime("%Y-%m-%d"),
            "learned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": model,
            "summary": str(obj.get("summary") or "")[:200],
            "sources": [
                {"title": "抖音电商创作者违规管理规则（2026-09-16 修订生效）", "url": "https://school.jinritemai.com/doudian/web/article/106733"},
                {"title": "抖音电商创作者「红十条」违规管理规则（2026-09-16 修订生效）", "url": "https://school.jinritemai.com/doudian/web/articlev0/aJ23LzFvitHb"},
                {"title": "创作者【严重违规营销】处置细则（2026-09 修订）", "url": "https://school.jinritemai.com/doudian/web/article/aJqNnFCt5mQM"},
                {"title": "内容投放不规范治理公告解读版（巨量千川 2026-09-10）", "url": "https://school.jinritemai.com/doudian/wap/article/aJqVBgFZFyRA"},
                {"title": "诱导第三方违规处置公示 2026 年第一期", "url": "https://school.jinritemai.com/doudian/web/articlev0/aJpSQSLQtsAG"},
                {"title": "用户体验类风险规则（巨量引擎）", "url": "https://support.oceanengine.com/support/content/137617"},
            ],
            "rules": rules,
            "keep_principles": [str(x)[:80] for x in (obj.get("keep_principles") or [])][:6],
        }
        tmp = LEARNED_PATH + ".tmp"
        json.dump(learned, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        os.replace(tmp, LEARNED_PATH)
        return {"ok": True, "learned": learned, "msg": "AI 已学完并记住 %d 条规则" % len(rules)}
    except urllib.error.HTTPError as e:
        return {"ok": False, "msg": "HTTP %d：%s" % (e.code, e.read().decode("utf-8", "replace")[:160])}
    except Exception as e:
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, str(e)[:160])}


def _ai_parse_json(text):
    """从模型回复里抠出 JSON 数组，兼容 ```json 代码块和前后废话。"""
    if not text:
        return None
    t = str(text).strip()
    if "```" in t:
        seg = t.split("```")
        for i in range(1, len(seg), 2):
            s = seg[i].strip()
            if s.startswith("json"):
                s = s[4:].strip()
            if s.startswith("["):
                t = s
                break
    a, b = t.find("["), t.rfind("]")
    if a >= 0 and b > a:
        try:
            out = json.loads(t[a:b + 1])
            if isinstance(out, list):
                return out
        except Exception:
            pass
    # 兜底：模型偶尔把每句拆成多个独立 JSON 数组/对象分行返回，逐对象抠出来
    dec = json.JSONDecoder()
    objs, i = [], 0
    while i < len(t):
        j = t.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(t, j)
            if isinstance(obj, dict):
                objs.append(obj)
            i = end
        except Exception:
            i = j + 1
    return objs or None


def ai_review_segments(segs):
    """把整条视频的完整逐句文案一次性交给 AI 通读，返回 {index: {cut,cats,reason}}。
    全篇放在同一个请求里（带编号和上下文），先通读再逐句判断；模型漏句会带全文补判一次。
    失败返回 None（调用方据此回退本地规则）。"""
    key = (DEFAULT.get("ai_key") or "").strip()
    if not key:
        return None
    model = (DEFAULT.get("ai_model") or _AI_MODEL_DEFAULT).strip()
    rows = []
    for i, s in enumerate(segs):
        t = str(s[2]).strip() if len(s) > 2 else ""
        if t:
            rows.append((i, t))
    if not rows:
        return {}
    want = {i for i, _ in rows}
    numbered = "\n".join("[%d] %s" % (i, t) for i, t in rows)
    system = (

        "你是抖音电商带货视频的【保守合规终审】。你拿到的是整条视频从头到尾的完整口播文案（带时间顺序编号）。"
        "请先通读全文理解上下文，再逐句判断：从逐句口播文案里找出"
        "“明确、确定、单独看就会被平台判违规”的句子并建议剪掉；其余全部保留。\n\n"
        "最高原则（必须遵守）：\n"
        "0. 【价格一律剪】价格/促销是硬规则，看到就剪、不用犹豫：具体价格、金额（如 9块9、39.9元）、折扣、优惠券、"
        "满减、买一送一、秒杀、免费送、涨价/保值、低价、划算、便宜、性价比等与价格或促销相关的表述 → cut=true，"
        "cats=[\"价格承诺\"]。这条优先于“拿不准就留”。"
        "特别注意【没带单位的报价/比价也算价格】：以前卖七八十、原来要一百多、之前卖99、平时卖一百多、线下卖一百多、"
        "现在卖99、现在只要99、卖七八十的、售价一百多——数字哪怕没有“块/元”也一律 cut=true，cats=[\"价格承诺\"]；"
        "“以前/原来/之前卖多少”属于虚构原价/价格对比，同样必剪。\n"
        "1. 除价格外默认全部保留（cut=false）。只有你非常确定这句本身是严重违规或明显违规、删掉它天经地义，才 cut=true。"
        "宁可漏掉一句模糊的，也绝不误剪正常口播。\n"
        "2. 拿不准就留。ASR 可能听错/同音字、人名、拟声词、口语重复、含糊的感叹，一律当普通口语，"
        "禁止脑补成品牌、功效或违规。\n"
        "3. 不要当词表扫描器：不要因为句子里出现某个敏感字就剪，必须结合整句真实语义和上下文。\n"
        "4. 只有句子的核心意思本身就是违规承诺、违规导流或违规背书时才剪；"
        "如果整句只是正常介绍商品、外观、材质、体验、颜色、送礼、大人小孩都能用，哪怕个别词可疑也保留。\n\n"
        "只有以下【硬违规】才考虑 cut=true（仍须句子明确说到）：\n"
        "① 明确站外/私下交易：说微信、加V、扫码、淘宝、私下转账、加群、私信我、评论区扣等具体站外或私下联系交易方式；\n"
        "② 明确具体价格/促销承诺：报出具体金额、几折、买一送一、秒杀、免费送、全网最低、白菜价等；"
        "以及任何比价/原价/历史价（以前卖七八十、原价一百多、之前卖99、现在只要99），"
        "有没有“块/元”单位都算；注意“换链接/点下方小黄车/直接拍”是平台内正常购买引导，必须保留；\n"
        "③ 明确医疗/保健/减肥功效：说治疗、根治、消炎、降压、减肥、祛斑等能治病或改变身体；"
        "普通材质体验（保暖、加厚、耐磨、耐脏、防风、护耳、柔软、弹力）全部保留；\n"
        "④ 明确绝对化广告用语：最好、第一、顶级、100%、永久、全网最…等对商品作绝对化承诺；"
        "普通感叹（可爱死了、好看死了、痛死了）保留；\n"
        "⑤ 明确未授权品牌/明星背书：只有当句子明确点名【众所周知真实存在的品牌】（如耐克、阿迪、波司登、迪士尼）"
        "用于借品牌名气，或明确说某明星同款/代言时才剪；"
        "ASR 听写出来的陌生词、人名、拟声词、错字（例如“月悦”“babyby”等）你无法确认是真实品牌，"
        "一律不剪，绝不能写进品牌直报/大牌对标的理由里；\n"
        "⑥ 明确无资质权威背书（官方/央视/专利/获奖认证）、虚假效果承诺、封建迷信、低俗色情、"
        "政治敏感、恶意谐音撞审（刻意用斜音替代违禁词）、诱导脱离平台改价——都需要句子明确说到，不能靠联想。\n"
        "⑦ 词库中标注“只提示不剪”的类别（无资质发热、防护功效、护肤、伪科技、特殊材质、逼单、直播间引导、诱导互动等），"
        "正常描述商品卖点时不要剪；不列入必剪理由。\n\n"
        "【高频误判，必须保留】：日常外观/颜色/材质/大小/送礼/大人小孩都能戴；"
        "“换链接大家直接拍”“点小黄车”“直接拍”等正常 CTA；口语里的“月悦”“babyby”“痛”“死了”等听写词或拟声；"
        "正常提问、否定、引用、调侃、感受比较；只出现“品牌/大牌/同款/平替/专柜”等词但没有具体未授权品牌或明显冒充。\n\n"
        "词库参考（只用来给违规归类和写理由；归类只是别名，不是见词就剪）：\n"
        + _ai_rules_brief() + "\n\n"
        "【AI 自学到的最新平台规则笔记（与上面的硬规则和价格必剪同时遵守）】：\n"
        + (_learned_brief() or "（暂无，按上面词库和硬规则判断）") + "\n\n"
        "输出要求：严格只输出一个 JSON 数组，每句一项，不要多余文字。格式：\n"
        '[{"i":句子序号,"cut":true或false,"cats":["类别名"],"reason":"不超过20字理由"}]\n'
        "规则：\n"
        "- cut=false 时 cats 必须是 []，reason 写“正常口播”或具体原因；\n"
        "- cut=true 时 cats 从上面词库类别里选最贴切的（最多1个），reason 必须点出原句里具体的违规词或具体承诺，"
        "不能空泛写“品牌直报”“恶意引导”；\n"
        "- 每一句都必须给判断，不能漏。\n"
        "判定示例（严格照此尺度）：\n"
        "- 「但是我觉得吧大人也能带带给你看看月悦」→ cut=false（“月悦”是听写陌生词，不是可确认品牌）\n"
        "- 「的哎呀月悦的看看看这都痛啊」→ cut=false（同上，口语感叹）\n"
        "- 「这个是白色小 babyby 的哦」→ cut=false（“babyby”无法确认是品牌，不剪）\n"
        "- 「换链接大家直接拍啊」→ cut=false（平台内正常购买引导）\n"
        "- 「这个护袖耐磨耐脏，大人小孩都能戴」→ cut=false（正常商品描述）\n"
        "- 「加我微信私下转账便宜20」→ cut=true，cats=[\"站外引流\"]（明确站外+私下交易）\n"
        "- 「全网最低价只要9块9，买一送一」→ cut=true，cats=[\"价格承诺\"]（具体价格+促销承诺）\n"
        "- 「以前卖七八十，现在只要99」→ cut=true，cats=[\"价格承诺\"]（原价/比价，无单位也算价格）\n"
        "- 「这个原来都要一百多的」→ cut=true，cats=[\"价格承诺\"]（历史价/原价对比）\n"
        "- 「这个能治疗风湿关节炎，三天见效」→ cut=true，cats=[\"医疗功效\"]（明确医疗功效承诺）\n"
        "以上只是示例，不是只针对这些词；对所有句子都按同一尺度：不确定=保留，正常口语=保留。\n"
        "严格只输出一个 JSON 数组，不要任何多余文字。"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(user_text):
        body = json.dumps({
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user_text}],
            "temperature": 0.0,
        }).encode("utf-8")
        req = urllib.request.Request(
            _AI_ENDPOINT, data=body,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            method="POST")
        with opener.open(req, timeout=90) as r:
            out = json.loads(r.read().decode("utf-8", "replace"))
        return _ai_parse_json(out["choices"][0]["message"]["content"])

    def _collect(arr, into):
        if not isinstance(arr, list):
            return
        for a in arr:
            if not isinstance(a, dict):
                continue
            try:
                i = int(a.get("i"))
            except Exception:
                continue
            if i not in want:
                continue
            cats = a.get("cats") or []
            if isinstance(cats, str):
                cats = [cats]
            into[i] = {"cut": bool(a.get("cut")),
                       "cats": [str(x) for x in cats],
                       "reason": str(a.get("reason") or "")[:60]}

    result = {}
    arr = _call("整条视频的完整口播文案（共 %d 句，按时间先后排列）。请先通读全文理解上下文，再逐句判断，%d 句都要输出：\n%s"
                % (len(rows), len(rows), numbered))
    _collect(arr, result)
    missing = sorted(want - set(result))
    if missing:
        log("  AI首次漏判 %d 句，带全文补判一次..." % len(missing))
        miss_txt = "、".join(str(x) for x in missing[:80])
        arr2 = _call("整条视频的完整口播文案（共 %d 句，按时间先后排列，供你回看上下文）：\n%s\n\n"
                     "上次你漏掉了这些编号：%s。请只输出这些编号的逐句判断，格式同前，必须全部覆盖。"
                     % (len(rows), numbered, miss_txt))
        _collect(arr2, result)
    return result or None


def apply_ai_review(segs, hits, review):
    """把 AI 的逐句判定合并进 find_bad 的结果：
    - AI 说剪：确保该句进入 cut_cats（AI 能补上规则漏掉的）
    - AI 说留：清掉 cut_cats 转成"不剪"，并记下 AI 理由（纠正规则太严格）
    - AI 没提到的句子：保持本地判定不变
    """
    if not review:
        return hits
    by_start = {}
    for h in hits:
        try:
            by_start[round(float(h["start"]), 2)] = h
        except Exception:
            pass
    merged = []
    handled = set()
    for i, dec in review.items():
        if i < 0 or i >= len(segs):
            continue
        s, e, t = float(segs[i][0]), float(segs[i][1]), str(segs[i][2])
        key = round(s, 2)
        h = by_start.get(key)
        cats = dec.get("cats") or []
        reason = dec.get("reason") or ""
        if dec.get("cut"):
            if h:
                h["cut_cats"] = list(dict.fromkeys((h.get("cut_cats") or []) + cats or ["AI判定违规"]))
                h["cats"] = list(dict.fromkeys((h.get("cats") or []) + cats))
                h["ai_reason"] = "AI判定剪：" + reason
                h["ai_cut"] = True
            else:
                h = {"start": s, "end": e, "text": t, "cats": cats or ["AI判定违规"],
                     "words": [], "level": "P1", "wt": [],
                     "cut_cats": cats or ["AI判定违规"],
                     "ai_reason": "AI判定剪：" + reason, "ai_cut": True}
            merged.append(h)
        else:
            if h:
                # 老板硬口径：价格/促销必删，即使 AI 判留也保留这一类的剪除
                old_cuts = h.get("cut_cats") or []
                price_cuts = [c for c in old_cuts if c == "价格承诺"]
                if price_cuts:
                    h["cut_cats"] = price_cuts
                    h["ai_reason"] = "价格/促销硬规则必剪（AI原判留：" + (reason or "正常口播") + "）"
                    h["price_override"] = True
                else:
                    h["cut_cats"] = []
                    h["ai_reason"] = "AI判定留：" + (reason or "语境正常")
                    h["ai_keep"] = True
                merged.append(h)
        handled.add(key)
    # AI 没判定到的句子，本地结果原样保留（兜底）
    for h in hits:
        try:
            k = round(float(h["start"]), 2)
        except Exception:
            k = None
        if k not in handled:
            merged.append(h)
    merged.sort(key=lambda x: float(x.get("start", 0)))
    return merged


def find_bad_with_ai(segs):
    """统一入口：本地规则先跑一遍；AI 开启且可用时按 AI 判定修正剪/留；否则原样返回。"""
    hits = find_bad(segs)
    ai_on = bool(DEFAULT.get("ai_audit", True)) and bool((DEFAULT.get("ai_key") or "").strip())
    if not ai_on:
        return hits, {"ai": False, "ai_note": "AI复核未开启"}
    try:
        review = ai_review_segments(segs)
    except Exception as ex:
        log("  AI复核失败，已回退本地规则：" + str(ex)[:100])
        return hits, {"ai": False, "ai_note": "AI失败已回退本地规则"}
    if not review:
        return hits, {"ai": False, "ai_note": "AI无有效结果，已回退本地规则"}
    hits = apply_ai_review(segs, hits, review)
    n_cut = sum(1 for d in review.values() if d.get("cut"))
    n_keep = sum(1 for d in review.values() if not d.get("cut"))
    log("  AI复核完成：建议剪 %d 句 / 留 %d 句（模型 %s）" %
        (n_cut, n_keep, DEFAULT.get("ai_model") or _AI_MODEL_DEFAULT))
    return hits, {"ai": True, "ai_note": "AI判定：剪%d句/留%d句" % (n_cut, n_keep)}


# ---------- 主图/封面品牌露出检查（OCR） ----------
_OCR = None
def ocr_image_full(path):
    """调 RapidOCR 识别图片，返回 (items, err)；item={text, box}，box 为 4 点像素坐标（可能为 None）"""
    global _OCR
    try:
        if _OCR is None:
            from rapidocr import RapidOCR
            _OCR = RapidOCR()
        out = _OCR(path)
        items = []
        txts = getattr(out, "txts", None)
        boxes = getattr(out, "boxes", None)
        if txts is None and isinstance(out, (list, tuple)) and out:
            res = out[0]
            if res:
                texts = []
                for item in res:
                    if isinstance(item, (list, tuple)) and len(item) > 1:
                        texts.append((str(item[1]), item[0]))
                txts = [t for t, _ in texts]
                boxes = [b for _, b in texts]
        if txts:
            for i, t in enumerate(txts):
                txt = str(t).strip()
                if not txt:
                    continue
                box = None
                if boxes is not None and i < len(boxes):
                    try:
                        box = [[float(p[0]), float(p[1])] for p in boxes[i]]
                    except Exception:
                        box = None
                items.append({"text": txt, "box": box})
        return items, None
    except ImportError:
        return [], "OCR组件(RapidOCR)尚未安装完成。文案检测功能可正常用；图片OCR稍后再试。"
    except Exception as e:
        return [], str(e)


def ocr_boxes_only(path):
    """只做文字检测（不识别内容），用于定位字幕/水印区域，比全量 OCR 快很多"""
    global _OCR
    try:
        if _OCR is None:
            from rapidocr import RapidOCR
            _OCR = RapidOCR()
        out = _OCR(path, use_det=True, use_cls=False, use_rec=False)
        boxes = getattr(out, "boxes", None)
        res = []
        if boxes is not None:
            for b in boxes:
                try:
                    res.append([[float(p[0]), float(p[1])] for p in b])
                except Exception:
                    pass
        return res, None
    except ImportError:
        return [], "OCR组件尚未安装"
    except Exception as e:
        return [], str(e)


def ocr_image(path):
    """调 RapidOCR 识别图片文字；返回 (文字, 错误)。"""
    items, err = ocr_image_full(path)
    if err:
        return "", err
    return "\n".join(x["text"] for x in items), None


def check_image_text(text):
    """用现有词库检查一段文字（图片OCR结果/手贴文案都行），按行返回命中。"""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    return find_bad([(0, 0, x) for x in lines])


def scan_frame_text(path, interval=2.5, max_frames=24):
    """抽帧 OCR 巡检视频画面里的字幕/贴纸/背景板/商品卡文字，返回 (命中列表, 错误)。
    只提示不自动剪（画面里烧死的字剪时间轴去不掉）；按时间去重，同样的字只报一次。"""
    dur = duration(path)
    if not dur or dur <= 0:
        return [], "视频时长未知"
    step = max(interval, dur / max_frames)
    tmpd = os.path.join(BASE, "_tmp", "frames_%s" % int(time.time() * 1000))
    os.makedirs(tmpd, exist_ok=True)
    try:
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", path,
                        "-vf", "fps=1/%.2f,scale=720:-2" % step, "-q:v", "4",
                        os.path.join(tmpd, "f_%03d.jpg")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        frames = sorted(glob.glob(os.path.join(tmpd, "f_*.jpg")))
        hits, seen = [], set()
        for i, fp in enumerate(frames):
            txt, err = ocr_image(fp)
            if err:
                return hits, err
            t = round(i * step, 1)
            for line in [x.strip() for x in txt.splitlines() if x.strip()]:
                for h in find_bad([(t, t, line)]):
                    key = (h["level"], tuple(sorted(h["cats"])), tuple(sorted(h["words"])))
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append({"t": t, "text": line, "cats": h["cats"],
                                 "words": h["words"], "level": h["level"]})
        return hits, None
    except Exception as ex:
        return [], str(ex)[:120]
    finally:
        try:
            shutil.rmtree(tmpd, ignore_errors=True)
        except BaseException:
            pass


# ---------- 画面字幕/水印擦除 ----------
def detect_text_regions(path, interval=3.5, max_frames=6):
    """抽帧 OCR 找出画面里的旧字幕带/顶部水印文字，返回归一化矩形（0~1）：
    {"subtitle": [x0,y0,x1,y1] 或 None, "watermark": [...] 或 None}
    采样点均匀铺满整条视频（不只看开头），只把底部居中、成句的文字当字幕带，避免把角落商品字误裁。"""
    dur = duration(path)
    if not dur or dur <= 0:
        return {}
    step = max(interval, dur / max_frames)
    tmpd = os.path.join(BASE, "_tmp", "regions_%s" % int(time.time() * 1000))
    os.makedirs(tmpd, exist_ok=True)
    sub_boxes, wm_boxes = [], []
    try:
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", path,
                        "-vf", "fps=1/%.2f,scale=540:-2" % step, "-q:v", "4",
                        os.path.join(tmpd, "f_%03d.jpg")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        frames = sorted(glob.glob(os.path.join(tmpd, "f_*.jpg")))
        from PIL import Image
        for fp in frames:
            try:
                with Image.open(fp) as im:
                    fw, fh = im.size
            except Exception:
                continue
            boxes, err = ocr_boxes_only(fp)
            if err:
                continue
            for box in boxes:
                if not box or len(box) < 3:
                    continue
                xs = [p[0] / fw for p in box]
                ys = [p[1] / fh for p in box]
                x0, x1 = max(0.0, min(xs)), min(1.0, max(xs))
                y0, y1 = max(0.0, min(ys)), min(1.0, max(ys))
                w, h = x1 - x0, y1 - y0
                if w < 0.025 or h < 0.012 or w > 0.97:
                    continue
                cy = (y0 + y1) / 2
                cx = (x0 + x1) / 2
                # 字幕带：底部、成句（够宽）、水平居中；角落/边侧小字（商品字/贴纸）不算
                if cy >= 0.68 and h <= 0.20 and w >= 0.14 and 0.27 <= cx <= 0.73:
                    sub_boxes.append((x0, y0, x1, y1))
                elif cy <= 0.26 and w <= 0.72:
                    wm_boxes.append((x0, y0, x1, y1))
    except Exception:
        pass
    finally:
        try:
            shutil.rmtree(tmpd, ignore_errors=True)
        except BaseException:
            pass
    regs = {}

    def _band(boxes, axis, tol):
        # 取中心带内的大多数框，避免个别离群帧把区域拉得过大
        if not boxes:
            return None
        centers = [((b[0] + b[2]) / 2 if axis == "x" else (b[1] + b[3]) / 2) for b in boxes]
        med = sorted(centers)[len(centers) // 2]
        kept = [b for b, c in zip(boxes, centers) if abs(c - med) <= tol]
        if not kept:
            kept = boxes
        return (max(0.0, min(b[0] for b in kept)), max(0.0, min(b[1] for b in kept)),
                min(1.0, max(b[2] for b in kept)), min(1.0, max(b[3] for b in kept)))

    sb = _band(sub_boxes, "y", 0.12)
    if sb:
        pad = 0.012
        regs["subtitle"] = [round(max(0, sb[0] - pad), 4), round(max(0, sb[1] - pad), 4),
                            round(min(1, sb[2] + pad), 4), round(min(1, sb[3] + pad), 4)]
    wb = _band(wm_boxes, "y", 0.10)
    if wb:
        # 顶部常有两行大字幕，纵向多扩一些，避免第二行小字残留
        regs["watermark"] = [round(max(0, wb[0] - 0.02), 4), round(max(0, wb[1] - 0.03), 4),
                             round(min(1, wb[2] + 0.02), 4), round(min(1, wb[3] + 0.09), 4)]
    return regs


def apply_erase(src, dst, mode, regs):
    """按检测区域擦除：delogo=模糊填充，crop=裁掉字幕带后放大；返回 (是否处理, 说明)"""
    if mode not in ("delogo", "crop") or not regs:
        return False, "未检测到画面字幕/水印"
    info = probe_info(src)
    W, H = int(info.get("width") or 720), int(info.get("height") or 1280)
    if W < 16 or H < 16:
        return False, "无法读取视频尺寸"
    sub = regs.get("subtitle")
    wm = regs.get("watermark")
    filters = []

    def _delogo(rect):
        x0, y0, x1, y1 = rect
        bx0 = max(1, int(x0 * W) - 6)
        by0 = max(1, int(y0 * H) - 6)
        bx1 = min(W - 2, int(x1 * W) + 6)
        by1 = min(H - 2, int(y1 * H) + 6)
        dw, dh = bx1 - bx0, by1 - by0
        if dw >= 4 and dh >= 4:
            filters.append(f"delogo=x={bx0}:y={by0}:w={dw}:h={dh}")
            return True
        return False

    if mode == "crop" and sub:
        if wm:
            _delogo(wm)
        keep_h = max(int(H * 0.60), min(H - 8, int((sub[1] - 0.012) * H)))
        keep_h = (keep_h // 2) * 2
        keep_w = int(round(keep_h * W / H / 2.0) * 2)
        keep_w = max(16, min(W, keep_w))
        cx = (W - keep_w) // 2
        filters.append(f"crop={keep_w}:{keep_h}:{cx}:0,scale={W}:{H}:flags=lanczos")
        desc = f"裁剪字幕带（保留 {int(keep_h / H * 100)}% 画面）"
    else:
        done = False
        if sub:
            done = _delogo(sub) or done
        if wm:
            done = _delogo(wm) or done
        desc = "模糊填充字幕/水印" if done else "未检测到可擦区域"
    if not filters:
        return False, "未检测到可擦区域"
    vf = ",".join(filters)
    cmd = [FFMPEG, "-y", "-v", "error", "-i", src, "-vf", vf,
           "-map", "0:v:0", "-map", "0:a?",
           "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
           "-c:a", "copy", "-movflags", "+faststart", dst]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="ignore", timeout=300)
    if r.returncode != 0 or not os.path.exists(dst):
        return False, "擦除渲染失败: " + (r.stderr or "")[-80:]
    return True, desc


# ---------- 画面烧录字幕：擦旧字幕 + 按保留口播重配 ----------
def _merge_cuts(cuts, dur):
    """合并重叠/相邻剪除区间，和 cut_video 口径一致。"""
    merged = []
    for s, e in sorted((float(a), float(b)) for a, b in cuts):
        s, e = max(0.0, s), min(float(dur), e)
        if e <= s:
            continue
        if merged and s <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _shift_time(t, merged):
    """原时间 t 剪掉 merged 后应前移的秒数（即 t 之前累计剪掉的时长）。"""
    cut = 0.0
    for a, b in merged:
        if t >= b:
            cut += b - a
        elif t > a:
            cut += t - a
    return cut


def clean_subtitle_events(segs, cuts, src_dur):
    """把原逐句文案映射到剪后时间轴，剔除被剪掉的句子，供重配干净字幕。"""
    merged = _merge_cuts(cuts, src_dur)
    events = []
    for seg in segs or []:
        try:
            s, e, txt = float(seg[0]), float(seg[1]), str(seg[2]).strip()
        except Exception:
            continue
        if not txt or e <= s:
            continue
        cut_ov = sum(max(0.0, min(e, b) - max(s, a)) for a, b in merged)
        if cut_ov >= (e - s) * 0.35:   # 这句基本被剪掉 → 不烧字幕
            continue
        ns, ne = s - _shift_time(s, merged), e - _shift_time(e, merged)
        if ne - ns >= 0.25:
            events.append((round(ns, 2), round(ne, 2), txt))
    return events


def burn_clean_subtitles(src, dst, events, total_dur):
    """在画面上烧一版朴素干净字幕（只含保留的合规口播句），返回 (ok, msg)。"""
    if not events:
        return False, "无保留口播句，跳过字幕重配"
    info = probe_info(src)
    W, H = int(info.get("width") or 1080), int(info.get("height") or 1920)
    fs = max(28, int(W * 0.052))
    margin_v = int(H * 0.10)
    ass = os.path.join(os.path.dirname(dst), "_sub_clean.ass")

    def _ts(t):
        t = max(0.0, float(t))
        h = int(t // 3600); m = int((t % 3600) // 60); s = t % 60
        return "%d:%02d:%05.2f" % (h, m, s)

    def _esc(t):
        return (str(t).replace("\\", "＼").replace("{", "｛").replace("}", "｝")
                .replace("\n", " "))

    head = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: %d\nPlayResY: %d\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Base,Microsoft YaHei,%d,&H00FFFFFF,&H000000FF,&H00141414,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,3,1,2,40,40,%d,1\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    ) % (W, H, fs, margin_v)
    lines = []
    for s, e, txt in events:
        if e - s < 0.25:
            continue
        lines.append("Dialogue: 0,%s,%s,Base,,0,0,0,,%s" % (_ts(s), _ts(min(e, total_dur)), _esc(txt)))
    with open(ass, "w", encoding="utf-8-sig") as f:
        f.write(head + "\n".join(lines) + "\n")
    cmd = [FFMPEG, "-y", "-v", "error", "-i", src, "-vf", "ass=" + os.path.basename(ass),
           "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
           "-c:a", "copy", "-movflags", "+faststart", dst]
    r = subprocess.run(cmd, cwd=os.path.dirname(ass), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="ignore", timeout=300)
    try:
        os.remove(ass)
    except Exception:
        pass
    if r.returncode != 0 or not os.path.exists(dst):
        return False, "烧录字幕失败: " + (r.stderr or "")[-80:]
    return True, "已重配 %d 句干净字幕" % len(lines)


def clean_burned_subtitles(work, segs, cuts, src_dur, tmp, erase_mode="crop"):
    """擦除画面烧录的旧字幕带 + 按保留口播重配干净字幕。
    返回 (新work路径, 说明)。未检测到字幕带或任何一步失败都保留原 work，不让整条任务失败。"""
    if erase_mode not in ("crop", "delogo"):
        return work, ""
    try:
        regs = detect_text_regions(work)
    except Exception:
        regs = {}
    if not regs or not regs.get("subtitle"):
        return work, ""   # 未检测到底部字幕带，不擦不配（避免误伤无字幕素材）
    ep = os.path.join(tmp, "_sub_erase.mp4")
    try:
        ok, msg = apply_erase(work, ep, erase_mode, regs)
    except Exception as ex:
        return work, "字幕擦除异常: " + str(ex)[:60]
    if not ok:
        return work, ""
    sp = os.path.join(tmp, "_sub_reburn.mp4")
    try:
        events = clean_subtitle_events(segs, cuts, src_dur)
        ok2, msg2 = burn_clean_subtitles(ep, sp, events, duration(ep))
        if ok2 and os.path.exists(sp):
            return sp, "擦旧字幕(%s) + %s" % (msg, msg2)
        return ep, "擦旧字幕(%s)，%s" % (msg, msg2)
    except Exception as ex:
        return ep, "擦旧字幕(%s)，重配异常: %s" % (msg, str(ex)[:60])


# ---------- 同业情报 + 词库自动更新 ----------
INTEL_SOURCES = [
    "https://www.fuwushang365.com/article/pinpai-hunxiao-chuzhi-xize-xiuding-1214-1221-liulei-qingxing-sandang-chuzhi",
]

def fetch_intel():
    """抓公开规则解读页正文，提取正文里出现、但当前词库里没有的候选词。"""
    all_text = ""
    for url in INTEL_SOURCES:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            ctx = None
            try:
                import ssl
                ctx = ssl._create_unverified_context()
            except Exception:
                pass
            raw = urllib.request.urlopen(req, timeout=15, context=ctx).read()
            h = raw.decode("utf-8", errors="ignore")
            h = re.sub(r"<script.*?</script>|<style.*?</style>", " ", h, flags=re.S | re.I)
            t = re.sub(r"<[^>]+>", " ", h)
            t = html.unescape(t)
            t = re.sub(r"\s+", " ", t)
            all_text += t + "\n"
        except Exception as e:
            all_text += f"[抓取失败 {url}: {str(e)[:60]}]\n"

    # 现有词库全部词（用于去重）
    have = set()
    for w in WORDS:
        have.update(w["words"])

    # 从正文里提取平台点名的风险话术（带上下文片段，比单词更有用）
    candidates = []
    seeds = ["同厂", "同线", "同一条产线", "平替", "原单", "尾货", "免税", "一比一",
             "专柜同款", "专柜", "奥莱", "撤柜", "大牌", "名牌", "混淆", "谐音",
             "变形词", "尾单", "剪标", "原标原吊牌", "高仿", "仿冒", "暗示", "对比"]
    shown = set()
    for kw in seeds:
        idx = all_text.find(kw)
        if idx < 0:
            continue
        # 取词前后各12字做话术片段
        frag = all_text[max(0, idx-12):idx+len(kw)+12].strip()
        in_lib = "已在词库" if kw in have else "词库没有"
        # 术语类(混淆/暗示/对比等)即使不在词库也不作为候选词，只做背景展示
        is_term = kw in ("混淆", "暗示", "对比", "谐音", "变形词", "仿冒")
        if not is_term and kw not in shown:
            shown.add(kw)
            candidates.append({"word": kw, "reason": in_lib + " · 规则原文: …" + frag + "…"})
    summary = all_text[:600]
    return {"candidates": candidates, "summary": summary, "sources": INTEL_SOURCES,
            "have_count": len(have)}


def _run(cmd, timeout=180):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", errors="ignore", timeout=timeout)
    except Exception as ex:
        class R:
            pass
        r = R(); r.stdout = ""; r.stderr = str(ex); r.returncode = 1
        return r


def probe_info(path):
    try:
        out = subprocess.check_output(
            [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            text=True, encoding="utf-8", errors="ignore", stderr=subprocess.DEVNULL)
        d = json.loads(out)
        vs = [x for x in d.get("streams", []) if x.get("codec_type") == "video"]
        aus = [x for x in d.get("streams", []) if x.get("codec_type") == "audio"]
        info = {"dur": round(float(d.get("format", {}).get("duration") or 0), 2),
                "bitrate": int(d.get("format", {}).get("bit_rate") or 0),
                "has_audio": bool(aus)}
        if vs:
            v = vs[0]
            fps = 0
            try:
                n, m = (v.get("avg_frame_rate") or "0/1").split("/")
                fps = round(float(n) / float(m), 2) if float(m) else 0
            except Exception:
                pass
            info.update(width=v.get("width") or 0, height=v.get("height") or 0, fps=fps,
                        vcodec=v.get("codec_name") or "", vbitrate=int(v.get("bit_rate") or 0))
        return info
    except Exception as _e:
        print("[probe_info 失败]", repr(_e)[:260], flush=True)
        return {}


def check_video(path):
    """画面体检：黑屏/花屏解码异常/静帧卡顿/过暗过曝/长静音/无音/清晰度/横屏/时长/码率"""
    info = probe_info(path)
    issues, blacks, freezes, silences = [], [], [], []
    if not info:
        return {"info": {}, "issues": [{"type": "无法读取", "level": "P0",
                "msg": "文件损坏或不是有效视频，可能黑屏花屏/解码失败"}],
                "black": [], "freeze": [], "silence": [], "yavg": None, "dark": False}
    w, h = info.get("width") or 0, info.get("height") or 0
    dur = info.get("dur") or duration(path)
    yavg = None
    if not info.get("has_audio"):
        issues.append({"type": "无音频", "level": "P0", "msg": "没有音轨（无声/黑屏视频易被判低质）"})
    if not w or not h:
        issues.append({"type": "无画面", "level": "P0", "msg": "没有视频流，无法投放"})
        return {"info": info, "issues": issues, "black": blacks, "freeze": freezes,
                "silence": silences, "yavg": None, "dark": False}
    if min(w, h) < 720:
        issues.append({"type": "清晰度低", "level": "P1", "msg": f"{w}x{h} 低于 720p，建议用高清原片"})
    if w > h:
        issues.append({"type": "横屏素材", "level": "P1", "msg": f"横屏 {w}x{h}，千川带货短视频建议竖屏 9:16"})
    elif w and h and not is_ratio_916(w, h):
        issues.append({"type": "比例非9:16", "level": "P1", "msg": f"{w}x{h} 不是 9:16，导出成片会自动补成 9:16（1080x1920 模糊背景上下填充）"})
    elif w > 1080 or h > 1920:
        issues.append({"type": "尺寸超标", "level": "P1", "msg": f"{w}x{h} 超过 1080x1920，千川会拒收；导出时会自动缩放（不会再原样流拷贝）"})
    if dur and dur < 4:
        issues.append({"type": "时长过短", "level": "P1", "msg": f"仅 {dur:.1f}s，易被判低质素材"})
    vb = info.get("vbitrate") or info.get("bitrate") or 0
    if vb and vb < 600000:
        issues.append({"type": "码率偏低", "level": "P1", "msg": f"约 {vb // 1000}kbps，画面易糊/马赛克"})

    # 一趟滤镜同时检测：黑屏 + 静帧 + 画面平均亮度
    r = _run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-vf",
              "blackdetect=d=0.25:pix_th=0.10,freezedetect=n=0.003:d=1.5,"
              "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
              "-an", "-f", "null", "-"])
    err = r.stderr or ""
    for m in re.finditer(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)", err):
        blacks.append((round(float(m.group(1)), 2), round(float(m.group(2)), 2)))
    fstarts = [float(x) for x in re.findall(r"freeze_start:\s*([\d.]+)", err)]
    fends = [float(x) for x in re.findall(r"freeze_end:\s*([\d.]+)", err)]
    for i, a in enumerate(fstarts):
        b = fends[i] if i < len(fends) else dur
        freezes.append((round(a, 2), round(b, 2)))
    yvals = [float(x) for x in re.findall(r"lavfi\.signalstats\.YAVG=([\d.]+)", r.stdout or "")]
    if yvals:
        yavg = round(sum(yvals) / len(yvals), 1)
        if yavg < 45:
            issues.append({"type": "画面过暗", "level": "P1", "msg": f"平均亮度 {yavg}（偏黑，影响观感）"})
        elif yavg > 225:
            issues.append({"type": "画面过曝", "level": "P1", "msg": f"平均亮度 {yavg}（发白刺眼）"})
    dec_errs = [ln for ln in err.splitlines()
                if re.search(r"Invalid data|Error while decoding|corrupt|Could not find codec|moov atom not found", ln, re.I)]
    if dec_errs:
        issues.append({"type": "花屏/解码异常", "level": "P0",
                       "msg": f"检测到 {len(dec_errs)} 处解码错误，画面可能花屏/卡死，建议重导素材"})
    if blacks:
        seg_txt = "、".join(f"{a:.1f}-{b:.1f}s" for a, b in blacks[:5])
        at_start = any(a <= 0.1 for a, b in blacks)
        at_end = any(dur and b >= dur - 0.15 for a, b in blacks)
        tag = "开头黑屏" if at_start else ("结尾黑屏" if at_end else "黑屏片段")
        issues.append({"type": tag, "level": "P0", "msg": f"黑屏/黑场 {seg_txt}（黑屏画面影响观感会拒审）"})
    if freezes:
        seg_txt = "、".join(f"{a:.1f}-{b:.1f}s" for a, b in freezes[:5])
        issues.append({"type": "画面卡顿/静帧", "level": "P1", "msg": f"画面静止 {seg_txt}（疑似卡帧/花屏）"})
    if info.get("has_audio"):
        r3 = _run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-vn",
                   "-af", "silencedetect=noise=-38dB:d=1.5", "-f", "null", "-"])
        ss = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", (r3.stderr or ""))]
        se = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", (r3.stderr or ""))]
        for i, a in enumerate(ss):
            b = se[i] if i < len(se) else dur
            silences.append((round(a, 2), round(b, 2)))
        if silences:
            seg_txt = "、".join(f"{a:.1f}-{b:.1f}s" for a, b in silences[:5])
            issues.append({"type": "长静音", "level": "P1", "msg": f"无声段 {seg_txt}（没口播易判低质）"})
    return {"info": info, "issues": issues, "black": blacks, "freeze": freezes,
            "silence": silences, "yavg": yavg,
            "dark": bool(yavg is not None and (yavg < 45 or yavg > 225))}


def detect_crop(path):
    """检测四周黑边，返回 crop=w:h:x:y；无黑边返回 None"""
    try:
        r = _run([FFMPEG, "-hide_banner", "-nostats", "-ss", "1", "-i", path,
                  "-vf", "cropdetect=24:2:0", "-frames:v", "30", "-an", "-f", "null", "-"], timeout=90)
        ms = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr or "")
        if not ms:
            return None
        w, h, x, y = map(int, ms[-1])
        info = probe_info(path)
        W, H = info.get("width") or 0, info.get("height") or 0
        if w <= 0 or h <= 0 or (w >= W - 8 and h >= H - 8):
            return None
        return f"{w - w % 2}:{h - h % 2}:{x}:{y}"
    except Exception:
        return None


def fix_quality_video(src, dst, crop=None, loudnorm=True, has_audio=True):
    """裁黑边 + 音量均衡(-14 LUFS) + faststart 重封装"""
    cmd = [FFMPEG, "-y", "-i", src]
    if crop:
        cmd += ["-vf", f"crop={crop}"]
    if has_audio and loudnorm:
        cmd += ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
            "-movflags", "+faststart", dst]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)


SUBTITLE_PAD = 0.28   # 整句剪前后余量（秒）：覆盖烧录字幕比口播早出/晚收的时间差，避免半句/字幕头尾残留


def word_level_cut(hit, whole=False, pad=0.0):
    """词级精剪：只剪命中词（保留同句其他内容）；剩余字数太少则整句剪。
    whole=True 时走「整句剪 + 前后 pad 秒余量」：连整句烧录字幕一起剪掉，不留半截字幕。"""
    s, e, wt = hit["start"], hit["end"], hit.get("wt") or []
    if whole:
        return [(max(0.0, round(float(s) - pad, 2)), round(float(e) + pad, 2))]
    if not wt:
        return [(s, e)]
    concat, spans = "", []
    for (ws, we, wtext) in wt:
        clean = normalize(wtext)
        if not clean:
            continue
        spans.append((len(concat), len(concat) + len(clean), ws, we))
        concat += clean
    if len(concat) < 3:
        return [(s, e)]
    bad_ranges = []
    for w in hit["words"]:
        nw = normalize(w)
        if len(nw) < 2:
            continue
        st = 0
        while True:
            i = concat.find(nw, st)
            if i < 0:
                break
            bad_ranges.append((i, i + len(nw)))
            st = i + len(nw)
    if not bad_ranges:
        return [(s, e)]
    bad_ranges.sort()
    merged = []
    for a, b in bad_ranges:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    remain = len(concat) - sum(b - a for a, b in merged)
    if remain < 3:
        return [(s, e)]
    # 残句保护：剪后留下 1~3 字碎片，或碎片结尾是半截助词（的/了/是/在…）→ 退回整句剪，保证口播通顺
    frags, prev = [], 0
    for a, b in merged:
        frags.append(concat[prev:a])
        prev = b
    frags.append(concat[prev:])
    DANGLING = "的了呢吧啊吗呀嘛着过和跟与及或就都也很太真是在把被给让向对从到为以于其这那它"
    if any((0 < len(f) < 4) or (f and f[-1] in DANGLING) for f in frags):
        return [(s, e)]
    cuts = []
    for a, b in merged:
        first = next((sp for sp in spans if sp[0] <= a < sp[1]), None)
        last = next((sp for sp in spans if sp[0] < b <= sp[1]), None)
        if not first or not last:
            return [(s, e)]
        prev_end = max([sp[3] for sp in spans if sp[1] <= a], default=s)
        next_start = min([sp[2] for sp in spans if sp[0] >= b], default=e)
        cs = max(s, first[2] - 0.05, prev_end)
        ce = min(e, last[3] + 0.06, next_start)
        if ce - cs < 0.08:
            cs, ce = max(s, first[2] - 0.05), min(e, last[3] + 0.06)
        cuts.append((round(float(cs), 2), round(float(ce), 2)))
    out = []
    for a, b in sorted(cuts):
        # 两个切点间隔 <0.3s 地合并，避免留下半个字/「的」这种碎音
        if out and a <= out[-1][1] + 0.30:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def build_decision_list(hits, do_cut=True, whole=False, pad=0.0):
    """把 find_bad 的命中结果转成 EDL（编辑决策表）。
    每条记录：原句/时间码/命中词/剪或留的决策/原因/实际剪掉区间。
    日志、报告面板、导出、重剪全部读这一份数据，保证"看到的就是剪掉的"。
    whole=True 时违规句整句剪 + 前后 pad 秒余量（连烧录字幕一起剪掉）。"""
    edl = []
    for idx, h in enumerate(hits):
        cats = h.get("cats") or []
        cut_cats = h.get("cut_cats") or []
        dg = h.get("downgrade") or []
        dg_txt = "、".join("%s(%s)" % (d.get("cat", ""), d.get("reason", ""))
                          for d in dg if d.get("cat"))
        manual = h.get("manual")
        if manual == "keep":
            ranges, decision, reason = [], "keep", "人工复核保留（不剪）"
        elif manual == "cut":
            ranges = word_level_cut(h, whole, pad) if do_cut else []
            decision, reason = "cut", "人工复核强制剪除"
        elif cut_cats and do_cut:
            ranges = word_level_cut(h, whole, pad)
            decision = "cut"
            reason = h.get("ai_reason") or ("命中必剪类目：" + "/".join(cut_cats))
            if dg_txt:
                reason += "；同句保留：" + dg_txt
        elif h.get("ai_reason"):
            ranges = []
            decision = "keep"
            reason = h["ai_reason"]
        elif dg:
            ranges = []
            decision = "keep"
            reason = "语境降级保留：" + dg_txt
        else:
            ranges = []
            decision = "notice"
            reason = "只提示类目（词库未设为剪）：" + "/".join(cats)
        cut_sec = round(sum(round(float(b) - float(a), 2) for a, b in ranges), 2)
        mode = "整句+字幕余量" if whole else "词级"
        if ranges and len(ranges) == 1 and not whole:
            a, b = ranges[0]
            if abs(float(a) - float(h["start"])) < 0.12 and abs(float(b) - float(h["end"])) < 0.12:
                mode = "整句"
        edl.append({
            "idx": idx, "start": h["start"], "end": h["end"],
            "text": h["text"], "cats": cats, "words": h.get("words") or [],
            "level": h.get("level") or "P1",
            "decision": decision, "reason": reason, "manual": manual or "",
            "ranges": [[float(a), float(b)] for a, b in ranges],
            "cut_sec": cut_sec, "mode": mode,
        })
    return edl


def log_decision_list(edl):
    """逐句打印决策到运行日志——边剪边看到剪了哪句、第几秒、为什么。"""
    if not edl:
        log("  未命中违禁句：画面与原片一致（仅比例/编码处理）")
        return
    counts = {k: sum(1 for x in edl if x["decision"] == k) for k in ("cut", "keep", "notice")}
    log("  命中 %d 处：剪除 %d / 保留 %d / 只提示 %d" %
        (len(edl), counts["cut"], counts["keep"], counts["notice"]))
    mark = {"cut": "✂", "keep": "✓", "notice": "⚠"}
    for x in edl:
        head = "  %s %s-%ss [%s %s] %s" % (
            mark[x["decision"]], x["start"], x["end"], x["level"],
            "/".join(x["cats"]), x["text"][:36])
        if x["decision"] == "cut":
            rng = "、".join("%.1f-%.1fs" % (a, b) for a, b in x["ranges"])
            extra = " [%s]" % x["reason"] if x.get("manual") else ""
            log(head + " → 剪除 %s（%s，%.1fs）%s" % (
                rng or "整句", x["mode"], x["cut_sec"], extra))
        elif x["decision"] == "keep":
            log(head + " → " + x["reason"])
        else:
            log(head + " → " + x["reason"])


def log_diff(rep):
    """打印成片与原片的差异摘要。"""
    e = rep.get("edl", [])
    log("  与原片差异：%ss → %ss｜剪除 %d 段 / %.1fs｜剪 %d 句 · 保留 %d 句 · 提示 %d 句" % (
        rep.get("src_dur", 0), rep.get("out_dur", 0), rep.get("cut", 0),
        rep.get("cut_sec", 0),
        sum(1 for x in e if x["decision"] == "cut"),
        sum(1 for x in e if x["decision"] == "keep"),
        sum(1 for x in e if x["decision"] == "notice")))


TARGET_W, TARGET_H = 1080, 1920


def is_ratio_916(w, h, tol=0.015):
    try:
        return w > 0 and h > 0 and abs(w / float(h) - TARGET_W / float(TARGET_H)) <= tol
    except Exception:
        return False


def is_upload_ready(w, h):
    """是否已是可直接上传千川的规格：1080x1920 的 9:16。
    4K(2160x3840) 比例虽是 9:16，但宽度超标会被千川拒收（素材尺寸宽度不符合规范），必须缩放重编码。"""
    try:
        return (is_ratio_916(w, h)
                and abs(float(w) - TARGET_W) <= 2
                and abs(float(h) - TARGET_H) <= 2)
    except Exception:
        return False


def fmt_secs(sec):
    """把秒数显示成 3m20s / 45s 这种人读格式。"""
    try:
        sec = int(round(float(sec)))
    except Exception:
        return "?"
    if sec < 60:
        return "%ds" % sec
    return "%dm%02ds" % (sec // 60, sec % 60)


def out_is_done(out_path, min_bytes=1024):
    """成片是否已存在且可上传：文件在、非空、规格 1080x1920。用于断点续跑跳过。"""
    try:
        if not os.path.isfile(out_path) or os.path.getsize(out_path) < min_bytes:
            return False
        info = probe_info(out_path)
        return is_upload_ready(info.get("width"), info.get("height"))
    except Exception:
        return False


def eta_state(done, total, t0):
    """根据已完成条数与起始时间，返回 (已用时秒, 预计剩余秒)。第 1 条还没完成时不猜。"""
    try:
        elapsed = max(0.0, time.time() - float(t0))
    except Exception:
        return 0.0, None
    if done <= 0 or total <= done or t0 is None:
        return elapsed, None
    per = elapsed / done
    return elapsed, max(0.0, per * (total - done))


def log_progress(i, n, name, t0, skipped=False, t_item=None):
    """统一打印带耗时与 ETA 的进度行。"""
    elapsed, left = eta_state(i, n, t0)
    bits = "[%d/%d] %s" % (i, n, name[:38])
    if skipped:
        bits += "  ⏭ 跳过（成片已存在）"
    elif t_item is not None:
        bits += "  本条 %s" % fmt_secs(t_item)
    if left is not None:
        bits += "  已用 %s · 预计还需 %s" % (fmt_secs(elapsed), fmt_secs(left))
    else:
        bits += "  已用 %s" % fmt_secs(elapsed)
    log(bits)


def blurpad_filter(src_label, out_label, W=TARGET_W, H=TARGET_H, blur=24):
    """任意比例 → 9:16：前景完整居中(contain)，上下用同画面放大模糊铺底(fill)，不裁原画面内容。"""
    return (
        f"[{src_label}]split=2[bgs][fgs];"
        f"[bgs]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
        f"boxblur={blur}:2,eq=brightness=-0.06[bgs2];"
        f"[fgs]scale={W}:{H}:force_original_aspect_ratio=decrease[fgs2];"
        f"[bgs2][fgs2]overlay=(W-w)/2:(H-h)/2:shortest=1,setsar=1[{out_label}]"
    )


def ensure_916(src, dst):
    """输出统一 1080x1920：已是该规格才流拷贝；4K/其他尺寸一律缩放重编码，千川才收。"""
    info = probe_info(src)
    w, h = info.get("width") or 0, info.get("height") or 0
    if is_upload_ready(w, h):
        subprocess.run([FFMPEG, "-y", "-i", src, "-c", "copy", "-movflags", "+faststart", dst],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return False
    cmd = [FFMPEG, "-y", "-i", src, "-filter_complex", blurpad_filter("0:v", "vout"),
           "-map", "[vout]"]
    if info.get("has_audio", True):
        cmd += ["-map", "0:a?", "-c:a", "copy"]
    cmd += ["-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
            "-movflags", "+faststart", dst]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
    return True


def cut_video(src, dst, cuts):
    """按区间剪除并拼接；每个保留段音频加 25~30ms 淡入淡出防爆音，输出 faststart。
    输出统一 9:16：非 9:16 素材补成 1080x1920（模糊背景上下填充）。"""
    dur = duration(src)
    merged = []
    for s, e in sorted(cuts):
        s, e = max(0, s), min(dur, e)
        if merged and s <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    keeps, prev = [], 0.0
    for s, e in merged:
        if s > prev + 0.1:
            keeps.append((prev, s))
        prev = e
    if prev < dur - 0.1:
        keeps.append((prev, dur))
    if len(keeps) == 1 and keeps[0][0] == 0:
        ensure_916(src, dst)
        return 0
    pi = probe_info(src)
    has_a = pi.get("has_audio", True)
    need_norm = not is_upload_ready(pi.get("width") or 0, pi.get("height") or 0)
    cmd = [FFMPEG, "-y"]
    for _ in keeps:
        cmd += ["-i", src]
    parts, vm, am = [], [], []
    for i, (a, b) in enumerate(keeps):
        parts.append(f"[{i}:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        vm.append(f"[v{i}]")
        if has_a:
            d = max(0.1, b - a)
            parts.append(f"[{i}:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,"
                         f"afade=t=in:st=0:d=0.025,afade=t=out:st={max(0, d - 0.03):.3f}:d=0.03[a{i}]")
            am.append(f"[a{i}]")
    if has_a:
        fc = ";".join(parts) + ";" + "".join(v + a for v, a in zip(vm, am)) + \
             f"concat=n={len(keeps)}:v=1:a=1[vc][outa]"
    else:
        fc = ";".join(parts) + ";" + "".join(vm) + f"concat=n={len(keeps)}:v=1:a=0[vc]"
    if need_norm:
        fc += ";" + blurpad_filter("vc", "vout")
        vlabel = "vout"
    else:
        vlabel = "vc"
    cmd += ["-filter_complex", fc, "-map", f"[{vlabel}]"]
    if has_a:
        cmd += ["-map", "[outa]", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
            "-movflags", "+faststart", dst]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
    return len(merged)


def process_one(path, opts):
    base = os.path.splitext(os.path.basename(path))[0]
    out_dir = opts.get("out_dir") or DEFAULT["out"]
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(BASE, "_tmp")
    os.makedirs(tmp, exist_ok=True)
    rep = {"name": base, "hits": [], "frame_hits": [], "cut": 0, "status": "", "out": "", "quality": []}

    log(f"  画面体检: {base[:28]}")
    try:
        q = check_video(path)
    except Exception as ex:
        q = {"info": {}, "issues": [{"type": "体检失败", "level": "P1", "msg": str(ex)[:80]}],
             "black": [], "freeze": [], "silence": [], "dark": False}
    rep["quality"] = q["issues"]
    if q["issues"]:
        log("  画面问题: " + "；".join(i["type"] for i in q["issues"]))
    else:
        log("  画面体检通过")

    log(f"  扒口播: {base[:28]}")
    segs = transcribe(path)
    rep["transcript"] = segs_to_transcript(segs)
    hits, ai_meta = find_bad_with_ai(segs)
    rep["ai"] = ai_meta
    rep["hits"] = [{k: v for k, v in h.items() if k != "wt"} for h in hits]
    log(f"  命中违禁句 {len(hits)} 处" if hits else "  未命中违禁句")

    if opts.get("frame_ocr", True):
        log("  画面文字巡检（字幕/贴纸/背景板）...")
        try:
            fh, ferr = scan_frame_text(path)
            rep["frame_hits"] = fh
            if ferr:
                log("  画面文字巡检跳过: " + ferr[:60])
            elif fh:
                log("  画面文字命中 %d 处（只提示，需核对成片字幕/贴纸）" % len(fh))
                for x in fh[:3]:
                    log("    t≈%ss %s: %s" % (x["t"], "/".join(x["cats"]), x["text"][:30]))
            else:
                log("  画面文字未见违规")
        except Exception as ex:
            log("  画面文字巡检异常: " + str(ex)[:80])

    cuts = []
    if opts.get("do_cut", True):
        for h in hits:
            if h.get("cut_cats"):
                cuts += word_level_cut(h)
    auto_fix = opts.get("auto_fix", False)
    if auto_fix and q.get("black"):
        for a, b in q["black"]:
            if b - a >= 0.15:
                cuts.append((max(0.0, a - 0.05), b + 0.05))

    work = path
    try:
        if cuts:
            log(f"  剪除 {len(cuts)} 处违规片段")
            cp = os.path.join(tmp, base + "_cut.mp4")
            rep["cut"] = cut_video(path, cp, cuts)
            work = cp
        erase_mode = opts.get("erase_mode", "off")
        if erase_mode in ("delogo", "crop"):
            log("  检测画面字幕/水印...")
            try:
                regs = detect_text_regions(work)
                if regs:
                    ep = os.path.join(tmp, base + "_erase.mp4")
                    ok, msg = apply_erase(work, ep, erase_mode, regs)
                    if ok:
                        work = ep
                        rep["erase"] = msg
                        log("  已擦除画面文字: " + msg)
                    else:
                        log("  字幕/水印擦除跳过: " + msg)
                else:
                    log("  未检测到旧字幕/水印文字")
            except Exception as ex:
                log("  字幕/水印擦除异常: " + str(ex)[:80])
        if auto_fix:
            try:
                crop = detect_crop(work)
            except Exception:
                crop = None
            has_a = probe_info(work).get("has_audio", True)
            if crop or q.get("black") or q.get("dark"):
                fp = os.path.join(tmp, base + "_fix.mp4")
                log("  画面修正: " + ("裁黑边 " if crop else "") + ("音量均衡 " if has_a else ""))
                fix_quality_video(work, fp, crop=crop, loudnorm=True, has_audio=has_a)
                work = fp

        suffix = opts.get("suffix")
        if opts.get("do_dedup", True):
            if not DEDUP or not os.path.exists(DEDUP):
                raise RuntimeError("缺少去重脚本 tools/dedup_av.py")
            mode = opts.get("mode", "subtle")
            log(f"  去重({mode})中...")
            out = os.path.join(out_dir, base + (suffix or "_去重") + ".mp4")
            r = subprocess.run([sys.executable, DEDUP, work, out, "--mode", mode],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", env=env_ff())
            if r.returncode != 0 or not os.path.exists(out):
                raise RuntimeError("去重失败: " + (r.stdout or "")[-200:])
        else:
            out = os.path.join(out_dir, base + (suffix or "_已剪") + ".mp4")
            ensure_916(work, out)
        rep["out"] = os.path.basename(out)
        rep["status"] = "完成"
    finally:
        for suf in ("_cut.mp4", "_erase.mp4", "_fix.mp4"):
            try:
                fp = os.path.join(tmp, base + suf)
                if os.path.exists(fp):
                    os.remove(fp)
            except Exception:
                pass
    return rep


def worker(files, opts):
    with LOCK:
        TASK.update(running=True, cancel=False, total=len(files), done=0,
                    pct=0, logs=[], results=[], started=time.time(), stage="单条清理")
    save_results()
    log(f"开始处理 {len(files)} 条")
    for i, name in enumerate(files, 1):
        with LOCK:
            if TASK["cancel"]:
                break
            TASK["current"] = name[:34]
            TASK["done"] = i - 1
            TASK["pct"] = round((i - 1) / len(files) * 100)
        path = os.path.join(DEFAULT["src"], name)
        try:
            rep = process_one(path, opts)
            with LOCK:
                TASK["results"].append(rep)
            save_results()
            log(f"[{i}/{len(files)}] 完成 · 剪{rep['cut']}段")
        except Exception as e:
            log(f"[{i}/{len(files)}] 失败: {str(e)[:140]}")
            with LOCK:
                TASK["results"].append({"name": name, "status": "失败", "err": str(e)[:200],
                                        "hits": [], "cut": 0, "out": ""})
            save_results()
    with LOCK:
        TASK["total_actual"] = len(TASK["results"])
        TASK["done"] = TASK["total"]
        TASK["pct"] = 100
        TASK["running"] = False
        TASK["current"] = ""
        TASK["stage"] = ""
    save_results()
    log("全部结束")


def transcribe_cached(path, cache_file, hint=""):
    cache = {}
    if os.path.exists(cache_file):
        try:
            cache = json.load(open(cache_file, encoding="utf-8"))
        except Exception:
            cache = {}
    try:
        mt = int(os.path.getmtime(path))
    except Exception:
        mt = 0
    # 用 文件名+大小+修改时间 做 key，避免同名同大小换了内容命中旧缓存
    key = os.path.basename(path) + "|" + str(os.path.getsize(path)) + "|" + str(mt)
    if key in cache:
        return cache[key]
    segs = transcribe(path, hint=hint or studio._name_text(path))
    cache[key] = segs
    try:
        json.dump(cache, open(cache_file, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    return segs


# ---------- 一键出片：原片清理 → 多素材混剪包装 ----------
def worker_pipeline(files, opts):
    n = len(files)
    mix_count = opts.get("mix_count") or max(1, round(n * 0.8))
    mix_count = max(1, int(mix_count))
    total = n + mix_count
    with LOCK:
        TASK.update(running=True, cancel=False, total=total, done=0, pct=0,
                    logs=[], results=[], started=time.time(), stage="原片清理")
    save_results()
    out_root = DEFAULT["out"]
    orig_dir = os.path.join(out_root, "原片")
    mix_dir = os.path.join(out_root, "混剪")
    os.makedirs(orig_dir, exist_ok=True)
    os.makedirs(mix_dir, exist_ok=True)
    log(f"一键出片开始：{n} 条素材 → 原片清理 {n} 条 → 混剪 {mix_count} 条")
    cleaned = []
    try:
        for i, name in enumerate(files, 1):
            with LOCK:
                if TASK["cancel"]:
                    break
                TASK["current"] = "原片 " + name[:28]
                TASK["stage"] = "原片清理"
            src_path = os.path.join(DEFAULT["src"], name)
            log(f"[原片 {i}/{n}] {name[:38]}")
            popts = {
                "do_cut": opts.get("do_cut", True),
                "do_dedup": opts.get("clean_dedup", True),
                "mode": opts.get("mode", DEFAULT.get("mode", "subtle")),
                "auto_fix": opts.get("auto_fix", True),
                "frame_ocr": False,
                "erase_mode": opts.get("erase_mode", "off"),
                "out_dir": orig_dir,
                "suffix": "_原片",
            }
            try:
                rep = process_one(src_path, popts)
                rep["stage"] = "原片"
                if rep.get("status") == "完成" and rep.get("out"):
                    cleaned.append((name, os.path.join(orig_dir, rep["out"])))
                with LOCK:
                    TASK["results"].append(rep)
                    TASK["done"] = i
                    TASK["pct"] = round(i / total * 100)
                save_results()
                log(f"  原片完成：{rep.get('out', '')}（剪{rep.get('cut', 0)}段"
                    + (f"，{rep.get('erase')}" if rep.get("erase") else "") + "）")
            except Exception as ex:
                log(f"[原片 {i}/{n}] 失败: {str(ex)[:140]}")
                with LOCK:
                    TASK["results"].append({"stage": "原片", "name": name, "status": "失败",
                                            "err": str(ex)[:200], "hits": [], "cut": 0, "out": "",
                                            "quality": [], "frame_hits": []})
                    TASK["done"] = i
                    TASK["pct"] = round(i / total * 100)
                save_results()

        if cleaned and not TASK["cancel"]:
            log(f"开始转写 {len(cleaned)} 条清理后原片，准备混剪...")
            cache_file = os.path.join(BASE, "_tmp", "_transcripts_%s.json" % _asr_tag())
            sources = []
            for j, (disp, p) in enumerate(cleaned, 1):
                with LOCK:
                    if TASK["cancel"]:
                        break
                    TASK["stage"] = "转写原片"
                    TASK["current"] = f"转写 {j}/{len(cleaned)}"
                try:
                    segs = transcribe_cached(p, cache_file)
                    sources.append({"path": p, "name": disp, "dur": duration(p), "segs": segs})
                    log(f"  转写 {j}/{len(cleaned)} 完成（{len(segs)} 句）")
                except Exception as ex:
                    log(f"  转写 {j}/{len(cleaned)} 失败: {str(ex)[:100]}")
            # 过滤掉没有口播的源，避免混剪空片段
            sources = [s for s in sources if any(len(x[2].strip()) >= 2 for x in (s.get("segs") or []))]
            if len(sources) >= 1:
                with LOCK:
                    TASK["stage"] = "混剪生成"
                log(f"开始混剪：生成约 {mix_count} 条不撞车成片（字幕花字/BGM/封面）...")

                def _on_result(res):
                    with LOCK:
                        TASK["results"].append(res)
                        TASK["done"] = min(total, TASK["done"] + 1)
                        TASK["pct"] = round(TASK["done"] / total * 100)
                        TASK["current"] = ("混剪 " + str(res.get("name", ""))[:24])
                    save_results()
                    log(f"  已产出：{res.get('out', '')}")

                mopts = {
                    "add_subtitle": opts.get("add_subtitle", True),
                    "add_bgm": opts.get("add_bgm", True),
                    "make_cover": opts.get("make_cover", False),
                    "voice_mode": opts.get("voice_mode", "original"),
                    "target_dur": opts.get("target_dur", 22),
                    "extra_keywords": opts.get("extra_keywords", DEFAULT.get("extra_keywords", "")),
                    "on_result": _on_result,
                    "should_cancel": lambda: TASK["cancel"],
                }
                try:
                    studio.make_mixes(sources, mix_count, mix_dir, mopts)
                except Exception as ex:
                    log("混剪失败: " + str(ex)[:160])
            else:
                log("清理后原片没有可用口播，跳过混剪")
        elif not cleaned:
            log("没有成功清理的原片，跳过混剪")
    finally:
        with LOCK:
            if not TASK["cancel"]:
                TASK["total"] = len(TASK["results"])
                TASK["done"] = len(TASK["results"])
                TASK["pct"] = 100
            TASK["running"] = False
            TASK["current"] = ""
            TASK["stage"] = ""
        save_results()
        log("一键出片结束")


def worker_mix_only(files, opts):
    """仅混剪：跳过原片清理，直接转写原始素材并混剪。
    源素材旧字幕带/顶部水印在混剪渲染时按源自动裁掉/模糊，不产出原片文件。"""
    n = len(files)
    mix_count = opts.get("mix_count") or max(1, round(n * 0.8))
    mix_count = max(1, int(mix_count))
    with LOCK:
        TASK.update(running=True, cancel=False, total=mix_count, done=0, pct=0,
                    logs=[], results=[], started=time.time(), stage="分析素材")
    save_results()
    out_root = DEFAULT["out"]
    mix_dir = os.path.join(out_root, "混剪")
    os.makedirs(mix_dir, exist_ok=True)
    log(f"仅混剪开始：{n} 条素材 → 混剪约 {mix_count} 条（跳过原片清理；自动裁掉旧字幕带/模糊水印）")
    sources = []
    try:
        cache_file = os.path.join(BASE, "_tmp", "_transcripts_raw_%s.json" % _asr_tag())
        for i, name in enumerate(files, 1):
            with LOCK:
                if TASK["cancel"]:
                    break
                TASK["stage"] = "分析素材"
                TASK["current"] = f"素材 {i}/{n} " + name[:24]
            src_path = os.path.join(DEFAULT["src"], name)
            log(f"[素材 {i}/{n}] {name[:38]}")
            regs = {}
            try:
                regs = detect_text_regions(src_path)
                if regs.get("subtitle") or regs.get("watermark"):
                    log("  检测到画面文字：" + "、".join(
                        x for x in ("旧字幕带" if regs.get("subtitle") else "",
                                    "顶部水印" if regs.get("watermark") else "") if x)
                        + " → 混剪时自动处理")
                else:
                    log("  画面干净，无需裁切")
            except Exception as ex:
                log("  画面检测失败（按原画面混剪）: " + str(ex)[:80])
            try:
                segs = transcribe_cached(src_path, cache_file, hint=studio._name_text(src_path))
            except Exception as ex:
                log(f"  转写失败，跳过该素材: {str(ex)[:100]}")
                continue
            if not any(len(str(x[2]).strip()) >= 2 for x in segs):
                log("  没有可用口播，跳过该素材")
                continue
            sources.append({"path": src_path, "name": name, "dur": duration(src_path),
                            "segs": segs, "regions": regs or None})
            log(f"  转写 {i}/{n} 完成（{len(segs)} 句）")

        if sources and not TASK["cancel"]:
            with LOCK:
                TASK["stage"] = "混剪生成"
            log(f"开始混剪：生成约 {mix_count} 条不撞车成片（字幕花字/BGM/封面）...")

            def _on_result(res):
                with LOCK:
                    TASK["results"].append(res)
                    TASK["done"] = min(mix_count, TASK["done"] + 1)
                    TASK["pct"] = round(TASK["done"] / mix_count * 100) if mix_count else 100
                    TASK["current"] = "混剪 " + str(res.get("name", ""))[:24]
                save_results()
                log(f"  已产出：{res.get('out', '')}")

            mopts = {
                "add_subtitle": opts.get("add_subtitle", True),
                "add_bgm": opts.get("add_bgm", True),
                "make_cover": opts.get("make_cover", False),
                "voice_mode": opts.get("voice_mode", "original"),
                "target_dur": opts.get("target_dur", 22),
                "extra_keywords": opts.get("extra_keywords", DEFAULT.get("extra_keywords", "")),
                "on_result": _on_result,
                "should_cancel": lambda: TASK["cancel"],
            }
            try:
                studio.make_mixes(sources, mix_count, mix_dir, mopts)
            except Exception as ex:
                log("混剪失败: " + str(ex)[:160])
        elif not sources:
            log("没有可用口播素材，无法混剪")
    finally:
        with LOCK:
            if not TASK["cancel"]:
                TASK["total"] = len(TASK["results"])
                TASK["done"] = len(TASK["results"])
                TASK["pct"] = 100 if TASK["results"] else 0
            TASK["running"] = False
            TASK["current"] = ""
            TASK["stage"] = ""
        save_results()
        log("仅混剪结束")


# ---------- 极速去违规词：只转写 + 删违规句 + 输出，跳过体检/OCR/去重/混剪 ----------
def transcribe_fast(path, engine="sensevoice", hint=""):
    """SenseVoice 优先；不可用或失败时回退 Whisper small（beam 1 + 句级时间戳）。
    返回 [(start, end, text, words)] 与现有 find_bad/word_level_cut 完全兼容。"""
    if engine == "sensevoice":
        try:
            import fast_asr
            if fast_asr.available(BASE):
                return fast_asr.transcribe(path, BASE, FFMPEG, log)
            log("  SenseVoice 模型未就绪，回退 Whisper small")
        except Exception as ex:
            log("  SenseVoice 不可用，回退 Whisper small: " + str(ex)[:100])
    # 回退：small + beam 1（比 turbo beam5 快 4~6 倍），保留词级时间戳供精剪
    global _MODEL_FAST
    if _MODEL_FAST is None:
        from faster_whisper import WhisperModel
        sm = os.path.join(BASE, "models", "faster-whisper-small")
        ref = sm if os.path.exists(os.path.join(sm, "model.bin")) else "small"
        _MODEL_FAST = WhisperModel(ref, device="cpu", compute_type="int8",
                                   cpu_threads=min(8, os.cpu_count() or 4))
    kw = dict(language="zh", beam_size=1, vad_filter=True, word_timestamps=True,
              condition_on_previous_text=False)
    if hint:
        kw["initial_prompt"] = "本批商品关键词：" + str(hint)[:40] + "。以下是普通话电商口播。"
    segs, _ = _MODEL_FAST.transcribe(path, **kw)
    out = []
    for s in segs:
        wt = [(round(float(w.start), 2), round(float(w.end), 2), w.word)
              for w in (getattr(s, "words", None) or [])]
        out.append((round(float(s.start), 2), round(float(s.end), 2), str(s.text).strip(), wt))
    return out


_MODEL_FAST = None


def worker_fast(files, opts):
    """极速去违规词：转写 → 命中违禁词 → 词级裁剪 → 输出 mp4。
    不跑画面体检、逐帧 OCR、字幕擦除、修正重编码、去重、混剪。"""
    n = len(files)
    with LOCK:
        TASK.update(running=True, cancel=False, total=n, done=0, pct=0,
                    logs=[], results=[], started=time.time(), stage="极速转写")
    save_results()
    out_dir = opts.get("out_dir") or DEFAULT["out"]
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(BASE, "_tmp")
    os.makedirs(tmp, exist_ok=True)
    engine = opts.get("engine", "sensevoice")
    cache_file = os.path.join(BASE, "_tmp", "_transcripts_fast_%s.json" % engine)
    suffix = opts.get("suffix", "_已清理")
    t0 = time.time()
    skipped_n = 0
    log(f"极速去违规词开始：{n} 条（引擎 {engine}；跳过体检/OCR/去重/混剪）")
    if opts.get("resume", True):
        log("  断点续跑：已存在且合规的成片自动跳过，不重复覆盖")
    for i, name in enumerate(files, 1):
        with LOCK:
            if TASK["cancel"]:
                break
            TASK["current"] = name[:34]
            TASK["done"] = i - 1
            TASK["pct"] = round((i - 1) / max(1, n) * 100)
            TASK["stage"] = "极速转写"
        path = os.path.join(DEFAULT["src"], name)
        base = os.path.splitext(name)[0]
        out = os.path.join(out_dir, base + suffix + ".mp4")
        rep = {"name": base, "hits": [], "frame_hits": [], "cut": 0,
               "status": "", "out": "", "quality": [], "mode": "fast"}
        # 断点续跑：成片已存在且合规 → 跳过
        if opts.get("resume", True) and out_is_done(out):
            skipped_n += 1
            rep["status"] = "跳过"
            rep["out"] = os.path.basename(out)
            rep["skip_reason"] = "成片已存在且合规，未重复处理"
            rep["transcript"] = cached_transcript(name, cache_file)
            log_progress(i, n, name, t0, skipped=True)
            with LOCK:
                TASK["results"].append(rep)
                TASK["done"] = i
                TASK["pct"] = round(i / max(1, n) * 100)
            save_results()
            continue
        t_item = time.time()
        try:
            segs = transcribe_cached_fast(path, cache_file, engine,
                                         hint=studio._name_text(path))
            rep["transcript"] = segs_to_transcript(segs)
            hits, ai_meta = find_bad_with_ai(segs)
            rep["ai"] = ai_meta
            rep["hits"] = [{k: v for k, v in h.items() if k != "wt"} for h in hits]
            whole = bool(opts.get("whole_cut", True))
            edl = build_decision_list(hits, opts.get("do_cut", True),
                                      whole=whole, pad=SUBTITLE_PAD if whole else 0.0)
            rep["edl"] = edl
            rep["mode"] = "fast"
            rep["src_dur"] = round(duration(path), 1)
            rep["cut_sec"] = round(sum(x["cut_sec"] for x in edl), 1)
            log_decision_list(edl)
            cuts = []
            for x in edl:
                cuts.extend(x["ranges"])
            if cuts:
                work = path
                cp = os.path.join(tmp, base + "_fastcut.mp4")
                rep["cut"] = cut_video(work, cp, cuts)
                work = cp
                if opts.get("subtitle_clean", True):
                    cleaned, msg = clean_burned_subtitles(
                        work, segs, cuts, rep["src_dur"], tmp, opts.get("erase_mode", "crop"))
                    if cleaned != work:
                        rep["subtitle_clean"] = msg
                        log("  " + msg)
                        work = cleaned
                subprocess.run([FFMPEG, "-y", "-i", work, "-c", "copy",
                                "-movflags", "+faststart", out],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                for p in (cp, os.path.join(tmp, "_sub_erase.mp4"), os.path.join(tmp, "_sub_reburn.mp4")):
                    try:
                        if os.path.exists(p):
                            os.remove(p)
                    except Exception:
                        pass
            else:
                ensure_916(path, out)
            rep["out"] = os.path.basename(out)
            rep["out_dur"] = round(duration(out), 1)
            rep["status"] = "完成"
            rep["secs"] = round(time.time() - t_item, 1)
            log_progress(i, n, name, t0, t_item=rep["secs"])
            log_diff(rep)
        except Exception as e:
            rep["status"] = "失败"
            rep["err"] = str(e)[:200]
            rep["secs"] = round(time.time() - t_item, 1)
            log_progress(i, n, name, t0, t_item=rep["secs"])
            log(f"  失败原因: {str(e)[:140]}")
        with LOCK:
            TASK["results"].append(rep)
            TASK["done"] = i
            TASK["pct"] = round(i / max(1, n) * 100)
        save_results()
    with LOCK:
        if not TASK["cancel"]:
            TASK["total"] = len(TASK["results"])
            TASK["done"] = len(TASK["results"])
            TASK["pct"] = 100
        TASK["running"] = False
        TASK["current"] = ""
        TASK["stage"] = ""
    save_results()
    log_summary("极速去违规词", skipped_n)


def log_summary(title, skipped_n=0):
    """任务结束打印汇总：完成/跳过/失败、总耗时，失败清单单独列出。"""
    rs = TASK.get("results", [])
    ok = sum(1 for r in rs if r.get("status") == "完成")
    skip = sum(1 for r in rs if r.get("status") == "跳过")
    fail = [r for r in rs if r.get("status") == "失败"]
    elapsed, _ = eta_state(len(rs), len(rs), TASK.get("started"))
    lines = ["", "=" * 52]
    lines.append("%s结束：共 %d 条｜完成 %d · 跳过 %d · 失败 %d｜总耗时 %s" %
                 (title, len(rs), ok, skip, len(fail), fmt_secs(elapsed)))
    if fail:
        lines.append("失败清单（可勾选后单独重跑）:")
        for r in fail:
            lines.append("  · %s — %s" % (r.get("name", ""), (r.get("err") or "")[:70]))
    lines.append("=" * 52)
    log("\n".join(lines))


def find_cut_original(src_path, out_dir):
    """找已经剪好的原片（剪原片流程的 _已清理 / 一键出片的 _原片），给强去重复用，不再重复剪。"""
    base = os.path.splitext(os.path.basename(src_path))[0]
    cands = [
        os.path.join(out_dir, base + "_已清理.mp4"),
        os.path.join(out_dir, base + "_原片.mp4"),
        os.path.join(out_dir, "原片", base + "_原片.mp4"),
    ]
    try:
        # 兼容旧版本留下的 _重剪N（手动重剪过的成片）也当作剪完原片
        import glob as _glob
        cands += sorted(_glob.glob(os.path.join(out_dir, base + "_重剪*.mp4")))
        cands += sorted(_glob.glob(os.path.join(out_dir, "原片", base + "_重剪*.mp4")))
    except Exception:
        pass
    try:
        src_m = os.path.getmtime(src_path)
    except Exception:
        src_m = 0
    best, best_m = None, 0
    for p in cands:
        try:
            if not os.path.exists(p) or os.path.getsize(p) < 1024:
                continue
            m = os.path.getmtime(p)
            if src_m and m + 2 < src_m:
                continue
            if best is None or m > best_m:
                best, best_m = p, m
        except Exception:
            continue
    return best


def worker_dedup(files, opts):
    """强去重：转写 → 剪违规句 → aggressive 去重 → 输出 mp4。
    在极速流程基础上多一步 dedup_av.py 强去重（裁切放大/调色/颗粒/微扫光/音频变速）。"""
    n = len(files)
    with LOCK:
        TASK.update(running=True, cancel=False, total=n, done=0, pct=0,
                    logs=[], results=[], started=time.time(), stage="强去重")
    save_results()
    out_dir = opts.get("out_dir") or DEFAULT["out"]
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(BASE, "_tmp")
    os.makedirs(tmp, exist_ok=True)
    engine = opts.get("engine", "sensevoice")
    mode = opts.get("mode", "aggressive")
    cache_file = os.path.join(BASE, "_tmp", "_transcripts_fast_%s.json" % engine)
    suffix = opts.get("suffix", "_强去重")
    t0 = time.time()
    skipped_n = 0
    log(f"强去重开始：{n} 条（{mode}；已有剪完原片直接复用，否则先剪违规句再去重，只剪一次）")
    if opts.get("resume", True):
        log("  断点续跑：已存在且合规的成片自动跳过，不重复覆盖")
    for i, name in enumerate(files, 1):
        with LOCK:
            if TASK["cancel"]:
                break
            TASK["current"] = name[:34]
            TASK["done"] = i - 1
            TASK["pct"] = round((i - 1) / max(1, n) * 100)
            TASK["stage"] = "强去重"
        path = os.path.join(DEFAULT["src"], name)
        base = os.path.splitext(name)[0]
        out = os.path.join(out_dir, base + suffix + ".mp4")
        rep = {"name": base, "hits": [], "frame_hits": [], "cut": 0,
               "status": "", "out": "", "quality": [], "mode": "dedup"}
        cp = os.path.join(tmp, base + "_dedupcut.mp4")
        if opts.get("resume", True) and out_is_done(out):
            skipped_n += 1
            rep["status"] = "跳过"
            rep["out"] = os.path.basename(out)
            rep["skip_reason"] = "成片已存在且合规，未重复处理"
            rep["transcript"] = cached_transcript(name, cache_file)
            log_progress(i, n, name, t0, skipped=True)
            with LOCK:
                TASK["results"].append(rep)
                TASK["done"] = i
                TASK["pct"] = round(i / max(1, n) * 100)
            save_results()
            continue
        t_item = time.time()
        try:
            # 老板口径：去重直接用“剪完原片”，不再重复转写/AI/剪切
            cut_orig = find_cut_original(path, out_dir) if opts.get("reuse_clean", True) else None
            if cut_orig:
                work = cut_orig
                rep["reused_clean"] = os.path.basename(cut_orig)
                rep["ai"] = {"ai": True, "ai_note": "复用剪完原片，跳过重复剪切"}
                rep["mode"] = "dedup"
                rep["src_dur"] = round(duration(work), 1)
                log("  ♻ 复用已剪原片：%s（跳过重复转写/AI/剪切）" % os.path.basename(cut_orig)[:50])
            else:
                segs = transcribe_cached_fast(path, cache_file, engine,
                                             hint=studio._name_text(path))
                rep["transcript"] = segs_to_transcript(segs)
                hits, ai_meta = find_bad_with_ai(segs)
                rep["ai"] = ai_meta
                rep["hits"] = [{k: v for k, v in h.items() if k != "wt"} for h in hits]
                whole = bool(opts.get("whole_cut", True))
                edl = build_decision_list(hits, opts.get("do_cut", True),
                                          whole=whole, pad=SUBTITLE_PAD if whole else 0.0)
                rep["edl"] = edl
                rep["mode"] = "dedup"
                rep["src_dur"] = round(duration(path), 1)
                rep["cut_sec"] = round(sum(x["cut_sec"] for x in edl), 1)
                log_decision_list(edl)
                cuts = []
                for x in edl:
                    cuts.extend(x["ranges"])
                work = path
                if cuts:
                    rep["cut"] = cut_video(work, cp, cuts)
                    work = cp
                    if opts.get("subtitle_clean", True):
                        cleaned, msg = clean_burned_subtitles(
                            work, segs, cuts, rep["src_dur"], tmp, opts.get("erase_mode", "crop"))
                        if cleaned != work:
                            rep["subtitle_clean"] = msg
                            log("  " + msg)
                            work = cleaned
            if not DEDUP or not os.path.exists(DEDUP):
                raise RuntimeError("缺少去重脚本 tools/dedup_av.py")
            log("  强去重中（裁切/调色/颗粒/扫光/变速）...")
            r = subprocess.run([sys.executable, DEDUP, work, out, "--mode", mode],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", env=env_ff())
            if r.returncode != 0 or not os.path.exists(out):
                raise RuntimeError("去重失败: " + (r.stdout or "")[-200:])
            rep["out"] = os.path.basename(out)
            rep["out_dur"] = round(duration(out), 1)
            rep["status"] = "完成"
            rep["secs"] = round(time.time() - t_item, 1)
            log_progress(i, n, name, t0, t_item=rep["secs"])
            log_diff(rep)
        except Exception as e:
            rep["status"] = "失败"
            rep["err"] = str(e)[:200]
            rep["secs"] = round(time.time() - t_item, 1)
            log_progress(i, n, name, t0, t_item=rep["secs"])
            log(f"  失败原因: {str(e)[:140]}")
        finally:
            for p in (cp, os.path.join(tmp, "_sub_erase.mp4"), os.path.join(tmp, "_sub_reburn.mp4")):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass
        with LOCK:
            TASK["results"].append(rep)
            TASK["done"] = i
            TASK["pct"] = round(i / max(1, n) * 100)
        save_results()
    with LOCK:
        if not TASK["cancel"]:
            TASK["total"] = len(TASK["results"])
            TASK["done"] = len(TASK["results"])
            TASK["pct"] = 100
        TASK["running"] = False
        TASK["current"] = ""
        TASK["stage"] = ""
    save_results()
    log_summary("强去重", skipped_n)


MANUAL_IDX_BASE = 100000


def _recut_prev_result(base):
    """找这条视频上一次的结果（报告里的旧卡片），用于原位替换与继承手动点选。"""
    for r in reversed(TASK.get("results") or []):
        if r.get("stage") == "混剪":
            continue
        if r.get("name") == base:
            return r
    return None


def _norm_manual_ranges(lst):
    """手动点选区间：只去重、不合并，保留逐句边界（前端口播稿按句匹配高亮）。"""
    out = []
    for c in lst or []:
        try:
            a, b = float(c[0]), float(c[1])
        except Exception:
            continue
        if b - a <= 0.02:
            continue
        a, b = round(a, 2), round(b, 2)
        if any(abs(a - x[0]) < 0.15 and abs(b - x[1]) < 0.15 for x in out):
            continue
        out.append([a, b])
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def _recut_target_path(base, mode, prev_out, out_dir):
    """手动重剪直接替换旧成片：沿用旧文件名（已清理/原片/强去重），不产生重复版本。"""
    if mode == "dedup":
        return os.path.join(out_dir, base + "_强去重.mp4")
    if prev_out and prev_out.endswith("_原片.mp4"):
        sub = os.path.join(out_dir, "原片")
        p = os.path.join(sub, base + "_原片.mp4")
        if os.path.isfile(p) or os.path.isdir(sub):
            return p
        return os.path.join(out_dir, base + "_原片.mp4")
    if prev_out and prev_out.endswith("_已剪.mp4"):
        return os.path.join(out_dir, base + "_已剪.mp4")
    return os.path.join(out_dir, base + "_已清理.mp4")


def _recut_old_outputs(base, out_dir, keep_path):
    """同一视频的旧成片（旧版 _重剪N / _已清理 / _原片 等），重剪成功后删掉，只留最新一条。"""
    pat = re.compile(re.escape(base) + r"(?:_已清理|_已剪|_原片|_强去重|_去重|_重剪\d*)\.mp4$", re.I)
    keep = os.path.abspath(keep_path)
    olds = []
    for d in (out_dir, os.path.join(out_dir, "原片")):
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for fn in names:
            if not pat.fullmatch(fn):
                continue
            p = os.path.join(d, fn)
            if os.path.abspath(p) != keep:
                olds.append(p)
    return olds


def worker_recut(task):
    """按用户改过的 EDL / 逐句点选重剪单条：直接替换旧成片（不保留带违规的旧版本），
    报告里的旧卡片原位替换；之前手动点选的句子会继承，不会丢。
    转写走同一份缓存，不重新识别、不重新推理，只按新决策重新渲染。"""
    name = task["name"]
    decisions = task.get("decisions") or []
    engine = task.get("engine", "sensevoice")
    mode = task.get("mode", "fast")
    out_dir = task.get("out_dir") or DEFAULT["out"]
    with LOCK:
        TASK.update(running=True, cancel=False, total=1, done=0, pct=0,
                    logs=[], started=time.time(), stage="重剪")
    log("重剪开始：%s（按 %d 处修改的决策）" % (name[:38], len(decisions)))
    path = os.path.join(DEFAULT["src"], name)
    base = os.path.splitext(name)[0]
    rep = {"name": base, "hits": [], "edl": [], "frame_hits": [], "cut": 0,
           "cut_sec": 0, "src_dur": 0, "out_dur": 0, "status": "", "out": "",
           "quality": [], "stage": "重剪", "mode": mode, "recut_from": name}
    tmp = os.path.join(BASE, "_tmp")
    os.makedirs(tmp, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    cp = os.path.join(tmp, base + "_recut.mp4")
    render_path = ""
    prev = None
    try:
        if not os.path.exists(path):
            raise RuntimeError("找不到原片：" + name)
        cache_file = os.path.join(BASE, "_tmp", "_transcripts_fast_%s.json" % engine)
        segs = transcribe_cached_fast(path, cache_file, engine,
                                     hint=studio._name_text(path))
        rep["transcript"] = segs_to_transcript(segs)
        hits, ai_meta = find_bad_with_ai(segs)
        rep["ai"] = ai_meta
        prev = _recut_prev_result(base)
        prev_manual = _norm_manual_ranges((prev or {}).get("manual_cuts") or [])
        drop_manual = set()
        for d in decisions:
            try:
                i = int(d.get("idx", -1))
            except Exception:
                continue
            act = d.get("action")
            if i >= MANUAL_IDX_BASE:
                # 对上次手动点选条目的改判：保留=撤销手动剪
                if act == "keep":
                    drop_manual.add(i - MANUAL_IDX_BASE)
                continue
            if not (0 <= i < len(hits)):
                continue
            h = hits[i]
            if act == "keep":
                h["cut_cats"] = []
                h["manual"] = "keep"
            elif act == "cut":
                forced = [c for c in (h.get("cats") or []) if WORDS_CUT.get(c)]
                h["cut_cats"] = forced or list(h.get("cats") or [])
                h["manual"] = "cut"
        edl = build_decision_list(hits, True, whole=True, pad=SUBTITLE_PAD)
        rep["hits"] = [{k: v for k, v in h.items() if k != "wt"} for h in hits]
        # 手动点选 = 继承上次的（未被改判保留）+ 这次新点的
        manual_raw = []
        for k, rng in enumerate(prev_manual):
            if k in drop_manual:
                continue
            manual_raw.append(rng)
        manual_raw.extend(task.get("manual_cuts") or [])
        manual_cuts = _norm_manual_ranges(manual_raw)
        if manual_cuts:
            lines = rep.get("transcript") or []

            def _line_at(a, b):
                best, best_ov = "", 0.0
                for ln in lines:
                    try:
                        ov = min(b, float(ln[1])) - max(a, float(ln[0]))
                    except Exception:
                        continue
                    if ov > best_ov:
                        best_ov, best = ov, str(ln[2])
                return best

            for k, (a, b) in enumerate(manual_cuts):
                ca, cb = max(0.0, round(a - SUBTITLE_PAD, 2)), round(b + SUBTITLE_PAD, 2)
                edl.append({
                    "idx": MANUAL_IDX_BASE + k, "start": a, "end": b,
                    "text": _line_at(a, b) or ("%.1fs-%.1fs" % (a, b)),
                    "cats": ["手动点选"], "words": [], "level": "人工",
                    "decision": "cut", "reason": "你手动点选：这句要剪掉",
                    "manual": "cut", "ranges": [[ca, cb]],
                    "cut_sec": round(cb - ca, 2), "mode": "整句+字幕余量",
                })
            rep["manual_cuts"] = [[a, b] for a, b in manual_cuts]
            log("  逐句手动点选：剪除 %d 句" % len(manual_cuts))
        rep["edl"] = edl
        rep["src_dur"] = round(duration(path), 1)
        rep["cut_sec"] = round(sum(x["cut_sec"] for x in edl), 1)
        log_decision_list(edl)
        cuts = []
        for x in edl:
            cuts.extend(x["ranges"])
        work = path
        if cuts:
            rep["cut"] = cut_video(work, cp, cuts)
            work = cp
            if task.get("subtitle_clean", True):
                cleaned, msg = clean_burned_subtitles(
                    work, segs, cuts, rep["src_dur"], tmp, task.get("erase_mode", "crop"))
                if cleaned != work:
                    rep["subtitle_clean"] = msg
                    log("  " + msg)
                    work = cleaned
        target = _recut_target_path(base, mode, (prev or {}).get("out") or "", out_dir)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        render_path = os.path.join(os.path.dirname(target), base + "._recut_tmp.mp4")
        try:
            if os.path.exists(render_path):
                os.remove(render_path)
        except Exception:
            pass
        if mode == "dedup" and DEDUP and os.path.exists(DEDUP):
            log("  强去重中（裁切/调色/颗粒/扫光/变速）...")
            r = subprocess.run([sys.executable, DEDUP, work, render_path, "--mode", "aggressive"],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", env=env_ff())
            if r.returncode != 0 or not os.path.exists(render_path):
                raise RuntimeError("重剪去重失败: " + (r.stdout or "")[-200:])
        elif cuts:
            subprocess.run([FFMPEG, "-y", "-i", work, "-c", "copy",
                            "-movflags", "+faststart", render_path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        else:
            ensure_916(path, render_path)
        # 新成片就位后替换旧成片，并删掉同一视频的旧版本（不再留带违规的旧文件）
        os.replace(render_path, target)
        render_path = ""
        removed = []
        for p in _recut_old_outputs(base, out_dir, target):
            try:
                os.remove(p)
                removed.append(os.path.basename(p))
            except Exception:
                pass
        if removed:
            log("  已删除旧版本：" + "、".join(removed))
        rep["out"] = os.path.basename(target)
        if os.path.dirname(os.path.abspath(target)) != os.path.abspath(out_dir):
            rep["stage"] = "原片"
        rep["out_dur"] = round(duration(target), 1)
        rep["status"] = "完成"
        rep["recut_at"] = time.strftime("%Y%m%d%H%M%S")
        rep["recut_replaced"] = removed
        log_diff(rep)
        log("重剪完成 → " + rep["out"] + "（已替换旧版本，只留这一条）")
    except Exception as e:
        log("重剪失败: " + str(e)[:160])
        rep["status"] = "失败"
        rep["err"] = str(e)[:200]
    finally:
        for fp in (cp, render_path, os.path.join(tmp, "_sub_erase.mp4"),
                   os.path.join(tmp, "_sub_reburn.mp4")):
            try:
                if fp and os.path.exists(fp):
                    os.remove(fp)
            except Exception:
                pass
    with LOCK:
        if rep.get("status") == "完成":
            # 报告里同一条视频的旧卡片被新结果原位替换，避免旧版本还挂在列表里
            kept, pos = [], None
            for r in TASK["results"]:
                same = (r.get("name") == base and r.get("stage") != "混剪"
                        and not str(r.get("out") or "").startswith("混剪"))
                if same:
                    if pos is None:
                        pos = len(kept)
                    continue
                kept.append(r)
            if pos is None:
                kept.append(rep)
            else:
                kept.insert(pos, rep)
            TASK["results"] = kept
        else:
            TASK["results"].append(rep)
        TASK["done"] = 1
        TASK["pct"] = 100
        TASK["running"] = False
        TASK["current"] = ""
        TASK["stage"] = ""
    save_results()


def transcribe_cached_fast(path, cache_file, engine, hint=""):
    """极速模式专用缓存：按 引擎+文件名+大小+修改时间 做 key，避免与旧结果串味"""
    cache = {}
    if os.path.exists(cache_file):
        try:
            cache = json.load(open(cache_file, encoding="utf-8"))
        except Exception:
            cache = {}
    try:
        mt = int(os.path.getmtime(path))
    except Exception:
        mt = 0
    key = "%s|%s|%s|%s" % (engine, os.path.basename(path), os.path.getsize(path), mt)
    if key in cache:
        return cache[key]
    segs = transcribe_fast(path, engine=engine, hint=hint or studio._name_text(path))
    cache[key] = segs
    try:
        json.dump(cache, open(cache_file, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    return segs


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _serve_media(self, path):
        """给浏览器 <video> 用的视频流；必须支持 Range(206)，否则进度条拖不动。"""
        try:
            size = os.path.getsize(path)
        except Exception:
            self.send_error(404)
            return
        rng = (self.headers.get("Range") or "").strip()
        start, end, status = 0, size - 1, 200
        m = re.match(r"bytes=(\d+)-(\d*)", rng)
        if m:
            try:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                if start < 0 or start >= size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
            except Exception:
                start, end, status = 0, size - 1, 200
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/api/videos":
            self._json({"videos": scan_videos(), "cfg": DEFAULT})
        elif p == "/api/ai-test":
            # 测试 AI key 是否可用：发一句固定文本，返回模型回复或错误
            key = (DEFAULT.get("ai_key") or "").strip()
            if not key:
                self._json({"ok": False, "msg": "还没有填 API 密钥"})
                return
            model = (DEFAULT.get("ai_model") or _AI_MODEL_DEFAULT).strip()
            body = json.dumps({"model": model,
                               "messages": [{"role": "user", "content": "只回复两个字：可用"}],
                               "max_tokens": 20}).encode("utf-8")
            req = urllib.request.Request(
                _AI_ENDPOINT, data=body,
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                method="POST")
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=60) as r:
                    out = json.loads(r.read().decode("utf-8", "replace"))
                ans = out["choices"][0]["message"]["content"]
                self._json({"ok": True, "reply": str(ans).strip(), "model": model})
            except urllib.error.HTTPError as e:
                self._json({"ok": False, "msg": "HTTP %d：%s" % (e.code, e.read().decode("utf-8", "replace")[:200])})
            except Exception as e:
                self._json({"ok": False, "msg": "%s: %s" % (type(e).__name__, str(e)[:200])})
        elif p == "/api/transcript":
            # 口播文案面板：按视频名从转写缓存里取完整逐句稿（只读、不重新识别）
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = os.path.basename((qs.get("name") or [""])[0])
            engine = (qs.get("engine") or ["sensevoice"])[0]
            cache_files = [
                os.path.join(BASE, "_tmp", "_transcripts_fast_%s.json" % engine),
                os.path.join(BASE, "_tmp", "_transcripts_raw_%s.json" % _asr_tag()),
                os.path.join(BASE, "_tmp", "_transcripts_%s.json" % _asr_tag()),
            ]
            tr = []
            for cf in cache_files:
                tr = cached_transcript(name, cf)
                if tr:
                    break
            if not tr:
                with LOCK:
                    for r in TASK["results"]:
                        if os.path.basename(str(r.get("name", ""))) == name:
                            tr = r.get("transcript") or []
                            break
            self._json({"ok": True, "name": name, "transcript": tr})
        elif p == "/api/media":
            # 给审片对比用的视频流；只允许素材夹/成品夹下的单个文件，防目录穿越
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            f = os.path.basename((qs.get("file") or [""])[0])
            kind = (qs.get("kind") or ["src"])[0]
            root = DEFAULT["out"] if kind == "out" else DEFAULT["src"]
            path = os.path.join(root, f)
            if not f or not os.path.isfile(path):
                # 成片可能被手动移进 原片/ 或 混剪/ 子目录
                for sub in ("原片", "混剪"):
                    p2 = os.path.join(root, sub, f)
                    if os.path.isfile(p2):
                        path = p2
                        break
            if not os.path.isfile(path):
                self.send_error(404)
                return
            self._serve_media(path)
        elif p == "/api/pick":
            # 弹系统原生文件夹选择框，返回绝对路径（网页 JS 出于安全无法自己拿到）
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            which = (qs.get("which") or ["src"])[0]
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                start = DEFAULT.get(which) or ""
                if not os.path.isdir(start):
                    start = os.path.join(os.path.expanduser("~"), "Desktop")
                    if not os.path.isdir(start):
                        start = os.getcwd()
                path = filedialog.askdirectory(
                    initialdir=start,
                    title="选择" + ("素材" if which == "src" else "成品") + "文件夹")
                root.destroy()
                if path:
                    self._json({"ok": True, "path": os.path.normpath(path), "which": which})
                else:
                    self._json({"ok": False, "msg": "已取消选择"})
            except Exception as e:
                self._json({"ok": False, "msg": "选择框打开失败: " + str(e)[:150]})
        elif p == "/api/words":
            self._json({"words": WORDS})
        elif p == "/api/ai-rules":
            learned = load_learned_rules()
            self._json({"ok": bool(learned), "learned": learned})
        elif p == "/api/changelog":
            try:
                cl_path = os.path.join(BASE, "更新日志.md")
                with open(cl_path, encoding="utf-8") as f:
                    txt = f.read()
                self._json({"ok": True, "text": txt,
                            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(cl_path)))})
            except Exception as e:
                self._json({"ok": False, "text": "", "msg": str(e)[:120]})
        elif p == "/api/intel":
            try:
                self._json({"ok": True, **fetch_intel()})
            except Exception as e:
                self._json({"ok": False, "msg": str(e)})
        elif p == "/api/checkvideo":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (qs.get("name") or [""])[0]
            path = os.path.join(DEFAULT["src"], name)
            if not name or not os.path.exists(path):
                self._json({"ok": False, "msg": "文件不存在"})
            else:
                try:
                    self._json({"ok": True, **check_video(path)})
                except Exception as ex:
                    self._json({"ok": False, "msg": str(ex)[:150]})
        elif p == "/api/status":
            with LOCK:
                snap = dict(TASK)
            # 算好 ETA 给前端显示，前端不用重复实现
            _, left = eta_state(snap.get("done") or 0, snap.get("total") or 0, snap.get("started"))
            snap["eta"] = fmt_secs(left) if (snap.get("running") and left is not None) else ""
            elapsed, _ = eta_state(snap.get("done") or 0, snap.get("total") or 0, snap.get("started"))
            snap["elapsed"] = fmt_secs(elapsed) if snap.get("running") else ""
            self._json(snap)
        elif p == "/api/report":
            with LOCK:
                res = list(TASK["results"])
                started = TASK.get("started")
            lines = []
            # 顶部汇总：一眼看清成果与失败（借鉴 Job/Stage/Attempt 分层的做法）
            ok = [r for r in res if r.get("status") == "完成"]
            skip = [r for r in res if r.get("status") == "跳过"]
            fail = [r for r in res if r.get("status") == "失败"]
            total_sec = round(sum(float(r.get("secs") or 0) for r in res), 1)
            elapsed, _ = eta_state(len(res), len(res), started)
            lines.append("千川视频工作台 · 剪辑报告")
            lines.append("生成时间: " + time.strftime("%Y-%m-%d %H:%M:%S"))
            lines.append("-" * 60)
            lines.append("汇总：共 %d 条｜完成 %d · 跳过 %d · 失败 %d" %
                         (len(res), len(ok), len(skip), len(fail)))
            lines.append("处理耗时合计: %s｜任务总耗时: %s" %
                         (fmt_secs(total_sec), fmt_secs(elapsed)))
            if fail:
                lines.append("失败清单（优先处理）:")
                for r in fail:
                    lines.append("  · %s — %s" % (r.get("name", ""), (r.get("err") or "")[:80]))
            if skip:
                lines.append("跳过清单（成片已存在，未重复处理）:")
                for r in skip:
                    lines.append("  · " + r.get("name", ""))
            lines.append("-" * 60)
            for r in res:
                lines.append("=" * 60)
                stage = r.get("stage", "")
                lines.append(("【%s】" % stage if stage else "") + "视频: " + r.get("name", ""))
                if r.get("secs"):
                    lines.append("耗时: %ss" % r["secs"])
                lines.append("状态: " + r.get("status", "") + " | 剪除: " + str(r.get("cut", 0)) + " 段")
                if stage == "混剪":
                    lines.append("时长: %ss | 镜头数: %s | 配音: %s" %
                                 (r.get("dur", ""), r.get("clips", ""), r.get("voice", "")))
                    lines.append("开头钩子: " + r.get("hook", ""))
                    if r.get("tag"):
                        lines.append("品类标签: " + r["tag"])
                    lines.append("使用素材: " + " / ".join(os.path.basename(x) for x in r.get("sources", [])))
                    if r.get("cover"):
                        lines.append("封面: " + r["cover"])
                    if r.get("srt"):
                        lines.append("字幕文件: " + r["srt"])
                for h in r.get("hits", []):
                    lines.append("  [%s-%ss] %s: %s" %
                                 (h["start"], h["end"], "/".join(h["cats"]), h["text"]))
                if r.get("edl"):
                    lines.append("  ---- 剪辑决策表（逐句·与原片差异）----")
                    for x in r["edl"]:
                        act = {"cut": "剪除", "keep": "保留", "notice": "提示"}.get(
                            x.get("decision"), "")
                        rng = "、".join("%.1f-%.1fs" % (a, b) for a, b in x.get("ranges", []))
                        lines.append("  [%s] %s-%ss %s [%s %s]" % (
                            act, x["start"], x["end"], x["text"], x.get("level", ""),
                            "/".join(x.get("cats", []))))
                        lines.append("       原因: %s%s" % (
                            x.get("reason", ""),
                            (" | 实际剪除: " + rng + "（%.1fs，%s）" %
                             (x.get("cut_sec", 0), x.get("mode", ""))) if rng else ""))
                if r.get("src_dur") or r.get("out_dur"):
                    lines.append("  >>> 与原片差异：%ss → %ss｜剪除 %s 段 / %.1fs" % (
                        r.get("src_dur", "?"), r.get("out_dur", "?"),
                        r.get("cut", 0), r.get("cut_sec", 0)))
                if r.get("recut_from"):
                    lines.append("  >>> 重剪自：" + r["recut_from"])
                for q in r.get("quality", []):
                    lines.append("  画面[%s] %s" % (q.get("type", ""), q.get("msg", "")))
                for x in r.get("frame_hits", []):
                    lines.append("  画面文字[约%ss] %s | 命中: %s | 原文: %s" %
                                 (x.get("t", ""), "/".join(x.get("cats", [])),
                                  ",".join(x.get("words", [])), x.get("text", "")))
                if r.get("erase"):
                    lines.append("画面擦除: " + str(r["erase"]))
                if r.get("out"):
                    lines.append("成品: " + r["out"])
                if r.get("skip_reason"):
                    lines.append("跳过原因: " + r["skip_reason"])
                if r.get("err"):
                    lines.append("错误: " + r["err"])
            b = ("\n".join(lines) if lines else "暂无结果").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename=report.txt")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif p in ("/", "/index.html"):
            f = os.path.join(WEB, "index.html")
            if os.path.exists(f):
                b = open(f, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            else:
                self.send_error(404, "index.html 缺失")
        else:
            self.send_error(404)

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n).decode("utf-8") if n else "{}"
        try:
            data = json.loads(raw)
        except Exception:
            data = {}
        if p == "/api/checktext":
            # 手动贴文案检测（标题/口播稿都行）
            text = data.get("text", "")
            self._json({"ok": True, "hits": check_image_text(text)})
        elif p == "/api/ocr":
            # 上传图片base64 → OCR → 词库检测
            b64 = data.get("image", "")
            if not b64:
                self._json({"ok": False, "msg": "没有图片数据"}); return
            try:
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                img = base64.b64decode(b64)
                fd, tmp = tempfile.mkstemp(suffix=".png")
                os.close(fd)
                open(tmp, "wb").write(img)
                text, err = ocr_image(tmp)
                try: os.remove(tmp)
                except Exception: pass
                if err:
                    self._json({"ok": False, "msg": "OCR失败: " + err[:150]}); return
                self._json({"ok": True, "text": text, "hits": check_image_text(text)})
            except Exception as e:
                self._json({"ok": False, "msg": str(e)[:150]})
        elif p == "/api/pipeline/start":
            if TASK["running"]:
                self._json({"ok": False, "msg": "任务正在运行"}); return
            files = data.get("files", [])
            if not files:
                self._json({"ok": False, "msg": "没有选中视频"}); return
            for k in ("src", "out", "mode"):
                if data.get(k):
                    DEFAULT[k] = data[k]
            if "extra_keywords" in data:
                DEFAULT["extra_keywords"] = str(data.get("extra_keywords") or "").strip()[:200]
            save_cfg()
            n = len(files)
            try:
                mc = int(data.get("mix_count") or 0)
            except Exception:
                mc = 0
            if mc <= 0:
                mc = max(1, round(n * 0.8))
            mc = max(1, min(mc, 50))
            try:
                td = float(data.get("target_dur") or 22)
            except Exception:
                td = 22.0
            td = max(10.0, min(60.0, td))
            opts = {
                "do_cut": True,
                "clean_dedup": data.get("clean_dedup", True),
                "auto_fix": data.get("auto_fix", True),
                "mode": DEFAULT.get("mode", "subtle"),
                "erase_mode": data.get("erase_mode", "off"),
                "voice_mode": data.get("voice_mode", "original"),
                "add_subtitle": data.get("add_subtitle", True),
                "add_bgm": data.get("add_bgm", True),
                "make_cover": data.get("make_cover", False),
                "target_dur": td,
                "mix_count": mc,
                "extra_keywords": DEFAULT.get("extra_keywords", ""),
            }
            threading.Thread(target=worker_pipeline, args=(files, opts), daemon=True).start()
            self._json({"ok": True, "msg": f"已启动：原片 {n} 条 → 混剪约 {mc} 条", "mix_count": mc})
        elif p == "/api/fast/start":
            if TASK["running"]:
                self._json({"ok": False, "msg": "任务正在运行"}); return
            files = data.get("files", [])
            if not files:
                self._json({"ok": False, "msg": "没有选中视频"}); return
            for k in ("src", "out"):
                if data.get(k):
                    DEFAULT[k] = data[k]
            if "extra_keywords" in data:
                DEFAULT["extra_keywords"] = str(data.get("extra_keywords") or "").strip()[:200]
            save_cfg()
            engine = data.get("engine", "sensevoice")
            if engine not in ("sensevoice", "small"):
                engine = "sensevoice"
            opts = {"engine": engine, "do_cut": bool(data.get("do_cut", True)),
                    "suffix": "_已清理",
                    "whole_cut": bool(data.get("whole_cut", True)),
                    "subtitle_clean": bool(data.get("subtitle_clean", True)),
                    "erase_mode": data.get("erase_mode", "crop")}
            n = len(files)
            threading.Thread(target=worker_fast, args=(files, opts), daemon=True).start()
            self._json({"ok": True, "msg": f"已启动极速去违规词：{n} 条（{engine}）"})
        elif p == "/api/dedup/start":
            if TASK["running"]:
                self._json({"ok": False, "msg": "任务正在运行"}); return
            files = data.get("files", [])
            if not files:
                self._json({"ok": False, "msg": "没有选中视频"}); return
            for k in ("src", "out"):
                if data.get(k):
                    DEFAULT[k] = data[k]
            if "extra_keywords" in data:
                DEFAULT["extra_keywords"] = str(data.get("extra_keywords") or "").strip()[:200]
            save_cfg()
            engine = data.get("engine", "sensevoice")
            if engine not in ("sensevoice", "small"):
                engine = "sensevoice"
            mode = data.get("mode", "aggressive")
            if mode not in ("subtle", "aggressive"):
                mode = "aggressive"
            opts = {"engine": engine, "mode": mode,
                    "do_cut": bool(data.get("do_cut", True)),
                    "suffix": "_强去重",
                    "whole_cut": bool(data.get("whole_cut", True)),
                    "subtitle_clean": bool(data.get("subtitle_clean", True)),
                    "erase_mode": data.get("erase_mode", "crop")}
            n = len(files)
            threading.Thread(target=worker_dedup, args=(files, opts), daemon=True).start()
            self._json({"ok": True, "msg": f"已启动强去重：{n} 条（{mode}）"})
        elif p == "/api/recut":
            # 按用户改过的决策重剪单条：只读缓存转写，不动素材夹/成品夹配置
            if TASK["running"]:
                self._json({"ok": False, "msg": "任务正在运行，请等跑完再重剪"}); return
            name = os.path.basename(str(data.get("name") or "").strip())
            if not name:
                self._json({"ok": False, "msg": "没有指定视频"}); return
            if not name.lower().endswith(".mp4"):
                name += ".mp4"
            decisions = data.get("decisions") or []
            if not isinstance(decisions, list):
                decisions = []
            manual_cuts = data.get("manual_cuts") or []   # 用户逐句点选要剪的区间 [[s,e],...]
            if not isinstance(manual_cuts, list):
                manual_cuts = []
            if not decisions and not manual_cuts:
                self._json({"ok": False, "msg": "没有点选任何一句，无需重剪"}); return
            mode = data.get("mode", "fast")
            if mode not in ("fast", "dedup"):
                mode = "fast"
            engine = data.get("engine", "sensevoice")
            if engine not in ("sensevoice", "small"):
                engine = "sensevoice"
            task = {"name": name, "decisions": decisions, "manual_cuts": manual_cuts,
                    "mode": mode, "engine": engine, "out_dir": DEFAULT["out"],
                    "subtitle_clean": bool(data.get("subtitle_clean", True)),
                    "erase_mode": data.get("erase_mode", "crop")}
            threading.Thread(target=worker_recut, args=(task,), daemon=True).start()
            n_chg = len(decisions) + len(manual_cuts)
            self._json({"ok": True, "msg": f"已提交重剪：{name[:26]}（{n_chg} 处改动）"})
        elif p == "/api/mix/start":
            if TASK["running"]:
                self._json({"ok": False, "msg": "任务正在运行"}); return
            files = data.get("files", [])
            if not files:
                self._json({"ok": False, "msg": "没有选中视频"}); return
            for k in ("src", "out", "mode"):
                if data.get(k):
                    DEFAULT[k] = data[k]
            if "extra_keywords" in data:
                DEFAULT["extra_keywords"] = str(data.get("extra_keywords") or "").strip()[:200]
            save_cfg()
            n = len(files)
            try:
                mc = int(data.get("mix_count") or 0)
            except Exception:
                mc = 0
            if mc <= 0:
                mc = max(1, round(n * 0.8))
            mc = max(1, min(mc, 50))
            try:
                td = float(data.get("target_dur") or 22)
            except Exception:
                td = 22.0
            td = max(10.0, min(60.0, td))
            opts = {
                "voice_mode": data.get("voice_mode", "original"),
                "add_subtitle": data.get("add_subtitle", True),
                "add_bgm": data.get("add_bgm", True),
                "make_cover": data.get("make_cover", False),
                "target_dur": td,
                "mix_count": mc,
                "extra_keywords": DEFAULT.get("extra_keywords", ""),
            }
            threading.Thread(target=worker_mix_only, args=(files, opts), daemon=True).start()
            self._json({"ok": True, "msg": f"已启动：仅混剪约 {mc} 条（跳过原片）", "mix_count": mc})
        elif p == "/api/start":
            if TASK["running"]:
                self._json({"ok": False, "msg": "任务正在运行"}); return
            files = data.get("files", [])
            if not files:
                self._json({"ok": False, "msg": "没有选中视频"}); return
            for k in ("src", "out", "mode"):
                if data.get(k):
                    DEFAULT[k] = data[k]
            if "extra_keywords" in data:
                DEFAULT["extra_keywords"] = str(data.get("extra_keywords") or "").strip()[:200]
            for k in ("cut_price", "cut_material", "auto_fix"):
                if k in data:
                    DEFAULT[k] = bool(data[k])
            save_cfg()
            opts = {"do_cut": data.get("do_cut", True),
                    "do_dedup": data.get("do_dedup", True),
                    "auto_fix": data.get("auto_fix", DEFAULT.get("auto_fix", True)),
                    "frame_ocr": data.get("frame_ocr", True),
                    "erase_mode": data.get("erase_mode", "off"),
                    "mode": DEFAULT["mode"]}
            threading.Thread(target=worker, args=(files, opts), daemon=True).start()
            self._json({"ok": True, "msg": "已启动"})
        elif p == "/api/ai-learn":
            # 让 AI 重新通读最新规则资料并保存学习笔记
            res = learn_rules_from_sources()
            if res.get("ok"):
                log("  AI 重新学习完成：%s" % res.get("msg"))
            self._json(res)
        elif p == "/api/words":
            # 保存词库：{words:[{name,level,cut,words(str),fix}, ...]}
            try:
                raw_words = data.get("words", [])
                json.dump({"_说明": "每行/逗号/空格分隔均可；cut=false 只提示不剪；网页可直接编辑",
                           "_来源": "抖音电商规范+广告法+千川拒审实战",
                           "words": raw_words},
                          open(WORDS_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                global WORDS
                WORDS = load_words()
                self._json({"ok": True, "msg": "词库已保存并生效", "count": len(WORDS)})
            except Exception as e:
                self._json({"ok": False, "msg": str(e)})
        elif p == "/api/cancel":
            with LOCK:
                TASK["cancel"] = True
            log("收到取消指令")
            self._json({"ok": True})
        elif p == "/api/save-cfg":
            # 路径/设置一改就存盘，刷新页面不会还原
            for k in ("src", "out", "mode"):
                if k in data and data[k]:
                    DEFAULT[k] = data[k]
            if "extra_keywords" in data:
                DEFAULT["extra_keywords"] = str(data.get("extra_keywords") or "").strip()[:200]
            if "auto_fix" in data:
                DEFAULT["auto_fix"] = bool(data["auto_fix"])
            if "ai_audit" in data:
                DEFAULT["ai_audit"] = bool(data["ai_audit"])
            if "ai_key" in data:
                DEFAULT["ai_key"] = str(data.get("ai_key") or "").strip()
            if "ai_model" in data:
                DEFAULT["ai_model"] = str(data.get("ai_model") or "").strip()
            if "subtitle_clean" in data:
                DEFAULT["subtitle_clean"] = bool(data["subtitle_clean"])
            if "erase_mode" in data:
                DEFAULT["erase_mode"] = str(data.get("erase_mode") or "crop")
            if "clean_erase_mode" in data:
                DEFAULT["clean_erase_mode"] = str(data.get("clean_erase_mode") or "crop")
            save_cfg()
            self._json({"ok": True, "cfg": DEFAULT})
        elif p == "/api/open":
            path = data.get("path") or DEFAULT["out"]
            try:
                os.startfile(path)
                self._json({"ok": True})
            except Exception as e:
                self._json({"ok": False, "msg": str(e)})
        else:
            self.send_error(404)


if __name__ == "__main__":
    # 服务进程内也要清代理，否则 whisper 首次下载模型走代理会 502
    for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        os.environ.pop(_k, None)
    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
    load_cfg()
    try:
        base_port = int(os.environ.get("QCPORT") or 8756)
    except Exception:
        base_port = 8756
    fixed_port = bool(os.environ.get("QCPORT"))
    srv = None
    port = base_port
    last_err = None
    for off in range(0, 12):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", base_port + off), H)
            port = base_port + off
            break
        except OSError as ex:
            last_err = ex
            if fixed_port:
                break
    if srv is None:
        print("  启动失败：端口被占用或无法监听：%s" % last_err)
        sys.exit(1)
    print("=" * 52)
    if port != base_port:
        print("  端口 %d 被占用（可能旧的工作台窗口还开着），已自动改用 %d" % (base_port, port))
    print("  千川视频工作台已启动")
    print(f"  浏览器打开: http://127.0.0.1:{port}")
    print("  关闭此窗口即停止服务")
    print("=" * 52)
    if not os.environ.get("QCNOBROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
