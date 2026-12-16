import json
import os
import socket
import stat
import threading
import time

class PlayerIPC:
    """One connection per player. A reader drains replies to avoid pipe deadlocks."""
    def __init__(self, path):
        self.path=path; self.file=None; self.reader=None; self.lock=threading.Lock(); self.closed=False
        self.read_lock=threading.RLock()
        self.properties={};self.buffer=b'';self.events=[]
        self._windows_pipe=None; self._sock=None

    def connect(self, stop=None, timeout=8):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline and not (stop and stop.is_set()):
            try:
                if os.name=='nt':
                    from .windows_pipe import WindowsPipe
                    self.file=self.reader=self._windows_pipe=WindowsPipe(self.path)
                elif hasattr(socket,'AF_UNIX') and stat.S_ISSOCK(os.stat(self.path).st_mode):
                    sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
                    try:
                        sock.connect(str(self.path))
                        self._sock=sock
                        self.file=sock.makefile('wb',buffering=0)
                        self.reader=sock.makefile('rb',buffering=0)
                    except OSError:
                        sock.close();raise
                else:
                    self.file=open(self.path,'r+b',buffering=0)
                    self.reader=os.fdopen(os.dup(self.file.fileno()),'rb',buffering=0)
                threading.Thread(target=self._drain,daemon=True).start()
                return
            except OSError: time.sleep(.1)
        raise TimeoutError('プレイヤーに接続できませんでした。')

    def _read_available(self):
        return self._windows_pipe.read_available() if self._windows_pipe else b''

    def server_process_id(self):
        if self._windows_pipe:
            return self._windows_pipe.server_process_id()
        if self._sock and hasattr(socket,'SO_PEERCRED'):
            import struct
            creds=self._sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize('3i'))
            return struct.unpack('3i',creds)[0]
        raise OSError('Windows player pipe is not connected')

    def _drain(self):
        try:
            if os.name=='nt':
                while not self.closed:
                    with self.read_lock:
                        if self.closed:break
                        data=self._read_available()
                        if data:self._consume(data)
                    if data is None:break
                    if not data:time.sleep(.01)
            else:
                while not self.closed:
                    data=self.reader.read(4096)
                    if not data:break
                    self._consume(data)
        except (OSError,ValueError): pass
        finally:
            if self.reader:
                try:self.reader.close()
                except OSError:pass

    def _consume(self,data):
        with self.read_lock:
            self.buffer+=data
            if len(self.buffer)>1024*1024:self.buffer=b'';return
            while b'\n' in self.buffer:
                line,self.buffer=self.buffer.split(b'\n',1)
                try:message=json.loads(line)
                except (ValueError,UnicodeError):continue
                if message.get('event')=='property-change':
                    self.properties[message.get('name')]=message.get('data')
                elif message.get('event') in ('end-file','seek','playback-restart'):
                    self.events.append(message)
                    self.events=self.events[-100:]

    def observe(self):
        for i,name in enumerate(('time-pos','duration','pause','seekable','eof-reached','volume','mute','paused-for-cache','core-idle','speed'),1):
            self.send(['observe_property',i,name])

    def snapshot(self):
        with self.read_lock:
            return self.properties.copy()

    def take_events(self):
        with self.read_lock:
            events,self.events=self.events,[]
        return events

    def send(self, command):
        data=(json.dumps({'command':command},ensure_ascii=False)+'\n').encode('utf-8')
        with self.lock:
            if not self.file or self.closed: raise OSError('Player is not connected')
            if os.name=='nt':
                with self.read_lock:
                    incoming=self._read_available()
                    if incoming:self._consume(incoming)
            self.file.write(data)

    def close(self):
        self.closed=True
        if self.file:
            try: self.file.close()
            except OSError: pass
        if self._sock:
            try: self._sock.close()
            except OSError: pass
        if self.reader is not None and self.reader is not self.file:
            # The POSIX fallback reader owns a dup'd fd; closing it is what
            # unblocks the drain thread. (On Windows reader IS file, and on
            # the socket path closing the makefile is harmless.)
            try: self.reader.close()
            except (OSError,ValueError): pass
