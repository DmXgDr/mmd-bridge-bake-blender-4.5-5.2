"""Keep update downloads off Blender's UI thread. Install with Blender's extension manager."""
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
import tomllib

import bpy
from . import jobs, update_service, diagnostics as diag

VERSION = tomllib.loads(Path(__file__).with_name("blender_manifest.toml").read_text("utf-8"))["version"]
_pending = None
_ready = None
_message = ""


def redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {"PREFERENCES", "VIEW_3D"}:
                area.tag_redraw()


def start():
    global _pending, _message
    if _pending:
        return
    if not bpy.app.online_access:
        _message = "请在 Blender 偏好设置的「系统」中允许在线访问"
        redraw()
        return
    try:
        directory = Path(bpy.utils.extension_path_user(__package__, path="updates", create=True))
    except Exception as exc:
        diag.record('准备更新目录',exc,group='update')
        _message = '无法创建更新目录，请检查权限'
        redraw()
        return
    results, cancelled = SimpleQueue(), Event()
    def worker():
        try:
            result = update_service.check_and_download(VERSION.split("+", 1)[0], directory, cancelled)
            results.put((result, ""))
        except Exception as exc:
            results.put((None, exc))
    _pending = results, cancelled
    _message = "正在检查 GitHub，有新版将自动下载…"
    Thread(target=worker, name="MMD Bridge update", daemon=True).start()
    bpy.app.timers.register(poll, first_interval=0.25, persistent=True)
    redraw()


def poll():
    global _pending, _ready, _message
    if not _pending:
        return None
    try:
        ready, error = _pending[0].get_nowait()
    except Empty:
        return 0.3
    _pending = None
    if error:
        _message = str(error)
        diag.record('检查或下载更新',error,group='update')
    else:
        diag.clear('update')
        _ready = ready
        _message = f"v{ready[0]} 已下载并通过校验" if ready else f"当前 v{VERSION} 已是最新版"
    redraw()
    return None


def install():
    global _message
    if not _ready:
        return None
    if jobs.active:
        _message = "请等当前烘焙完成后再安装更新"
        redraw()
        return None
    version, path, digest = _ready
    try:
        update_service.verify(path, version, digest)
        # Reinstall into the repository that actually owns this running extension.
        result = bpy.ops.extensions.package_install_files(
            "EXEC_DEFAULT", filepath=str(path), repo=__package__.split(".")[1], enable_on_install=True
        )
        if "FINISHED" not in result:
            raise RuntimeError("Blender 扩展管理器未完成安装")
    except Exception as exc:
        diag.record('安装插件更新',exc,group='update')
        _message = f"安装失败：{exc}"
        redraw()
    return None


class MMD_BRIDGE_OT_CheckUpdate(bpy.types.Operator):
    bl_idname = "mmd_bridge.check_update"
    bl_label = "检查更新"
    bl_description = "从 GitHub 检查正式版，有新版时自动下载并校验安装包"

    def execute(self, context):
        start()
        return {"FINISHED"}


class MMD_BRIDGE_OT_InstallUpdate(bpy.types.Operator):
    bl_idname = "mmd_bridge.install_update"
    bl_label = "安装已下载的更新"
    bl_description = "使用 Blender 扩展管理器更新当前安装的 MMD 桥插件"

    @classmethod
    def poll(cls, context):
        return bool(_ready) and not _pending and not jobs.active and not bpy.app.timers.is_registered(install)

    def execute(self, context):
        # Return to Blender before it unloads and replaces the class executing this operator.
        bpy.app.timers.register(install, first_interval=0.1)
        return {"FINISHED"}


def draw(layout):
    row = layout.row(align=True)
    row.label(text=f"MMD 桥 v{VERSION}")
    button = row.row(align=True)
    button.enabled = not _pending
    button.operator("mmd_bridge.check_update", icon="FILE_REFRESH")
    if _message:
        layout.label(text=_message, icon="INFO")
    if _ready:
        layout.operator("mmd_bridge.install_update", icon="IMPORT")


class MMD_BRIDGE_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__
    automatic: bpy.props.BoolProperty(
        name="启动 Blender 时检查并下载新版",
        description="允许联网时，打开 Blender 后自动下载 GitHub 上的新正式版，安装前会等你确认",
        default=False,
    )

    def draw(self, context):
        diag.draw(self.layout,preferences=True)
        draw(self.layout)
        self.layout.prop(self, "automatic")


def on_start():
    entry = bpy.context.preferences.addons.get(__package__)
    if entry and entry.preferences.automatic and bpy.app.online_access:
        start()
    return None


def shutdown():
    global _pending, _ready, _message
    if _pending:
        _pending[1].set()
        _pending = None
    _ready = None
    _message = ""
    for callback in (on_start, poll, install):
        if bpy.app.timers.is_registered(callback):
            bpy.app.timers.unregister(callback)
