# -*- coding: utf-8 -*-
"""续期弹窗 Turnstile 的"真人鼠标"补丁（运行期注入，不改 app.py 主逻辑）。

用法：app.py 顶部 `import patch_turnstile` 即生效。

原理
----
app.py 里点验证框的第一种方式就是 `driver.uc_gui_click_captcha()`。
本模块在 SB 实例创建后，把该 driver 类上的 `uc_gui_click_captcha` 换成自己的实现：

- 登录页（没有 dialog）→ 原样调用 SeleniumBase 的实现，保持已验证可用；
- 续期弹窗（有 dialog）→ 换成"真人鼠标"多点位点击：
  缓动移动 + 悬停 + 微抖动，按复选框附近的多个候选点位轮着点，
  每次点完立刻看 cf-turnstile-response 里有没有 token。

之所以放在主线程（而不是后台线程）：UC 模式下 chromedriver 会话不是线程安全的，
子线程调用 execute_script 会静默失败，拿不到页面状态。
"""

import sys
import time
import random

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
            print(str(msg).encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


_SB = None
_PATCHED = False
_ENTER_HOOKED = False
_CREATING = False
_NO_DRV_LOGS = 0

# 复选框在图块内的候选点位（相对 wrapRect 左上角，CSS 像素）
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

DIALOG_JS = """
return document.querySelector('div[role="dialog"]') !== null;
"""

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


def _js(drv, script, default=None, errs=None):
    try:
        r = drv.execute_script(script)
        return default if r is None else r
    except Exception as e:
        if errs is not None:
            errs.append(f"{type(e).__name__}: {e}")
        return default


def _screen_offset(drv):
    v = _js(drv, SCREEN_JS, [0, 0, 800, 768, 1])
    try:
        sx, sy, outer, inner = int(v[0]), int(v[1]), int(v[2]), int(v[3])
    except Exception:
        sx, sy, outer, inner = 0, 0, 800, 768
    bar = outer - inner
    if bar < 0 or bar > 200:
        bar = 0
    return sx, sy + bar


def _human_click(x, y):
    import pyautogui
    pyautogui.moveTo(x - random.randint(40, 90), y - random.randint(15, 40), duration=0.18)
    time.sleep(random.uniform(0.10, 0.22))
    pyautogui.moveTo(x, y, duration=random.uniform(0.35, 0.60), tween=pyautogui.easeInOutQuad)
    time.sleep(random.uniform(0.15, 0.35))
    pyautogui.moveTo(x + random.randint(-1, 1), y + random.randint(-1, 1), duration=0.08)
    time.sleep(random.uniform(0.05, 0.12))
    pyautogui.click()


def _human_click_widget(drv, rounds=3):
    """在弹窗里的 Turnstile 上做真人点击；拿到 token 即返回 True。"""
    errs = []
    rect = _js(drv, WIDGET_JS, None, errs)
    if not rect:
        _log("[patch] 未定位到弹窗内的验证框"
             + ("（err=" + "|".join(errs[:2]) + "）" if errs else ""))
        return False

    rx, ry, rw, rh = [int(v) for v in rect]
    sx, sy = _screen_offset(drv)
    tok = _js(drv, TOKEN_JS, "")

    _log("[patch] 弹窗验证框 wrap=" + str([rx, ry, rw, rh])
         + " 屏幕偏移=" + str([sx, sy]) + " token长度=" + str(len(str(tok)))
         + " iframes=" + str(_js(drv, IFRAME_COUNT_JS, -1)))

    for i in range(rounds):
        ox, oy = CANDIDATES[i % len(CANDIDATES)]
        vx, vy = rx + ox, ry + oy
        hit = _js(drv, HIT_JS % (vx, vy), None)
        _log("[patch] 诊断#" + str(i + 1) + " 点=(" + str(vx) + "," + str(vy)
             + ") 顶层元素=" + str(hit))
        try:
            _human_click(vx + sx, vy + sy)
            _log("[patch] 真人点击#" + str(i + 1) + " 屏幕("
                 + str(vx + sx) + "," + str(vy + sy) + ")")
        except Exception as e:
            _log("[patch] pyautogui 失败: " + type(e).__name__ + ": " + str(e)[:120])
            return False

        for _ in range(12):     # 最多等 6 秒看 token
            time.sleep(0.5)
            if _js(drv, TOKEN_JS, ""):
                _log("[patch] OK token 出现，验证通过")
                return True
        _log("[patch] 第 " + str(i + 1) + " 次点击后 token 仍为空")
    return False


def _install_driver_hook(drv):
    """把 driver 实例上的 uc_gui_click_captcha 换成我们的实现。

    UC 方法要等浏览器启动后才挂到 driver 上，所以这个函数会在每次 open() 之后调用。
    """
    global _PATCHED
    if drv is None or getattr(drv, "_patch_uc_ready", False):
        return
    orig = getattr(drv, "uc_gui_click_captcha", None)
    if orig is None:
        return

    def _uc_gui_click_captcha(*a, **kw):
        try:
            if _js(drv, DIALOG_JS, False):
                _log("[patch] 命中续期弹窗，改用真人鼠标点击")
                if _human_click_widget(drv):
                    return True
                _log("[patch] 真人点击未拿到 token，回落到原实现")
        except Exception as e:
            _log("[patch] 真人点击异常: " + type(e).__name__ + ": " + str(e)[:120])
        try:
            return orig(*a, **kw)
        except Exception as e:
            _log("[patch] 原实现也失败: " + type(e).__name__ + ": " + str(e)[:120])
            return None

    try:
        drv.uc_gui_click_captcha = _uc_gui_click_captcha
        drv._patch_uc_ready = True
        _PATCHED = True
        _log("[patch] 已接管 driver.uc_gui_click_captcha")
    except Exception as e:
        _log("[patch] 挂实例方法失败: " + type(e).__name__ + ": " + str(e)[:120])


def _wrap_open(r):
    """包住 sb.open：浏览器启动后 UC 方法才存在，每次 open 之后再挂一次钩子。"""
    if getattr(r, "_patch_open_wrapped", False):
        return
    orig_open = r.open

    def _open(*a, **kw):
        res = orig_open(*a, **kw)
        try:
            _install_driver_hook(getattr(r, "driver", None))
        except Exception:
            pass
        return res

    r.open = _open
    r._patch_open_wrapped = True
    _log("[patch] 已包住 sb.open")


def _hook_enter(cls):
    """SB 是工厂函数，返回的实例类上才有 __enter__；在这里补钩子。"""
    global _ENTER_HOOKED
    try:
        if _ENTER_HOOKED or getattr(cls, "_patch_enter_by_us", False):
            return
        orig_enter = cls.__enter__

        def _patched_enter(self, *a, **kw):
            r = orig_enter(self, *a, **kw)     # 真实 SB 实例是这里吐出来的
            global _SB
            try:
                _wrap_open(r)
            except Exception as e:
                _log("[patch] 包 open 失败: " + type(e).__name__ + ": " + str(e)[:120])
            try:
                _SB = r
                _install_driver_hook(getattr(r, "driver", None))
            except Exception:
                pass
            return r

        cls.__enter__ = _patched_enter
        cls._patch_enter_by_us = True
        _ENTER_HOOKED = True
        _log("[patch] 已挂 " + cls.__name__ + ".__enter__ 钩子")
    except Exception as e:
        _log("[patch] 挂 __enter__ 失败: " + type(e).__name__ + ": " + str(e)[:120])


def _install():
    try:
        import seleniumbase
        SBO = seleniumbase.SB
    except Exception as e:
        _log("[patch] 导入 seleniumbase 失败，补丁未启用: " + str(e))
        return

    def _factory(*a, **kw):
        global _SB, _CREATING
        if _CREATING:              # SeleniumBase 内部会再次调用 SB，避免递归劫持
            return SBO(*a, **kw)
        _CREATING = True
        try:
            obj = SBO(*a, **kw)
        finally:
            _CREATING = False
        _SB = obj
        _install_driver_hook(getattr(obj, "driver", None))
        _hook_enter(type(obj))
        return obj

    try:
        seleniumbase.SB = _factory
        _log("[patch] 已用工厂函数替换 seleniumbase.SB")
    except Exception as e:
        _log("[patch] 替换 seleniumbase.SB 失败: " + str(e))
        return

_install()
