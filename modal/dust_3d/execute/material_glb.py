# Copyright 2026 Sandflow. Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License. You may obtain a copy of the
# License at http://www.apache.org/licenses/LICENSE-2.0. Distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#
# From Sandflow's evaluation harness (Apache-2.0), unchanged. Runs in the executor environment (bpy), never in ComfyUI's.
"""Export Blender surfaces with their glTF materials and metric transforms."""
import json
from pathlib import Path
import struct

import bpy
from mathutils import Matrix
import numpy as np


def bound_colors(meshes):
    for mesh in {obj.data for obj in meshes}:
        for attribute in mesh.color_attributes:
            if attribute.data_type != "FLOAT_COLOR":
                continue
            channels = np.empty(len(attribute.data) * 4, dtype=np.float32)
            attribute.data.foreach_get("color", channels)
            outside = np.isfinite(channels) & ((channels < 0) | (channels > 1))
            if np.any(outside):
                np.clip(channels, 0, 1, out=channels, where=outside)
                attribute.data.foreach_set("color", channels)
    materials = {slot.material for obj in meshes for slot in obj.material_slots if slot.material}
    for material in materials:
        if not material.use_nodes:
            continue
        for shader in material.node_tree.nodes:
            if shader.type == "BSDF_PRINCIPLED":
                for name in ("Base Color", "Emission Color", "Alpha"):
                    socket = shader.inputs[name]
                    value = np.asarray(socket.default_value)
                    clipped = np.where(np.isfinite(value), np.clip(value, 0, 1), value)
                    if np.any(np.isfinite(value) & (value != clipped)):
                        socket.default_value = clipped.tolist()


def export(destination, *, unit_scale=1.0, use_selection=False):
    meshes = [obj for obj in bpy.context.scene.objects
              if obj.type == "MESH" and (not use_selection or obj.select_get())]
    if not meshes:
        raise ValueError("The program left no mesh objects")
    bound_colors(meshes)
    neutral = None
    for obj in meshes:
        if obj.material_slots and all(slot.material for slot in obj.material_slots):
            continue
        if neutral is None:
            neutral = bpy.data.materials.new("Unassigned surface")
            neutral.use_nodes = True
            shader = neutral.node_tree.nodes["Principled BSDF"]
            shader.inputs["Base Color"].default_value = (0.5, 0.5, 0.5, 1.0)
            shader.inputs["Roughness"].default_value = 0.8
            shader.inputs["Metallic"].default_value = 0.0
        if not obj.material_slots:
            obj.data.materials.append(neutral)
        for slot in obj.material_slots:
            if slot.material is None:
                slot.material = neutral

    if unit_scale != 1.0:
        scale = Matrix.Scale(unit_scale, 4)
        for obj in bpy.context.scene.objects:
            if obj.parent is None:
                obj.matrix_world = scale @ obj.matrix_world
        bpy.context.view_layer.update()

    if bpy.ops.export_scene.gltf(
        filepath=str(Path(destination).resolve()), export_format="GLB", export_apply=True,
        export_yup=True, export_materials="EXPORT", use_selection=use_selection,
    ) != {"FINISHED"}:
        raise ValueError("Blender GLB export failed")

    with Path(destination).open("rb") as stream:
        magic, version, _, size, chunk = struct.unpack("<4sIII4s", stream.read(20))
        if (magic, version, chunk) != (b"glTF", 2, b"JSON"):
            raise ValueError("Expected a glTF 2.0 binary with a JSON chunk")
        gltf = json.loads(stream.read(size))
    surfaces = [primitive for mesh in gltf.get("meshes", []) for primitive in mesh["primitives"]
                if primitive.get("mode", 4) == 4]
    if not surfaces:
        raise ValueError("The program left no mesh faces")
    materials = gltf.get("materials", [])
    used = {p["material"] for p in surfaces if "material" in p}
    fallback = neutral.name if neutral else None
    return {
        "glb_unit": "m",
        "color_bounds": [0, 1],
        "scene_materials": len(used),
        "program_materials": sum(materials[i].get("name") != fallback for i in used),
        "unassigned_primitives": sum("material" not in p for p in surfaces),
    }
