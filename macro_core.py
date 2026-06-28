"""宏引擎核心：执行按键/鼠标/等待序列，支持循环、暂停、热键停止、抖动。"""

import threading
import time
import json
import random
import copy


class MacroEngine:
    def __init__(self):
        self.running = False
        self.paused = False
        self.stop_event = threading.Event()
        self.current_thread = None
        # 回调钩子（由 GUI 注入）
        self.on_status_change = None
        self.on_step_change = None
        self.on_log = None

    # ---------- 回调辅助 ----------
    def _log(self, msg):
        if self.on_log:
            self.on_log(msg)

    def _status(self, status):
        if self.on_status_change:
            self.on_status_change(status)

    def _step(self, index, info):
        if self.on_step_change:
            self.on_step_change(index, info)

    # ---------- 配置读写 ----------
    @staticmethod
    def load_config(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def save_config(config, path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)

    # ---------- 延时库（按需导入，避免在非 Windows 环境出错） ----------
    _keyboard = None
    _pyautogui = None

    @classmethod
    def _kb(cls):
        if cls._keyboard is None:
            import keyboard

            cls._keyboard = keyboard
        return cls._keyboard

    @classmethod
    def _mouse(cls):
        if cls._pyautogui is None:
            import pyautogui

            pyautogui.FAILSAFE = False
            cls._pyautogui = pyautogui
        return cls._pyautogui

    # ---------- 抖动 ----------
    @staticmethod
    def _jitter_value(base, jitter_range, minimum=0):
        """在 base 上叠加 [-jitter_range, +jitter_range] 的随机扰动，不小于 minimum。"""
        if jitter_range <= 0:
            return base
        delta = random.randint(-jitter_range, jitter_range)
        return max(minimum, base + delta)

    def _apply_jitter(self, step):
        """返回应用抖动后的 step 副本（不修改原 step）。每次调用结果不同。

        抖动配置来自 step 自身的 `jitter` 字段：
            {"delay_ms": N, "coord_px": N, "duration_ms": N}
        字段存在即启用该维度的抖动；step 没有 jitter 字段则原样返回。
        """
        jit = step.get("jitter")
        if not jit:
            return step
        s = copy.deepcopy(step)

        delay_j = jit.get("delay_ms", 0)
        coord_j = jit.get("coord_px", 0)
        dur_j = jit.get("duration_ms", 0)

        # 步骤间延时抖动
        if s.get("delay", 0) > 0 and delay_j > 0:
            s["delay"] = self._jitter_value(s["delay"], delay_j, minimum=0)

        # 鼠标坐标抖动
        if s.get("type") == "mouse" and coord_j > 0:
            if s.get("x") is not None:
                s["x"] = self._jitter_value(s["x"], coord_j, minimum=0)
            if s.get("y") is not None:
                s["y"] = self._jitter_value(s["y"], coord_j, minimum=0)

        # 时长抖动（长按 / 等待）
        if dur_j > 0:
            if s.get("type") == "key" and s.get("action") == "hold":
                s["duration"] = self._jitter_value(
                    s.get("duration", 500), dur_j, minimum=10
                )
            elif s.get("type") == "wait":
                s["duration"] = self._jitter_value(
                    s.get("duration", 1000), dur_j, minimum=10
                )

        return s

    # ---------- 单步执行 ----------
    def execute_step(self, step):
        step = self._apply_jitter(step)
        step_type = step.get("type")
        delay = step.get("delay", 0)

        if step_type == "key":
            self._execute_key(step)
        elif step_type == "mouse":
            self._execute_mouse(step)
        elif step_type == "wait":
            duration = step.get("duration", 1000) / 1000.0
            self._log(f"等待 {duration:.2f}s")
            self._interruptible_sleep(duration)
        else:
            self._log(f"未知步骤类型: {step_type}")

        if delay > 0:
            self._interruptible_sleep(delay / 1000.0)

    def _execute_key(self, step):
        kb = self._kb()
        action = step.get("action", "press")
        if action == "press":
            key = step.get("key", "")
            self._log(f"按键: {key}")
            kb.press_and_release(key)
        elif action == "combo":
            keys = step.get("keys", [])
            self._log(f"组合键: {'+'.join(keys)}")
            kb.send("+".join(keys))
        elif action == "hold":
            key = step.get("key", "")
            duration = step.get("duration", 500) / 1000.0
            self._log(f"长按: {key} ({duration:.2f}s)")
            kb.press(key)
            self._interruptible_sleep(duration)
            kb.release(key)

    def _execute_mouse(self, step):
        mouse = self._mouse()
        action = step.get("action", "click")
        x = step.get("x")
        y = step.get("y")
        button = step.get("button", "left")

        if action == "click":
            clicks = step.get("clicks", 1)
            if x is not None and y is not None:
                self._log(f"点击: ({x}, {y}) [{button}] x{clicks}")
                mouse.click(x=x, y=y, button=button, clicks=clicks)
            else:
                self._log(f"点击: 当前位置 [{button}] x{clicks}")
                mouse.click(button=button, clicks=clicks)
        elif action == "move":
            self._log(f"移动鼠标: ({x}, {y})")
            mouse.moveTo(x=x, y=y)
        elif action == "drag":
            self._log(f"拖拽: ({x}, {y}) [{button}]")
            mouse.dragTo(x=x, y=y, button=button, duration=0.3)
        elif action == "scroll":
            amount = step.get("amount", 0)
            self._log(f"滚动: {amount}")
            mouse.scroll(amount)

    def _interruptible_sleep(self, seconds):
        """可中断的 sleep：遇 stop_event 立即返回，遇 pause 挂起。"""
        interval = 0.01
        elapsed = 0.0
        while elapsed < seconds:
            if self.stop_event.is_set():
                return
            if self.paused:
                time.sleep(0.05)
                continue
            dt = min(interval, seconds - elapsed)
            time.sleep(dt)
            elapsed += dt

    # ---------- 主运行循环 ----------
    def run(self, config):
        self.stop_event.clear()
        self.running = True
        self._status("running")
        steps = config.get("steps", [])
        loops = config.get("loops", 1)
        # 统计有多少步骤启用了抖动
        jitter_count = sum(1 for s in steps if s.get("jitter"))
        if jitter_count > 0:
            self._log(f"抖动: {jitter_count}/{len(steps)} 个步骤已启用")
        loop_count = 0

        try:
            while loops == 0 or loop_count < loops:
                if self.stop_event.is_set():
                    break
                loop_count += 1
                loop_label = "无限" if loops == 0 else f"{loop_count}/{loops}"
                self._log(f"=== 第 {loop_count} 轮 ({loop_label}) ===")
                for i, step in enumerate(steps):
                    if self.stop_event.is_set():
                        break
                    while self.paused and not self.stop_event.is_set():
                        time.sleep(0.05)
                    self._step(i, step)
                    self.execute_step(step)
            if not self.stop_event.is_set():
                self._log("宏执行完成")
        except Exception as e:
            self._log(f"错误: {e}")
        finally:
            self.running = False
            self._step(-1, None)
            self._status("stopped")

    # ---------- 控制接口 ----------
    def start(self, config):
        if self.running:
            self._log("已在运行中")
            return
        self.current_thread = threading.Thread(
            target=self.run, args=(config,), daemon=True
        )
        self.current_thread.start()

    def stop(self):
        self.stop_event.set()
        self.running = False
        self._log("已请求停止")

    def toggle_pause(self):
        self.paused = not self.paused
        self._status("paused" if self.paused else "running")
        self._log("已暂停" if self.paused else "已恢复")
        return self.paused
