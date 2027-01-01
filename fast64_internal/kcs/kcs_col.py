# ------------------------------------------------------------------------
#    Header
# ------------------------------------------------------------------------
from __future__ import annotations

import bpy

import os, struct, math
from pathlib import Path
from mathutils import Vector, Euler, Matrix
from collections import namedtuple
from dataclasses import dataclass, field
from typing import BinaryIO, TextIO, NamedTuple

from .kcs_data import *
from .kcs_utils import *
from ..utility_importer import *
from ..utility import (
    propertyGroupGetEnums,
    transform_mtx_blender_to_n64,
    duplicateHierarchy,
    cleanupDuplicatedObjects,
    parentObject,
    PluginError,
)

# ------------------------------------------------------------------------
#    Classes
# ------------------------------------------------------------------------


class MiscBinary(KCS_BinProcess):
    """Misc data base class which self selects proper subclass based on header"""

    _vert_sig = [0x270F, 0x270F, 0x270F]

    def __new__(self, bin_file: BinaryIO):
        self.bin_file = bin_file
        # pass 'self' as arg because this is __new__
        sig_obj = self.unpack_type(self, self.bin_file, 4, ">3H", make_str=False)
        if sig_obj == self._vert_sig:
            feature = "obj"  # TODO, implement object parsing/importing somehow?
        else:
            sig_obj = self.unpack_type(self, self.bin_file, 16, ">3H", make_str=False)
            if sig_obj == self._vert_sig:
                feature = "level"
            else:
                feature = "particle"  # TODO, implement particle parsing/importing somehow?
        subclass_map = {subclass.feature: subclass for subclass in self.__subclasses__()}
        subclass = subclass_map[feature]
        instance = super(MiscBinary, subclass).__new__(subclass)
        return instance


class LevelBinary(MiscBinary):
    feature = "level"

    def __init__(self, bin_file: BinaryIO):
        self.main_header = self.unpack_type_kcs(0, ">3L")
        self.col_header = self.unpack_type_kcs(self.main_header[0], ">17L")
        self.node_header = self.unpack_type_kcs(self.main_header[1], ">4L")
        self.num_nodes = self.node_header[0]
        self.path_nodes = {}
        for i in range(self.num_nodes):
            self.decode_node(i)
        self.entities = []
        x = 0
        start = self.main_header[2]
        entity = namedtuple("entity", "node bank id action res_flag spawn_flag eep pos rot scale")
        vec3f = namedtuple("vec3", "x y z")
        if start:
            while True:
                sig = self.unpack_type_kcs(start + x * 0x2C, ">L")
                if sig == 0x99999999:
                    break
                ent = self.unpack_type_kcs(start + x * 0x2C, ">6BH9f")
                pos, rot, scale = [vec3f._make(ent[3 * i + 7 : 3 * i + 10]) for i in range(3)]
                self.entities.append(entity._make([*ent[:7], pos, rot, scale]))
                x += 1
        self.decode_col()

    def decode_node(self, num: int):
        node = BpyNode(num)
        path_node = self.node_header[1] + (num * 16)
        node.path_node = self.unpack_type_kcs(path_node, ">3L2H")
        node.kirb_node = Kirby_Node(*self.unpack_struct(self.bin_file, node.path_node[0], Kirby_Settings_Node_Unpack))
        node.cam_node = Camera_Node(*self.unpack_struct(self.bin_file, node.path_node[0] + 0x20, Camera_Node_Unpack))
        node.path_footer = self.unpack_type_kcs(node.path_node[1], ">2HfLf2L")
        node.num_connections = node.path_node[3]
        node.node_connections = self.unpack_type_kcs(node.path_node[2], ">%dB" % (0x4 * node.num_connections))
        node.is_loop = node.path_node[4]
        self.path_nodes[num] = node
        node.path_matrix = [
            self.unpack_type_kcs(node.path_footer[3] + 12 * i, ">3f")
            for i in range(node.path_footer[1] + (node.path_footer[0] >> 8))
        ]

    def decode_col(self):
        tri_num = self.col_header[1]
        vert_num = self.col_header[3]
        water_num = self.col_header[14]
        self.triangles = [self.unpack_type_kcs(a * 20 + self.col_header[0], ">10H") for a in range(1, tri_num)]
        self.vertices = [self.unpack_type_kcs(a * 6 + self.col_header[2], ">3h") for a in range(1, vert_num)]
        de_groups = self.col_header[11]
        de_indices = self.col_header[12]
        x = 0
        self.de_tris = {}
        pops = []
        while x + de_groups + 2 < de_indices:
            grp = self.unpack_type_kcs(x + de_groups, ">3H")
            if grp[0] != 0:
                indices = [self.unpack_type_kcs(2 * grp[1] + de_indices + 2 * i, ">H") - 1 for i in range(grp[0])]
                self.de_tris[grp[2]] = [self.triangles[a] for a in indices]
                pops.extend(indices)
            x += 6
        if self.de_tris:
            pops.sort(reverse=True)
            [self.triangles.pop(a) for a in pops]


# unused currently, will raise error
class ObjectBinary(MiscBinary):
    feature = "obj"


# unused currently, will raise error
class ParticleBinary(MiscBinary):
    feature = "particle"


class Kirby_Node(NamedTuple):
    node: int
    enter_enum: int
    stage: tuple[int]
    pad: int
    shade: tuple[int]
    pad2: int
    flags: int
    # these are unused props
    opt1: int
    opt2: int
    opt3: float
    opt4: float
    pad3: float


class Camera_Node(NamedTuple):
    profile: int
    pad: int
    locks: tuple[bool]
    pad2: int
    pan_hi_lo: int
    pan_lo: int
    pan_yaw: int
    pad3: int
    pad4: int
    focus_pos: tuple[float]
    near_clip: float
    far_clip: float
    phi_rot: tuple[float]
    theta_rot: tuple[float]
    radius: tuple[float]
    fov: tuple[float]
    y_offset: tuple[float]
    x_bounds: tuple[float]
    y_bounds: tuple[float]
    z_bounds: tuple[float]
    yaw_bounds: tuple[float]
    pitch_bounds: tuple[float]


# for i/o of node data
class BpyNode:
    def __init__(self, num: int):
        self.index = num

    def cam_imp(self, cam: bpy.types.Camera, scale: float):
        # vol = cam.children[0] # not sure if I want to use this or not
        Null = lambda x, y: x * (x != y)
        kcs_cam = cam.data.KCS_cam
        camera_node = self.cam_node
        kcs_cam.axis_locks = [not lock for lock in camera_node.locks]
        kcs_cam.profile_view = camera_node.profile
        kcs_cam.pan_ahead, kcs_cam.pan_vertical, kcs_cam.pan_below = (
            camera_node.pan_yaw,
            camera_node.pan_hi_lo,
            camera_node.pan_lo,
        )
        kcs_cam.follow_yaw = camera_node.theta_rot
        kcs_cam.follow_radius = camera_node.radius
        kcs_cam.follow_pitch = camera_node.phi_rot
        kcs_cam.cam_y_offset = camera_node.y_offset
        kcs_cam.fov = camera_node.fov
        kcs_cam.clip_planes = (camera_node.near_clip, camera_node.far_clip)
        kcs_cam.focus_location = camera_node.focus_pos
        kcs_cam.cam_bounds_pitch = camera_node.pitch_bounds
        kcs_cam.cam_bounds_yaw = camera_node.yaw_bounds
        kcs_cam.cam_bounds_x = camera_node.x_bounds
        kcs_cam.cam_bounds_y = camera_node.y_bounds
        kcs_cam.cam_bounds_z = camera_node.z_bounds
        x, y, z = (
            (Null(camera_node.x_bounds[0], 9999) + Null(camera_node.x_bounds[1], -9999)) / (2 * scale),
            (Null(camera_node.y_bounds[0], 9999) + Null(camera_node.y_bounds[1], -9999)) / (2 * scale),
            (Null(camera_node.z_bounds[0], 9999) + Null(camera_node.z_bounds[1], -9999)) / (2 * scale),
        )
        cam.location = Vector((x, y, z)) - cam.parent.location
        # if all(kcs_cam.axis_locks):
        # bpy.data.objects.remove(vol)
        # else:
        # vol.scale = (x, z, y)

    def path_imp(self, path: bpy.types.Object, scale: float):
        kcs_node = path.data.KCS_node
        kcs_node.node_num = self.index
        if self.num_connections == 1:
            kcs_node.next_node = self.node_connections[2]
            kcs_node.prev_node = self.node_connections[2]
            kcs_node.lock_backward = self.node_connections[0] != 0
            kcs_node.lock_forward = self.node_connections[3] == 0
        elif self.num_connections == 2:
            kcs_node.prev_node = self.node_connections[2]
            kcs_node.next_node = self.node_connections[6]
            kcs_node.lock_backward = self.node_connections[0] != 0
            kcs_node.lock_forward = self.node_connections[4] == 0
        num_pts = self.path_footer[1]
        path.data.splines.remove(path.data.splines[0])
        spline = path.data.splines.new("POLY")
        spline.points.add(num_pts - 1)
        # if there is curl, the first and last points become "handles" of a sort
        # so the coord points become the middle ones
        path_coords = self.path_matrix if not self.path_footer[0] & 0x200 else self.path_matrix[1:-1]
        first = Vector(path_coords[0])
        print(path_coords)
        path.location = (transform_mtx_blender_to_n64().inverted() @ (Vector(first) / scale).to_4d()).xyz
        for path_pt, spline_pt in zip(path_coords, spline.points):
            shifted_pt = (Vector(path_pt) - first) / scale
            spline_pt.co = transform_mtx_blender_to_n64().inverted() @ Vector(shifted_pt).to_4d()
        # warps
        # shade = self.kirb_node[6:10]  # not implemented yet
        # warp = self.kirb_node[2:6]
        # flag values to enums
        Locations = {
            0: "walk start",
            1: "walk end",
            2: "appear start",
            3: "appear end",
        }
        Actions = {
            0: "walk",
            1: "stand",
            2: "jump up",
            3: "jump forward",
            # 4 is unk
            5: "climb wall up",
            6: "climb wall down",
            7: "climb rope up",
            8: "climb rope down",
            9: "walking (unk)",
            10: "jumping (unk)",
            11: "fall from air",
        }
        # kcs_node.entrance_location = Locations.get(self.kirb_node.EnterEnum >> 0xFF)
        # kcs_node.entrance_action = Actions.get(self.kirb_node.EnterEnum & 0xFF)
        # kcs_node.stage_dest = warp[0:3]
        kcs_node.warp_node = self.kirb_node.stage[3]
        kcs_node.enable_warp = self.kirb_node.flags & 1


# interim between bpy props and misc blocks, used for importing and exporting
class BpyCollision:
    # given a class full of formatted data, writes
    # data to blender. also gets data from blender
    # for class
    def __init__(self, rt: bpy.types.Object, collection: bpy.types.Collection):
        self.rt = rt  # this is an empty with kcs object type collision
        self.collection = collection

    # creates a KCS_Level class which is used to export C data
    def init_kcs_col_from_bpy(self, scale: float):
        kcs_level = KCS_Level()
        # create duplicate objects to work on
        tempObj, kcs_level.allObjs = duplicateHierarchy(
            self.rt, None, True, 0, include_curves=True, include_cameras=True
        )
        # make root location 0 so that area is centered on root
        root_transform = (transform_mtx_blender_to_n64() @ tempObj.matrix_local) * scale

        # get all child meshes
        def loop_children(obj, kcs_level, transform):
            for child in obj.children:
                if self.is_kcs_col(child):
                    # depending on the type of object, allocate to a different list
                    # curves aka nodes should only be the single node
                    # other objects in hierarchy are ignored
                    if child.type == "CURVE":
                        self.create_node(child, transform @ child.matrix_local, scale, kcs_level)
                        # do not loop over children for paths
                        continue
                    if child.type == "MESH":
                        self.create_col_mesh(child, transform @ child.matrix_local, kcs_level)
                    if child.children:
                        loop_children(child, kcs_level, transform @ child.matrix_local)

        loop_children(tempObj, kcs_level, root_transform)

        # now add the root if it is a mesh
        if tempObj.type == "MESH":
            kcs_level.mesh_data.append(self.create_col_mesh(tempObj, root_transform))
        return kcs_level

    def create_entity(
        self, obj: bpy.types.Object, ent_matrix: Matrix, scale: float, kcs_level: KCS_Level, node_num: int
    ):
        # entities don't need to be rotated to N64 coords
        ent_rotation = ent_matrix.to_euler("XYZ")
        ent_rotation.rotate_axis("X", math.radians(90))
        ent_data = obj.KCS_ent
        kcs_entity = StructContainer(
            (
                node_num,
                ent_data.bank_num,
                ent_data.index_num,
                ent_data.action,
                ent_data.flags,
                ent_data.respawn,
                ent_data.eeprom_data,
                tuple(ent_matrix.translation),
                tuple(ent_rotation),
                tuple(ent_matrix.to_scale() / scale),
            )
        )
        kcs_level.entities.append(kcs_entity)
        return kcs_entity

    def create_node(self, obj: bpy.types.Object, transform: Matrix, scale: float, kcs_level: KCS_Level):
        kcs_node = KCS_Node(obj, transform, scale)
        kcs_level.node_data.append(kcs_node)
        # grab entities
        for child in obj.children:
            if child.type == "EMPTY" and child.KCS_obj.KCS_obj_type == "Entity":
                self.create_entity(child, transform @ child.matrix_local, scale, kcs_level, obj.data.KCS_node.node_num)
        return kcs_node

    def create_col_mesh(self, obj: bpy.types.Object, transform: Matrix, kcs_level: KCS_Level):
        # generate mesh data and store in parent
        kcs_mesh = KCS_Mesh(obj)
        vertices, triangles = kcs_mesh.calc_mesh_data(transform, len(kcs_level.vertices), kcs_level.normals)
        kcs_level.vertices.extend(vertices)
        kcs_level.triangles.extend(triangles)
        kcs_level.mesh_data.append(kcs_mesh)
        return kcs_mesh

    def is_kcs_col(self, obj: bpy.types.Object):
        if obj.type == "CURVE":
            return True
        if obj.type == "MESH":
            return obj.KCS_mesh.mesh_type == "Collision"
        if obj.type == "EMPTY":
            return obj.KCS_obj.KCS_obj_type == "Collision" or obj.KCS_obj.KCS_obj_type == "Entity"

    def cleanup_collision(self, kcs_level: KCS_Level):
        cleanupDuplicatedObjects(kcs_level.allObjs)
        self.rt.select_set(True)
        bpy.context.view_layer.objects.active = self.rt

    def write_bpy_col(self, cls: Union[MiscBinary, MiscText], scene: bpy.types.Scene, scale: float):
        # start by formatting tri/vert data
        collection = self.rt.users_collection[0]
        main = self.create_pydata(cls, cls.triangles, scale)
        dynamic = {}
        for geo, dyn in cls.de_tris.items():
            dynamic[geo] = self.create_pydata(cls, dyn, scale)
            # make objs but no parenting
            dyn_mesh = make_mesh_data("kcd_dyn_mesh", dynamic[geo][0:3])
            dyn_obj = make_mesh_obj("kcs dyn obj", dyn_mesh, collection)
            self.write_mats(dyn_obj, dynamic[geo][3])
            parentObject(self.rt, dyn_obj, 0)
            dyn_obj.rotation_euler = rotate_quat_n64_to_blender(dyn_obj.rotation_quaternion).to_euler("XYZ")
            dyn_obj.KCS_mesh.mesh_type = "Collision"
            dyn_obj.KCS_mesh.col_mesh_type = "Breakable"
        # make objs and link
        main_mesh = make_mesh_data("kcs level mesh", main[0:3])
        main_obj = make_mesh_obj("kcs level obj col", main_mesh, collection)
        parentObject(self.rt, main_obj, 0)  # get col rt from rt
        apply_rotation_n64_to_bpy(main_obj)
        main_obj.KCS_mesh.mesh_type = "Collision"
        self.write_mats(main_obj, main[3])
        # format node data
        for num, node in cls.path_nodes.items():
            add_node(self.rt, collection)  # use my own operator so default settings are made
            path = self.rt.children[-1]
            # paths cannot have rotations applied
            path.rotation_euler = rotate_quat_n64_to_blender(path.rotation_quaternion).to_euler("XYZ")
            cam = path.children[0]
            node.path_imp(path, scale)
            node.cam_imp(cam, scale)
            node.bpy_path = path
        # update view layer so that paths have accurate positions
        bpy.context.view_layer.update()
        # write entities
        for e in cls.entities:
            o = make_empty("KCS entity", "ARROWS", collection)
            o.KCS_obj.KCS_obj_type = "Entity"
            ent = o.KCS_ent
            path = cls.path_nodes[e.node].bpy_path
            parentObject(path, o, 1)  # parent to node, but remove transform
            rot = (e.rot[0], e.rot[1], e.rot[2])  # only rotate root since tree will inherit transform
            o.rotation_euler = rot
            loc = Vector(e.pos) / scale
            # I add because I already have the parent inverse transform applied to the location
            # because these are empties I cannot apply the transform because it has no data to apply to
            o.location += Vector([loc[0], loc[1], loc[2]])
            o.scale = e.scale

            ent.bank_num = e.bank
            ent.index_num = e.id
            ent.action = e.action
            ent.flags = e.spawn_flag
            ent.respawn = e.res_flag
            ent.eeprom_data = e.eep

    def scale_verts(self, verts: tuple, scale: float):
        scaled = []
        for v in verts:
            scaled.append([a / scale for a in v])
        return scaled

    # make (verts,[],tris,mat_dat) properly formated given tri list
    def create_pydata(self, cls: Union[MiscBinary, MiscText], tris: list[tuple], scale: float):
        verts = []
        triangles = []
        ind = set()
        mat_dat = []
        for i, t in enumerate(tris):
            tri = []
            for j, a in enumerate(t[0:3]):
                if a - 1 not in ind:
                    ind.add(a - 1)
                    tri.append(len(verts))
                    verts.append(cls.vertices[a - 1])
                else:
                    tri.append(verts.index(cls.vertices[a - 1]))
            mat_dat.append(t)
            triangles.append(tri)
        return (self.scale_verts(verts, scale), (), triangles, mat_dat)

    def write_mats(self, obj: bpy.types.Object, kcs_triangles: tuple):
        def hash_to_color_reg(value, shift):
            return ((value >> 16 * shift) & 0xFFFF) / 0xFFFF

        mat_dict = dict()
        for polygon, kcs_tri in zip(obj.data.polygons, kcs_triangles):
            if kcs_tri[9] == 8:
                warp = kcs_tri[5]
            else:
                warp = 0
            mat = (kcs_tri[4], kcs_tri[9], kcs_tri[8], warp)
            if mat not in mat_dict:
                material = bpy.data.materials.new("kcs mat")
                material.KCS_col.norm_type = kcs_tri[4]
                material.KCS_col.col_type = kcs_tri[9]
                material.KCS_col.col_param = kcs_tri[8]
                material.KCS_col.warp_num = warp
                # set display settings to make it easy to see
                color = hash(mat)
                material.diffuse_color = (
                    hash_to_color_reg(color, 0),
                    hash_to_color_reg(color, 1),
                    hash_to_color_reg(color, 2),
                    1,
                )
                # only backface culling is an option
                if kcs_tri[4] & 2 == 0:
                    material.use_backface_culling = True
                mat_dict[mat] = len(obj.data.materials)
                obj.data.materials.append(material)
            polygon.material_index = mat_dict[mat]


# The entire export, says level but could be a full misc block or just a collision block
class KCS_Level(KCS_BinWrite):
    def __init__(self):
        self.ptrManager = PointerManager()
        self.symbol_init()
        # child classes
        self.mesh_data = []
        self.node_data = []
        self.entities = []
        # raw data
        self.collision_header = None
        self.vertices = [(0x270F, 0x270F, 0x270F)]
        self.triangles = []
        self.normals = [(-1.0, -2.0, -3.0, -4.0)]
        self.tri_cells = []
        self.norm_cells = []
        self.norm_root = -1
        self.dyn_geo_groups = []
        self.dyn_geo_indices = []
        self.water_boxes = []
        self.water_normals = []
        # node data
        self.node_header = None
        self.node_traversals = []
        self.node_distances = []

    def process_meshes_and_nodes(self):
        self.create_binary_space_partition()
        self.create_collision_header()
        self.create_node_relations()

        if self.node_data:
            self.node_header = StructContainer(
                (
                    len(self.node_data),
                    self.pointer_truty(self.node_data[0].path_header),
                    self.pointer_truty(self.node_traversals),
                    self.pointer_truty(self.node_distances),
                )
            )
        self.level_header = StructContainer(
            (
                self.pointer_truty(self.collision_header, cast="struct CollisionHeader *"),
                self.pointer_truty(self.node_header, cast="struct NodeHeader *"),
                self.pointer_truty(self.entities, cast="struct Entity *"),
            )
        )

    def create_collision_header(self):
        if not self.vertices or not self.triangles or not self.normals:
            return
        self.collision_header = StructContainer(
            (
                self.pointer_truty(self.triangles),
                len(self.triangles),
                self.pointer_truty(self.vertices),
                len(self.vertices),
                self.pointer_truty(self.normals),
                len(self.normals),
                self.pointer_truty(self.tri_cells),
                len(self.tri_cells),
                self.pointer_truty(self.norm_cells),
                len(self.norm_cells),
                self.norm_root,
                self.pointer_truty(self.dyn_geo_groups),
                self.pointer_truty(self.dyn_geo_indices),
                self.pointer_truty(self.water_boxes),
                len(self.water_boxes),
                self.pointer_truty(self.water_normals),
                len(self.water_normals),
            )
        )

    # a BSP is used for collision triangles
    # BSP uses normal planes to rough in hits, then iterates over
    # a list of triangles with that normal to do mesh detection
    def create_binary_space_partition(self):
        if not self.triangles:
            return
        # each cell will have a left and right child.
        # a left child means the children are in front this plane
        # a right child means they're behind the plane
        # intersections become both left and right children
        # each cell consists of a list of triangles, called a tri cell
        # the optimal root(?) is a triangle with the min right children

        # method is simple, starting at the root, find tris in the left/right pool
        # add those tris to the cell attributes pools
        # and make the tris of that norm into a cell
        # then for each pool, pick a norm of one tri in that pool
        # this becomes the left/right child of the last normal
        # repeat the steps, but with the tris in the cell removed from the pool
        def create_norm_pool(self, tri_pool, parent_cell=None):
            # deal with NULL case
            if not tri_pool:
                return 0
            # just pick a random normal
            norm = tri_pool[-1].normal
            kcs_cell = KCS_Cell(norm, parent=parent_cell)
            tri_pool = kcs_cell.create_tri_cell(tri_pool)
            for tri in tri_pool:
                in_front = tri.direction_towards_normal(self.vertices, norm)
                if in_front or in_front is None:
                    kcs_cell.left_children.append(tri)
                if not in_front:
                    kcs_cell.right_children.append(tri)
            if kcs_cell.left_children:
                child_cell = create_norm_pool(self, kcs_cell.left_children, kcs_cell)
                kcs_cell.left = child_cell
            if kcs_cell.right_children:
                child_cell = create_norm_pool(self, kcs_cell.right_children, kcs_cell)
                kcs_cell.right = child_cell
            return kcs_cell

        kcs_cell_root = create_norm_pool(self, self.triangles)

        # create list of cells
        def find_child(seq, cell):
            if cell.left != 0:
                find_child(seq, cell.left)
            if cell.right != 0:
                find_child(seq, cell.right)
            seq.append(cell)

        # create tri cells as list, add data to norm cells
        # insert pads so 0 index can be interpreted as NULL
        self.norm_cells.append(KCS_Cell(0, 1, 2, 3))
        find_child(self.norm_cells, kcs_cell_root)
        self.tri_cells.append(0x8192)
        self.triangles.insert(0, KCS_Triangle(destructable_index=5, particle_index=6))
        tri_indices = 1
        for cell in self.norm_cells[1:]:
            # mark the end of each tri cell with msb
            tri_cell = [self.triangles.index(tri) for tri in cell.triangle_cell]
            tri_cell[-1] = tri_cell[-1] | 0x8000
            self.tri_cells.extend(tri_cell)
            if cell.left:
                cell.left = self.norm_cells.index(cell.left)
            if cell.right:
                cell.right = self.norm_cells.index(cell.right)
            cell.tri_index = tri_indices
            tri_indices += len(cell.triangle_cell)
            cell.normal = self.normals.index(cell.normal)
        self.norm_root = self.norm_cells.index(kcs_cell_root)

    @staticmethod
    def walk_node_backwards(node_data, kcs_node: KCS_Node, target: int, distance: float, visited_nodes: set = None):
        if not visited_nodes:
            visited_nodes = set()
        if not kcs_node or kcs_node.node.lock_backward:
            return (0, 9999.0)
        if kcs_node.node.prev_node != target and not kcs_node.node.lock_backward:
            # prevent loops
            if kcs_node.node.prev_node not in visited_nodes:
                visited_nodes.add(kcs_node.node.prev_node)
                return KCS_Level.walk_node_backwards(
                    node_data,
                    node_data.get(kcs_node.node.prev_node, None),
                    target,
                    distance + kcs_node.node_length,
                    visited_nodes,
                )
            else:
                print(f"node loop detected, see path{visited_nodes}")
                return (0, 9999.0)
        if kcs_node.node.prev_node == target:
            return (0x80, distance)

    @staticmethod
    def walk_node_forwards(node_data, kcs_node: KCS_Node, target: int, distance: float, visited_nodes: set = None):
        if not visited_nodes:
            visited_nodes = set()
        if not kcs_node or kcs_node.node.lock_forward:
            return (0, 9999.0)
        if kcs_node.node.next_node != target and not kcs_node.node.lock_forward:
            # prevent loops
            if kcs_node.node.next_node not in visited_nodes:
                visited_nodes.add(kcs_node.node.next_node)
                return KCS_Level.walk_node_forwards(
                    node_data,
                    node_data.get(kcs_node.node.next_node, None),
                    target,
                    distance + kcs_node.node_length,
                    visited_nodes,
                )
            else:
                print(f"node loop detected, see path{visited_nodes}")
                return (0, 9999.0)
        if kcs_node.node.next_node == target:
            return (0, distance + kcs_node.node_length)

    def create_node_relations(self):
        # sort nodes by node number
        self.node_data = sorted(self.node_data, key=lambda x: x.node_num)
        node_dict = {node.node_num: node for node in self.node_data}
        # node relations show the distance it takes to get from each node to another node
        # relation index can therefore be found by using the binomial coefficient of (n - 1, k)

        # I need ordering so I can't use a set
        def app_unique_list(seq, value):
            if value in seq:
                return seq.index(value)
            seq.append(value)
            return len(seq) - 1

        self.node_distances.append(9999.0)
        print(self.node_data)
        for node in self.node_data:
            for j, other in enumerate(self.node_data):
                if other is node:
                    self.node_traversals.append(0)
                # travel across nodes starting at "node" until "other" is found
                # if it is not connected, then use 0 as NULL connection
                direction, distance = (
                    res_forward
                    if (res_forward := KCS_Level.walk_node_forwards(node_dict, node, j, 0))[1] != 9999.0
                    else KCS_Level.walk_node_backwards(node_dict, node, j, 0)
                )
                self.node_traversals.append(direction + app_unique_list(self.node_distances, distance))

    # this should try to export in the same order as a default level.c file
    # though I will not explicitly add padding like the OG
    def to_c(self):
        # export data
        col_data = KCS_Cdata()
        col_data.write(level_block_includes)
        # level header
        if self.level_header:
            self.write_dict_struct(self.level_header, LevelHeader, col_data, "LevelHeader", "LvlHeader", static=True)
        # collision data
        self.write_arr(
            col_data,
            "s16",
            f"Vertices",
            self.vertices,
            self.format_arr,
            length=len(self.vertices),
            ampersand="",
            index="[0]",
            static=True,
        )
        # triangles, each class has its own export func
        self.write_class_arr(
            col_data,
            self.triangles,
            "CollisionTriangle",
            "Triangles",
            length=len(self.triangles),
            ampersand="",
            static=True,
        )
        self.write_arr(
            col_data,
            "struct Normal",
            "Normals",
            self.normals,
            self.format_arr,
            length=len(self.normals),
            outer_only=1,
            ampersand="",
            static=True,
        )
        self.write_arr(
            col_data,
            "u16",
            "Tri_Cells",
            self.tri_cells,
            self.format_arr,
            length=len(self.tri_cells),
            ampersand="",
            static=True,
        )
        self.write_class_arr(
            col_data,
            self.norm_cells,
            "NormalGroup",
            "Norm_Cells",
            length=len(self.norm_cells),
            ampersand="",
            static=True,
        )
        # norml cells
        # dyn geo groups
        # dyn geo indices
        # water data
        # water normals
        if self.collision_header:
            self.write_dict_struct(
                self.collision_header, CollisionHeader, col_data, "CollisionHeader", "Col_Header", static=True
            )
        # node data, this is done to preserve ordering as the original files are done
        node_c_data = (
            path_data := KCS_Cdata(),
            kirb_data := KCS_Cdata(),
            connector_data := KCS_Cdata(),
            traversal_data := KCS_Cdata(),  # this isn't exported per node
            header_data := KCS_Cdata(),
        )
        for node in self.node_data:
            [aggr.append(dat) for aggr, dat in zip(node_c_data, node.to_c())]
        # add in traversal data
        print(self.node_traversals)
        self.write_arr(
            traversal_data,
            "u8",
            f"NodeTraversals",
            self.node_traversals,
            self.format_arr,
            length=len(self.node_traversals),
            static=True,
        )
        self.write_arr(
            traversal_data,
            "f32",
            f"NodeDistances",
            self.node_distances,
            self.format_arr,
            length=len(self.node_distances),
            static=True,
        )
        [col_data.append(dat) for dat in node_c_data]
        # node header
        if self.node_header:
            self.write_dict_struct(self.node_header, NodeHeader, col_data, "NodeHeader", "NodeHdr", static=True)

        # entities
        self.write_dict_struct_array(
            self.entities, EntityStruct, col_data, "Entity", f"Entities", ampersand="", static=True
        )
        if self.entities:
            col_data.write("u32 ent_term = ARR_TERMINATOR;")
        # replace plcaeholder pointers in file with real symbols
        self.resolve_ptrs_c(col_data)
        return col_data


# One mesh from bpy point of view
class KCS_Mesh(KCS_BinWrite):
    def __init__(self, obj: bpy.types.Object):
        self.symbol_init()
        self.mesh = obj

    def calc_vertices(self, transform: Matrix, coords: Vector):
        # le tuple comprehension
        return (*(int(vert) for vert in transform @ coords),)

    def calc_mesh_data(self, transform: Matrix, vertex_offset: int, normals: list[float]):
        obj = self.mesh
        obj.data.calc_loop_triangles()
        triangles = []
        vertices = []
        for face in obj.data.loop_triangles:
            material = obj.material_slots[face.material_index].material

            v1 = (x1, y1, z1) = self.calc_vertices(transform, obj.data.vertices[face.vertices[0]].co)
            v2 = (x2, y2, z2) = self.calc_vertices(transform, obj.data.vertices[face.vertices[1]].co)
            v3 = (x3, y3, z3) = self.calc_vertices(transform, obj.data.vertices[face.vertices[2]].co)

            nx = (y2 - y1) * (z3 - z2) - (z2 - z1) * (y3 - y2) * 1.0
            ny = (z2 - z1) * (x3 - x2) - (x2 - x1) * (z3 - z2) * 1.0
            nz = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2) * 1.0
            # normalize
            magnitude = math.sqrt(nx * nx + ny * ny + nz * nz)
            if magnitude <= 0:
                print("Ignore denormalized triangle.")
                continue
            nx = nx / magnitude
            ny = ny / magnitude
            nz = nz / magnitude
            offset = -(x1 * nx + y1 * ny + z1 * nz)
            vert_index = len(vertices) + vertex_offset
            vertices.extend((v1, v2, v3))
            normal = (nx, ny, nz, offset)
            if normal not in normals:
                normals.append(normal)
            triangles.append(
                KCS_Triangle(
                    (vert_index, vert_index + 1, vert_index + 2),
                    *material.KCS_col.params,
                    normals.index(normal),
                    normal,
                )
            )
        return vertices, triangles


# One triangle
@dataclass
class KCS_Triangle(KCS_BinWrite):
    vertices: tuple[int] = (0, 1, 2)  # indices into vert array
    norm_type: int = 4
    col_type: int = 9
    col_param: int = 8
    stop_flag: int = 7
    normal_index: int = 3
    normal: tuple[float] = (1, 2, 3, 4)
    destructable_index: int = 0
    particle_index: int = 0

    def dot_product(self, vector_1, vector_2):
        return sum(a * b for a, b in zip(vector_1, vector_2))

    def direction_towards_normal(self, verts: list[int], normal: tuple[float]):
        vert_coords = [verts[v] for v in self.vertices]
        # solve the plane equation for the verts in tri
        in_front = [None, None, None]
        for i, vertex in enumerate(vert_coords):
            plane_eq = self.dot_product(vertex, normal[:-1]) + normal[-1]
            # if less than 1 unit away, count as in front
            if plane_eq > 0.5:
                in_front[i] = True
                continue
            if plane_eq < -0.5:
                in_front[i] = False
        if all(in_front):
            return True
        if in_front == [False, False, False]:
            return False
        return None  # intersection

    def to_c(self, file: KCS_Cdata):
        args = (
            self.normal_index,
            self.norm_type,
            self.destructable_index,
            self.particle_index,
            1 if self.col_type == 8 else 0,
            self.col_param,
            self.col_type,
        )
        args = f"{{{', '.join(hex(v) for v in self.vertices)}}}, {', '.join(str(a) for a in args)}"
        file.write(f"\t{{{args}}},\n")


# a cell for sorting BSP
@dataclass
class KCS_Cell:
    normal: tuple
    left: KCS_Cell = 0
    right: KCS_Cell = 0
    tri_index: int = 0
    parent: KCS_Cell = None
    left_children: list[tuple] = field(default_factory=list)
    right_children: list[tuple] = field(default_factory=list)
    triangle_cell: list[KCS_Triangle] = field(default_factory=list)

    def create_tri_cell(self, triangles: list[KCS_Triangle]):
        leftovers = []
        for tri in triangles:
            if tri.normal == self.normal:
                self.triangle_cell.append(tri)
            else:
                leftovers.append(tri)
        return leftovers

    def to_c(self, file: KCS_Cdata):
        args = (self.normal, self.left, self.right, self.tri_index)
        file.write(f"\t{{{', '.join([str(a) for a in args])}}},\n")


# One node from bpy point of view
class KCS_Node(KCS_BinWrite):
    def __init__(self, path_obj: bpy.types.Object, transform: Matrix, scale: float):
        self.symbol_init()
        self.node = path_obj.data.KCS_node
        self.node_num = self.node.node_num
        for child in path_obj.children:
            if child.type == "CAMERA":
                self.init_camera(child)
                break
        else:
            PluginError(f"no camera object detected in node {path_obj}")
        self.init_path(path_obj, transform, scale)

    def init_camera(self, camera_obj: bpy.types.Object):
        for child in camera_obj.children:
            if child.type == "EMPTY":
                camera_volume = child
        cam_node = camera_obj.data.KCS_cam
        # init props here
        self.camera_node = StructContainer(
            (
                cam_node.profile_view,
                0xA,
                *cam_node.axis_locks,
                0,
                not cam_node.pan_vertical,
                not cam_node.pan_below,
                cam_node.pan_ahead,
                0,
                64,
                *cam_node.focus_location,
                *cam_node.clip_planes,
                cam_node.follow_pitch,  # radius scale in %
                cam_node.follow_yaw,
                cam_node.follow_radius,
                cam_node.fov,  # FOV
                cam_node.cam_y_offset,
                cam_node.cam_bounds_x,
                cam_node.cam_bounds_y,
                cam_node.cam_bounds_z,
                cam_node.cam_bounds_yaw,
                cam_node.cam_bounds_pitch,
            )
        )
        # if there is a volume, use that for bounds
        # though for now, it is not incorporated

    def init_path(self, path_obj: bpy.types.Object, transform: Matrix, scale: float):
        path_dat = self.node
        self.kirby_node = StructContainer(
            (
                path_dat.node_num << 8,
                path_dat.entrance_int,
                (*path_dat.stage_dest.stage, path_dat.warp_node),
                0,  # pad
                (0, 0, 0),  # node shading
                0,  # pad
                0x20 + path_dat.enable_warp,  # idk what 0x20 reps
                0,  # following are unused? or maybe hyper specific
                0,
                0.0,
                0.0,
                0.0,
            )
        )
        self.node_connector = (
            (
                2 * int(path_dat.lock_backward),
                0,
                path_dat.prev_node,
                2 * int(not path_dat.lock_forward),
            ),
            (
                2 * int(not path_dat.lock_forward),
                0,
                path_dat.next_node,
                0,
            ),
        )
        # if there are no splines in this obj, then raise error
        spline = path_obj.data.splines[0]
        # I need to set W to 1 so translation is applied during transform, but normal curves
        # use W for twist or something, so I need to override that, forcing this to be ugly
        self.path_matrix = []
        for point in spline.points:
            self.path_matrix.append(tuple(apply_transform_spline_pt(transform, point.co)))
        # path relative coords are basis invariant, no transform needed
        spline_length = spline.calc_length()
        first_point = spline.points[0].co
        self.path_bounds = (*((point.co - first_point).length / spline_length for point in spline.points),)
        self.node_length = spline_length * scale / 10
        self.path_footer = StructContainer(
            (
                0,  # has path curl, not implemented
                len(self.path_matrix),
                0,  # force, not implemented
                self.pointer_truty(self.path_matrix),
                self.node_length,
                self.pointer_truty(self.path_bounds),
                0,  # pointer to path curl, not implemented
            )
        )
        self.path_header = StructContainer(
            (
                self.pointer_truty(self.kirby_node),
                self.pointer_truty(self.path_footer),
                self.pointer_truty(self.node_connector),
                2,  # num connections, rework later
                0,  # self connected, rework later
            )
        )

    # write node data, in same order as original file, so multiple data objects
    # are used to preserve the ordering
    def to_c(self):
        # path data
        path_data = KCS_Cdata()
        self.write_arr(
            path_data,
            "f32",
            f"PathMatrix_{self.node_num}",
            self.path_matrix,
            self.format_arr,
            length=len(self.path_matrix),
            ampersand="",
            index="[0]",
            static=True,
        )
        self.write_arr(
            path_data,
            "f32",
            f"PathBounds_{self.node_num}",
            self.path_bounds,
            self.format_arr,
            length=len(self.path_bounds),
            ampersand="",
            static=True,
        )
        self.write_dict_struct(
            self.path_footer, Path_Footer, path_data, "PathNodeFooter", f"PathFooter_{self.node_num}", static=True
        )
        # kirb data
        kirb_data = KCS_Cdata()
        self.write_dict_struct(
            self.kirby_node, Kirby_Settings_Node, kirb_data, "KirbyNode", f"KirbyNode_{self.node_num}", static=True
        )
        self.write_dict_struct(
            self.camera_node, Camera_Node_Export, kirb_data, "CameraNode", f"CamNode_{self.node_num}", static=True
        )
        # connectors
        connector_data = KCS_Cdata()
        self.write_arr(
            connector_data,
            "struct Node_Connectors",
            f"NodeConnector_{self.node_num}",
            self.node_connector,
            self.format_arr,
            length=len(self.node_connector),
            outer_only=1,
            ampersand="",
            static=True,
        )
        # path headers
        header_data = KCS_Cdata()
        self.write_dict_struct(
            self.path_header, PathHeader, header_data, "PathNodeHeader", f"PathHeader_{self.node_num}", static=True
        )
        return (path_data, kirb_data, connector_data, KCS_Cdata(), header_data)


# for doing calcs during UI updates
class KCS_Node_Lite:
    def __init__(self, node: bpy.types.Object, scale: length):
        self.node = node.data.KCS_node
        # length scaling here is really just a guess
        self.node_length = node.data.splines[0].calc_length() * scale / 4


# ------------------------------------------------------------------------
#    Helper Functions
# ------------------------------------------------------------------------


def apply_transform_spline_pt(transform: Matrix, point: Vector):
    point[3] = 1.0
    return (transform @ point).xyz


# convert FOV to mm sensor/(2*tan(fov/2))
def calc_focal_from_fov(fov: float, sensor_size: int):
    return sensor_size / (2 * math.tan(math.radians(fov / 2)))


def get_node_distance(target: int, root: bpy.types.Object, scale: float):
    node_data = {
        child.data.KCS_node.node_num: KCS_Node_Lite(child, scale) for child in root.children if child.type == "CURVE"
    }
    root_node = node_data.get(root.KCS_obj.root_node, None)
    if not root_node:
        print(f"could not find root node selected in {root} children")
    # trivial case
    if root.KCS_obj.root_node == target:
        return root_node, 0
    target_distance = (
        res_forward
        if (res_forward := KCS_Level.walk_node_forwards(node_data, root_node, target, 0))[1] != 9999.0
        else KCS_Level.walk_node_backwards(node_data, root_node, target, 0)
    )

    return None if target_distance[1] == 9999.0 else (node_data.get(target), target_distance[1])


# ------------------------------------------------------------------------
#    Blender UI Callbacks/Functions
# ------------------------------------------------------------------------


def update_camera_data(cam_prop, context: bpy.types.Context):
    # context checks
    camera = context.object
    if not camera:
        print(f"camera {camera} not found during data update")
        return
    node = camera.parent
    if not node or node.type != "CURVE":
        print(f"node {node} not found during data update for camera {camera}")
        return
    root = node.parent
    if root.type != "EMPTY" and root.ObjProp.KCS_obj_type != "Collision":
        print("could not find node root object")
        return
    node_num = node.data.KCS_node.node_num
    scale = context.scene.KCS_scene.scale
    node_distance = get_node_distance(node_num, root, scale)
    if not node_distance:
        print("node is not connected to root node")
        return
    # clear out previous animations
    remove_all_animation(camera)
    remove_all_animation(camera.data)

    frame_start = int(node_distance[1])
    resolve_time = int(node_distance[0].node_length)
    set_camera_data(camera, node.data.KCS_node, frame_start=frame_start, resolve_time=resolve_time)
    set_node_data(node, camera)


# operators disrupt the viewport(?) so this will only update if you click button
def set_camera_pathing(
    camera: bpy.types.Object, node: bpy.types.Object, frame_start: int = 120, resolve_time: int = 120
):
    with bpy.context.temp_override(object=camera):
        update_camera_data(camera.data.KCS_cam, bpy.context)
    set_path_follow(camera, node, frame_start=frame_start, resolve_time=resolve_time)
    swap_active_camera(camera, frame_start)


# set defaults back so users don't break nodes for themselves
def set_node_data(node: bpy.types.Object, camera: bpy.types.Object):
    node.data.use_radius = False
    node.data.dimensions = "2D"
    node.data.use_path_clamp = True
    node.data.splines[0].use_cyclic_u = False
    # set origin to be first point
    bpy.context.scene.cursor.location = apply_transform_spline_pt(node.matrix_local, node.data.splines[0].points[0].co)
    with bpy.context.temp_override(object=node, active_object=node):
        bpy.ops.object.origin_set(type="ORIGIN_CURSOR", center="MEDIAN")
    camera.matrix_parent_inverse = Matrix()


def set_camera_data(camera: bpy.types.Object, kcs_node: KCS_Node, frame_start: int = 0, resolve_time: int = 120):
    node_num = kcs_node.node_num
    kcs_cam = camera.data.KCS_cam
    # vertical FOV
    camera.data.sensor_fit = "VERTICAL"
    camera.data.sensor_width = 75
    camera.data.sensor_height = 43
    camera.data.passepartout_alpha = 0.9
    camera.data.show_composition_center = True

    scale = bpy.context.scene.KCS_scene.scale

    anim_over_frames(
        camera.data, "lens", (calc_focal_from_fov(fov, 43) for fov in kcs_cam.fov), resolve_time, frame_start
    )
    y_offset = (
        (y_off - math.cos(math.radians(pitch)) * radius) / scale
        for y_off, pitch, radius in zip(kcs_cam.cam_y_offset, kcs_cam.follow_pitch, kcs_cam.follow_radius)
    )

    anim_over_frames(camera, "location", y_offset, resolve_time, frame_start, index=2)

    # decompose based on sin/cos of theta
    radial_offset = [
        -math.sin(math.radians(pitch)) * radius / scale
        for pitch, radius in zip(kcs_cam.follow_pitch, kcs_cam.follow_radius)
    ]

    anim_over_frames(
        camera,
        "location",
        (math.cos(math.radians(-yaw)) * radius for yaw, radius in zip(kcs_cam.follow_yaw, radial_offset)),
        resolve_time,
        frame_start,
        index=0,
    )
    anim_over_frames(
        camera,
        "location",
        (math.sin(math.radians(yaw)) * radius for yaw, radius in zip(kcs_cam.follow_yaw, radial_offset)),
        resolve_time,
        frame_start,
        index=1,
    )

    anim_over_frames(
        camera,
        "rotation_euler",
        (math.radians(180 - pitch) for pitch in kcs_cam.follow_pitch),
        resolve_time,
        frame_start,
        index=0,
    )
    anim_over_frames(
        camera,
        "rotation_euler",
        (math.radians(yaw - 90) for yaw in kcs_cam.follow_yaw),
        resolve_time,
        frame_start,
        index=2,
    )


# idempotent, so if a follow path already exists this will only attempt to animate it
def set_path_follow(camera: bpy.types.Object, node: bpy.types.Object, frame_start: int = 0, resolve_time: int = 120):
    follow_path = None

    for constraint in camera.constraints:
        if constraint.type == "FOLLOW_PATH":
            follow_path = constraint
            break

    if not follow_path:
        follow_path = camera.constraints.new("FOLLOW_PATH")
        follow_path.up_axis = "UP_Y"
        follow_path.forward_axis = "FORWARD_Y"
        follow_path.use_curve_follow = True
        follow_path.target = node

    # attempt to animate
    with bpy.context.temp_override(constraint=follow_path, object=camera):
        bpy.ops.constraint.followpath_path_animate(constraint=follow_path.name, owner="OBJECT")

    # set path animation variables
    node.data.path_duration = resolve_time
    node.data.use_path_clamp = True

    # animation operator should make fcurve called 'eval_time'
    node_fcurve = find_item_from_iterable(node.data.animation_data.action.fcurves, "data_path", "eval_time")
    if not node_fcurve:
        print("node animation not found")
        return
    # generator should be your first modifier
    generator = find_item_from_iterable(node_fcurve.modifiers, "type", "GENERATOR")
    if not generator:
        print("node action modifier not found")
        return
    generator.poly_order = 1
    generator.coefficients[0] = -frame_start


def swap_active_camera(camera: bpy.types.Object, frame: int):
    former_area = bpy.context.area.type
    bpy.context.area.type = "DOPESHEET_EDITOR"
    camera.select_set(True)
    bpy.context.view_layer.objects.active = camera
    bpy.ops.anim.change_frame(frame=frame)
    bpy.ops.marker.add()
    bpy.ops.marker.camera_bind()
    bpy.ops.anim.change_frame(frame=0)
    bpy.context.area.type = former_area


# ------------------------------------------------------------------------
#    Exorter Functions
# ------------------------------------------------------------------------


def export_col_c(name: str, obj: bpy.types.Object, context: bpy.types.Context):
    scale = context.scene.KCS_scene.scale
    # create writer class using blender data, class should
    # have all context needed for export from obj hierarchy
    bpy_col = BpyCollision(obj, None)
    kcs_level = bpy_col.init_kcs_col_from_bpy(scale)
    bpy_col.cleanup_collision(kcs_level)  # processing of bpy data is done
    # process and export cData from writer class
    kcs_level.process_meshes_and_nodes()
    cData = kcs_level.to_c()
    with open(f"{name}.c", "w") as file:
        file.write(cData.source)
    with open(f"{name}.h", "w") as file:
        file.write(cData.header)


# ------------------------------------------------------------------------
#    Importer
# ------------------------------------------------------------------------


def import_col_bin(bin_file: Path, context: bpy.types.Context, name: str):
    # decode the binary
    with open(bin_file, "rb") as level_settings_bin:
        LS_Block = MiscBinary(level_settings_bin.read())

    # setup the root object and collection
    if context.scene.KCS_scene.use_collections:
        collision_collection = bpy.data.collections.new(name)
        context.scene.collection.children.link(collision_collection)
    else:
        collision_collection = context.scene.collection
    rt = make_empty(name, "PLAIN_AXES", collision_collection)
    rt.KCS_obj.KCS_obj_type = "Collision"

    # write out the binary data to blender
    write = BpyCollision(rt, collision_collection)
    write.write_bpy_col(LS_Block, context.scene, context.scene.KCS_scene.scale)


def add_node(Rt: bpy.types.Object, collection: bpy.types.Collection):
    # Make Node
    PathData = bpy.data.curves.new("KCS Path Node", "CURVE")
    PathData.splines.new("POLY")
    PathData.splines[0].points.add(4)
    for i, s in enumerate(PathData.splines[0].points):
        s.co = (i - 2, 0, 0, 0)
    Node = bpy.data.objects.new("KCS Node", PathData)
    collection.objects.link(Node)
    parentObject(Rt, Node, 0)
    # make camera
    CamDat = bpy.data.cameras.new("KCS Node Cam")
    CamObj = bpy.data.objects.new("KCS Node Cam", CamDat)
    collection.objects.link(CamObj)
    parentObject(Node, CamObj, 0)
    # Make Camera Volume
    # Vol = make_empty("KCS Cam Volume", "CUBE", collection)
    # Vol.KCS_obj.KCS_obj_type = "Camera Volume"
    # parentObject(CamObj, Vol, 0)
    Rt.select_set(True)
