// JNI 薄封装：把 llama.cpp 的 C API 暴露成「加载模型 / 喂 prompt / 逐 token 取样」
// Kotlin 侧循环调用 nextToken，便于流式上屏和随时取消。

#include <jni.h>
#include <android/log.h>

#include <random>
#include <string>
#include <vector>

#include "llama.h"

#define TAG "JarvisLlama"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, TAG, __VA_ARGS__)

namespace {

struct Session {
    llama_model * model = nullptr;
    const llama_vocab * vocab = nullptr;
    llama_context * ctx = nullptr;
    llama_sampler * smpl = nullptr;
};

std::string jstring_to_string(JNIEnv * env, jstring value) {
    if (value == nullptr) return {};
    const char * raw = env->GetStringUTFChars(value, nullptr);
    std::string text(raw == nullptr ? "" : raw);
    if (raw != nullptr) env->ReleaseStringUTFChars(value, raw);
    return text;
}

jstring string_to_jstring(JNIEnv * env, const std::string & value) {
    return env->NewStringUTF(value.c_str());
}

}  // namespace

extern "C" JNIEXPORT jlong JNICALL
Java_org_jarvisassistant_app_LlamaBridge_nativeLoadModel(
        JNIEnv * env, jobject /*thiz*/, jstring path, jint nThreads, jint nCtx) {
    llama_backend_init();

    llama_model_params mparams = llama_model_default_params();
    mparams.n_gpu_layers = 0;

    const std::string modelPath = jstring_to_string(env, path);
    llama_model * model = llama_model_load_from_file(modelPath.c_str(), mparams);
    if (model == nullptr) {
        LOGE("load model failed: %s", modelPath.c_str());
        return 0;
    }

    llama_context_params cparams = llama_context_default_params();
    cparams.n_ctx = static_cast<uint32_t>(nCtx > 0 ? nCtx : 4096);
    cparams.n_batch = 1024;
    cparams.n_ubatch = 512;
    cparams.n_threads = nThreads > 0 ? nThreads : 4;
    cparams.n_threads_batch = nThreads > 0 ? nThreads : 4;
    cparams.no_perf = true;

    llama_context * ctx = llama_init_from_model(model, cparams);
    if (ctx == nullptr) {
        LOGE("create context failed");
        llama_model_free(model);
        return 0;
    }

    auto * session = new Session();
    session->model = model;
    session->vocab = llama_model_get_vocab(model);
    session->ctx = ctx;

    llama_sampler_chain_params sparams = llama_sampler_chain_default_params();
    session->smpl = llama_sampler_chain_init(sparams);
    llama_sampler_chain_add(session->smpl, llama_sampler_init_temp(0.6f));
    llama_sampler_chain_add(session->smpl, llama_sampler_init_top_k(20));
    llama_sampler_chain_add(session->smpl, llama_sampler_init_top_p(0.95f, 1));
    std::random_device device;
    llama_sampler_chain_add(session->smpl, llama_sampler_init_dist(device()));

    LOGI("model loaded, ctx=%d", nCtx > 0 ? nCtx : 4096);
    return reinterpret_cast<jlong>(session);
}

extern "C" JNIEXPORT void JNICALL
Java_org_jarvisassistant_app_LlamaBridge_nativeReset(JNIEnv*, jobject, jlong handle) {
    auto * session = reinterpret_cast<Session *>(handle);
    if (session == nullptr) return;
    llama_memory_clear(llama_get_memory(session->ctx), true);
    llama_sampler_reset(session->smpl);
}

extern "C" JNIEXPORT jint JNICALL
Java_org_jarvisassistant_app_LlamaBridge_nativeEvalPrompt(
        JNIEnv * env, jobject /*thiz*/, jlong handle, jstring prompt) {
    auto * session = reinterpret_cast<Session *>(handle);
    if (session == nullptr) return -1;

    const std::string text = jstring_to_string(env, prompt);
    int32_t count = static_cast<int32_t>(text.size()) + 8;
    std::vector<llama_token> tokens(static_cast<size_t>(count));
    int32_t n = llama_tokenize(session->vocab, text.c_str(), static_cast<int32_t>(text.size()),
                               tokens.data(), count, true, true);
    if (n < 0) {
        tokens.resize(static_cast<size_t>(-n));
        n = llama_tokenize(session->vocab, text.c_str(), static_cast<int32_t>(text.size()),
                           tokens.data(), static_cast<int32_t>(tokens.size()), true, true);
    }
    if (n <= 0) {
        LOGE("tokenize failed: %d", n);
        return -1;
    }

    llama_batch batch = llama_batch_get_one(tokens.data(), n);
    const int32_t status = llama_decode(session->ctx, batch);
    if (status != 0) {
        LOGE("decode prompt failed: %d", status);
        return -1;
    }
    return n;
}

extern "C" JNIEXPORT jstring JNICALL
Java_org_jarvisassistant_app_LlamaBridge_nativeNextToken(JNIEnv * env, jobject /*thiz*/, jlong handle) {
    auto * session = reinterpret_cast<Session *>(handle);
    if (session == nullptr) return string_to_jstring(env, "");

    const llama_token token = llama_sampler_sample(session->smpl, session->ctx, -1);
    if (llama_vocab_is_eog(session->vocab, token)) {
        return string_to_jstring(env, "");
    }

    char buffer[256];
    const int32_t size = llama_token_to_piece(session->vocab, token, buffer, sizeof(buffer), 0, false);
    const std::string piece = size > 0 ? std::string(buffer, static_cast<size_t>(size)) : std::string();

    llama_token next = token;
    llama_batch batch = llama_batch_get_one(&next, 1);
    if (llama_decode(session->ctx, batch) != 0) {
        LOGE("decode token failed");
        return string_to_jstring(env, "");
    }
    return string_to_jstring(env, piece);
}

extern "C" JNIEXPORT void JNICALL
Java_org_jarvisassistant_app_LlamaBridge_nativeFree(JNIEnv*, jobject, jlong handle) {
    auto * session = reinterpret_cast<Session *>(handle);
    if (session == nullptr) return;
    llama_sampler_free(session->smpl);
    llama_free(session->ctx);
    llama_model_free(session->model);
    delete session;
}
