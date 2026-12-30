# -*- coding: utf-8 -*-
"""续期弹窗 Turnstile 的"真人鼠标"补丁（运行期注入，不改 app.py 主逻辑）。

用法：app.py 顶部 `import patch_turnstile` 即生效。
做的事：
1) 捕获 SB 实例；
2) 起一个守护线程，按真人节奏（缓动移动 + 悬停 + 微抖动）点击续期弹窗里的
   Turnstile 复选框，多个候选点位轮着试；
3) 每次点击前打印现场诊断：控件位置、该坐标上真正的顶层元素
   （elementFromPoint）、它的 z-index / pointer-events / opacity，
   用来判断是不是有透明遮罩挡住了点击；
4) 一旦拿到 token 就停手，把控制权交回 app.py 的原有流程。

线程只在"控件已渲染且 token 为空持续 12 秒以上"时才动手，避免和 app.py
自带的 4 种点击方式抢同一时刻。
"""

import sys
import time
import random
import threading

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _log(msg):
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


_SB = None
_started = False

# 复选框在图块内的候选点位（相对 wrapRect 左上角，单位 CSS 像素）
CANDIDATES = [(26, 34), (44, 34), (62, 34), (26, 24), (26, 44), (150, 34)]

TOKEN_JS = """
try {
  if (window.turnstile && window.turnstile.getResponse) {
    var t = window.turnstile.getResponse();
    if (t) return t;
  }
} catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

WIDGET_JS = """
var inp = document.querySelector('input[name="cf-turnstile-response"]');
if (!inp) return null;
var wrap = inp.parentElement;
var r = wrap.getBoundingClientRect();
if (!r || r.width < 50) return null;
return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
"""

# 在给定视口坐标上查顶层元素（谁挡住了点击）
HIT_JS = """
var x = %d, y = %d;
var el = document.elementFromPoint(x, y);
if (!el) return 'null';
var cls = (typeof el.className === 'string') ? el.className : (el.getAttribute('class') || '');
var cs = null;
try { cs = window.getComputedStyle(el); } catch (e) {}
return el.tagName + '#' + (el.id || '') + '.' + cls.slice(0, 48)
  + ' | z=' + (cs ? cs.zIndex : '?')
  + ' pe=' + (cs ? cs.pointerEvents : '?')
  + ' op=' + (cs ? cs.opacity : '?')
  + ' pos=' + (cs ? cs.position : '?');
"""

SCREEN_JS = """
return [(window.screenX || 0), (window.screenY || 0),
        (window.outerHeight || 800), (window.innerHeight || 768),
        (window.devicePixelRatio || 1)];
"""

IFRAME_COUNT_JS = "return document.querySelectorAll('iframe').length;"


def _js(sb, script, default=None):
    try:
        r = sb.execute_script(script)
        return default if r is None else r
    except Exception:
        return default


def _screen_offset(sb):
    """视口坐标 -> 屏幕坐标的偏移量（含 Windows 标题栏/边框高度）"""
    v = _js(sb, SCREEN_JS, [0, 0, 800, 768, 1])
    try:
        sx, sy, outer, inner, dpr = (int(v[0]), int(v[1]), int(v[2]), int(v[3]), float(v[4]) or 1.0)
    except Exception:
        sx, sy, outer, inner = 0, 0, 800, 768
    bar = outer - inner
    if bar < 0 or bar > 200:
        bar = 0
    return sx, sy + bar


def _human_click(x, y):
    """缓动移动 + 悬停 + 轻微抖动后点击"""
    import pyautogui
    pyautogui.moveTo(x - random.randint(40, 90), y - random.randint(15, 40), duration=0.18)
    time.sleep(random.uniform(0.10, 0.22))
    pyautogui.moveTo(x, y, duration=random.uniform(0.35, 0.60), tween=pyautogui.easeInOutQuad)
    time.sleep(random.uniform(0.15, 0.35))
    pyautogui.moveTo(x + random.randint(-1, 1), y + random.randint(-1, 1), duration=0.08)
    time.sleep(random.uniform(0.05, 0.12))
    pyautogui.click()
    return True


def _worker():
    global _SB
    waited = 0
    while _SB is None:
        time.sleep(0.5)
        waited += 0.5
        if waited in (10.0, 30.0, 60.0, 120.0):
            _log(f"[patch] 线程存活，仍在等待 SB 实例（已等 {int(waited)}s）")
    _log("[patch] 真人点击守护已就绪（等待续期弹窗）")

    empty_since = None      # token 为空首次被看到的时刻
    clicks = 0
    last_click_ts = 0.0
    diag_printed = 0

    while True:
        time.sleep(1.5)
        sb = _SB
        if sb is None:
            continue

        tok = _js(sb, TOKEN_JS, "")
        if tok:
            if clicks:
                _log(f"[patch] ✅ 已拿到 token（长度 {len(str(tok))}），守护线程退出点击")
                clicks = 0
            empty_since = None
            continue

        if empty_since is None:
            empty_since = time.time()
        # 给 app.py 自带的方式先试，12 秒后我们才动手
        if time.time() - empty_since < 12:
            continue

        rect = _js(sb, WIDGET_JS, None)
        if not rect:
            empty_since = None
            continue

        now = time.time()
        if now - last_click_ts < random.uniform(6.5, 9.0):
            continue

        rx, ry, rw, rh = [int(v) for v in rect]
        ox, oy = CANDIDATES[clicks % len(CANDIDATES)]
        vx, vy = rx + ox, ry + oy
        sx, sy = _screen_offset(sb)

        if diag_printed < 6:
            diag_printed += 1
            hit = _js(sb, HIT_JS % (vx, vy), None)
            n_ifr = _js(sb, IFRAME_COUNT_JS, -1)
            _log(f"[patch] 诊断#{diag_printed} wrap={rx},{ry},{rw}x{rh} "
                 f"点=({vx},{vy}) 顶层元素={hit} iframes={n_ifr} "
                 f"屏幕偏移=({sx},{sy}) clicks={clicks}")

        clicks += 1
        last_click_ts = now
        ok = False
        try:
            _human_click(vx + sx, vy + sy)
            ok = True
        except Exception as e:
            _log(f"[patch] pyautogui 点击失败: {type(e).__name__}: {str(e)[:120]}")
        if ok:
            _log(f"[patch] 真人鼠标点击 #{clicks} -> 视口({vx},{vy}) 屏幕({vx + sx},{vy + sy})")
        time.sleep(2.0)
        if _js(sb, TOKEN_JS, ""):
            _log("[patch] ✅ token 出现，验证通过")
        else:
            _log("[patch] …token 仍为空")


def _spawn():
    global _started
    if _started:
        return
    _started = True
    t = threading.Thread(target=_worker, name="turnstile-human-click", daemon=True)
    t.start()


def _install():
    try:
        import seleniumbase
        SBO = seleniumbase.SB
    except Exception as e:
        _log(f"[patch] 导入 seleniumbase 失败，补丁未启用: {e}")
        return

    _log(f"[patch] SB 类型={type(SBO)}")

    # 1) 最稳的一招：把 seleniumbase.SB 换成工厂函数。
    #    app.py 的 `from seleniumbase import SB` 在本模块之后执行，
    #    拿到的是这个工厂，创建实例时必然经过这里。
    def _factory(*a, **kw):
        obj = SBO(*a, **kw)
        global _SB
        _SB = obj
        _log("[patch] 已拿到 SB 实例，启动真人点击线程")
        _spawn()
        return obj

    try:
        seleniumbase.SB = _factory
        _log("[patch] 已用工厂函数替换 seleniumbase.SB")
    except Exception as e:
        _log(f"[patch] 替换 seleniumbase.SB 失败: {e}")

    # 2) 兜底：如果 SB 是普通类，同时挂 __init__
    try:
        orig_init = SBO.__init__

        def patched_init(self, *a, **kw):
            orig_init(self, *a, **kw)
            global _SB
            if _SB is None:
                _SB = self
                _log("[patch] 已通过 __init__ 拿到 SB 实例")
                _spawn()

        SBO.__init__ = patched_init
        _log("[patch] 已挂 __init__ 兜底钩子")
    except Exception as e:
        _log(f"[patch] __init__ 钩子不可用: {e}")


_install()
