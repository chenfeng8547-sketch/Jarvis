"""Download pinned desktop model files without blocking the UI."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

import httpx

from desktop_runtime import APP_FILES, components, data_directory, save_components


def model_packages():
    return json.loads((APP_FILES / "assets" / "desktop-components.json").read_text(encoding="utf-8"))


def matches(path, item):
    if not path.is_file() or path.stat().st_size != item["size"]:
        return False
    with path.open("rb") as source:
        expected = item["hash"]
        if len(expected) == 40:
            digest = hashlib.sha1(f"blob {item['size']}\0".encode())
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        else:
            digest = hashlib.file_digest(source, "sha256")
    return digest.hexdigest() == expected


def download(api, item, path, cancelled, progress):
    if matches(path, item):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    size = item["size"]
    offset = part.stat().st_size if part.exists() else 0
    if offset >= size:
        if matches(part, item):
            part.replace(path)
            return
        part.unlink(missing_ok=True)
        offset = 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    with api.stream("GET", item["url"], headers=headers) as response:
        response.raise_for_status()
        partial = response.status_code == 206
        if partial and not response.headers.get("content-range", "").startswith(f"bytes {offset}-"):
            raise OSError("下载服务器返回了错误的续传位置。")
        current = offset if partial else 0
        report_at = current
        with part.open("ab" if partial else "wb") as file:
            for chunk in response.iter_bytes(1024 * 256):
                if cancelled.is_set():
                    raise InterruptedError("下载暂停。再次点击可继续。")
                current += len(chunk)
                if current > size:
                    raise OSError("下载体积超出发布清单。")
                file.write(chunk)
                if current - report_at >= 4 * 1024 * 1024:
                    progress(f"正在下载 {path.name}  {current / 1048576:.0f}/{size / 1048576:.0f} MB")
                    report_at = current
    if not matches(part, item):
        if part.stat().st_size >= size:
            part.unlink()
        raise OSError("下载不完整或校验失败，可以重试。")
    part.replace(path)


def unpack(path, root, archive):
    if archive == "tar":
        with tarfile.open(path) as package:
            package.extractall(root, filter="data")
    else:
        with zipfile.ZipFile(path) as package:
            if any(not (root / entry.filename).resolve().is_relative_to(root.resolve())
                   for entry in package.infolist()):
                raise ValueError("组件包包含无效路径。")
            package.extractall(root)


def install_models(kind, cancelled, progress):
    paths = {
        "speech": ("speech", "models"),
        "offline": ("offline_model", "offline-v1"),
        "clone": ("clone_model", "CosyVoice2-0.5B"),
    }
    setting, folder = paths[kind]
    base = data_directory() / "components-v1"
    root = base / folder
    with httpx.Client(follow_redirects=True, timeout=20) as api:
        for item in model_packages()[kind]:
            if cancelled.is_set():
                raise InterruptedError("下载暂停。再次点击可继续。")
            archive = item.get("archive")
            path = (base / "downloads" if archive else root) / item["path"]
            progress(f"正在检查 {Path(item['path']).name}")
            download(api, item, path, cancelled, progress)
            if archive:
                progress(f"正在解压 {path.name}")
                with tempfile.TemporaryDirectory(dir=base) as scratch:
                    unpack(path, Path(scratch), archive)
                    shutil.copytree(scratch, root, dirs_exist_ok=True)
    config = components()
    if kind == "offline":
        runner = next(root.rglob("llama-server.exe"), None)
        if not runner:
            raise ValueError("离线运行组件里缺少 llama-server.exe。")
        config["offline_runner"] = str(runner)
        config[setting] = str(next(root.glob("*.gguf")))
    else:
        config[setting] = str(root)
    save_components(config)


def install_clone_runtime(cancelled, progress):
    runtime = data_directory() / "components-v1" / "CosyVoice-074ca6dc"
    downloads = runtime.parent / "downloads"
    archives = (
        ("CosyVoice", "QwenAudio/CosyVoice", "074ca6dc9e80a2f424f1f74b48bdd7d3fea531cc", 1633232,
         "4e7b1ce909f97abcc8afa0a890f92ccf2839ff435c698d4f04a1ba7aa71a022f", runtime),
        ("Matcha", "shivammehta25/Matcha-TTS", "dd9105b34bf2be2230f4aa1e4769fb586a3c824e", 525858,
         "75701744385a813822b2561b02562e4efe5e241d0142c21969642fcb15f61c15", runtime / "third_party" / "Matcha-TTS"),
    )
    with httpx.Client(follow_redirects=True, timeout=20) as api:
        for name, repo, version, size, digest, destination in archives:
            archive = downloads / f"{name}-{version[:8]}.zip"
            download(api, {"url": f"https://codeload.github.com/{repo}/zip/{version}", "size": size, "hash": digest},
                     archive, cancelled, progress)
            with tempfile.TemporaryDirectory(dir=downloads) as scratch:
                unpack(archive, Path(scratch), "zip")
                shutil.copytree(next(Path(scratch).iterdir()), destination, dirs_exist_ok=True)

    executable = APP_FILES / "media" / "uv.exe"
    uv = str(executable) if executable.is_file() else shutil.which("uv")
    if not uv:
        raise OSError("没找到本机克隆运行环境安装组件。")
    venv = runtime / ".venv"
    python = venv / "Scripts" / "python.exe"
    commands = []
    if not python.is_file():
        commands.append([uv, "--no-config", "venv", "--python", "3.10.19", "--managed-python", str(venv)])
    build_constraints = downloads / "clone-build-constraints.txt"
    # The pinned Whisper source distribution still imports pkg_resources during build.
    build_constraints.write_text("setuptools==80.9.0\n", encoding="utf-8")
    commands.append([uv, "--no-config", "pip", "install", "--python", str(python),
                     "--build-constraints", str(build_constraints),
                     "--torch-backend", "cpu", "torch==2.11.0", "torchaudio==2.11.0",
                     "numpy==1.26.4", "onnxruntime==1.18.0", "soundfile==0.12.1",
                     "HyperPyYAML==1.2.3", "librosa==0.10.2", "transformers==4.51.3",
                     "omegaconf==2.3.0", "inflect==7.3.1", "lightning==2.2.4",
                     "diffusers==0.29.0", "x-transformers==2.11.24", "conformer==0.3.2",
                     "hydra-core==1.3.2", "openai-whisper==20231117", "modelscope==1.20.0",
                     "wget==3.2", "onnx==1.16.0", "huggingface-hub==0.30.2",
                     "rich==13.7.1", "setuptools==80.9.0", "gdown==5.1.0",
                     "matplotlib==3.7.5", "pyarrow==18.1.0"])
    progress("正在安装 Python 和 CPU 推理组件。首次可能需要下载超过 1 GB。")
    log = downloads / "clone-runtime.log"
    with log.open("ab") as output:
        for command in commands:
            if cancelled.is_set():
                raise InterruptedError("安装已暂停。再次点击可继续。")
            with subprocess.Popen(command, cwd=runtime, stdout=output, stderr=output,
                                  creationflags=subprocess.CREATE_NO_WINDOW) as process:
                while process.poll() is None:
                    if cancelled.wait(.25):
                        process.terminate()
                        process.wait()
                        raise InterruptedError("安装已暂停。再次点击可继续。")
                if process.returncode:
                    raise OSError(f"克隆运行环境安装失败。详情见 {log}。")
    config = components()
    config["clone_runtime"] = str(runtime)
    save_components(config)
