# phone-quiz-auto

安卓手机自动答题脚本，**adb 直控手机本体**，不依赖电脑投屏画面。

投屏软件（如 OPPO 互联、AirPlay）只传画面、不给控制通道，靠鼠标点投屏窗口容易错位；本脚本直接通过 adb 读取手机界面并点击，锁屏或换投屏方式都不影响。

## 工作原理

```
uiautomator dump  ─┐
                   ├─→ 提取题干 + 选项 ─→ OpenAI 兼容模型出答案 ─→ adb input tap
screencap + OCR  ─┘
```

- **读屏双通道**：优先 `uiautomator dump` 直接拿文字和控件坐标（快且准）；遇到企业微信 WebView、Flutter 等不暴露无障碍文字的页面，自动切到 macOS Vision 框架中文 OCR。
- **题目识别**：支持 `A.` 字母标记、`A正确` 紧贴中文、字母圆标与正文分离、以及无字母标记的图标选项四种布局；自动识别判断/单选/多选；多选逐项点击。
- **防误触**：绝不自动点「交卷 / 提交试卷 / 退出 / 上一题 / 确定」；检测到交卷确认框立即停止；选项坐标与底部导航重叠时拒绝点击；连续 3 次读到同一题自动停下。

## 环境要求

- macOS 12+（OCR 依赖系统自带 Vision 框架；只用 uiautomator 的话 Linux/Windows 也可，需自行替换 OCR）
- Android 手机，已开启「开发者选项 → USB 调试」
- Python 3.9+（仅标准库，无需 pip 依赖）
- 一个 OpenAI 兼容的聊天补全接口

## 快速开始

**1. 准备 adb**

```bash
mkdir -p bin
curl -L -o /tmp/platform-tools.zip "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip"
unzip -q /tmp/platform-tools.zip -d bin
```

或用 Homebrew：`brew install --cask android-platform-tools`，然后改 `auto_quiz.py` 里的 `ADB` 路径。

**2. 编译 OCR 工具（macOS）**

```bash
swiftc -O ocr.swift -o ocr
```

**3. 连接手机**

数据线连接手机，手机上勾选「一律允许使用这台计算机进行调试」并点「允许」。

```bash
./adb.sh devices        # 应显示 device，不是 unauthorized
```

端口 5037 被占用时 `adb.sh` 会自动换到 15037 / 25037；`auto_quiz.py` 也会自动挑一个真正挂着设备的端口。

**4. 配置模型接口**

```bash
export LLM_URL="http://127.0.0.1:7863/v1/chat/completions"
export LLM_KEY="你的接口密钥"     # 接口不需要鉴权时可留空
export LLM_MODEL="cn:deepseek-v4.1-flash"
export LLM_FALLBACK="cn:glm-5.3-flash"
export LLM_EFFORT="low"          # 推理档位，low 可避免思维链吃光 token
```

**5. 先验证，再开跑**

```bash
python3 auto_quiz.py probe                  # 探针：确认能读到题干和选项
python3 auto_quiz.py run --dry-run --once   # 只出答案不点击，先验一题
python3 auto_quiz.py run --max 50 --delay 0.8
```

## 常用参数

| 参数 | 说明 |
|---|---|
| `--dry-run` | 只识别并给出答案，不点击（强烈建议先用） |
| `--max N` | 最多处理 N 题，默认 50 |
| `--delay S` | 每题间隔秒数，默认 1.5 |
| `--multi` | 强制按多选题处理（页面有「判断题/单选题/多选题」字样时会自动识别） |
| `--once` | 只处理当前这一题 |
| `--stage auto\|ui\|ocr` | 指定读屏通道，默认 auto 自动切换 |

## 排错

- **`probe` 读到 0 个文字节点**：页面可能还没加载完，或该 App 屏蔽了无障碍接口；稍等重跑，或 `--stage ocr` 走截图识别。
- **模型返回空字符串**：使用的推理模型把 `max_tokens` 吃光了；把 `LLM_EFFORT` 设为 `low`，脚本在被截断时也会自动加大预算重试。
- **选项被识别错位 / 点错**：长题干、选项压到底部导航时脚本会主动停下；把 `probe` 输出贴到 issue 里，按实际界面调整解析规则。

## 免责声明

仅供个人练习、刷题库和 UI 自动化技术学习使用。请勿用于有监考或反作弊机制的正式考试，使用者需自行承担相应后果。
