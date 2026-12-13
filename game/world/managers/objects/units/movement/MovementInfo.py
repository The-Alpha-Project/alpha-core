from math import isfinite, sqrt
from struct import pack, unpack_from

from network.packet.PacketWriter import PacketWriter
from utils.constants.MiscCodes import MoveFlags
from utils.constants.OpCodes import OpCode

MOVE_MASK = MoveFlags.MOVEFLAG_MOVE_MASK | MoveFlags.MOVEFLAG_STRAFE_MASK
DESYNC_DISTANCE = 64.0
DESYNC_DISTANCE_SQ = DESYNC_DISTANCE ** 2
MAX_MOVEMENT_GAP = 5.0
MOVEMENT_JITTER_SECONDS = 0.05  # Server receive times can be closer together than client sends.
COLLISION_DETECTION = {OpCode.MSG_MOVE_COLLIDE_REDIRECT, OpCode.MSG_MOVE_COLLIDE_STUCK}


class MovementInfo:
    def __init__(self, world_object):
        self.owner = world_object
        # Internal
        self.transport = None
        self.moved = False
        self.turned = False
        self.jumped = False
        self.collided = False
        self.last_movement_time = None

    def update(self, reader, unit_mover):
        self.collided = reader.opcode in COLLISION_DETECTION

        # t 'Transport' followed by unit fields.
        t_id, t_x, t_y, t_z, t_o, x, y, z, o, pitch, movement_flags = unpack_from('<Q9fI', reader.data)

        # A NaN passes the distance check below (every comparison with NaN is false) and then breaks the cell lookup.
        if not isfinite(t_x + t_y + t_z + t_o + x + y + z + o + pitch):
            return None

        moved = bool(movement_flags & MOVE_MASK)
        if unit_mover is self.owner and self.owner.is_player():
            taxi = self.owner.pending_taxi_destination
            if not taxi:
                distance_sq = self.owner.location.distance_sqrd(x=x, y=y, z=z)
                if distance_sq > DESYNC_DISTANCE_SQ and not self._allows_long_move(reader, distance_sq, z, t_id):
                    return None
            # Idle time, taxi travel and transport offsets cannot extend the next move.
            self.last_movement_time = reader.received_at if moved and not taxi and not t_id else None

        # Valid placement, set unit fields.
        unit_mover.transport_id = t_id
        unit_mover.transport_location.x = t_x
        unit_mover.transport_location.y = t_y
        unit_mover.transport_location.z = t_z
        unit_mover.transport_location.o = t_o
        unit_mover.location.x = x
        unit_mover.location.y = y
        unit_mover.location.z = z
        unit_mover.location.o = o
        unit_mover.pitch = pitch
        unit_mover.movement_flags = movement_flags

        # Splines sent by the client are not used.
        self.owner.movement_spline = None

        self.jumped = reader.opcode == OpCode.MSG_MOVE_JUMP
        self.moved = moved
        self.turned = self.owner.movement_flags & MoveFlags.MOVEFLAG_TURN_MASK != 0

        self.owner.set_has_moved(has_moved=self.moved or self.jumped, has_turned=self.turned)

        if self.collided:
            self.owner.movement_flags |= MoveFlags.MOVEFLAG_REDIRECTED
        else:
            self.owner.movement_flags &= ~MoveFlags.MOVEFLAG_REDIRECTED

        # Cache transport / add passenger.
        if self.owner.transport_id and not self.transport:
            self._add_transport()
        # Leaving transport, flush and remove passenger.
        elif not self.owner.transport_id and self.transport:
            self._remove_transport()

        if self.transport:
            self.transport.calculate_passenger_position(self.owner)

        return self

    def _allows_long_move(self, reader, distance_sq, z, transport_id):
        # Preserve Vector.distance precision at the original 64-yard boundary.
        distance = round(sqrt(distance_sq), 3)
        if distance <= DESYNC_DISTANCE:
            return True
        if transport_id or abs(z - self.owner.location.z) > DESYNC_DISTANCE:
            return False
        if self.last_movement_time is None or reader.received_at is None:
            return False

        flags = self.owner.movement_flags
        if flags & MoveFlags.MOVEFLAG_SWIMMING:
            speed = self.owner.swim_speed
        elif flags & MoveFlags.MOVEFLAG_WALK:
            speed = self.owner.walk_speed
        else:
            speed = self.owner.running_speed

        # Use receipt times so handler backlog cannot inflate or compress the gap.
        gap = reader.received_at - self.last_movement_time
        return distance <= speed * min(gap + MOVEMENT_JITTER_SECONDS, MAX_MOVEMENT_GAP)

    def remove_from_transport(self):
        if not self.transport:
            return False
        self._remove_transport()
        return True

    def _add_transport(self):
        self.transport = self._get_transport()
        self.transport.add_passenger(self.owner)

    def _remove_transport(self):
        self.owner.transport_id = 0
        self.owner.transport_location.flush()
        self.transport.remove_passenger(self.owner)
        self.transport = None

    def _get_transport(self):
        map_ = self.owner.get_map()
        return map_.get_surrounding_gameobject_by_guid(self.owner, self.owner.transport_id)

    def _get_bytes(self):
        # Client seems to expect local coordinates in place of world coordinates for players on transports.
        location = self.owner.transport_location if self.transport else self.owner.location

        data = pack('<2Q9fI', self.owner.guid, self.owner.transport_id, self.owner.transport_location.x,
                    self.owner.transport_location.y, self.owner.transport_location.z, self.owner.transport_location.o,
                    location.x, location.y, location.z, location.o,
                    self.owner.pitch, self.owner.movement_flags)

        if self.owner.movement_spline:
            spline_bytes = self.owner.movement_spline.to_bytes()
            pack(f'<{len(spline_bytes)}s', spline_bytes)
        return data

    def send_surrounding_update(self, opcode=OpCode.MSG_MOVE_HEARTBEAT):
        movement_packet = PacketWriter.get_packet(opcode, self._get_bytes())
        self.owner.get_map().send_surrounding(movement_packet, self.owner, include_self=False)
