import os
import socket
import struct
import sys
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

HEADER_FMT = "<Ii"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
TAG_HANDSHAKE = 4
TAG_COMMAND = 3
SENTINEL = "---CIV6_END---"
LOCK_FILE_PATH = os.environ.get(
    "CIV6_LOCK_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "civ6_tuner_4318.lock"),
)


class Civ6Tuner:
    def __init__(self, host=None, port=None, timeout=5.0):
        self.host = host or os.environ.get("CIV6_HOST", "127.0.0.1")
        self.port = int(port or os.environ.get("CIV6_PORT", "4318"))
        self.timeout = timeout
        self.sock = None
        self._lock_fh = None
        self.app_identity = None
        self.states = {}
        self.gamecore_idx = None
        self.ingame_idx = None

    def _acquire_lock(self, lock_timeout=60.0):
        parent = os.path.dirname(os.path.abspath(LOCK_FILE_PATH))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fh = open(LOCK_FILE_PATH, "a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()

        deadline = time.monotonic() + float(lock_timeout)
        while True:
            fh.seek(0)
            try:
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._lock_fh = fh
                return
            except OSError:
                if time.monotonic() >= deadline:
                    fh.close()
                    raise TimeoutError(
                        f"Timed out waiting {lock_timeout}s for FireTuner mutex lock: {LOCK_FILE_PATH}"
                    )
                time.sleep(0.15)

    def _release_lock(self):
        fh = self._lock_fh
        self._lock_fh = None
        if fh is not None:
            try:
                fh.seek(0)
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass

    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Connection closed by Civ 6")
            buf.extend(chunk)
        return bytes(buf)

    def send_msg(self, tag, payload):
        data = payload.encode("utf-8") + b"\x00"
        hdr = struct.pack(HEADER_FMT, len(data), tag)
        self.sock.sendall(hdr + data)

    def recv_msg(self, timeout=None):
        self.sock.settimeout(timeout if timeout is not None else self.timeout)
        try:
            hdr = self._recv_exact(HEADER_SIZE)
            length, tag = struct.unpack(HEADER_FMT, hdr)
            data = self._recv_exact(length)
            return tag, data.rstrip(b"\x00").decode("utf-8", errors="replace")
        except socket.timeout:
            return None

    def drain(self, timeout=0.3):
        msgs = []
        while True:
            m = self.recv_msg(timeout=timeout)
            if m is None:
                break
            msgs.append(m)
        return msgs

    def connect(self, lock_timeout=60.0):
        self._acquire_lock(lock_timeout=lock_timeout)
        try:
            last_exc = None
            for attempt in range(3):
                try:
                    self.sock = socket.create_connection(
                        (self.host, self.port), timeout=self.timeout
                    )
                    last_exc = None
                    break
                except OSError as exc:
                    last_exc = exc
                    if attempt < 2:
                        time.sleep(0.4)
            if last_exc is not None:
                raise last_exc

            self.drain(0.3)

            # 1. APP: handshake
            self.send_msg(TAG_HANDSHAKE, "APP:")
            app_msg = self.recv_msg(5.0)
            self.app_identity = app_msg[1] if app_msg else None

            # 2. LSQ: list Lua states
            self.send_msg(TAG_HANDSHAKE, "LSQ:")
            lsq_msg = self.recv_msg(5.0)
            tokens = []
            if lsq_msg:
                raw = lsq_msg[1]
                tokens = [s.strip() for s in raw.split("\x00") if s.strip()]
                if len(tokens) <= 1 and "\n" in raw:
                    tokens = [s.strip() for s in raw.split("\n") if s.strip()]

            self.states = {}
            i = 0
            while i + 1 < len(tokens):
                try:
                    idx = int(tokens[i])
                except ValueError:
                    i += 1
                    continue
                self.states[idx] = tokens[i + 1]
                i += 2

            self.gamecore_idx = None
            self.ingame_idx = None
            for idx, name in self.states.items():
                if name == "GameCore_Tuner" and self.gamecore_idx is None:
                    self.gamecore_idx = idx
                elif name == "InGame" and self.ingame_idx is None:
                    self.ingame_idx = idx

            return self.app_identity, self.states
        except Exception:
            self.close()
            raise

    def execute(self, state_idx, lua_code, timeout=5.0):
        wrapped = (
            f'local _ok, _err = pcall(function()\n{lua_code}\nend)\n'
            f'if not _ok then print("LUA_ERR|" .. tostring(_err)) end\n'
            f'print("{SENTINEL}")'
        )
        self.send_msg(TAG_COMMAND, f"CMD:{state_idx}:{wrapped}")
        lines = []
        while True:
            msg = self.recv_msg(timeout=timeout)
            if msg is None:
                break
            tag, payload = msg
            parts = payload.split("\x00")
            text = parts[-1] if parts else payload
            if ": " in text:
                prefix, rest = text.split(": ", 1)
                if (
                    prefix in ("GameCore_Tuner", "InGame", "Runtime Error", "Syntax Error")
                    or prefix.isidentifier()
                ):
                    text = rest
            if SENTINEL in text:
                before = text.split(SENTINEL)[0].strip()
                if before:
                    lines.append(before)
                break
            lines.append(text)
        return lines

    def read_game(self, lua_code, timeout=5.0):
        if self.gamecore_idx is None:
            raise RuntimeError("GameCore_Tuner state not found (is a game loaded?)")
        return self.execute(self.gamecore_idx, lua_code, timeout)

    def write_game(self, lua_code, timeout=5.0):
        if self.ingame_idx is None:
            raise RuntimeError("InGame state not found (is a game loaded?)")
        return self.execute(self.ingame_idx, lua_code, timeout)

    def close(self):
        try:
            if self.sock:
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None
        finally:
            self._release_lock()


if __name__ == "__main__":
    c = Civ6Tuner()
    try:
        ident, states = c.connect()
        print("APP:", ident)
        print("States count:", len(states))
        print("GameCore_Tuner:", c.gamecore_idx, "InGame:", c.ingame_idx)
        if c.gamecore_idx is not None:
            out = c.read_game("print('TURN=' .. tostring(Game.GetCurrentGameTurn()))")
            print("Read test:", out)
    finally:
        c.close()
