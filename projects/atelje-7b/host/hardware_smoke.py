"""Hardware smoke test: touches a real board on ATELJE_SERIAL_PORT. Run by hand, not in CI.

The touch coordinates assume the 1024x600 Ateljé layout."""
from bridge import open_board, response
import re,sys,time,subprocess
from paths import serial_port
def status(s,c,expected=None):
 s.write((c+'\n').encode());line=response(s,b'WORKROOM ')
 m=re.search(rb'page=(-?\d+) syncs=(\d+) poses=(\d+) theme=(dark|light)',line)
 assert m,line
 result=(int(m[1]),m[4].decode())
 if expected:assert result==expected,(line,expected)
 return result,int(m[3])
with open_board() as port:
 (page,mode),_=status(port,'?')
 if mode=='light':status(port,'T 762 33',(0,'dark'))
 for i,(x,y) in enumerate([(70,180),(430,180),(800,180),(70,468),(430,468),(800,468),(70,545),(430,545),(800,545)]):
  status(port,f'T {x} {y}',(i+1,'dark'));status(port,'T 762 33',(i+1,'light'));status(port,'T 925 33',(0,'light'));status(port,'T 762 33',(0,'dark'))
 status(port,'T 762 33',(0,'light'))
 status(port,'T 925 33',(-1,'light'));status(port,'T 410 32',(-1,'light'));status(port,'T 250 280',(-1,'light'))
 status(port,'T 490 575',(-1,'light'));status(port,'T 130 470',(-1,'light'));status(port,'T 130 470',(-1,'light'))
 _,first=status(port,'T 95 32',(0,'light'));time.sleep(.6);_,later=status(port,'?',(0,'light'));assert later>first
 print('Nine detail pages, both themes, Workroom, reply, portraits passed.')
subprocess.run([sys.executable,'-m','esptool','--chip','esp32p4','-p',serial_port(),'read_mac'],check=True,stdout=subprocess.DEVNULL)
time.sleep(2)
with open_board() as port:status(port,'?',(0,'light'));print('Light mode retained after hard reset.')
