import math
import time
import traceback
from threading import RLock
from typing import Any, Union

from bitarray import bitarray
from database.dbc.DbcDatabaseManager import *
from database.realm.RealmDatabaseManager import RealmDatabaseManager
from database.world.WorldDatabaseManager import WorldDatabaseManager
from game.world.WorldSessionStateHandler import WorldSessionStateHandler
from game.world.managers.abstractions.Vector import Vector
from game.world.managers.maps.InstancesManager import InstancesManager
from game.world.managers.maps.helpers.PendingTeleportDataHolder import PendingTeleportDataHolder
from game.world.managers.objects.farsight.FarSightManager import FarSightManager
from game.world.managers.objects.item.ItemManager import ItemManager
from game.world.managers.objects.loot.LootSelection import LootSelection
from game.world.managers.objects.spell.ExtendedSpellData import ShapeshiftInfo
from game.world.managers.objects.spell.EquipmentProcManager import EquipmentProcManager
from game.world.managers.objects.units.creature.KnownObjects import KnownObjects
from game.world.managers.objects.units.creature.ThreatManager import ThreatManager
from game.world.managers.objects.units.player.ChannelManager import ChannelManager
from game.world.managers.objects.units.player.EnchantmentManager import EnchantmentManager
from game.world.managers.objects.units.player.SkillManager import SkillManager
from game.world.managers.objects.units.player.TalentManager import TalentManager
from game.world.managers.objects.units.player.trade.TradeManager import TradeManager
from game.world.managers.objects.units.player.quest.QuestManager import QuestManager
from game.world.managers.objects.units.UnitManager import UnitManager
from game.world.managers.objects.units.player.FriendsManager import FriendsManager
from game.world.managers.objects.units.player.InventoryManager import InventoryManager
from game.world.managers.objects.units.player.ReputationManager import ReputationManager
from game.world.managers.objects.timers.MirrorTimersManager import MirrorTimersManager
from game.world.managers.objects.units.player.taxi.TaxiManager import TaxiManager
from game.world.opcode_handling.handlers.player.NameQueryHandler import NameQueryHandler
from network.packet.PacketWriter import *
from network.packet.update.UpdateManager import UpdateManager
from utils import Formulas
from utils.ByteUtils import ByteUtils
from utils.GuidUtils import GuidUtils
from utils.Logger import Logger
from utils.constants.DuelCodes import *
from utils.constants.ItemCodes import InventoryTypes, ItemSubClasses
from utils.constants.MiscCodes import ChatFlags, LootTypes, LootErrors, MountResults, DismountResults, LockTypes, \
    SpeedType
from utils.constants.MiscCodes import ObjectTypeFlags, ObjectTypeIds, PlayerFlags, WhoPartyStatus, HighGuid, \
    AttackTypes, MoveFlags
from utils.constants.OpCodes import OpCode
from utils.constants.SaveCodes import SaveReason
from utils.constants.SpellCodes import SpellTargetMask, SpellMissReason
from utils.constants.UnitCodes import Classes, PowerTypes, Races, Genders, UnitFlags, Teams, \
    RegenStatsFlags, CreatureTypes, UnitStates, StandState
from utils.constants.UpdateFields import *
from utils.constants.MiscCodes import UpdateFlags

MAX_ACTION_BUTTONS = 120
MAX_EXPLORED_AREAS = 488
# Seconds between party member stats updates, VMaNGOS sends them on each player heartbeat (13 x 400ms).
PARTY_STATS_INTERVAL = 5.2


class PlayerManager(UnitManager):
    def __init__(self,
                 player=None,
                 session=None,
                 num_inv_slots=0x89,  # Paperdoll + Bag slots + Bag space
                 player_bytes=0,  # skin, face, hairstyle, hair color
                 xp=0,
                 next_level_xp=0,
                 player_bytes_2=0,  # player flags, facial hair, bank slots, 0
                 block_percentage=0,
                 dodge_percentage=0,
                 parry_percentage=0,
                 combo_points=0,
                 combo_target=0,
                 chat_flags=0,
                 online=False,
                 current_selection=0,
                 deathbind=None,
                 **kwargs):
        super().__init__(**kwargs)

        self.session = session
        self.pending_teleport_data = []
        self.update_lock = False
        self.possessed_unit = None
        self.after_teleport = False
        self.known_objects = KnownObjects(self)
        self.known_items = dict()
        self.known_stealth_units = dict()
        self._inventory_operation_lock = RLock()
        self._inventory_operation_count = 0

        self.player = player
        self.online = online
        self.last_ping = time.time()
        self.party_stats_timer = 0
        self.party_stats_changed = False
        self.num_inv_slots = num_inv_slots
        self.xp = xp
        self.next_level_xp = next_level_xp
        self.block_percentage = block_percentage
        self.dodge_percentage = dodge_percentage
        self.parry_percentage = parry_percentage
        self.combo_points = combo_points
        self.combo_target = combo_target

        self.current_selection = current_selection
        self.loot_selection: Optional[LootSelection] = None

        self.chat_flags = chat_flags
        self.outdated_addon_api = False
        self.afk_message = ''
        self.dnd_message = ''
        self.group_status = WhoPartyStatus.WHO_PARTY_STATUS_NOT_IN_PARTY
        self.race_mask = 0
        self.class_mask = 0
        self.deathbind = deathbind
        self.resurrect_data = None
        self.team = Teams.TEAM_NONE  # Set at set_player_variables().
        self.trade_data = None
        self.last_swimming_check_timer = 0
        self.stealth_detect_timer = 0
        self.spirit_release_timer = 0
        self.logout_timer = -1
        self.logout_in_progress = False
        self.pending_taxi_destination = None
        self.explored_areas = bitarray(MAX_EXPLORED_AREAS, 'little')
        self.explored_areas.setall(0)
        self.liquid_information = None
        self.pvp_source_location = None  # (map_id, Vector) saved when entering a PvP map via /pvp.

        if self.player:
            self.race = player.race
            self.class_ = player.class_
            self.set_player_variables()
            self.guid = self.generate_object_guid(self.player.guid)
            self.inventory = InventoryManager(self)
            self.level = self.player.level
            self.player_bytes = self.get_player_bytes()
            self.player_bytes_2 = self.get_player_bytes_2()
            self.xp = player.xp
            self.talent_points = self.player.talentpoints
            self.skill_points = self.player.skillpoints
            self.map_id = self.player.map
            self.zone = self.player.zone
            self.location.x = self.player.position_x
            self.location.y = self.player.position_y
            self.location.z = self.player.position_z
            self.location.o = self.player.orientation
            self.health = self.player.health
            self.max_health = self.player.health
            self.max_power_1 = self.player.power1
            self.power_1 = self.player.power1
            self.max_power_2 = 1000
            self.power_2 = self.player.power2
            self.max_power_3 = 100
            self.power_3 = self.player.power3
            self.max_power_4 = 100
            self.power_4 = self.player.power4
            self.coinage = self.player.money
            self.regen_flags = RegenStatsFlags.REGEN_FLAG_HEALTH | RegenStatsFlags.REGEN_FLAG_POWER
            self.online = self.player.online

            # GM checks.
            self.is_god = False
            self.is_gm = False
            self.collision_cheat = False
            if self.session.account_mgr.is_gm():
                self.set_gm_tag()

            # Dev/Debug.
            self.last_debug_ai_state_object = None

            # Update exploration data.
            if self.player.explored_areas and len(self.player.explored_areas) > 0:
                self.explored_areas = bitarray(self.player.explored_areas, 'little')

            self.next_level_xp = Formulas.PlayerFormulas.xp_to_level(self.level)
            self.is_alive = self.health > 0

            self.update_packet_factory.init_values(self.guid, PlayerFields)
            self.update_manager = UpdateManager(self)

            self.set_unit_flag(UnitFlags.UNIT_FLAG_PLAYER_CONTROLLED, active=True)

            self.threat_manager = ThreatManager(self)
            self.enchantment_manager = EnchantmentManager(self)
            self.equipment_proc_manager = EquipmentProcManager(self)
            self.talent_manager = TalentManager(self)
            self.skill_manager = SkillManager(self)
            self.quest_manager = QuestManager(self)
            self.friends_manager = FriendsManager(self)
            self.reputation_manager = ReputationManager(self)
            self.taxi_manager = TaxiManager(self)
            self.guild_manager = None
            self.has_pending_group_invite = False
            self.group_manager = None
            self.mirror_timers_manager = MirrorTimersManager(self)

    def __hash__(self):
        return self.guid

    def get_native_display_id(self, is_male, race_data=None):
        if not race_data:
            race_data = DbcDatabaseManager.chr_races_get_by_race(self.player.race)
        return race_data.MaleDisplayId if is_male else race_data.FemaleDisplayId

    def get_res_sickness_spell(self):
        race_data = DbcDatabaseManager.chr_races_get_by_race(self.player.race)
        return race_data.ResSicknessSpellID

    def set_player_variables(self):
        race = DbcDatabaseManager.chr_races_get_by_race(self.race)

        self.faction = race.FactionID
        self.creature_type = race.CreatureType

        self.gender = self.player.gender
        is_male = self.gender == Genders.GENDER_MALE

        self.native_display_id = self.get_native_display_id(is_male, race)
        self.current_display_id = self.native_display_id

        # Initialize power type
        self.update_power_type()

        # Default combat reach.
        self.combat_reach = 1.5

        if self.race == Races.RACE_TAUREN:
            self.combat_reach = 4.05 if is_male else 3.75
            self.native_scale = 1.35 if is_male else 1.25
        elif self.race == Races.RACE_GNOME:
            self.combat_reach = 1.725
            self.native_scale = 1.15

        disp_info = DbcDatabaseManager.CreatureDisplayInfoHolder.creature_display_info_get_by_id(self.native_display_id)
        mdx_info = DbcDatabaseManager.MdxModelsDataHolder.get_mdx_model_info_by_id(disp_info.ModelID)
        self.bounding_radius = self.native_scale * mdx_info.BoundingRadius
        self.model_height = self.native_scale * mdx_info.Height

        self.current_scale = self.native_scale
        self.race_mask = 1 << self.race - 1
        self.class_mask = 1 << self.class_ - 1

        self.team = PlayerManager.get_team_for_race(self.race)

    def set_gm_tag(self, on=True, reload=False):
        if on:
            self.is_gm = True
            self.player.extra_flags |= PlayerFlags.PLAYER_FLAGS_GM
            self.chat_flags |= ChatFlags.CHAT_TAG_GM
        else:
            self.is_gm = False
            self.player.extra_flags &= ~PlayerFlags.PLAYER_FLAGS_GM
            self.chat_flags &= ~ChatFlags.CHAT_TAG_GM

        if reload:
            self.set_uint32(PlayerFields.PLAYER_BYTES_2, self.get_player_bytes_2())

    def is_afk(self):
        return (self.player.extra_flags & PlayerFlags.PLAYER_FLAGS_AFK) != 0

    def toggle_afk(self):
        if self.is_afk():
            self.player.extra_flags &= ~PlayerFlags.PLAYER_FLAGS_AFK
            self.chat_flags &= ~ChatFlags.CHAT_TAG_AFK
        else:
            self.player.extra_flags |= PlayerFlags.PLAYER_FLAGS_AFK
            self.chat_flags |= ChatFlags.CHAT_TAG_AFK

        self.set_uint32(PlayerFields.PLAYER_BYTES_2, self.get_player_bytes_2())

    def is_dnd(self):
        return (self.player.extra_flags & PlayerFlags.PLAYER_FLAGS_DND) != 0

    def toggle_dnd(self):
        if self.is_dnd():
            self.player.extra_flags &= ~PlayerFlags.PLAYER_FLAGS_DND
            self.chat_flags &= ~ChatFlags.CHAT_TAG_DND
        else:
            self.player.extra_flags |= PlayerFlags.PLAYER_FLAGS_DND
            self.chat_flags |= ChatFlags.CHAT_TAG_DND

        self.set_uint32(PlayerFields.PLAYER_BYTES_2, self.get_player_bytes_2())

    def set_player_to_deathbind_location(self):
        self.map_id = self.deathbind.deathbind_map
        self.instance_id = self.map_id
        self.location.x = self.deathbind.deathbind_position_x
        self.location.y = self.deathbind.deathbind_position_y
        self.location.z = self.deathbind.deathbind_position_z

    def ensure_map_exists(self):
        from game.world.managers.maps.MapManager import MapManager
        # Hold the token lock until the map exists, so an empty instance can't be unloaded in between.
        with InstancesManager.LOCK:
            instance_token = InstancesManager.get_or_create_instance_token_by_player(self, self.map_id)
            self.instance_id = instance_token.id
            if MapManager.is_dungeon_map_id(self.map_id) and not MapManager.get_or_create_instance_map(instance_token):
                self.set_player_to_deathbind_location()
                # Player might no longer be part of the group holding the instance token.
                Logger.info(f'Unable to create instance Map {self.map_id} upon logging in, using deathbind location.')
            else:
                Logger.info(f'Player logging into Map {self.map_id} Instance {self.instance_id}')

    def complete_login(self, first_login=False):
        self.logout_in_progress = False
        self.online = True

        # Join default channels.
        ChannelManager.join_default_channels(self)

        # Init faction status.
        self.reputation_manager.send_initialize_factions()

        # The 0.5.3 client asserts (ObjectMgrClient.cpp line 1315) when the player is created in the middle of a flight,
        # so flights are not resumed. Log in at the departure flight master instead (bind point as fallback), never at
        # the destination, which would allow skipping the flight time.
        taxi_resume_info = self.taxi_manager.taxi_resume_info
        if taxi_resume_info.is_valid():
            try:
                start_node = DbcDatabaseManager.TaxiNodesHolder.taxi_nodes_get_by_map_id_and_node_id(
                    self.map_id, taxi_resume_info.start_node)
            except KeyError:
                start_node = None
            if start_node:
                self.location = Vector(start_node.X, start_node.Y, start_node.Z, self.location.o)
            else:
                self.set_player_to_deathbind_location()
            taxi_resume_info.flush()

        # Notify player with create related packets:
        self.enqueue_packet(NameQueryHandler.get_query_details(self.player))
        # Initial inventory create packets.
        item_queries, item_create_packets, item_partial_packets = self.get_inventory_update_packets(requester=self)
        self.enqueue_packets(item_queries + item_create_packets + item_partial_packets)
        # Player create packet.
        self.enqueue_packet(self.generate_create_packet(requester=self))

        # Load & Apply enchantments.
        self.enchantment_manager.apply_enchantments(load=True)
        # Send items duration, if any.
        self.inventory.update_items_durations()

        # Apply equipment effects.
        self.spell_manager.apply_equipment_effects()
        self.equipment_proc_manager.apply_equipment_effects()

        # Apply stat bonuses.
        self.stat_manager.apply_bonuses(replenish=first_login)

        # Place player in a world cell.
        self.get_map().update_object(self)

        # Auras saved on logout (World.Gameplay.persist_auras), applied once.
        if config.World.Gameplay.persist_auras:
            try:
                saved_auras = RealmDatabaseManager.character_get_auras(self.guid)
                if saved_auras:
                    RealmDatabaseManager.character_set_auras(self.guid, [])
                    self.aura_manager.restore_saved_auras(saved_auras)
            except Exception:
                Logger.error(traceback.format_exc())

        # Notify friends about player login.
        self.friends_manager.send_online_notification()

        # If guild, send guild Message of the Day.
        if self.guild_manager:
            self.guild_manager.send_motd(player_mgr=self)

        # Notify group members if needed.
        if self.group_manager:
            self.group_manager.send_update()

        self.spell_manager.send_login_effect()
        self.pet_manager.handle_login()
        self.on_zone_change(self.zone)

    def logout(self):
        from game.world.managers.objects.units.player.ChatAddonManager import ChatAddonManager
        from game.world.managers.objects.units.player.guild.GuildManager import GuildManager

        if self.logout_in_progress:
            return

        self.logout_in_progress = True

        try:
            try:
                self.inventory.clear_item_read_translation_timers()
                TradeManager.cancel_trade(self)
                self.interrupt_looting()
                # Drop any unanswered guild invite, otherwise the player can't be invited again.
                GuildManager.PENDING_INVITES.pop(self.guid, None)
            except Exception as ex:
                Logger.error(f'Error while preparing logout for [{self.get_name()}] ({self.player.guid}): {ex}.')
                Logger.error(traceback.format_exc())

            self.online = False
            self.logout_timer = -1

            try:
                self.mirror_timers_manager.stop_all()

                duel_arbiter = self.get_duel_arbiter()
                if duel_arbiter:
                    duel_arbiter.force_duel_end(self)

                self.spell_manager.remove_casts()
                # Optional (World.Gameplay.persist_auras), in 0.5.3 auras were not saved and spell cooldowns were removed
                # on logout.
                if config.World.Gameplay.persist_auras:
                    try:
                        RealmDatabaseManager.character_set_auras(
                            self.guid, self.aura_manager.get_auras_to_save() if self.is_alive else [])
                    except Exception:
                        Logger.error(traceback.format_exc())
                self.aura_manager.remove_all_auras()
                # Release players seeing through us (Mind Vision).
                if FarSightManager.object_is_camera_view_point(self):
                    FarSightManager.remove_camera(self)
                self.pet_manager.detach_active_pets(is_logout=True)
                self.leave_combat()
            except Exception as ex:
                Logger.error(f'Error while tearing down logout state for [{self.get_name()}] ({self.player.guid}): {ex}.')
                Logger.error(traceback.format_exc())

            try:
                save_ok = self.persist_character_state(reason=SaveReason.LOGOUT, full_save=True,
                                                       allow_locked=True)
                if not save_ok:
                    Logger.error(f'Logout save failed for [{self.get_name()}] ({self.player.guid}).')
            except Exception as ex:
                Logger.error(f'Error while saving logout state for [{self.get_name()}] ({self.player.guid}): {ex}.')
                Logger.error(traceback.format_exc())

            try:
                self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_LOGOUT_COMPLETE))
            except Exception as ex:
                Logger.error(f'Error while sending logout complete for [{self.get_name()}] ({self.player.guid}): {ex}.')
                Logger.error(traceback.format_exc())

            try:
                ChatAddonManager.clear_player_state(self.guid)

                # Channels weren't saved on logout until Patch 0.5.5
                ChannelManager.leave_all_channels(self, logout=True)

                self.get_map().remove_object(self)
                self.friends_manager.send_offline_notification()

                # Destroy all known objects to self.
                self.destroy_all_known_objects(include_self=True)

                # Flush known items/objects cache.
                self.known_items.clear()
                self.known_objects.clear()

                # Destroy self and self items.
                self.enqueue_packet(self.get_destroy_packet())
                self.enqueue_packets(self.get_inventory_destroy_packets(requester=self).values())
            except Exception as ex:
                Logger.error(f'Error while completing logout for [{self.get_name()}] ({self.player.guid}): {ex}.')
                Logger.error(traceback.format_exc())
        finally:
            WorldSessionStateHandler.pop_active_player(self)
            if self.session:
                self.session.player_mgr = None
            self.session = None

    def persist_character_state(self, reason: Union[int, SaveReason]=SaveReason.MANUAL, full_save=False,
                                min_interval_seconds=0.0, allow_locked=False):
        return WorldSessionStateHandler.save_character(self, reason=reason, full_save=full_save,
                                                       min_interval_seconds=min_interval_seconds,
                                                       allow_locked=allow_locked)

    @staticmethod
    def get_tutorial_packet():
        return PacketWriter.get_packet(OpCode.SMSG_TUTORIAL_FLAGS, pack('<18I', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                                                                        0, 0, 0, 0, 0))

    def get_action_buttons(self):
        data = bytearray()
        player_buttons = RealmDatabaseManager.character_get_buttons(self.player.guid)
        for x in range(MAX_ACTION_BUTTONS):
            if player_buttons and x in player_buttons:
                data.extend(pack('<i', player_buttons[x]))
            else:
                data.extend(pack('<i', 0))
        return PacketWriter.get_packet(OpCode.SMSG_ACTION_BUTTONS, data)

    def get_deathbind_packet(self):
        data = b''
        if self.deathbind:
            data = pack(
                '<3fI',
                self.deathbind.deathbind_position_x,
                self.deathbind.deathbind_position_y,
                self.deathbind.deathbind_position_z,
                self.deathbind.deathbind_map
            )
        return PacketWriter.get_packet(OpCode.SMSG_BINDPOINTUPDATE, data)

    def destroy_all_known_objects(self, include_self=False):
        for guid in list(self.known_objects.keys()):
            self.update_manager.destroy_known_object(guid)

        # Undetected stealth units are not known objects, release them too or they stay active forever.
        for unit, _ in list(self.known_stealth_units.values()):
            if unit.is_unit():
                unit.known_players.pop(self.guid, None)
        self.known_stealth_units.clear()

        if include_self:
            self.update_manager.destroy_self()

        self.update_manager.process_tick_updates()
        return

    def synchronize_db_player(self):
        if not self.player:
            return
        self.player.level = self.level
        self.player.xp = self.xp
        self.player.talentpoints = self.talent_points
        self.player.skillpoints = self.skill_points
        self.player.position_x = self.location.x
        self.player.position_y = self.location.y
        self.player.position_z = self.location.z
        self.player.map = self.map_id
        self.player.orientation = self.location.o
        self.player.zone = self.zone
        self.player.explored_areas = self.explored_areas.to01()
        self.player.taximask = self.taxi_manager.available_taxi_nodes.to01()
        self.player.taxi_path = self.taxi_manager.taxi_resume_info.taxi_path_db_state
        self.player.health = self.health
        self.player.power1 = self.power_1
        self.player.power2 = self.power_2
        self.player.power3 = self.power_3
        self.player.power4 = self.power_4
        self.player.money = self.coinage
        self.player.online = self.online

    def toggle_collision(self):
        self.collision_cheat = not self.collision_cheat
        flags = MoveFlags.MOVEFLAG_DONTCOLLIDE if self.collision_cheat else MoveFlags.MOVEFLAG_NONE

        data = pack(
            '<Q9fI',
            self.transport_id,
            self.transport_location.x,
            self.transport_location.y,
            self.transport_location.z,
            self.transport_location.o,
            self.location.x,
            self.location.y,
            self.location.z,
            self.location.o,
            self.pitch,
            flags
        )

        self.enqueue_packet(PacketWriter.get_packet(OpCode.MSG_MOVE_TELEPORT_ACK, data))
        return 'On' if self.collision_cheat else 'Off'

    def teleport(self, map_id, location, recovery: float = -1.0):
        dbc_map = DbcDatabaseManager.map_get_by_id(map_id)
        if not dbc_map:
            Logger.warning(f'Teleport, invalid map {map_id}.')
            return False

        if not self.get_map().validate_teleport_destination(location.x, location.y, map_id):
            Logger.warning(f'Teleport, invalid destination, Map {map_id}, X {location.x} Y {location.y}.')
            return False

        is_instant = self.map_id == map_id

        # End duel and detach pets if this is a long-distance teleport.
        if not is_instant:
            # Set sanctuary; this will take care of leaving combat, removing casts, etc.
            self.set_sanctuary(True, time_secs=1)
            self.pet_manager.detach_active_pets()

            duel_arbiter = self.get_duel_arbiter()
            if duel_arbiter:
                duel_arbiter.force_duel_end(self)

        # If a spline is moving the unit, stop it.
        if self.movement_manager.unit_is_moving():
            self.movement_manager.reset()

        # Remove any ongoing cast.
        if self.spell_manager.is_casting():
            self.spell_manager.remove_casts(remove_active=False)

        pending_teleport = PendingTeleportDataHolder(recovery_percentage=recovery,
                                                     origin_location=self.location.copy(),
                                                     origin_map=self.map_id,
                                                     destination_location=location.copy(),
                                                     destination_map=map_id)

        self.pending_teleport_data.append(pending_teleport)

        if is_instant:
            self.trigger_teleport()

        return True

    def trigger_teleport(self):
        # From here on, the update is blocked until the player teleports to a new location.
        # If another teleport triggers from a client message, then it will proceed once this TP is done.
        self.update_lock = True
        self.movement_info.last_movement_time = None

        # Pending teleport information.
        pending_teleport = self.pending_teleport_data[0]

        self.interrupt_looting()

        # Leave combat.
        self.leave_combat()

        # Remove from transport.
        if self.movement_info.remove_from_transport():
            # Make the client also aware of passenger removal.
            # TODO: This fixes client Camera crash when leaving elevators using a near teleport, but it will also
            #  leave the player camera mispositioned, forcing the player to do /reload.
            self.enqueue_packet(self.generate_movement_packet())

        # Same map.
        if not pending_teleport.is_long_teleport():
            data = pack(
                '<Q9fI',
                self.transport_id,
                self.transport_location.x,
                self.transport_location.y,
                self.transport_location.z,
                self.transport_location.o,
                pending_teleport.destination_location.x,
                pending_teleport.destination_location.y,
                pending_teleport.destination_location.z,
                pending_teleport.destination_location.o,
                self.pitch,
                MoveFlags.MOVEFLAG_NONE if not self.collision_cheat else MoveFlags.MOVEFLAG_DONTCOLLIDE
            )

            self.enqueue_packet(PacketWriter.get_packet(OpCode.MSG_MOVE_TELEPORT_ACK, data))

        # Different map, send loading screen.
        else:
            # Always remove the player from world before sending a Loading Screen, preventing unexpected packets
            # while the screen is still present.
            # Remove to others.
            self.get_map().remove_object(self)
            # Destroy all objects known to self.
            self.destroy_all_known_objects(include_self=True)
            # Flush known items/objects cache.
            self.known_items.clear()
            self.known_objects.clear()
            # Loading screen.
            self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_TRANSFER_PENDING))

            data = pack(
                '<B4f',
                pending_teleport.destination_map,
                pending_teleport.destination_location.x,
                pending_teleport.destination_location.y,
                pending_teleport.destination_location.z,
                pending_teleport.destination_location.o
            )

            self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_NEW_WORLD, data))

    def spawn_player_from_teleport(self):
        if not self.pending_teleport_data:
            return

        from game.world.managers.maps.MapManager import MapManager
        # Pending teleport information.
        pending_teleport = self.pending_teleport_data[0]

        # Check if the player comes from a long teleport.
        from_long_teleport = pending_teleport.is_long_teleport()

        dbc_map = DbcDatabaseManager.map_get_by_id(pending_teleport.destination_map)
        if not dbc_map and from_long_teleport:
            self.pending_teleport_data.pop(0)
            self.teleport(pending_teleport.origin_map, pending_teleport.origin_location, True)
            return

        # Hold the token lock until the map exists, so an empty instance can't be unloaded in between.
        with InstancesManager.LOCK:
            instance_token = InstancesManager.get_or_create_instance_token_by_player(self, dbc_map.ID)
            if from_long_teleport and MapManager.is_dungeon_map_id(dbc_map.ID):
                if not MapManager.get_or_create_instance_map(instance_token):
                    self.pending_teleport_data.pop(0)
                    self.teleport(pending_teleport.origin_map, pending_teleport.origin_location, True)
                    return

        self.map_id = pending_teleport.destination_map
        self.instance_id = instance_token.id
        self.location = pending_teleport.destination_location.copy()

        # Long teleport. Send initial spells, action buttons and create packet.
        if from_long_teleport:
            # Send initial packets for spells, action buttons and player creation.
            self.enqueue_packet(self.spell_manager.get_initial_spells())
            self.enqueue_packet(self.get_action_buttons())
            # Inventory updates before spawning.
            item_queries, item_create_packets, item_partial_packets = self.get_inventory_update_packets(requester=self)
            self.enqueue_packets(item_queries + item_create_packets + item_partial_packets)
            # Reset move flags before create packet in order to avoid player starting automatically moving after tele.
            self.remove_all_movement_flags()
            # Create packet.
            self.enqueue_packet(self.generate_create_packet(requester=self))

            # Reapply effects from equipment.
            self.spell_manager.apply_equipment_effects()
            self.enchantment_manager.apply_enchantments()
            self.inventory.update_items_durations()
            self.equipment_proc_manager.apply_equipment_effects()
            self.stat_manager.apply_bonuses()

        # Remove taxi flying state, if any.
        if self.unit_flags & UnitFlags.UNIT_FLAG_TAXI_FLIGHT:
            self.set_taxi_flying_state(False)
            self.pending_taxi_destination = None
            # The flight is over, otherwise the next login would return the player to the departure flight master.
            self.taxi_manager.taxi_resume_info.flush()

        # Unmount if needed.
        if self.is_mounted():
            self.unmount()

        # Repop/Resurrect.
        if pending_teleport.recovery_percentage != -1:
            self.respawn(pending_teleport.recovery_percentage)
            self.spirit_release_timer = 0
            self.resurrect_data = None
            # Update passives, learned spells and stat bonuses.
            self.spell_manager.cast_passive_spells()
            self.spell_manager.apply_cast_when_learned_spells()
            self.stat_manager.apply_bonuses()

        # Get us in a new cell.
        self.get_map().update_object(self)

        # Notify movement data to surrounding players when teleporting within the same map
        # (for example when using Charge)
        if not from_long_teleport:
            self.after_teleport = True
            self.movement_flags |= MoveFlags.MOVEFLAG_MOVED
            heart_beat_packet = self.get_heartbeat_packet()
            self.get_map().send_surrounding(heart_beat_packet, self, True)

        # Update managers.
        self.friends_manager.send_update_to_friends()
        if self.group_manager and self.group_manager.is_party_formed():
            self.group_manager.send_update()

        # Remove this pending teleport data.
        self.pending_teleport_data.pop(0)

        # Remove soft lock if there are no pending teleports remaining.
        self.update_lock = len(self.pending_teleport_data) > 0

        teleport_distance = pending_teleport.origin_location.distance(pending_teleport.destination_location)
        if from_long_teleport or pending_teleport.recovery_percentage != -1 or teleport_distance >= 100.0:
            self.persist_character_state(SaveReason.TELEPORT)

    # override
    def attack_stop(self):
        super().attack_stop()
        self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_CANCEL_COMBAT))

    # override
    def set_stunned(self, active=True, index=-1, allow_interrupt=True) -> bool:
        if active and self.pending_taxi_destination:
            return False  # Ignore on flight path.

        is_stunned = super().set_stunned(active, index, allow_interrupt)
        if is_stunned:
            # Release loot if any.
            self.interrupt_looting()

        return is_stunned

    # override
    def set_rooted(self, active=True, index=-1):
        was_rooted = self.unit_state & UnitStates.ROOTED
        is_rooted = super().set_rooted(active, index)

        if is_rooted == was_rooted:
            return  # No state change.

        if is_rooted and not was_rooted:
            opcode = OpCode.SMSG_FORCE_MOVE_ROOT
        else:
            opcode = OpCode.SMSG_FORCE_MOVE_UNROOT

        data = pack('<QI', self.guid, 0)
        self.enqueue_packet(PacketWriter.get_packet(opcode, data))

    def set_tracked_creature_type(self, creature_type, active, index=-1):
        is_tracking = self._set_effect_flag_state(CreatureTypes, creature_type, active, index)
        current_flags = self.get_uint32(PlayerFields.PLAYER_TRACK_CREATURES)
        if is_tracking:
            current_flags |= (1 << (creature_type - 1))
        else:
            current_flags &= ~(1 << (creature_type - 1))

        self.set_uint32(PlayerFields.PLAYER_TRACK_CREATURES, current_flags)

    def set_tracked_resource_type(self, lock_type, active, index=-1):
        is_tracking = self._set_effect_flag_state(LockTypes, lock_type, active, index)
        current_flags = self.get_uint32(PlayerFields.PLAYER_TRACK_RESOURCES)
        if is_tracking:
            current_flags |= (1 << (lock_type - 1))
        else:
            current_flags &= ~(1 << (lock_type - 1))

        self.set_uint32(PlayerFields.PLAYER_TRACK_RESOURCES, current_flags)

    # override
    def is_active_object(self):
        return True

    def is_dueling(self):
        return self.get_uint64(PlayerFields.PLAYER_DUEL_ARBITER) != 0

    def get_duel_arbiter(self) -> Any:
        arbiter_guid = self.get_uint64(PlayerFields.PLAYER_DUEL_ARBITER)
        if not arbiter_guid:
            return None
        arbiter = self.get_map().get_surrounding_gameobject_by_guid(self, arbiter_guid)
        return arbiter

    def send_mount_result(self, result: MountResults):
        self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_MOUNTRESULT, pack('<I', int(result))))

    def send_dismount_result(self, result: DismountResults):
        self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_DISMOUNTRESULT, pack('<I', int(result))))

    def notify_addon_mount_state_changed(self):
        from game.world.managers.objects.units.player.ChatAddonManager import ChatAddonManager
        return ChatAddonManager.send_mount_state_update(self)

    def is_in_disallowed_mount_form(self):
        if not self.shapeshift_form:
            return False

        form_entry = DbcDatabaseManager.spell_shapeshift_form_get_by_id(self.shapeshift_form)
        if not form_entry:
            return False

        # Stances are represented as shapeshifts but are mount-compatible.
        return (form_entry.Flags & 1) == 0

    # override
    def set_display_id(self, display_id):
        if not super().set_display_id(display_id):
            return False
        # TODO: Likely a 0.5.3 client bug. Rebuilding the model on a display change (CGPlayer_C::PostReinitializeArtwork)
        #  re-adds the tabard texture without the guild emblem, which is only applied when the guild id field is
        #  received (even unchanged). Send it again, it goes after the display id in the same update.
        if self.get_uint32(PlayerFields.PLAYER_GUILDID):
            self.touch_update_field(PlayerFields.PLAYER_GUILDID)
        return True

    # override
    def mount(self, mount_display_id):
        if mount_display_id <= 0 or \
                not DbcDatabaseManager.CreatureDisplayInfoHolder.creature_display_info_get_by_id(mount_display_id):
            self.send_mount_result(MountResults.MOUNTRESULT_NOT_MOUNTABLE)
            return False

        if self.is_mounted():
            self.send_mount_result(MountResults.MOUNTRESULT_ALREADY_MOUNTED)
            return False

        if self.is_in_disallowed_mount_form():
            self.send_mount_result(MountResults.MOUNTRESULT_SHAPESHIFTED)
            return False

        if self.unit_flags & UnitFlags.UNIT_FLAG_LOOTING:
            self.send_mount_result(MountResults.MOUNTRESULT_LOOTING)
            return False

        if not super().mount(mount_display_id):
            self.send_mount_result(MountResults.MOUNTRESULT_NOT_MOUNTABLE)
            return False

        self.notify_addon_mount_state_changed()
        return True

    # override
    def unmount(self, from_aura=False):
        if not self.is_mounted():
            if not from_aura:
                self.send_dismount_result(DismountResults.DISMOUNT_RESULT_NOT_MOUNTED)
            return False

        if not super().unmount(from_aura=from_aura):
            if not from_aura:
                self.send_dismount_result(DismountResults.DISMOUNT_RESULT_NOT_MOUNTED)
            return False

        self.notify_addon_mount_state_changed()
        return True

    # override
    def change_speed(self, speed_type: SpeedType = SpeedType.RUN, speed: float = 0.0):
        if super().change_speed(speed_type, speed):
            if speed_type == SpeedType.RUN:
                opcode = OpCode.SMSG_FORCE_SPEED_CHANGE
                current_speed = self.running_speed
            elif speed_type == SpeedType.SWIM:
                opcode = OpCode.SMSG_FORCE_SWIM_SPEED_CHANGE
                current_speed = self.swim_speed
            elif speed_type == SpeedType.WALK:
                opcode = OpCode.MSG_MOVE_SET_WALK_SPEED
                current_speed = self.walk_speed
            elif speed_type == SpeedType.TURN:
                opcode = OpCode.MSG_MOVE_SET_TURN_RATE
                current_speed = self.turn_rate
            else:
                return

            data = pack('<f', current_speed)
            self.enqueue_packet(PacketWriter.get_packet(opcode, data))
            self.get_map().send_surrounding(self.generate_movement_packet(), self)

    # override
    def update_power_type(self):
        if not self.shapeshift_form:
            if self.class_ == Classes.CLASS_WARRIOR:
                self.power_type = PowerTypes.TYPE_RAGE
            elif self.class_ == Classes.CLASS_HUNTER:
                self.power_type = PowerTypes.TYPE_FOCUS
            elif self.class_ == Classes.CLASS_ROGUE:
                self.power_type = PowerTypes.TYPE_ENERGY
            else:
                self.power_type = PowerTypes.TYPE_MANA
        else:
            self.power_type = ShapeshiftInfo.get_power_for_form(self.shapeshift_form)

        self.bytes_0 = self.get_bytes_0()
        self.set_uint32(UnitFields.UNIT_FIELD_BYTES_0, self.bytes_0)

    # override
    def set_sanctuary(self, active=True, time_secs=0):
        super().set_sanctuary(active, time_secs)
        if not active:
            return
        # Remove self from combat and attackers.
        self.leave_combat()

    def send_minimap_ping(self, guid, vector):
        data = pack('<Q2f', guid, vector.x, vector.y)
        self.enqueue_packet(PacketWriter.get_packet(OpCode.MSG_MINIMAP_PING, data))

    def interrupt_looting(self):
        if self.loot_selection:
            self.send_loot_release(self.loot_selection)

    def send_loot_release(self, loot_selection):
        self.set_unit_flag(UnitFlags.UNIT_FLAG_LOOTING, active=False)
        loot_guid = loot_selection.object_guid

        high_guid: HighGuid = GuidUtils.extract_high_guid(loot_guid)
        data = pack('<QB', loot_selection.object_guid, 1)  # Must be 1 otherwise client keeps the loot window open
        self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_LOOT_RELEASE_RESPONSE, data))

        # Resolve loot target first.
        target_world_object = None
        if high_guid == HighGuid.HIGHGUID_UNIT or high_guid == HighGuid.HIGHGUID_PET:
            target_world_object = self.get_map().get_surrounding_unit_by_guid(self, loot_selection.object_guid,
                                                                              include_players=False)
        elif high_guid == HighGuid.HIGHGUID_GAMEOBJECT:
            target_world_object = self.get_map().get_surrounding_gameobject_by_guid(self, loot_guid)
        elif high_guid == HighGuid.HIGHGUID_ITEM:
            target_world_object = self.inventory.get_item_by_guid(loot_guid)
        else:
            Logger.warning(f'Unhandled loot release for type {HighGuid(high_guid).name}')

        if target_world_object:
            # Retrieve the loot manager for the corresponding world object.
            loot_manager = loot_selection.get_loot_manager(target_world_object)
            # Remove self from active looters.
            loot_manager.remove_active_looter(self)
            object_type = target_world_object.get_type_id()
            # UNITS.
            if object_type == ObjectTypeIds.ID_UNIT:
                enemy = target_world_object
                if loot_selection.loot_type != LootTypes.LOOT_TYPE_PICKLOCK:
                    # If this release comes from the loot owner and has no party, set killed_by to None to allow FFA.
                    if enemy.killed_by and enemy.killed_by == self and not enemy.killed_by.group_manager:
                        enemy.killed_by = None
                    # If in party, check if this player has rights to release the loot for FFA.
                    elif enemy.killed_by and enemy.killed_by.group_manager:
                        if self.guid in enemy.killed_by.group_manager.get_allowed_looters(enemy):
                            if not loot_manager.has_loot():  # Flush looters for this enemy.
                                enemy.killed_by.group_manager.clear_looters_for_victim(enemy)
                            enemy.killed_by = None
                    # Empty loot, remove looting flags.
                    if not loot_manager.has_loot():
                        enemy.set_lootable(False)
                    else:
                        # Still has loot, but might not be for everyone, update lootable visibility.
                        enemy.get_map().update_object(enemy, update_flags=UpdateFlags.DYNAMIC_FLAGS)
            # GAMEOBJECTS.
            elif object_type == ObjectTypeIds.ID_GAMEOBJECT:
                game_object = target_world_object
                game_object.handle_loot_release(self)
            # ITEMS.
            elif object_type == ObjectTypeIds.ID_ITEM:
                item_mgr = target_world_object
                # Empty loot, remove item from player inventory bag.
                if not loot_manager.has_loot():
                    self.inventory.remove_item(item_mgr.item_instance.bag, item_mgr.current_slot)

            # Finally, clear the loot manager if it has no loot remaining.
            if not loot_manager.has_loot():
                loot_manager.clear()
        self.loot_selection = None

    def send_loot_error(self, loot_guid, error_code=LootErrors.LOOT_ERROR_DIDNT_KILL):
        # Client expects: guid + acquire type (0) + one-byte error code.
        self.set_unit_flag(UnitFlags.UNIT_FLAG_LOOTING, active=False)
        if self.loot_selection and self.loot_selection.object_guid == loot_guid:
            self.loot_selection = None
        data = pack('<QBB', loot_guid, LootTypes.LOOT_TYPE_NOTALLOWED, error_code)
        self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_LOOT_RESPONSE, data))

    def send_loot(self, loot_manager, from_item_container=False):
        loot_type = loot_manager.get_loot_type(self, loot_manager.world_object)
        self.loot_selection = LootSelection(loot_manager.world_object, loot_type)

        # Loot item data.
        item_data = bytearray()
        # Items for query data.
        item_templates = []

        item_count = 0

        # Do not send loot if player has no permission.
        if loot_type != LootTypes.LOOT_TYPE_NOTALLOWED:
            slot = 0
            # Slot should match real current_loot indexes.
            for loot in loot_manager.current_loot:
                if loot:
                    # Skip conditions:
                    # - It's a quest only drop and player does not have the involved quest, or it starts a quest
                    #   this player already took.
                    # - It's a quest multi-drop item and is no longer visible to this player.
                    if not from_item_container and not loot.allowed_for_player(self) or \
                            not loot.is_visible_to_player(self):
                        slot += 1
                        continue

                    item_templates.append(loot.item.item_template)
                    item_count += 1

                    item_data.extend(pack(
                        '<B3I',
                        slot,
                        loot.item.item_template.entry,
                        loot.quantity,
                        loot.item.item_template.display_id,
                    ))
                slot += 1

            # At this point, this player has access to the loot window, add him to the active looters.
            loot_manager.add_active_looter(self)

        # Set the header, now that we know how many actual items were sent.
        data = bytearray(pack(
            '<QBIB',
            loot_manager.world_object.guid,
            loot_type,
            loot_manager.current_money,
            item_count
        ))

        # Append item data and send all the packed item detail queries for current loot, if any.
        if item_count:
            data.extend(item_data)
            self.enqueue_packets(ItemManager.get_item_query_packets(item_templates))

        packet = PacketWriter.get_packet(OpCode.SMSG_LOOT_RESPONSE, data)
        self.enqueue_packet(packet)

        return loot_type != LootTypes.LOOT_TYPE_NOTALLOWED

    def reward_reputation_on_kill(self, creature, rate=1.0):
        reputation_on_kill_entry = WorldDatabaseManager.CreatureOnKillReputationHolder.\
            creature_on_kill_reputation_get_by_entry(creature.entry)
        if not reputation_on_kill_entry:
            return
        self.reputation_manager.reward_reputation_on_kill(creature, rate)

    def give_xp(self, amounts, victim=None, notify=True):
        if not self.is_alive:
            return 0

        """
        0.5.3 supports multiple amounts of XP and then combines them all

        uint64_t victim,
        uint32_t count

        loop (for each count):
            uint64_t guid,
            int32_t xp
        """

        amount_bytes = b''
        total_amount = 0
        for amount in amounts:
            # Adjust XP gaining rates using config.
            amount = max(0, int(amount * config.Server.Settings.xp_rate))

            total_amount += amount
            amount_bytes += pack('<QI', self.guid, amount)

        # Reward kill experience to pet.
        if victim:
            self.pet_manager.add_active_pet_experience(total_amount)

        if self.level >= config.Unit.Player.Defaults.max_level:
            return 0

        if notify:
            data = pack('<QI',
                        victim.guid if victim else self.guid,
                        len(amounts)
                        )
            data += amount_bytes
            self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_LOG_XPGAIN, data))

        if self.xp + total_amount >= self.next_level_xp:  # Level up!
            xp_to_level = self.next_level_xp - self.xp
            level_amount = 0
            remaining_amount = total_amount
            # Do the actual XP conversion into level(s).
            while remaining_amount >= xp_to_level:
                level_amount += 1
                remaining_amount -= xp_to_level
                xp_to_level = Formulas.PlayerFormulas.xp_to_level(self.level + level_amount)

            self.xp = remaining_amount  # Set the remaining amount XP as current.
            self.set_uint32(PlayerFields.PLAYER_XP, self.xp)
            self.mod_level(self.level + level_amount)
        else:
            self.xp = self.xp + total_amount
            self.set_uint32(PlayerFields.PLAYER_XP, self.xp)

        if total_amount > 0 and self.online:
            self.persist_character_state(reason=SaveReason.XP, min_interval_seconds=15.0)

        return total_amount

    def mod_level(self, level):
        if level != self.level:
            # Even if level 255 is the maximum supported, client doesn't expect a level higher than 100
            # (player won't even appear in the /who list).
            max_level = 100 if self.is_gm else config.Unit.Player.Defaults.max_level
            if 0 < level <= max_level:
                # Check if the new level is higher than the current one or not.
                is_leveling_up = level > self.level
                # Store the difference between the starting level and the target level.
                level_count = abs(level - self.level)

                # Calculate total talent and skill points for each level starting from the current character level.
                talent_points = 0
                skill_points = 0
                for i in range(level_count):
                    if is_leveling_up:
                        level_for_calculation = self.level + (i + 1)
                    else:
                        level_for_calculation = self.level - i
                    talent_points += Formulas.PlayerFormulas.talent_points_gain_per_level(level_for_calculation)
                    skill_points += Formulas.PlayerFormulas.skill_points_gain_per_level(level_for_calculation)

                if is_leveling_up:
                    # Add Talent and Skill points.
                    self.add_talent_points(talent_points)
                    self.add_skill_points(skill_points)
                else:
                    # Remove Talent and Skill points.
                    self.remove_talent_points(talent_points)
                    self.remove_skill_points(skill_points)

                self.level = level
                self.set_uint32(UnitFields.UNIT_FIELD_LEVEL, self.level)
                self.player.leveltime = 0

                self.skill_manager.update_skills_max_value()
                self.skill_manager.build_update()

                self.pet_manager.handle_owner_level_change()

                self.stat_manager.init_stats()
                hp_diff, mana_diff = self.stat_manager.apply_bonuses()
                self.replenish_powers()

                if is_leveling_up:
                    data = pack(
                        '<3I',
                        level,
                        hp_diff,
                        mana_diff if self.power_type == PowerTypes.TYPE_MANA else 0
                    )

                    self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_LEVELUP_INFO, data))

                self.next_level_xp = Formulas.PlayerFormulas.xp_to_level(self.level)
                self.set_uint32(PlayerFields.PLAYER_NEXT_LEVEL_XP, self.next_level_xp)
                self.quest_manager.update_surrounding_quest_status()
                self.friends_manager.send_update_to_friends()
                self.persist_character_state(SaveReason.LEVEL_CHANGE)

    def player_or_group_can_loot_quest_starter(self, item_entry):
        if not self.group_manager or not self.group_manager.is_active_member(self):
            return self.quest_manager.can_loot_quest_starter(item_entry)
        for member in list(self.group_manager.members.values()):
            player_mgr = WorldSessionStateHandler.find_player_by_guid(member.guid)
            if player_mgr and player_mgr.quest_manager.can_loot_quest_starter(item_entry):
                return True
        return False

    def player_or_group_has_quest_for_item(self, item_entry):
        if not self.group_manager or not self.group_manager.is_active_member(self):
            return self.quest_manager.has_quest_for_item(item_entry)
        else:
            for member in list(self.group_manager.members.values()):
                player_mgr = WorldSessionStateHandler.find_player_by_guid(member.guid)
                if player_mgr and player_mgr.quest_manager.has_quest_for_item(item_entry):
                    return True
        return False

    def add_bank_slot(self, slot_cost):
        self.player.bankslots += 1
        self.player_bytes_2 = self.get_player_bytes_2()
        self.set_uint32(PlayerFields.PLAYER_BYTES_2, self.player_bytes_2)
        self.mod_money(-slot_cost)
        self.persist_character_state(SaveReason.BANK_SLOT)

    def mod_money(self, amount):
        if self.coinage + amount < 0:
            amount = -self.coinage

        # Gold hard cap: 214748 gold, 36 silver and 47 copper
        if self.coinage + amount > 2147483647:
            self.coinage = 2147483647
        else:
            self.coinage += amount

        self.set_uint32(UnitFields.UNIT_FIELD_COINAGE, self.coinage, force=True)
        if self.online:
            self.persist_character_state(reason=SaveReason.MONEY, min_interval_seconds=10.0)

    def on_zone_change(self, new_zone):
        is_new_zone = new_zone != self.zone
        # Update player zone.
        self.zone = new_zone

        if is_new_zone:
            # Update friends and group.
            self.friends_manager.send_update_to_friends()
            if self.group_manager:
                self.group_manager.send_update()
            if self.online and not self.update_lock:
                self.persist_character_state(reason=SaveReason.ZONE_CHANGE, min_interval_seconds=30.0)

        # Checks below this condition can only happen if map loading is enabled.
        if not config.Server.Settings.use_map_tiles:
            return

        # Exploration handling (only if player is not flying).
        if self.unit_flags & UnitFlags.UNIT_FLAG_TAXI_FLIGHT:
            return

        area_information = self.get_map().get_area_information(self.location.x, self.location.y)

        # Did not find, or zone id does not match due resolution, try to resolve.
        if not area_information or area_information.zone_id != new_zone:
            area_information = DbcDatabaseManager.AreaInformationHolder.get_by_map_and_zone(self.map_id, new_zone)

        # Did not find a match from neither, MapTile area information nor cached AreaInformation.
        if not area_information:
            return

        # Check if we need to set this zone as explored.
        if area_information.explore_bit >= 0 and not self.has_area_explored(area_information.explore_bit):
            self.set_area_explored(area_information)

    def has_area_explored(self, area_explore_bit):
        return self.explored_areas[area_explore_bit]

    def set_area_explored(self, area_information):
        self.explored_areas[area_information.explore_bit] = True
        if area_information.level <= 0:
            return

        if self.level < config.Unit.Player.Defaults.max_level:
            # The following calculations are taken from VMaNGOS core.
            diff = self.level - area_information.level
            if diff < -5:
                xp_gain = WorldDatabaseManager.exploration_base_xp_get_by_level(self.level + 5)
            elif diff > 5:
                exploration_percent = (100 - ((diff - 5) * 5))
                if exploration_percent > 100:
                    exploration_percent = 100
                elif exploration_percent < 0:
                    exploration_percent = 0
                base_xp = WorldDatabaseManager.exploration_base_xp_get_by_level(area_information.level)
                xp_gain = base_xp * exploration_percent / 100
            else:
                xp_gain = WorldDatabaseManager.exploration_base_xp_get_by_level(area_information.level)
            self.give_xp([xp_gain], notify=False)
        else:
            xp_gain = 0

        # Notify client new discovered zone + xp gain.
        data = pack('<2I', area_information.zone_id, int(xp_gain * config.Server.Settings.xp_rate))
        packet = PacketWriter.get_packet(OpCode.SMSG_EXPLORATION_EXPERIENCE, data)
        self.enqueue_packet(packet)

    def update_swimming_state(self, state):
        if state:
            self.liquid_information = self.get_map().get_liquid_information(self.location.x, self.location.y,
                                                                            self.location.z)
            if not self.liquid_information and config.Server.Settings.use_map_tiles:
                Logger.warning(f'Unable to retrieve liquids information. Map {self.map_id} X {self.location.x} Y '
                               f'{self.location.y}')
        else:
            self.liquid_information = None

    # override
    def is_above_water(self):
        return not self.is_swimming()

    # override
    def is_under_water(self):
        if not self.liquid_information or not self.is_swimming():
            return False
        return (self.location.z + self.model_height) < self.liquid_information.get_height()

    def is_on_slime(self):
        if not self.liquid_information or not self.is_swimming():
            return False
        return self.liquid_information.is_slime()

    def is_on_magma(self):
        if not self.liquid_information or not self.is_swimming():
            return False
        return self.liquid_information.is_magma()

    # override
    def is_in_deep_water(self):
        if self.liquid_information is None or not self.is_swimming():
            return False
        return self.liquid_information.is_deep_water()

    def update_liquid_information(self):
        # Retrieve the latest liquid information, only if player is swimming.
        if self.is_swimming():
            self.liquid_information = self.get_map().get_liquid_information(self.location.x, self.location.y,
                                                                            self.location.z)

    # override
    def initialize_field_values(self):
        # Initial field values, after this, fields must be modified by setters or directly writing values to them.
        if not self.initialized:
            self.bytes_0 = self.get_bytes_0()
            self.bytes_1 = self.get_bytes_1()
            self.bytes_2 = self.get_bytes_2()
            self.player_bytes_2 = self.get_player_bytes_2()

            # Object fields.
            self.set_uint64(ObjectFields.OBJECT_FIELD_GUID, self.player.guid)
            self.set_uint32(ObjectFields.OBJECT_FIELD_TYPE, self.get_type_mask())
            self.set_uint32(ObjectFields.OBJECT_FIELD_ENTRY, self.entry)
            self.set_float(ObjectFields.OBJECT_FIELD_SCALE_X, self.current_scale)

            # Unit fields.
            self.set_uint32(UnitFields.UNIT_CHANNEL_SPELL, self.channel_spell)
            self.set_uint64(UnitFields.UNIT_FIELD_CHANNEL_OBJECT, self.channel_object)
            self.set_uint32(UnitFields.UNIT_FIELD_HEALTH, self.health)
            self.set_uint32(UnitFields.UNIT_FIELD_POWER1, self.power_1)
            self.set_uint32(UnitFields.UNIT_FIELD_POWER2, self.power_2)
            self.set_uint32(UnitFields.UNIT_FIELD_POWER3, self.power_3)
            self.set_uint32(UnitFields.UNIT_FIELD_POWER4, self.power_4)
            self.set_uint32(UnitFields.UNIT_FIELD_MAXHEALTH, self.max_health)
            self.set_uint32(UnitFields.UNIT_FIELD_MAXPOWER1, self.max_power_1)
            self.set_uint32(UnitFields.UNIT_FIELD_MAXPOWER2, self.max_power_2)
            self.set_uint32(UnitFields.UNIT_FIELD_MAXPOWER3, self.max_power_3)
            self.set_uint32(UnitFields.UNIT_FIELD_MAXPOWER4, self.max_power_4)
            self.set_uint32(UnitFields.UNIT_FIELD_LEVEL, self.level)
            self.set_uint32(UnitFields.UNIT_FIELD_FACTIONTEMPLATE, self.faction)
            self.set_int32(UnitFields.UNIT_FIELD_STAT0, self.str)
            self.set_int32(UnitFields.UNIT_FIELD_STAT1, self.agi)
            self.set_int32(UnitFields.UNIT_FIELD_STAT2, self.sta)
            self.set_int32(UnitFields.UNIT_FIELD_STAT3, self.int)
            self.set_int32(UnitFields.UNIT_FIELD_STAT4, self.spi)
            self.set_uint32(UnitFields.UNIT_FIELD_BASESTAT0, self.base_str)
            self.set_uint32(UnitFields.UNIT_FIELD_BASESTAT1, self.base_agi)
            self.set_uint32(UnitFields.UNIT_FIELD_BASESTAT2, self.base_sta)
            self.set_uint32(UnitFields.UNIT_FIELD_BASESTAT3, self.base_int)
            self.set_uint32(UnitFields.UNIT_FIELD_BASESTAT4, self.base_spi)
            self.set_uint32(UnitFields.UNIT_FIELD_FLAGS, self.unit_flags)
            self.set_uint32(UnitFields.UNIT_FIELD_COINAGE, self.coinage)
            self.set_uint32(UnitFields.UNIT_FIELD_BASEATTACKTIME, self.base_attack_time)
            self.set_uint32(UnitFields.UNIT_FIELD_BASEATTACKTIME + 1, self.offhand_attack_time)
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCES, self.resistances[0])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCES + 1, self.resistances[1])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCES + 2, self.resistances[2])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCES + 3, self.resistances[3])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCES + 4, self.resistances[4])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCES + 5, self.resistances[5])
            self.set_float(UnitFields.UNIT_FIELD_BOUNDINGRADIUS, self.bounding_radius)
            self.set_float(UnitFields.UNIT_FIELD_COMBATREACH, self.combat_reach)
            self.set_float(UnitFields.UNIT_FIELD_WEAPONREACH, self.weapon_reach)
            self.set_uint32(UnitFields.UNIT_FIELD_DISPLAYID, self.current_display_id)
            self.set_uint32(UnitFields.UNIT_FIELD_MOUNTDISPLAYID, self.mount_display_id)
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSPOSITIVE, self.resistance_buff_mods_positive[0])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSPOSITIVE + 1, self.resistance_buff_mods_positive[1])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSPOSITIVE + 2, self.resistance_buff_mods_positive[2])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSPOSITIVE + 3, self.resistance_buff_mods_positive[3])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSPOSITIVE + 4, self.resistance_buff_mods_positive[4])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSPOSITIVE + 5, self.resistance_buff_mods_positive[5])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSNEGATIVE, self.resistance_buff_mods_negative[0])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSNEGATIVE + 1, self.resistance_buff_mods_negative[1])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSNEGATIVE + 2, self.resistance_buff_mods_negative[2])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSNEGATIVE + 3, self.resistance_buff_mods_negative[3])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSNEGATIVE + 4, self.resistance_buff_mods_negative[4])
            self.set_int32(UnitFields.UNIT_FIELD_RESISTANCEBUFFMODSNEGATIVE + 5, self.resistance_buff_mods_negative[5])
            self.set_uint32(UnitFields.UNIT_FIELD_BYTES_0, self.bytes_0)
            self.set_uint32(UnitFields.UNIT_FIELD_BYTES_1, self.bytes_1)
            self.set_uint32(UnitFields.UNIT_FIELD_BYTES_2, self.bytes_2)
            self.set_uint32(UnitFields.UNIT_MOD_CAST_SPEED, 0)
            self.set_uint32(UnitFields.UNIT_DYNAMIC_FLAGS, self.dynamic_flags)
            self.set_uint32(UnitFields.UNIT_FIELD_DAMAGE, self.damage)

            # Player fields.
            self.set_uint32(PlayerFields.PLAYER_FIELD_NUM_INV_SLOTS, self.num_inv_slots)
            self.set_uint32(PlayerFields.PLAYER_BYTES, self.player_bytes)
            self.set_uint32(PlayerFields.PLAYER_XP, self.xp)
            self.set_uint32(PlayerFields.PLAYER_NEXT_LEVEL_XP, self.next_level_xp)
            self.set_uint32(PlayerFields.PLAYER_BYTES_2, self.player_bytes_2)
            self.set_uint32(PlayerFields.PLAYER_CHARACTER_POINTS1, self.talent_points)
            self.set_uint32(PlayerFields.PLAYER_CHARACTER_POINTS2, self.skill_points)
            self.set_float(PlayerFields.PLAYER_BLOCK_PERCENTAGE, self.block_percentage)
            self.set_float(PlayerFields.PLAYER_DODGE_PERCENTAGE, self.dodge_percentage)
            self.set_float(PlayerFields.PLAYER_PARRY_PERCENTAGE, self.parry_percentage)
            self.set_uint32(PlayerFields.PLAYER_BASE_MANA, self.base_mana)

            # Skills.
            self.skill_manager.build_update()

            # Guild.
            if self.guild_manager:
                self.guild_manager.build_update(self)

            # Auras.
            self.aura_manager.build_update()

            # Quests.
            self.quest_manager.build_update()

            self.initialized = True

    def set_current_selection(self, guid):
        self.current_selection = guid
        self.set_uint64(PlayerFields.PLAYER_SELECTION, guid)

    def set_block_chance(self, block):
        self.block_percentage = block
        self.set_float(PlayerFields.PLAYER_BLOCK_PERCENTAGE, block)

    def set_parry_chance(self, parry):
        self.parry_percentage = parry
        self.set_float(PlayerFields.PLAYER_PARRY_PERCENTAGE, parry)

    def set_dodge_chance(self, dodge):
        self.dodge_percentage = dodge
        self.set_float(PlayerFields.PLAYER_DODGE_PERCENTAGE, dodge)

    def add_talent_points(self, talent_points):
        self.talent_points += talent_points
        self.set_uint32(PlayerFields.PLAYER_CHARACTER_POINTS1, self.talent_points)

    def add_skill_points(self, skill_points):
        self.skill_points += skill_points
        self.set_uint32(PlayerFields.PLAYER_CHARACTER_POINTS2, self.skill_points)

    def remove_talent_points(self, talent_points):
        self.talent_points = max(0, self.talent_points - talent_points)
        self.set_uint32(PlayerFields.PLAYER_CHARACTER_POINTS1, self.talent_points)

    def remove_skill_points(self, skill_points):
        self.skill_points = max(0, self.skill_points - skill_points)
        self.set_uint32(PlayerFields.PLAYER_CHARACTER_POINTS2, self.skill_points)

    # override
    def handle_spell_cast_skill_gain(self, casting_spell):
        return self.skill_manager.handle_spell_cast_skill_gain(casting_spell)

    # override
    def handle_combat_skill_gain(self, damage_info, spell_id=0):
        if damage_info.attacker == self:
            self.skill_manager.handle_weapon_skill_gain_chance(damage_info.attack_type)
            self.skill_manager.handle_dual_wield_skill_gain_chance(damage_info)
        else:
            self.skill_manager.handle_defense_skill_gain_chance(damage_info)

    # override
    def handle_melee_attack_procs(self, damage_info):
        super().handle_melee_attack_procs(damage_info)
        self.equipment_proc_manager.handle_melee_attack_procs(damage_info)

    def _send_attack_swing_error(self, victim, opcode):
        data = pack('<2Q', self.guid, victim.guid if victim else 0)
        self.enqueue_packet(PacketWriter.get_packet(opcode, data))

    # override
    def send_attack_swing_not_in_range(self, victim):
        self._send_attack_swing_error(victim, OpCode.SMSG_ATTACKSWING_NOTINRANGE)

    # override
    def send_attack_swing_facing_wrong_way(self, victim):
        self._send_attack_swing_error(victim, OpCode.SMSG_ATTACKSWING_BADFACING)

    # override
    def send_attack_swing_cant_attack(self, victim):
        self._send_attack_swing_error(victim, OpCode.SMSG_ATTACKSWING_CANT_ATTACK)

    # override
    def send_attack_swing_dead_target(self, victim):
        self._send_attack_swing_error(victim, OpCode.SMSG_ATTACKSWING_DEADTARGET)

    # override
    def send_attack_swing_not_standing(self, victim):
        self._send_attack_swing_error(victim, OpCode.SMSG_ATTACKSWING_NOTSTANDING)

    # override
    def has_mainhand_weapon(self):
        return self.inventory.has_main_weapon() or self.inventory.has_two_handed_weapon()

    # override
    def has_offhand_weapon(self):
        return self.inventory.has_offhand_weapon()

    # override
    def has_ranged_weapon(self):
        return self.inventory.has_ranged_weapon()

    # override
    def can_block(self, attacker_location=None, in_combat=False):
        if not super().can_block(attacker_location, in_combat=in_combat):
            return False

        if attacker_location and not self.location.has_in_arc(attacker_location):
            return False  # players can't block from behind.

        return self.has_shield() or self.has_buckler()

    # override
    def has_shield(self):
        if not self.inventory.has_offhand():
            return False
        item_template = self.inventory.get_offhand().item_template
        return (item_template.inventory_type == InventoryTypes.SHIELD
                and item_template.subclass == ItemSubClasses.ITEM_SUBCLASS_SHIELD)

    # override
    def has_buckler(self):
        if not self.inventory.has_offhand():
            return False
        item_template = self.inventory.get_offhand().item_template
        return (item_template.inventory_type == InventoryTypes.SHIELD
                and item_template.subclass == ItemSubClasses.ITEM_SUBCLASS_BUCKLER)

    # override
    def can_parry(self, attacker_location=None, in_combat=False):
        if not super().can_parry(attacker_location, in_combat=in_combat):
            return False

        if attacker_location and not self.location.has_in_arc(attacker_location):
            return False  # players can't parry from behind.

        return True

    # override
    def can_dodge(self, attacker_location=None, in_combat=False):
        if not super().can_dodge(attacker_location, in_combat=in_combat):
            return False

        if attacker_location and not self.location.has_in_arc(attacker_location):
            return False  # players can't dodge from behind.

        return True

    def set_far_sight(self, guid):
        self.set_uint64(PlayerFields.PLAYER_FARSIGHT, guid, force=True)

    def set_charmed_by(self, charmer, subtype=0, movement_type=None, remove=False):
        # Charmer must be set here not in parent.
        self.charmer = charmer if not remove else None

        if remove:
            # Restore faction.
            self.set_player_variables()
        else:
            # Charmer faction.
            self.faction = charmer.faction
        super().set_charmed_by(charmer, subtype=subtype, remove=remove)

    # override
    def set_stand_state(self, stand_state):
        super().set_stand_state(stand_state)
        self.bytes_1 = self.get_bytes_1()
        self.set_uint32(UnitFields.UNIT_FIELD_BYTES_1, self.bytes_1)

    # override
    def set_shapeshift_form(self, shapeshift_form):
        super().set_shapeshift_form(shapeshift_form)
        self.bytes_1 = self.get_bytes_1()
        self.set_uint32(UnitFields.UNIT_FIELD_BYTES_1, self.bytes_1, force=True)

    # override
    def add_combo_points_on_target(self, target, combo_points, hide=False):
        # Killing a unit with a combo generator can generate a combo point after death.
        if combo_points <= 0 or not target.is_alive:
            return

        if target.guid != self.combo_target:
            self.combo_points = min(combo_points, 5)
            self.combo_target = target.guid
        else:
            self.combo_points = min(combo_points + self.combo_points, 5)

        self.bytes_2 = self.get_bytes_2()
        # Set combo target to a valid but non-existent guid if hiding.
        #  TODO: it's unclear if combo points should be hidden in 0.5.3 for warriors, and if so, how it was done.
        target_value = self.combo_target if not hide else 0xffffffffffffffff

        self.set_uint64(UnitFields.UNIT_FIELD_COMBO_TARGET, target_value)
        self.set_uint32(UnitFields.UNIT_FIELD_BYTES_2, self.bytes_2, force=True)

    # override
    def remove_combo_points(self):
        if not self.combo_target:
            return
        self.combo_points = 0
        self.bytes_2 = self.get_bytes_2()
        self.combo_target = 0

        self.set_uint64(UnitFields.UNIT_FIELD_COMBO_TARGET, self.combo_target)
        # Force field change on player. https://github.com/The-Alpha-Project/alpha-core/issues/1477
        self.set_uint32(UnitFields.UNIT_FIELD_BYTES_2, self.bytes_2, force=True)

    # override
    def receive_damage(self, damage_info, source=None, casting_spell=None, is_periodic=False):
        # Set damage to 0 but still continue, else threat system will fail to link units.
        # Causing leave_combat to fail using god mode, affecting also Beastmaster.
        damage_info.total_damage = 0 if self.is_god else damage_info.total_damage
        # Like VMaNGOS, direct hits (melee misses too) stand up a sitting player, which ends food and drink.
        if (self.is_alive and not is_periodic and not self.is_standing() and not self.is_mounted()
                and damage_info.spell_miss_reason == SpellMissReason.MISS_REASON_NONE):
            self.set_stand_state(StandState.UNIT_STANDING)
        return super().receive_damage(damage_info, source, casting_spell=casting_spell, is_periodic=is_periodic)

    # override
    def receive_healing(self, amount, source=None):
        if not super().receive_healing(amount, source):
            return False

        if source:
            data = pack('<IQ', amount, source.guid)
            self.enqueue_packet(PacketWriter.get_packet(OpCode.SMSG_HEALSPELL_ON_PLAYER, data))
        return True

    def enqueue_packets(self, packets):
        if self.session:
            self.session.enqueue_packets(packets)
        else:
            Logger.warning('Tried to send packet to null session.')

    def enqueue_packet(self, data):
        if self.session:
            self.session.enqueue_packet(data)
        else:
            Logger.warning('Tried to send packet to null session.')

    def begin_inventory_operation(self):
        with self._inventory_operation_lock:
            self._inventory_operation_count += 1

    def end_inventory_operation(self):
        with self._inventory_operation_lock:
            if self._inventory_operation_count > 0:
                self._inventory_operation_count -= 1

    def has_inventory_operation_in_progress(self):
        with self._inventory_operation_lock:
            return self._inventory_operation_count > 0

    def check_swimming_state(self, elapsed):
        if not self.is_alive:
            return

        self.last_swimming_check_timer += elapsed
        if self.last_swimming_check_timer >= 1:
            self.last_swimming_check_timer = 0
            if self.is_swimming() and not self.liquid_information:
                self.update_swimming_state(True)
            elif not self.is_swimming() and self.liquid_information:
                self.update_swimming_state(False)

    # override
    def update(self, now):
        super().update(now)
        # Handle cases in which the client crashes and we are unable to detect a proper logout/disconnect.
        # Client pings every 30 secs.
        if self.online and now - self.last_ping > 40:
            self.session.disconnect()
            return

        if now <= self.last_tick or self.last_tick <= 0 or not self.online:
            self.last_tick = now
            return

        elapsed = now - self.last_tick

        # Update played time.
        self.player.totaltime += elapsed
        self.player.leveltime += elapsed

        # Stealth detect.
        self.units_stealth_detection_check(elapsed)
        # Regeneration.
        self.regenerate(elapsed)
        # Check swimming state.
        self.check_swimming_state(elapsed)
        # Sanctuary check.
        self.update_sanctuary(elapsed)

        # Process casts before melee swings, matching creature/vmangos ordering.
        self.spell_manager.update(now)
        # AuraManager.
        self.aura_manager.update(now)
        # Attack update.
        self.attack_update(elapsed)
        # QuestManager.
        self.quest_manager.update(elapsed)

        # Waypoints (mostly flying paths) update.
        self.movement_manager.update(now, elapsed)

        # Enchantment manager.
        self.enchantment_manager.update(elapsed)
        # Item read translation timers.
        self.inventory.update_item_read_translation_timers(now)

        # Release spirit timer.
        if not self.is_alive:
            if self.spirit_release_timer < 300:  # 5 min.
                self.spirit_release_timer += elapsed
            # Wait for an already queued release teleport.
            elif not self.pending_teleport_data:
                self.resurrect(release_spirit=True)

        # Update timers (Breath, Fatigue, Feign Death).
        if self.is_alive:
            self.mirror_timers_manager.update(elapsed)

        # Logout timer.
        if self.logout_timer > 0:
            self.logout_timer -= elapsed
            if self.logout_timer < 0:
                self.logout()
                return

        # Check if player has update fields changes.
        has_changes = self.has_pending_updates()
        # Avoid inventory/item update if there is an ongoing inventory operation.
        has_inventory_changes = (self.inventory.has_pending_updates()
                                 and not self.has_inventory_operation_in_progress())

        # Movement checks and group updates.
        has_moved = self.has_moved or self.has_turned
        # Own stats and location for the party frames of members out of range (in range they read our fields), sent
        # once per party stats interval if anything changed, like VMaNGOS does on each player heartbeat.
        if self.group_manager:
            self.party_stats_changed = self.party_stats_changed or has_moved or has_changes
            self.party_stats_timer += elapsed
            if self.party_stats_timer >= PARTY_STATS_INTERVAL:
                self.party_stats_timer = 0
                if self.party_stats_changed:
                    self.party_stats_changed = False
                    self.group_manager.send_party_members_stats(requester=self)
        if has_moved or has_changes:
            # Player moved, notify surrounding units for proximity aggro.
            if has_moved:
                # Check spell and aura move interrupts.
                self.spell_manager.check_spell_interrupts(moved=self.has_moved, turned=self.has_turned)
                self.aura_manager.check_aura_interrupts(moved=self.has_moved, turned=self.has_turned)
                # Reset flags.
                self.set_has_moved(False, False, flush=True)
                self.get_map().get_detection_manager().queue_update_unit_placement(self)

        # Update system, propagate player changes to surrounding units.
        if self.online and (has_changes or has_inventory_changes):
            update_flags = UpdateFlags.NONE
            if has_changes:
                update_flags |= UpdateFlags.CHANGES
            if has_inventory_changes:
                update_flags |= UpdateFlags.INVENTORY
            self.get_map().update_object(self, update_flags)
        # Not dirty, has a pending teleport and a teleport is not ongoing.
        elif not has_changes and not has_inventory_changes and self.pending_teleport_data and not self.update_lock:
            self.trigger_teleport()
        # Do normal update. The db player is synchronized by every save, there is no need to do it per tick.
        else:
            self.get_map().update_object(self)

        # If not teleporting, notify self movement to surrounding units for proximity aggro.
        if not self.update_lock:
            self.update_manager.process_tick_updates()

            if self.after_teleport:
                self.after_teleport = False
                # Bring guardians/pet to our location if needed (Destroyed because of teleport distance).
                for pet_or_guardian in self.pet_manager.get_pet_and_guardians():
                    if pet_or_guardian.is_in_world() and pet_or_guardian.guid not in self.known_objects:
                        pet_or_guardian.near_teleport(self.location)

        self.last_tick = now

    def get_deathbind_coordinates(self):
        return (self.deathbind.deathbind_map, Vector(self.deathbind.deathbind_position_x,
                                                     self.deathbind.deathbind_position_y,
                                                     self.deathbind.deathbind_position_z))

    # override
    def die(self, killer=None):
        if not self.is_alive:
            return False

        if killer:
            # If this player is dueling and the death blow comes from the opponent just end duel and set HP to 1.
            duel_arbiter = self.get_duel_arbiter()
            if duel_arbiter and duel_arbiter.is_unit_involved(killer):
                duel_arbiter.end_duel(DuelWinner.DUEL_WINNER_KNOCKOUT, DuelComplete.DUEL_FINISHED, killer)
                self.set_health(1)
                return False

            # Shows a message in chat with the name of the killer.
            if killer.is_player():
                death_notify_packet = PacketWriter.get_packet(OpCode.SMSG_DEATH_NOTIFY, pack('<Q', killer.guid))
                self.enqueue_packet(death_notify_packet)

        self.movement_info.last_movement_time = None
        TradeManager.cancel_trade(self)
        self.interrupt_looting()
        self.spirit_release_timer = 0
        self.mirror_timers_manager.stop_all()
        self.update_swimming_state(False)

        self.remove_all_unit_flags()
        self.set_unit_flag(UnitFlags.UNIT_FLAG_PLAYER_CONTROLLED, active=True)

        return super().die(killer)

    # override
    def respawn(self, recovery_percentage: float = 1):
        # Set expected HP / Power before respawning.
        # It wasn't until Patch 0.6 that players had 50% of health and mana after reviving. It is currently unknown
        # the % that players had in 0.5.3, so 100% is assumed.
        self.set_health(math.ceil(self.max_health * recovery_percentage))
        if self.power_type == PowerTypes.TYPE_MANA:
            self.set_power_value(math.ceil(self.get_max_power_value() * recovery_percentage))
        elif self.power_type == PowerTypes.TYPE_ENERGY:
            self.recharge_power()
        else:  # Rage or focus.
            self.set_power_value(0)

        super().respawn()

        # Add Resurrection Sickness (2146) to the player.
        # TODO: Unsure if it should always be applied regardless of whether the player resurrected normally or was
        #  resurrected by another player, assuming it was always applied for now.
        self.spell_manager.handle_cast_attempt(self.get_res_sickness_spell(), self, SpellTargetMask.SELF, validate=False)

    def reclaim_corpse(self, corpse_guid):
        corpses = self.get_map().get_surrounding_objects(self, [ObjectTypeIds.ID_CORPSE])[0]
        corpse = next((c for c in corpses.values() if c.guid == corpse_guid and c.owner.guid == self.guid), None)
        if not corpse:
            return

        # TODO: Unsure how reclaim corpse worked; for now, despawn corpse and remove res sickness upon corpse recovery.
        corpse.get_map().remove_object(corpse)
        self.aura_manager.cancel_auras_by_spell_id(self.get_res_sickness_spell())

    def resurrect(self, release_spirit=False):
        if self.resurrect_data and not release_spirit:
            self.teleport(self.resurrect_data.resurrect_map, self.resurrect_data.resurrect_location,
                          self.resurrect_data.recovery_percentage)
        else:
            # Spawn its corpse.
            from game.world.managers.objects.corpse.CorpseManager import CorpseManager
            CorpseManager(owner=self).spawn()
            deathbind_map, deathbind_location = self.get_deathbind_coordinates()
            self.teleport(deathbind_map, deathbind_location, recovery=1)

    # override
    def get_name(self):
        return self.player.name

    def set_extra_flag(self, flag, enable=True):
        if enable:
            self.player.extra_flags |= flag
        else:
            self.player.extra_flags &= ~flag
        self.set_uint32(PlayerFields.PLAYER_BYTES_2, self.get_player_bytes_2())

    def get_player_bytes(self):
        return ByteUtils.bytes_to_int(
            self.player.haircolour,  # Hair colour.
            self.player.hairstyle,  # Hairstyle.
            self.player.face,  # Player face.
            self.player.skin  # Player skin.
        )

    def get_player_bytes_2(self):
        return ByteUtils.bytes_to_int(
            0,  # Values from Exhaustion.dbc in later versions, unknown here.
            self.player.bankslots,  # Bank slots.
            self.player.facialhair,  # Facial hair.
            self.player.extra_flags  # Extra flags.
        )

    # override
    def get_combo_points(self):
        return self.combo_points

    # override
    def get_damages(self):
        return self.damage

    # override
    def can_detect_target(self, target, distance=-1):
        # Party group.
        if self.group_manager and self.group_manager.is_party_member(target.guid):
            duel_arbiter = self.get_duel_arbiter()
            # Not dueling.
            if not duel_arbiter or not duel_arbiter.is_unit_involved(target):
                return True, False
        return super().can_detect_target(target, distance)

    def units_stealth_detection_check(self, elapsed):
        if len(self.known_stealth_units) == 0:
            return
        self.stealth_detect_timer += elapsed
        if self.stealth_detect_timer < 1:  # Secs.
            return

        for guid, stealth_status in list(self.known_stealth_units.items()):
            is_stealth = stealth_status[1]
            unit = stealth_status[0]
            can_detect = self.can_detect_target(unit)[0]
            # Can detect and we had the object invisible.
            if is_stealth and can_detect and guid in self.known_objects:
                # Unit is no longer stealth, pop.
                if not unit.unit_flags & UnitFlags.UNIT_FLAG_SNEAK:
                    del self.known_stealth_units[guid]
                self.update_manager.enqueue_object_update(object_type=unit.get_type_id())
            # Unit is stealth but remains visible to us, should destroy.
            elif is_stealth and not can_detect and guid in self.known_objects:
                self.update_manager.enqueue_object_update(object_type=unit.get_type_id())
            # Unit is no longer stealth, can detect, and we don't know this unit, should create.
            elif not is_stealth and can_detect and guid not in self.known_objects:
                # Unit is no longer stealth, pop.
                if not unit.unit_flags & UnitFlags.UNIT_FLAG_SNEAK:
                    del self.known_stealth_units[guid]
                self.update_manager.enqueue_object_update(object_type=unit.get_type_id())

            self.stealth_detect_timer = 0

    # override
    def on_cell_change(self):
        self.quest_manager.update_surrounding_quest_status()
        # Refresh players seeing through us (Mind Vision).
        camera = FarSightManager.get_camera_by_object(self)
        if camera:
            camera.update_camera_on_players()

    # override
    def can_attack_target(self, target):
        if not target or target is self:
            return False

        if target.is_player():
            duel_arbiter = self.get_duel_arbiter()
            # Return True if players are dueling.
            if (duel_arbiter and duel_arbiter.is_unit_involved(target) and
                    duel_arbiter.duel_state == DuelState.DUEL_STATE_STARTED):
                return True

            # Only allow pvp in pvp maps (PvP system was not added until Patch 0.7).
            if not self.get_map().is_pvp():
                return False

        return super().can_attack_target(target)

    def get_inventory_update_packets(self, requester):
        return self.inventory.get_inventory_update_packets(requester=requester)

    def get_inventory_destroy_packets(self, requester):
        return self.inventory.get_inventory_destroy_packets(requester=requester)

    # override
    def is_in_world(self):
        return self.online and not self.update_lock and self.get_map()

    # override
    def get_query_details_packet(self):
        return NameQueryHandler.get_query_details(self.player)

    # override
    def get_type_mask(self):
        return super().get_type_mask() | ObjectTypeFlags.TYPE_PLAYER

    # override
    def get_low_guid(self):
        return self.guid & ~HighGuid.HIGHGUID_PLAYER

    # override
    def get_type_id(self):
        return ObjectTypeIds.ID_PLAYER

    # override
    def generate_object_guid(self, low_guid):
        return low_guid | HighGuid.HIGHGUID_PLAYER

    # override
    def get_current_weapon_for_attack_type(self, attack_type: AttackTypes) -> Optional[ItemManager]:
        # Feral form attacks don't use a weapon.
        if self.is_in_feral_form():
            return None

        # Handle disarmed main hand.
        if attack_type == AttackTypes.BASE_ATTACK and self.unit_flags & UnitFlags.UNIT_FLAG_DISARMED:
            return None

        if attack_type == AttackTypes.BASE_ATTACK:
            return self.inventory.get_main_hand()
        elif attack_type == AttackTypes.OFFHAND_ATTACK:
            return self.inventory.get_offhand()
        else:
            return self.inventory.get_ranged()

    @staticmethod
    def get_team_for_race(race):
        race_entry = DbcDatabaseManager.chr_races_get_by_race(race)
        if race_entry:
            if race_entry.BaseLanguage == 1:
                return Teams.TEAM_HORDE
            elif race_entry.BaseLanguage == 7:
                return Teams.TEAM_ALLIANCE

        return Teams.TEAM_NONE
