"""Sample a disposable scene in the same Blender build that owns the animation."""
import importlib
import json
from pathlib import Path
import sys

import addon_utils
import bpy

job = Path(sys.argv[-1])
request = json.loads((job / "request.json").read_text("utf-8"))
edit = request["edit"]
upstream = edit["upstream"]
module = addon_utils.enable(upstream, default_set=True)
if module is None:
    # A custom extension repository may not exist in the factory profile.
    sys.path.insert(0, str(Path(edit["upstream_file"]).parent.parent))
    module = addon_utils.enable("mmd_tools", default_set=True)
if not module or Path(module.__file__).resolve() != Path(edit["upstream_file"]).resolve():
    raise RuntimeError("后台 Blender 未能载入当前工程使用的上游 MMD Tools")

# The installer may unpack an extension into a custom repository or folder.
import importlib.util
package_dir = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("_bridge_snapshot_host", package_dir / "__init__.py",
                                              submodule_search_locations=[str(package_dir)])
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
snapshot = importlib.import_module(spec.name + ".core.vmd.bridge_snapshot")
bpy.ops.wm.open_mainfile(filepath=str(job / "scene.blend"), load_ui=False, use_scripts=False)
scene = bpy.data.scenes[edit["scene"]]
layer = scene.view_layers[edit["layer"]]
with bpy.context.temp_override(scene=scene, view_layer=layer):
    end = snapshot.export(bpy.context, scene.objects[edit["root"]], request["input"],
                          edit["origin"], request["source_rate"], edit["scale"], edit["action_fps"])
(job / "snapshot-end.json").write_text(json.dumps(end), "utf-8")

