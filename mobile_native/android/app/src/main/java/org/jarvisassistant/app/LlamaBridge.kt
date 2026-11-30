package org.jarvisassistant.app

// llama.cpp 的 JNI 封装：加载一次模型，之后 reset 复用同一个上下文
class LlamaBridge(modelPath: String, threads: Int = 3, contextSize: Int = 4096) : AutoCloseable {

    private var handle: Long = 0

    val ready: Boolean
        get() = handle != 0L

    init {
        System.loadLibrary("jarvis_llama")
        handle = nativeLoadModel(modelPath, threads, contextSize)
    }

    fun reset() {
        if (handle != 0L) nativeReset(handle)
    }

    fun evalPrompt(text: String): Int = if (handle != 0L) nativeEvalPrompt(handle, text) else -1

    fun nextToken(): String = if (handle != 0L) nativeNextToken(handle) else ""

    override fun close() {
        if (handle != 0L) {
            nativeFree(handle)
            handle = 0
        }
    }

    private external fun nativeLoadModel(path: String, threads: Int, contextSize: Int): Long
    private external fun nativeReset(handle: Long)
    private external fun nativeEvalPrompt(handle: Long, text: String): Int
    private external fun nativeNextToken(handle: Long): String
    private external fun nativeFree(handle: Long)
}
