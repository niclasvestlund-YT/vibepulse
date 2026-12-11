import unittest
import io
import re
from unittest.mock import patch

from PIL import Image, ImageChops, ImageColor, ImageDraw

from atelje_detail import figure, photographic_spread, render, read_bot_report
from atelje_surface import DAY_INK, INK, PAPER
from paths import ROOT
from usage import jpeg


BOARD = ROOT / 'firmware' / 'main' / 'generated'  # written by pack_usage.py
NEEDS_BOARD_ART = unittest.skipUnless((BOARD / 'art.bin').is_file(), 'run host/pack_usage.py first')


class StudioDetailsTest(unittest.TestCase):
    time=1795974894
    def packed_group(self,name,variant=0):
        header=(BOARD/'atelje_atlas.h').read_text()
        group=int(re.search(r'#define '+name+r' (\d+)',header)[1])+variant
        geometry=re.findall(r'\{(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)\}',header)
        x,y,w,h,first,count=map(int,geometry[group])
        offsets=re.findall(r'\{(\d+),(\d+)\}',(BOARD/'offsets.h').read_text())
        art=(BOARD/'art.bin').read_bytes()
        frames=[]
        for entry in offsets[first:first+count]:
            start,size=map(int,entry)
            frame=Image.open(io.BytesIO(art[start:start+size])).convert('RGB')
            self.assertEqual(frame.size,(w,h))
            frames.append(frame)
        return (x,y,x+w,y+h),frames

    def labels(self,agent,rows,light):
        seen=[]
        def header(page,title,snapshot,back,reading_at):
            self.assertTrue(snapshot)
            self.assertEqual(back,'Home')
            self.assertEqual(reading_at,rows[0][3])
            return ImageDraw.Draw(page)
        original=ImageDraw.ImageDraw.text
        def capture(draw,xy,value,*args,**kwargs):
            seen.append(value)
            return original(draw,xy,value,*args,**kwargs)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            page=render(self.time,rows,agent,light,header,self.time)
        self.assertEqual((1024,600),page.size)
        return seen

    def test_claude_weekly_model_and_session_each_appear_once(self):
        rows=[('Weekly',0,self.time+3600,self.time,False),
              ('Session',84,self.time+86400,self.time,False),
              ('Fable Weekly',100,self.time+3600,self.time,True)]
        for light in (True,False):
            words=self.labels(0,rows,light)
            self.assertEqual(words.count('0'),1)
            self.assertEqual(words.count('Weekly usage'),1)
            self.assertEqual(words.count('Fable weekly'),1)
            self.assertEqual(words.count('Session'),1)
            self.assertIn('84%',words)
            self.assertIn('100%',words)
            self.assertIn('Near limit',words)
            self.assertIn('Last known',words)
            self.assertNotIn('Limit reached',words)

    def test_studio_background_reaches_all_edges_in_both_themes(self):
        for light in (True,False):
            background=ImageColor.getrgb(PAPER if light else INK)
            for index in (0,1):
                spread=photographic_spread(index,light)
                for point in ((0,0),(1023,0),(0,309),(1023,309),(468,155)):
                    self.assertEqual(spread.getpixel(point),background)

    @NEEDS_BOARD_ART
    def test_packed_blink_matches_both_detail_photos_and_keeps_its_edges_still(self):
        box,frames=self.packed_group('CLAUDE_DETAIL_GROUP')
        x,y=box[:2]
        w,h=frames[0].size
        self.assertEqual(len(frames),3)
        for light in (False,True):
            rows=[('Weekly',50,self.time+3600,self.time,False)]
            page=render(self.time,rows,0,light,lambda im,*args,**kw:ImageDraw.Draw(im),self.time)
            detail=Image.open(io.BytesIO(jpeg(page))).crop(box)
            # Chroma upsampling at the new JPEG boundary can round by a few levels.
            self.assertLessEqual(max(hi for _,hi in ImageChops.difference(detail,frames[0]).getextrema()),4)
        for frame in frames[1:]:
            # Ignore sub-RGB565-step quantisation noise in the independently encoded JPEGs.
            delta=ImageChops.difference(frame,frames[0])
            changed=delta.point(lambda v:255 if v>4 else 0).getbbox()
            self.assertIsNotNone(changed)
            left,top,right,bottom=changed
            self.assertGreater(min(left,top,w-right,h-bottom),0)
        for eye_x in (754,883):
            heights=[sum(max(frame.getpixel((eye_x-x,row)))<110 for row in range(h)) for frame in frames]
            self.assertGreater(heights[0],30)
            self.assertGreater(heights[0],heights[1])
            self.assertGreater(heights[1],heights[2])
            self.assertLess(heights[2],8)

    @NEEDS_BOARD_ART
    def test_all_profile_gestures_fit_inside_the_matching_real_page(self):
        cases=(('CLAUDE_BODY_GROUP',0,False),('CODEX_BODY_GROUP',1,False),
               ('CODEX_EXTENDED_GROUP',1,True),('GROK_BODY_GROUP',2,False))
        for name,index,extended in cases:
            for light in (False,True):
                with self.subTest(name=name,light=light):
                    box,frames=self.packed_group(name,int(light))
                    rows=[('Team weekly' if index==2 else 'Weekly',88,self.time+1800,self.time,False)]
                    if not extended:
                        rows.append(('Session',25,self.time+300,self.time,False))
                    page=render(self.time,rows,index,light,lambda im,*args,**kw:ImageDraw.Draw(im),self.time)
                    region=Image.open(io.BytesIO(jpeg(page))).crop(box)
                    neutral=frames[0]
                    self.assertLessEqual(max(value for _,value in ImageChops.difference(region,neutral).getextrema()),4)
                    self.assertEqual(len(frames),12 if index==2 else 9)
                    for frame in frames[1:]:
                        # No visible movement at an overlay boundary (roughly one RGB565 step).
                        changed=ImageChops.difference(frame,neutral).point(lambda v:255 if v>8 else 0).getbbox()
                        self.assertIsNotNone(changed)
                        l,t,r,b=changed
                        self.assertGreater(min(l,t,frame.width-r,frame.height-b),0)
                    self.assertIsNotNone(ImageChops.difference(frames[4],frames[8]).getbbox())

    def test_number_and_percent_have_consistent_gap_and_baseline(self):
        for value in (0,2.4,75,99.9,100):
            im=Image.new('RGB',(512,200),PAPER)
            draw=ImageDraw.Draw(im)
            with patch.object(draw,'text',wraps=draw.text) as paint:
                figure(draw,40,25,value,DAY_INK)
            (xy,number), (unit_xy,unit) = [call.args for call in paint.call_args_list]
            nfont,ufont=[call.kwargs['font'] for call in paint.call_args_list]
            nleft,_,nright,_=nfont.getmask(number).getbbox()
            uleft=ufont.getmask(unit).getbbox()[0]
            self.assertEqual(xy[0]+nleft,40)
            self.assertEqual(unit_xy[0]+uleft-(xy[0]+nright),8)
            self.assertEqual(xy[1],unit_xy[1])

    def test_unknown_session_lets_codex_use_a_larger_photograph(self):
        standard=photographic_spread(1,False)
        extended=photographic_spread(1,False,True)
        self.assertGreater(extended.height,standard.height+70)

    def test_codex_pages_identify_their_photograph_for_both_motion_players(self):
        weekly = ('Weekly',17,self.time+3600,self.time,False)
        cases = (([weekly], b'ATELJE-CX-2'),
                 ([weekly,('Session',None,None,None,False)], b'ATELJE-CX-2'),
                 ([weekly,('Session',0,None,None,False)], b'ATELJE-CX-1'),
                 ([weekly,('Session',None,self.time+3600,None,True)], b'ATELJE-CX-1'))
        def header(page,*args,**kwargs):
            return ImageDraw.Draw(page)
        for light in (False,True):
            for rows,tag in cases:
                data = jpeg(render(self.time,rows,1,light,header,self.time))
                self.assertEqual(data[:4], b'\xff\xd8\xff\xe0')
                after_jfif = 4 + int.from_bytes(data[4:6],'big')
                self.assertEqual(data[after_jfif:after_jfif+15],b'\xff\xfe\x00\x0d'+tag)
                self.assertEqual(Image.open(io.BytesIO(data)).info['comment'],tag)
            for index in (0,2):
                data = jpeg(render(self.time,[weekly],index,light,header,self.time))
                self.assertNotIn('comment',Image.open(io.BytesIO(data)).info)

    def test_grok_photo_shadow_disappears_before_its_old_crop_boundary(self):
        for light in (True,False):
            photo=photographic_spread(2,light)
            color=ImageColor.getrgb(PAPER if light else INK)
            sheet=Image.new('RGB',(1024,600),color)
            sheet.paste(photo,(0,69))
            image=Image.open(io.BytesIO(jpeg(sheet)))
            def rgb565(rgb):
                red,green,blue=rgb
                return ((red>>3)<<11)|((green>>2)<<5)|(blue>>3)
            for y in (311,312):
                self.assertTrue(all(sheet.getpixel((x,y))==color for x in range(100,391)))
                self.assertTrue(all(rgb565(image.getpixel((x,y)))==rgb565(image.getpixel((431,y)))
                                    for x in range(100,391)))

    def test_unreported_codex_session_does_not_acquire_a_percentage(self):
        rows=[('Weekly',77,self.time+3600,self.time,False),('Session',None,None,None,False)]
        words=self.labels(1,rows,False)
        self.assertIn('77',words)
        self.assertIn('No reading',words)
        self.assertEqual(words.count('No reading'),1)
        self.assertNotIn('0%',words)

    def test_only_distinct_known_minor_times_appear_in_the_body(self):
        rows=[('Weekly',17,self.time+3600,self.time,False),
              ('Session',3,self.time+3600,None,False),
              ('Fable Weekly',27,self.time+3600,self.time,False)]
        words=self.labels(0,rows,False)
        self.assertFalse(any('reading' in w.casefold() or w.startswith('Read') for w in words))
        rows[2]=('Fable Weekly',27,self.time+3600,self.time-3600,False)
        self.assertEqual(sum(w.startswith('Read  ') for w in self.labels(0,rows,False)),1)

    def test_bot_shares_and_report_time_belong_to_the_separate_report(self):
        report,reported=read_bot_report()
        words=self.labels(2,[('Team weekly',2.4,self.time+86400,self.time,False)],True)
        self.assertIn('2.4',words)
        self.assertIn('Share of weekly bot usage',words)
        self.assertTrue(any(reported.strftime('%d %b %Y, %H:%M %Z') in w for w in words))
        for name,share in report['shares']:
            self.assertIn(name,words)
            self.assertIn(str(share)+'%',words)


if __name__=='__main__':
    unittest.main()
