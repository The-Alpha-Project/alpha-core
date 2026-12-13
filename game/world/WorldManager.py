import _queue
import signal
import socket
import threading
import traceback
from time import time, sleep, monotonic
from typing import Any

from game.world.WorldServerTicker import WorldServerTicker
from database.world.WorldDatabaseManager import *
from game.world.WorldLoader import WorldLoader
from game.world.WorldSessionStateHandler import WorldSessionStateHandler
from game.world.managers.maps.InstancesManager import InstancesManager
from game.world.managers.maps.MapManager import MapManager
from game.world.managers.objects.units.player.PlayerManager import PlayerManager
from game.world.opcode_handling.Definitions import Definitions
from game.world.opcode_handling.HandlerValidator import HandlerValidator
from network.packet.PacketReader import *
from network.packet.PacketWriter import *
from network.sockets.SocketBuilder import SocketBuilder
from utils.Logger import Logger
from utils.ChatLogManager import ChatLogManager
from utils.constants.AuthCodes import AuthCode
from utils.constants.SaveCodes import SaveReason

STARTUP_TIME = time()
WORLD_ON = True
MAX_PACKET_BYTES = 4096
# The only opcodes the client sends from the character screen (CGlueMgr, CCharSelectInfo::GuildCallback asks the guild
# cache for the tabards), plus the connection's ping.
PRE_LOGIN_OPCODES = {OpCode.CMSG_CHAR_ENUM, OpCode.CMSG_CHAR_CREATE, OpCode.CMSG_CHAR_DELETE, OpCode.CMSG_PLAYER_LOGIN,
                     OpCode.CMSG_GUILD_QUERY, OpCode.CMSG_PING}
# A handler error no longer ends the session, a broken client or state still does after this many.
MAX_HANDLER_ERRORS = 20
MAX_SEND_BATCH_BYTES = 65536
MAX_PENDING_OUTGOING_PACKETS = 32768
MAX_PENDING_INCOMING_PACKETS = 4096
# A real client sends a few dozen packets per second. Far more is a broken or modified client, and every packet it sends
# is handled in Python on the interpreter lock shared with every other player and the world ticker.
PACKET_RATE_WINDOW_SECONDS = 5
MAX_PACKETS_PER_RATE_WINDOW = 5000


def get_seconds_since_startup():
    return time() - STARTUP_TIME


class WorldServerSessionHandler:
    def __init__(self, client_socket, client_address):
        self.client_socket = client_socket
        self.client_address = client_address

        # Disable Nagle for low latency. Buffer sizes are left to the OS, since setting them disables autotuning.
        self.client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        self.account_mgr = None
        self.last_bug_report_at = 0
        self.player_mgr: Optional[PlayerManager] = None
        self.keep_alive = False
        # One seed per connection, a captured login proof can't be replayed on another connection.
        self.server_seed = os.urandom(4)

        self.incoming_pending = _queue.SimpleQueue()
        self.outgoing_pending = _queue.SimpleQueue()

        self._receive_buffer = bytearray(MAX_PACKET_BYTES)
        self._receive_view = memoryview(self._receive_buffer)
        self._packet_window_start = monotonic()
        self._packet_window_count = 0

    def handle(self):
        try:
            if not WORLD_ON:
                return

            self.player_mgr = None
            self.account_mgr = None
            self.keep_alive = True

            if self.auth_challenge(self.client_socket):
                self.client_socket.settimeout(120)  # 2-minute timeout should be more than enough.

                incoming_thread = threading.Thread(target=self.process_incoming)
                incoming_thread.daemon = True
                incoming_thread.start()

                outgoing_thread = threading.Thread(target=self.process_outgoing)
                outgoing_thread.daemon = True
                outgoing_thread.start()

                while self.receive(self.client_socket) != -1 and self.keep_alive:
                    continue

        finally:
            self.disconnect()

    @staticmethod
    def save_characters(reason=SaveReason.MANUAL, allow_locked=False):
        WorldSessionStateHandler.save_characters(reason=reason, allow_locked=allow_locked)

    @staticmethod
    def disconnect_sessions():
        # Logouts already running in session threads would die with the process, let them finish saving first.
        deadline = time() + 10.0
        while time() < deadline and any(getattr(session.player_mgr, 'logout_in_progress', False)
                                        for session in WorldSessionStateHandler.get_world_sessions()):
            sleep(0.1)

        for session in WorldSessionStateHandler.get_world_sessions():
            # A single failing session must not stop the rest from being disconnected.
            try:
                # Read once, a logout on another thread can set it to None at any time.
                player_mgr = session.player_mgr
                if player_mgr and player_mgr.online and not player_mgr.logout_in_progress:
                    player_mgr.logout()
                session.disconnect()
            except Exception as ex:
                Logger.error(f'Error while disconnecting a session on shutdown: {ex}.')
                Logger.error(traceback.format_exc())

    def save_character(self):
        WorldSessionStateHandler.save_character(self.player_mgr)

    def enqueue_packets(self, packets):
        for packet in packets:
            self.enqueue_packet(packet)

    def enqueue_packet(self, data):
        if not self.keep_alive:
            return
        if self.outgoing_pending.qsize() < MAX_PENDING_OUTGOING_PACKETS:
            self.outgoing_pending.put_nowait(data)
            return
        # Client isn't reading what we send, drop it instead of growing the queue forever. Shutting the socket down
        # makes the session threads disconnect through their usual error paths.
        try:
            self.client_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def process_outgoing(self):
        try:
            while self.keep_alive:
                packet = self.outgoing_pending.get(block=True, timeout=None)
                # We've been blocking, by now keep_alive might be false.
                # data can be None if we shut down the thread.
                if not packet or not self.keep_alive:
                    continue
                # Coalesce whatever else is already queued into a single send, since with TCP_NODELAY each
                # sendall() would otherwise become its own syscall and TCP segment.
                batch = [packet]
                batch_size = len(packet)
                while batch_size < MAX_SEND_BATCH_BYTES:
                    try:
                        packet = self.outgoing_pending.get_nowait()
                    except _queue.Empty:
                        break
                    if not packet:
                        break
                    batch.append(packet)
                    batch_size += len(packet)
                if self.keep_alive:
                    self.client_socket.sendall(batch[0] if len(batch) == 1 else b''.join(batch))
        except OSError:
            self.disconnect()
        except Exception:
            # Any other error ended this thread silently, leaving a client that answers pings but receives nothing.
            Logger.error(traceback.format_exc())
            self.disconnect()
        finally:
            # Flush outgoing packets from the queue, if any.
            while not self.outgoing_pending.empty():
                self.outgoing_pending.get_nowait()

    # noinspection PyBroadException
    def process_incoming(self):
        handler_errors = 0
        try:
            while self.keep_alive:
                packet = self.incoming_pending.get(block=True, timeout=None)
                # We've been blocking, by now keep_alive might be false.
                if not packet or not self.keep_alive:  # Can be None if we shut down the thread.
                    break
                if not packet.opcode:
                    continue
                if not HandlerValidator.validate_opcode_packet_length(packet):
                    continue
                handler, found = Definitions.get_handler_from_packet(self, packet.opcode)
                if handler:
                    # World packets need a player in the world, they can arrive before the login or after a logout.
                    player_mgr = self.player_mgr
                    if packet.opcode not in PRE_LOGIN_OPCODES and (not player_mgr or player_mgr.logout_in_progress):
                        Logger.debug(f'[WorldServer] {self.client_address[0]} Ignoring {packet.opcode_str()}, no player.')
                        continue
                    try:
                        res = handler(self, packet)
                    except Exception:
                        handler_errors += 1
                        Logger.error(f'[WorldServer] {self.client_address[0]} Error while handling '
                                     f'{packet.opcode_str()}:\n{traceback.format_exc()}')
                        if handler_errors >= MAX_HANDLER_ERRORS:
                            break
                        continue
                    if res is None or res == 0:
                        Logger.debug(f'[WorldServer] {self.client_address[0]} Handling {packet.opcode_str()}')
                    elif res == 1:
                        Logger.debug(f'[WorldServer] {self.client_address[0]} Ignoring {packet.opcode_str()}')
                    elif res < 0:
                        break
                elif not found:
                    Logger.warning(f'[WorldServer] {self.client_address[0]} Received unknown data: {packet.data[:32]} ({len(packet.data)} bytes)')
        except:
            # Can be multiple since it includes handlers execution.
            Logger.error(traceback.format_exc())
        finally:
            # Flush incoming packets from the queue, if any.
            while not self.incoming_pending.empty():
                self.incoming_pending.get_nowait()

        # End this session.
        self.disconnect()

    def disconnect(self):
        # Avoid multiple calls.
        if not self.keep_alive:
            return
        self.keep_alive = False

        try:
            if self.player_mgr and self.player_mgr.online and not self.player_mgr.logout_in_progress:
                self.player_mgr.logout()
        except AttributeError:
            pass

        # Add signals to stop queues from handling packets.
        self.incoming_pending.put_nowait(None)
        self.outgoing_pending.put_nowait(None)

        WorldSessionStateHandler.remove(self)
        try:
            self.client_socket.shutdown(socket.SHUT_RDWR)
            self.client_socket.close()
        except OSError:
            pass

    # We handle auth_challenge before launching queue threads and anything else.
    def auth_challenge(self, sck):
        try:
            sck.settimeout(10)  # Set a 10-second timeout.
            sck.sendall(PacketWriter.get_packet(OpCode.SMSG_AUTH_CHALLENGE, self.server_seed))  # Request challenge
            reader = self.receive_client_message(sck)
            if reader and reader.opcode == OpCode.CMSG_AUTH_SESSION:
                handler, found = Definitions.get_handler_from_packet(self, reader.opcode)
                return handler(self, reader) == 0
            return False
        except socket.timeout:  # Can't check this inside Auth handler.
            try:
                data = pack('<B', AuthCode.AUTH_SESSION_EXPIRED)
                sck.sendall(PacketWriter.get_packet(OpCode.SMSG_AUTH_RESPONSE, data))
            except OSError:
                pass
            return False
        except (OSError, ConnectionResetError, ValueError):
            return False

    def receive(self, sck):
        try:
            reader = self.receive_client_message(sck)
            if reader:
                now = monotonic()
                reader.received_at = now
                if now - self._packet_window_start >= PACKET_RATE_WINDOW_SECONDS:
                    self._packet_window_start = now
                    self._packet_window_count = 0
                self._packet_window_count += 1
                if self._packet_window_count > MAX_PACKETS_PER_RATE_WINDOW:
                    Logger.warning(f'[WorldServer] {self.client_address[0]} sent too many packets, disconnecting.')
                    self.disconnect()
                    return -1
                # The handler thread isn't keeping up (flood or a stuck handler), don't buffer without limit.
                if self.incoming_pending.qsize() >= MAX_PENDING_INCOMING_PACKETS:
                    Logger.warning(f'[WorldServer] {self.client_address[0]} incoming queue is full, disconnecting.')
                    self.disconnect()
                    return -1
                self.incoming_pending.put(reader)
                # Data arriving proves the client is alive. The ticker kicks players 40 seconds after the last handled
                # ping, so a slow handler thread (database, lock) got live players kicked, all at once on a slow server.
                player_mgr = self.player_mgr
                if player_mgr:
                    player_mgr.last_ping = time()
            else:
                return -1
            return 0
        except (socket.timeout, OSError, ConnectionResetError, ValueError):
            self.disconnect()
            return -1

    def receive_client_message(self, sck):
        header_bytes = self.receive_all(sck, 6)  # 6 = header size
        if not header_bytes:
            return None

        reader = PacketReader(header_bytes)
        reader.data = self.receive_all(sck, int(reader.size))
        return reader

    def receive_all(self, sck, expected_size):
        if expected_size <= 0:
            return b''

        # Re-allocate if the requested size is larger than the pre-allocated buffer.
        if expected_size > len(self._receive_buffer):
            self._receive_buffer = bytearray(expected_size)
            self._receive_view = memoryview(self._receive_buffer)

        view = self._receive_view
        bytes_received = 0

        try:
            while bytes_received < expected_size:
                received = sck.recv_into(view[bytes_received:expected_size], expected_size - bytes_received)
                if not received:
                    return b''
                bytes_received += received

            return self._receive_buffer[:expected_size]
        except OSError:
            return b''

    @staticmethod
    def start_chat_logger():
        # Chat logging queue.
        if not config.Server.Logging.log_player_chat:
            return
        logging_thread = threading.Thread(target=ChatLogManager.process_logs)
        logging_thread.daemon = True
        logging_thread.start()

    @staticmethod
    def build_get_ticker():
        ticker = WorldServerTicker()
        # Checks often, but each player is only saved once per interval (see save_due_characters).
        ticker.add_task('Realm Saving', WorldSessionStateHandler.save_due_characters,
                        min(5.0, WorldSessionStateHandler.get_saving_interval()))
        ticker.add_task('Player', WorldSessionStateHandler.update_players, 0.1)
        ticker.add_task('Creature', MapManager.update_creatures, 0.2)
        ticker.add_task('Gameobject', MapManager.update_gameobjects, 1.0)
        ticker.add_task('Transport', MapManager.update_transports, 0.1)
        ticker.add_task('DynObject', MapManager.update_dynobjects, 1.0)
        ticker.add_task('Spawn', MapManager.update_spawns, 1.0)
        ticker.add_task('Corpse', MapManager.update_corpses, 10.0)
        ticker.add_task('Script/Event', MapManager.update_map_scripts_and_events, 1.0)
        ticker.add_task('Detection', MapManager.update_detection_range_collision, 1.0)
        ticker.add_task('Tile Loading', MapManager.initialize_pending_tiles, 0.1)
        ticker.add_task('Tile Unloading', MapManager.deactivate_cells, 300.0)
        ticker.add_task('Instance Unloading', InstancesManager.unload_empty_instances, 60.0)
        return ticker

    @staticmethod
    def start_world(shared_state: Any):
        signal.signal(signal.SIGINT, lambda signum, frame: setattr(shared_state, 'RUNNING', False))
        if not WorldLoader.load_data(shared_state=shared_state):
            Logger.info('World server turned off.')
            return

        # Start world ticker.
        ticker = WorldServerSessionHandler.build_get_ticker()
        ticker.start_tasks()
        ticker_thread = threading.Thread(target=ticker.run, args=(shared_state,))
        ticker_thread.daemon = True
        ticker_thread.start()

        # Chat logger.
        WorldServerSessionHandler.start_chat_logger()

        # Set ready.
        shared_state.WORLD_SERVER_READY = True

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
            try:
                server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            # Use SO_REUSEADDR if SO_REUSEPORT doesn't exist.
            except AttributeError:
                server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server_socket.bind((config.Server.Connection.WorldServer.host, config.Server.Connection.WorldServer.port))
            server_socket.listen()
            server_socket.settimeout(2)

            real_binding = server_socket.getsockname()
            Logger.success(f'[WorldServer] Started, listening on {real_binding[0]}:{real_binding[1]}')

            try:
                while WORLD_ON and shared_state.RUNNING:
                    client_socket, client_address = SocketBuilder.accept(server_socket, 'WorldServer')
                    if not client_socket:
                        continue
                    SocketBuilder.start_session(WorldServerSessionHandler, client_socket, client_address, 'WorldServer')
            except OSError:
                Logger.warning(traceback.format_exc())
            except KeyboardInterrupt:
                pass

        Logger.info('[WorldServer] Turned off.')
        ChatLogManager.exit()
        # Since only this process is able to see current world sessions, save characters and disconnect all sessions.
        WorldServerSessionHandler.save_characters(reason=SaveReason.SHUTDOWN, allow_locked=True)
        WorldServerSessionHandler.disconnect_sessions()
        ticker.stop()
        MapManager.shutdown_tile_loader()
