"""宏录制器：用 pynput 监听键盘/鼠标事件，转换为宏步骤。

使用方式：
    recorder = MacroRecorder()
    recorder.on_finished = lambda steps: print(steps)
    recorder.start()        # 开始录制（pynput 监听）
    # ... 用户操作 ...
    # 按 F7 停止录制，on_finished 回调被调用

事件转步骤的规则：
    - 单键按下再释放（<500ms）→ key/press
    - 单键按住（>500ms）     → key/hold
    - 多键同时按下再释放      → key/combo
    - 鼠标点击               → mouse/click
    - 鼠标滚动               → mouse/scroll
    - 相邻步骤的时间差        → delay（毫秒）
"""

import time

# pynput 延迟导入（macOS 上可能没装），用模块级缓存
_Key = None
_KeyCode = None
_KEY_MAP = None


def _ensure_imports():
    global _Key, _KeyCode, _KEY_MAP
    if _Key is not None:
        return
    from pynput.keyboard import Key, KeyCode

    _Key = Key
    _KeyCode = KeyCode
    _KEY_MAP = {
        Key.space: "space",
        Key.enter: "enter",
        Key.tab: "tab",
        Key.backspace: "backspace",
        Key.delete: "delete",
        Key.insert: "insert",
        Key.esc: "esc",
        Key.up: "up",
        Key.down: "down",
        Key.left: "left",
        Key.right: "right",
        Key.home: "home",
        Key.end: "end",
        Key.page_up: "pageup",
        Key.page_down: "pagedown",
        Key.ctrl_l: "ctrl",
        Key.ctrl_r: "ctrl",
        Key.ctrl: "ctrl",
        Key.shift_l: "shift",
        Key.shift_r: "shift",
        Key.shift: "shift",
        Key.alt_l: "alt",
        Key.alt_r: "alt",
        Key.alt: "alt",
        Key.alt_gr: "altgr",
        Key.cmd: "win",
        Key.cmd_l: "win",
        Key.cmd_r: "win",
        Key.caps_lock: "capslock",
        Key.num_lock: "numlock",
        Key.scroll_lock: "scrolllock",
        Key.print_screen: "printscreen",
        Key.menu: "menu",
    }
    for i in range(1, 21):
        fkey = getattr(Key, f"f{i}", None)
        if fkey is not None:
            _KEY_MAP[fkey] = f"f{i}"


def key_to_str(key):
    """把 pynput 的 key 对象转成 keyboard/pyautogui 能识别的字符串。"""
    _ensure_imports()
    if isinstance(key, _KeyCode):
        if key.char:
            return key.char.lower()
        return None
    return _KEY_MAP.get(key)


class MacroRecorder:
    def __init__(self):
        self.recording = False
        self.events = []
        self.start_time = 0.0
        self.kb_listener = None
        self.mouse_listener = None
        self.stop_key = "f7"
        # 回调（由 GUI 注入）
        self.on_status_change = None
        self.on_log = None
        self.on_finished = None  # 录制停止后调用，参数是 steps 列表

    def _log(self, msg):
        if self.on_log:
            self.on_log(msg)

    def _status(self, status):
        if self.on_status_change:
            self.on_status_change(status)

    # ---------- pynput 回调（在 pynput 线程中执行） ----------
    def _on_key_press(self, key):
        key_str = key_to_str(key)
        if key_str == self.stop_key:
            self.stop()
            return
        if key_str is None:
            return
        self.events.append(
            {
                "type": "key_down",
                "time": time.time() - self.start_time,
                "key": key_str,
            }
        )

    def _on_key_release(self, key):
        key_str = key_to_str(key)
        if key_str is None:
            return
        self.events.append(
            {
                "type": "key_up",
                "time": time.time() - self.start_time,
                "key": key_str,
            }
        )

    def _on_mouse_click(self, x, y, button, pressed):
        if pressed:
            self.events.append(
                {
                    "type": "mouse_down",
                    "time": time.time() - self.start_time,
                    "x": x,
                    "y": y,
                    "button": button.name,
                }
            )

    def _on_mouse_scroll(self, x, y, dx, dy):
        self.events.append(
            {
                "type": "mouse_scroll",
                "time": time.time() - self.start_time,
                "x": x,
                "y": y,
                "amount": dy,
            }
        )

    # ---------- 控制 ----------
    def start(self, stop_key="f7"):
        if self.recording:
            return
        _ensure_imports()
        from pynput import keyboard, mouse

        self.stop_key = stop_key
        self.recording = True
        self.events = []
        self.start_time = time.time()
        self._status("recording")
        self._log(f"开始录制（按 {stop_key} 停止）")

        self.kb_listener = keyboard.Listener(
            on_press=self._on_key_press, on_release=self._on_key_release
        )
        self.mouse_listener = mouse.Listener(
            on_click=self._on_mouse_click, on_scroll=self._on_mouse_scroll
        )
        self.kb_listener.start()
        self.mouse_listener.start()

    def stop(self):
        if not self.recording:
            return
        self.recording = False
        if self.kb_listener:
            self.kb_listener.stop()
            self.kb_listener = None
        if self.mouse_listener:
            self.mouse_listener.stop()
            self.mouse_listener = None
        self._status("stopped")
        steps = self.get_steps()
        self._log(f"录制结束，生成 {len(steps)} 个步骤")
        if self.on_finished:
            self.on_finished(steps)

    # ---------- 事件转步骤 ----------
    def get_steps(self):
        """把原始事件列表转换为宏步骤列表。

        组合键识别：当多个键同时处于按下状态时，视为组合键。
        长按识别：单键按下到释放超过 500ms 视为长按。
        """
        if not self.events:
            return []

        steps = []
        pressed_keys = {}  # key_str -> down_time（当前还在按着的键）
        round_keys = []  # 本轮按下过的所有键（顺序记录）
        last_step_time = 0.0

        for event in self.events:
            t = event["time"]

            if event["type"] == "key_down":
                if not pressed_keys:
                    round_keys = []
                pressed_keys[event["key"]] = t
                round_keys.append(event["key"])

            elif event["type"] == "key_up":
                key = event["key"]
                down_t = pressed_keys.pop(key, t)

                if pressed_keys:
                    # 还有其他键按着，不生成 step，等全部释放
                    continue

                # 所有键都释放了，生成本轮 step
                delay = max(0, int((t - last_step_time) * 1000))

                if len(round_keys) == 1:
                    hold_ms = int((t - down_t) * 1000)
                    if hold_ms > 500:
                        steps.append(
                            {
                                "type": "key",
                                "action": "hold",
                                "key": key,
                                "duration": hold_ms,
                                "delay": delay,
                            }
                        )
                    else:
                        steps.append(
                            {
                                "type": "key",
                                "action": "press",
                                "key": key,
                                "delay": delay,
                            }
                        )
                else:
                    steps.append(
                        {
                            "type": "key",
                            "action": "combo",
                            "keys": round_keys.copy(),
                            "delay": delay,
                        }
                    )
                round_keys = []
                last_step_time = t

            elif event["type"] == "mouse_down":
                delay = max(0, int((t - last_step_time) * 1000))
                steps.append(
                    {
                        "type": "mouse",
                        "action": "click",
                        "x": event["x"],
                        "y": event["y"],
                        "button": event["button"],
                        "clicks": 1,
                        "amount": 0,
                        "delay": delay,
                    }
                )
                last_step_time = t

            elif event["type"] == "mouse_scroll":
                delay = max(0, int((t - last_step_time) * 1000))
                steps.append(
                    {
                        "type": "mouse",
                        "action": "scroll",
                        "x": event["x"],
                        "y": event["y"],
                        "button": "left",
                        "clicks": 1,
                        "amount": int(event["amount"]),
                        "delay": delay,
                    }
                )
                last_step_time = t

        return steps
