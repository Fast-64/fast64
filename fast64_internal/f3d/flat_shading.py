"""Vertex sharing for flat shaded materials.

With G_SHADING_SMOOTH cleared, the microcode takes the shade color of a whole triangle from
its provoking vertex, the one selected by the flag argument of the triangle commands. The
shade color of the other two is not used, so vertices that differ only in shade can be
merged, as long as every triangle keeps one corner carrying its own shade.

    key   - what must match for two vertices of a material to be the same vertex: position,
            uv, stOffset, alpha, and whether it is an inherited vertex.
    shade - what the shade color is made from: normal (lit materials), rgb (unlit), or both
            (F3DEX3 packed normals).

Inherited vertices are those a parent limb already loaded (SM64 skinning). They are
transformed and lit by another bone, and can be used but not changed.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Hashable, Iterable, Optional

from mathutils import Vector

from ..utility import getRgbNormalSettings

# How many keys to look at when making room for one more group of faces. Keeps planning
# linear and its recursion shallow on big meshes, where longer searches rarely find anything.
MAX_SEARCHED_KEYS = 128

# Lighting features that rule sharing out. The first three compute texture coordinates or shade
# alpha from the normal of every vertex, which flat shading does not change. The others make
# the shade color depend on where the vertex is or on its alpha, so the corners of a triangle
# are not interchangeable.
UNSHAREABLE_GEO_MODES = (
    "g_tex_gen",
    "g_lighttoalpha",
    "g_fresnel_alpha",
    "g_fresnel_color",
    "g_lighting_specular",
    "g_ambocclusion",
)


def _only_needs_provoking_shade(material, f3d) -> bool:
    # F3DEX and later rotate the indices to put the flag'd vertex first, which is what this
    # relies on. Original F3D writes flag as a separate byte instead, and is left out.
    rdp_settings = material.f3d_mat.rdp_settings
    if rdp_settings.g_shade_smooth or f3d.F3D_OLD_GBI:
        return False
    _, has_normal, _ = getRgbNormalSettings(material.f3d_mat)
    return not (has_normal and any(rdp_settings.is_geo_mode_on(mode) for mode in UNSHAREABLE_GEO_MODES))


def material_uses_flat_optimization(material, f3d, overrides: Iterable[tuple] = ()) -> bool:
    """`overrides` are the SM64 switch options that draw the same triangles with another
    material, as (material, listed materials, draw layer, "All" or "Specific"). "All" skips
    the listed materials, "Specific" only replaces those."""
    return _only_needs_provoking_shade(material, f3d) and all(
        _only_needs_provoking_shade(override, f3d)
        for override, listed, _, override_type in overrides
        if override is not None and (material in listed) == (override_type == "Specific")
    )


def shade_of(f3d_vert) -> tuple:
    rgb = None if f3d_vert.rgb is None else tuple(f3d_vert.rgb)
    normal = None if f3d_vert.normal is None else tuple(f3d_vert.normal)
    return rgb, normal


def write_shade(f3d_vert, shade: tuple) -> None:
    rgb, normal = shade
    f3d_vert.rgb = rgb
    f3d_vert.normal = None if normal is None else Vector(normal).freeze()


def poison_shade(shade: tuple) -> tuple:
    """A deliberately wrong shade, for vertices no triangle provokes.

    Nothing uses their shade, so the model looks the same unless a provoking vertex was
    picked wrong, which then shows up as a magenta or wrongly lit face.
    """
    rgb, normal = shade
    return (
        (1.0, 0.0, 1.0) if rgb is not None else None,
        tuple(-value for value in normal) if normal is not None else None,
    )


@dataclass
class FlatFace:
    keys: tuple
    shade: tuple
    planned_corner: Optional[int] = None

    @property
    def provoking_candidates(self) -> tuple[int, ...]:
        """Corners that may provoke this face, which originally provokes at its first one.

        A face between two bones only looks the same in every pose if its shade keeps coming
        from the same bone. An inherited first corner has the right shade already.
        """
        if is_inherited(self.keys[0]):
            return (0,)
        return tuple(corner for corner, key in enumerate(self.keys) if not is_inherited(key))


@dataclass
class _Slot:
    index: int  # in the vertex buffer
    f3d_vert: object
    shade: tuple
    claimed: bool = False


def is_inherited(key: tuple) -> bool:
    return key[-1]


def _key(f3d_vert, st_offset, inherited: bool) -> tuple:
    # Alpha is part of it because the RDP interpolates shade alpha in flat mode too.
    return tuple(f3d_vert.position), tuple(f3d_vert.uv), st_offset, f3d_vert.alpha, inherited


class FlatVertexPool:
    """The vertices of the current vertex buffer, indexed by key.

    A slot is claimed once a triangle provokes it. Until then nothing uses its shade, so it
    can be overwritten. Inherited slots are already written out and start claimed.
    """

    def __init__(self, inherited: Iterable[tuple[int, object]] = ()):
        """`inherited` are the usable inherited vertices, as (buffer index, F3DVert)."""
        self.inherited: dict[tuple, list[_Slot]] = defaultdict(list)
        for index, f3d_vert in inherited:
            slot = _Slot(index, f3d_vert, shade_of(f3d_vert), claimed=True)
            self.inherited[_key(f3d_vert, f3d_vert.stOffset, True)].append(slot)
        self.reset()

    def reset(self) -> None:
        """Start a new vertex buffer, which only keeps the inherited vertices."""
        self.by_key: dict[Hashable, list[_Slot]] = defaultdict(list, self.inherited)

    def key_of(self, f3d_vert, st_offset) -> tuple:
        # Which bone a vertex belongs to is not known here, only that the parent limb loaded
        # one exactly like it. Vertices of both bones can be in one place with different normals.
        key = _key(f3d_vert, st_offset, True)
        shade = shade_of(f3d_vert)
        if any(slot.shade == shade for slot in self.inherited.get(key, ())):
            return key
        return _key(f3d_vert, st_offset, False)

    def add(self, index: int, f3d_vert, key: tuple) -> _Slot:
        slot = _Slot(index, f3d_vert, shade_of(f3d_vert))
        self.by_key[key].append(slot)
        return slot

    def reusable(self, key: tuple) -> Optional[_Slot]:
        """Any slot with this key, which is all a corner that does not provoke needs."""
        slots = self.by_key.get(key)
        return slots[0] if slots else None

    def provokable(self, key: tuple, shade: tuple) -> Optional[_Slot]:
        """Slot that can provoke this shade: one that already has it, or an unclaimed one."""
        unclaimed = None
        for slot in self.by_key.get(key, ()):
            if slot.shade == shade:
                return slot
            if unclaimed is None and not slot.claimed:
                unclaimed = slot
        return unclaimed

    def claim(self, slot: _Slot, shade: tuple) -> None:
        if slot.shade != shade:
            write_shade(slot.f3d_vert, shade)
            slot.shade = shade
        slot.claimed = True

    def poison_unread_shades(self) -> None:
        """Overwrite the shade of every slot nothing provokes, see poison_shade."""
        for slots in self.by_key.values():
            for slot in slots:
                if not slot.claimed:
                    slot.shade = poison_shade(slot.shade)
                    write_shade(slot.f3d_vert, slot.shade)

    def corner_cost(self, face: FlatFace) -> tuple[int, bool, int]:
        """The cheapest corner to provoke at, as (new vertices, uses up a vertex, corner).

        Counts each corner on its own, so a degenerate triangle whose corners share a key
        is overestimated. That only flushes the buffer a face early, never too late.
        """
        missing = [key not in self.by_key for key in face.keys]
        costs = []
        for corner in face.provoking_candidates:
            slot = self.provokable(face.keys[corner], face.shade)
            new_verts = sum(missing) - missing[corner] + (slot is None)
            uses_up = slot is None or not slot.claimed
            costs.append((new_verts, uses_up, corner != face.planned_corner, corner))
        new_verts, uses_up, _, corner = min(costs)
        return new_verts, uses_up, corner


def plan_provoking_corners(faces: list[FlatFace]) -> None:
    """Set the corner each face should preferably provoke at.

    Faces that share both a shade and a key can provoke at one vertex, so they are grouped
    first. Groups are then matched to keys with Kuhn's algorithm, as a group that owns a key
    costs no extra vertex. Choosing face by face can miss that.
    """
    # Grouped by shared keys and not by shade alone, as parallel faces in different places
    # have the same shade but no corner in common.
    group_keys: list[list] = []  # lists, not sets, for reproducible exports
    group_of_face: list[Optional[int]] = []
    groups_at: dict[tuple, list[int]] = defaultdict(list)
    for face in faces:
        if is_inherited(face.keys[0]):  # nothing to choose, and costs nothing
            group_of_face.append(None)
            continue
        keys = list(dict.fromkeys(face.keys[corner] for corner in face.provoking_candidates))
        nearby = (group for key in keys for group in groups_at[key, face.shade] if key in group_keys[group])
        group = next(nearby, None)
        if group is None:
            group = len(group_keys)
            group_keys.append(keys)
            for key in keys:
                groups_at[key, face.shade].append(group)
        else:
            group_keys[group] = [key for key in group_keys[group] if key in keys]
        group_of_face.append(group)

    key_owner: dict[tuple, int] = {}

    def assign(group: int, seen: set) -> bool:
        for key in group_keys[group]:
            if key in seen:
                continue
            if len(seen) >= MAX_SEARCHED_KEYS:
                return False
            seen.add(key)
            owner = key_owner.get(key)
            if owner is None or assign(owner, seen):
                key_owner[key] = group
                return True
        return False

    # Most constrained first: fewer candidate keys means less room to move later.
    for group in sorted(range(len(group_keys)), key=lambda group: len(group_keys[group])):
        assign(group, set())

    owned_key = {group: key for key, group in key_owner.items()}
    for face, group in zip(faces, group_of_face):
        if group in owned_key:
            face.planned_corner = face.keys.index(owned_key[group])
