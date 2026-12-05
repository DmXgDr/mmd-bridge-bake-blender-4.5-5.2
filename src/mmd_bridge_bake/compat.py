"""Access the enabled upstream extension, including custom extension repository names."""
from importlib import import_module
import bpy


def upstream():
    operator = bpy.types.Operator.bl_rna_get_subclass_py("MMD_TOOLS_OT_import_vmd")
    if operator is None:
        raise ValueError("请先启用上游 MMD Tools")
    package, sep, _ = operator.__module__.partition(".operators.")
    if not sep:
        raise ValueError("无法识别上游 MMD Tools 的 VMD 导入器")
    return package


def module(name):
    return import_module("." + name, upstream())


def curves(action, slot):
    if not action:
        return
    if getattr(action, "is_action_legacy", False):
        yield from action.fcurves
        return
    if slot is None:
        return
    for layer in action.layers:
        for strip in layer.strips:
            if strip.type == "KEYFRAME":
                bag = strip.channelbag(slot)
                if bag:
                    yield from bag.fcurves


def model(root):
    return module("core.model").Model(root)

