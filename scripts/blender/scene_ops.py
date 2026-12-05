"""Blender-only scene operations used by worker.py."""

import platform
from pathlib import Path

import bpy


def _render_engines():
    prop = bpy.types.RenderSettings.bl_rna.properties.get("engine")
    if prop is None:
        return []
    return sorted(item.identifier for item in prop.enum_items)


def _probe_result():
    return {
        "blender_version": bpy.app.version_string,
        "python_version": platform.python_version(),
        "render_engines": _render_engines(),
    }


def _set_eevee(scene):
    available = _render_engines()
    for candidate in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):
        if candidate in available:
            scene.render.engine = candidate
            return candidate
    raise RuntimeError(
        "This Blender build does not provide an Eevee render engine."
    )


def _init_scene(request):
    target = Path(request["scene_path"])
    if target.suffix.lower() != ".blend":
        raise ValueError("Scene output must use the .blend extension.")
    if not target.parent.is_dir():
        raise FileNotFoundError(
            "Scene output directory does not exist: {}".format(target.parent)
        )
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(
            "Refusing to overwrite an existing scene: {}".format(target)
        )

    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.length_unit = "METERS"
    scene.unit_settings.scale_length = 1.0
    render_engine = _set_eevee(scene)
    result = bpy.ops.wm.save_as_mainfile(
        filepath=str(target),
        check_existing=False,
    )
    if "FINISHED" not in result:
        raise RuntimeError("Blender did not finish saving the new scene.")
    return {
        "scene_path": str(target),
        "render_engine": render_engine,
        "unit_system": scene.unit_settings.system,
        "length_unit": scene.unit_settings.length_unit,
        "unit_scale": scene.unit_settings.scale_length,
        "object_count": len(scene.objects),
    }


def _import_blend_asset(asset_path, scene):
    with bpy.data.libraries.load(str(asset_path), link=False) as (
        data_from,
        data_to,
    ):
        data_to.objects = list(data_from.objects)
    for obj in data_to.objects:
        if obj is not None:
            scene.collection.objects.link(obj)


def _import_asset(request):
    scene_path = Path(request["scene_path"])
    asset_path = Path(request["asset_path"])
    if not scene_path.is_file() or scene_path.suffix.lower() != ".blend":
        raise FileNotFoundError(
            "Target scene is not an existing .blend file: {}".format(scene_path)
        )
    if not asset_path.is_file():
        raise FileNotFoundError("Asset does not exist: {}".format(asset_path))
    if asset_path.suffix.lower() not in (".glb", ".blend"):
        raise ValueError("Only .glb and .blend assets are supported.")

    open_result = bpy.ops.wm.open_mainfile(filepath=str(scene_path))
    if "FINISHED" not in open_result:
        raise RuntimeError("Blender did not finish opening the target scene.")
    scene = bpy.context.scene
    existing_pointers = {obj.as_pointer() for obj in bpy.data.objects}

    if asset_path.suffix.lower() == ".glb":
        if not hasattr(bpy.ops.import_scene, "gltf"):
            raise RuntimeError("The glTF import operator is unavailable.")
        import_result = bpy.ops.import_scene.gltf(filepath=str(asset_path))
        if "FINISHED" not in import_result:
            raise RuntimeError("Blender did not finish importing the GLB asset.")
    else:
        _import_blend_asset(asset_path, scene)

    added_objects = sorted(
        obj.name
        for obj in bpy.context.scene.objects
        if obj.as_pointer() not in existing_pointers
    )
    save_result = bpy.ops.wm.save_as_mainfile(
        filepath=str(scene_path),
        check_existing=False,
    )
    if "FINISHED" not in save_result:
        raise RuntimeError("Blender did not finish saving the imported scene.")
    return {
        "scene_path": str(scene_path),
        "asset_path": str(asset_path),
        "imported_objects": added_objects,
    }


def execute(operation, request):
    if operation in ("ping", "probe"):
        return _probe_result()
    if operation == "init_scene":
        return _init_scene(request)
    if operation == "import_asset":
        return _import_asset(request)
    raise ValueError("Unsupported Blender operation: {!r}".format(operation))
