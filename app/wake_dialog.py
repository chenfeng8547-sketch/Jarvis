"""Enroll the user's own pronunciation of Javis."""

import logging
import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout

from live_audio import LiveAudio, recognition_lock
from voice import owner_threshold, speaker_features, speaker_score, wake_distance, wake_features


VERIFY_PHRASE = "你好，我来校准贾维斯的唤醒词。"


def show_wake_dialog(window):
    dialog = QDialog(window.preferences)
    dialog.setWindowTitle("校准 Javis 唤醒词")
    dialog.setMinimumWidth(400)
    layout = QVBoxLayout(dialog)
    label = QLabel(f"先核对声纹。请读：{VERIFY_PHRASE}")
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(label)
    buttons = QHBoxLayout()
    layout.addLayout(buttons)
    clips = []
    cancelled = threading.Event()
    capture_timer = QTimer(dialog)
    capture_timer.setSingleShot(True)
    template = window.speaker_template
    verified = False
    capture = None
    recording = False

    def deliver(features, reason=""):
        if cancelled.is_set():
            return
        record.setEnabled(True)
        if features is None:
            label.setText(reason)
            return
        clips.append(features)
        if len(clips) < 3:
            label.setText(f"已录入 {len(clips)}/3。按同样的发音录下一次。")
            return
        try:
            window.store.save_personal_wake(clips)
        except (OSError, RuntimeError, ValueError):
            logging.exception("保存本人唤醒词失败")
            label.setText("保存失败，请再录一次。")
            clips.pop()
            return
        window.personal_wake = clips[:]
        if window.live:
            window.live.personal_wake = window.personal_wake
        window.append("\n本人发音已保存。打开麦克风，单说 Javis 试试。\n")
        logging.info("本人 Javis 唤醒词已校准")
        dialog.accept()

    def finish_verification(passed, reason):
        nonlocal verified
        if cancelled.is_set():
            return
        record.setEnabled(True)
        if passed:
            verified = True
            record.setText("录一次 Javis")
            label.setText("声纹已通过。用平时的发音录三次 Javis，每次只说名字。")
        else:
            label.setText(reason)

    def capture_state(state):
        nonlocal recording
        if not recording:
            return
        if state == "在听":
            label.setText(f"第 {len(clips) + 1}/3 次，现在只说一遍 Javis。" if verified
                          else f"现在请读：{VERIFY_PHRASE}")
        elif state.startswith("所选麦克风已断开"):
            label.setText("正在连接系统默认麦克风，请等朗读提示。")
            capture_timer.start(15000)
        elif state.startswith("麦克风故障"):
            recording = False
            capture_timer.stop()
            capture.toggle(False)
            record.setEnabled(True)
            label.setText(f"{state}。请重试。")

    def process_sample(pcm, rate):
        nonlocal recording
        if not recording:
            return
        recording = False
        capture_timer.stop()
        capture.toggle(False)
        label.setText("正在分析录音…")
        verifying = not verified

        def work():
            import numpy as np

            reason = "录音太短或包含多句话，请只说一次 Javis。"
            features = None
            passed = False
            try:
                samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
                if verifying:
                    with recognition_lock:
                        signature, seconds = speaker_features(samples, rate, enrollment=True)
                    if signature is None:
                        logging.info("唤醒词校准未取得声纹，有效发声 %.2f 秒", seconds)
                        reason = f"这次有效发声太短。请靠近麦克风读完：{VERIFY_PHRASE}"
                    else:
                        threshold = owner_threshold(seconds)
                        score = speaker_score(signature, template)
                        logging.info("唤醒词校准声纹评分 %.3f 阈值 %.2f 有效发声 %.2f 秒",
                                     score, threshold, seconds)
                        passed = score >= threshold
                        reason = "声纹未通过。请用录入声纹时的麦克风，再读一次完整句子。"
                else:
                    features = wake_features(samples, rate)
                    if features is not None and any(wake_distance(features, clip) > .105 for clip in clips):
                        features = None
                        reason = "这次和前面发音差别较大，请再说一次。"
            except (OSError, RuntimeError, ValueError):
                logging.exception("校准唤醒词录音失败")
                features, reason = None, "麦克风录制失败，请检查默认输入设备后重试。"
            if verifying:
                window.events.clone_ui.emit(lambda: finish_verification(passed, reason))
            else:
                window.events.clone_ui.emit(lambda: deliver(
                    features.tolist() if features is not None else None, reason))

        threading.Thread(target=work, daemon=True).start()

    def record_sample():
        nonlocal capture, recording
        if window.mic_button.isChecked() or window.playing:
            label.setText("先关麦并等播报结束，再录 Javis。")
            return
        if capture is None:
            capture = LiveAudio(dialog)
            capture.device_id = window.mic_device_preference
            capture.configure_speaker(template, enrolling=True)
            capture.calibration_sample.connect(process_sample)
            capture.state.connect(capture_state)
            capture.recognition_ready = True
        capture.calibration_ms = 2500 if verified else 5000
        record.setEnabled(False)
        label.setText("正在打开麦克风…")
        recording = True
        capture_timer.start(15000)
        capture.toggle(True)

    capture_timer.timeout.connect(lambda: capture_state("麦克风故障：录音超时"))
    record = window.button(buttons, "录一句核对声纹", record_sample)
    window.button(buttons, "关闭", dialog.reject)
    if template is None:
        label.setText("请先在语音设置里录入你自己的声纹。")
        record.setEnabled(False)
    try:
        dialog.exec()
    finally:
        cancelled.set()
        if capture is not None:
            capture.toggle(False)
            capture.view.deleteLater()
        dialog.deleteLater()
