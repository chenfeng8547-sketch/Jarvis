"""本机插件设置与逐次审批。网络端只能提出请求。"""
import hashlib
from pathlib import Path
import threading
import time

from fastapi import HTTPException
from PySide6.QtCore import Signal, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QWidget,QFormLayout,QLineEdit,QComboBox,QListWidget,QListWidgetItem,QCheckBox,QPushButton,
                               QLabel,QMessageBox,QDialog,QDialogButtonBox,QVBoxLayout)
from plugin_service import PluginService, DesktopRequest, PORT, interfaces, project_id


def cad_view(spec):
    from desktop import app_windows
    from screen_steps import owned_open_dialog, dialog_address, dialog_folder, file_dialog_rows, PROJECT_FILES, Desktop
    _,windows=app_windows(spec.app)
    if len(windows)!=1:
        raise ValueError("请先打开唯一的目标应用窗口")
    family=windows[0][0]
    handle=owned_open_dialog(family)
    if not handle:
        raise ValueError("目标应用没有唯一的打开文件窗口")
    window=Desktop(backend="uia").window(handle=handle).wrapper_object()
    address=dialog_address(window)
    folder=dialog_folder(address)
    if not folder or not folder.is_absolute() or str(folder).startswith("\\\\"):
        raise ValueError("无法核对本机目录")
    rows=file_dialog_rows(window)
    matches=[]
    for display,center,uid,control in rows:
        if Path(display).name!=display or not display:
            continue
        names=[display] if Path(display).suffix.lower() in PROJECT_FILES[spec.app] else [
            display+ext for ext in PROJECT_FILES[spec.app] if (folder/(display+ext)).is_file()]
        if len(names)!=1 or spec.target.casefold() not in names[0].casefold():
            continue
        file=folder/names[0]
        if file.is_file():
            stat=file.stat()
            matches.append(((file.name,uid,center,stat.st_size,stat.st_mtime_ns),control))
    if not matches:
        raise ValueError("当前可见列表中没有可核对的文件")
    return (family,handle,address),window,rows,matches


class PluginPanel(QWidget):
    incoming=Signal(str,str)
    cloud_status=Signal(str)

    def __init__(self,window):
        super().__init__()
        self.window=window
        self.service=PluginService(window.store,self.incoming.emit)
        self.incoming.connect(self.approve)
        from public_api import PublicAPI
        from PySide6.QtWidgets import QApplication
        self.cloud=PublicAPI(self.service,self.cloud_status.emit)
        QApplication.instance().aboutToQuit.connect(self.cloud.stop)
        layout=QVBoxLayout(self)
        portal=QPushButton("管理 API Keys ↗")
        portal.clicked.connect(self.open_portal)
        layout.addWidget(portal)
        configure = QPushButton("配置公网 API 站点")
        configure.clicked.connect(self.configure_portal)
        layout.addWidget(configure)
        self.cloud_label=QLabel("从网页创建 Key，供其他设备调用在线的 Jarvis。")
        self.cloud_status.connect(self.cloud_label.setText)
        layout.addWidget(self.cloud_label)
        self.disconnect=QPushButton("关闭公网连接")
        self.disconnect.clicked.connect(self.disconnect_public)
        self.disconnect.hide()
        layout.addWidget(self.disconnect)
        toggle=QPushButton("本机和局域网设置")
        toggle.setCheckable(True)
        layout.addWidget(toggle)
        advanced=QWidget()
        advanced.hide()
        toggle.toggled.connect(advanced.setVisible)
        layout.addWidget(advanced)
        layout.addStretch()
        form=QFormLayout(advanced)
        self.host=QComboBox()
        self.host.addItems(sorted(interfaces(),key=lambda h:h!="127.0.0.1"))
        form.addRow("监听地址",self.host)
        self.toggle=QPushButton("开启插件接入")
        self.toggle.clicked.connect(self.switch)
        form.addRow(self.toggle)
        self.status=QLabel("服务已关闭")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow(self.status)
        self.name=QLineEdit()
        self.name.setMaxLength(48)
        form.addRow("插件名称",self.name)
        self.scopes={}
        for key,title in (("review","读取勾选项目的评审"),("desktop","提出桌面操作申请"),("asr","转写录音"),
                          ("tts","合成通用语音"),("owner_voice","允许生成本人音色（已交付音频无法收回）")):
            self.scopes[key]=QCheckBox(title)
            form.addRow(self.scopes[key])
        self.projects=QListWidget()
        self.projects.setMaximumHeight(85)
        form.addRow("本次授权项目",self.projects)
        issue=QPushButton("生成专用令牌")
        issue.clicked.connect(self.issue)
        form.addRow(issue)
        self.clients=QComboBox()
        form.addRow("已有授权",self.clients)
        revoke=QPushButton("撤销所选授权")
        revoke.clicked.connect(self.revoke)
        form.addRow(revoke)
        self.refresh()

    def configure_portal(self):
        from public_api import PORTAL_SETTINGS
        origin, ok = self.window.ask("API 站点 HTTPS 地址", self.window.store.get(PORTAL_SETTINGS, ""))
        if not ok:
            return
        secret, ok = self.window.ask("站点的 BRIDGE_SECRET", secret=True)
        if not ok:
            return
        try:
            self.cloud.configure(origin, secret)
            self.cloud_label.setText("已保存站点，点击「管理 API Keys」连接。")
        except Exception as error:
            self.cloud_label.setText(str(error))

    def open_portal(self):
        try:
            if not self.service.enabled.is_set():
                self.host.setCurrentText("127.0.0.1")
                self.switch()
                if not self.service.enabled.is_set():
                    raise ValueError(self.status.text())
            self.cloud.start()
            self.disconnect.show()
            if not QDesktopServices.openUrl(QUrl(self.cloud.login_url())):
                raise ValueError("系统浏览器未能打开管理页")
        except Exception as exc:
            self.cloud_label.setText(str(exc))

    def disconnect_public(self):
        self.cloud.stop()
        self.disconnect.hide()
        self.cloud_label.setText("公网 API 已关闭")

    def refresh(self):
        self.clients.clear()
        for key,client in self.service.clients().items():
            self.clients.addItem(client["name"],key)
        self.projects.clear()
        for project in self.window.store.projects().values():
            item=QListWidgetItem(project["name"],self.projects)
            item.setData(Qt.UserRole,project_id(project))
            item.setCheckState(Qt.Unchecked)

    def showEvent(self,event):
        super().showEvent(event)
        self.refresh()

    def issue(self):
        scopes=[k for k,c in self.scopes.items() if c.isChecked()]
        projects=[self.projects.item(i).data(Qt.UserRole) for i in range(self.projects.count())
                  if self.projects.item(i).checkState()==Qt.Checked]
        if not self.name.text().strip() or not scopes or ("review" in scopes and not projects):
            QMessageBox.warning(self,"插件授权","请填写插件名称、选择能力，读取评审还需选择项目。")
            return
        if "owner_voice" in scopes and "tts" not in scopes:
            QMessageBox.warning(self,"插件授权","本人音色同时需要合成权限。")
            return
        token=self.service.grant(self.name.text().strip(),scopes,projects)
        dialog=QDialog(self)
        dialog.setWindowTitle("专用令牌 · 仅显示一次")
        layout=QVBoxLayout(dialog)
        field=QLineEdit(token)
        field.setReadOnly(True)
        layout.addWidget(field)
        dialog.exec()
        self.refresh()

    def revoke(self):
        key=self.clients.currentData()
        if key:
            self.service.revoke(key)
            self.refresh()

    def switch(self):
        if self.service.enabled.is_set():
            self.disconnect_public()
            self.service.stop()
            self.status.setText("服务已关闭")
            self.toggle.setText("开启插件接入")
            self.host.setEnabled(True)
            return
        try:
            host=self.host.currentText()
            cert=self.service.start(host)
            message=f"{'https' if cert else 'http'}://{host}:{PORT}"
            if cert:
                import ssl
                der=ssl.PEM_cert_to_DER_cert(Path(cert).read_text())
                message+=f"\n证书 SHA-256：{hashlib.sha256(der).hexdigest()}\n仅将此公开证书复制给客户端：{cert}"
            self.status.setText(message)
            self.host.setEnabled(False)
            self.toggle.setText("关闭插件接入")
        except Exception as exc:
            self.status.setText(f"未能开启插件服务：{exc}")

    def approve(self,key,ident):
        service=self.service
        try:
            if service.result(key,ident)["status"]!="pending":
                return
            with service.store.db() as db:
                body,created=db.execute("SELECT body,created FROM plugin_requests WHERE client=? AND id=?",(key,ident)).fetchone()
            spec=DesktopRequest.model_validate_json(body)
            snapshot=None
            choices=[]
            if spec.action!="open_app":
                snapshot,_,_,matches=cad_view(spec)
                choices=[m[0] for m in matches]
        except HTTPException:
            return
        except Exception as exc:
            service.transition(key,ident,"pending","failed",str(exc))
            return
        dialog=QDialog(self.window)
        dialog.setWindowTitle("插件请求桌面操作")
        layout=QVBoxLayout(dialog)
        title={"open_app":"启动","open_file":"打开文件","locate_file":"定位文件"}[spec.action]
        label=QLabel()
        label.setTextFormat(Qt.PlainText)
        label.setText(f"{service.clients().get(key,{}).get('name','插件')} 请求{title} · {spec.app}")
        layout.addWidget(label)
        options=QComboBox()
        if choices:
            layout.addWidget(QLabel(snapshot[2]))
            options.addItems([c[0] for c in choices])
            layout.addWidget(options)
        buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("同意本次操作")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        timeout=QTimer(dialog)
        timeout.setSingleShot(True)
        timeout.timeout.connect(dialog.reject)
        timeout.start(max(1,int((created+60-time.time())*1000)))
        def finish(answer):
            timeout.stop()
            try:
                if service.result(key,ident)["status"]!="pending":
                    return
                if not answer:
                    service.transition(key,ident,"pending","denied")
                    return
                selected=choices[options.currentIndex()] if choices else None
                if service.transition(key,ident,"pending","running"):
                    threading.Thread(target=self.execute,args=(key,ident,spec,snapshot,selected),daemon=True).start()
            except HTTPException:
                pass
        dialog.finished.connect(finish)
        dialog.finished.connect(dialog.deleteLater)
        dialog.show()

    def execute(self,key,ident,spec,snapshot,selected):
        class Cancel(threading.Event):
            def is_set(inner):
                return (not self.service.enabled.is_set() or key not in self.service.clients()
                        or super().is_set())
        cancel=Cancel()
        try:
            if cancel.is_set():
                raise ValueError("授权已撤销")
            if spec.action=="open_app":
                from duplex_desktop import APPS
                from desktop import APP_ALIASES, launch_target, open_desktop_app
                name=APPS[spec.app]
                with self.window.desktop_step_lock:
                    if cancel.is_set():
                        raise ValueError("授权已撤销")
                    if name.casefold() in APP_ALIASES:
                        result=open_desktop_app(name,{},cancel,lambda _:None)
                    else:
                        result=launch_target(name,exact_app=True,cancel=cancel)
            else:
                from screen_steps import guarded_window,open_visible_project,dialog_folder
                with self.window.desktop_step_lock:
                    state={"root":snapshot[0],"app":spec.app}
                    if guarded_window(state,cancel,resume_cad=True)!=snapshot[1]:
                        raise ValueError("审批后窗口变化")
                    view,window,rows,matches=cad_view(spec)
                    match=next((m for m in matches if m[0]==selected),None)
                    if view!=snapshot or not match or cancel.is_set() or guarded_window(state,cancel)!=view[1]:
                        raise ValueError("文件或窗口已变化，请重新申请")
                    if spec.action=="locate_file":
                        match[1].select()
                        result=f"已选中 {selected[0]}" if match[1].is_selected() else "选中结果待核对"
                    else:
                        result=open_visible_project(state,view[1],window,selected[0],cancel,view[2],dialog_folder(view[2]),rows)
            self.service.transition(key,ident,"running","finished",result)
        except Exception as exc:
            self.service.transition(key,ident,"running","failed",str(exc))

