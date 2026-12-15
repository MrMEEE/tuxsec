"""
TuxSec Root Daemon (tuxsec-rootd)

Runs as root and exposes system management capabilities through a Unix
socket. It uses a modular architecture where each module provides
specific functionality (firewalld, SELinux, AIDE, etc.).

Security features:
- Only exposes well-defined module capabilities
- No arbitrary command execution
- Unix socket with strict permissions
- Request validation and sanitization
- SO_PEERCRED-based UID verification of connecting processes
- Per-command timeouts, connection/message/response size limits
- Replay protection via request_id tracking
- Dedicated audit log for every executed command
"""

import os
import sys
import socket
import signal
import logging
import json
import threading
import time
import struct
import pwd
import importlib
import pkgutil
import grp
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import Optional
import uuid

from .base_module import ModuleRegistry
from .protocol import Message, MessageType, CommandRequest, CommandResponse

# --- Hardening limits/defaults (see SECURITY_ENHANCEMENTS.md) -------------
MAX_MESSAGE_BYTES = 1 * 1024 * 1024        # 1MB - cap incoming request size
MAX_RESPONSE_BYTES = 10 * 1024 * 1024      # 10MB - cap outgoing response size
MAX_CONCURRENT_CONNECTIONS = 10            # concurrent client connections
COMMAND_TIMEOUT_SECONDS = 60               # per-command execution timeout
REPLAY_WINDOW_SECONDS = 300                # request_id replay-protection window


class RootDaemon:
    """Main daemon class for tuxsec-rootd."""
    
    def __init__(self, socket_path: str = "/var/run/tuxsec/rootd.sock"):
        self.socket_path = socket_path
        self.running = False
        self.server_socket: Optional[socket.socket] = None
        self.registry = ModuleRegistry()
        self.logger = self._setup_logging()
        self.audit_logger = self._setup_audit_logging()
        
        # Connection limiting
        self._connection_count = 0
        self._connection_lock = threading.Lock()
        
        # Replay protection: request_id -> first-seen timestamp
        self._seen_request_ids = {}
        self._seen_request_ids_lock = threading.Lock()
        
        # Bounded executor for per-command timeout enforcement. A stuck
        # module call leaks one worker thread rather than blocking the
        # daemon - acceptable since MAX_CONCURRENT_CONNECTIONS already
        # bounds how many client threads (and therefore command executions)
        # can be in flight at once.
        self._command_executor = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_CONNECTIONS, thread_name_prefix="tuxsec-rootd-cmd"
        )
        
        # Setup signal handlers
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)
    
    def _setup_logging(self) -> logging.Logger:
        """Setup logging configuration."""
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler('/var/log/tuxsec/rootd.log'),
                logging.StreamHandler(sys.stdout)
            ]
        )
        return logging.getLogger('tuxsec-rootd')
    
    def _setup_audit_logging(self) -> logging.Logger:
        """Setup a dedicated, separate audit log for every executed command.

        Kept on its own logger/handler (not mixed into the general daemon
        log) so it can be given its own retention/access policy. Uses the
        same directory as the general log, consistent with how
        install.sh/systemd units already manage /var/log/tuxsec permissions.
        """
        audit_logger = logging.getLogger('tuxsec-rootd.audit')
        audit_logger.setLevel(logging.INFO)
        audit_logger.propagate = False  # don't also emit to the general log/stdout
        handler = logging.FileHandler('/var/log/tuxsec/audit.log')
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
        audit_logger.addHandler(handler)
        return audit_logger
    
    def _load_modules(self):
        """Load and register all available modules dynamically."""
        self.logger.info("Loading modules...")
        
        # Import the modules package
        from . import modules
        
        # Get the modules directory path
        modules_path = Path(modules.__file__).parent
        
        # Discover all Python modules in the modules directory
        for importer, module_name, ispkg in pkgutil.iter_modules([str(modules_path)]):
            if module_name.startswith('_'):
                # Skip private modules
                continue
            
            try:
                # Import the module
                module = importlib.import_module(f'.modules.{module_name}', package='agent.rootd')
                
                # Find the module class (should end with 'Module')
                module_class = None
                for attr_name in dir(module):
                    if attr_name.endswith('Module') and not attr_name.startswith('_'):
                        attr = getattr(module, attr_name)
                        # Check if it's a class and not the base class
                        if isinstance(attr, type) and attr.__name__ != 'BaseModule':
                            module_class = attr
                            break
                
                if module_class:
                    # Instantiate and register the module
                    module_instance = module_class()
                    success, error = self.registry.register_module(module_instance)
                    if success:
                        self.logger.info(f"Loaded module: {module_name}")
                    else:
                        self.logger.warning(f"Could not register {module_name}: {error}")
                else:
                    self.logger.warning(f"No module class found in {module_name}")
                    
            except Exception as e:
                self.logger.warning(f"Could not load module {module_name}: {e}")
        
        self.logger.info(f"Loaded {len(self.registry.modules)} modules: {', '.join(self.registry.list_modules())}")
    
    def _setup_socket(self):
        """Setup the Unix socket."""
        # Remove existing socket if it exists
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        
        # Create directory if it doesn't exist
        socket_dir = os.path.dirname(self.socket_path)
        os.makedirs(socket_dir, mode=0o755, exist_ok=True)
        
        # Create Unix socket
        self.server_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server_socket.bind(self.socket_path)
        
        # Set socket permissions (owner: root, group: tuxsec, mode: 0660)
        os.chmod(self.socket_path, 0o660)
        
        # Change group ownership to 'tuxsec' group so tuxsec user can connect
        try:
            tuxsec_gid = grp.getgrnam('tuxsec').gr_gid
            os.chown(self.socket_path, -1, tuxsec_gid)
        except KeyError:
            self.logger.warning("Group 'tuxsec' not found, socket will be owned by root:root")
        
        self.server_socket.listen(5)
        self.logger.info(f"Listening on {self.socket_path}")
    
    def start(self):
        """Start the daemon."""
        self.logger.info("Starting tuxsec-rootd...")
        
        # Check if running as root
        if os.geteuid() != 0:
            self.logger.error("This daemon must be run as root")
            sys.exit(1)
        
        # Load modules
        self._load_modules()
        
        # Setup socket
        self._setup_socket()
        
        self.running = True
        self.logger.info("tuxsec-rootd started successfully")
        
        # Main loop
        self._run()
    
    def _run(self):
        """Main event loop."""
        while self.running:
            try:
                # Accept connections
                client_socket, _ = self.server_socket.accept()
                
                with self._connection_lock:
                    if self._connection_count >= MAX_CONCURRENT_CONNECTIONS:
                        self.logger.warning(
                            f"Rejecting connection: {MAX_CONCURRENT_CONNECTIONS} concurrent "
                            "connections already in progress"
                        )
                        try:
                            error = Message(type=MessageType.ERROR, request_id="unknown",
                                            data={'error': 'Server busy, too many concurrent connections'})
                            client_socket.sendall((error.to_json() + '\n').encode('utf-8'))
                        except Exception:
                            pass
                        client_socket.close()
                        continue
                    self._connection_count += 1
                
                # Handle in a thread
                thread = threading.Thread(
                    target=self._handle_client,
                    args=(client_socket,)
                )
                thread.daemon = True
                thread.start()
                
            except Exception as e:
                if self.running:
                    self.logger.error(f"Error accepting connection: {e}")
    
    def _get_peer_credentials(self, client_socket: socket.socket):
        """Return (pid, uid, gid) of the connecting process via SO_PEERCRED."""
        creds = client_socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        pid, uid, gid = struct.unpack('3i', creds)
        return pid, uid, gid
    
    def _is_authorized_uid(self, uid: int) -> bool:
        """Only the 'tuxsec' service user (or root, e.g. tuxsec-cli run by an
        administrator) may talk to the root daemon. Unix socket file-mode
        permissions (0660, group tuxsec) already gate this at connect() time;
        this is an explicit, defense-in-depth re-check of the actual
        connecting process identity rather than relying on group membership
        alone."""
        if uid == 0:
            return True
        try:
            return uid == pwd.getpwnam('tuxsec').pw_uid
        except KeyError:
            self.logger.warning("User 'tuxsec' not found; only root (uid 0) is authorized")
            return False
    
    def _handle_client(self, client_socket: socket.socket):
        """Handle a client connection."""
        try:
            # Verify the connecting process identity via SO_PEERCRED before
            # doing anything else with this connection.
            try:
                pid, uid, gid = self._get_peer_credentials(client_socket)
            except OSError as e:
                self.logger.error(f"Could not read peer credentials: {e}")
                return
            
            if not self._is_authorized_uid(uid):
                self.logger.warning(f"Rejected connection from unauthorized uid={uid} gid={gid} pid={pid}")
                try:
                    error = Message(type=MessageType.ERROR, request_id="unknown",
                                    data={'error': 'Unauthorized'})
                    client_socket.sendall((error.to_json() + '\n').encode('utf-8'))
                except Exception:
                    pass
                return
            
            # Receive data (bounded - reject oversized requests instead of
            # buffering unbounded attacker-controlled input)
            data = b""
            while True:
                chunk = client_socket.recv(4096)
                if not chunk:
                    break
                data += chunk
                
                if len(data) > MAX_MESSAGE_BYTES:
                    self.logger.warning(f"Rejecting oversized request from uid={uid} ({len(data)} bytes)")
                    try:
                        error = Message(type=MessageType.ERROR, request_id="unknown",
                                        data={'error': f'Request too large (max {MAX_MESSAGE_BYTES} bytes)'})
                        client_socket.sendall((error.to_json() + '\n').encode('utf-8'))
                    except Exception:
                        pass
                    return
                
                # Check if we have a complete message (ends with newline)
                if b'\n' in data:
                    break
            
            if not data:
                return
            
            # Decode and parse message
            message_str = data.decode('utf-8').strip()
            message = Message.from_json(message_str)
            
            # Validate message
            if not message.validate():
                response = Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': 'Invalid message format'}
                )
                client_socket.sendall((response.to_json() + '\n').encode('utf-8'))
                return
            
            # Replay protection: reject a request_id we've already processed
            # within the replay window.
            if self._is_replayed_request(message.request_id):
                self.logger.warning(f"Rejected replayed request_id={message.request_id} from uid={uid}")
                response = Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': 'Duplicate/replayed request_id'}
                )
                client_socket.sendall((response.to_json() + '\n').encode('utf-8'))
                return
            
            # Process message
            response = self._process_message(message, uid=uid)
            
            # Enforce a maximum response size rather than sending an
            # unbounded reply back to the client.
            response_json = response.to_json()
            if len(response_json.encode('utf-8')) > MAX_RESPONSE_BYTES:
                self.logger.error(
                    f"Response for request_id={message.request_id} exceeds {MAX_RESPONSE_BYTES} "
                    "bytes - rejecting instead of sending an oversized reply"
                )
                response = Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': f'Response too large (max {MAX_RESPONSE_BYTES} bytes)'}
                )
                response_json = response.to_json()
            
            # Send response
            client_socket.sendall((response_json + '\n').encode('utf-8'))
            
        except json.JSONDecodeError as e:
            self.logger.error(f"JSON decode error: {e}")
            error_response = Message(
                type=MessageType.ERROR,
                request_id="unknown",
                data={'error': 'Invalid JSON'}
            )
            client_socket.sendall((error_response.to_json() + '\n').encode('utf-8'))
        except Exception as e:
            self.logger.error(f"Error handling client: {e}")
        finally:
            client_socket.close()
            with self._connection_lock:
                self._connection_count -= 1
    
    def _is_replayed_request(self, request_id: str) -> bool:
        """Track recently-seen request_ids and reject duplicates within
        REPLAY_WINDOW_SECONDS. Prunes stale entries opportunistically."""
        now = time.time()
        with self._seen_request_ids_lock:
            # Prune old entries
            stale = [rid for rid, ts in self._seen_request_ids.items() if now - ts > REPLAY_WINDOW_SECONDS]
            for rid in stale:
                del self._seen_request_ids[rid]
            
            if request_id in self._seen_request_ids:
                return True
            self._seen_request_ids[request_id] = now
            return False
    
    def _process_message(self, message: Message, uid: int = -1) -> Message:
        """Process a message and return response."""
        try:
            msg_type = message.type
            
            if msg_type == MessageType.PING:
                return Message(
                    type=MessageType.SUCCESS,
                    request_id=message.request_id,
                    data={'pong': True}
                )
            
            elif msg_type == MessageType.LIST_MODULES:
                modules = self.registry.list_modules()
                return Message(
                    type=MessageType.SUCCESS,
                    request_id=message.request_id,
                    data={'modules': modules}
                )
            
            elif msg_type == MessageType.MODULE_INFO:
                module_name = message.data.get('module')
                if not module_name:
                    return Message(
                        type=MessageType.ERROR,
                        request_id=message.request_id,
                        data={'error': 'Module name is required'}
                    )
                
                module = self.registry.get_module(module_name)
                if not module:
                    return Message(
                        type=MessageType.ERROR,
                        request_id=message.request_id,
                        data={'error': f'Module not found: {module_name}'}
                    )
                
                return Message(
                    type=MessageType.SUCCESS,
                    request_id=message.request_id,
                    data={'module_info': module.get_info().to_dict()}
                )
            
            elif msg_type == MessageType.SYSTEM_INFO:
                # Shortcut to get system info
                module = self.registry.get_module('systeminfo')
                if not module:
                    return Message(
                        type=MessageType.ERROR,
                        request_id=message.request_id,
                        data={'error': 'System info module not available'}
                    )
                
                cmd = CommandRequest(module='systeminfo', action='get_info', parameters={})
                result = module.execute_command(cmd)
                
                return Message(
                    type=MessageType.SUCCESS if result.success else MessageType.ERROR,
                    request_id=message.request_id,
                    data=result.to_dict()
                )
            
            elif msg_type == MessageType.EXECUTE_COMMAND:
                return self._execute_command(message, uid=uid)
            
            else:
                return Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': f'Unknown message type: {msg_type}'}
                )
                
        except Exception as e:
            self.logger.error(f"Error processing message: {e}")
            return Message(
                type=MessageType.ERROR,
                request_id=message.request_id,
                data={'error': str(e)}
            )
    
    @staticmethod
    def _sanitize_params_for_audit(params: dict) -> dict:
        """Redact values of parameters whose name suggests sensitive content
        before writing them to the audit log."""
        sensitive_markers = ('password', 'secret', 'key', 'token', 'credential')
        sanitized = {}
        for k, v in (params or {}).items():
            if any(marker in k.lower() for marker in sensitive_markers):
                sanitized[k] = '***REDACTED***'
            else:
                sanitized[k] = v
        return sanitized
    
    def _execute_command(self, message: Message, uid: int = -1) -> Message:
        """Execute a module command."""
        command = None
        try:
            # Parse command request
            command = CommandRequest.from_dict(message.data)
            
            # Validate command (shape + module-declared capability/required
            # parameter checks - see BaseModule.validate_command)
            is_valid, error = command.validate()
            if not is_valid:
                return Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': error}
                )
            
            # Get module
            module = self.registry.get_module(command.module)
            if not module:
                return Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': f'Module not found: {command.module}'}
                )
            
            is_valid, error = module.validate_command(command)
            if not is_valid:
                return Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': error}
                )
            
            # Execute command with a bounded timeout so a stuck module call
            # can't hang the whole daemon indefinitely.
            self.logger.info(f"Executing: {command.module}.{command.action}")
            future = self._command_executor.submit(module.execute_command, command)
            try:
                result = future.result(timeout=COMMAND_TIMEOUT_SECONDS)
            except FutureTimeoutError:
                self.logger.error(
                    f"Command {command.module}.{command.action} timed out after "
                    f"{COMMAND_TIMEOUT_SECONDS}s"
                )
                self.audit_logger.info(json.dumps({
                    'uid': uid, 'module': command.module, 'action': command.action,
                    'params': self._sanitize_params_for_audit(command.parameters),
                    'success': False, 'error': 'timeout',
                }))
                return Message(
                    type=MessageType.ERROR,
                    request_id=message.request_id,
                    data={'error': f'Command timed out after {COMMAND_TIMEOUT_SECONDS} seconds'}
                )
            
            self.audit_logger.info(json.dumps({
                'uid': uid, 'module': command.module, 'action': command.action,
                'params': self._sanitize_params_for_audit(command.parameters),
                'success': result.success, 'error': result.error,
            }))
            
            return Message(
                type=MessageType.SUCCESS if result.success else MessageType.ERROR,
                request_id=message.request_id,
                data=result.to_dict()
            )
            
        except Exception as e:
            self.logger.error(f"Error executing command: {e}")
            if command is not None:
                self.audit_logger.info(json.dumps({
                    'uid': uid, 'module': command.module, 'action': command.action,
                    'params': self._sanitize_params_for_audit(command.parameters),
                    'success': False, 'error': str(e),
                }))
            return Message(
                type=MessageType.ERROR,
                request_id=message.request_id,
                data={'error': str(e)}
            )
    
    def _handle_shutdown(self, signum, frame):
        """Handle shutdown signal."""
        self.logger.info("Received shutdown signal")
        self.stop()
    
    def stop(self):
        """Stop the daemon."""
        self.logger.info("Stopping tuxsec-rootd...")
        self.running = False
        
        # Shutdown all modules
        self.registry.shutdown_all()
        
        # Shutdown the command-execution thread pool (don't block
        # indefinitely on any already-timed-out stuck module call)
        self._command_executor.shutdown(wait=False, cancel_futures=True)
        
        # Close socket
        if self.server_socket:
            self.server_socket.close()
        
        # Remove socket file
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        
        self.logger.info("tuxsec-rootd stopped")


def main():
    """Main entry point."""
    daemon = RootDaemon()
    daemon.start()


if __name__ == '__main__':
    main()
