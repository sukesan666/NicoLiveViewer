import copy
import json
import math
from pathlib import Path

DEFAULTS = {'font':'Meiryo','size':28,'delay':0.0,'enabled':True,'comment_renderer':'overlay','player_path':'','ffmpeg_path':'',
 'svp_enabled':False,'svp_player_path':'','fps':120,'theme':'dark','ui_scale':100,'volume':100,'muted':False,
 'quality':'best','language':'ja','ng_words':[],'ng_users':[],'comment_offset':0.0,'recording_dir':'',
 'max_jobs':16,'reconnect':True,'inhibit_sleep':False,'startup':False,'tray':False,
 'sound_play':'','sound_record':'','sound_volume':80,'quiet_enabled':False,'quiet_start':'22:00',
 'quiet_end':'07:00','notification_group_seconds':5,'windows_notifications':True,
 'live_notify_official':True,'live_notify_channels':True,'live_notify_users':True,
 'kick_mpc_be_path':'','login_browser':'auto','login_browser_path':'','kick_notify':True,'kick_follow_disabled':[],'kick_follow_auto_start':[],'twitcasting_follow_auto_start':[],
 'kick_auto_reload_subtitles':True,'kick_video_renderer':'madvr','kick_svp_mode':'keep',
 'kick_svp_filter':'vapoursynth','kick_svp_auto_start':True,'kick_svp_manager_path':'',
 'kick_fullscreen':False,'kick_monitor':0,'kick_auto_recover':True,'kick_close_on_end':True,'game_topmost':True,'game_display':'overlay',
 'kick_comments_enabled':True,'kick_show_special':True,'kick_comment_renderer':'overlay','kick_comment_mode':'flow',
 'kick_comment_font':'Meiryo','kick_comment_delay':0.0,'kick_comment_size':44,'kick_comment_duration':7.0,
 'kick_comment_lanes':12,'kick_comment_opacity':100,'kick_comment_outline':3,
 'kick_comment_fps':120,'kick_comment_show_author':False,'kick_comment_show_emotes':True,
 'kick_ng_words':[],'kick_ng_users':[],'kick_use_shared_ng_words':True,
 'kick_default_language':'',
 'kick_watch_tracking':True,'kick_auto_claim_rewards':True,'twitcasting_comments_enabled':True,'twitcasting_items_enabled':True,'twitcasting_notify':True,'twitcasting_svp_enabled':False,'twitcasting_quality':'high',
 'first_run_complete':False,'hide_anytime':False,
 'timeshift_auto':False,'timeshift_only':False,'timeshift_nightly':False,'reservation_budget':8,'reserve_lead_minutes':120}

LOGIN_BROWSERS=('auto','edge','chrome','chromium','brave')
KICK_VIDEO_RENDERERS=('keep','madvr','mpcvr')
KICK_SVP_MODES=('keep','first','all','off')
KICK_SVP_FILTERS=('avisynth','vapoursynth')
KICK_COMMENT_RENDERERS=('overlay','ass')
COMMENT_RENDERERS=('overlay','osd')
KICK_COMMENT_MODES=('flow','bottom')
TWITCASTING_QUALITIES=('high','medium','low')
# How a Niconico live game that starts is shown: laid over the player's
# video, in a window of its own, or not at all (the Game button still opens it).
GAME_DISPLAYS=('overlay','window','off')

def clean_settings(values, fonts=None):
    result=copy.deepcopy(DEFAULTS)
    if not isinstance(values,dict): return result
    for key in ('player_path','ffmpeg_path','svp_player_path','recording_dir','sound_play','sound_record',
                'kick_mpc_be_path','kick_svp_manager_path','login_browser_path'):
        value=values.get(key,values.get('record_dir','') if key=='recording_dir' else '')
        if isinstance(value,str) and '\x00' not in value: result[key]=value[:4096]
    for fkey,disallow in (('font','{}\\\r\n'),('kick_comment_font','{},\\\r\n')):
        name=values.get(fkey,'Meiryo')
        if isinstance(name,str) and 0<len(name)<100 and not any(c in name for c in disallow): result[fkey]=name
        if fonts and result[fkey] not in fonts: result[fkey]='Meiryo' if 'Meiryo' in fonts else fonts[0]
    for key,lo,hi in [('size',12,96),('delay',0,30),('fps',1,240),('volume',0,100),('comment_offset',-3600,3600),
                      ('max_jobs',1,16),('sound_volume',0,100),('notification_group_seconds',0,300),
                      ('kick_monitor',0,8),('kick_comment_delay',0.0,30.0),
                      ('kick_comment_size',12,120),('kick_comment_duration',2.0,20.0),
                      ('kick_comment_lanes',4,24),('kick_comment_opacity',10,100),
                      ('kick_comment_outline',0,8),('kick_comment_fps',1,240),
                      ('reservation_budget',1,100),('reserve_lead_minutes',40,1440)]:
        try:
            v=float(values.get(key,result[key]))
            if math.isfinite(v): result[key]=max(lo,min(hi,v))
        except (TypeError,ValueError,OverflowError): pass
    for key in ('size','fps','volume','max_jobs','sound_volume','notification_group_seconds',
                'kick_monitor','kick_comment_size','kick_comment_lanes','kick_comment_opacity',
                'kick_comment_outline','kick_comment_fps','reservation_budget','reserve_lead_minutes'):
        result[key]=int(result[key])
    for key in ('enabled','svp_enabled','muted','reconnect','inhibit_sleep','startup','tray','quiet_enabled','first_run_complete','hide_anytime','windows_notifications',
                        'live_notify_official','live_notify_channels','live_notify_users','kick_notify',
                        'kick_auto_reload_subtitles','kick_svp_auto_start','kick_fullscreen','kick_auto_recover','kick_close_on_end','game_topmost',
                        'kick_comments_enabled','kick_show_special','kick_comment_show_author','kick_comment_show_emotes',
                        'kick_use_shared_ng_words','kick_watch_tracking','kick_auto_claim_rewards','twitcasting_comments_enabled','twitcasting_items_enabled','twitcasting_notify','twitcasting_svp_enabled','timeshift_auto','timeshift_only','timeshift_nightly'):
        if isinstance(values.get(key),bool): result[key]=values[key]
    if values.get('login_browser') in LOGIN_BROWSERS: result['login_browser']=values['login_browser']
    if values.get('kick_video_renderer') in KICK_VIDEO_RENDERERS: result['kick_video_renderer']=values['kick_video_renderer']
    if values.get('kick_svp_mode') in KICK_SVP_MODES: result['kick_svp_mode']=values['kick_svp_mode']
    if values.get('kick_svp_filter') in KICK_SVP_FILTERS: result['kick_svp_filter']=values['kick_svp_filter']
    if values.get('kick_comment_renderer') in KICK_COMMENT_RENDERERS: result['kick_comment_renderer']=values['kick_comment_renderer']
    if values.get('comment_renderer') in COMMENT_RENDERERS: result['comment_renderer']=values['comment_renderer']
    if values.get('kick_comment_mode') in KICK_COMMENT_MODES: result['kick_comment_mode']=values['kick_comment_mode']
    if values.get('game_display') in GAME_DISPLAYS: result['game_display']=values['game_display']
    elif values.get('game_overlay') is True: result['game_display']='overlay'
    elif values.get('game_auto_open') is True: result['game_display']='window'
    if values.get('twitcasting_quality') in TWITCASTING_QUALITIES: result['twitcasting_quality']=values['twitcasting_quality']
    lang=values.get('kick_default_language')
    if isinstance(lang,str) and (lang=='' or (lang.isascii() and lang.isalpha() and len(lang)<=8)):
        result['kick_default_language']=lang.lower()
    if values.get('theme') in ('dark','light'): result['theme']=values['theme']
    if values.get('language') in ('ja','en'): result['language']=values['language']
    if str(values.get('ui_scale')) in tuple(str(n) for n in range(100,251,10)): result['ui_scale']=int(values['ui_scale'])
    quality=values.get('quality')
    if quality in ('best','worst','high','normal','low','audio_only','1080p','720p','480p','360p'): result['quality']=quality
    import re as _re
    for key in ('kick_follow_disabled','kick_follow_auto_start'):
        slugs=values.get(key,[])
        if isinstance(slugs,list):
            result[key]=list(dict.fromkeys(
                x.lower() for x in slugs[:2000]
                if isinstance(x,str) and _re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]{0,63}',x)))
    users=values.get('twitcasting_follow_auto_start',[])
    if isinstance(users,list):
        result['twitcasting_follow_auto_start']=list(dict.fromkeys(
            x.casefold() for x in users[:2000]
            if isinstance(x,str) and _re.fullmatch(r'(?:[a-z]{1,3}:)?[a-z0-9_][a-z0-9_-]{0,63}',x.casefold())))
    for key in ('ng_words','ng_users','kick_ng_words','kick_ng_users'):
        items=values.get(key,[])
        if isinstance(items,list): result[key]=list(dict.fromkeys(x[:200] for x in items[:1000] if isinstance(x,str) and x.strip()))
    for key in ('quiet_start','quiet_end'):
        v=values.get(key)
        if isinstance(v,str) and len(v)==5:
            try:
                h,m=map(int,v.split(':'))
                if 0<=h<24 and 0<=m<60: result[key]=f'{h:02}:{m:02}'
            except ValueError: pass
    return result

def load_settings(path):
    try: return clean_settings(json.loads(Path(path).read_text(encoding='utf-8')))
    except (OSError,ValueError): return clean_settings({})

def save_settings(path,values):
    from .preferences import atomic_json
    atomic_json(Path(path),clean_settings(values))
