from pathlib import Path
import os,sys,io,json,base64,time,urllib.request,math
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo
from overview_surface import overview_surface
from service_panel import PROVIDERS, current_services
from PIL import Image,ImageDraw,ImageFont
from paths import ART, DEMO, FIXTURES, REPO, STATE as W, bot_shares_path
sys.path.insert(0,str(REPO))
TZ=ZoneInfo(os.environ.get('ATELJE_TZ','UTC'))
names=['Claude Code','Codex','Grok','OpenAI API','Claude API','OpenRouter','GitHub','Vercel','ElevenLabs']
notes=['OpenAI Platform · Organization costs','Claude Console · Organization costs','OpenRouter · Account credits','GitHub · Actions billing','Vercel · Team usage','ElevenLabs · Subscription']
acc=['#efab89','#b5baff','#e5dfd0']
bg='#191919';fg='#f4f2ed';mut='#bebbb6'
def stamp(t):return datetime.fromtimestamp(t,TZ).strftime('%d %b %H:%M') if t else 'Unknown'
def reset_countdown(reset, as_of, *, compact=False):
 if not isinstance(reset,(int,float)) or not math.isfinite(reset) or reset<=0:
  return 'Reset time unknown'
 if reset<=as_of:
  return 'Awaiting reset update'
 seconds=reset-as_of
 if compact and seconds<60:
  return '<1m'
 minutes=int(seconds//60) if compact else math.ceil(seconds/60)
 days,minutes=divmod(minutes,24*60)
 hours,minutes=divmod(minutes,60)
 units=((days,'d'),(hours,'h'),(minutes,'m'))
 duration=' '.join(f'{n}{unit}' for n,unit in units if n)
 return duration if compact else 'Resets in '+duration
def valid(n):return isinstance(n,(int,float)) and math.isfinite(n) and 0<=n<=100
def demo_read():
 """Made-up readings from fixtures/demo-quota.json. Nothing here comes from a real account."""
 t=time.time();q=json.loads((FIXTURES/'demo-quota.json').read_text())
 def rows(name):return [(label,max(0,100-used),t+60*minutes,t,False) for label,used,minutes in q[name]]
 return t,[rows('claude'),rows('codex'),rows('grok')]
def read():
 if DEMO:return demo_read()
 try:from tools.epaper397.folio_host import grok
 except ImportError:grok=lambda:None
 d=json.load(urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8737/api/tokens',
  headers={'X-VibePulse-Accepts':'usage-totals'}),timeout=4))
 t=datetime.fromisoformat(d['at']).timestamp()
 def slot(k,label):
  n=d.get(k+'Pct');m=d.get(k+'ResetMin')
  return (label,max(0,100-n) if valid(n) else None,t+60*m if isinstance(m,(float,int)) and m>=0 else None,d.get(k+'ObservedAt'),bool(d.get(k+'Stale')))
 try:g=grok()
 except (KeyError,OSError,TypeError,ValueError):g=None
 return t,[[slot('claudeWeek','Weekly'),slot('claudeSession','Session'),slot('claudeModelWeek',(d.get('claudeModelWeekLabel') or 'Model week').replace(' · WEEK',' weekly').title())],[slot('codexWeek','Weekly'),slot('codexSession','Session')],[('Team weekly',100-g[1] if g and valid(g[1]) else None,g[2] if g else None,g[3] if g else None,False)]]
FONT_DIRS=[Path(p) for p in os.environ.get('ATELJE_FONT_DIR','').split(os.pathsep) if p]+[
 Path('/System/Library/Fonts/Supplemental'),Path('/System/Library/Fonts'),
 REPO/'tools/epaper397/fonts',Path('/usr/share/fonts/truetype/dejavu'),Path('C:/Windows/Fonts')]
def load_font(candidates,size):
 """First font that exists, as (file name, collection index) pairs. Falls back to Pillow's built-in face."""
 for directory in FONT_DIRS:
  for name,index in candidates:
   path=directory/name
   if path.is_file():
    try:return ImageFont.truetype(str(path),size,index=index)
    except OSError:pass
 return ImageFont.load_default(size)
def font(sz,bold=False,serif=False):
 if serif:names=[('Georgia Bold.ttf' if bold else 'Georgia.ttf',0),('IBMPlexSerif-Regular.ttf',0),('DejaVuSerif-Bold.ttf' if bold else 'DejaVuSerif.ttf',0)]
 else:names=[('Arial Bold.ttf' if bold else 'Arial.ttf',0),('IBMPlexSans-SemiBold.ttf' if bold else 'IBMPlexSans-Regular.ttf',0),('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf',0)]
 return load_font(names,sz)
@lru_cache(maxsize=128)
def display_font(size,style='medium'):
 if style=='serif':
  return load_font([('Baskerville.ttc',4),('IBMPlexSerif-Regular.ttf',0),('DejaVuSerif.ttf',0)],size)
 index={'medium':5,'demi':2,'regular':7}[style]
 heavy=style!='regular'
 return load_font([('Avenir Next.ttc',index),('IBMPlexSans-SemiBold.ttf' if heavy else 'IBMPlexSans-Regular.ttf',0),('DejaVuSans-Bold.ttf' if heavy else 'DejaVuSans.ttf',0)],size)
def narrow_font(size):
 return load_font([('Avenir Next Condensed.ttc',2),('IBMPlexSans-SemiBold.ttf',0),('DejaVuSansCondensed-Bold.ttf',0)],size)

def fitted_display(string,size,width,style='medium'):
 first=display_font(size,style)
 if first.getlength(string)<=width:return first
 return display_font(max(12,int(size*width/max(1,first.getlength(string)))),style)

def txt(d,x,y,s,sz,c=fg,bold=False,serif=False):d.text((x,y),s,font=font(sz,bold,serif),fill=c,anchor='lt')
def pct(n):return '—' if n is None else ('%.1f'%n).rstrip('0').rstrip('.')+'%'
def most_used(rows):
 known=[row for row in rows if row[1] is not None]
 fresh=[row for row in known if not row[4]]
 return max(fresh or known,key=lambda row:row[1]) if known else rows[0]
def featured_window(index, rows):
 if index==0:
  return next((row for row in rows if row[0]=='Weekly'),('Weekly',None,None,None,False))
 return most_used(rows)
LOGO_KEYS=['claude','codex','grok','openai','claude','openrouter','github','vercel','elevenlabs']
def placeholder_mark(label,size=96):
 """Neutral stand-in: a rounded square with the initial cut out. Real brand marks are not shipped."""
 mask=Image.new('L',(size,size),0);d=ImageDraw.Draw(mask)
 d.rounded_rectangle((4,4,size-5,size-5),size//5,fill=255)
 d.text((size/2,size/2),label[:1].upper(),font=load_font([('IBMPlexSans-SemiBold.ttf',0),('DejaVuSans-Bold.ttf',0)],size//2),fill=0,anchor='mm')
 im=Image.new('RGBA',(size,size),'#ffffff');im.putalpha(mask);return im
def logo(i):
 """Your own white-on-transparent mark from ATELJE_ART_DIR/logos/<key>.png, else a placeholder."""
 try:im=Image.open(ART/'logos'/(LOGO_KEYS[i]+'.png')).convert('RGBA')
 except OSError:im=placeholder_mark(names[i])
 if i==3:
  col=Image.new('RGBA',im.size,fg);col.putalpha(im.getchannel('A'));return col
 return im
def putlogo(im,i,x,y,n,light=False):
 l=logo(i)
 if i==2:
  ink=Image.new('RGBA',l.size,'#000000' if light else '#ffffff');ink.putalpha(l.getchannel('A'));l=ink
 if light and i not in (1,2):
  ink=Image.new('RGBA',l.size,'#293432');ink.putalpha(l.getchannel('A'));l=ink
 l.thumbnail((n,n),Image.Resampling.LANCZOS);im.paste(l,(x,y+(n-l.height)//2),l)
WORDMARKS={5:'openrouter',7:'vercel',8:'elevenlabs'}

@lru_cache(maxsize=6)
def official_mark(i,light):
 theme='light' if light else 'dark'
 try:return Image.open(ART/'logos'/f'{WORDMARKS[i]}-wordmark-{theme}.png').convert('RGBA')
 except OSError:
  mark=placeholder_mark(names[i],96)
  if light:
   dark=Image.new('RGBA',mark.size,'#1b1b1b');dark.putalpha(mark.getchannel('A'));mark=dark
  canvas=Image.new('RGBA',(520,96),(0,0,0,0));canvas.paste(mark,(0,0),mark)
  ImageDraw.Draw(canvas).text((112,48),names[i],font=display_font(60,'demi'),fill='#1b1b1b' if light else '#f4f2ed',anchor='lm')
  return canvas

def wordmark(im,i,x,y,width,height,light):
 mark=official_mark(i,light).copy()
 mark.thumbnail((width,height),Image.Resampling.LANCZOS)
 im.paste(mark,(x,y+(height-mark.height)//2),mark)

def bot_head(im,avatars,name,x,y,size,light):
 import re
 import unicodedata
 ascii_name=unicodedata.normalize('NFKD',name).encode('ascii','ignore').decode().lower()
 slug=re.sub(r'[^a-z0-9]+','-',ascii_name).strip('-')
 if light and slug+'-light' in avatars:slug+='-light'
 if slug not in avatars:
  # No supplied avatar: a plain disc with the bot's initial.
  d=ImageDraw.Draw(im);d.ellipse((x,y,x+size,y+size),fill='#8a847a' if light else '#4a4743')
  d.text((x+size/2,y+size/2),name[:1].upper(),font=font(size//2,True),fill='#ffffff',anchor='mm');return
 with Image.open(io.BytesIO(base64.b64decode(avatars[slug],validate=True))) as src:
  avatar=src.convert('RGBA')
  avatar=avatar.resize((size,size),Image.Resampling.LANCZOS)
  im.paste(avatar,(x,y),avatar)


def percent_bar(d,x,y,w,n,col,light=False):
 if n is None:return
 d.rounded_rectangle((x,y,x+w,y+11),4,fill='#999999' if light else '#777777')
 if n is not None and n>0:d.rounded_rectangle((x,y,x+max(2,int(w*n/100)),y+11),4,fill=col)
def service_view(name,row):
 metrics=row.get('metrics',{})
 state=row.get('reason') or row.get('state')
 labels={'fresh':'Connected','unconfigured':'Setup needed','unauthorized':'Access required',
         'permission_required':'Billing access required','billing_report_unavailable':'Report unavailable',
         'report_unavailable':'Report unavailable','unavailable':'Reading unavailable','stale':'Last known reading',
         'rate_limited':'Refresh delayed','no_matching_usage_rows':'No reported usage rows',
         'snapshot':'Account snapshot','user_read_required':'Enable User Read access'}
 status=labels.get(state,labels.get(row.get('state'),'Reading unavailable'))
 def value(key,unit=''):
  n=metrics.get(key)
  if not isinstance(n,(int,float)) or not math.isfinite(n):return '—'
  if unit=='date':return stamp(n)
  if unit=='month':return datetime.fromtimestamp(n,ZoneInfo('UTC')).strftime('%B %Y')
  if unit=='usd':
   if 0<n<.01:return '< $0.01'
   return '${:,.2f}'.format(n)
  return '{:,.2f}'.format(n).rstrip('0').rstrip('.')+unit
 month=value('period_start','month')
 if name=='openai_api':
  return ('API spend this month',value('spend','usd'),[('Credit balance','—'),('Billing period',month)],status)
 if name=='anthropic_api':
  return ('API spend this month',value('spend','usd'),[('Before credits',value('spend','usd')),('Credit balance','—'),('Billing period',month)],status)
 if name=='openrouter':
  spent=value('used','usd')
  if spent=='—' and value('balance','usd')!='—' and state=='fresh':status='Spend unavailable'
  return ('Total spent',spent,[('Purchased',value('purchased','usd')),('Credit balance',value('balance','usd'))],status)
 if name=='github':
  return ('Actions minutes',value('used_minutes'),[('Net cost',value('net_cost_usd','usd')),('Billing period',month)],status)
 if name=='vercel':
  return ('Fast Data Transfer',value('transfer_gb',' GB'),[('Billing period',month),('Included transfer','—')],status)
 return ('Credits used',value('used'),[('Allowance',value('limit')),('Credits left',value('remaining')),('Next reset',value('reset_at','date'))],status)

def create(t,windows,light=False,services=None,*,include_directory=False,atelier=False,now=None):
 as_of=t if now is None else now
 if services is None:services=current_services()
 # The token bridge and saved snapshots express subscription windows as percent remaining.
 usage_windows=[[(label,100-remaining if valid(remaining) else None,reset,seen,stale)
                 for label,remaining,reset,seen,stale in rows] for rows in windows]
 bg,fg,mut=('#f8f5ee','#232a29','#515e59') if light else ('#191919','#f4f2ed','#bebbb6')
 if atelier:
  from atelje_surface import PAPER, INK, WHITE, GRAY, DAY_INK, DAY_GRAY
  bg,fg,mut=(PAPER,DAY_INK,DAY_GRAY) if light else (INK,WHITE,GRAY)
 accents=['#904323','#404d98','#345c48'] if light else acc
 tile='#eae8df' if light else '#242424'
 def text(d,x,y,s,size,c=fg,bold=False,serif=False):
  txt(d,x,y,s,size,c,bold,serif)

 pages=[]
 def sheet():return Image.new('RGB',(1024,600),bg)
 def header(im,title,home=False,snapshot=True,back='Overview',reading_at=None):
  d=ImageDraw.Draw(im)
  if atelier:
   d.text((24,34),title,font=fitted_display(title,42,322,'serif'),fill=fg,anchor='lm')
  else:
   text(d,22,16,title,35,serif=True)
  if snapshot:
   timestamp = reading_at if reading_at is not None else t
   if atelier:
    text(d,360,25,stamp(timestamp),20,mut)
   else:
    caption = 'Read  ' if reading_at is not None else ('As of  ' if home else 'Snapshot  ')
    text(d,360,27,caption+stamp(timestamp)+' '+datetime.fromtimestamp(timestamp,TZ).tzname(),19,mut)
  offset=166 if home else 0
  # Both controls retain their full touch targets. Draw the small symbols on the page itself.
  if light:
   d.ellipse((727+offset,24,746+offset,43),fill=mut);d.ellipse((735+offset,20,752+offset,37),fill=bg)
  else:
   d.ellipse((730+offset,28,741+offset,39),outline=mut,width=2)
   for dx,dy in [(1,0),(-1,0),(0,1),(0,-1),(.7,.7),(-.7,.7),(.7,-.7),(-.7,-.7)]:
    d.line((736+offset+dx*9,34+dy*9,736+offset+dx*12,34+dy*12),fill=mut,width=2)
  text(d,757+offset,23 if atelier else 26,'Dark' if light else 'Light',24 if atelier else 20,mut)
  if not home:
   d.line(((893,28),(887,34),(893,40)),fill=fg,width=2)
   text(d,905,23 if atelier else 26,back,24 if atelier else 20)
  return d
 rail='#d7d2c7' if light else '#3f3e3b'
 if atelier:
  from atelje_detail import render as render_agent
  from atelje_service_detail import render as render_service
  from atelje_surface import home
  pages.append(home(t,usage_windows,services,light,as_of))
 else:
  featured=[featured_window(i,rows) for i,rows in enumerate(usage_windows)]
  weekly=all(row[0].lower() in ('weekly','team weekly') for row in featured)
  title=('Weekly usage' if weekly else 'Agent usage') if include_directory else 'Usage overview'
  im=overview_surface(light,include_directory).copy();d=header(im,title,True)
  ink='#262523' if light else '#f2efe8'
  for i,rows in enumerate(usage_windows):
   x=18+i*332;left=x+8
   putlogo(im,i,left,86,31,light)
   d.text((left+43,87),names[i],font=display_font(27,'demi'),fill=fg,anchor='lt')
   row=featured[i];label,used,reset,seen,stale=row
   numeral=pct(used).removesuffix('%')
   percent=display_font(30,'regular')
   unit_width=percent.getlength('%')+4 if used is not None else 0
   num_font=fitted_display(numeral,91,184-unit_width,'demi')
   tint=ink if i==2 else accents[i]
   d.text((left-2,212),numeral,font=num_font,fill=tint,anchor='ls')
   if used is not None:
    d.text((left+num_font.getlength(numeral)+1,211),'%',font=percent,fill=tint,anchor='ls')
   window='Weekly' if i==2 and label=='Team weekly' else label
   window_used=window+' usage'
   if not include_directory or not weekly:
    d.text((left,225),window_used,font=fitted_display(window_used,22,183),fill=fg,anchor='lt')
   if used is None or stale:
    s='No reading' if used is None else 'Last known'
    d.text((x+308,119),s,font=display_font(15),fill=mut,anchor='rt')
   elif used>=80:
    warning='Limit reached' if used==100 else 'Near limit'
    warn_color='#824408' if light else '#f5c788'
    f=display_font(16,'demi')
    start=round(x+308-f.getlength(warning))
    d.polygon([(start-16,130),(start-10,119),(start-4,130)],outline=warn_color,width=2)
    d.text((x+308,120),warning,font=f,fill=warn_color,anchor='rt')
   if used is not None:
    d.line((left,256,left+287,256),fill=rail,width=3)
    if used>0:
     stop=left+max(1,int(287*used/100))
     d.line((left,256,stop,256),fill=tint,width=3)
   d.text((left,272),reset_countdown(reset,as_of),font=display_font(19),fill=fg,anchor='lt')
   model_week=next((r for r in rows if r[0] not in ('Session','Weekly')),None) if i==0 else None
   if model_week:
    label,value,_,_,model_stale=model_week
    model_label=label.replace(' Weekly',' weekly')
    model_reading=pct(value)+' used' if value is not None else 'No reading'
    if model_stale:model_reading+=' · stale'
    d.text((left,307),model_label,font=fitted_display(model_label,19,148),fill=fg,anchor='lt')
    d.text((left+287,307),model_reading,font=fitted_display(model_reading,20,132,'demi'),fill=tint if value is not None else mut,anchor='rt')
   elif not include_directory:
    seen_text='Read '+stamp(seen) if seen else 'Reading time unknown'
    secondary=[r[0]+' '+pct(r[1]) for r in rows if r!=row and r[1] is not None and not r[4]]
    footer=seen_text+('   ·   '+'   '.join(secondary) if secondary else '')
    if display_font(16).getlength(footer)>295:footer=seen_text
    d.text((left,310),footer,font=display_font(16),fill=mut,anchor='lt')

  if include_directory:
   router=services.get('openrouter',{})
   _,spent,_,_=service_view('openrouter',router)
   subtitle='OpenRouter · '+spent+' spent' if spent!='—' else ''
   if subtitle and router.get('state')=='stale':subtitle+=' · last known'
   d.text((26,442 if subtitle else 455),'Services',font=display_font(49,'serif'),fill=ink,anchor='lt')
   if subtitle:d.text((28,512),subtitle,font=display_font(22),fill=mut,anchor='lt')
   for j,i in enumerate((6,7,8)):
    putlogo(im,i,784+52*j,459,27,light)
   d.line([(972,462),(982,472),(972,482)],fill=mut,width=2)
  else:
   router=services.get('openrouter',{})
   metric,spent,details,status=service_view('openrouter',router)
   wordmark(im,5,26,366,215,31,light)
   d.line([(411,374),(417,380),(411,386)],fill=mut,width=2)
   d.text((26,420),metric,font=display_font(22),fill=fg,anchor='lt')
   if spent!='—':
    d.text((22,517),spent,font=fitted_display(spent,86,395,'serif'),fill=ink,anchor='ls')
   else:
    d.text((26,497),'No reading',font=display_font(38),fill=mut,anchor='ls')
   balance=dict(details)['Credit balance']
   if balance!='—':
    d.text((26,533),balance+' available',font=fitted_display(balance+' available',23,392),fill=fg,anchor='lt')
   else:
    d.text((26,533),status,font=display_font(21),fill=mut,anchor='lt')
   read_at=router.get('observed_at')
   if read_at:
    label='Last known' if router.get('state')=='stale' else 'Snapshot' if router.get('state')=='snapshot' else 'Read'
    d.text((26,572),label+'  '+stamp(read_at),font=display_font(16),fill=mut,anchor='lt')

   for j,i in enumerate((3,4,6,7,8)):
    y=348+50*j
    if i in WORDMARKS:
     wordmark(im,i,471,y+12,158,26,light)
    else:
     putlogo(im,i,471,y+12,26,light)
     d.text((511,y+14),names[i],font=display_font(21,'demi'),fill=fg,anchor='lt')
    key=PROVIDERS[i-3];row=services.get(key,{})
    metric,val,_,status=service_view(key,row)
    if val=='—':
     value={'Setup needed':'Connect billing','Billing access required':'Allow billing access',
            'Enable User Read access':'Enable User Read'}.get(status,status)
    else:
     units={3:' this month',4:' this month',6:' min used',7:'',8:' credits used'}
     value=val+units[i]+(' · stale' if row.get('state')=='stale' else '')
    d.text((975,y+15),value,font=fitted_display(value,19,276),fill=mut if val=='—' else fg,anchor='rt')
    d.line([(992,y+21),(997,y+26),(992,y+31)],fill=mut,width=2)
    if j<4:d.line((470,y+49,1000,y+49),fill=rail)
  pages.append(im)
 rule='#cec9bf' if light else '#555555'
 for i,name in enumerate(names):
  agent=i<3
  if atelier:
   if agent:
    pages.append(render_agent(t,usage_windows[i],i,light,header,as_of))
   else:
    pages.append(render_service(t,i,services.get(PROVIDERS[i-3],{}),light,header))
   continue
  if i==2:
   report=json.loads(bot_shares_path().read_text())
   seen_at=datetime.fromisoformat(report['reported_at']).astimezone(TZ)
   _,used,reset,observed,stale=usage_windows[i][0]
   im=sheet();d=header(im,'Grok Bot',snapshot=False,back='Home' if atelier else 'Overview')
   d.line((24,72,1000,72),fill=rule)
   text(d,31,98,'Team weekly used',21,mut)
   text(d,26,132,pct(used),67,accents[i],True)
   text(d,520,105,reset_countdown(reset,as_of),25)
   text(d,520,151,('Last known  ' if stale else 'Read  ')+stamp(observed),20,mut)
   d.line((24,208,1000,208),fill=rule)
   text(d,29,226,'Share of this week’s bot usage',31,serif=True)
   shares=report['shares']
   rows_per_column=(len(shares)+1)//2
   row_height=min(65,266//rows_per_column)
   avatar_size=min(46,row_height-8)
   for j,(bot,share) in enumerate(shares):
    x=30+(j//rows_per_column)*502
    y=270+(j%rows_per_column)*row_height
    bot_head(im,report['avatars'],bot,x,y+(row_height-avatar_size)//2,avatar_size,light)
    text(d,x+avatar_size+15,y+(row_height-24)//2,bot,25,bold=True)
    d.text((x+461,y+(row_height-24)//2),pct(share),font=font(26,True),fill=fg,anchor='rt')
    d.line((x,y+row_height-1,x+461,y+row_height-1),fill=rule)
   text(d,30,555,report['source'],20,mut)
   d.text((991,555),seen_at.strftime('%d %b %Y · %H:%M %Z'),font=font(20),fill=mut,anchor='rt')
   pages.append(im)
   continue
  im=sheet();d=header(im,'Subscription' if agent else 'Credits & services',snapshot=agent,
                      back='Home' if atelier else ('Services' if include_directory and not agent else 'Overview'))
  d.line((24,72,1000,72),fill=rule)
  if agent:d.line((442,103,442,502),fill=rule)
  if not agent:
   # A quiet service-specific ground keeps the official marks and account data distinct.
   paper=['#e5ebe6','#f2e4db','#ece4f5','#e8e6ee','#e8e8e5','#f1e5db']
   panel=paper[i-3] if light else tile
   d.rounded_rectangle((19,90,426,506),radius=14,fill=panel)
  if i in WORDMARKS:
   wordmark(im,i,39,125,327,53,light)
  else:
   putlogo(im,i,32,112,48,light)
   text(d,96,119,name,34,bold=True)
  if agent:
   rows=usage_windows[i]
   label,n,reset,seen,stale=featured_window(i,rows)
   text(d,32,209,'Weekly usage' if i==0 else label+' used',26,mut)
   text(d,27,259,pct(n),99,accents[i],True)
   percent_bar(d,33,385,361,n,accents[i],light)
   text(d,32,425,reset_countdown(reset,as_of),23)
   if stale:text(d,32,465,'Last known reading',19,mut)
   text(d,473,108,'Quota windows',34,serif=True)
   source='Mac tokenserver'
   foot='Subscription allowance'
   for j,(label,n,reset,seen,stale) in enumerate(rows):
    y=175+j*115
    text(d,474,y,label+(' · stale' if stale else ''),24,bold=True)
    value=pct(n)+' used' if n is not None else 'No reading'
    d.text((992,y),value,font=font(23,True),fill=accents[i],anchor='rt')
    text(d,474,y+37,reset_countdown(reset,as_of),19,mut)
    text(d,474,y+63,'Last reading  '+stamp(seen),19,mut)
    if j<len(rows)-1:d.line((474,y+92,993,y+92),fill=rule)
  else:
   key=PROVIDERS[i-3];row=services.get(key,{})
   metric,value,rows,status=service_view(key,row)
   text(d,39,242,metric,27,mut)
   if value=='—':
    text(d,37,313,'No reading',45,mut)
   else:
    size=min(64,int(64*355/max(1,font(64,True).getlength(value))))
    text(d,36,310,value,size,fg,True)
   d.line((40,416,403,416),fill=rule)
   d.ellipse((41,452,51,462),outline=mut,width=2)
   text(d,65,447,status,22,mut)
   text(d,473,108,'Billing details',34,serif=True)
   for j,(label,value) in enumerate(rows):
    y=194+j*93
    text(d,474,y,label,24)
    size=min(28,int(28*235/max(1,font(28,True).getlength(value))))
    d.text((987,y-1),value,font=font(size,True),fill=fg,anchor='rt')
    d.line((474,y+51,993,y+51),fill=rule)
   if row.get('observed_at'):foot='Read  '+stamp(row['observed_at'])
   elif row.get('checked_at'):foot='Checked  '+stamp(row['checked_at'])
   else:foot='No reading yet'
   source=row.get('source') or notes[i-3]
  d.line((24,530,1000,530),fill=rule)
  text(d,30,555,source,21,mut)
  d.text((992,555),foot,font=font(19),fill=mut,anchor='rt')
  pages.append(im)
 if include_directory:
  im=sheet();d=header(im,'Services',snapshot=False,back='Home' if atelier else 'Overview')
  d.line((24,69,1000,69),fill=rule)
  for j,key in enumerate(PROVIDERS):
   i=j+3;y=78+81*j
   if i in WORDMARKS:
    wordmark(im,i,32,y+24,197,31,light)
   else:
    putlogo(im,i,32,y+24,31,light)
    d.text((79,y+25),names[i],font=display_font(25,'demi'),fill=fg,anchor='lt')
   row=services.get(key,{})
   _,val,details,status=service_view(key,row)
   if key=='openrouter' and (not atelier or val=='—') and dict(details).get('Credit balance','—')!='—':
    reading=dict(details)['Credit balance']+' available'
   elif val=='—':
    reading={'Setup needed':'Connect billing','Billing access required':'Allow billing access',
             'Enable User Read access':'Enable User Read'}.get(status,status)
   else:
    suffix={3:' this month',4:' this month',5:' spent',6:' min used',7:'',8:' credits used'}
    reading=val+suffix[i]
   if row.get('state')=='stale' and val!='—':reading+=' · last known'
   elif row.get('state')=='snapshot' and val!='—':reading+=' · snapshot'
   d.text((941,y+22 if atelier else y+26),reading,font=fitted_display(reading,32 if atelier else 24,587),fill=fg if val!='—' else mut,anchor='rt')
   d.line([(979,y+31),(986,y+38),(979,y+45)],fill=mut,width=2)
   if j<len(PROVIDERS)-1:d.line((31,y+77,992,y+77),fill=rail)
  pages.append(im)
 return pages
def jpeg(im):
 o=io.BytesIO();im.save(o,'JPEG',quality=92);return o.getvalue()
if __name__=='__main__':
 from tempfile import NamedTemporaryFile
 t,w=read()
 with NamedTemporaryFile(mode='w',dir=W,prefix='quota-snapshot-',delete=False) as temp:
  json.dump([t,w],temp)
 Path(temp.name).replace(W/'quota-snapshot.json')
