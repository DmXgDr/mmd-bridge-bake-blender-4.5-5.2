"""Standalone bridge for the upstream MMD Tools extension on Windows."""
import os
from pathlib import Path

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from . import diagnostics
try:
    from . import compat, jobs, update_ui, error_report
except Exception as exc:
    location=diagnostics.record('加载扩展组件',exc,group='setup')
    if location:raise RuntimeError('扩展加载失败，错误日志：'+str(location)) from exc
    raise


class MMDBridgeSettings(bpy.types.PropertyGroup):
    model_path: StringProperty(name="原模型", description="这个角色导入时使用的 PMX 或 PMD 文件", subtype="FILE_PATH")
    motion_path: StringProperty(subtype="FILE_PATH", options={"HIDDEN"})
    last_output: StringProperty(subtype="FILE_PATH", options={"HIDDEN"})
    scale: FloatProperty(name="模型缩放", description="与上游 MMD Tools 导入模型时使用的缩放一致", default=.08, min=.000001)
    source_rate: EnumProperty(name="原 VMD 帧率", description="新导入的 VMD 编排时使用的帧率",
                              items=[("30", "30 fps", ""), ("60", "60 fps", "")], default="30")
    sample: EnumProperty(name="物理采样率", description="后台 MMD 每秒烘焙多少帧；自动在 60 帧工程使用 60，其余使用 30",
                         items=[("AUTO", "自动", ""), ("30", "30 fps", ""), ("60", "60 fps", "")])
    preroll: IntProperty(name="首姿预热", description="从首姿开始让物理稳定的 MMD 帧数（30 帧为一秒）", default=120, min=0, max=2000)
    tail: IntProperty(name="尾部补帧", description="动作结束后继续计算的 MMD 帧数（30 帧为一秒）", default=30, min=0, max=2000)
    origin: IntProperty(default=0, options={"HIDDEN"})
    previous_end: IntProperty(default=-1, options={"HIDDEN"})
    previous_tail: IntProperty(default=0, options={"HIDDEN"})
    new_action: BoolProperty(name="创建新动作", description="使用上游导入器的创建新动作设置；关闭时沿用上游合并行为")
    nla: BoolProperty(name="使用 NLA", description="通过上游 MMD Tools 将烘焙结果导入 NLA")


def draw_settings(layout, s, source):
    layout.prop(s, "model_path")
    if source:
        layout.prop(s, "source_rate")
    else:
        layout.prop(s, "scale")
    layout.prop(s, "sample")
    row = layout.row(align=True)
    row.prop(s, "preroll")
    row.prop(s, "tail")


class MMD_BRIDGE_OT_Bake(bpy.types.Operator):
    bl_idname = "mmd_bridge.bake"
    bl_label = "一键使用内置MMD桥烘焙物理"
    bl_description = "将当前角色已编辑的骨骼动作和 NLA 导出到桥中烘焙，再用上游 MMD Tools 导入结果"

    def execute(self, context):
        try:
            root = jobs.character(jobs.targets(context))
            if not root:
                raise ValueError("请选中一个 MMD 角色的根空物体或骨架")
            s = root.mmd_bridge_bake
            opts = dict(scale=s.scale, margin=0, create_new_action=s.new_action, use_nla=s.nla,
                        bone_mapper="PMX", update_scene_settings=False)
            jobs.begin(context, root, None, opts)
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class MMD_BRIDGE_OT_Cancel(bpy.types.Operator):
    bl_idname = "mmd_bridge.cancel"
    bl_label = "取消烘焙"
    bl_description = "停止本次后台 MMD 烘焙并保留当前角色动画"

    def execute(self, context):
        jobs.cancel()
        return {"FINISHED"}


class MMD_BRIDGE_PT_Bake(bpy.types.Panel):
    bl_idname = "MMD_BRIDGE_PT_bake"
    bl_label = "内置 MMD 桥 · 角色物理"
    bl_category = "MMD"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"

    def draw(self, context):
        layout = self.layout
        diagnostics.draw(layout)
        self.draw_bake(context)
        update_ui.draw(layout)

    def draw_bake(self, context):
        layout = self.layout
        if not _hooks:
            layout.label(text="请先启用上游 MMD Tools", icon="INFO")
            return
        if jobs.active:
            layout.label(text=jobs.message, icon="TIME")
            layout.operator("mmd_bridge.cancel", icon="CANCEL")
            return
        if jobs.message:
            layout.label(text=jobs.message, icon="INFO")
        root = jobs.character(jobs.targets(context))
        if not root:
            layout.label(text="请选择角色根空物体或骨架", icon="INFO")
            return
        s = root.mmd_bridge_bake
        layout.label(text="烘焙前将导出当前动作到桥中烘焙")
        layout.operator("mmd_bridge.bake", icon="ACTION")
        if s.last_output and Path(s.last_output).is_file():
            layout.operator("wm.path_open", text="打开烘焙结果目录", icon="FILE_FOLDER").filepath = str(Path(s.last_output).parent)
        header, body = layout.panel("mmd_bridge_bake.options", default_closed=bool(s.model_path))
        header.label(text="烘焙设置")
        if body:
            draw_settings(body, s, False)
            row = body.row(align=True)
            row.prop(s, "new_action")
            row.prop(s, "nla")


_hooks = []


def _wrap(cls, name, decorator):
    original = getattr(cls, name)
    wrapped = decorator(original)
    setattr(cls, name, wrapped)
    _hooks.append((cls, name, original, wrapped))


def _unhook():
    while _hooks:
        cls, name, original, wrapped = _hooks.pop()
        if getattr(cls, name, None) is wrapped:
            setattr(cls, name, original)


def model_import(original):
    def call(op, context):
        before = {o.as_pointer() for o in context.scene.objects if getattr(o, "mmd_type", None) == "ROOT"}
        result = original(op, context)
        if "FINISHED" in result:
            roots = [o for o in context.scene.objects if getattr(o, "mmd_type", None) == "ROOT" and o.as_pointer() not in before]
            if len(roots) == 1:
                roots[0].mmd_bridge_bake.model_path = bpy.path.abspath(op.filepath)
                roots[0].mmd_bridge_bake.scale = op.scale
        return result
    return call


def motion_draw(original):
    def draw(op, context):
        original(op, context)
        root = jobs.character(jobs.targets(context))
        if not jobs.eligible(jobs.files(op, context), root) or "mmd_bridge_enabled" not in op.properties:
            return
        box = op.layout.box()
        box.prop(op.properties, '["mmd_bridge_enabled"]', text="导入时用桥烘焙物理")
        if op.properties["mmd_bridge_enabled"]:
            draw_settings(box, root.mmd_bridge_bake, True)
    return draw


def motion_invoke(original):
    def invoke(op, context, event):
        # Only this file dialog opts in. Other windows and scripted imports keep their settings.
        op.properties["mmd_bridge_enabled"] = False
        return original(op, context, event)
    return invoke


def remember_motion(original):
    def call(op, context):
        result = original(op, context)
        if "FINISHED" in result and not jobs.loading:
            root = jobs.character(jobs.targets(context))
            if jobs.eligible([op.filepath], root):
                root.mmd_bridge_bake.motion_path = bpy.path.abspath(op.filepath)
                root.mmd_bridge_bake.previous_end = -1
        return result
    return call


def motion_import(original):
    def execute(op, context):
        if jobs.loading or not op.properties.get("mmd_bridge_enabled", False):
            return original(op, context)
        paths = jobs.files(op)
        root = jobs.character(jobs.targets(context))
        if not jobs.eligible(paths, root):
            return original(op, context)
        try:
            jobs.begin(context, root, os.path.abspath(paths[0]), jobs.import_args(op))
        except Exception as exc:
            if not getattr(exc,'_mmd_reported',False):
                diagnostics.record('从 VMD 启动独立桥',exc)
            op.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}
    return execute


def sync():
    try:
        io = compat.module("operators.fileio")
    except (ValueError, ImportError):
        _unhook()
        return 1.0
    if not _hooks or _hooks[0][0] is not io.ImportVmd:
        _unhook()
        _wrap(io.ImportVmd, "draw", motion_draw)
        _wrap(io.ImportVmd, "invoke", motion_invoke)
        _wrap(io.ImportVmd, "execute", motion_import)
        _wrap(io.ImportVmd, "_do_execute", remember_motion)
        _wrap(io.ImportPmx, "_do_execute", model_import)
    return 1.0


@persistent
def leave_file(_):
    jobs.abandon()


classes = (error_report.MMD_BRIDGE_OT_ExportLog, error_report.MMD_BRIDGE_OT_DismissLog, MMDBridgeSettings, MMD_BRIDGE_OT_Bake, MMD_BRIDGE_OT_Cancel,
           update_ui.MMD_BRIDGE_OT_CheckUpdate, update_ui.MMD_BRIDGE_OT_InstallUpdate,
           update_ui.MMD_BRIDGE_Preferences, MMD_BRIDGE_PT_Bake)


def register():
    try:
        _register_all()
    except Exception as exc:
        location=diagnostics.record('启用插件',exc,group='setup')
        if location:raise RuntimeError('插件启用失败，错误日志：'+str(location)) from exc
        raise
    diagnostics.clear('setup')


def _register_all():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.mmd_bridge_bake = PointerProperty(type=MMDBridgeSettings)
    bpy.app.handlers.load_pre.append(leave_file)
    sync()
    bpy.app.timers.register(sync, first_interval=1.0, persistent=True)
    bpy.app.timers.register(update_ui.on_start, first_interval=3.0, persistent=True)


def unregister():
    update_ui.shutdown()
    jobs.abandon()
    for callback in (jobs.poll, sync):
        if bpy.app.timers.is_registered(callback):
            bpy.app.timers.unregister(callback)
    if leave_file in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(leave_file)
    _unhook()
    del bpy.types.Object.mmd_bridge_bake
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

