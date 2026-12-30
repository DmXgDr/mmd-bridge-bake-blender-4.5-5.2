"""Run the private MMD worker and hand its finished file to the upstream importer."""
from array import array
from hashlib import blake2b
import importlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

import bpy
from . import compat, diagnostics as diag
from ._vendor.quickvmd.standby import Standby
from .core.vmd import bridge_timing as timing

_standby = Standby()
active = None
loading = False
message = ""
last_output = ""
last_cache = {}
_prefer_compat = False  # Session-only, not a user preference.


def root_for(obj):
    while obj:
        if getattr(obj, "mmd_type", None) == "ROOT":
            return obj
        obj = obj.parent
    return None


def targets(context):
    objects = getattr(context, "selected_objects", None)
    if objects is None:
        objects = [o for o in context.view_layer.objects if o.select_get(view_layer=context.view_layer)]
    return tuple(objects)


def character(objects):
    roots = {root_for(o) for o in objects}
    if len(roots) == 1 and any(o.type == "ARMATURE" or o in roots for o in objects):
        return roots.pop()
    return None


def files(op, context=None):
    if context and getattr(getattr(context, "space_data", None), "type", "") == "FILE_BROWSER":
        params = context.space_data.params
        if params:
            directory = os.fsdecode(params.directory)
            entries = getattr(context, "selected_files", ()) or ()
            if len(entries) > 1:
                return [os.path.join(directory, e.name) for e in entries]
            if params.filename:
                return [os.path.join(directory, params.filename)]
    if op.files:
        return [os.path.join(op.directory, f.name.removeprefix("//")) for f in op.files]
    return [bpy.path.abspath(op.filepath)] if op.filepath else []


def eligible(paths, root):
    return root is not None and len(paths) == 1 and timing.bake_motion_file(paths[0])


def rig_owners(root):
    rig = compat.model(root)
    arm = rig.armature()
    if not arm:
        raise ValueError("角色没有骨架")
    meshes = list(rig.meshes())
    holder = rig.morph_slider.placeholder()
    if holder:
        meshes.append(holder)
    keys = {o.data.shape_keys for o in meshes if o.data and o.data.shape_keys}
    return [root, arm, *sorted(keys, key=lambda k: k.name_full)]


def fingerprint(root):
    # Read the bound slot, including NLA strips, instead of the first slot in the action.
    digest = blake2b(digest_size=16)
    def add(value):
        digest.update(repr(value).encode("utf-8"))
    def action(act, slot):
        if not act:
            return
        add((act.as_pointer(), slot.handle if slot else 0))
        for curve in compat.curves(act, slot):
            add((curve.data_path, curve.array_index, curve.mute, curve.extrapolation))
            for points, fields in ((curve.keyframe_points, ("co", "handle_left", "handle_right")),
                                   (curve.sampled_points, ("co",))):
                for field in fields:
                    coords = array("f", [0]) * (2 * len(points))
                    points.foreach_get(field, coords)
                    digest.update(coords)
            modes = array("i", [0]) * len(curve.keyframe_points)
            curve.keyframe_points.foreach_get("interpolation", modes)
            digest.update(modes)
    from .core.vmd.bridge_snapshot import static_ik_off
    owners = rig_owners(root)
    static_off = static_ik_off(owners[1])
    if static_off:
        add(('static-ik-off-v1', static_off))
    for owner in owners:
        add(owner.as_pointer())
        ad = owner.animation_data
        if ad:
            add((ad.use_nla, ad.action_blend_type, ad.action_influence))
            action(ad.action, ad.action_slot)
            for track in ad.nla_tracks:
                add((track.mute, track.is_solo))
                for strip in track.strips:
                    add((strip.frame_start, strip.frame_end, strip.action_frame_start, strip.action_frame_end,
                         strip.scale, strip.repeat, strip.mute, strip.influence, strip.blend_type, strip.use_reverse))
                    action(strip.action, strip.action_slot)
    return digest.hexdigest()


def import_args(op):
    props = op.properties.bl_rna.properties
    return {p.identifier: getattr(op, p.identifier) for p in props
            if p.identifier not in {"rna_type", "filepath", "directory", "filter_glob"}
            and p.type not in {"POINTER", "COLLECTION"} and not p.is_hidden and not p.is_readonly}


def valid_model(root):
    value = root.mmd_bridge_bake.model_path
    path = Path(bpy.path.abspath(value, library=root.library))
    if not value or not path.is_file() or path.suffix.lower() not in {".pmx", ".pmd"}:
        raise ValueError("请先选择这个角色的原始 PMX 或 PMD 模型")
    return path.resolve()


def check_bones(path, root, options):
    from .core.vmd import File
    arm = compat.model(root).armature()
    f = File()
    f.load(filepath=str(path), sections={"bone"}, first_channel_keys_only=True)
    mode = options.get("bone_mapper", "PMX")
    upstream_io = compat.module("operators.fileio")
    if mode == "PMX":
        names = upstream_io.makePmxBoneMap(arm)
    elif mode == "RENAMED_BONES":
        translator = upstream_io.DictionaryEnum.get_translator(options.get("dictionary", ""))
        names = upstream_io.vmd_importer.RenamedBoneMapper(arm, options.get("rename_bones", True),
                                                         options.get("use_underscore", False), translator)
    else:
        names = arm.pose.bones
    if not any(names.get(k, None) for k in f.boneAnimation):
        raise ValueError("动作里没有能匹配这个角色的骨骼")


def begin(context, root, source, options):
    global message
    try:
        return _begin(context, root, source, options)
    except Exception as exc:
        if not active:
            message = ""
        if not getattr(exc,'_mmd_reported',False):
            diag.record('检查角色、动作和桥运行包',exc)
        raise

def _begin(context, root, source, options):
    global active, message
    if active:
        raise ValueError("已有烘焙任务正在进行")
    settings = root.mmd_bridge_bake
    model_path = valid_model(root)
    objects = targets(context)
    scene = context.scene
    fps = scene.render.fps / scene.render.fps_base
    rate = (60 if abs(fps-60) < .01 else 30) if settings.sample == "AUTO" else int(settings.sample)
    scale = options.get("scale", settings.scale)
    if scale <= 0:
        raise ValueError("模型缩放须大于零")
    if source:
        check_bones(source, root, options)
    fallback = bpy.utils.user_resource("DATAFILES", path="MMDBridge/VMD", create=True)
    motion = Path(source or settings.motion_path or os.path.join(fallback, "当前动作.vmd"))
    if not source and not motion.parent.is_dir():
        motion = Path(fallback) / "当前动作.vmd"
    worker = Path(__file__).parent / "_vendor/quickvmd/worker.py"
    python = Path(sys.prefix) / "bin/python.exe"
    if not python.is_file() or not worker.is_file() or not worker.with_name("runtime.zip").is_file():
        raise ValueError("找不到内置桥运行包或 Blender Python")
    folder = Path(tempfile.mkdtemp(prefix="mmdtools-bridge-"))
    step='准备独立桥任务'
    request={'rate':rate,'model':str(model_path),'motion':str(motion)}
    try:
        sig = fingerprint(root)
        pos = scene.frame_current
        start = pos
        request = dict(model=str(model_path), motion=str(motion), input=str(motion), parent=os.getpid(),
                       fallback=fallback, blender=bpy.app.binary_path, rate=rate, source_rate=int(settings.source_rate),
                       preroll=settings.preroll, tail=settings.tail, include_morphs=True,
                       file_import=bool(source), previous_bake=last_cache.get(bool(source)))
        if not source:
            from .core.vmd.bridge_snapshot import channels
            times = channels(compat.model(root).armature(), bounds_only=True)
            first = min((min(keys) for path, keys in times.items() if keys and path.startswith('pose.bones[')), default=None)
            if first is None:
                raise ValueError("当前角色没有可烘焙的骨骼动作")
            start = math.floor(first)
            pkg = compat.upstream()
            request.update(source_rate=60, input=str(folder / "edited.vmd"),
                           edit=dict(root=root.name, scene=scene.name, layer=context.view_layer.name,
                                     upstream=pkg, upstream_file=importlib.import_module(pkg).__file__,
                                     origin=start, scale=scale, action_fps=fps,
                                     previous_end=settings.previous_end if start==settings.origin else -1,
                                     previous_tail=settings.previous_tail))
            bpy.data.libraries.write(str(folder / "scene.blend"), {scene}, path_remap="ABSOLUTE")
        request["prefer_compat"] = _prefer_compat
        request['allow_preload'] = True
        (folder / "request.json").write_text(json.dumps(request), "utf-8")
        step='启动后台 Python'
        proc = _standby.start(python,worker,folder,request)
        diag.clear('bridge')
        active = dict(started_at=time.monotonic(),diagnostic_options=diag.options(request),process=proc, folder=folder, root=root, objects=objects, scene=scene,
                      layer=context.view_layer, window=context.window, obj=context.view_layer.objects.active,
                      before=sig, start=start, fps=(scene.render.fps, scene.render.fps_base),
                      options=options, source=source, tail=settings.tail, cancel=False)
        message = "正在准备后台 MMD"
        if not bpy.app.timers.is_registered(poll):
            bpy.app.timers.register(poll, first_interval=.3)
    except Exception as exc:
        diag.record(step,exc,job={'folder':folder},options=request)
        shutil.rmtree(folder, ignore_errors=True)
        raise


def redraw():
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            if a.type in {"VIEW_3D", "FILE_BROWSER"}:
                a.tag_redraw()


def apply_result(job, path):
    global loading
    scene, layer, win = job["scene"], job["layer"], job["window"]
    if (not win or win.scene != scene or win.view_layer != layer
            or job["fps"] != (scene.render.fps, scene.render.fps_base)
            or any(layer.objects.get(o.name) != o for o in job["objects"])
            or fingerprint(job["root"]) != job["before"]):
        raise ValueError("工程或角色动画已变动；已保留烘焙文件，可手动导入")
    frame, sub = scene.frame_current, scene.frame_subframe
    opts = job["options"]
    with bpy.context.temp_override(window=win, active_object=job["obj"], object=job["obj"],
                                   selected_objects=list(job["objects"]), selected_editable_objects=list(job["objects"])):
        loading = True
        try:
            scene.frame_set(job["start"])
            result = bpy.ops.mmd_tools.import_vmd("EXEC_DEFAULT", True, filepath=str(path), **opts)
            if "FINISHED" not in result:
                raise ValueError("上游 MMD Tools 未完成导入；已保留烘焙文件")
        finally:
            loading = False
            scene.frame_set(frame, subframe=sub)


def poll():
    global active, message, last_output, last_cache, _prefer_compat
    job = active
    if not job:
        return None
    try:
        state = json.loads((job["folder"] / "state.json").read_text("utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state,dict):state={}
    if job["process"].poll() is None:
        previous_message=message
        now=time.monotonic()
        if job["cancel"]:
            if now-job.setdefault("cancel_time",now)>6 and not job.get("stopping"):
                job["stopping"]=True
                job["process"].terminate()
            message="正在取消"
        else:
            phase=state.get("message","等待后台进程")
            if job.get("phase")!=phase:
                job["phase"],job["phase_start"]=phase,now
            if (not state or state.get("startup")) and now-job["phase_start"]>65 and not job.get("stopping"):
                job["stopping"]=True
                job["process"].terminate()
                job["startup_error"]="后台 MMD 启动超时，请重试"
            message=job.get("startup_error") or phase
        if message!=previous_message:redraw()
        return .25
    step='后台启动超时' if job.get('startup_error') else '后台 MMD 烘焙'
    try:
        if job["cancel"]:
            message = "已取消烘焙"
        elif state.get("done") and state.get("output"):
            if not state.get("reused"):
                _prefer_compat = state.get("prefer_compat") is True
            step='回导烘焙动作'
            path = Path(state["output"])
            last_output = str(path)
            job["root"].mmd_bridge_bake.last_output = str(path)
            if state.get("file_bake"):
                last_cache[bool(job["source"])] = state["file_bake"]
            if not state.get("reused") and job["process"].returncode == 0:
                _standby.prepare_next(job["process"], job["folder"])
            apply_result(job, path)
            settings = job["root"].mmd_bridge_bake
            if job["source"]:
                settings.motion_path = job["source"]
            settings.origin = job["start"] + (job["options"].get("margin", 0) if job["start"] in {0, 1} else 0)
            settings.previous_end, settings.previous_tail = state["end"], job["tail"]
            message = "已烘焙并导入：" + path.name
            diag.clear('bridge')
            if job["process"].returncode:
                diag.record('关闭后台 MMD','后台清理异常退出',job=job,state=state)
        else:
            raise ValueError(job.get("startup_error") or state.get("message", "后台 MMD 意外退出"))
    except Exception as exc:
        message = str(exc)
        if not job['cancel']:
            diag.record(step,exc,job=job,state=state)
        print("MMD 桥:", message)
    finally:
        _standby.finished(job['process'],job['folder'],not job['cancel'] and job['process'].returncode == 0 and bool(state.get('done')))
        shutil.rmtree(job["folder"], ignore_errors=True)
        active = None
        redraw()
    return None


def cancel():
    if active:
        active["cancel"] = True
        (active["folder"] / "cancel").touch()


def abandon(*_):
    _standby.close()
    global active, last_cache, message, last_output
    if active:
        folder = active["folder"]
        (folder / "abandoned").touch()
        cancel()
        if active["process"].poll() is not None:
            shutil.rmtree(folder, ignore_errors=True)
        active = None
    last_cache.clear()
    last_output = message = ""

