from game.world.managers.abstractions.Vector import Vector


class MovementWaypoint:
    def __init__(self, id_, x, y, z, orientation, wait_time_seconds, script_id=0):
        self.id = id_
        self.script_id = script_id
        self.location = Vector(x, y, z)
        self.orientation = orientation
        self.wait_time_seconds = wait_time_seconds  # On location wait time.
        # Ground following points of the leg to this waypoint, routes are fixed so they are computed once.
        self.leg_start = None
        self.leg_points = None

    def get_leg_points(self, unit, start):
        if not self.leg_points or self.leg_start.distance(start) > 1.0:
            points = unit.get_map().get_ground_points(start, self.location)
            # Map tile still loading, go straight this time.
            if not points:
                self.leg_points = None
                return [self.location]
            self.leg_start = start.copy()
            self.leg_points = points
        return self.leg_points
