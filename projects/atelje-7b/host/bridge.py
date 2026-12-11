from pathlib import Path
from time import monotonic,sleep,time
import fcntl,serial,zlib,logging,json,os,tempfile,sqlite3
from threading import Thread
from usage import read,create,jpeg,W
from paths import serial_port,DEMO
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s')
class PageRetry(IOError):
 pass

def response(s,prefix,timeout=5):
 end=monotonic()+timeout
 while monotonic()<end:
  line=s.readline()
  if line.startswith(prefix):return line
  if line.startswith(b'RETRY'):raise PageRetry(line.strip().decode('ascii',errors='replace'))
  if line.startswith(b'REJECT'):raise IOError(line.strip().decode('ascii',errors='replace'))
 raise TimeoutError(prefix)
def open_board():
 s=serial.Serial(None,115200,timeout=.35,write_timeout=3)
 try:
  s.port=serial_port();s.dtr=False;s.rts=False;s.open();sleep(3);s.reset_input_buffer()
  s.write(b'?\n');reply=response(s,b'WORKROOM ')
  features=reply.split()
  if b'USAGE7B' not in features:raise ValueError('Device is not running Usage firmware')
  s.page_count=22 if b'SERV22' in features else 20 if b'BILLING20' in features else 8
  s.pull_pages=s.page_count==22 and b'PULL22' in features
  s.supports_attention=b'ATTN1' in features
  s.atelier=b'ATELJE1' in features
  s.supports_knock=s.atelier and b'KNOCK1' in features
  s.supports_snapshot=b'SNAP1' in features
  s.next_attention_poll=0
  s.last_attention=None
  s.last_handled_event=None
  s.audio_telemetry=None
  s.sent_pages={}
  s.committed_syncs=int(reply.split(b'syncs=')[1].split()[0])
  return s
 except Exception:s.close();raise
def reserve_knock(event_id,path):
 # Claim before writing to USB. Reconnecting after a lost acknowledgement must stay silent.
 db=sqlite3.connect(path,timeout=1)
 try:
  with db:
   db.execute('CREATE TABLE IF NOT EXISTS notified (id TEXT PRIMARY KEY, seen INTEGER NOT NULL)')
   now=int(time())
   db.execute('DELETE FROM notified WHERE seen < ?', (now-60*86400,))
   return db.execute('INSERT OR IGNORE INTO notified VALUES (?,?)',(event_id,now)).rowcount==1
 finally:
  db.close()

def send_attention(s,event):
 from preview_snapshot import publish_attention
 lease=int((event.deadline-monotonic())*1000)-120
 provider=event.provider if lease>0 else 'none'
 if provider=='none' and s.last_attention=='none':return 'none'
 command='ATTENTION none' if provider=='none' else f'ATTENTION {provider} {lease}'
 s.write((command+'\n').encode())
 reply=response(s,b'WORKROOM ')
 if ('attention='+provider).encode() not in reply.split():
  raise IOError('Unconfirmed panel attention state')
 if s.supports_knock:
  audio=tuple(part.decode() for part in reply.split() if part.startswith((b'audio_writes=',b'audio_errors=')))
  if audio and audio!=getattr(s,'audio_telemetry',None):
   logging.info('Panel speaker: %s',' '.join(audio))
   s.audio_telemetry=audio
 s.last_attention=provider
 valid_until=time()+max(0,event.deadline-monotonic()-.12) if provider!='none' else 0
 publish_attention(W/'review-preview',provider,valid_until)
 return provider

def update_attention(s):
 if not s.supports_attention or monotonic()<s.next_attention_poll:return
 from attention import POLL_INTERVAL,read_attention
 event=read_attention()
 s.next_attention_poll=monotonic()+POLL_INTERVAL
 if send_attention(s,event)!='codex' or not s.supports_knock or event.event_id==s.last_handled_event:return
 # A user may already have replied while the board was acknowledging the visual indication.
 confirmed=read_attention()
 if confirmed.provider!='codex' or confirmed.event_id!=event.event_id:
  send_attention(s,confirmed)
  return
 if min(event.deadline,confirmed.deadline)-monotonic()<.45:return
 try:
  reserved=reserve_knock(event.event_id,W/'atelje-knocks.sqlite3')
 except (sqlite3.Error,OSError) as exc:
  logging.warning('Audio deferred: could not reserve event (%s)',type(exc).__name__)
  return
 s.last_handled_event=event.event_id
 if not reserved or min(event.deadline,confirmed.deadline)-monotonic()<.20:return
 s.write(f'KNOCK {event.event_id}\n'.encode())
 ack=response(s,b'WORKROOM ')
 fields=[part.decode() for part in ack.split() if part.startswith((b'knock=',b'knocks='))]
 if len(fields)!=2:raise IOError('Missing knock acknowledgement')
 logging.info('Codex pending acknowledgement: %s',' '.join(fields))

def snapshot_lease(as_of):
 # The countdown is relative to the host's reading, including time spent sending JPEGs.
 max_age=180
 age=time()-as_of if as_of is not None else max_age
 return int((max_age-age)*1000) if 0<=age<max_age else 0

def confirm_snapshot(s,as_of):
 if not s.supports_snapshot:return
 lease=snapshot_lease(as_of)
 s.write(f'SNAPSHOT {lease}\n'.encode())
 reply=response(s,b'WORKROOM ')
 expected=b'snapshot=fresh' if lease else b'snapshot=saved'
 if expected not in reply.split():raise IOError('Unconfirmed panel snapshot age')

def save_quota_snapshot(path,reading):
 # read() constructs only the subscription window metrics, source times and stale flags.
 temporary=None
 try:
  with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as stream:
   temporary=Path(stream.name)
   json.dump(reading,stream,separators=(',',':'),allow_nan=False)
  os.replace(temporary,path)
 except (OSError,ValueError) as exc:
  logging.warning('Cannot save quota snapshot: %s',type(exc).__name__)
 finally:
  if temporary:temporary.unlink(missing_ok=True)

def send_page(s,page,data,crc,suffix):
 # PULL22 bounds outstanding USB bytes to one block that fits in the board's RX ring.
 pull=getattr(s,'pull_pages',False)
 command='PULL22' if pull else 'PAGE'+suffix
 for attempt in range(3):
  try:
   s.write(f'{command} {page} {len(data)} {crc:08x}\n'.encode())
   if pull:
    for offset in range(0,len(data),2048):
     block=data[offset:offset+2048]
     prompt=response(s,b'SEND').strip()
     if prompt!=f'SEND {page} {offset} {len(block)}'.encode():
      raise IOError(f'Unexpected block credit {prompt!r}')
     if s.write(block)!=len(block):raise IOError(f'Short USB write at byte {offset}')
   else:
    response(s,b'SEND')
    block_size=128 if attempt==0 else 64
    for offset in range(0,len(data),block_size):
     block=data[offset:offset+block_size]
     if s.write(block)!=len(block):raise IOError(f'Short USB write at byte {offset}')
     sleep(.003 if attempt==0 else .004*attempt)
   ack=response(s,b'SAVED',10).strip()
   if ack!=f'SAVED {page}'.encode() and (pull or ack!=b'SAVED'):
    raise IOError(f'Unexpected page acknowledgement {ack!r}')
   return
  except PageRetry as exc:
   fields=str(exc).split()
   if len(fields)>1 and fields[1]!=str(page):
    raise IOError(f'Page {page}: mismatched retry {exc}') from exc
   if attempt==2:raise IOError(f'Page {page} failed after 3 attempts: {exc}') from exc
   logging.warning('Retrying page %d, attempt %d/3: %s',page,attempt+2,exc)
  except OSError as exc:
   # An unconfirmed boundary can still be in binary mode. Reconnect and start a new SYNC.
   raise IOError(f'Page {page} transfer: {exc}') from exc

def send(s,pages,checkpoint=None):
 # A home image carries its firmware's touch map. Never install the new home on an older board.
 if len(pages)==s.page_count:images=pages
 elif s.page_count==8 and len(pages)==20:images=pages[:4]+pages[10:14]
 else:
  logging.warning('Keeping panel snapshot: %d-page panel, %d-page layout',s.page_count,len(pages))
  return False
 encoded=[jpeg(im) for im in images]
 checks={i:zlib.crc32(data) for i,data in enumerate(encoded)}
 changed=[i for i in checks if checks[i]!=s.sent_pages.get(i)] if s.page_count!=8 else list(checks)
 if not changed:return True
 suffix='22' if s.page_count==22 else ''
 if s.page_count!=8:
  mask=sum(1<<i for i in changed)
  s.write(f'SYNC{suffix} {mask:x}\n'.encode());response(s,b'READY')
 for i in changed:
  send_page(s,i,encoded[i],checks[i],suffix)
  if checkpoint:checkpoint(s)
 s.write(f'COMMIT{suffix}\n'.encode());line=response(s,b'WORKROOM ')
 syncs=int(line.split(b'syncs=')[1].split()[0])
 if syncs!=(s.committed_syncs+1)%2**32:
  raise IOError('Panel did not commit the complete page set')
 s.committed_syncs=syncs
 if s.page_count==22:
  from preview_snapshot import publish_pages
  publish_pages(W/'review-preview',encoded,atelier=s.atelier)
 logging.info('%s pages=%d',line.decode().strip(),len(changed))
 s.sent_pages=checks
 return True
if __name__=='__main__':
 lock=(W/'usage-bridge.lock').open('w');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 from service_panel import refresh_services
 if not DEMO:Thread(target=refresh_services,daemon=True).start()
 s=None
 next_pages=0
 snapshot=W/'quota-snapshot.json'
 if snapshot.is_file():
  last_quota=json.loads(snapshot.read_text())
 else:
  # First run: no saved reading yet. Fall back to unknown values (never demo numbers) until a live reading arrives.
  logging.info('No saved quota snapshot yet; starting with unknown subscription values')
  last_quota=[time(),[[(label,None,None,None,True) for label in labels] for labels in (['Weekly','Session','Model week'],['Weekly','Session'],['Team weekly'])]]
 while True:
  try:
   if s is None:
    s=open_board()
    next_pages=0
   update_attention(s)
   if monotonic()>=next_pages:
    as_of=None
    try:
     t,w=read()
     as_of=t
    except Exception as e:
     logging.warning('Subscription reading unavailable: %s',type(e).__name__)
     t,previous=last_quota
     w=[[(label,value,reset,observed,True) for label,value,reset,observed,_ in slots] for slots in previous]
    from service_panel import current_services, display_services
    services=current_services()
    if s.atelier:
     services=display_services(services,t)
    pages=[]
    render_at=time()
    clock_for_display=render_at if snapshot_lease(as_of) else t
    for daylight in (False,True):
     pages.extend(create(t,w,daylight,services=services,include_directory=s.page_count==22,
                         atelier=s.atelier,now=clock_for_display))
    if send(s,pages,update_attention):
     confirm_snapshot(s,as_of)
     if snapshot_lease(as_of) and any(value is not None and not stale for slots in w for _,value,_,_,stale in slots):
      last_quota=(t,w)
      if not DEMO:save_quota_snapshot(W/'quota-snapshot.json',last_quota)  # demo fixtures never overwrite real saved quotas
    next_pages=monotonic()+max(5,60-(time()-render_at))
  except Exception as e:
   logging.warning('Panel unavailable: %s',e)
   if s:s.close()
   s=None
  sleep(1 if s is not None else 5)
