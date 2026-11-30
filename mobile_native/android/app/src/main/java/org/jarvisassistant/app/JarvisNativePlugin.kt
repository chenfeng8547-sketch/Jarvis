package org.jarvisassistant.app

import android.content.Intent
import android.util.Base64
import android.util.AtomicFile
import com.getcapacitor.JSObject
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin
import com.getcapacitor.annotation.Permission
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OfflineModelConfig
import com.k2fsa.sherpa.onnx.OfflineRecognizer
import com.k2fsa.sherpa.onnx.OfflineRecognizerConfig
import com.k2fsa.sherpa.onnx.OfflineSenseVoiceModelConfig
import com.k2fsa.sherpa.onnx.OfflineTts
import com.k2fsa.sherpa.onnx.OfflineTtsConfig
import com.k2fsa.sherpa.onnx.OfflineTtsKokoroModelConfig
import com.k2fsa.sherpa.onnx.OfflineTtsModelConfig
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.StandardCharsets
import java.util.concurrent.Executors
import kotlin.math.roundToInt

@CapacitorPlugin(
    name = "JarvisNative",
    permissions = [Permission(alias = "microphone", strings = [android.Manifest.permission.RECORD_AUDIO])]
)
class JarvisNativePlugin : Plugin() {

    private var recognizer: OfflineRecognizer? = null
    private var tts: OfflineTts? = null
    private var llama: LlamaBridge? = null
    private var loadedModel = ""

    @Volatile
    private var activeRun: String? = null
    private val llmExec = Executors.newSingleThreadExecutor()
    private val asrExec = Executors.newSingleThreadExecutor()
    private val ttsExec = Executors.newSingleThreadExecutor()
    private val ioExec = Executors.newSingleThreadExecutor()

    // 模型放外部私有目录：不解包进 APK，还能用 adb push 直接投放
    private fun file(path: String) = File(context.getExternalFilesDir(null) ?: context.filesDir, path)

    private fun readyFile(path: String, minimumBytes: Long = 1L) =
        file(path).let { it.isFile && it.length() >= minimumBytes }

    private fun asrReady() = readyFile("models/sense-voice/model.int8.onnx", 1_000_000) &&
        readyFile("models/sense-voice/tokens.txt")

    private fun ttsReady() =
        readyFile("models/kokoro/model.int8.onnx", 1_000_000) &&
            readyFile("models/kokoro/tokens.txt") && readyFile("models/kokoro/voices.bin") &&
            readyFile("models/kokoro/lexicon-gb-en.txt") && readyFile("models/kokoro/lexicon-zh.txt") &&
            file("models/kokoro/dict").list()?.isNotEmpty() == true &&
            file("models/kokoro/espeak-ng-data").list()?.isNotEmpty() == true

    private fun modelPath(size: String) = "models/qwen3-${size}b-q4_k_m.gguf"

    private fun llmReady(size: String = "0.6") = readyFile(modelPath(size), if (size == "1.7") 1_280_000_000L else 300_000_000L)

    @PluginMethod
    fun status(call: PluginCall) {
        call.resolve(JSObject().apply {
            put("asr", asrReady())
            put("tts", ttsReady())
            put("llm", llmReady())
            put("llmLarge", llmReady("1.7"))
        })
    }

    @PluginMethod
    fun saveProfile(call: PluginCall) {
        val json = call.getString("json", "")
        if (json.isNullOrBlank()) {
            call.reject("缺少人设数据")
            return
        }
        try {
            require(json.length <= 65536)
            val profile = JSONObject(json)
            require(profile.opt("prompt") is String && profile.optString("prompt").isNotBlank())
            val memories = requireNotNull(profile.optJSONArray("memories"))
            require(memories.length() <= 12)
            for (index in 0 until memories.length()) {
                require(memories.getJSONObject(index).opt("note") is String)
            }
            require(profile.optJSONObject("style") != null)
            val target = AtomicFile(file("profile.json"))
            synchronized(this) {
                val output = target.startWrite()
                try {
                    output.write(json.toByteArray(StandardCharsets.UTF_8))
                    target.finishWrite(output)
                } catch (error: Exception) {
                    target.failWrite(output)
                    throw error
                }
            }
            call.resolve()
        } catch (error: Exception) {
            call.reject("保存人设失败：${error.message}")
        }
    }

    override fun handleOnNewIntent(intent: Intent) {
        super.handleOnNewIntent(intent)
        val syncId = intent.getStringExtra("jarvis_sync") ?: return
        if (syncId.matches(Regex("[a-f0-9]{32}"))) {
            notifyListeners("usbSync", JSObject().apply { put("id", syncId) }, true)
        }
    }

    // 本地音频由 WebView 的 AudioContext 播放，前端自己停；这里顺便打断正在生成的回答
    @PluginMethod
    fun stop(call: PluginCall) {
        activeRun = null
        call.resolve()
    }

    @PluginMethod
    fun prepareVoice(call: PluginCall) {
        val local = call.getBoolean("local", false) ?: false
        val size = if (call.getString("model") == "1.7") "1.7" else "0.6"
        if (local) {
            asrExec.execute {
                runCatching { if (asrReady()) createRecognizer() }
                    .onFailure { android.util.Log.w("JarvisVoice", "本地转写预热失败", it) }
            }
            llmExec.execute {
                runCatching { if (llmReady(size)) localModel(size) }
                    .onFailure { android.util.Log.w("JarvisVoice", "本地模型预热失败", it) }
            }
        }
        call.resolve()
    }

    private fun createRecognizer(): OfflineRecognizer {
        recognizer?.let { return it }
        val dir = file("models/sense-voice")
        val config = OfflineRecognizerConfig(
            featConfig = FeatureConfig(sampleRate = 16000, featureDim = 80),
            modelConfig = OfflineModelConfig(
                senseVoice = OfflineSenseVoiceModelConfig(
                    model = File(dir, "model.int8.onnx").absolutePath,
                    language = "auto",
                    useInverseTextNormalization = true
                ),
                tokens = File(dir, "tokens.txt").absolutePath,
                numThreads = 2,
                debug = false,
                provider = "cpu"
            )
        )
        return OfflineRecognizer(null, config).also { recognizer = it }
    }

    // M2：16k PCM16 → 本地方言识别（SenseVoice）
    @PluginMethod
    fun transcribe(call: PluginCall) {
        val pcm = call.getString("pcm")
        if (pcm.isNullOrEmpty()) {
            call.reject("缺少音频数据")
            return
        }
        if (!asrReady()) {
            call.reject("本地语音识别模型未下载")
            return
        }
        val rate = call.getInt("rate", 16000) ?: 16000
        asrExec.execute {
            try {
                val bytes = Base64.decode(pcm, Base64.DEFAULT)
                val shorts = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
                val samples = FloatArray(shorts.remaining())
                for (index in samples.indices) samples[index] = shorts.get() / 32768f
                val stream = createRecognizer().createStream()
                stream.use {
                    it.acceptWaveform(samples, rate)
                    recognizer!!.decode(it)
                    val text = recognizer!!.getResult(it).text.trim()
                    call.resolve(JSObject().put("text", text))
                }
            } catch (error: Exception) {
                call.reject("本地识别失败：${error.message}")
            }
        }
    }

    private fun createTts(): OfflineTts {
        tts?.let { return it }
        val dir = file("models/kokoro")
        val shared = file("models/kokoro")
        val config = OfflineTtsConfig(
            model = OfflineTtsModelConfig(
                kokoro = OfflineTtsKokoroModelConfig(
                    model = File(dir, "model.int8.onnx").absolutePath,
                    voices = File(dir, "voices.bin").absolutePath,
                    tokens = File(dir, "tokens.txt").absolutePath,
                    dataDir = File(shared, "espeak-ng-data").absolutePath,
                    lexicon = "${File(dir, "lexicon-gb-en.txt").absolutePath},${File(dir, "lexicon-zh.txt").absolutePath}",
                    dictDir = File(shared, "dict").absolutePath
                ),
                numThreads = 2,
                debug = false,
                provider = "cpu"
            ),
            maxNumSentences = 1
        )
        return OfflineTts(null, config).also { tts = it }
    }

    // M2：本地合成，直接回传 WAV 给 WebView 播放
    @PluginMethod
    fun speak(call: PluginCall) {
        val text = call.getString("text", "") ?: ""
        if (text.isBlank()) {
            call.reject("没有要朗读的文字")
            return
        }
        if (!ttsReady()) {
            call.reject("本地语音合成模型未下载")
            return
        }
        ttsExec.execute {
            try {
                val chinese = text.any { it in '\u3400'..'\u9fff' }
                val speaker = if (chinese) 50 else 26
                val audio = createTts().generate(text, sid = speaker, speed = 1.04f)
                val wav = wavBytes(audio.samples, audio.sampleRate)
                call.resolve(JSObject().put("wav", Base64.encodeToString(wav, Base64.NO_WRAP)))
            } catch (error: Exception) {
                call.reject("本地合成失败：${error.message}")
            }
        }
    }

    private fun wavBytes(samples: FloatArray, rate: Int): ByteArray {
        val pcm = ByteArrayOutputStream(samples.size * 2)
        for (sample in samples) {
            val value = (sample * 32768f).roundToInt().coerceIn(-32768, 32767)
            pcm.write(value and 0xFF)
            pcm.write((value shr 8) and 0xFF)
        }
        val data = pcm.toByteArray()
        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
        header.put("RIFF".toByteArray())
        header.putInt(36 + data.size)
        header.put("WAVEfmt ".toByteArray())
        header.putInt(16)
        header.putShort(1)
        header.putShort(1)
        header.putInt(rate)
        header.putInt(rate * 2)
        header.putShort(2)
        header.putShort(16)
        header.put("data".toByteArray())
        header.putInt(data.size)
        return header.array() + data
    }

    // M3：离线对话。人设快照 + 一句提问 → 流式生成 → 逐句合成播报
    @PluginMethod
    fun ask(call: PluginCall) {
        val question = call.getString("text", "")?.trim().orEmpty()
        if (question.isEmpty()) {
            call.reject("没有要问的内容")
            return
        }
        val size = if (call.getString("model") == "1.7") "1.7" else "0.6"
        if (!llmReady(size)) {
            call.reject("本地对话模型未下载")
            return
        }
        val speak = call.getBoolean("speak", true) ?: true
        val history = call.data.optJSONArray("history")
        val notes = call.data.optJSONArray("notes")
        val mood = when {
            "赶时间" in question -> "简洁"
            Regex("(?:有点|很|太|好|今天)累|难过|心烦|烦躁|想找人聊").containsMatchIn(question) -> "温和"
            else -> "自然"
        }
        val id = call.getString("id") ?: java.util.UUID.randomUUID().toString()
        activeRun = id
        call.resolve(JSObject().put("id", id))
        llmExec.execute {
            if (activeRun != id) return@execute
            val profile = runCatching {
                JSONObject(AtomicFile(file("profile.json")).readFully().toString(StandardCharsets.UTF_8))
            }.getOrNull()
            val pace = when {
                Regex("(?:说|语速|播报)快(?:一点|点)?").containsMatchIn(question) -> 1.08f
                Regex("(?:说|语速|播报)慢(?:一点|点)?").containsMatchIn(question) -> .92f
                else -> (profile?.optJSONObject("style")?.optDouble("pace_factor", 1.0) ?: 1.0).toFloat()
            }.let { if (it.isFinite()) it.coerceIn(.9f, 1.1f) else 1.0f }
            val started = android.os.SystemClock.elapsedRealtime()
            var firstToken = 0L
            var sequence = 0
            fun event(name: String, data: JSObject) {
                if (activeRun == id) notifyListeners(name, data.put("id", id))
            }
            fun enqueue(sentence: String) {
                if (!speak || activeRun != id) return
                val seq = ++sequence
                ttsExec.execute speech@{
                    if (activeRun != id) return@speech
                    try {
                        val wav = speakSentence(sentence, mood, pace) { activeRun == id }
                        if (wav != null) event("audio", JSObject().put("wav", wav).put("seq", seq)
                            .put("elapsedMs", android.os.SystemClock.elapsedRealtime() - started))
                    } catch (error: Exception) {
                        android.util.Log.w("JarvisVoice", "手机本地播报失败", error)
                    }
                }
            }
            try {
                val model = localModel(size)
                if (activeRun != id) return@execute
                model.reset()
                if (model.evalPrompt(buildPrompt(question, history, notes, mood, profile)) < 0) {
                    throw IllegalStateException("本地模型推理失败")
                }
                val splitter = SentenceSplitter()
                val reply = StringBuilder()
                val pending = StringBuilder()
                var inThink = false
                fun emit(text: String) {
                    if (text.isEmpty() || activeRun != id) return
                    if (reply.isEmpty()) firstToken = android.os.SystemClock.elapsedRealtime() - started
                    reply.append(text)
                    event("delta", JSObject().put("text", text).put("firstTokenMs", firstToken))
                    for (sentence in splitter.feed(text)) enqueue(sentence)
                }
                // Qwen3 偶尔仍吐 <think> 块：剥掉，既不显示也不朗读
                fun pump(finish: Boolean) {
                    while (true) {
                        if (!inThink) {
                            val start = pending.indexOf("<think>")
                            if (start >= 0) {
                                emit(pending.substring(0, start))
                                pending.delete(0, start + 7)
                                inThink = true
                                continue
                            }
                            var hold = 0
                            for (len in minOf(pending.length, 6) downTo 1) {
                                if ("<think>".startsWith(pending.substring(pending.length - len))) { hold = len; break }
                            }
                            val keep = pending.length - hold
                            if (keep > 0) { emit(pending.substring(0, keep)); pending.delete(0, keep) }
                            if (finish && pending.isNotEmpty()) { emit(pending.toString()); pending.clear() }
                            return
                        }
                        val close = pending.indexOf("</think>")
                        if (close >= 0) { pending.delete(0, close + 8); inThink = false; continue }
                        var hold = 0
                        for (len in minOf(pending.length, 7) downTo 1) {
                            if ("</think>".startsWith(pending.substring(pending.length - len))) { hold = len; break }
                        }
                        val keep = pending.length - hold
                        if (keep > 0) pending.delete(0, keep)
                        if (finish) pending.clear()
                        return
                    }
                }
                var count = 0
                while (activeRun == id && count < 512) {
                    val piece = model.nextToken()
                    if (piece.isEmpty()) break
                    count += 1
                    pending.append(piece)
                    pump(false)
                }
                if (activeRun != id) return@execute
                pump(true)
                for (sentence in splitter.flush()) enqueue(sentence)
                ttsExec.execute {
                    event("done", JSObject().put("text", reply.toString().trim()))
                }
            } catch (error: Exception) {
                event("error", JSObject().put("message", "本地对话失败：${error.message}"))
            }
        }
    }

    private fun localModel(size: String = "0.6"): LlamaBridge {
        llama?.let { if (loadedModel == size) return it else it.close() }
        llama = null
        val model = LlamaBridge(file(modelPath(size)).absolutePath, threads = 3, contextSize = 4096)
        if (!model.ready) {
            model.close()
            throw IllegalStateException("本地模型加载失败")
        }
        loadedModel = size
        llama = model
        return model
    }

    private fun buildPrompt(question: String, history: org.json.JSONArray?, localNotes: org.json.JSONArray?,
                            mood: String, profile: JSONObject?): String {
        fun part(value: String, limit: Int) = value.take(limit).replace("<|", "＜|").replace("|>", "|＞")
        val rules = StringBuilder(
            "你叫 Jarvis，是用户的随身助理。称呼他“用户”，直接说事，不客套、不复述他的话。\n" +
                "手机语音用口语短句，默认一两句；不用 Markdown、表格、编号列表，要分点就说“第一、第二”。\n" +
                "手机离线没有电脑工具。不能操作电脑，不编造回执。当前语气：$mood。"
        )
        if (profile != null) {
            profile.optString("prompt").takeIf { it.isNotBlank() }?.let { rules.append('\n').append(part(it, 750)) }
            val notes = profile.optJSONArray("memories")
            if (notes != null && notes.length() > 0) {
                val picked = (0 until notes.length())
                    .mapNotNull { notes.optJSONObject(it)?.optString("note")?.takeIf { note -> note.isNotBlank() } }
                    .take(5)
                if (picked.isNotEmpty()) {
                    rules.append("\n相关记忆（只在确实相关时带一句，不要念原文）：")
                    rules.append(picked.joinToString("；") { part(it, 85) })
                }
            }
            val patterns = profile.optJSONObject("style")?.optJSONArray("language_patterns")
            if (patterns != null) {
                val habits = (0 until minOf(3, patterns.length())).map { patterns.optString(it) }.filter { it.isNotBlank() }
                if (habits.isNotEmpty()) rules.append("\n表达习惯：").append(habits.joinToString("；") { part(it, 45) })
            }
            val approved = profile.optJSONArray("few_shot")
            if (approved != null) {
                val examples = (0 until minOf(2, approved.length())).mapNotNull { (approved.opt(it) as? String)?.let { value -> part(value, 150) } }
                if (examples.isNotEmpty()) rules.append("\n本人确认的表达示例，只参考说法：").append(examples.joinToString("；"))
            }
        }
        if (localNotes != null && localNotes.length() > 0) {
            val notes = (0 until minOf(localNotes.length(), 5)).map { part(localNotes.optString(it), 80) }
            rules.append("\n只保存在手机的记忆：").append(notes.joinToString("；"))
        }
        val chat = StringBuilder()
        chat.append("<|im_start|>system\n").append(rules).append("<|im_end|>\n")
        if (profile != null) {
            val shots = profile.optJSONArray("few_shot")
            if (shots != null) {
                for (index in 0 until minOf(shots.length(), 2)) {
                    val shot = shots.optJSONObject(index) ?: continue
                    val user = shot.optString("user")
                    val assistant = shot.optString("assistant")
                    if (user.isBlank() || assistant.isBlank()) continue
                    chat.append("<|im_start|>user\n").append(part(user, 80)).append("<|im_end|>\n")
                    chat.append("<|im_start|>assistant\n").append(part(assistant, 100)).append("<|im_end|>\n")
                }
            }
        }
        if (history != null) for (index in maxOf(0, history.length() - 6) until history.length()) {
            val item = history.optJSONObject(index) ?: continue
            val user = part(item.optString("user"), 100)
            val assistant = part(item.optString("assistant"), 140)
            if (user.isNotBlank() && assistant.isNotBlank()) {
                chat.append("<|im_start|>user\n").append(user).append("<|im_end|>\n")
                chat.append("<|im_start|>assistant\n").append(assistant).append("<|im_end|>\n")
            }
        }
        chat.append("<|im_start|>user\n").append(part(question, 500)).append(" /no_think<|im_end|>\n")
        chat.append("<|im_start|>assistant\n")
        return chat.toString()
    }

    private fun speakSentence(sentence: String, mood: String, pace: Float, active: () -> Boolean): String? {
        if (sentence.isBlank() || !ttsReady()) return null
        // 纯符号/标签碎片合成出来是空音频，WebView 会解码失败
        if (sentence.none { it.isLetterOrDigit() }) return null
        val chinese = sentence.any { it in '\u3400'..'\u9fff' }
        val speaker = if (chinese) 50 else 26
        val speed = when (mood) { "温和" -> .96f; "简洁" -> 1.10f; else -> 1.04f }
        val audio = createTts().generateWithCallback(sentence, sid = speaker, speed = speed * pace) {
            if (active()) 1 else 0
        }
        if (!active() || audio.samples.isEmpty()) return null
        val wav = wavBytes(audio.samples, audio.sampleRate)
        return Base64.encodeToString(wav, Base64.NO_WRAP)
    }

    // 与电脑端 dialogue.SentenceStream 相同的切句规则
    private class SentenceSplitter {
        private val buffer = StringBuilder()
        private var first = true

        fun feed(piece: String): List<String> {
            buffer.append(piece)
            val parts = mutableListOf<String>()
            while (true) {
                val end = findEnd()
                if (end < 0 || (end < 4 && buffer.length < 60)) break
                parts += buffer.substring(0, end).trim()
                buffer.delete(0, end)
                first = false
            }
            if (buffer.length >= 60) {
                val window = buffer.substring(0, 60)
                val cut = maxOf(window.lastIndexOf('，'), window.lastIndexOf(','), window.lastIndexOf('、'))
                if (cut >= 20) {
                    parts += buffer.substring(0, cut + 1).trim()
                    buffer.delete(0, cut + 1)
                }
            }
            return parts.filter { it.isNotEmpty() }
        }

        fun flush(): List<String> {
            val text = buffer.toString().trim()
            buffer.setLength(0)
            return if (text.isEmpty()) emptyList() else listOf(text)
        }

        private fun findEnd(): Int {
            for (index in buffer.indices) {
                if (buffer[index] in "。！？!?；;\n") return index + 1
                if (first && index >= 6 && buffer[index] in "，：,") return index + 1
            }
            return -1
        }
    }

    @Volatile
    private var downloading = false

    private val asrRepo = "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
    private val ttsRepo = "https://hf-mirror.com/csukuangfj/kokoro-int8-multi-lang-v1_0/resolve/main"
    private val ttsModel = "csukuangfj/kokoro-int8-multi-lang-v1_0"

    // M2：模型下载器（HF 镜像 + 断点续传 + 已存在跳过）
    @PluginMethod
    fun downloadModels(call: PluginCall) {
        if (downloading) {
            call.reject("正在下载中")
            return
        }
        downloading = true
        val large = call.getString("model") == "1.7"
        ioExec.execute {
            try {
                val files = mutableListOf(
                    "models/sense-voice/model.int8.onnx" to "$asrRepo/model.int8.onnx",
                    "models/sense-voice/tokens.txt" to "$asrRepo/tokens.txt",
                    "models/kokoro/model.int8.onnx" to "$ttsRepo/model.int8.onnx",
                    "models/kokoro/tokens.txt" to "$ttsRepo/tokens.txt",
                    "models/kokoro/voices.bin" to "$ttsRepo/voices.bin",
                    "models/kokoro/lexicon-gb-en.txt" to "$ttsRepo/lexicon-gb-en.txt",
                    "models/kokoro/lexicon-zh.txt" to "$ttsRepo/lexicon-zh.txt",
                    "models/qwen3-0.6b-q4_k_m.gguf" to
                        "https://hf-mirror.com/unsloth/Qwen3-0.6B-GGUF/resolve/main/Qwen3-0.6B-Q4_K_M.gguf"
                )
                for (path in repoFiles()) {
                    files += "models/kokoro/$path" to "$ttsRepo/$path"
                }
                if (large) files += modelPath("1.7") to
                    "https://huggingface.co/ggml-org/Qwen3-1.7B-GGUF/resolve/daeb8e2d528a760970442092f6bf1e55c3b659eb/Qwen3-1.7B-Q4_K_M.gguf"
                files.forEachIndexed { index, (relative, url) ->
                    download(relative, url)
                    notifyListeners("download", JSObject().apply {
                        put("file", relative)
                        put("index", index + 1)
                        put("total", files.size)
                    })
                }
                call.resolve()
            } catch (error: Exception) {
                call.reject("下载失败：${error.message}")
            } finally {
                downloading = false
            }
        }
    }

    // 从 HF API 取 espeak-ng-data 与 dict 的全部文件，逐个下载
    private fun repoFiles(): List<String> {
        val connection = URL("https://hf-mirror.com/api/models/$ttsModel").openConnection() as HttpURLConnection
        connection.connectTimeout = 20000
        connection.readTimeout = 30000
        connection.instanceFollowRedirects = true
        val body = connection.inputStream.use { it.readBytes().toString(StandardCharsets.UTF_8) }
        val siblings = JSONObject(body).getJSONArray("siblings")
        val files = mutableListOf<String>()
        for (index in 0 until siblings.length()) {
            val name = siblings.getJSONObject(index).getString("rfilename")
            if (name.startsWith("espeak-ng-data/") || name.startsWith("dict/")) files += name
        }
        return files
    }

    private fun download(relative: String, url: String) {
        val target = file(relative)
        if (target.isFile && target.length() > 0) return
        target.parentFile?.mkdirs()
        val part = File(target.parentFile, target.name + ".part")
        var start = if (part.isFile) part.length() else 0L
        val connection = URL(url).openConnection() as HttpURLConnection
        connection.connectTimeout = 20000
        connection.readTimeout = 60000
        connection.instanceFollowRedirects = true
        if (start > 0) connection.setRequestProperty("Range", "bytes=$start-")
        val code = connection.responseCode
        if (code != HttpURLConnection.HTTP_OK && code != HttpURLConnection.HTTP_PARTIAL) {
            throw IOException("HTTP $code：$relative")
        }
        if (code == HttpURLConnection.HTTP_OK) start = 0
        FileOutputStream(part, start > 0).use { output ->
            connection.inputStream.use { input -> input.copyTo(output, 128 * 1024) }
        }
        if (!part.renameTo(target)) throw IOException("重命名失败：$relative")
    }

    override fun handleOnDestroy() {
        activeRun = null
        asrExec.execute { recognizer?.release(); recognizer = null }
        ttsExec.execute { tts?.release(); tts = null }
        llmExec.execute { llama?.close(); llama = null }
        asrExec.shutdown()
        ttsExec.shutdown()
        llmExec.shutdown()
        ioExec.shutdownNow()
        super.handleOnDestroy()
    }
}
