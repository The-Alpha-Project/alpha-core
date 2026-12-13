"""Run with python -m tools.MovementRegression. No world database or map tiles required."""
import sys
import unittest
from struct import pack, unpack_from
from unittest.mock import Mock, patch

# Isolate world startup and debug markers while exercising real spline math.
with patch.dict(sys.modules, {
    'game.world.WorldManager': Mock(get_seconds_since_startup=lambda: 1),
    'game.world.managers.objects.gameobjects.GameObjectBuilder': Mock(),
    'database.world.WorldDatabaseManager': Mock(),
}):
    from game.world.managers.abstractions.Vector import Vector
    from game.world.managers.objects.units.movement import MovementInfo
    from game.world.managers.objects.units.movement.behaviors.FollowMovement import FollowMovement
    from game.world.managers.objects.units.movement.behaviors.FlightMovement import FlightMovement
    from game.world.managers.objects.units.movement.behaviors.ConfusedMovement import ConfusedMovement
    from game.world.managers.objects.units.movement.behaviors.PetMovement import PetMovement
    from game.world.managers.objects.units.movement.behaviors.WaypointMovement import WaypointMovement, MovementWaypoint
    from game.world.managers.objects.units.movement.behaviors.DistancingMovement import DistancingMovement
    from game.world.managers.objects.units.movement.behaviors.EvadeMovement import EvadeMovement
    from game.world.managers.objects.units.movement.behaviors.FearMovement import FearMovement
    from game.world.managers.objects.units.movement.behaviors.GroupMovement import GroupMovement
    from game.world.managers.objects.units.movement.behaviors.WanderingMovement import WanderingMovement
    from game.world.managers.objects.units.movement.MovementManager import MovementManager
    from network.packet.PacketReader import PacketReader
    from network.packet.PacketWriter import PacketWriter
    from utils.constants.MiscCodes import MoveFlags
    from utils.constants.OpCodes import OpCode


class MovementRegression(unittest.TestCase):
    def setUp(self):
        self.unit = Mock(guid=1, location=Vector(), running_speed=7, movement_flags=0, map_id=-1, creature_group=None,
                         transport_location=Vector(), pending_taxi_destination=None)
        self.unit.is_player.return_value = False
        self.unit.is_guardian.return_value = False
        self.unit.is_swimming.return_value = True  # Straight-line interpolation without map tiles.
        self.unit.is_casting.return_value = False
        self.unit.get_map.return_value.get_ground_points.return_value = []
        self.unit.movement_manager.get_current_behavior.return_value = None
        self.sent = []

    def send(self, spline, movement_behavior):
        spline.initialize()
        self.unit.movement_spline = spline
        movement_behavior.spline = spline
        self.sent.append(spline)

    def managed_route(self, waypoints, group=False):
        self.unit.unit_state = 0
        self.unit.movement_spline = None
        self.unit.running_speed = 5
        manager = self.unit.movement_manager = MovementManager(self.unit)
        if group:
            self.unit.creature_group = Mock(leader=self.unit, waypoints=waypoints)
            route = GroupMovement(manager.spline_callback, True)
        else:
            route = WaypointMovement(manager.spline_callback)
            route.waypoints = waypoints
        route.unit = self.unit
        manager.movement_behaviors[route.move_type] = route
        manager.active_behavior_type = route.move_type
        route.update(10, .2)
        return route

    @patch('time.time', return_value=10)
    def test_face_mid_route(self, clock):
        points = [MovementWaypoint(i, i, 0, 0, 0, 0) for i in (1, 2, 3)]
        points[-1].script_id = 42
        route = self.managed_route(points)
        clock.return_value = 10.25
        self.unit.movement_manager.face_angle(2)
        self.assertAlmostEqual(self.unit.location.x, 1.25)
        self.assertEqual(self.unit.location.o, 2)
        packet = self.unit.get_map.return_value.send_surrounding.call_args.args[0]
        self.assertEqual(unpack_from('<3f', packet, 14), (1.25, 0, 0))
        self.assertEqual(unpack_from('<3f', packet, 47), (1.25, 0, 0))
        self.assertEqual(self.unit.movement_spline.points[0], self.unit.location)
        self.assertEqual([wp.id for wp in route.waypoints], [2, 3])
        clock.return_value = 10.4
        route.update(10.4, .2)
        self.assertEqual(self.unit.movement_spline.points, [Vector(2), Vector(3)])
        self.assertAlmostEqual(self.unit.location.x, 1.25)
        clock.return_value = 10.8
        route.update(10.8, .4)
        self.assertTrue(route.can_remove())
        self.assertEqual(self.unit.location.x, 3)
        self.unit.get_map.return_value.enqueue_script.assert_called_once()

    @patch('time.time', return_value=10)
    def test_group_face_target(self, clock):
        points = [MovementWaypoint(i, i, 0, 0, 0, 0) for i in (1, 2, 3)]
        points[-1].script_id = 42
        points[-1].wait_time_seconds = .5
        route = self.managed_route(points, group=True)
        clock.return_value = 10.45
        self.unit.movement_manager.face_target(Mock(guid=2, location=Vector(2.25, 1)))
        self.assertAlmostEqual(self.unit.location.x, 2.25)
        self.assertAlmostEqual(self.unit.location.o, 1.57079633)
        packet = self.unit.get_map.return_value.send_surrounding.call_args.args[0]
        self.assertEqual(unpack_from('<3f', packet, 14), (2.25, 0, 0))
        self.assertEqual(unpack_from('<3f', packet, 51), (2.25, 0, 0))
        self.assertEqual([wp.id for wp in points], [3, 1, 2])
        clock.return_value = 10.6
        route.update(10.6, .2)
        self.assertEqual(self.unit.movement_spline.points, [Vector(3)])
        clock.return_value = 10.8
        route.update(10.8, .2)
        self.assertEqual([wp.id for wp in points], [1, 2, 3])
        self.unit.get_map.return_value.enqueue_script.assert_called_once()

    @patch('time.time', return_value=10)
    def test_face_during_wait(self, clock):
        route = self.managed_route([MovementWaypoint(1, 1, 0, 0, 1.5, .6, script_id=42),
                                    MovementWaypoint(2, 2, 0, 0, 0, 0)])
        clock.return_value = 10.2
        route.update(10.2, .2)
        self.assertEqual(self.unit.location.o, 1.5)
        clock.return_value = 10.3
        self.unit.movement_manager.face_angle(2)
        clock.return_value = 10.6
        route.update(10.6, .4)
        self.assertEqual(self.unit.location.x, 1)
        self.assertFalse(route.spline.pending_waypoints)
        clock.return_value = 10.8
        route.update(10.8, .2)
        self.assertEqual(route.spline.points, [Vector(2)])
        self.unit.get_map.return_value.enqueue_script.assert_called_once()

    @patch('time.time', return_value=10)
    def test_face_crossing_arrival_keeps_wait(self, clock):
        route = self.managed_route([MovementWaypoint(1, 1, 0, 0, 1.5, .6, script_id=42),
                                    MovementWaypoint(2, 2, 0, 0, 0, 0)])
        # Catch-up crosses a scripted arrival which itself sends a facing packet.
        clock.return_value = 10.25
        self.unit.movement_manager.face_angle(2)
        self.assertEqual(self.unit.location.o, 2)
        self.assertEqual(self.unit.location.x, 1)
        clock.return_value = 10.6
        route.update(10.6, .6)
        self.assertAlmostEqual(route.spline.elapsed, 600)
        clock.return_value = 10.8
        route.update(10.8, .2)
        self.assertEqual(route.spline.points, [Vector(2)])
        self.unit.get_map.return_value.enqueue_script.assert_called_once()

    def test_wait_starts_after_arrival(self):
        route = WaypointMovement(self.send, speed=5)
        route.unit = self.unit
        route.waypoints = [MovementWaypoint(1, 1, 0, 0, 0, .4, script_id=42),
                           MovementWaypoint(2, 2, 0, 0, 0, 0)]
        route.update(1, .2)
        self.assertEqual(self.unit.location.x, 0)
        route.update(1.2, .2)
        self.assertEqual(self.unit.location.x, 1)
        route.update(1.4, .2)
        self.assertEqual(len(self.sent), 1)
        route.update(1.6, .2)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1].elapsed, 0)
        self.unit.get_map.return_value.enqueue_script.assert_called_once()

    def test_consecutive_legs(self):
        self.unit.is_swimming.return_value = False
        self.unit.running_speed = self.unit.walk_speed = 5
        self.unit.movement_manager.get_speed.return_value = 5
        self.unit.creature_group = Mock(leader=self.unit)
        self.unit.creature_group.waypoints = [MovementWaypoint(i, i, 0, 0, 0, 0) for i in (1, 2)]
        wander = WanderingMovement(self.send, False)
        wander.movements_remaining = 2
        wander._get_wandering_point = Mock(side_effect=[(True, Vector(i)) for i in (1, 2)])
        for behavior in (DistancingMovement(None, 2, self.send), EvadeMovement([], self.send),
                         FearMovement(5, self.send), GroupMovement(self.send, False), wander):
            with self.subTest(behavior=type(behavior).__name__):
                self.sent.clear()
                self.unit.location = Vector()
                behavior.unit = self.unit
                behavior.waypoints = [Vector(1), Vector(2)]
                behavior.update(1, .2)
                self.assertEqual(self.unit.location.x, 0)
                behavior.update(1.2, .2)
                self.assertEqual(self.unit.location.x, 1)
                if behavior is wander:
                    self.assertEqual(len(self.sent), 2)
                    self.assertEqual(self.sent[-1].elapsed, 0)
                else:
                    self.assertEqual(len(self.sent), 1)
                    self.assertEqual(self.sent[0].elapsed, 200)
                    self.assertEqual(len(self.sent[0].pending_waypoints), 1)
                    behavior.update(1.4, .2)
                    self.assertEqual(self.unit.location.x, 2)
                    if isinstance(behavior, FearMovement):
                        self.assertFalse(behavior.spline.is_complete())

    def test_continuous_packet(self):
        # Four 220 ms legs used to require four sends, spaced 400 ms apart.
        self.unit.get_map.return_value.get_ground_points.side_effect = lambda a, b: [a.lerp(b, .5), b]
        route = WaypointMovement(self.send, speed=5)
        route.unit = self.unit
        route.waypoints = [MovementWaypoint(i, i * 1.1, 0, 0, 0, 0) for i in range(1, 5)]
        route.waypoints[-1].script_id = 42
        route.update(0, .2)
        spline = route.spline
        packet = spline.try_build_movement_packet()
        # Six-byte packet header, guid, xyz, timestamp, type, flags, duration, node count.
        self.assertEqual(unpack_from('<I', packet, 2)[0], OpCode.SMSG_MONSTER_MOVE)
        self.assertEqual(unpack_from('<II', packet, 35), (880, 8))
        self.assertEqual(len(packet), 43 + 12 + 7 * 4)
        endpoint = unpack_from('<f', packet, 43)[0]
        for index, delta in enumerate(unpack_from('<7I', packet, 55), 1):
            self.assertAlmostEqual(endpoint - (delta & 4095) / 8, index * .55, delta=.063)
        for tick in range(1, 5):
            route.update(tick / 5, .2)
            self.assertAlmostEqual(self.unit.location.x, tick)
            self.assertEqual(route.waypoints[0].id, tick)
            if tick == 2:
                # A late observer receives just the five unvisited nodes.
                self.assertEqual(unpack_from('<II', spline.try_build_movement_packet(), 35), (480, 5))
        self.unit.get_map.return_value.enqueue_script.assert_not_called()
        route.update(1, .2)
        self.assertAlmostEqual(self.unit.location.x, 4.4)
        self.unit.get_map.return_value.enqueue_script.assert_called_once()
        self.assertTrue(route.can_remove())
        self.assertEqual(len(self.sent), 1)

    def test_route_boundaries(self):
        for end in (Vector(.1), Vector(300), Vector(2, 0, 20), Vector(1, 1), Vector(1.01, 1)):
            with self.subTest(end=end):
                route = WaypointMovement(self.send, waypoints=[Vector(1), end], speed=5)
                route.initialize(self.unit)
                route.update(0, .2)
                self.assertEqual(route.spline.points, [Vector(1)])

    def test_batched_turn_faces_next_leg(self):
        route = WaypointMovement(self.send, waypoints=[Vector(1, 1), Vector(2, 1)], speed=5)
        route.initialize(self.unit)
        route.update(0, .2)
        route.update(.4, .4)
        self.assertEqual(len(self.sent), 1)
        self.assertAlmostEqual(self.unit.location.x, 1.586)
        self.assertAlmostEqual(self.unit.location.o, 0)
        self.assertAlmostEqual(self.unit.tmp_home_position.o, 0)

    def test_orientation_only_does_not_split(self):
        route = WaypointMovement(self.send, waypoints=[Vector(1, o=1.5), Vector(2)], speed=5)
        route.initialize(self.unit)
        route.update(0, .2)
        self.assertEqual(len(route.spline.points), 2)

    def test_late_observer_corner(self):
        # At (10.5, 5), (12, 9.5) would be nearer than the next corner at (11, 10).
        route = WaypointMovement(self.send, waypoints=[Vector(10), Vector(11, 10), Vector(12, 9.5)], speed=5)
        route.initialize(self.unit)
        route.update(0, .2)
        self.assertEqual(route.spline.points, [Vector(10), Vector(11, 10)])

    def test_ground_observer_on_slope(self):
        self.unit.is_swimming.return_value = False
        self.unit.get_map.return_value.find_point_in_between_vectors.return_value = None
        route = WaypointMovement(self.send, waypoints=[Vector(4, 0, 3), Vector(8, 0, 6), Vector(12, 0, 9)], speed=5)
        route.initialize(self.unit)
        route.update(0, .2)
        route.update(1.5, 1.5)
        self.assertEqual(self.unit.location, Vector(6, 0, 4.5))
        packet = route.spline.try_build_movement_packet()
        self.assertEqual(unpack_from('<3f', packet, 14), (6, 0, 4.5))
        self.assertEqual(unpack_from('<II3fI', packet, 35), (1500, 2, 12, 0, 9, (24 << 24) | 32))
        flat = route.spline.try_build_movement_packet(flat=True)
        self.assertEqual(unpack_from('<3fI', flat, 43), (12, 0, 4.5, 32))

    def test_downhill_turn(self):
        # The second point is closer in 3D. OnMonsterMove would skip the summit.
        route = WaypointMovement(self.send, waypoints=[Vector(2, 0, 3), Vector(3)], speed=5)
        route.initialize(self.unit)
        route.update(0, .2)
        self.assertEqual(route.spline.points, [Vector(2, 0, 3)])

    def test_evade_ends_during_reset(self):
        evade = EvadeMovement([Vector(1)], self.send)
        evade.initialize(self.unit)
        self.unit.is_swimming.return_value = False
        evade.update(0, .2)
        evade.spline.last_updated_at -= .5
        evade.reset()
        self.assertTrue(evade.can_remove())

    @patch('time.time', return_value=10)
    def test_fear_removed_mid_route(self, clock):
        self.unit.unit_state = 0
        self.unit.unit_flags = 0x1000  # UNIT_FLAG_FLEEING
        self.unit.is_alive = True
        self.unit.in_combat = False
        self.unit.combat_target = None
        self.unit.current_target = 0
        self.unit.is_sessile.return_value = False
        self.unit.running_speed = 5
        self.unit.movement_spline = None
        manager = self.unit.movement_manager = MovementManager(self.unit)
        fear = FearMovement(0.35, manager.spline_callback)
        fear.initialize(self.unit)
        fear.waypoints = [Vector(1), Vector(3)]
        manager.movement_behaviors[fear.move_type] = fear
        manager.active_behavior_type = fear.move_type
        fear.update(10, .2)
        clock.return_value = 10.2
        fear.update(10.2, .2)
        self.assertAlmostEqual(self.unit.location.x, 1.0)
        clock.return_value = 10.35
        manager.update(10.35, .15)
        self.assertAlmostEqual(self.unit.location.x, 1.75)
        packet = self.unit.get_map.return_value.send_surrounding.call_args.args[0]
        self.assertEqual(unpack_from('<3f', packet, 14), (1.75, 0, 0))

    def test_interrupt_and_resume(self):
        route = WaypointMovement(self.send, waypoints=[Vector(1), Vector(2), Vector(3)], speed=5)
        route.initialize(self.unit)
        route.update(0, .2)
        route.update(.3, .3)
        route.speed = 2
        route.set_speed_dirty()
        route.update(.35, .05)
        self.assertEqual(route.spline.points, [Vector(2), Vector(3)])
        self.assertAlmostEqual(route.spline.total_time, 625)
        route.update(.55, .2)
        route.reset()
        route.update(.75, .2)
        self.assertEqual(route.spline.points, [Vector(3)])

    def test_flight_dispatch_and_completion(self):
        self.unit.is_player.return_value = True
        self.unit.unit_state = 0
        self.unit.movement_spline = None
        self.unit.movement_info.last_movement_time = 3
        manager = MovementManager(self.unit)
        flight = FlightMovement([Vector(1)], manager.spline_callback)
        flight.initialize(self.unit)
        flight.update(10, .2)
        self.assertEqual(self.unit.location.x, 0)
        self.assertEqual(flight.spline.elapsed, 0)
        self.assertIsNone(self.unit.movement_info.last_movement_time)
        flight.update(10.2, .2)
        self.assertEqual(self.unit.location.x, 1)
        self.unit.taxi_manager.update_partial_flight_state.assert_called_once()
        self.unit.taxi_manager.flight_end.assert_not_called()
        flight.update(11.2, 1)
        self.unit.taxi_manager.flight_end.assert_called_once()
        self.assertTrue(flight.can_remove())
        self.assertIsNone(flight.spline)
        self.unit.get_map.return_value.send_surrounding.assert_called_once()

    def test_confused_short_leg(self):
        self.unit.walk_speed = 2
        confused = ConfusedMovement(self.send, duration_seconds=5)
        confused.unit = self.unit
        confused._get_confused_move_point = Mock(return_value=(True, Vector(.25)))
        confused.update(10, .2)
        self.assertEqual(self.unit.location.x, 0)
        confused.update(10.2, .2)
        self.assertEqual(self.unit.location.x, .25)
        self.assertEqual(len(self.sent), 1)

    @patch('time.time', return_value=10)
    def test_follow_resumes_after_facing(self, clock):
        owner = Mock(location=Vector(14), running_speed=7)
        owner.is_player.return_value = True
        self.unit.get_charmer_or_summoner.return_value = owner
        self.unit.unit_state = 0
        for cls in (FollowMovement, PetMovement):
            with self.subTest(behavior=cls.__name__):
                self.unit.movement_spline = None
                self.unit.location = Vector(0, 2)
                manager = self.unit.movement_manager = MovementManager(self.unit)
                behavior = cls(manager.spline_callback, is_default=False)
                behavior.initialize(self.unit)
                manager.active_behavior_type = behavior.move_type
                manager.movement_behaviors[behavior.move_type] = behavior
                clock.return_value = 10
                behavior.update(10, .2)
                clock.return_value = 10.1
                manager.face_angle(2)
                packet = self.unit.get_map.return_value.send_surrounding.call_args.args[0]
                self.assertAlmostEqual(unpack_from('<f', packet, 47)[0], .7)
                clock.return_value = 10.2
                behavior.update(10.2, .2)
                self.assertAlmostEqual(self.unit.location.x, .7)
                self.assertIs(behavior.spline, self.unit.movement_spline)
                self.assertAlmostEqual(behavior.spline.get_waypoint_location().x, 14)

    def test_replaced_follow_spline_is_not_reused(self):
        owner = Mock(location=Vector(14), running_speed=7)
        owner.is_player.return_value = True
        self.unit.get_charmer_or_summoner.return_value = owner
        self.unit.location = Vector(0, 2)
        behavior = FollowMovement(self.send)
        behavior.initialize(self.unit)
        behavior.update(10, .2)
        self.unit.movement_spline = None
        behavior.update(10.2, .2)
        self.assertEqual(len(self.sent), 2)
        self.assertIs(self.unit.movement_spline, behavior.spline)

    def test_follow(self):
        owner = Mock(location=Vector(14), running_speed=14)
        owner.is_player.return_value = True
        self.unit.get_charmer_or_summoner.return_value = owner
        for behavior in (PetMovement(self.send, False), FollowMovement(self.send)):
            with self.subTest(behavior=type(behavior).__name__):
                self.unit.location = Vector(0, 2)
                self.sent.clear()
                behavior.initialize(self.unit)
                behavior.update(1, .2)
                behavior.update(1.2, .2)
                self.assertEqual(len(self.sent), 1)
                self.assertAlmostEqual(self.unit.location.x, 2.8)
                owner.running_speed = 21
                behavior.update(1.4, .2)
                self.assertEqual(len(self.sent), 1)
                self.assertEqual(self.sent[-1].speed, 14)
                owner.running_speed = 10
                behavior.update(1.6, .2)
                self.assertEqual(self.sent[-1].speed, 10)
                owner.running_speed = 14

    def test_faster_leader(self):
        owner = Mock(location=Vector(), running_speed=14)
        owner.is_player.return_value = True
        self.unit.get_charmer_or_summoner.return_value = owner
        self.unit.location = Vector(0, 2)
        behavior = FollowMovement(self.send)
        behavior.initialize(self.unit)
        for tick in range(101):
            # Sample a 500 ms client heartbeat on a 200 ms creature tick.
            owner.location.x = (tick * 2 // 5) * 7
            behavior.update(tick / 5, .2)
        self.unit.near_teleport.assert_not_called()
        self.assertLess(self.unit.location.distance(owner.location), 10)

    @staticmethod
    def heartbeat(received_at, x, flags=MoveFlags.MOVEFLAG_FORWARD, z=0):
        payload = pack('<Q9fI', 0, 0, 0, 0, 0, x, 0, z, 0, 0, flags)
        reader = PacketReader(PacketWriter.get_packet(OpCode.MSG_MOVE_HEARTBEAT, payload))
        reader.received_at = received_at
        return reader

    def test_queued_movement(self):
        self.unit.is_player.return_value = True
        self.unit.running_speed = 56
        info = MovementInfo.MovementInfo(self.unit)
        # Process back-to-back after a stall. Only the first 84-yard move had enough time.
        queued = [self.heartbeat(0, 0), self.heartbeat(1.5, 84), self.heartbeat(2, 168)]
        self.assertIs(info.update(queued[0], self.unit), info)
        self.assertIs(info.update(queued[1], self.unit), info)
        self.assertIsNone(info.update(queued[2], self.unit))
        self.assertIsNone(info.update(self.heartbeat(None, 168), self.unit))
        self.assertEqual(self.unit.location.x, 84)

    def test_packet_gap(self):
        self.unit.is_player.return_value = True
        self.unit.running_speed = 56
        info = MovementInfo.MovementInfo(self.unit)

        def move(now, x, flags=MoveFlags.MOVEFLAG_FORWARD, z=0):
            return info.update(self.heartbeat(now, x, flags, z), self.unit)

        self.assertIsNone(move(0, 84))
        self.assertIs(move(1, 0), info)
        self.assertIsNone(move(1.5, 84))
        self.assertIsNone(move(2.4, 84))
        self.assertIsNone(move(2.46, 0, z=84))
        self.assertIsNone(move(2.47, 123))
        self.assertIs(move(2.47, 84), info)
        self.assertIsNone(move(20, 365))
        self.assertIs(move(21, 84, flags=0), info)
        self.assertIsNone(move(26, 168))


if __name__ == '__main__':
    unittest.main()
