#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_quiz.py — 安卓刷题机（adb 直控，不依赖投屏画面）

读屏双通道：
    ① uiautomator dump —— 能拿到文字就用它，快且准（原生控件）
    ② macOS Vision OCR —— 读不到文字时（企业微信/WebView/Flutter 常见）自动截图识别

点击：adb shell input tap（截图坐标和屏幕物理像素 1:1，无需换算）

用法：
    python3 auto_quiz.py probe                  # 探针：看当前页读到了什么
    python3 auto_quiz.py run --dry-run --once   # 只出答案不点，先验准确率
    python3 auto_quiz.py run --max 50           # 真跑
    python3 auto_quiz.py run --stage ocr        # 强制走 OCR
    python3 auto_quiz.py run --stage ui         # 强制走 uiautomator

安全约定：绝不自动点「交卷 / 提交试卷 / 退出 / 上一题」。
"""

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
ADB = os.path.join(HERE, "bin", "platform-tools", "adb")
OCR_BIN = os.path.join(HERE, "ocr")
SHOT = "/tmp/_quiz_shot.png"

LLM_URL = os.environ.get("LLM_URL", "http://127.0.0.1:7863/v1/chat/completions")
LLM_KEY = os.environ.get("LLM_KEY", "")   # 如接口需要鉴权，运行时用环境变量传入，切勿硬编码
# 推理档位 low：1~2s 出答案，避免思维链吃光 max_tokens 导致空返回
LLM_MODEL = os.environ.get("LLM_MODEL", "cn:deepseek-v4.1-flash")
LLM_FALLBACK = os.environ.get("LLM_FALLBACK", "cn:glm-5.3-flash")
LLM_EFFORT = os.environ.get("LLM_EFFORT", "low")

BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# 选项标记。分级匹配，避免把 AES / DES 这类英文词当成选项。
# 一级：A. / A、/ A) / (A) / Ａ．  —— 必须有分隔符
OPT_SEP_RE = re.compile(r"^\s*[\(（]?\s*([A-Ha-hＡ-Ｈａ-ｈ])\s*[\.、．。:：\)）]\s*(.*)$")
# 二级：A正确 —— 字母紧贴中日韩文字（OCR 常把圆形字母和正文并成一行）
OPT_CJK_RE = re.compile(r"^\s*[\(（]?\s*([A-Ha-hＡ-Ｈａ-ｈ])\s*([\u4e00-\u9fff\u3040-\u30ff].*)$")
# 三级：A 星型 —— 字母 + 空格
OPT_SPACE_RE = re.compile(r"^\s*([A-Ha-hＡ-Ｈａ-ｈ])\s+(\S.*)$")
# 只有字母的圆标节点，正文在旁边的兄弟节点里
LETTER_ONLY_RE = re.compile(r"^[\(（]?\s*([A-Ha-hＡ-Ｈａ-ｈ])\s*[\)）\.、]?$")

TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")
TYPE_RE = re.compile(r"(判断|单选|多选)题")

CHROME_WORDS = {
    "返回", "答题卡", "收藏", "错题本", "解析", "退出", "设置", "分享", "跳过",
    "上一题", "下一题", "交卷", "提交试卷", "已完成", "剩余时间", "用时", "我的",
    "首页", "目录", "笔记", "纠错", "举报", "查看解析", "继续练习", "模拟考试",
}

# 可以自动点的「前进」类按钮。
# 故意不含「确定/确认」——那正是交卷确认框上的按钮，宁可停下也不猜。
SUBMIT_WORDS = ["下一题", "下一頁", "下一页", "下一步", "提交答案", "继续"]
# 绝对不许自动点的
FORBID_WORDS = ["交卷", "提交试卷", "退出", "上一题", "上一頁", "返回", "结束考试"]
# 出现这些字样说明弹了交卷/结束确认框
DIALOG_HINTS = ("确认交卷", "是否交卷", "确定交卷", "结束考试", "未作答", "无法修改", "确认提交")


def _adb_devices_on(port):
    env = {**os.environ, "ANDROID_ADB_SERVER_PORT": str(port)}
    try:
        p = subprocess.run([ADB, "devices"], capture_output=True, text=True,
                           timeout=12, env=env)
    except Exception:
        return None
    blob = (p.stdout or "") + (p.stderr or "")
    if "cannot connect to daemon" in blob or p.returncode != 0:
        return None
    return [l for l in (p.stdout or "").splitlines()[1:] if l.strip()]


def _pick_adb_port():
    """优先选「已经挂着设备」的端口，其次能连上的，最后能绑定的。"""
    env = os.environ.get("ANDROID_ADB_SERVER_PORT")
    if env:
        return env
    ports = (5037, 15037, 25037)
    empty_ok = None
    for port in ports:
        lines = _adb_devices_on(port)
        if lines:
            return str(port)
        if lines is not None and empty_ok is None:
            empty_ok = str(port)
    if empty_ok:
        return empty_ok
    import socket
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return str(port)
        except OSError:
            continue
        finally:
            s.close()
    return "5037"


ADB_PORT = _pick_adb_port()
ADB_ENV = {**os.environ, "ANDROID_ADB_SERVER_PORT": ADB_PORT}


# ---------------------------------------------------------------- 基础：adb

def adb(*args, timeout=25, binary=False):
    p = subprocess.run([ADB, *args], capture_output=True, text=not binary,
                       timeout=timeout, env=ADB_ENV)
    return p.stdout, p.stderr, p.returncode


def require_device():
    out, _, _ = adb("devices")
    lines = [l for l in out.splitlines()[1:] if l.strip()]
    if not lines:
        sys.exit(f"端口 {ADB_PORT} 上没有检测到设备。检查：USB 调试已开 / 手机上点了允许 / 线插好。")
    if any("unauthorized" in l for l in lines):
        sys.exit("设备未授权：看手机屏幕点「允许 USB 调试」并勾「一律允许」。")
    if any("offline" in l for l in lines):
        sys.exit("设备 offline：拔插数据线，或 adb kill-server 后重试。")


def screen_size():
    out, _, _ = adb("shell", "wm", "size")
    m = re.search(r"(\d+)x(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)


# ---------------------------------------------------------------- 通道①：uiautomator

@dataclass
class Node:
    text: str
    desc: str
    cls: str
    rid: str
    clickable: bool
    bounds: tuple  # x1, y1, x2, y2（屏幕物理像素）

    @property
    def label(self):
        return self.text or self.desc

    @property
    def center(self):
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def height(self):
        return self.bounds[3] - self.bounds[1]

    @property
    def width(self):
        return self.bounds[2] - self.bounds[0]


def parse_nodes(xml_text):
    start = xml_text.find("<?xml")
    if start > 0:
        xml_text = xml_text[start:]
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise RuntimeError(f"UI XML 解析失败：{e}") from e

    nodes, seen = [], set()
    for el in root.iter("node"):
        a = el.attrib
        m = BOUNDS_RE.match(a.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        if x2 - x1 <= 0 or y2 - y1 <= 0:
            continue
        text = (a.get("text") or "").strip()
        desc = (a.get("content-desc") or "").strip()
        if not text and not desc:
            continue
        key = (text, desc, x1, y1, x2, y2)
        if key in seen:
            continue
        seen.add(key)
        nodes.append(Node(text, desc, a.get("class", ""), a.get("resource-id", ""),
                          a.get("clickable") == "true", (x1, y1, x2, y2)))
    return nodes


def dump_nodes(retries=2):
    last = ""
    for _ in range(retries):
        adb("shell", "uiautomator", "dump", "/sdcard/_ui.xml")
        out, err, _ = adb("exec-out", "cat", "/sdcard/_ui.xml")
        if "<hierarchy" in out:
            return parse_nodes(out)
        last = (out or "") + (err or "")
        time.sleep(0.6)
    raise RuntimeError(f"uiautomator dump 没拿到内容：{last[:200]!r}")


# ---------------------------------------------------------------- 通道②：Vision OCR

def screenshot():
    out, err, rc = adb("exec-out", "screencap", "-p", binary=True, timeout=30)
    if rc != 0 or not out or len(out) < 5000:
        raise RuntimeError(f"截图失败：{err[:200]!r}")
    with open(SHOT, "wb") as f:
        f.write(out)
    return SHOT


def ocr_nodes(path=None):
    if not os.path.exists(OCR_BIN):
        raise RuntimeError("OCR 工具没编译：先执行 swiftc -O ocr.swift -o ocr")
    path = path or screenshot()
    p = subprocess.run([OCR_BIN, path], capture_output=True, text=True, timeout=90)
    try:
        items = json.loads(p.stdout or "[]")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"OCR 输出异常：{e}；{p.stderr[:200]!r}") from e
    nodes = []
    for it in items:
        t = (it.get("text") or "").strip()
        if not t:
            continue
        nodes.append(Node(t, "", "ocr", "", False,
                          (int(it["x1"]), int(it["y1"]), int(it["x2"]), int(it["y2"]))))
    return nodes


def read_screen(stage="auto"):
    """返回 (nodes, 通道名)。stage: auto | ui | ocr —— auto 会先试控件、再退 OCR"""
    if stage in ("auto", "ui"):
        try:
            nodes = dump_nodes()
            if len(nodes) >= 6:
                return nodes, "ui"
        except RuntimeError:
            if stage == "ui":
                raise
    if stage in ("auto", "ocr"):
        return ocr_nodes(), "ocr"
    raise RuntimeError("这页既读不到控件文字，OCR 也没出结果")


# ---------------------------------------------------------------- 结构化

def norm_letter(ch):
    o = ord(ch)
    if 0xFF21 <= o <= 0xFF3A:
        return chr(o - 0xFF21 + ord("A"))
    if 0xFF41 <= o <= 0xFF5A:
        return chr(o - 0xFF41 + ord("a")).upper()
    return ch.upper()


def match_option(text):
    """严格匹配「选项标记 + 正文」，匹配不到返回 None。"""
    if not text or len(text) > 400:
        return None
    for rx in (OPT_SEP_RE, OPT_CJK_RE, OPT_SPACE_RE):
        m = rx.match(text)
        if m and m.group(2).strip():
            return norm_letter(m.group(1)), m.group(2).strip()
    return None


def is_option_text(text):
    return match_option(text) is not None


def find_options(nodes):
    """返回 [(letter, body, Node)]，按屏幕纵向排序。

    OCR 会把布局切得很碎：同一页里「A正确」是完整一行，而「B」「错误」是两行。
    所以两级匹配都要跑，再按字母合并去重，不能只取其中一级。
    """
    found = {}

    def add(letter, body, node):
        if letter not in found and body and body.strip():
            found[letter] = (body.strip(), node)

    # 一级：字母和正文在同一个节点里（A. 选项 / A正确）
    for n in nodes:
        got = match_option(n.text)
        if got:
            add(got[0], got[1], n)

    # 二级：字母圆标与正文是两个节点，做左右配对，补齐一级漏掉的字母
    letter_nodes = [n for n in nodes if n.text and LETTER_ONLY_RE.match(n.text)]
    if letter_nodes:
        bodies = [n for n in nodes
                  if n.text and len(n.text) > 1 and not is_option_text(n.text)]
        for ln in letter_nodes:
            letter = norm_letter(LETTER_ONLY_RE.match(ln.text).group(1))
            if letter in found:
                continue
            cy = ln.center[1]
            cands = [b for b in bodies
                     if b.bounds[0] >= ln.bounds[2] - 10
                     and b.bounds[1] - 30 <= cy <= b.bounds[3] + 30]
            if not cands:
                continue
            body = min(cands, key=lambda b: abs(b.center[1] - cy))
            add(letter, body.text, body)

    if len(found) < 2:
        return []
    rows = [(l, b, n) for l, (b, n) in found.items()]
    return sorted(rows, key=lambda x: (x[2].bounds[1], x[2].bounds[0]))


def find_options_positional(nodes):
    """兜底：选项没有字母标记时（如「正确/错误」图标按钮），按行位置编号。

    以最长的那行文字为题干，取它下方、底部导航上方的短文字，按纵向聚成行，
    从上到下依次赋 A、B、C…
    """
    # 题干定位：排除题型行，且必须在题型行下方，否则「判断题,第5题,共50题」
    # 这种短题干页面会把这行误当成题干（它比题干还长），导致选项整体错位。
    type_node = next((n for n in nodes if TYPE_RE.search(n.text or "")), None)
    floor_y = type_node.bounds[3] if type_node else 0

    cand = [n for n in nodes
            if n.text and len(n.text) >= 6
            and n.bounds[1] >= floor_y
            and not TYPE_RE.search(n.text)
            and n.text not in CHROME_WORDS]
    if not cand:
        return []
    stem_node = max(cand, key=lambda n: len(n.text))
    top = stem_node.bounds[3]

    bottom = 10 ** 9
    for n in nodes:
        if (n.text or "").strip() in ("上一题", "下一题", "返回"):
            bottom = min(bottom, n.bounds[1])
    if bottom == 10 ** 9:
        bottom = max(n.bounds[3] for n in nodes)

    picked = []
    for n in nodes:
        t = (n.text or "").strip()
        if not t:
            continue
        if n.bounds[1] < top - 5 or n.bounds[1] > bottom - 40:
            continue
        if t in CHROME_WORDS or TIME_RE.match(t):
            continue
        if TYPE_RE.search(t) or "提交试卷" in t or "时间" in t:
            continue
        if re.fullmatch(r"[a-zA-Z_]+\d*", t):          # e_dui / back2 这类图标名
            continue
        if re.fullmatch(r"[\d\s%/\-·.：:，,]+", t):
            continue
        picked.append(n)

    if len(picked) < 2:
        return []

    picked.sort(key=lambda n: n.center[1])
    rows = []
    for n in picked:
        if rows and abs(n.center[1] - rows[-1][-1].center[1]) < 60:
            rows[-1].append(n)
        else:
            rows.append([n])

    out = []
    for i, row in enumerate(rows[:8]):
        label = max(row, key=lambda n: len(n.text))
        out.append((chr(ord("A") + i), label.text, label))
    return out if len(out) >= 2 else []


def detect_type(nodes):
    """从「判断题，第1题，共50题」这类文字里读出题型。"""
    for n in nodes:
        m = TYPE_RE.search(n.text or "")
        if m:
            return m.group(1)
    return None


def find_stem(nodes, options, source="ui"):
    """题干 = 紧贴选项上方的那一段文字。

    做法：从第一个选项顶部往上走，遇到明显断层（标题栏、题号栏）就停。
    比「收集所有上方文字」稳，不会把 App 标题、「判断题,第1题」这类混进去。
    """
    top_y = min(o[2].bounds[1] for o in options) if options else 10 ** 9

    def usable(n):
        t = n.text
        if not t or len(t) < 4:
            return False
        if n.bounds[3] > top_y + 5:
            return False
        if n.bounds[1] < 450:          # 标题栏区域，别把 App 名/「正式考试」当成题干
            return False
        if is_option_text(t):
            return False
        if t in CHROME_WORDS or TIME_RE.match(t):
            return False
        if TYPE_RE.search(t):
            return False
        if re.fullmatch(r"[a-zA-Z]+\d*", t):      # back2 / abc 这类无障碍垃圾
            return False
        if re.fullmatch(r"[\d\s%/\-·.：:，,]+", t):
            return False
        if re.search(r"(剩余|倒计时|用时|进度|时间)", t):
            return False
        return True

    cands = [n for n in nodes if usable(n)]
    cands.sort(key=lambda n: -n.bounds[3])        # 由下往上

    GAP, block, cursor = 260, [], top_y
    for n in cands:
        if cursor - n.bounds[3] > GAP:
            break
        block.append(n)
        cursor = min(cursor, n.bounds[1])

    if not block:
        pool = [n for n in nodes if n.text and len(n.text) >= 8
                and not is_option_text(n.text) and n.text not in CHROME_WORDS]
        pool.sort(key=lambda n: (len(n.text), -n.bounds[1]), reverse=True)
        block = pool[:2]

    block.reverse()

    seen, parts = set(), []
    for n in block:
        if n.text in seen:
            continue
        seen.add(n.text)
        parts.append(n)

    if source == "ocr" and parts:
        # OCR 逐行返回，中文句子被硬切成多行，按行距拼回去
        merged = []
        for n in parts:
            if merged:
                pn = merged[-1]
                if n.bounds[1] - pn.bounds[3] < 45 and abs(n.bounds[0] - pn.bounds[0]) < 40:
                    merged[-1] = Node(pn.text + n.text, "", pn.cls, pn.rid, False,
                                      (pn.bounds[0], pn.bounds[1], n.bounds[2], n.bounds[3]))
                    continue
            merged.append(n)
        parts = merged

    return "\n".join(n.text for n in parts).strip()


def find_button(nodes, words, forbid=None):
    """找「前进」按钮，并硬性排除交卷/退出类。"""
    forbid = forbid or []
    best = None
    for n in nodes:
        t = (n.text or n.desc or "").strip()
        if not t or len(t) > 8:
            continue
        if any(f in t for f in forbid):
            continue
        for w in words:
            if w in t:
                score = (0 if t == w else 1, 0 if n.clickable else 1, n.bounds[1])
                if best is None or score < best[0]:
                    best = (score, n)
                break
    return best[1] if best else None


def dangerous_context(nodes):
    """页面上出现了交卷/结束考试的确认提示，返回那句提示文字。"""
    for n in nodes:
        t = n.text or n.desc or ""
        for h in DIALOG_HINTS:
            if h in t:
                return t
    return None


def question_key(stem, options):
    raw = stem + "|" + "|".join(f"{l}:{b}" for l, b, _ in options)
    return hashlib.md5(raw.encode()).hexdigest()[:10]


def analyze(nodes, source="ui"):
    options = find_options(nodes)
    if len(options) < 2:
        options = find_options_positional(nodes)   # 无字母标记时的按位置识别
    if len(options) < 2:
        return None, options
    return find_stem(nodes, options, source), options


# ---------------------------------------------------------------- 出答案

def _call_llm(model, prompt, max_tokens, effort):
    """返回 (正文, finish_reason)。effort=low 时基本不产生思考 token，出答案快。"""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "reasoning_effort": effort,
    }
    headers = {"Content-Type": "application/json"}
    if LLM_KEY:
        headers["Authorization"] = f"Bearer {LLM_KEY}"
    req = urllib.request.Request(
        LLM_URL,
        data=json.dumps(payload).encode(),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode())
    except urllib.error.URLError as e:
        raise RuntimeError(f"模型接口不通：{e}") from e
    except json.JSONDecodeError as e:
        raise RuntimeError(f"模型返回不是 JSON：{e}") from e
    try:
        ch = data["choices"][0]
        return (ch["message"].get("content") or ""), ch.get("finish_reason")
    except (KeyError, IndexError) as e:
        raise RuntimeError(f"模型返回结构异常：{e}；{str(data)[:200]}") from e


def ask_llm(stem, options, multi):
    kind = "多选题（正确答案可能不止一个）" if multi else "单选题（只有一个正确答案）"
    opt_lines = "\n".join(f"{l}. {body}" for l, body, _ in options)
    prompt = (
        f"你是一名答题助手。题型：{kind}\n\n"
        f"题目：\n{stem}\n\n"
        f"选项：\n{opt_lines}\n\n"
        f"要求：只输出一行，格式严格为「答案：X」。"
        f"若为多选则连写，例如「答案：ACD」。"
        f"不要输出推理过程、不要输出解释、不要复述题目。"
    )
    valid = {l for l, _, _ in options}
    last = ""
    attempts = [(LLM_MODEL, LLM_EFFORT, 800), (LLM_FALLBACK, LLM_EFFORT, 1200)]
    for model, effort, budget in attempts:
        content, finish = _call_llm(model, prompt, budget, effort)
        last = content
        ans = parse_answer(content, valid)
        if ans:
            return content, ans
        if finish == "length":
            # 预算被思考吃光了，放宽一次
            content, finish = _call_llm(model, prompt, 3000, effort)
            last = content
            ans = parse_answer(content, valid)
            if ans:
                return content, ans
    return last, []


def parse_answer(text, valid):
    s = (text or "").strip()
    m = re.search(r"答案\s*[:：]?\s*([^\n]{0,30})", s)
    scope = m.group(1) if m else s[-40:]
    letters = [norm_letter(c) for c in re.findall(r"[A-Ha-hＡ-Ｈａ-ｈ]", scope)]
    out = []
    for c in letters:
        if c in valid and c not in out:
            out.append(c)
    return out


# ---------------------------------------------------------------- 动作

def tap(node, jitter=True):
    x, y = node.center
    if jitter:
        w = max(1, node.width // 6)
        h = max(1, node.height // 6)
        x += random.randint(-w, w) if w > 1 else 0
        y += random.randint(-h, h) if h > 1 else 0
    adb("shell", "input", "tap", str(x), str(y))


def swipe_up():
    w, h = screen_size()
    adb("shell", "input", "swipe", str(w // 2), str(int(h * 0.65)),
        str(w // 2), str(int(h * 0.35)), "300")


# ---------------------------------------------------------------- 命令

def cmd_probe(stage):
    require_device()
    nodes, source = read_screen(stage)
    print(f"通道：{source}，读到 {len(nodes)} 个文字节点\n")
    for n in sorted(nodes, key=lambda x: (x.bounds[1], x.bounds[0])):
        tag = "项" if is_option_text(n.text) else "  "
        print(f"[{tag}] y={n.bounds[1]:>5} x={n.bounds[0]:>5} "
              f"{'可点' if n.clickable else '  '} {n.text[:60]!r}")

    stem, options = analyze(nodes, source)
    print("\n----- 识别结果 -----")
    print(f"题型：{detect_type(nodes)}")
    print(f"题干：{stem!r}")
    for l, b, n in options:
        print(f"  {l}. {b[:50]}  @ {n.center}")
    btn = find_button(nodes, SUBMIT_WORDS, FORBID_WORDS)
    print(f"会点的按钮：{btn.text if btn else '（无）'}")
    if not options:
        print("\n[警告] 没识别出选项。检查是否在答题页，或把上面输出发我调规则。")


def cmd_run(dry_run, max_n, delay, multi_flag, stage, once):
    require_device()
    print(f"读屏通道：{stage} | 模式：{'只识别不点击' if dry_run else '自动答题'} "
          f"| 上限 {max_n} 题\n")

    last_key = None
    stuck = 0
    done = 0

    while done < max_n:
        try:
            nodes, source = read_screen(stage)
        except RuntimeError as e:
            print(f"[!] {e}")
            time.sleep(2)
            continue

        stem, options = analyze(nodes, source)

        warn = dangerous_context(nodes)
        if warn:
            print(f"[安全] 检测到交卷类确认提示：{warn[:40]!r}\n       已停止，剩下请人工确认。")
            return

        if not options:
            print("[?] 这页没识别到选项，上滑一次再读…")
            swipe_up()
            time.sleep(1.2)
            nodes, source = read_screen(stage)
            stem, options = analyze(nodes, source)
            if not options:
                print("[!] 仍然没有选项，可能停在结果页/答题卡页。停止。")
                return

        qtype = detect_type(nodes)
        multi = True if qtype == "多选" else (False if qtype in ("判断", "单选") else multi_flag)

        key = question_key(stem, options)
        if key == last_key:
            stuck += 1
            if stuck >= 3:
                print("[!] 连续 3 次读到同一题。停下，你先看一眼手机。")
                return
            btn = find_button(nodes, SUBMIT_WORDS, FORBID_WORDS)
            if btn:
                print(f"[>] 同题，点「{btn.text}」推进")
                if not dry_run:
                    tap(btn)
                    time.sleep(delay)
                continue
            time.sleep(delay)
            continue

        stuck = 0
        last_key = key
        done += 1

        print(f"\n===== 第 {done} 题（{qtype or '未知题型'}／{source}）=====")
        print(f"题干：{stem[:180]}")
        for l, b, n in options:
            print(f"  {l}. {b[:60]}")

        raw, ans = ask_llm(stem, options, multi)
        print(f"模型：{raw.strip()[:100]}")

        if not ans:
            print("[!] 没解析出选项字母，跳过不点。")
            if once:
                return
            time.sleep(delay)
            continue

        print(f"→ 选择：{''.join(ans)}")
        targets = [o for o in options if o[0] in ans]

        # 保险：选项压在底部导航上时禁止点击，否则会点到「上一题/下一题」
        nav_top = min([n.bounds[1] for n in nodes
                       if (n.text or "").strip() in ("上一题", "下一题")]
                      or [10 ** 9])
        bad = [o for o in targets if o[2].bounds[3] > nav_top - 40]
        if bad:
            print(f"[安全] 选项 {''.join(o[0] for o in bad)} 与底部导航重叠，不敢点，停止。"
                  f"（选项底 {bad[0][2].bounds[3]}，导航顶 {nav_top}）")
            return

        if dry_run:
            print("  (dry-run，不点击)")
            if once:
                return
            time.sleep(delay)
            continue

        for l, body, node in targets:
            tap(node)
            print(f"  已点 {l} @ {node.center}")
            time.sleep(0.45 + random.random() * 0.4)

        time.sleep(max(0.6, delay - 0.8))

        # 有的 App 选中就自动翻页，有的要按「下一题」
        try:
            nodes2, source2 = read_screen(stage)
        except RuntimeError:
            continue
        warn2 = dangerous_context(nodes2)
        if warn2:
            print(f"  [安全] {warn2[:30]!r}，停止点击。")
            return
        stem2, opt2 = analyze(nodes2, source2)
        if opt2 and question_key(stem2, opt2) == key:
            btn = find_button(nodes2, SUBMIT_WORDS, FORBID_WORDS)
            if btn:
                print(f"  点「{btn.text}」")
                tap(btn)
                time.sleep(delay)
            else:
                print("  [!] 找不到安全的翻页按钮，请手动看一眼")

        if once:
            return


def main():
    ap = argparse.ArgumentParser(description="安卓刷题机")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("probe", help="探针：看当前页读到了什么")
    p1.add_argument("--stage", default="auto", choices=["auto", "ui", "ocr"])

    r = sub.add_parser("run", help="自动答题")
    r.add_argument("--dry-run", action="store_true", help="只识别出答案，不点击")
    r.add_argument("--max", type=int, default=50, help="最多答几题，默认 50")
    r.add_argument("--delay", type=float, default=1.5, help="每题间隔秒数，默认 1.5")
    r.add_argument("--multi", action="store_true", help="强制按多选题处理")
    r.add_argument("--stage", default="auto", choices=["auto", "ui", "ocr"])
    r.add_argument("--once", action="store_true", help="只处理当前这一题")

    a = ap.parse_args()
    if a.cmd == "probe":
        cmd_probe(a.stage)
    else:
        cmd_run(a.dry_run, a.max, a.delay, a.multi, a.stage, a.once)


if __name__ == "__main__":
    main()
