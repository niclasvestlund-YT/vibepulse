from bridge import open_board,send,read,create,response
import time,re
s=open_board()
def q(cmd):
 s.write((cmd+'\n').encode());q=response(s,b'WORKROOM ');return tuple(map(int,re.search(rb'page=(-?\d+) syncs=(\d+) poses=(\d+)',q).groups()))
x=q('?');time.sleep(.5);y=q('?');assert y[0]==0 and y[2]>x[2],(x,y)
for i,(x,y) in enumerate([(70,180),(430,180),(800,180),(70,468),(430,468),(800,468),(70,545),(430,545),(800,545)]):
 assert q(f'T {x} {y}')[0]==i+1
 assert q('T 925 34')[0]==0
assert q('T 933 32')[0]==-1
assert q('T 95 32')[0]==0
t,w=read();send(s,create(t,w)+create(t,w,True));print(q('?'));assert q('?')[1]>0
s.close()
