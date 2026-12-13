"""Run offline with python -m tools.JungleSecretsRegression."""
import sys
from struct import unpack_from, pack
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

# Avoid booting the world database through ActiveQuest's script imports.
with patch.dict(sys.modules, {'game.world.managers.objects.script.ScriptManager': Mock()}):
    from game.world.managers.objects.units.player.quest.QuestManager import (
        QuestManager, QuestGiverStatus, WorldDatabaseManager, RealmDatabaseManager, HighGuid, OpCode)
    from database.world.WorldModels import QuestTemplate


class JungleSecretsRegression(unittest.TestCase):
    def setUp(self):
        self.player = Mock(level=33, race_mask=1, zone=99)
        self.player.get_map.return_value.get_parent_zone_id.return_value = 33
        self.player.is_hostile_to.return_value = False
        self.manager = QuestManager(self.player)
        # Doren's starter prerequisites and Jungle Secrets rewards from world.sql.
        templates = {}
        for entry, title, previous in [(215, 'Jungle Secrets', 0), (200, 'Bookie Herod', 215),
                                       (202, 'Colonel Kurzen', 574), (330, 'Patrol Schedules', 329)]:
            fields = {column.key: 0 for column in QuestTemplate.__table__.columns if column.server_default is not None}
            fields.update(entry=entry, Method=2, MinLevel=30, QuestLevel=33, RequiredRaces=77,
                          Title=title, Details='', Objectives='', OfferRewardText='', QuestFlags=8,
                          PrevQuestId=previous)
            templates[entry] = QuestTemplate(**fields)
        self.quest = templates[215]
        self.quest.RequiredCondition = 215
        self.quest.NextQuestInChain = 200
        self.quest.RewXP = 1300
        condition = SimpleNamespace(type=4, value1=99, flags=1)
        self.enterContext(patch.object(WorldDatabaseManager.ConditionHolder, 'condition_get_by_id',
                                       return_value=condition))
        self.enterContext(patch.object(WorldDatabaseManager.QuestTemplateHolder, 'quest_get_by_entry',
                                       side_effect=templates.get))
        self.enterContext(patch.object(WorldDatabaseManager.QuestPreviousRequirementsHolder,
                                       'get_previous_quests_for_entry', return_value=[]))
        relations = WorldDatabaseManager.QuestRelationHolder
        self.enterContext(patch.object(relations, 'creature_quest_starter_get_by_entry',
                                       return_value=[(469, i) for i in (200, 202, 330)]))
        self.enterContext(patch.object(relations, 'creature_quest_finisher_get_by_entry',
                                       return_value=[(469, i) for i in (202, 215, 329, 331, 574)]))
        self.doren = Mock(entry=469, guid=HighGuid.HIGHGUID_UNIT | 469)
        self.doren.is_trainer.return_value = False

    def test_start_outside_camp_only(self):
        self.assertFalse(self.manager.check_quest_requirements(self.quest))
        self.player.zone = 33
        self.assertTrue(self.manager.check_quest_requirements(self.quest))

    def test_other_conditions_still_apply(self):
        # Quest 960 uses reverse QUESTREWARDED(949), independent of area.
        self.quest.entry = 960
        self.quest.RequiredCondition = 949
        self.player.quest_manager = self.manager
        self.manager.active_quests[960] = Mock()
        self.manager.completed_quests.add(949)
        condition = SimpleNamespace(type=8, value1=949, flags=1)
        with patch.object(WorldDatabaseManager.ConditionHolder, 'condition_get_by_id', return_value=condition):
            self.assertFalse(self.manager.check_quest_requirements(self.quest, quest_start=False))

    def test_doren_in_camp(self):
        self.doren.is_player.return_value = self.doren.is_gameobject.return_value = False
        self.player.get_map.return_value.get_surrounding_unit_by_guid.return_value = self.doren
        self.player.inventory.get_remaining_space.return_value = 10
        self.player.give_xp.side_effect = lambda amounts, notify: sum(amounts)
        self.player.guid = 1
        for method in ('character_add_quest_status', 'character_update_quest_status'):
            self.enterContext(patch.object(RealmDatabaseManager, method))
        for method in ('build_update', 'update_surrounding_quest_status'):
            self.enterContext(patch.object(self.manager, method))
        self.enterContext(patch.object(QuestManager, 'get_quest_giver_gossip_string', return_value=(True, '', 0)))
        self.manager.completed_quests.add(574)  # Doren also offers Colonel Kurzen.
        self.assertNotEqual(self.manager.get_dialog_status(self.doren), QuestGiverStatus.QUEST_GIVER_REWARD)
        self.player.zone = 33
        thorsen = Mock(entry=738, guid=HighGuid.HIGHGUID_UNIT | 738)
        self.manager.handle_accept_quest(215, thorsen.guid, quest_giver=thorsen)
        self.player.zone = 99
        guid = self.doren.guid
        active = self.manager.active_quests[215]
        self.assertTrue(active.is_quest_complete(guid))
        self.assertEqual(self.manager.get_dialog_status(self.doren), QuestGiverStatus.QUEST_GIVER_REWARD)
        self.player.enqueue_packet.reset_mock()
        self.manager.handle_quest_giver_hello(self.doren, guid)
        menu = self.player.enqueue_packet.call_args.args[0]
        self.assertIn(pack('<2I', 215, QuestGiverStatus.QUEST_GIVER_REWARD), menu)
        self.assertIn(b'Colonel Kurzen', menu)
        self.assertNotIn(b'Bookie Herod', menu)
        self.manager.handle_complete_quest(215, guid)
        self.manager.handle_choose_reward(self.doren, 215, 0)
        self.manager.handle_choose_reward(self.doren, 215, 0)
        packets = [call.args[0] for call in self.player.enqueue_packet.call_args_list]
        self.assertEqual(unpack_from('<IQI', packets[1], 2), (OpCode.SMSG_QUESTGIVER_OFFER_REWARD, guid, 215))
        self.assertEqual(unpack_from('<5I', packets[2], 2), (OpCode.SMSG_QUESTGIVER_QUEST_COMPLETE, 215, 0, 1300, 0))
        self.assertEqual(unpack_from('<IQI', packets[3], 2), (OpCode.SMSG_QUESTGIVER_QUEST_DETAILS, guid, 200))
        self.assertEqual(len(packets), 4)
        self.player.give_xp.assert_called_once_with([1300], notify=False)
        self.player.persist_character_state.assert_called_once()
        self.assertEqual(active.db_state.rewarded, 1)
        self.assertNotIn(215, self.manager.active_quests)
        self.assertIn(215, self.manager.completed_quests)


if __name__ == '__main__':
    unittest.main()
