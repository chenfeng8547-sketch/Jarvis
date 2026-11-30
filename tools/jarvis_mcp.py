"""Jarvis MCP stdio 适配器。安装 tools/requirements-mcp.txt 后运行。"""
import base64
import os
import ssl
from typing import Literal
from uuid import UUID
from urllib.parse import urlsplit

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import AudioContent

mcp = FastMCP("Jarvis")


def call(method, path, **kwargs):
    url = os.getenv("JARVIS_PLUGIN_URL", "http://127.0.0.1:18776").rstrip("/")
    dest = urlsplit(url)
    if dest.scheme != "https" and (dest.scheme != "http" or dest.hostname != "127.0.0.1"):
        raise ValueError("远程插件服务必须使用 HTTPS")
    token = os.getenv("JARVIS_PLUGIN_TOKEN")
    if not token:
        raise ValueError("请先配置插件专用令牌")
    ca = os.getenv("JARVIS_PLUGIN_CERT")
    tls = ssl.create_default_context(cafile=ca)
    try:
        with httpx.Client(base_url=url,verify=tls,trust_env=False,timeout=60,
                          headers={"Authorization":"Bearer "+token}) as client:
            response = client.request(method,"/api/v1/"+path,**kwargs)
    except httpx.ConnectError:
        raise ValueError("Jarvis 插件服务离线或证书不匹配，请核对设置中的地址和证书")
    if response.is_error:
        detail = response.json().get("detail") if response.headers.get("content-type","").startswith("application/json") else None
        raise ValueError(f"Jarvis {response.status_code}：{detail or '请核对授权或请求大小'}")
    return response


@mcp.tool()
def list_projects() -> list:
    """读取插件已获授权的项目编号与名称。"""
    return call("GET","projects").json()


@mcp.tool()
def get_project_review(project_id: str) -> dict:
    """按 list_projects 的编号读取最近评审与交接编号。"""
    if len(project_id)!=32 or any(c not in "0123456789abcdef" for c in project_id):
        raise ValueError("项目编号无效")
    return call("GET",f"projects/{project_id}/review").json()


@mcp.tool()
def request_desktop_action(id: UUID, action: Literal["open_app","open_file","locate_file"], app: str, target: str="") -> dict:
    """申请一次桌面操作。生成 UUID，重试时复用；在 Jarvis 界面审批。"""
    return call("POST","desktop/requests",json={"id":str(id),"action":action,"app":app,"target":target}).json()


@mcp.tool()
def get_desktop_result(id: UUID) -> dict:
    """获取同一插件请求的审批状态和实际结果。"""
    return call("GET",f"desktop/requests/{id}").json()


@mcp.tool()
def transcribe_audio(audio: AudioContent) -> dict:
    """提交单声道 16 kHz PCM WAV 音频内容，不超过 30 秒。"""
    if audio.mimeType not in ("audio/wav","audio/x-wav") or len(audio.data)>1285500:
        raise ValueError("需要 30 秒以内的 WAV 内容块")
    return call("POST","speech/transcriptions",content=base64.b64decode(audio.data,validate=True),
                headers={"Content-Type":"audio/wav"}).json()


@mcp.tool()
def synthesize_speech(text: str, voice: Literal["default","owner"]="default") -> AudioContent:
    """生成 WAV。owner 需在桌面单独授权。"""
    response=call("POST","speech/synthesis",json={"text":text,"voice":voice})
    return AudioContent(type="audio",data=base64.b64encode(response.content).decode("ascii"),mimeType="audio/wav")


if __name__=="__main__":
    mcp.run(transport="stdio")

