# ------------------------------------------------------------------------
#    Header
# ------------------------------------------------------------------------
from __future__ import annotations

import bpy

import os, struct, math, enum
from functools import lru_cache
from pathlib import Path
from mathutils import Vector, Euler, Matrix
from collections import namedtuple
from dataclasses import dataclass, field
from copy import deepcopy
from re import findall
from typing import BinaryIO, TextIO, Any

from .kcs_anims import import_anim_bin
from .kcs_utils import *
from .kcs_data import (
    geo_block_includes,
    geo_block_header_struct,
    layout_struct,
    texture_scroll_struct,
    ARR_TERMINATOR,
    BI_STOP,
)

from ..utility_importer import *
from ..utility import (
    propertyGroupGetEnums,
    checkUniqueBoneNames,
    duplicateHierarchy,
    cleanupDuplicatedObjects,
    transform_mtx_blender_to_n64,
    gammaInverse,
    yUpToZUp,
    getFMeshName,
    parentObject,
    PluginError,
)
from ..f3d.f3d_bleed import BleedGraphics
from ..f3d.f3d_import import Tile, Texture, Mat, DL, TexBase
from ..f3d.f3d_writer import (
    getInfoDict,
    saveStaticModel,
    TriangleConverterInfo,
)
from ..f3d.f3d_gbi import (
    DLFormat,
    GfxListTag,
    GfxMatWriteMethod,
    GfxFormatter,
    GfxList,
    FModel,
    FMesh,
    FMaterial,
    DPSetTextureImage,
)


# ------------------------------------------------------------------------
#    Classes
# ------------------------------------------------------------------------

# geo data

# import only classes


class Vertices:
    _Vec3 = namedtuple("Vec3", "x y z")
    _UV = namedtuple("UV", "s t")
    _color = namedtuple("rgba", "r g b a")

    def __init__(self):
        self.UVs = []
        self.VCs = []
        self.Pos = []

    def _make(self, v: tuple):
        self.Pos.append(self._Vec3._make(v[0:3]))
        self.UVs.append(self._UV._make(v[4:6]))
        self.VCs.append(self._color._make(v[6:10]))  # holds norms and vcs when importing


# this is the class that holds the actual individual scroll struct and textures
class tx_scroll:
    _scroll = namedtuple("texture_scroll", " ".join([x[1] for x in texture_scroll_struct.values()]))

    def __init__(self, *args: tuple):
        self.scroll = self._scroll._make(*args)


# each texture scroll will start from an array of ptrs, and each ptr will reference
# tex scroll data
class Tex_Scroll(KCS_BinProcess, KCS_BinWrite):
    def extract_dict(self, start, dict):
        a = []
        for k, v in dict.items():
            try:
                if v[3]:
                    a.append(self.unpack_type_kcs(start + k, v[0]))
            except:
                a.append(self.unpack_type_kcs(start + k, v[0]))
        return a

    def __init__(self, scrollPtrs, bin_file, ptr):
        self.scroll_ptrs = scrollPtrs
        self.scrolls = {}
        self.bin_file = bin_file
        self.ptr = ptr
        for p in scrollPtrs:
            if p != ARR_TERMINATOR and p:
                # get struct
                scr = tx_scroll(self.extract_dict(self.seg2phys(p), texture_scroll_struct))
                self.scrolls[p] = scr
                # search for palletes
                if scr.scroll.palettes:
                    start = self.seg2phys(scr.scroll.palettes)
                    self.pal_start = scr.scroll.textures
                    scr.palettes = self.get_bank_index_pairs(start, stop=BI_STOP)
                # search for textures
                if scr.scroll.textures:
                    start = self.seg2phys(scr.scroll.textures)
                    self.tx_start = scr.scroll.textures
                    scr.textures = self.get_bank_index_pairs(start, stop=BI_STOP)


class KCS_Material(Mat):
    # maybe different?
    _base_combiner = (
        # color
        "0",
        "0",
        "0",
        "SHADE",
        # alpha
        "0",
        "0",
        "0",
        "1",
    )

    def __init__(self, layer: int = None, bin_file: BinaryIO = None):
        super().__init__(self, bin_file=bin_file)
        # base geo mode has lighting off?
        # self.GeoClear = ["G_LIGHTING"]

    # while binary, all the KCS images should be pngs
    def load_texture(self, force_new_tex: bool, textures: dict, path: Path, tex: Texture):
        img_path = path / f"bank_{tex.tex_img[0]}" / tex.tex_img[1] / f"image.{tex.eval_texture_format().lower()}.png"
        img_name = f"kcs_png_{tex.tex_img[0]}_{tex.tex_img[1]}"
        image = bpy.data.images.get(str(img_name))
        if not image and img_path.exists():
            image = bpy.data.images.load(filepath=str(img_path))
            image.name = str(img_name)
            return image
        else:
            return image


# used to parse imports with specific kirby information, works on entire layouts
class KCS_F3d(DL):
    def __init__(self, bin_file: BinaryIO, parse_target=DataParser._binary_parsing):
        self.last_layout = None
        self.cur_geo = None
        super().__init__(lastmat=KCS_Material(bin_file=bin_file), parse_target=parse_target)
        self.bin_file = bin_file

    # use tex scroll struct info to get the equivalent dynamic DL, and set the t_scroll flag to true in mat so when getting mats, I can return an array of mats
    def insert_scroll_dyn_dl(self, Geo, layout, scr_num):
        Tex_Scroll = Geo.tex_scrolls[Geo.tex_header[layout.index]]
        scr = Tex_Scroll.scrolls[Tex_Scroll.scroll_ptrs[scr_num]]
        self.last_mat.tx_scr = scr
        flgs = scr.scroll.flags
        # do textures and palettes by taking only the first texture, the rest will have to go into the scroll object
        if flgs & 3:
            Timg = (str(scr.textures[0][0]), str(scr.textures[0][1]))
            Fmt = str(scr.scroll.fmt1)
            Siz = str(scr.scroll.siz1)
            loadtex = Texture(Timg, Fmt, Siz)
            loadtex.scr_tex = scr.textures[:-1]
            self.last_mat.loadtex = loadtex
            # if both textures are present, dyn DL loads tex1 (tile 6)
            # this results in both just being the same as far as my
            # export is concerned, but I will replicate DL bhv
            # if flgs & 3 == 3:
            #     self.last_mat.tex1 = loadtex
            #     self.last_mat.tex1.scr_tex = scr.textures[:-1]
        # if there is both a tex and a palette, then the load TLUT
        # is inside of the dyn DL, otherwise it isn't
        if flgs & 4:
            Timg = (str(scr.palettes[0][0]), str(scr.palettes[0][1]))
            Fmt = "G_IM_FMT_RGBA"
            Siz = "G_IM_SIZ_16b"
            pal_tex = Texture(Timg, Fmt, Siz)
            pal_tex.scr_pal = scr.palettes[:-1]
            if scr.scroll.flags & 3:
                self.last_mat.pal = pal_tex
            else:
                self.last_mat.loadtex = pal_tex
        # set some color registers
        if flgs & 0x400:
            self.last_mat.env = scr.scroll.env_col
        if flgs & 0x800:
            self.last_mat.blend = scr.scroll.blend_col
        if flgs & 0x1000:
            self.last_mat.light_col[1] = scr.scroll.light1_col
        if flgs & 0x2000:
            self.last_mat.light_col[2] = scr.scroll.light2_col
        # prim is sort of special and set with various flags
        if flgs & 0x18:
            self.last_mat.prim = (0, scr.scroll.primLODFrac, scr.scroll.prim_col)
        # texture scale
        if flgs & 0x80:
            self.last_mat.tex_scale = (scr.scroll.xScale, scr.scroll.yScale)

    # recursively parse the display list in order to return a bunch of model data
    def get_data_from_dl(self, geo, layout, last_mat=None):
        self.NewMat = 0
        self.cur_geo = geo
        self.last_layout = layout
        if not last_mat:
            self.last_mat = KCS_Material(bin_file=self.bin_file)
        else:
            self.last_mat = last_mat
        self.init_stream()
        for entry in layout.entries:
            # TODO set render mode preset based on entry pt mark?
            for gfx_list in entry.gfx_lists:
                if gfx_list:
                    self.continue_stream_DL(self.seg2phys(gfx_list))
        return (self.Verts, self.Tris)

    def gsSPBranchList(self, macro: Macro):
        print(macro)
        if seg4_ptr := self.seg2phys(macro.args[0]):
            self.reset_parser(seg4_ptr)
            self.parse_stream([], seg4_ptr)
        else:
            scr_num = (eval(macro.args[0]) & 0xFFFF) // 8
            self.insert_scroll_dyn_dl(self.cur_geo, self.last_layout, scr_num)
        return self._break_parse

    # TODO create some form of indication in the armature that there is a LoD model split
    def gsSPBranchLessZrg(self, macro: Macro):
        if seg4_ptr := self.seg2phys(macro.args[0]):
            self.reset_parser(seg4_ptr)
            self.parse_stream([], seg4_ptr)
        else:
            scr_num = (eval(macro.args[0]) & 0xFFFF) // 8
            self.insert_scroll_dyn_dl(self.cur_geo, self.last_layout, scr_num)
        return self._continue_parse

    def gsSPDisplayListBin(self, macro: Macro):
        seg4_ptr = self.seg2phys(macro.args[2])
        if seg4_ptr >> 24 != 0xE:
            self.reset_parser(seg4_ptr)
            self.parse_stream([], seg4_ptr)
        else:
            scr_num = (eval(macro.args[0]) & 0xFFFF) // 8
            self.insert_scroll_dyn_dl(self.cur_geo, self.last_layout, scr_num)
        return self._continue_parse

    def gsDPSetTextureImage(self, macro: Macro):
        self.NewMat = 1
        tex_img = (str(macro.args[3] >> 16), str(macro.args[3] & 0xFFFF))  # a bank index
        fmt = macro.args[0]
        siz = macro.args[1]
        self.last_mat.loadtex = Texture(tex_img, fmt, siz)
        return self._continue_parse

    # with how kirby likes use clamp and change every primitives tile size for UV mapping instead
    # of working like a normal game, the old formulation has material bloat
    # so instead I'm going to fake out the material and be slightly inaccurate
    def gsDPSetTileSize(self, macro: Macro):
        # self.NewMat = 1 get rid of this
        # heuristic will be if newmat is 0 and this is called, it means clamp shouldn't be used
        tile = self.last_mat.tiles[TexBase.parse_tile_enum(self.f3d_gbi, macro.args[0])]
        if self.NewMat == 0:
            last_tile = self.Mats[-1][1].tiles[TexBase.parse_tile_enum(self.f3d_gbi, macro.args[0])]
            last_tile.Tflags = last_tile.Tflags.replace("2", "0").replace("G_TX_CLAMP", "")
            last_tile.Sflags = last_tile.Sflags.replace("2", "0").replace("G_TX_CLAMP", "")
        tile.Slow = tile.parse_image_frac(macro.args[1])
        tile.Tlow = tile.parse_image_frac(macro.args[2])
        tile.Shigh = tile.parse_image_frac(macro.args[3])
        tile.Thigh = tile.parse_image_frac(macro.args[4])
        return self._continue_parse

    def seg2phys(self, num):
        num = int(num)
        if num >> 24 == 0xE:
            return num
        else:
            return num & 0x00FFFFFF

    # same as parent just deal with UVs being flipped
    def apply_loop_data(self, mat: bpy.Types.Material, mesh: bpy.Types.Mesh, tri, uv_map, v_color, v_alpha):
        tri.material_index = mat
        # Get texture size or assume 32, 32 otherwise
        i = mesh.materials[mat].f3d_mat.tex0.tex
        if not i:
            WH = (32, 32)
        else:
            WH = i.size
        # Set UV data and Vertex Color Data
        for v, l in zip(tri.verts, tri.loops):
            uv = self.UVs[v.index]
            vcol = self.VCs[v.index]
            # scale verts
            l[uv_map].uv = [a * (1 / (32 * b)) if b > 0 else a * 0.001 * 32 for a, b in zip(uv, WH)]
            # flip UVs, otherwise same as above
            # TODO maybe make specific function to deal with this for overrides
            flip = lambda x: x * -1 + 1
            l[uv_map].uv[1] = flip(l[uv_map].uv[1])
            l[v_color] = [*gammaInverse([a / 255 for a in vcol]), 255]
            l[v_alpha] = [vcol[3] / 255 for i in range(4)]

    def apply_f3d_mesh_dat(self, obj: bpy.types.Object, mesh: bpy.types.Mesh, tex_path: Path, cleanup=False):
        self.apply_mesh_data(obj, mesh, 0, tex_path, True)
        # TODO add in cleanup operators here


@dataclass
class EntryPoint(KCS_BinProcess, KCS_BinWrite):
    mark: int  # op code to continue/stop
    gfx_list: int  # ptr to display list

    @property
    def gfx_lists(self):
        return [self.gfx_list]


@dataclass
class EntryDouble(KCS_BinProcess, KCS_BinWrite):
    mark: int  # op code to continue/stop
    gfx_list_1: int  # ptr to display list
    gfx_list_2: int  # ptr to display list

    @property
    def gfx_lists(self):
        return [self.gfx_list_1, self.gfx_list_2]


@dataclass
class DLPair(KCS_BinProcess, KCS_BinWrite):
    gfx_list_1: int  # ptr to display list
    gfx_list_2: int  # ptr to display list
    mark: int = 0  # default to OPA list

    @property
    def gfx_lists(self):
        return [self.gfx_list_1, self.gfx_list_2]


@dataclass
class Layout(KCS_BinProcess, KCS_BinWrite):
    flag: int = 0
    depth: int = 0
    ptr: int = 0
    translation: Vector = (0, 0, 0)
    rotation: Vector = (0, 0, 0)
    scale: Vector = (1.0, 1.0, 1.0)
    index: int = 0
    # contains one of several different types of gfx list data
    entries: list = field(default_factory=list)

    def __post_init__(self):
        self.symbol_init()

    def __hash__(self):
        return id(self)

    @property
    def is_vfx(self):
        return (self.ptr >> 24) == 0x80

    @property
    def has_data(self):
        return self.ptr and (self.ptr >> 24) == 0x04

    @property
    def dat(self):
        return [
            self.flag,
            self.depth,
            self.ptr,
            self.translation,
            self.rotation,
            self.scale,
        ]

    def to_c(self):
        CData = KCS_Cdata()
        self.write_dict_struct(self, layout_struct, CData, "Layout", f"Geo_LY_{self.index}")
        return CData


# fake storage class that mirrors methods of layout
@dataclass
class FauxLayout:
    ptr: int
    # these values will never change
    index: int = 0
    depth: int = 0
    translation: Vector = (0, 0, 0)
    rotation: Vector = (0, 0, 0)
    scale: Vector = (1.0, 1.0, 1.0)
    flag: int = 0
    # contains one of several different types of gfx list data
    entries: list = field(default_factory=list)

    def __hash__(self):
        return id(self)

    def to_c(self):
        return KCS_Cdata()


# fake storage class that mirrors methods of entry point
@dataclass
class FauxEntry:
    gfx_list: int
    mark: int = 0  # default to OPA list

    @property
    def gfx_lists(self):
        return [self.gfx_list]


# takes binary input and makes geo block data
class GeoBinary(KCS_BinProcess):
    _Vec3 = namedtuple("Vec3", "x y z")

    def __init__(self, bin_file: BinaryIO, scale):
        self.bin_file = bin_file
        self.main_header = self.unpack_type_kcs(0, ">8L")
        self.scale = scale

    def decode_geo_block(self):
        self.get_tex_scrolls()
        # extract layout, and entry pts
        self.get_gfx_data(self.main_header[2])
        # get vtx and img refs null terminated arrays
        self.get_refs()
        self.get_anims()

    def get_tex_scrolls(self):
        if self.main_header[1]:
            start = self.main_header[1]
            # get header of POINTERS
            self.tex_header = self.get_referece_list(start, stop=ARR_TERMINATOR)
            self.tex_scrolls = {}
            for ptr in self.tex_header:
                if ptr and ptr != ARR_TERMINATOR:
                    self.tex_scrolls[ptr] = Tex_Scroll(
                        self.get_referece_list(ptr, stop=ARR_TERMINATOR), self.bin_file, ptr
                    )
            # sort scrolls, this makes them export to c in order for matching
            self.tex_scrolls = self.sort_dict(self.tex_scrolls)

    # anims are bank indices
    def get_anims(self):
        num_indices = self.main_header[5]
        start = self.seg2phys(self.main_header[6])
        self.anims = self.get_bank_index_pairs(start, num_indices=num_indices)

    # both types of refs are null terminated lists
    def get_refs(self):
        self.img_refs = self.get_referece_list(self.main_header[3])
        self.vtx_refs = self.get_referece_list(self.main_header[4])

    def get_gfx_data(self, render_mode: int):
        """get gfx data which contains layouts, ptrs to display lists, and higher tier structures
        Vertices end location are defined by the smallest dl ptr, e.g. display list start section
        render mode 0x13 & 0x14 have no layouts, they just point directly to dl data
        """
        render_mode_map = {
            0x13: (self.get_gfx_no_layout, None),  # no layout, just a single DL
            0x14: (self.get_gfx_no_layout, self.decode_entry),  # no layouts, just an entry point
            0x17: (self.get_gfx_and_layouts, None),  # layouts point to DL
            0x18: (self.get_gfx_and_layouts, self.decode_entry),  # layouts point to entry point
            0x1B: (self.get_gfx_and_layouts, self.decode_dl_pair),  # layout points to pair of DLs
            0x1C: (self.get_gfx_and_layouts, self.decode_entry_dbl),  # layout points to entry point with pair of DL
        }
        ly_type_func, decode_func = render_mode_map.get(render_mode)
        ly_type_func(decode_func)

    def get_gfx_no_layout(self, decode_func: callable):
        layout = FauxLayout(self.seg2phys(self.main_header[0]))
        if decode_func:
            decode_func(layout)
        else:
            layout.entries = [FauxEntry(layout.ptr)]  # ptr is singular gfx list
        self.layouts = [layout]

    def get_gfx_and_layouts(self, decode_func: callable):
        self.get_layouts()
        for layout in self.layouts:
            if layout.has_data and decode_func:
                decode_func(layout)
            elif layout.has_data and not decode_func:
                layout.entries = [FauxEntry(layout.ptr)]  # ptr is singular gfx list

    def get_layouts(self):
        self.layouts = [
            self.decode_layout(self.main_header[0] + 0x2C * i, index=i) for i in range(self.main_header[-1] + 1)
        ]
        # env vfx exists
        if self.layouts[-1].is_vfx:
            start = len(self.layouts)
            x = 0
            while True:
                new_ly = self.decode_layout(self.main_header[0] + 0x2C * (start + x), index=(start + x))
                self.layouts.append(new_ly)
                x += 1
                if new_ly.flag & 0x8000:
                    break

    def decode_layout(self, start: int, index=None):
        start = self.seg2phys(start)
        # TODO replace with unpact struct
        LY = self.unpack_type_kcs(start, ">2HL9f")
        v = self._Vec3._make
        return Layout(*LY[0:3], v(LY[3:6]), v(LY[6:9]), v(LY[9:12]), index=index)

    def decode_dl_pair(self, ly: Layout):
        ly.entries = [DLPair(*self.unpack_type_kcs(self.seg2phys(ly.ptr), ">2L"))]
        return

    def decode_entry_dbl(self, ly: Layout):
        x = 0
        start = self.seg2phys(ly.ptr)
        while True:
            entry = EntryDouble(*self.unpack_type_kcs(start + x, ">3L"))
            ly.entries.append(entry)
            if entry.mark == 4:
                return
            x += 12
            # shouldn't execute
            if x > 120:
                print("your while loop is broken in GeoBinary.decode_entry")
                break
        return

    def decode_entry(self, ly: Layout):
        x = 0
        start = self.seg2phys(ly.ptr)
        while True:
            entry = EntryPoint(*self.unpack_type_kcs(start + x, ">2L"))
            ly.entries.append(entry)
            if entry.mark == 4:
                return
            x += 8
            # shouldn't execute
            if x > 80:
                print("your while loop is broken in GeoBinary.decode_entry")
                break
        return


# interim between bpy props and geo blocks, used for importing and exporting
class BpyGeo:
    def __init__(self, rt, scale):
        self.rt = rt
        self.scale = scale

    def apply_mesh_dat_to_obj(
        self, model_data: KCS_F3d, obj: bpy.types.Object, mesh: bpy.types.Mesh, tex_path: Path, cleanup: bool = True
    ):
        model_data.apply_f3d_mesh_dat(obj, mesh, tex_path)
        # cleanup
        mesh.validate()
        mesh.update(calc_edges=True)
        if cleanup:
            # shade smooth
            obj.select_set(True)
            bpy.context.view_layer.objects.active = obj
            bpy.ops.object.shade_smooth()
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.remove_doubles()
            bpy.ops.object.mode_set(mode="OBJECT")

    # create the fModel cls and populate it with layouts based on child objects
    def init_fModel_from_bpy(self):
        fModel = KCS_fModel(self.rt, bpy.context.scene.saveTextures)
        depth = 0
        fModel.layouts = []
        # create duplicate objects to work on
        fModel.tempObj, fModel.allObjs = duplicateHierarchy(self.rt, None, True, 0)
        # make root location 0 so that area is centered on root
        root_transform = transform_mtx_blender_to_n64()

        # get all child layouts first
        def loop_children(obj, fModel, depth, transform):
            for child in obj.children:
                if self.is_kcs_gfx(child):
                    # each layout contains fMesh data, which holds triangle, and material info
                    fModel.layouts.append(self.create_layout(child, depth, fModel, transform @ child.matrix_local))
                    if child.children:
                        loop_children(child, fModel, depth + 1, transform @ child.matrix_local)

        loop_children(fModel.tempObj, fModel, 1, root_transform)

        # add the root as a layout, though if there are no children, set the render mode to 14
        if not fModel.layouts:
            fModel.render_mode = 0x14  # list of DLs (entry point)
            fModel.layouts.append(FauxLayout(self.export_f3d_from_obj(fModel.tempObj, fModel, Matrix.Identity(4))))
        else:
            fModel.render_mode = 0x18  # list of layouts pointing to entry points
            fModel.layouts.insert(0, self.create_layout(fModel.tempObj, 0, fModel, Matrix.Identity(4)))
            # create final layout
            fModel.layouts.append(Layout(depth=0x12))
        return fModel

    def cleanup_fModel(self, fModel: KCS_fModel):
        cleanupDuplicatedObjects(fModel.allObjs)
        self.rt.select_set(True)
        bpy.context.view_layer.objects.active = fModel.rt

    # create a layout for an obj given its depth and the obj props
    def create_layout(self, obj: bpy.types.Object, depth: int, fModel: KCS_fModel, transform: Matrix):
        # transform layout values to match N64 specs
        # only location needs to be transformed here, because rotation in the mesh data
        # will change the scale and rot
        loc = tuple(transform.translation * self.scale)
        rot = tuple(transform.to_euler("XYZ"))
        scale = tuple(transform.to_scale())
        finalTransform = Matrix.Diagonal(
            Vector((self.scale, self.scale, self.scale))
        ).to_4x4()  # just use the blender scale, other obj transforms can be
        ly = Layout(
            0,
            depth,
            self.export_f3d_from_obj(obj, fModel, finalTransform),
            loc,
            rot,
            scale,
        )
        if obj:
            ly.name = obj.name  # for debug
        return ly

    # creates a list of KCS_fMesh objects with their bpy data processed and stored
    def export_f3d_from_obj(self, tempObj: bpy.types.Object, fModel: KCS_fModel, transformMatrix: Matrix):
        if tempObj and tempObj.type == "MESH":
            try:
                infoDict = getInfoDict(tempObj)
                triConverterInfo = TriangleConverterInfo(tempObj, None, fModel.f3d, transformMatrix, infoDict)
                fMeshes = saveStaticModel(
                    triConverterInfo,
                    fModel,
                    tempObj,
                    transformMatrix,
                    fModel.name,
                    not fModel.write_tex_to_png,
                    False,
                    None,
                )
            except Exception as e:
                self.cleanup_fModel(fModel)
                raise PluginError(str(e))
            return list(fMeshes.values())
        else:
            return 0

    # given an obj, eval if it is a kcs gfx export
    def is_kcs_gfx(self, obj: bpy.types.Object):
        if obj.type == "MESH":
            return obj.KCS_mesh.mesh_type == "Graphics"
        if obj.type == "EMPTY":
            return obj.KCS_obj.KCS_obj_type == "Graphics"


# export only classes


class EntryEnums(enum.Enum):
    Start = 0
    Continue = 1
    End = 4

    def __str__(self):
        return f"{self.value}"


# holds a list of DL ptrs
class KCS_EntryPoint(KCS_BinWrite):
    def __init__(self, fMeshes: list[FMesh], index: int = 0):
        self.fMeshes = fMeshes
        self.targets = []
        self.symbol_init()
        self.index = index
        for fMesh in fMeshes:
            if fMesh.draw:
                # first member is enumerated 0, others are enumerated 1
                self.targets.append(
                    [
                        EntryEnums.Continue if self.targets else EntryEnums.Start,
                        self.add_target(fMesh.draw, cast="Gfx *"),
                    ]
                )
        if self.targets:
            self.targets.append([EntryEnums.End, "NULL"])

    def to_c(self):
        CData = KCS_Cdata()
        self.write_arr(
            CData,
            "struct EntryPoint",
            f"EntryPoint_{self.index}",
            self.targets,
            self.format_arr,
            outer_only=True,
            length=len(self.targets),
        )
        # add pointers
        self.ptr_obj(self, CData, f"&EntryPoint_{self.index}")
        return CData


# subclassed to manage pointers when writing
class KCS_GFXList(GfxList, KCS_BinWrite):
    def __init__(self, name, tag, DLFormat):
        super().__init__(name, tag, DLFormat)
        self.symbol_init()

    def to_c_static(self):
        # set symbol if obj is a ptr target
        self.ptr_obj(self, None, f"{self.name}")
        data = f"Gfx {self.name}[] = {{\n"
        for j, command in enumerate(self.commands):
            self.ptr_obj(command, None, f"&{self.name}[{j}]", multi=self)
            data += f"\t{command.to_c(True)},\n"
        data += "};\n\n"
        return data


# a data class that will hold various primitive geo classes and then write them out to files
# population of the classes will be done by BpyGeo or GeoBinary
class KCS_fModel(FModel, KCS_BinWrite):
    def __init__(self, rt: bpy.types.Object, write_tex_to_png: bool, name="Kirby"):
        super().__init__("F3DEX2/LX2", False, name, DLFormat.Static, GfxMatWriteMethod.WriteAll)
        self.rt = rt
        self.gfxFormatter = GfxFormatter(None, 2, None)
        self.ptrManager = PointerManager()
        self.img_refs = []
        self.write_tex_to_png = write_tex_to_png

    def getRenderMode(self, draw_layer):
        return ("G_RM_AA_ZB_OPA_SURF", "G_RM_AA_ZB_OPA_SURF2")

    # overrides of base class
    def addMesh(self, name, namePrefix, drawLayer, isSkinned, contextObj):
        meshName = getFMeshName(name, namePrefix, drawLayer, isSkinned)
        checkUniqueBoneNames(self, meshName, name)
        self.meshes[meshName] = KCS_fMesh(meshName, self.DLFormat)
        self.onAddMesh(self.meshes[meshName], contextObj)
        return self.meshes[meshName]

    def addMaterial(self, materialName: str):
        return KCS_fMaterial(materialName, self.DLFormat)

    # KCS specific methods
    # process the layouts after the KCS_fMesh objects have been added, with their tri and mat info
    def process_layouts(self):
        self.symbol_init()
        self.main_header = StructContainer(
            (
                self.add_target(self.layouts[0], cast="struct Layout *"),  # *layout[]
                0,  # *tex_scroll[]
                self.render_mode,
                self.pointer_truty(self.img_refs, cast="Gfx **"),  # *img_refs[]
                0,  # *vtx_refs[]
                0,  # Num_Anims
                0,  # *Anims[]
                len(self.layouts) - 1,  # num layouts
            )
        )
        for j, ly in enumerate(self.layouts):
            ly.index = j
            if not ly.ptr:
                continue
            ly.entry = EntryPoint(ly.ptr, j)
            ly.ptr = ly.add_target(ly.entry, cast="struct EntryPoint *")

        # bleed data
        bleed_gfx = BleedGraphics()
        bleed_gfx.bleed_fModel(self, self.meshes)

    def layout_data_to_c(self):
        gfx_data = KCS_Cdata()
        vtx_data = KCS_Cdata()
        layout_data = KCS_Cdata()
        raw_data = KCS_Cdata()
        entry_data = KCS_Cdata()
        for ly in self.layouts:
            if ly.ptr:
                entryPoint = ly.entry
                for fMesh in entryPoint.fMeshes:
                    fMesh_gfx_data, fMesh_vtx_data = fMesh.to_c(self.f3d, self.gfxFormatter)
                    gfx_data.append(fMesh_gfx_data)
                    vtx_data.append(fMesh_vtx_data)
                    self.img_refs.extend(fMesh.img_refs)
                entry_data.append(entryPoint.to_c())
            layout_data.append(ly.to_c())
        return (vtx_data, gfx_data, raw_data, entry_data, layout_data)

    # this will try to export in a similar manner as the original format because it looks
    # better, it has no functional use except that the GeoBlockHeader is at the start
    def to_c(self):
        header_data = KCS_Cdata()
        header_data.source += geo_block_includes
        self.write_dict_struct(self.main_header, geo_block_header_struct, header_data, "GeoBlockHeader", "Header")
        c_data_containers = self.layout_data_to_c()
        # add raw graphics data (images, lights etc.), item 2 for ordering
        raw_data = c_data_containers[2]
        # img refs
        if self.write_tex_to_png:
            self.write_arr(raw_data, "Gfx", "img_refs", self.img_refs, self.format_arr)
        # add images
        raw_data.append(
            self.to_c_textures(
                0,
                self.write_tex_to_png,
                "",  # texDir, no way for this to work currently, will need custom fImage class
                8,  # bitSize
            )
        )
        # add lights
        raw_data.append(self.to_c_lights())
        # combine containers into one
        header_data.extend(c_data_containers)
        # replace plcaeholder pointers in file with real symbols
        self.resolve_ptrs_c(header_data)
        return header_data


# subclassed to manage pointers when writing, and for dynamic DLs with scrolls
class KCS_fMesh(FMesh, KCS_BinWrite):
    def __init__(self, name, dlFormat: DLFormat):
        self.name = name
        # GfxList
        self.draw = KCS_GFXList(name, GfxListTag.Draw, dlFormat)
        # list of FTriGroup
        self.triangleGroups: list["FTriGroup"] = []
        # VtxList
        self.cullVertexList = None
        # dict of (override Material, specified Material to override,
        # overrideType, draw layer) : GfxList
        self.drawMatOverrides = {}
        self.DLFormat = dlFormat

        # Used to avoid consecutive calls to the same material if unnecessary
        self.currentFMaterial = None

        # Props used for KCS specifically
        self.img_refs = []
        self.symbol_init()

    # after each triGroup is added to fMesh.draw, add the DPSetTextureImage as pointer targets, and add the pointer objects to img refs
    def onTriGroupBleedEnd(self, f3d: F3D, triGroup: FTriGroup, last_mat: FMaterial, bleed: BleedGfx):
        for tile, texGfx in enumerate(bleed.bled_tex):
            set_tex = (c for c in texGfx.commands if type(c) == DPSetTextureImage)
            for set_img in set_tex:
                self.img_refs.append(self.add_target(set_img, multi=self.draw))


# subclassed to manage pointers when writing, and for dynamic DLs with scrolls
class KCS_fMaterial(FMaterial):
    def __init__(self, name: str, dlFormat: DLFormat):
        super().__init__(name, dlFormat)
        self.name = name


# ------------------------------------------------------------------------
#    Exorter Functions
# ------------------------------------------------------------------------


def export_geo_c(name: str, obj: bpy.types.Object, context: bpy.types.Context):
    scale = context.scene.KCS_scene.scale
    blend_geo = BpyGeo(obj, scale)
    # create writer class using blender data, with layouts that have fMesh data
    fModel = blend_geo.init_fModel_from_bpy()
    blend_geo.cleanup_fModel(fModel)  # processing of bpy data is done
    fModel.process_layouts()
    cData = fModel.to_c()
    with open(f"{name}.c", "w") as c_file:
        c_file.write(cData.source)
    with open(f"{name}.h", "w") as c_file:
        c_file.write(cData.header)


# ------------------------------------------------------------------------
#    Importer
# ------------------------------------------------------------------------
# TODO organize this better
def enter_edit_mode(obj: bpy.types.Object):
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode="EDIT", toggle=False)


def update_transform_stack(
    layout: Layout, transform_stack: list[bpy.types.Object, Matrix], stack_index: int, stack_item: Any
):
    # set the transform
    cur_transform = Matrix.LocRotScale(layout.translation, Euler(layout.rotation), layout.scale)

    depth = layout.depth & 0xFF

    # adjust stack
    if depth >= stack_index:
        transform_stack.append([])
        stack_index = depth + 1
    else:
        transform_stack = transform_stack[: depth + 2]
        stack_index = depth + 1
    # change the top of the stack to be the parent @ layout transform
    cur_transform = transform_stack[stack_index - 1][1] @ cur_transform
    transform_stack[stack_index] = [stack_item, cur_transform]
    return transform_stack, stack_index


def add_bone_with_transform(root, scale, cur_transform: Matrix, name: str, parent_bone: str):
    enter_edit_mode(root)
    edit_bone = root.data.edit_bones.new(name)
    # give it a non zero length
    location = cur_transform.to_translation() * (1 / scale)
    unit_vec = Vector((0, 0, 0.1))
    unit_rot = cur_transform.to_euler()
    unit_vec.rotate(unit_rot)
    print(f"unit_loc: {location}, unit_rot: {unit_rot}")
    edit_bone.head = location
    edit_bone.matrix = Matrix.LocRotScale(location, unit_rot, Vector([1,1,1]))
    edit_bone.length = 0.1
    # this is just visual to make the bones the same size, bones aren't actually bendy
    edit_bone.bbone_x = 0.01
    edit_bone.bbone_z = 0.01
    if parent_bone:
        parent = root.data.edit_bones.get(parent_bone)
        edit_bone.parent = parent
        edit_bone.use_relative_parent = True
        # if the bone has zero length it will delete itself, so
        # don't connect that and keep the old tail location
        # if parent.head != edit_bone.head:
        #     parent.tail = edit_bone.head
        #     edit_bone.use_connect = True
        # print(f"name: {name}, cur_transform {location} \n\t bone head: {edit_bone.head}, bone tail: {edit_bone.tail} \n\t parenthead:{parent.head}     p  tail:{parent.tail}")
    bpy.ops.object.mode_set(mode="OBJECT", toggle=False)
    root.pose.bones[name].rotation_mode = "XYZ"


def write_layout_to_bpy(layout, meshes, name, kcs_f3d, geo, tex_path, last_mat, collection):
    if layout.ptr:
        prev = meshes.get(layout.ptr)
        # model was already imported, reuse data block with new obj
        if prev:
            mesh, last_mat = prev
        else:
            (layout.vertices, layout.triangles) = kcs_f3d.get_data_from_dl(geo, layout, last_mat=last_mat)
            last_mat = kcs_f3d.last_mat
            mesh = bpy.data.meshes.new(name)
            mesh.from_pydata(layout.vertices, [], layout.triangles)
            # add model to dict
            meshes[layout.ptr] = (mesh, last_mat)
        obj = bpy.data.objects.new(name, mesh)
        collection.objects.link(obj)
        # set KCS props of obj
        obj.KCS_mesh.mesh_type = "Graphics"
        kcs_f3d.apply_f3d_mesh_dat(obj, mesh, tex_path, cleanup=bpy.context.scene.KCS_scene.clean_up)
        return obj
    # empty transform
    else:
        return None


# import an armature
def write_bpy_armature_from_geo(root, scale, geo: GeoBinary, tex_path: Path, collection: bpy.types.Collection):
    # for now, do basic import, each layout is an object
    transform_stack: list[str, Matrix] = [["", yUpToZUp]]
    stack_index = 0  # everything will go on root
    last_mat = None
    # create dict of models so I can reuse model dat as needed (usually for blocks)
    meshes = dict()
    mesh_objs = []
    kcs_f3d = KCS_F3d(geo.bin_file)
    for i, layout in enumerate(geo.layouts):
        if (layout.depth & 0xFF) == 0x12:
            break
        # layout name determines order of bones! It must use depth, then index
        layout_name = f"geo {layout.depth&0xFF} {i} 0x{layout.ptr:X}"
        obj = write_layout_to_bpy(layout, meshes, layout_name, kcs_f3d, geo, tex_path, last_mat, collection)
        # mesh object
        # if layout.ptr:
        #     prev = meshes.get(layout.ptr)
        #     # model was already imported, reuse data block with new obj
        #     if prev:
        #         mesh, last_mat = prev
        #     else:
        #         (layout.vertices, layout.Triangles) = kcs_f3d.get_data_from_dl(geo, layout, last_mat=last_mat)
        #         last_mat = kcs_f3d.last_mat
        #         mesh = bpy.data.meshes.new(layout_name)
        #         mesh.from_pydata(layout.vertices, [], layout.Triangles)
        #         # add model to dict
        #         meshes[layout.ptr] = (mesh, last_mat)
        #     obj = bpy.data.objects.new(layout_name, mesh)
        #     collection.objects.link(obj)
        #     # set KCS props of obj
        #     obj.KCS_mesh.mesh_type = "Graphics"
        #     kcs_f3d.apply_f3d_mesh_dat(obj, mesh, tex_path, cleanup=bpy.context.scene.KCS_scene.clean_up)
        # else:
        #     obj = None

        transform_stack, stack_index = update_transform_stack(layout, transform_stack, stack_index, layout_name)
        cur_transform = transform_stack[stack_index][1]

        # make the bone
        add_bone_with_transform(root, scale, cur_transform, layout_name, transform_stack[stack_index - 1][0])

        if obj:
            obj.matrix_world = cur_transform * (1 / scale)
            mesh_objs.append(obj)
            vertex_group = obj.vertex_groups.new(name=layout_name)
            vertex_group.add([vert.index for vert in obj.data.vertices], 1, "ADD")

    # merge and deform objects
    override = {**bpy.context.copy(), "selected_editable_objects": mesh_objs, "active_object": mesh_objs[0]}
    with bpy.context.temp_override(**override):
        bpy.ops.object.join()
    parentObject(root, mesh_objs[0], keep=1)
    # armature deform
    mod = mesh_objs[0].modifiers.new("deform", "ARMATURE")
    mod.object = root


# import a model
def write_geo_to_bpy(root, scale, geo: GeoBinary, tex_path: Path, collection: bpy.types.Collection):
    # for now, do basic import, each layout is an object
    transform_stack: list[bpy.types.Object, Matrix] = [[root, yUpToZUp]]
    stack_index = 0  # everything will go on root
    last_mat = None
    # create dict of models so I can reuse model dat as needed (usually for blocks)
    meshes = dict()
    kcs_f3d = KCS_F3d(geo.bin_file)
    for i, layout in enumerate(geo.layouts):
        if (layout.depth & 0xFF) == 0x12:
            break
        # layout name determines order of bones! It must use depth, then index
        layout_name = f"geo {layout.depth&0xFF} {i} 0x{layout.ptr:X}"
        obj = write_layout_to_bpy(layout, meshes, layout_name, kcs_f3d, geo, tex_path, last_mat, collection)
        # mesh object
        # if layout.ptr:
        #     prev = meshes.get(layout.ptr)
        #     # model was already imported, reuse data block with new obj
        #     if prev:
        #         mesh, last_mat = prev
        #     else:
        #         (layout.vertices, layout.triangles) = kcs_f3d.get_data_from_dl(geo, layout, last_mat=last_mat)
        #         last_mat = kcs_f3d.last_mat
        #         mesh = bpy.data.meshes.new(f"{name} {layout.depth&0xFF} {i}")
        #         mesh.from_pydata(layout.vertices, [], layout.triangles)
        #         # add model to dict
        #         meshes[layout.ptr] = (mesh, last_mat)
        #     obj = bpy.data.objects.new(f"{name} {layout.depth&0xFF} {i}", mesh)
        #     collection.objects.link(obj)
        #     # set KCS props of obj
        #     obj.KCS_mesh.mesh_type = "Graphics"
        #     kcs_f3d.apply_f3d_mesh_dat(obj, mesh, tex_path, cleanup=bpy.context.scene.KCS_scene.clean_up)
        # empty transform
        if obj is None:
            obj = make_empty(layout_name, "PLAIN_AXES", collection)
            # set KCS props of obj
            obj.KCS_mesh.mesh_type = "Graphics"

        transform_stack, stack_index = update_transform_stack(layout, transform_stack, stack_index, obj)
        cur_transform = transform_stack[stack_index][1]

        parentObject(transform_stack[stack_index - 1][0], obj, keep=1)
        obj.matrix_world = cur_transform * (1 / scale)


def import_geo_bin_anims(bin_file: Path, context: bpy.types.Context, base_path: Path, name: str):
    with open(bin_file, "rb") as geo_bin:
        geo_block = GeoBinary(geo_bin.read(), context.scene.KCS_scene.scale)
        geo_block.get_anims()
    max_frame = 0
    for anim in geo_block.anims:
        anim_path = base_path / "anim" / f"bank_{anim[0]}" / f"{anim[1]}" / "anim.bin"
        last_frame = import_anim_bin(context, anim_path, f"KCS gfx: {name} anim: {anim[1]}")
        if last_frame > max_frame:
            max_frame = last_frame
    # set the scene end frames
    context.scene.frame_end = max_frame


@time_func
def import_geo_bin(bin_file: Path, context: bpy.types.Context, name: str, path: Path):
    # decode geo block
    with open(bin_file, "rb") as geo_bin:
        geo_block = GeoBinary(geo_bin.read(), context.scene.KCS_scene.scale)
        geo_block.decode_geo_block()

    # setup the root object and root collection
    if context.scene.KCS_scene.use_collections:
        gfx_collection = bpy.data.collections.new(name)
        context.scene.collection.children.link(gfx_collection)
    else:
        gfx_collection = context.scene.collection

    # write the data out to blender
    if context.scene.KCS_scene.import_armature:
        root = bpy.data.objects.new(name, bpy.data.armatures.new(name))
        gfx_collection.objects.link(root)
        root.data.display_type = "BBONE"
        write_bpy_armature_from_geo(root, context.scene.KCS_scene.scale, geo_block, path, gfx_collection)
    else:
        root = make_empty(name, "PLAIN_AXES", gfx_collection)
        root.KCS_obj.KCS_obj_type = "Graphics"
        write_geo_to_bpy(root, context.scene.KCS_scene.scale, geo_block, path, gfx_collection)
