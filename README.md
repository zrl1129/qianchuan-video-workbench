# 千川视频工作台

本地运行的抖音电商带货素材合规剪辑工作台：**语音转写 → 违禁词 / 价格促销识别 → AI 逐句复核 → 剪掉违规句 → 统一 9:16 竖屏 → 可选强去重**。全程本地处理（只有开启 AI 判定时会把文案发给智谱模型）。

## 功能

- 🎬 素材夹勾选批量处理，成品自动输出到成品夹
- 🛡️ 违禁词库 20 类（词库可视化编辑）+ 否定/疑问语境降级
- 💰 价格/促销按写法识别：9块9、买一送一、以前卖七八十、原来要一百多、现在只要99（有没有“块/元”都认）
- 🤖 AI 逐句复核（可选）：全篇通读后逐句判断，拿不准就留，只剪严重/明显违规 + 价格
- 📚 AI 自学最新平台规则，界面可查看「📚 看AI学的规则」
- ♻️ 强去重优先复用剪完原片（`_已清理.mp4`），不再重复剪
- 📝 逐句决策表、点击行可单条重剪、视频对比审片
- 🔀 成片统一 9:16（1080×1920，非竖屏自动居中 + 模糊填充）
- 📋 更新日志：侧边栏「📋 更新日志」，对应 `更新日志.md`

## 快速开始（Windows）

环境要求：Windows 10/11，Python 3.12 或 3.13（安装时勾选 Add python to PATH），Git。

```powershell
git clone https://github.com/zrl1129/qianchuan-video-workbench.git
cd qianchuan-video-workbench
.\一键部署.bat
```

`一键部署.bat` 会自动完成：

1. 检测 Python，安装 `requirements.txt` 里的依赖（阿里云/清华镜像）
2. 下载 SenseVoice 语音模型到 `models/sensevoice/`（约 229MB，来自 hf-mirror，可断点续传）
3. 检查 ffmpeg：没有则自动下载到 `tools/ffmpeg-bin/`
4. 没有 `config.json` 时从 `config.example.json` 生成一份

部署完双击 **`启动工作台.bat`**，浏览器会自动打开 `http://127.0.0.1:8756`。

> 旧提示里的 `千川视频工作台_便携版` 已废弃；换电脑只需要 Git clone + 一键部署。

## 目录约定

- 素材夹：`D:\Desktop\下载`
- 成品夹：`D:\Desktop\剪辑`

可在界面修改并保存（会写入本地 `config.json`，该文件不入库）。

## 开启 AI 判定（可选）

不填密钥也能正常用本地词库 + 价格规则；开启 AI 需要智谱开放平台的密钥：

1. 打开 [智谱开放平台](https://open.bigmodel.cn/) 创建 API Key（标准 key 形如 `xxxx.xxxx`）
2. 把 `config.example.json` 复制为 `config.json`（或直接用项目里已有的）
3. 在 `config.json` 里填 `"ai_key": "你的密钥"`，`ai_model` 默认走免费模型 `glm-4-flash-250414`
4. 重启工作台，界面 AI 行点「🔌 测试」确认可用

**⚠️ `config.json`、`models/`、`_tmp/`、`qc_monitor/node.exe` 都不会上传到 GitHub（已在 `.gitignore` 里排除），你的密钥不会公开。**

## 目录结构

```
server.py            本地 HTTP 后端（零第三方 Web 框架）
studio.py            剪辑核心：切片/拼接/转码/9:16 补齐
fast_asr.py          SenseVoice 极速转写
tools/dedup_av.py    强去重
web/index.html       工作台前端页面（单文件）
words.json           违禁词库
ai_learned.json      AI 自学的最新平台规则笔记
ai_rule_sources.md   AI 学习资料来源
assets/bgm/          内置背景音乐
models/              语音模型（不入库，一键部署下载）
启动工作台.bat        启动服务并打开浏览器
安装依赖.bat          只安装 Python 依赖
一键部署.bat          依赖 + 模型 + ffmpeg 全自动部署
更新日志.md           每次改动记录
```

## 附加：千川实时盯盘（可选）

`启动千川盯盘.bat` + `qc_monitor/monitor.js` 是另附的实时盯盘小工具（默认端口 8791，使用专用 Chrome 配置 `qc_monitor/chrome-profile`）。换电脑需要自备 Node.js 可执行文件放到 `qc_monitor/node.exe`（该文件不入库）。无需盯盘可以忽略。

## 常见问题

- **启动提示缺少依赖**：先双击 `安装依赖.bat` 或 `一键部署.bat`。
- **没有 ffmpeg**：重新运行 `一键部署.bat`，或把 `ffmpeg.exe` / `ffprobe.exe` 放到 `tools\ffmpeg-bin\`，或加入系统 PATH。
- **模型下载慢/中断**：重新运行 `一键部署.bat` 会续传；Whisper 引擎首次自动下载模型可先设置环境变量 `HF_ENDPOINT=https://hf-mirror.com`。
- **端口被占用**：工作台会自动顺延端口，窗口里会打印实际地址。

## 说明

- 本项目只做本地素材处理，不连接千川账号、不自动发布；素材版权与投放合规由使用者自行负责。
- 更新日志按时间记录每次改动，详见 `更新日志.md`。
