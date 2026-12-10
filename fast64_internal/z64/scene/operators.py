import bpy

from bpy.path import abspath
from bpy.types import Operator
from bpy.props import EnumProperty, IntProperty, StringProperty
from bpy.utils import register_class, unregister_class
from bpy.ops import object
from mathutils import Matrix, Vector

from ...f3d.f3d_material import DelayCheckOrAskColorManagementContextManager
from ...game_data import game_data
from ...utility import PluginError, ExportUtils, raisePluginError, ootGetSceneOrRoomHeader
from ...game_data import game_data
from ..utility import ExportInfo, RemoveInfo, sceneNameFromID, is_hackeroot
from ..constants import ootEnumSceneID, mm_enum_scene_id
from ..importer import parseScene

from ..exporter import SceneExport, Files


def run_ops_without_view_layer_update(func):
    from bpy.ops import _BPyOpsSubModOp

    view_layer_update = _BPyOpsSubModOp._view_layer_update

    def dummy_view_layer_update(context):
        pass

    try:
        _BPyOpsSubModOp._view_layer_update = dummy_view_layer_update
        func()

    finally:
        _BPyOpsSubModOp._view_layer_update = view_layer_update


def parseSceneFunc():
    game_data.z64.update(bpy.context, None)
    settings = bpy.context.scene.ootSceneImportSettings
    parseScene(settings, settings.option if game_data.z64.is_oot() else settings.mm_option)


class OOT_SearchSceneEnumOperator(Operator):
    bl_idname = "object.oot_search_scene_enum_operator"
    bl_label = "Choose Scene"
    bl_property = "ootSceneID"
    bl_options = {"REGISTER", "UNDO"}

    ootSceneID: EnumProperty(items=ootEnumSceneID, default="SCENE_DEKU_TREE")
    opName: StringProperty(default="Export")

    def execute(self, context):
        if self.opName == "Export":
            context.scene.ootSceneExportSettings.option = self.ootSceneID
        elif self.opName == "Import":
            context.scene.ootSceneImportSettings.option = self.ootSceneID
        elif self.opName == "Remove":
            context.scene.ootSceneRemoveSettings.option = self.ootSceneID
        else:
            raise Exception(f'Invalid OOT scene search operator name: "{self.opName}"')

        context.region.tag_redraw()
        self.report({"INFO"}, "Selected: " + self.ootSceneID)
        return {"FINISHED"}

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}


class MM_SearchSceneEnumOperator(Operator):
    bl_idname = "object.mm_search_scene_enum_operator"
    bl_label = "Choose Scene"
    bl_property = "scene_id"
    bl_options = {"REGISTER", "UNDO"}

    scene_id: EnumProperty(items=mm_enum_scene_id, default="SCENE_20SICHITAI2")
    op_name: StringProperty(default="Export")

    def execute(self, context):
        if self.op_name == "Export":
            context.scene.ootSceneExportSettings.mm_option = self.scene_id
        elif self.op_name == "Import":
            context.scene.ootSceneImportSettings.mm_option = self.scene_id
        elif self.op_name == "Remove":
            context.scene.ootSceneRemoveSettings.mm_option = self.scene_id
        else:
            raise Exception(f'Invalid MM scene search operator name: "{self.op_name}"')

        context.region.tag_redraw()
        self.report({"INFO"}, "Selected: " + self.scene_id)
        return {"FINISHED"}

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}


class OOT_SearchMusicSeqEnumOperator(Operator):
    bl_idname = "object.oot_search_music_seq_enum_operator"
    bl_label = "Search Music Sequence"
    bl_property = "ootMusicSeq"
    bl_options = {"REGISTER", "UNDO"}

    ootMusicSeq: EnumProperty(items=lambda self, context: game_data.z64.get_enum("seq_id"), default=1)
    headerIndex: IntProperty(default=0, min=0)
    objName: StringProperty()

    def execute(self, context):
        sceneHeader = ootGetSceneOrRoomHeader(bpy.data.objects[self.objName], self.headerIndex, False)
        sceneHeader.musicSeq = self.ootMusicSeq
        context.region.tag_redraw()
        self.report({"INFO"}, "Selected: " + self.ootMusicSeq)
        return {"FINISHED"}

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}


class OOT_ImportScene(Operator):
    """Import an OOT scene from C."""

    bl_idname = "object.oot_import_level"
    bl_label = "Import Scene"
    bl_options = {"REGISTER", "UNDO", "PRESET"}

    def execute(self, context):
        try:
            if context.mode != "OBJECT":
                object.mode_set(mode="OBJECT")
            object.select_all(action="DESELECT")

            with DelayCheckOrAskColorManagementContextManager():
                run_ops_without_view_layer_update(parseSceneFunc)

            self.report({"INFO"}, "Success!")
            return {"FINISHED"}

        except Exception as e:
            if context.mode != "OBJECT":
                object.mode_set(mode="OBJECT")
            raisePluginError(self, e)
            return {"CANCELLED"}


class OOT_ExportScene(Operator):
    """Export an OOT scene."""

    bl_idname = "object.oot_export_level"
    bl_label = "Export Scene"
    bl_options = {"REGISTER", "UNDO", "PRESET"}

    def execute(self, context):
        with ExportUtils() as export_utils:
            activeObj = None
            try:
                if context.mode != "OBJECT":
                    object.mode_set(mode="OBJECT")
                activeObj = context.view_layer.objects.active

                obj = context.scene.ootSceneExportObj
                if obj is None:
                    raise PluginError("Scene object input not set.")
                elif obj.type != "EMPTY" or obj.ootEmptyType != "Scene":
                    raise PluginError("The input object is not an empty with the Scene type.")

                scaleValue = context.scene.ootBlenderScale
                finalTransform = Matrix.Diagonal(Vector((scaleValue, scaleValue, scaleValue))).to_4x4()

            except Exception as e:
                raisePluginError(self, e)
                return {"CANCELLED"}
            try:
                settings = context.scene.ootSceneExportSettings
                levelName = settings.name
                option = settings.option if game_data.z64.is_oot() else settings.mm_option

                bootOptions = None
                is_hackeroot_features = False

                if game_data.z64.is_oot():
                    bootOptions = context.scene.fast64.oot.bootupSceneOptions
                    is_hackeroot_features = is_hackeroot()

                if settings.customExport:
                    isCustomExport = True
                    exportPath = bpy.path.abspath(settings.exportPath)
                    customSubPath = None
                else:
                    if option == "Custom":
                        customSubPath = "assets/scenes/" + settings.subFolder + "/"
                    else:
                        levelName = sceneNameFromID(option)
                        customSubPath = None
                    isCustomExport = False
                    exportPath = bpy.path.abspath(context.scene.ootDecompPath)

                exportInfo = ExportInfo(
                    isCustomExport,
                    exportPath,
                    customSubPath,
                    levelName,
                    option,
                    bpy.context.scene.saveTextures,
                    settings.singleFile,
                    context.scene.fast64.oot.useDecompFeatures if not is_hackeroot_features else is_hackeroot_features,
                    bootOptions if bootOptions is not None and is_hackeroot_features else None,
                    settings.auto_add_room_objects,
                )

                degen_tris_found_in = SceneExport.export(
                    obj,
                    finalTransform,
                    exportInfo,
                )

                if degen_tris_found_in:
                    details = ", ".join(f"{mesh} (material {material})" for mesh, material in degen_tris_found_in)
                    self.report({"WARNING"}, "Success, but skipped degenerate tris in meshes " + details)
                else:
                    self.report({"INFO"}, "Success!")

                # don't select the scene
                for elem in context.selectable_objects:
                    elem.select_set(False)

                context.view_layer.objects.active = activeObj
                if activeObj is not None:
                    activeObj.select_set(True)

                return {"FINISHED"}

            except Exception as e:
                if context.mode != "OBJECT":
                    object.mode_set(mode="OBJECT")
                # don't select the scene
                for elem in context.selectable_objects:
                    elem.select_set(False)
                context.view_layer.objects.active = activeObj
                if activeObj is not None:
                    activeObj.select_set(True)
                raisePluginError(self, e)
                return {"CANCELLED"}


class OOT_RemoveScene(Operator):
    """Remove a scene from an existing decomp directory."""

    bl_idname = "object.oot_remove_level"
    bl_label = "OOT Remove Scene"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        settings = context.scene.ootSceneRemoveSettings  # Type: OOTRemoveSceneSettingsProperty
        option = settings.option if game_data.z64.is_oot() else settings.mm_option

        if settings.customExport:
            self.report({"ERROR"}, "You can only remove scenes from your decomp path.")
            return {"FINISHED"}

        if option == "Custom":
            levelName = settings.name
            subfolder = f"assets/scenes/{settings.subFolder}/"
        else:
            levelName = sceneNameFromID(option)
            subfolder = None

        # the scene files will be removed from `assets` if it's present
        Files.remove_scene(RemoveInfo(abspath(context.scene.ootDecompPath), subfolder, levelName))

        self.report({"INFO"}, "Success!")
        return {"FINISHED"}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        layout = self.layout
        layout.label(text="Are you sure you want to remove this scene?")


classes = (
    OOT_SearchMusicSeqEnumOperator,
    OOT_SearchSceneEnumOperator,
    MM_SearchSceneEnumOperator,
    OOT_ImportScene,
    OOT_ExportScene,
    OOT_RemoveScene,
)


def scene_ops_register():
    for cls in classes:
        register_class(cls)


def scene_ops_unregister():
    for cls in reversed(classes):
        unregister_class(cls)
