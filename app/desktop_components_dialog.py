"""Show local component locations and install models from the pinned manifest."""

import threading
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QFormLayout, QLabel, QHBoxLayout, QVBoxLayout

from desktop_runtime import clone_runtime, components, data_directory, offline_runtime, save_components, speech_models
from model_packages import install_clone_runtime, install_models, model_packages


def show_components(window):
    dialog = QDialog(window.preferences)
    dialog.setWindowTitle("本机组件")
    dialog.setMinimumWidth(540)
    layout = QVBoxLayout(dialog)
    form = QFormLayout()
    layout.addLayout(form)
    rows = {}
    buttons = []
    status = QLabel()
    status.setTextFormat(Qt.TextFormat.PlainText)
    status.setWordWrap(True)
    cancelled = threading.Event()
    working = False

    def refresh():
        data = data_directory()
        speech = speech_models()
        decoder = speech / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17" / "model.int8.onnx"
        runner, gguf = offline_runtime()
        runtime, python, model = clone_runtime()
        rows["data"].setText(str(data))
        rows["speech"].setText(f"{'文件已找到' if decoder.is_file() else '待安装'}\n{speech}")
        rows["offline"].setText(f"{'文件已找到' if gguf.is_file() and runner else '待安装'}\n{gguf}")
        rows["clone"].setText(f"{'文件已找到，试听后验证' if python.is_file() and (model / 'cosyvoice2.yaml').is_file() else '待安装'}\n{model}")
        rows["clone_runtime"].setText(f"{'文件已找到' if python.is_file() else '待设置'}\n{runtime}")

    def pick(key, title, select_file=False):
        old = components()
        if select_file:
            path, _ = QFileDialog.getOpenFileName(dialog, title, str(data_directory()), "模型 (*.gguf)")
            if path and key == "offline_model":
                runner, _ = QFileDialog.getOpenFileName(dialog, "选择 llama-server.exe", str(Path(path).parent), "程序 (llama-server.exe)")
                if not runner:
                    return
                old["offline_runner"] = runner
        else:
            path = QFileDialog.getExistingDirectory(dialog, title, str(data_directory()))
        if not path:
            return
        try:
            old[key] = path
            if key == "data":
                previous = components().get("data")
                if previous and previous != path:
                    old["previous_data"] = list(dict.fromkeys([*old.get("previous_data", []), previous]))
            save_components(old)
            refresh()
            status.setText("位置已保存。重启 Jarvis 后使用新配置。")
        except OSError as error:
            status.setText(f"位置保存失败。{error}")

    def update_buttons():
        for button in buttons:
            button.setEnabled(not working)
        cancel_button.setEnabled(working)

    def install(kind):
        nonlocal working
        working = True
        cancelled.clear()
        update_buttons()

        def progress(message):
            window.events.clone_ui.emit(lambda: status.setText(message) if working else None)

        def finished(message):
            nonlocal working
            working = False
            refresh()
            status.setText(message)
            update_buttons()

        def run():
            try:
                if kind == "clone_runtime":
                    install_clone_runtime(cancelled, progress)
                else:
                    install_models(kind, cancelled, progress)
            except Exception as error:
                message = str(error) if isinstance(error, (InterruptedError, OSError, ValueError)) else f"组件下载失败（{type(error).__name__}）。再次点击可继续。"
            else:
                message = "模型文件已校验并保存。重启 Jarvis 后使用新配置。"
            window.events.clone_ui.emit(lambda: finished(message))
        threading.Thread(target=run, name="本机模型下载", daemon=True).start()

    packs = model_packages()
    for title, key, setting in (("模型与新样本目录", "data", "data"), ("语音识别和 v101", "speech", "speech"),
                                ("本地离线对话", "offline", "offline_model"), ("克隆音色模型", "clone", "clone_model"),
                                ("克隆运行环境", "clone_runtime", "clone_runtime")):
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        rows[key] = label
        field = QVBoxLayout()
        field.addWidget(label)
        actions = QHBoxLayout()
        buttons.append(window.button(actions, "选择位置", lambda k=setting, t=title: pick(k, t, k == "offline_model")))
        if key in packs:
            total = sum(item["size"] for item in packs[key])
            buttons.append(window.button(actions, f"下载 {total / 1_000_000_000:.2f} GB", lambda k=key: install(k)))
        elif key == "clone_runtime":
            buttons.append(window.button(actions, "安装 CPU 环境（超过 1 GB）", lambda: install("clone_runtime")))
        field.addLayout(actions)
        form.addRow(title, field)
    layout.addWidget(status)
    actions = QHBoxLayout()
    cancel_button = window.button(actions, "暂停下载", cancelled.set)
    window.button(actions, "关闭", lambda: dialog.reject() if not working else cancelled.set())
    layout.addLayout(actions)
    dialog.closeEvent = lambda event: event.ignore() if working else event.accept()
    refresh()
    update_buttons()
    dialog.exec()
    cancelled.set()
