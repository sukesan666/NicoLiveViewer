"""Windows integrations, activated only by explicit shell calls."""
import ctypes
from datetime import datetime
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
if sys.platform=='win32':
    from ctypes import wintypes


def in_quiet_hours(settings,now=None):
    if not settings.get('quiet_enabled',False): return False
    now=now or datetime.now()
    def minute(value):
        h,m=map(int,value.split(':')); return h*60+m
    try: start=minute(settings.get('quiet_start','22:00')); end=minute(settings.get('quiet_end','07:00'))
    except (ValueError,TypeError,AttributeError): return False
    current=now.hour*60+now.minute
    return start<=current<end if start<end else (current>=start or current<end) if start>end else False


def scaled_wav(path,volume):
    path=Path(path)
    if path.stat().st_size>10*1024*1024: raise ValueError('WAVは10MB以内にしてください')
    with wave.open(str(path),'rb') as source:
        params=source.getparams()
        if params.sampwidth not in (1,2,3,4) or params.framerate<=0 or params.nframes/params.framerate>60: raise ValueError('60秒以内のPCM WAVを指定してください')
        frames=source.readframes(params.nframes)
    gain=max(0,min(100,int(volume)))/100
    width=params.sampwidth
    if gain==1.0:
        data=frames
    elif width==2:
        import array
        samples=array.array('h'); samples.frombytes(frames[:len(frames)//2*2])
        if sys.byteorder!='little': samples.byteswap()
        scaled=array.array('h',[round(v*gain) for v in samples])
        if sys.byteorder!='little': scaled.byteswap()
        data=scaled.tobytes()
    elif width==1:
        data=bytes(max(0,min(255,round((v-128)*gain)+128)) for v in frames)
    else:
        data=bytearray(len(frames))
        for pos in range(0,len(frames),width):
            n=int.from_bytes(frames[pos:pos+width],'little',signed=True)
            n=round(n*gain)
            data[pos:pos+width]=n.to_bytes(width,'little',signed=True)
    output=io.BytesIO()
    with wave.open(output,'wb') as dest:
        dest.setparams(params); dest.writeframes(data)
    return output.getvalue()

class NotificationSound:
    def __init__(self): self.last_event=None; self._lock=threading.Lock()
    def notify(self,kind,settings,now=None):
        if kind not in ('play','record','both') or in_quiet_hours(settings,now): return False
        path=settings.get('sound_record' if kind in ('record','both') else 'sound_play','')
        if not path or not Path(path).is_file() or settings.get('sound_volume',80)<=0: return False
        if sys.platform!='win32' and not sys.platform.startswith('linux') and sys.platform!='darwin': return False
        try:
            with wave.open(path,'rb') as probe: params=probe.getparams()
        except (OSError,ValueError,wave.Error,EOFError): return False
        if params.sampwidth not in (1,2,3,4) or params.framerate<=0 or params.nframes/params.framerate>60: return False
        with self._lock:
            current=time.monotonic()
            if self.last_event is not None and current-self.last_event<float(settings.get('notification_group_seconds',5)): return False
            self.last_event=current
        volume=settings.get('sound_volume',80)
        def play():
            try: data=scaled_wav(path,volume)
            except (OSError,ValueError,wave.Error,EOFError): return
            if sys.platform=='win32':
                import winsound
                try: winsound.PlaySound(data,winsound.SND_MEMORY|winsound.SND_NODEFAULT)
                except RuntimeError: pass
            elif sys.platform=='darwin':
                if shutil.which('afplay'):
                    tmp=None
                    try:
                        with tempfile.NamedTemporaryFile(suffix='.wav',delete=False) as f:
                            tmp=Path(f.name); f.write(data)
                        subprocess.run(['afplay',str(tmp)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=65)
                    except (OSError,subprocess.SubprocessError): pass
                    finally:
                        if tmp: tmp.unlink(missing_ok=True)
            else:
                for cmd in (('paplay',),('aplay','-q')):
                    if shutil.which(cmd[0]):
                        try: subprocess.run(cmd,input=data,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=65)
                        except (OSError,subprocess.SubprocessError): pass
                        break
        threading.Thread(target=play,daemon=True,name='notification-sound').start()
        return True

class SleepInhibitor:
    def __init__(self): self.active=False; self._proc=None
    def set_active(self,active):
        if sys.platform=='win32':
            flags=0x80000000 | (0x00000001 if active else 0)
            if not ctypes.windll.kernel32.SetThreadExecutionState(flags): raise OSError('スリープ抑制を変更できません')
            self.active=bool(active); return True
        if sys.platform=='darwin' and shutil.which('caffeinate'):
            if active and (not self._proc or self._proc.poll() is not None):
                self._proc=subprocess.Popen(['caffeinate','-di','-w',str(os.getpid())],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            elif not active and self._proc:
                if self._proc.poll() is None: self._proc.terminate()
                self._proc=None
            self.active=bool(active); return True
        return False
    def close(self):
        if self.active: self.set_active(False)

def set_startup(enabled,command=None):
    if sys.platform=='win32':
        import winreg
        if enabled and command is None:
            command=subprocess.list2cmdline([sys.executable] if getattr(sys,'frozen',False) else [sys.executable,'-m','nicoview'])
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
            if enabled: winreg.SetValueEx(key,'NicoLiveViewer',0,winreg.REG_SZ,command)
            else:
                try: winreg.DeleteValue(key,'NicoLiveViewer')
                except FileNotFoundError: pass
        return
    if sys.platform=='darwin':
        plist=Path.home()/'Library'/'LaunchAgents'/'jp.nicoliveviewer.studio.plist'
        if enabled:
            args=[sys.executable] if getattr(sys,'frozen',False) else [sys.executable,'-m','nicoview']
            items=''.join(f'    <string>{a}</string>\n' for a in args)
            plist.parent.mkdir(parents=True,exist_ok=True)
            plist.write_text('<?xml version="1.0" encoding="UTF-8"?>\n'
                             '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                             '<plist version="1.0"><dict>\n'
                             '  <key>Label</key><string>jp.nicoliveviewer.studio</string>\n'
                             '  <key>ProgramArguments</key><array>\n'+items+'  </array>\n'
                             '  <key>RunAtLoad</key><true/>\n'
                             '</dict></plist>\n',encoding='utf-8')
        else:
            plist.unlink(missing_ok=True)
        return
    if sys.platform.startswith('linux'):
        import shlex
        autostart=Path(os.getenv('XDG_CONFIG_HOME') or (Path.home()/'.config'))/'autostart'/'nicoliveviewer.desktop'
        if enabled:
            if command is None:
                command=shlex.join([sys.executable] if getattr(sys,'frozen',False) else [sys.executable,'-m','nicoview'])
            autostart.parent.mkdir(parents=True,exist_ok=True)
            autostart.write_text(f'[Desktop Entry]\nType=Application\nName=NicoLive Studio\nExec={command}\nTerminal=false\n',encoding='utf-8')
        else:
            autostart.unlink(missing_ok=True)
        return
    raise OSError('Windows専用です')

class TrayIcon:
    """Native shell icon. Call start/stop on Tk's thread; callbacks run there.

    Uses the existing Tk HWND, polling callback messages by subclassing its
    window procedure. No persistent process or global user settings.

    The window procedure runs inside Tcl_DoOneEvent while tkinter has released
    the GIL. Calling any tkinter API from there aborts Python (PyEval_RestoreThread
    fatal error), so the procedure only records the click; a Tk timer handles it.
    """
    WM_CONTEXTMENU=0x007B; WM_LBUTTONUP=0x0202; WM_LBUTTONDBLCLK=0x0203; WM_RBUTTONUP=0x0205
    NIN_SELECT=0x0400; NIN_KEYSELECT=0x0401
    def __init__(self,on_show,on_quit,root=None):
        self.on_show=on_show; self.on_quit=on_quit; self.root=root
        self.active=False; self._old=None; self._proc=None
        self._owned_icon=None; self._pending=[]; self._poll_id=None; self._menu_open=False
    def _record(self,lparam):
        event=lparam&0xFFFF
        if event in (self.WM_LBUTTONUP,self.WM_LBUTTONDBLCLK,self.NIN_SELECT,self.NIN_KEYSELECT):self._pending.append('show')
        elif event in (self.WM_RBUTTONUP,self.WM_CONTEXTMENU):self._pending.append('menu')
    def _poll(self):
        self._poll_id=None
        if not self.active:return
        actions=set()
        while self._pending:actions.add(self._pending.pop(0))
        try:
            if 'menu' in actions:self.show_menu()
            elif 'show' in actions and self.on_show:self.on_show()
        finally:
            if self.active and self.root is not None:
                try:self._poll_id=self.root.after(100,self._poll)
                except Exception:self._poll_id=None
    def show_menu(self):
        if self._menu_open:return
        self._menu_open=True
        cmd=0
        try:
            user=ctypes.windll.user32
            user.CreatePopupMenu.restype=wintypes.HMENU; user.CreatePopupMenu.argtypes=[]
            user.AppendMenuW.restype=wintypes.BOOL
            user.AppendMenuW.argtypes=[wintypes.HMENU,wintypes.UINT,ctypes.c_size_t,wintypes.LPCWSTR]
            user.TrackPopupMenuEx.restype=wintypes.UINT
            user.TrackPopupMenuEx.argtypes=[wintypes.HMENU,wintypes.UINT,ctypes.c_int,ctypes.c_int,wintypes.HWND,ctypes.c_void_p]
            user.DestroyMenu.restype=wintypes.BOOL; user.DestroyMenu.argtypes=[wintypes.HMENU]
            user.SetForegroundWindow.restype=wintypes.BOOL; user.SetForegroundWindow.argtypes=[wintypes.HWND]
            user.PostMessageW.restype=wintypes.BOOL
            user.PostMessageW.argtypes=[wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM]
            class POINT(ctypes.Structure):
                _fields_=[('x',wintypes.LONG),('y',wintypes.LONG)]
            user.GetCursorPos.restype=wintypes.BOOL; user.GetCursorPos.argtypes=[ctypes.POINTER(POINT)]
            hMenu=user.CreatePopupMenu()
            if not hMenu:return
            from .i18n import tr
            try:
                user.AppendMenuW(hMenu,0x0000,1,tr('表示する'))
                user.AppendMenuW(hMenu,0x0800,0,None)
                user.AppendMenuW(hMenu,0x0000,2,tr('アプリを終了する'))
                pt=POINT(); user.GetCursorPos(ctypes.byref(pt))
                # Required so the menu closes when clicking elsewhere.
                user.SetForegroundWindow(self.hwnd)
                cmd=user.TrackPopupMenuEx(hMenu,0x0002|0x0100,pt.x,pt.y,self.hwnd,None)
                user.PostMessageW(self.hwnd,0,0,0)
            finally:
                user.DestroyMenu(hMenu)
        finally:
            self._menu_open=False
        self._pending.clear()  # clicks made while the menu was open
        if cmd==1 and self.on_show:self.on_show()
        elif cmd==2 and self.on_quit:self.on_quit()
    def start(self):
        if self.active: return True
        if sys.platform!='win32': return False
        import tkinter
        root=self.root or tkinter._default_root
        if root is None: raise RuntimeError('Tray requires a Tk root')
        self.root=root
        root.update_idletasks()
        user=ctypes.windll.user32
        user.GetParent.argtypes=[wintypes.HWND]; user.GetParent.restype=wintypes.HWND
        self.hwnd=user.GetParent(root.winfo_id()) or root.winfo_id()
        class NOTIFYICONDATA(ctypes.Structure):
            _fields_=[('cbSize',wintypes.DWORD),('hWnd',wintypes.HWND),('uID',wintypes.UINT),('uFlags',wintypes.UINT),('uCallbackMessage',wintypes.UINT),('hIcon',wintypes.HICON),('szTip',wintypes.WCHAR*128),('dwState',wintypes.DWORD),('dwStateMask',wintypes.DWORD),('szInfo',wintypes.WCHAR*256),('uTimeoutOrVersion',wintypes.UINT),('szInfoTitle',wintypes.WCHAR*64),('dwInfoFlags',wintypes.DWORD),('guidItem',ctypes.c_byte*16),('hBalloonIcon',wintypes.HICON)]
        self.data=NOTIFYICONDATA(); self.data.cbSize=ctypes.sizeof(self.data); self.data.hWnd=self.hwnd
        # NIF_MESSAGE|NIF_ICON only: no NIF_TIP/NIF_SHOWTIP, so no hover tooltip.
        self.data.uID=1; self.data.uFlags=0x01|0x02; self.data.uCallbackMessage=0x8000+81
        user.LoadIconW.argtypes=[wintypes.HINSTANCE,ctypes.c_void_p]; user.LoadIconW.restype=wintypes.HICON
        self.data.hIcon=user.LoadIconW(None,ctypes.c_void_p(32512)); self.data.szTip=''
        from .playback import asset_path
        icon=asset_path('studio.ico')
        if icon.is_file():
            user.LoadImageW.argtypes=[wintypes.HINSTANCE,wintypes.LPCWSTR,wintypes.UINT,ctypes.c_int,ctypes.c_int,wintypes.UINT]
            user.LoadImageW.restype=wintypes.HANDLE
            self._owned_icon=user.LoadImageW(None,str(icon),1,32,32,0x10)
            if self._owned_icon:self.data.hIcon=self._owned_icon
        PROC=ctypes.WINFUNCTYPE(ctypes.c_ssize_t,wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM)
        user.CallWindowProcW.argtypes=[ctypes.c_void_p,wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM]; user.CallWindowProcW.restype=ctypes.c_ssize_t
        setter=user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p)==8 else user.SetWindowLongW
        setter.argtypes=[wintypes.HWND,ctypes.c_int,ctypes.c_void_p]; setter.restype=ctypes.c_void_p
        self._setter=setter
        callback_message=self.data.uCallbackMessage
        def callback(hwnd,msg,wparam,lparam):
            if msg==callback_message:
                # Never touch tkinter here (see class docstring).
                self._record(lparam)
                return 0
            return user.CallWindowProcW(self._old,hwnd,msg,wparam,lparam)
        self._proc=PROC(callback); self._old=setter(self.hwnd,-4,ctypes.cast(self._proc,ctypes.c_void_p))
        if not self._old:
            self._release_icon();raise OSError('通知領域の操作を登録できません')
        shell=ctypes.windll.shell32
        shell.Shell_NotifyIconW(2,ctypes.byref(self.data))
        if not shell.Shell_NotifyIconW(0,ctypes.byref(self.data)):
            setter(self.hwnd,-4,self._old);self._old=None;self._release_icon();raise OSError('トレイアイコンを作成できません')
        # NOTIFYICON_VERSION_4 suppresses the standard tooltip unless NIF_SHOWTIP is set.
        self.data.uTimeoutOrVersion=4
        shell.Shell_NotifyIconW(4,ctypes.byref(self.data))
        self.active=True; self._pending.clear()
        self._poll_id=root.after(100,self._poll)
        return True
    def stop(self):
        if self._poll_id is not None and self.root is not None:
            try:self.root.after_cancel(self._poll_id)
            except Exception:pass
            self._poll_id=None
        if self.active:
            ctypes.windll.shell32.Shell_NotifyIconW(2,ctypes.byref(self.data))
            if self._old:self._setter(self.hwnd,-4,self._old);self._old=None
            self.active=False
        self._release_icon()
    def _release_icon(self):
        if self._owned_icon:
            ctypes.windll.user32.DestroyIcon.argtypes=[wintypes.HICON]
            ctypes.windll.user32.DestroyIcon(self._owned_icon);self._owned_icon=None
