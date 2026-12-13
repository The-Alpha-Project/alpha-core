import time


class BaseMovement:
    def __init__(self, move_type, spline_callback, is_default=False):
        self.is_default = is_default
        self.move_type = move_type
        self.spline_callback = spline_callback
        self.speed_dirty = False
        self.spline = None
        self.unit = None
        self.last_change = time.time()

    def initialize(self, unit):
        self.unit = unit
        return True

    def update(self, now, elapsed):
        if not self.spline:
            return

        spline = self.spline
        # A facing command between ticks may already have advanced into the final wait.
        if spline.advanced_between_ticks:
            elapsed = max(0, elapsed - spline.advanced_between_ticks)
            spline.advanced_between_ticks = 0
        self._advance_spline(now, elapsed)
        if self.spline is spline and spline.is_complete():
            self.on_spline_finished()
            if self.spline is spline:
                self.spline = None

    def _advance_spline(self, now, elapsed):
        spline = self.spline
        # A tick can cross several ground samples and logical waypoints. Commit each
        # position before interpolating the remainder from the newly reached point.
        while self.spline is spline:
            step = elapsed
            if spline.route_ends and len(spline.pending_waypoints) > 1:
                until_next = spline.pending_waypoints[0].expected_timestamp - spline.total_waypoint_timer
                step = min(elapsed, max(0, until_next))
            changed, position, arrived = spline.update(step)
            if not changed:
                break
            remaining = len(spline.pending_waypoints)
            if arrived and spline.route_ends:
                if remaining:
                    # Face the outgoing segment without changing the cached route point.
                    position = position.copy()
                    position.face_point(spline.get_waypoint_location())
                arrived = len(spline.points) - remaining in spline.route_ends
            self.on_new_position(position, arrived, remaining)
            self.last_change = now
            elapsed -= step
            if elapsed <= 1e-9:
                break

    def _advance_route_to_now(self):
        now = time.time()
        elapsed = max(0, now - self.spline.last_updated_at)
        if elapsed:
            self._advance_spline(now, elapsed)
        return elapsed

    def interrupt_for_facing(self):
        spline = self.spline
        # Arrival facing can itself be triggered by _advance_spline. At that point
        # only a wait remains, so there is no movement to interrupt.
        if not spline.pending_waypoints:
            return
        elapsed = self._advance_route_to_now()
        if self.spline is not spline:
            return
        if not spline.pending_waypoints:
            spline.advanced_between_ticks = elapsed
            return
        # Detach first so reset only restores behavior state (fear, formation timers).
        self.spline = None
        if spline.route_ends:
            self.reset()

    def _reset_route(self):
        if self.spline:
            self._advance_route_to_now()
            self.spline = None

    def on_new_position(self, new_position, waypoint_completed, remaining_waypoints):
        self.unit.location = new_position.copy()
        self.unit.set_has_moved(has_moved=True, has_turned=False)

    def set_speed_dirty(self):
        self.speed_dirty = True

    def on_spline_finished(self):
        pass

    def on_movement_paused(self):
        pass

    def can_remove(self):
        pass

    def on_removed(self):
        pass

    def is_complete(self):
        return self.spline and self.spline.is_complete()

    def get_total_time_secs(self):
        return 0 if not self.spline else self.spline.get_total_time_secs()

    def get_total_time_ms(self):
        return 0 if not self.spline else self.spline.get_total_time_ms()

    def reset(self):
        pass
