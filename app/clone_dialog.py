"""Import, listen to, and activate a local voice reference."""

import hashlib
import logging
from time import monotonic
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QComboBox, QProgressBar, QToolButton, QWidget, QMessageBox, QVBoxLayout,
)

from clone_speech import (
    CloneSpeech, PREVIEW_TEXTS, join_preview, prepare_clone_playback, read_reference, reference_audio,
)
from live_audio import LiveAudio, recognition_lock
from voice import MODEL_DIR, SENSEVOICE_DIR, recognize_utterance


def show_clone_dialog(window):
    dialog = QDialog(window.preferences)
    dialog.setWindowTitle("人物与音色")
    dialog.setMinimumWidth(470)
    layout = QVBoxLayout(dialog)

    status = QLabel()
    status.setWordWrap(True)
    status.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(status)
    fields = QFormLayout()
    layout.addLayout(fields)
    people = QComboBox()
    people.addItem("新建人物档案", "")
    name = QLineEdit()
    name.setMaxLength(32)
    consent = QComboBox()
    consent.addItem("请选择", "")
    consent.addItem("我本人", "owner")
    consent.addItem("我已获得本人同意", "authorized")
    filename = QLabel("尚未选择")
    filename.setTextFormat(Qt.TextFormat.PlainText)
    start = QDoubleSpinBox()
    start.setRange(0, 86400)
    start.setDecimals(1)
    duration = QDoubleSpinBox()
    duration.setRange(3, 15)
    duration.setDecimals(1)
    duration.setValue(10)
    transcript = QLineEdit()
    transcript.setPlaceholderText("核对片段中实际说的话")
    transcript.setMaxLength(1000)
    for title, widget in (("档案", people), ("昵称", name), ("授权", consent), ("素材", filename), ("起点（秒）", start),
                          ("片段长度（秒）", duration), ("录音原文", transcript)):
        fields.addRow(title, widget)

    meter = QProgressBar()
    meter.setRange(0, 100)
    meter.setTextVisible(False)
    meter.setAccessibleName("录音输入电平")
    layout.addWidget(meter)
    meter.hide()
    style = {"examples": [], "traits": []}
    selection = None
    reference = None
    recording_started = None
    recorded_key = None
    candidate = None
    auditioned = False
    working = False
    cancelled = threading.Event()
    capture = None
    capture_timer = QTimer(dialog)
    capture_timer.setSingleShot(True)

    def update_buttons():
        metadata_ready = bool(name.text().strip() and consent.currentData())
        people.setEnabled(not working)
        name.setEnabled(not working)
        consent.setEnabled(not working and not people.currentData())
        pick.setEnabled(not working)
        record.setEnabled(not working)
        start.setEnabled(not working)
        duration.setEnabled(not working)
        transcript.setEnabled(not working and reference is not None)
        preview.setVisible(reference is not None)
        activate.setVisible(auditioned)
        read.setVisible(bool(selection))
        read.setEnabled(not working)
        for field in (start, duration):
            fields.setRowVisible(field, bool(selection) and more.isChecked())
        fields.setRowVisible(name, not people.currentData())
        fields.setRowVisible(consent, not people.currentData())
        fields.setRowVisible(filename, bool(selection))
        fields.setRowVisible(transcript, reference is not None)
        replay.setVisible(reference is not None)
        replay.setEnabled(not working)
        archive.setVisible(reference is not None and consent.currentData() == "owner")
        clip_ready = reference is not None and bool(transcript.text().strip())
        preview.setEnabled(not working and metadata_ready and clip_ready)
        activate.setEnabled(not working and auditioned and metadata_ready)
        use_saved.setEnabled(not working and bool(people.currentData()))
        use_v101.setEnabled(not working and window.clone_enabled)
        remove.setEnabled(not working and bool(people.currentData()))
        archive.setEnabled(not working and clip_ready and consent.currentData() == "owner")
        close_mic.setVisible(window.mic_button.isChecked())

    def invalidate_preview():
        nonlocal auditioned, candidate
        auditioned = False
        if candidate is not None:
            candidate.close()
            candidate = None
        update_buttons()

    def invalidate_clip():
        nonlocal reference, recorded_key
        recorded_key = None
        reference = None
        transcript.clear()
        invalidate_preview()

    def select_file():
        nonlocal selection
        path, _ = QFileDialog.getOpenFileName(dialog, "导入视频或录音", "",
                                              "媒体 (*.wav *.mp3 *.flac *.mp4 *.mov)")
        if path:
            selection = path
            filename.setText(Path(path).name)
            invalidate_clip()
            load_clip()

    def finish_work(error):
        nonlocal working
        countdown.stop()
        meter.hide()
        working = False
        if error:
            status.setText(error)
        update_buttons()

    def background(action, deliver):
        nonlocal working
        working = True
        update_buttons()

        def run():
            try:
                result = action()
            except (OSError, ValueError, RuntimeError) as error:
                message = str(error) if isinstance(error, (ValueError, TimeoutError)) else f"处理失败。{error}"
                window.events.clone_ui.emit(lambda message=message: finish_work(message)
                                             if not cancelled.is_set() else None)
            except Exception as error:
                message = f"处理失败（{type(error).__name__}）"
                window.events.clone_ui.emit(lambda message=message: finish_work(message)
                                             if not cancelled.is_set() else None)
            else:
                window.events.clone_ui.emit(lambda: deliver(result) if not cancelled.is_set() else None)

        threading.Thread(target=run, daemon=True).start()

    def load_clip():
        invalidate_clip()
        path, offset, length = selection, start.value(), duration.value()
        status.setText("正在本机读取和转写片段…")

        background(lambda: transcribe(read_reference(path, offset, length, cancelled.is_set)), clip_ready)

    def transcribe(clip):
        audio, samples = clip
        with recognition_lock:
            if cancelled.is_set() or not any((directory / "tokens.txt").is_file()
                                              for directory in (MODEL_DIR, SENSEVOICE_DIR)):
                return audio, ""
            return audio, recognize_utterance(samples, 16000)

    def clip_ready(result):
        nonlocal reference
        reference, text = result
        transcript.setText(text)
        status.setText("转写完成，可以回听原声或试听克隆音色。" if text else "已录到片段，请回听后补写原文。")
        finish_work(None)

    def record_self():
        nonlocal selection, capture, working, recording_started
        if window.mic_button.isChecked() or window.playing:
            status.setText("请先挂断电话，并等播报结束。")
            return
        owner_index = people.findData("owner")
        if people.currentIndex() == 0:
            read_person()
        people.setCurrentIndex(max(0, owner_index))
        recording_started = None
        consent.setCurrentIndex(consent.findData("owner"))
        if not name.text().strip():
            name.setText("我本人")
        selection = None
        invalidate_clip()
        filename.setText("本人录音")
        length = 10
        status.setText("正在打开麦克风…")
        if capture is None:
            capture = LiveAudio(dialog)
            capture.configure_speaker(None, enrolling=True)
            capture.calibration_sample.connect(recorded_clip)
            capture.state.connect(capture_state)
            capture.input_level.connect(meter.setValue)
            capture.recognition_ready = True
        capture.device_id = window.mic_device_preference
        capture.calibration_ms = round(length * 1000)
        working = True
        update_buttons()
        meter.setValue(0)
        meter.show()
        capture_timer.start(capture.calibration_ms + 8000)
        capture.toggle(True)

    def capture_state(state):
        nonlocal recording_started
        if not capture_timer.isActive():
            return
        if state == "在听" and recording_started is None:
            recording_started = monotonic()
            countdown.start()
            tick()
        elif state.startswith("所选麦克风已断开"):
            recording_started = None
            countdown.stop()
            meter.setValue(0)
            status.setText("正在连接系统默认麦克风，请等倒计时出现。")
            capture_timer.start(capture.calibration_ms + 8000)
        elif state.startswith("麦克风故障"):
            capture_timer.stop()
            capture.toggle(False)
            finish_work(f"{state}。请重试。")

    def finish_capture_timeout():
        capture.toggle(False)
        finish_work("录音超时，请重试。")

    def recorded_clip(pcm, rate):
        if not capture_timer.isActive():
            return
        capture_timer.stop()
        capture.toggle(False)
        countdown.stop()
        meter.hide()
        status.setText("正在本机转写录音…")

        def action():
            import numpy as np
            from realtime_voice import RealtimeCall

            samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
            audio, normalized = reference_audio(samples, rate)
            result = transcribe((audio, normalized))
            matched = False
            if window.speaker_template is not None and not cancelled.is_set():
                try:
                    canonical = (np.clip(normalized, -1, .99996) * 32768).astype("<i2").tobytes()
                    verdict, _ = RealtimeCall.speaker_verdict(canonical, window.speaker_template)
                    matched = verdict == "matched"
                except (OSError, RuntimeError, ValueError):
                    pass  # 声纹组件不可用时，仍可转写和回听。
            return result, matched

        def deliver(value):
            nonlocal recorded_key
            result, matched = value
            clip_ready(result)
            if matched:
                recorded_key = "import:" + hashlib.sha256(result[0]).hexdigest()
                save_recorded_expression()
        background(action, deliver)

    def save_recorded_expression():
        if recorded_key:
            from core import observe_expression
            with window.store.db() as db:
                db.execute("DELETE FROM expression_evidence WHERE capture_key=?", (recorded_key,))
                observe_expression(db, recorded_key, transcript.text().strip())

    def tick():
        remaining = max(0, capture.calibration_ms / 1000 - (monotonic() - recording_started))
        source = "所选麦克风" if capture.device_id else "系统默认麦克风"
        status.setText(f"{source} · 现在请说话 · 剩余 {remaining:.0f} 秒")

    def replay_recording():
        nonlocal working
        if window.mic_button.isChecked():
            status.setText("请先挂断电话，再回听录音。")
            return
        device = QMediaDevices.defaultAudioOutput()
        if device.isNull():
            status.setText("Windows 没有可用的播放设备，请连接耳机或扬声器。")
            return
        if window.volume_percent == 0:
            status.setText("Jarvis 音量为 0，请调高播报音量后回听。")
            return
        label = device.description()
        working = True
        update_buttons()
        status.setText(f"正在通过 {label} 回听原声…")
        def done(ok):
            if not cancelled.is_set():
                finish_work(f"回听结束 · {label}" if ok else f"回听未完成 · 请检查 {label} 后重试。")
        logging.info("原声回听使用系统默认输出：%s，Jarvis 音量 %d%%", label, window.volume_percent)
        window.play_clone_preview(reference, done, device=device)

    def read_person():
        nonlocal selection, reference, style, recorded_key
        recorded_key = None
        person_id = people.currentData()
        selection, reference = None, None
        transcript.clear()
        style = {"examples": [], "traits": []}
        row = next((row for row in window.store.voice_people() if row[0] == person_id), None)
        name.setText(row[1] if row else "")
        consent.setCurrentIndex(consent.findData(row[2]) if row else 0)
        filename.setText("尚未选择")
        try:
            if row:
                profile, _ = window.store.clone_profile(person_id)
                if profile:
                    reference, original = profile
                    transcript.setText(original)
                    filename.setText("已保存的参考片段")
                style = window.store.voice_person_style(person_id)
        except (OSError, ValueError, RuntimeError) as error:
            status.setText(f"档案读取失败。{error}")
        invalidate_preview()

    def play_sample():
        nonlocal candidate
        if window.mic_button.isChecked():
            status.setText("请先挂断电话，再试听克隆音色。")
            return
        invalidate_preview()
        window.interrupt_live_voice()
        window.pause_clone_engine()
        candidate = engine = CloneSpeech(reference, transcript.text().strip())
        noise = window.noise_reduction_enabled
        status.setText("正在加载本机模型并生成两句试听…")

        def action():
            if not engine.prepare(cancelled.is_set):
                return b""
            clips = []
            for sentence in PREVIEW_TEXTS:
                audio = engine.wav(sentence, "自然", cancelled.is_set, timeout=60)
                if not audio:
                    return b""
                clips.append(prepare_clone_playback(audio, sentence, noise_reduction=noise))
            return join_preview(clips)

        def played(success):
            nonlocal auditioned
            if cancelled.is_set():
                return
            auditioned = success
            finish_work(None if success else "试听未播完，可以重新试听。")
            if success:
                status.setText("试听已播完。满意后点「保存并启用」。")

        def deliver(content):
            if not content:
                finish_work("未生成试听音频，可以重新试听。")
                return
            status.setText("正在试听…")
            window.play_clone_preview(content, played)

        background(action, deliver)

    def turn_off_mic():
        if window.mic_button.isChecked():
            window.mic_button.click()
        update_buttons()

    def save():
        nonlocal candidate
        if not auditioned:
            return
        profile = (candidate.reference, candidate.transcript)
        try:
            person_id = window.store.save_voice_person(people.currentData(), name.text(), consent.currentData(), profile, style)
        except (OSError, ValueError, RuntimeError) as error:
            status.setText(f"档案保存失败。{error}")
            return
        window.apply_voice_person(person_id, profile, style, candidate)
        candidate = None
        dialog.accept()

    def use_profile(enabled):
        person_id = people.currentData() if enabled else ""
        try:
            profile, _ = window.store.clone_profile(person_id)
            style = window.store.voice_person_style(person_id)
            window.store.activate_voice_person(person_id)
        except (OSError, ValueError, RuntimeError) as error:
            status.setText(f"音色切换失败。{error}")
            return
        window.apply_voice_person(person_id, profile, style)
        dialog.accept()

    def delete():
        person_id = people.currentData()
        answer = QMessageBox.question(dialog, "删除人物档案", f"删除 Jarvis 保存的「{name.text()}」音色和表达风格？",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            window.store.delete_voice_person(person_id)
        except (OSError, ValueError, RuntimeError) as error:
            status.setText(f"档案删除失败。{error}")
            return
        if window.voice_person == person_id:
            window.apply_voice_person("")
        people.removeItem(people.findData(person_id))

    import_buttons = QHBoxLayout()
    pick = window.button(import_buttons, "导入视频或录音", select_file)
    record = window.button(import_buttons, "录我的声音", record_self)
    replay = window.button(import_buttons, "回听原声", replay_recording)
    preview = window.button(import_buttons, "试听克隆音色", play_sample)
    activate = window.button(import_buttons, "保存并启用", save)
    layout.addLayout(import_buttons)
    more = QToolButton()
    more.setText("更多")
    more.setCheckable(True)
    layout.addWidget(more)
    options = QWidget()
    options_layout = QVBoxLayout(options)
    layout.addWidget(options)
    options.hide()
    more.toggled.connect(options.setVisible)
    more.toggled.connect(update_buttons)
    mic_actions = QHBoxLayout()
    read = window.button(mic_actions, "重新读取片段", load_clip)
    def save_material():
        try:
            window.store.import_owner_clip(reference, transcript.text())
        except Exception as error:
            status.setText(f"素材保存失败（{type(error).__name__}）")
            return
        status.setText("本人片段已加密保存。表达习惯会自动归纳。")

    archive = window.button(mic_actions, "存入我的数字生命", save_material)
    close_mic = window.button(import_buttons, "挂断电话", turn_off_mic)
    mic_actions.addStretch()
    options_layout.addLayout(mic_actions)
    mode_buttons = QHBoxLayout()
    use_saved = window.button(mode_buttons, "启用所选人物", lambda: use_profile(True))
    use_v101 = window.button(mode_buttons, "切回 v101", lambda: use_profile(False))
    remove = window.button(mode_buttons, "删除人物", delete)
    countdown = QTimer(dialog)
    countdown.setInterval(250)
    countdown.timeout.connect(tick)
    options_layout.addLayout(mode_buttons)
    start.valueChanged.connect(invalidate_clip)
    duration.valueChanged.connect(invalidate_clip)
    transcript.textChanged.connect(invalidate_preview)
    transcript.editingFinished.connect(save_recorded_expression)
    capture_timer.timeout.connect(finish_capture_timeout)
    status.setText("当前使用克隆音色。" if window.clone_enabled else "当前使用 v101。")
    for person_id, label, _ in window.store.voice_people():
        people.addItem(label, person_id)
    people.setCurrentIndex(max(0, people.findData(window.voice_person)))
    people.currentIndexChanged.connect(read_person)
    name.textChanged.connect(update_buttons)
    consent.currentIndexChanged.connect(update_buttons)
    read_person()
    try:
        dialog.exec()
    finally:
        cancelled.set()
        capture_timer.stop()
        if capture is not None:
            capture.toggle(False)
            capture.view.deleteLater()
        if candidate is not None:
            candidate.close()
        if window.clone_preview_callback is not None:
            window.clear_voice_playback()
        if window.clone_engine is None and window.clone_enabled:
            window.restore_clone_engine()
        dialog.deleteLater()
