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

def balloon_text(title,body):
    """Fit title/body into NOTIFYICONDATA szInfoTitle (64) / szInfo (256).

    The fields count UTF-16 code units, so astral characters (surrogate
    pairs) must be measured encoded, not by Python character count.
    """
    def fit(value,limit):
        text=str(value or '').strip()
        encoded=text.encode('utf-16-le','ignore')
        if len(encoded)<=limit*2: return text
        return encoded[:limit*2].decode('utf-16-le','ignore')
    return fit(title,63),fit(body,255)

TOAST_APP_ID='jp.nicoliveviewer.studio'

def toast_xml(title,body,image_path=None,hero=False,launch=None):
    """ToastGeneric XML; image becomes the app logo (and hero for thumbnails)."""
    from xml.sax.saxutils import escape,quoteattr
    # Control characters (possible in program titles) are not valid XML and
    # would make LoadXml fail, silently dropping the toast to the balloon.
    def clean(value):
        return ''.join(ch for ch in str(value or '') if ch in '\t\n\r' or ord(ch)>=0x20)
    lines=[clean(title).strip()]+[line for line in clean(body).splitlines() if line.strip()]
    texts=''.join(f'<text>{escape(line)}</text>' for line in lines if line)
    image=''
    if image_path:
        src=quoteattr(Path(image_path).resolve().as_uri())
        image=f'<image placement="appLogoOverride" hint-crop="none" src={src}/>'
        if hero:image+=f'<image placement="hero" src={src}/>'
    activation=''
    if launch:
        activation=f' launch={quoteattr(str(launch))} activationType="protocol"'
    return (f'<toast{activation}><visual><binding template="ToastGeneric">'
            f'{image}{texts}</binding></visual></toast>')

def _app_icon_path():
    try:
        from .playback import asset_path
        icon=asset_path('studio.ico')
        return icon if icon.is_file() else None
    except Exception:
        return None

def _toast_icon_path():
    """App icon for toasts: a PNG (toast images must be PNG/JPEG/GIF)."""
    try:
        from .playback import asset_path
        icon=asset_path('studio-toast.png')
        return icon if icon.is_file() else _app_icon_path()
    except Exception:
        return _app_icon_path()

def _webp_to_png(raw,ffmpeg_path):
    """PNG bytes for a WebP image (toasts cannot show WebP), or None."""
    if not ffmpeg_path or not Path(ffmpeg_path).is_file():return None
    try:
        result=subprocess.run(
            [str(ffmpeg_path),'-nostdin','-hide_banner','-loglevel','error','-f','webp_pipe','-i','pipe:0',
             '-frames:v','1','-f','image2pipe','-vcodec','png','pipe:1'],
            input=raw,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except (OSError,subprocess.SubprocessError):
        return None
    out=result.stdout
    return out if result.returncode==0 and out.startswith(b'\x89PNG') and len(out)<8*1024*1024 else None

def _thumbnail_file(url,ffmpeg_path=''):
    """Download (or reuse the disk cache) and return a local image path."""
    try:
        from .catalog import thumbnail_bytes,thumbnail_dir
        raw=thumbnail_bytes(url)
        if not raw:return None,None
        if raw[8:12]==b'WEBP':
            # Windows toasts silently drop WebP images (Kick icons are
            # WebP); convert, or skip so the next candidate is tried.
            raw=_webp_to_png(raw,ffmpeg_path)
            if not raw:return None,None
        suffix='.png' if raw.startswith(b'\x89PNG') else '.gif' if raw.startswith(b'GIF') else '.webp' if raw[8:12]==b'WEBP' else '.jpg'
        import hashlib
        folder=thumbnail_dir();folder.mkdir(parents=True,exist_ok=True)
        path=folder/('toast-'+hashlib.sha256(str(url).encode()).hexdigest()[:16]+suffix)
        if not path.is_file() or path.stat().st_size!=len(raw):
            # Write via a temp file so a concurrent toast never reads a
            # half-written image.
            tmp=path.with_name(path.name+f'.{os.getpid()}.{threading.get_ident()}.tmp')
            try:
                tmp.write_bytes(raw);tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
        else:
            # Refresh mtime so the 30-day thumbnail prune cannot delete the
            # image between writing the toast XML and Windows reading it.
            os.utime(path)
        return path,raw
    except Exception:
        return None,None

class _GUID(ctypes.Structure):
    _fields_=[('Data1',ctypes.c_ulong),('Data2',ctypes.c_ushort),('Data3',ctypes.c_ushort),('Data4',ctypes.c_ubyte*8)]
    def __init__(self,text):
        parts=text.strip('{}').split('-')
        super().__init__(int(parts[0],16),int(parts[1],16),int(parts[2],16),
                         (ctypes.c_ubyte*8)(*bytes.fromhex(parts[3]+parts[4])))

def _com_method(ptr,index,restype,argtypes):
    vtbl=ctypes.cast(ptr,ctypes.POINTER(ctypes.c_void_p))[0]
    address=ctypes.cast(vtbl,ctypes.POINTER(ctypes.c_void_p))[index]
    return ctypes.WINFUNCTYPE(restype,ctypes.c_void_p,*argtypes)(address)

def _com_release(ptr):
    if ptr:
        try:_com_method(ptr,2,ctypes.c_ulong,[])(ptr)
        except Exception:pass

def _hstring(text):
    combase=ctypes.windll.combase
    combase.WindowsCreateString.argtypes=[ctypes.c_wchar_p,ctypes.c_uint32,ctypes.POINTER(ctypes.c_void_p)]
    handle=ctypes.c_void_p()
    if combase.WindowsCreateString(text,len(text),ctypes.byref(handle))<0:raise OSError('WindowsCreateString failed')
    return handle

def _delete_hstring(handle):
    if handle:
        try:ctypes.windll.combase.WindowsDeleteString(handle)
        except Exception:pass

def _ensure_toast_shortcut():
    """Unpackaged toasts need a Start Menu shortcut carrying the AUMID."""
    appdata=os.getenv('APPDATA')
    if not appdata:return False
    folder=Path(appdata)/'Microsoft'/'Windows'/'Start Menu'/'Programs'
    shortcut=folder/'NicoLive Studio.lnk'
    if shortcut.is_file():return True
    ole32=ctypes.windll.ole32
    ole32.CoInitializeEx.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
    ole32.CoCreateInstance.argtypes=[ctypes.POINTER(_GUID),ctypes.c_void_p,ctypes.c_ulong,
                                     ctypes.POINTER(_GUID),ctypes.POINTER(ctypes.c_void_p)]
    initialized=ole32.CoInitializeEx(None,0x2)>=0  # COINIT_APARTMENTTHREADED
    link=None;store=None;persist=None
    try:
        link=ctypes.c_void_p()
        hr=ole32.CoCreateInstance(ctypes.byref(_GUID('{00021401-0000-0000-C000-000000000046}')),None,0x1,
                                  ctypes.byref(_GUID('{000214F9-0000-0000-C000-000000000046}')),ctypes.byref(link))
        if hr<0 or not link:return False
        set_path=_com_method(link,20,ctypes.c_long,[ctypes.c_wchar_p])
        if set_path(link,sys.executable)<0:return False
        if not getattr(sys,'frozen',False):
            set_args=_com_method(link,11,ctypes.c_long,[ctypes.c_wchar_p])
            set_args(link,'-m nicoview')
        icon=_app_icon_path()
        if icon:
            set_icon=_com_method(link,17,ctypes.c_long,[ctypes.c_wchar_p,ctypes.c_int])
            set_icon(link,str(icon),0)
        query=_com_method(link,0,ctypes.c_long,[ctypes.POINTER(_GUID),ctypes.POINTER(ctypes.c_void_p)])
        store=ctypes.c_void_p()
        if query(link,ctypes.byref(_GUID('{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}')),ctypes.byref(store))<0:return False
        class PROPERTYKEY(ctypes.Structure):
            _fields_=[('fmtid',_GUID),('pid',ctypes.c_ulong)]
        class PROPVARIANT(ctypes.Structure):
            _fields_=[('vt',ctypes.c_ushort),('reserved1',ctypes.c_ushort),('reserved2',ctypes.c_ushort),
                      ('reserved3',ctypes.c_ushort),('value',ctypes.c_wchar_p),('padding',ctypes.c_void_p)]
        key=PROPERTYKEY(_GUID('{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}'),5)  # PKEY_AppUserModel_ID
        variant=PROPVARIANT(31,0,0,0,TOAST_APP_ID,None)  # VT_LPWSTR
        set_value=_com_method(store,6,ctypes.c_long,[ctypes.POINTER(PROPERTYKEY),ctypes.POINTER(PROPVARIANT)])
        if set_value(store,ctypes.byref(key),ctypes.byref(variant))<0:return False
        commit=_com_method(store,7,ctypes.c_long,[])
        if commit(store)<0:return False
        persist=ctypes.c_void_p()
        if query(link,ctypes.byref(_GUID('{0000010B-0000-0000-C000-000000000046}')),ctypes.byref(persist))<0:return False
        folder.mkdir(parents=True,exist_ok=True)
        save=_com_method(persist,6,ctypes.c_long,[ctypes.c_wchar_p,ctypes.c_int])
        return save(persist,str(shortcut),1)>=0
    except Exception:
        return False
    finally:
        _com_release(persist);_com_release(store);_com_release(link)
        if initialized:
            try:ole32.CoUninitialize()
            except Exception:pass

def _show_winrt_toast(title,body,image_path=None,hero=False,launch=None):
    """Show a real Windows toast via WinRT COM (ctypes, no dependency)."""
    if not _ensure_toast_shortcut():return False
    try:ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(TOAST_APP_ID)
    except Exception:pass
    combase=ctypes.windll.combase
    combase.RoInitialize.argtypes=[ctypes.c_int]
    hr=combase.RoInitialize(1)  # RO_INIT_MULTITHREADED
    initialized=hr>=0
    if hr<0 and hr!=-2147417850:return False  # RPC_E_CHANGED_MODE: already STA, still usable
    strings=[];objects=[]
    try:
        def hstring(text):
            handle=_hstring(text);strings.append(handle);return handle
        def factory(class_name,iid):
            combase.RoGetActivationFactory.argtypes=[ctypes.c_void_p,ctypes.POINTER(_GUID),ctypes.POINTER(ctypes.c_void_p)]
            result=ctypes.c_void_p()
            if combase.RoGetActivationFactory(hstring(class_name),ctypes.byref(_GUID(iid)),ctypes.byref(result))<0 or not result:
                raise OSError('RoGetActivationFactory failed: '+class_name)
            objects.append(result);return result
        # XmlDocument + LoadXml
        combase.RoActivateInstance.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_void_p)]
        document=ctypes.c_void_p()
        if combase.RoActivateInstance(hstring('Windows.Data.Xml.Dom.XmlDocument'),ctypes.byref(document))<0 or not document:
            return False
        objects.append(document)
        query=_com_method(document,0,ctypes.c_long,[ctypes.POINTER(_GUID),ctypes.POINTER(ctypes.c_void_p)])
        document_io=ctypes.c_void_p()
        if query(document,ctypes.byref(_GUID('{6CD0E74E-EE65-4489-9EBF-CA43E87BA637}')),ctypes.byref(document_io))<0:
            return False
        objects.append(document_io)
        load_xml=_com_method(document_io,6,ctypes.c_long,[ctypes.c_void_p])
        if load_xml(document_io,hstring(toast_xml(title,body,image_path,hero,launch)))<0:return False
        # ToastNotification via its factory
        toast_factory=factory('Windows.UI.Notifications.ToastNotification',
                              '{04124B20-82C6-4229-B109-FD9ED4662B53}')
        create=_com_method(toast_factory,6,ctypes.c_long,[ctypes.c_void_p,ctypes.POINTER(ctypes.c_void_p)])
        toast=ctypes.c_void_p()
        if create(toast_factory,document,ctypes.byref(toast))<0 or not toast:return False
        objects.append(toast)
        # ToastNotificationManager.CreateToastNotifierWithId(AUMID), then Show
        manager=factory('Windows.UI.Notifications.ToastNotificationManager',
                        '{50AC103F-D235-4598-BBEF-98FE4D1A3AD4}')
        create_notifier=_com_method(manager,7,ctypes.c_long,[ctypes.c_void_p,ctypes.POINTER(ctypes.c_void_p)])
        notifier=ctypes.c_void_p()
        if create_notifier(manager,hstring(TOAST_APP_ID),ctypes.byref(notifier))<0 or not notifier:return False
        objects.append(notifier)
        show=_com_method(notifier,6,ctypes.c_long,[ctypes.c_void_p])
        return show(notifier,toast)>=0
    except Exception:
        return False
    finally:
        for obj in reversed(objects):_com_release(obj)
        for handle in strings:_delete_hstring(handle)
        if initialized:
            try:combase.RoUninitialize()
            except Exception:pass

def _icon_from_image_bytes(raw):
    """HICON from JPEG/PNG bytes via GDI+; caller destroys it."""
    try:
        gdiplus=ctypes.windll.gdiplus;ole32=ctypes.windll.ole32
        class StartupInput(ctypes.Structure):
            _fields_=[('version',ctypes.c_ulong),('callback',ctypes.c_void_p),
                      ('suppress_background',ctypes.c_int),('suppress_external',ctypes.c_int)]
        token=ctypes.c_size_t();startup=StartupInput(1,None,0,0)
        if gdiplus.GdiplusStartup(ctypes.byref(token),ctypes.byref(startup),None)!=0:return None
        stream=None;bitmap=None
        try:
            buffer=ctypes.create_string_buffer(raw,len(raw))
            ole32.CreateStreamOnHGlobal.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.POINTER(ctypes.c_void_p)]
            stream=ctypes.c_void_p()
            # Copy the bytes into an HGLOBAL so the stream owns its memory.
            kernel=ctypes.windll.kernel32
            kernel.GlobalAlloc.argtypes=[ctypes.c_uint,ctypes.c_size_t];kernel.GlobalAlloc.restype=ctypes.c_void_p
            kernel.GlobalLock.argtypes=[ctypes.c_void_p];kernel.GlobalLock.restype=ctypes.c_void_p
            kernel.GlobalUnlock.argtypes=[ctypes.c_void_p]
            handle=kernel.GlobalAlloc(0x2,len(raw))  # GMEM_MOVEABLE
            if not handle:return None
            locked=kernel.GlobalLock(handle)
            if not locked:
                kernel.GlobalFree(ctypes.c_void_p(handle));return None
            ctypes.memmove(locked,buffer,len(raw));kernel.GlobalUnlock(handle)
            if ole32.CreateStreamOnHGlobal(handle,1,ctypes.byref(stream))<0 or not stream:
                # fDeleteOnRelease only transfers ownership on success.
                kernel.GlobalFree(ctypes.c_void_p(handle));return None
            bitmap=ctypes.c_void_p()
            if gdiplus.GdipCreateBitmapFromStream(stream,ctypes.byref(bitmap))!=0 or not bitmap:return None
            icon=ctypes.c_void_p()
            if gdiplus.GdipCreateHICONFromBitmap(bitmap,ctypes.byref(icon))!=0 or not icon:return None
            return icon
        finally:
            if bitmap:gdiplus.GdipDisposeImage(bitmap)
            _com_release(stream)
            gdiplus.GdiplusShutdown(token)
    except Exception:
        return None

def _image_candidates(image_url):
    """Deduplicated tuple of non-empty candidate URLs (thumbnail -> icon)."""
    if not image_url:
        return ()
    if isinstance(image_url, str):
        return (image_url,) if image_url.strip() else ()
    if isinstance(image_url, (list, tuple)):
        return tuple(dict.fromkeys(u for u in image_url if isinstance(u, str) and u.strip()))
    return ()

class WindowsNotification:
    """Windows standard notification with an optional program thumbnail.

    Primary path is a real WinRT toast (ctypes COM, no extra dependency):
    playback/recording notifications carry the program thumbnail as the
    toast image, everything else carries the app icon. If WinRT or the
    AUMID shortcut is unavailable, it falls back to a Shell_NotifyIcon
    balloon with the same image as the balloon icon, which Windows 10/11
    surfaces as a standard toast and keeps in the notification center.
    Failures never propagate to the caller.
    """
    def __init__(self): self._last=None; self._lock=threading.Lock()
    def notify(self,title,body,settings=None,image_url=None,launch=None):
        try:
            settings=settings or {}
            if not settings.get('windows_notifications',True): return False
            if sys.platform!='win32': return False
            title=str(title or '').strip();body=str(body or '').strip()
            if not title and not body: return False
            try: group=float(settings.get('notification_group_seconds',5) or 0)
            except (TypeError,ValueError): group=0
            candidates=_image_candidates(image_url)
            image_key=candidates if len(candidates)>1 else (candidates[0] if candidates else None)
            with self._lock:
                current=time.monotonic()
                if group>0 and self._last is not None:
                    last_title,last_body,last_image,last_at,last_launch=(self._last+(None,))[:5]
                    if (title,body,image_key,launch)==(last_title,last_body,last_image,last_launch) and current-last_at<group: return False
                self._last=(title,body,image_key,current,launch)
            args=(title,body,image_key,launch) if launch else (title,body,image_key)
            threading.Thread(target=self._deliver,args=args,
                             kwargs={'ffmpeg_path':str(settings.get('ffmpeg_path','') or '')},
                             daemon=True,name='windows-notification').start()
            return True
        except Exception:
            return False
    @staticmethod
    def _deliver(title,body,image_url=None,launch=None,ffmpeg_path=''):
        image_path=None;image_bytes=None
        for url in _image_candidates(image_url):
            image_path,image_bytes=_thumbnail_file(url,ffmpeg_path)
            if image_path is not None:
                break
        if image_path is not None:
            if _show_winrt_toast(title,body,image_path,hero=True,launch=launch):return True
        elif _show_winrt_toast(title,body,_toast_icon_path(),launch=launch):
            return True
        return WindowsNotification._show(title,body,image_bytes)
    @staticmethod
    def _show(title,body,image_bytes=None):
        title,body=balloon_text(title,body)
        hwnd=None; owned_icon=None; balloon_icon=None; added=False; data=None
        try:
            user=ctypes.windll.user32; shell=ctypes.windll.shell32
            user.CreateWindowExW.argtypes=[wintypes.DWORD,wintypes.LPCWSTR,wintypes.LPCWSTR,wintypes.DWORD,
                ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,wintypes.HWND,wintypes.HMENU,
                wintypes.HINSTANCE,ctypes.c_void_p]
            user.CreateWindowExW.restype=wintypes.HWND
            # HWND_MESSAGE parent: a message-only window, never visible.
            hwnd=user.CreateWindowExW(0,'Static',None,0,0,0,0,0,wintypes.HWND(-3),None,None,None)
            if not hwnd: return False
            class NOTIFYICONDATA(ctypes.Structure):
                _fields_=[('cbSize',wintypes.DWORD),('hWnd',wintypes.HWND),('uID',wintypes.UINT),('uFlags',wintypes.UINT),('uCallbackMessage',wintypes.UINT),('hIcon',wintypes.HICON),('szTip',wintypes.WCHAR*128),('dwState',wintypes.DWORD),('dwStateMask',wintypes.DWORD),('szInfo',wintypes.WCHAR*256),('uTimeoutOrVersion',wintypes.UINT),('szInfoTitle',wintypes.WCHAR*64),('dwInfoFlags',wintypes.DWORD),('guidItem',ctypes.c_byte*16),('hBalloonIcon',wintypes.HICON)]
            data=NOTIFYICONDATA(); data.cbSize=ctypes.sizeof(data); data.hWnd=hwnd; data.uID=2
            user.LoadIconW.argtypes=[wintypes.HINSTANCE,ctypes.c_void_p]; user.LoadIconW.restype=wintypes.HICON
            data.hIcon=user.LoadIconW(None,ctypes.c_void_p(32512)); data.szTip='NicoLive Studio'
            icon=_app_icon_path()
            if icon:
                user.LoadImageW.argtypes=[wintypes.HINSTANCE,wintypes.LPCWSTR,wintypes.UINT,ctypes.c_int,ctypes.c_int,wintypes.UINT]
                user.LoadImageW.restype=wintypes.HANDLE
                owned_icon=user.LoadImageW(None,str(icon),1,32,32,0x10)
                if owned_icon: data.hIcon=owned_icon
            if image_bytes:
                balloon_icon=_icon_from_image_bytes(image_bytes)
            if balloon_icon:
                data.hBalloonIcon=balloon_icon
            elif owned_icon:
                data.hBalloonIcon=owned_icon
            # NIF_ICON|NIF_TIP, then NIM_MODIFY with NIF_INFO to show the balloon.
            data.uFlags=0x02|0x04
            if not shell.Shell_NotifyIconW(0,ctypes.byref(data)): return False
            added=True
            data.uFlags=0x02|0x04|0x10; data.szInfo=body; data.szInfoTitle=title
            # NIIF_USER|NIIF_LARGE_ICON shows the thumbnail / app icon.
            data.dwInfoFlags=0x04|0x20 if data.hBalloonIcon else 0x01
            if not shell.Shell_NotifyIconW(1,ctypes.byref(data)): return False
            time.sleep(6)
            return True
        except Exception:
            return False
        finally:
            try:
                if added and data is not None: ctypes.windll.shell32.Shell_NotifyIconW(2,ctypes.byref(data))
            except Exception: pass
            try:
                user=ctypes.windll.user32
                user.DestroyIcon.argtypes=[wintypes.HICON]
                if balloon_icon: user.DestroyIcon(balloon_icon)
                if owned_icon: user.DestroyIcon(owned_icon)
            except Exception: pass
            try:
                if hwnd: ctypes.windll.user32.DestroyWindow(hwnd)
            except Exception: pass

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
