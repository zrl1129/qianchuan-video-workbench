#!/usr/bin/env python3
"""
视频音画物理去重脚本（对应去重方法论第一层：画面 + 音频 + 元数据）
支持 subtle（无感模式，适合影视/双语剧集）与 aggressive（强化模式，含微扫光叠加，适合切片/带货）。
"""

from __future__ import annotations

import argparse
import os
import random
import subprocess
import sys


def get_video_info(input_path: str) -> tuple[int, int, float]:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate",
        "-of", "csv=p=0",
        input_path,
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    parts = out.split(",")
    w, h = int(parts[0]), int(parts[1])
    num, den = parts[2].split("/")
    fps = float(num) / float(den) if float(den) != 0 else 30.0
    return w, h, fps


def get_audio_sample_rate(input_path: str) -> int:
    """读取源音频真实采样率（44100/48000/22050…）；视频没音轨时按 48000 处理"""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=sample_rate", "-of", "csv=p=0", input_path,
    ]
    try:
        out = subprocess.check_output(cmd, text=True).strip().splitlines()
        sr = int(float(out[0])) if out and out[0] else 48000
        return sr if sr >= 8000 else 48000
    except Exception:
        return 48000


def _is_ratio_916(w: int, h: int, tol: float = 0.015) -> bool:
    return w > 0 and h > 0 and abs(w / float(h) - 9.0 / 16.0) <= tol


def _is_upload_ready(w: int, h: int) -> bool:
    """千川只收 1080x1920；4K(2160x3840) 虽是 9:16 但宽度超标，必须缩放。"""
    return _is_ratio_916(w, h) and abs(w - 1080) <= 2 and abs(h - 1920) <= 2


def build_filter_complex(w: int, h: int, mode: str, seed: int | None = None,
                         sr: int = 48000) -> tuple[str, str]:
    rng = random.Random(seed)

    # 0. 成片固定 1080x1920：源不是 1080x1920 就先补/缩成 1080x1920（前景完整居中 + 同画面放大模糊铺底），
    #    后续裁切/调色/扫光都在 1080x1920 画布上做；4K 9:16 也必须缩，否则千川拒收。
    out_w, out_h = w, h
    pre = ""
    if not _is_upload_ready(w, h):
        out_w, out_h = 1080, 1920
        pre = (
            "[0:v]split=2[bgs][fgs];"
            f"[bgs]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},"
            "boxblur=24:2,eq=brightness=-0.06[bgs2];"
            f"[fgs]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease[fgs2];"
            "[bgs2][fgs2]overlay=(W-w)/2:(H-h)/2:shortest=1,setsar=1[norm];"
        )
        src_label = "[norm]"
    else:
        src_label = "[0:v]"

    # 1. 微裁切放大（保持静止，不晃动，不裁掉字幕安全区）
    crop_ratio = 0.982 if mode == "subtle" else 0.965
    cw = int(out_w * crop_ratio) // 2 * 2
    ch = int(out_h * crop_ratio) // 2 * 2
    max_x = max(0, out_w - cw)
    max_y = max(0, out_h - ch)
    cx = rng.randint(0, max_x) // 2 * 2 if max_x > 0 else 0
    cy = rng.randint(0, max_y) // 2 * 2 if max_y > 0 else 0

    # 2. 色彩/色相/锐化/动态颗粒随机微调（保证肉眼观感自然不糊）
    contrast = round(rng.uniform(1.02, 1.045), 3)
    saturation = round(rng.uniform(1.03, 1.07), 3)
    brightness = round(rng.uniform(0.004, 0.012), 3)
    gamma = round(rng.uniform(1.008, 1.022), 3)
    hue_shift = rng.choice([-3, -2, 2, 3])
    noise_level = 3 if mode == "subtle" else 5

    # 3. 音频去重参数前置计算，确保视频 setpts 与音频 pitch_factor * tempo 严格同速不音画错位
    pitch_factor = round(rng.uniform(1.018, 1.035), 4) if mode == "subtle" else round(rng.uniform(1.03, 1.055), 4)
    tempo = round(rng.uniform(1.008, 1.015), 3) if mode == "subtle" else round(rng.uniform(1.02, 1.05), 3)
    total_speed = round(pitch_factor * tempo, 6)
    noise_amp = 0.010 if mode == "subtle" else 0.015

    v_chain = (
        f"{src_label}setpts=PTS/{total_speed},fps=30,crop={cw}:{ch}:{cx}:{cy},scale={out_w}:{out_h}:flags=lanczos,"
        f"eq=contrast={contrast}:saturation={saturation}:brightness={brightness}:gamma={gamma},"
        f"hue=h={hue_shift},unsharp=3:3:0.25,noise=alls={noise_level}:allf=t+u"
    )

    if mode == "aggressive":
        # 对应视频中“极低透明度扫光/动态干扰层”：用程序化动态微亮光带以 2.5% 不透明度叠加
        # 扫光层在 1/8 分辨率下用 geq 生成再放大叠加：几何与透明度等价，计算量降为 1/64，
        # 避免 4K/60fps 素材逐像素逐帧 geq 拖到十几分钟一条。
        ss = 8
        sw = max(64, (out_w // ss) // 2 * 2)
        sh = max(64, (out_h // ss) // 2 * 2)
        sweep_speed = 380.0 / ss
        sweep_width = 90.0 / ss
        sweep_span = (out_w + out_h) / ss
        v_filter = pre + (
            f"{v_chain},format=rgba[base];"
            f"color=c=black@0.0:s={sw}x{sh}:r=30,format=rgba,"
            f"geq=r='255':g='255':b='255':a='if(lt(abs((X+Y*0.4)-mod(T*{sweep_speed:.2f},{sweep_span:.2f})),{sweep_width:.2f}),7,0)',"
            f"scale={out_w}:{out_h}:flags=bilinear,format=rgba[sweep];"
            f"[base][sweep]overlay=0:0:shortest=1,format=yuv420p[vout]"
        )
    else:
        v_filter = pre + f"{v_chain},format=yuv420p[vout]"

    a_filter = (
        # 必须用源音频真实采样率 sr（不能写死 48000），否则 44100Hz 素材音频会额外快 8.8% 导致音画不同步
        f"[0:a]asetrate={sr}*{pitch_factor},aresample=48000,atempo={tempo},"
        f"equalizer=f=150:width_type=o:width=1.2:g=-1.5,"
        f"equalizer=f=2400:width_type=o:width=1.4:g=1.8,"
        f"equalizer=f=3200:width_type=o:width=1.5:g=1.2[voice];"
        f"anoisesrc=color=pink:r=48000:a={noise_amp}[pink];"
        f"[voice][pink]amix=inputs=2:duration=first:weights=1 0.28[aout]"
    )

    return v_filter, a_filter


def main() -> None:
    parser = argparse.ArgumentParser(description="音画物理去重处理器")
    parser.add_argument("input", help="输入视频路径")
    parser.add_argument("output", help="输出视频路径")
    parser.add_argument("--mode", choices=["subtle", "aggressive"], default="subtle",
                        help="subtle=无感模式(适合影视/双语字幕), aggressive=强化模式(含微扫光叠加,适合切片/带货)")
    parser.add_argument("--seed", type=int, default=None, help="随机种子（可选，用于复现参数）")
    parser.add_argument("--encoder", default="libx264", help="视频编码器，默认 libx264（Windows/Linux通用），macOS 可传 h264_videotoolbox")
    parser.add_argument("--bitrate", default="5200k", help="视频码率，默认 5200k")
    parser.add_argument("--preset", default="fast", help="libx264 编码预设，默认 fast（4K/60fps 下比 medium 快约 2 倍，CRF20 观感无差）")
    parser.add_argument("--dry-run", action="store_true", help="仅打印 ffmpeg 命令不执行")
    args = parser.parse_args()

    if not os.path.exists(args.input):
        print(f"Error: input file not found: {args.input}", file=sys.stderr)
        sys.exit(1)

    w, h, _ = get_video_info(args.input)
    sr = get_audio_sample_rate(args.input)
    v_filter, a_filter = build_filter_complex(w, h, args.mode, args.seed, sr)
    filter_complex = f"{v_filter};{a_filter}"

    cmd = [
        "ffmpeg", "-y",
        "-i", args.input,
        "-map_metadata", "-1",
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", args.encoder,
    ]
    if args.encoder == "h264_videotoolbox":
        cmd += ["-profile:v", "high", "-b:v", args.bitrate]
    else:
        cmd += ["-preset", args.preset, "-crf", "20"]

    cmd += [
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart",
        args.output,
    ]

    print("FFmpeg command:")
    print(" ".join(cmd))
    if args.dry_run:
        return

    subprocess.run(cmd, check=True)
    print(f"Done: {args.output}")


if __name__ == "__main__":
    main()
