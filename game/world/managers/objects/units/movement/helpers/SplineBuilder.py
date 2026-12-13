from game.world.managers.objects.units.movement.helpers.MovementWaypoint import MovementWaypoint
from game.world.managers.objects.units.movement.helpers.Spline import Spline
from utils.constants.UnitCodes import SplineType, SplineFlags
from utils.constants.MiscCodes import ZSource


class SplineBuilder:
    MAX_ROUTE_POINTS = 32

    @staticmethod
    def build_route_spline(unit, route, speed, spline_flags=SplineFlags.SPLINEFLAG_RUNMODE, final_wait=0):
        # Bound lookahead and never cross a script, wait, or the end of one cycle.
        points = []
        ends = set()
        start = unit.location
        wait = 0
        for waypoint in route:
            scripted = isinstance(waypoint, MovementWaypoint)
            leg = waypoint.get_leg_points(unit, start) if scripted else [waypoint]
            if points and not SplineBuilder._can_extend_route(unit.location, points, leg):
                break
            points.extend(leg)
            ends.add(len(points))
            start = points[-1]
            if scripted:
                wait = waypoint.wait_time_seconds
                if wait or waypoint.script_id:
                    break
            if len(points) >= SplineBuilder.MAX_ROUTE_POINTS:
                break

        if len(ends) == len(route):
            wait += final_wait
        spline = SplineBuilder.build_normal_spline(unit, points, speed, spline_flags, wait)
        spline.route_ends = ends
        return spline

    @staticmethod
    def _can_extend_route(origin, points, leg):
        # OnMonsterMove trims to the closest node, then skips it if the mover is already
        # past its outgoing plane. Keep turns that double back in separate packets.
        if len(points) + len(leg) > SplineBuilder.MAX_ROUTE_POINTS:
            return False
        # Changing the endpoint re-quantizes every preceding node. Test the decoded
        # coordinates, including the flat variant sent to observers of swimming units.
        end = leg[-1]
        starts = [(origin.x, origin.y, origin.z)]
        previous = None
        for point in points + leg:
            delta = Spline.ground_delta(end, point)
            if delta is None:
                return False
            x, y, z = end.x - delta[0] / 8, end.y - delta[1] / 8, end.z - delta[2] / 8
            if previous:
                px, py, pz = previous
                dx, dy = x - px, y - py
                if dx * dx + dy * dy <= 1 / 36:
                    return False
                # Observers may join anywhere along an earlier segment. Its endpoints
                # suffice because the outgoing plane test is linear along that segment.
                for sx, sy, sz in starts:
                    horizontal = dx * (px - sx) + dy * (py - sy)
                    if horizontal <= 0 or horizontal + (z - pz) * (pz - sz) <= 0:
                        return False
                starts.append(previous)
            previous = x, y, z
        return True

    @staticmethod
    def build_normal_spline(unit, points, speed, spline_flags=SplineFlags.SPLINEFLAG_RUNMODE, extra_time_seconds=0,
                            use_packed_deltas=False):
        if not unit.location.approximately_equals(points[0], 0.1):
            unit.location.face_point(points[0])

        return Spline(
            unit=unit,
            spline_type=SplineType.SPLINE_TYPE_NORMAL,
            spline_flags=spline_flags,
            speed=speed,
            spot=None,
            guid=unit.guid,
            facing=unit.location.o,
            points=points,
            extra_time_seconds=extra_time_seconds,
            use_packed_deltas=use_packed_deltas
        )

    @staticmethod
    def build_stop_spline(unit, extra_time_seconds=0):
        # Only update Z if not swimming, to avoid setting Z to the water bottom.
        if not unit.is_swimming():
            z, z_source = unit.get_map().calculate_z_for_object(unit)
            if z_source != ZSource.CURRENT_Z:
                unit.location.z = z

        return Spline(
            unit=unit,
            spline_type=SplineType.SPLINE_TYPE_STOP,
            spline_flags=SplineFlags.SPLINEFLAG_NONE,
            spot=unit.location,
            guid=unit.guid,
            facing=unit.location.o,
            points=[unit.location],
            extra_time_seconds=extra_time_seconds
        )

    @staticmethod
    def build_face_angle_spline(unit, angle, extra_time_seconds=0):
        # Server side.
        unit.location.face_angle(angle)

        return Spline(
            unit=unit,
            spline_type=SplineType.SPLINE_TYPE_FACING_ANGLE,
            spline_flags=SplineFlags.SPLINEFLAG_FACING,
            spot=unit.location,
            guid=unit.guid,
            facing=angle,
            points=[unit.location],
            extra_time_seconds=extra_time_seconds
        )

    @staticmethod
    def build_face_target_spline(unit, target, extra_time_seconds=0):
        # Server side.
        unit.location.face_point(target.location)

        return Spline(
            unit=unit,
            spline_type=SplineType.SPLINE_TYPE_FACING_TARGET,
            spline_flags=SplineFlags.SPLINEFLAG_TARGET,
            spot=unit.location,
            guid=target.guid,
            facing=unit.location.o,
            points=[unit.location],  # On its own axis.
            extra_time_seconds=extra_time_seconds
        )
