import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageChops, ImageColor, ImageDraw

from atelje_surface import (DAY_ACCENTS, INK, NIGHT_ACCENTS, PAPER,
                            home, meter, meter_value, stage)
from usage import create


class AtelierSurfaceTest(unittest.TestCase):
    def test_relevant_session_readings_keep_their_name_and_value(self):
        cases=[(79,400,False,False),(80,400,False,True),(100,400,False,True),
               (99,200,False,False),(90,400,True,False)]
        for value,reset,stale,visible in cases:
            with self.subTest(value=value,reset=reset,stale=stale):
                rows=[[('Weekly',17,400,100,False),('Session',value,reset,100,stale)],
                      [('Weekly',17,400,100,False)],[('Team weekly',17,400,100,False)]]
                with patch.object(ImageDraw.ImageDraw,'text',autospec=True) as display:
                    home(100,rows,{},False,200)
                strings=[call.args[2] for call in display.call_args_list]
                self.assertEqual(f'Session {value}%' in strings,visible)

    def test_bar_extent_matches_usage_in_both_themes(self):
        self.assertEqual([meter_value(v) for v in (0,.01,2.4,99.99,100)],
                         ['0%','<0.1%','2.4%','>99.9%','100%'])
        for light,bg,accent in ((False,INK,NIGHT_ACCENTS[0]),(True,PAPER,DAY_ACCENTS[0])):
            for value in (0,2.4,17,50,80,100,None):
                with self.subTest(light=light,value=value):
                    image = Image.new('RGB',(341,110),bg)
                    meter(image,171,10,value,accent,light)
                    # Sample the track centre, where the rounded ends reach its full width.
                    pixels = [image.getpixel((x,30)) for x in range(24,202)]
                    if value is None:
                        self.assertEqual(pixels[:45],[ImageColor.getrgb(bg)]*45)
                        continue
                    target = ImageColor.getrgb(accent)
                    filled = sum(max(abs(a-b) for a,b in zip(pixel,target, strict=False)) <= 10 for pixel in pixels)
                    self.assertLessEqual(abs(filled-round(178*value/100)),1)
                    self.assertEqual(image.getpixel((30,16)),ImageColor.getrgb(bg))
                    self.assertEqual(image.getpixel((30,45)),ImageColor.getrgb(bg))

    @unittest.skipUnless(Path('/System/Library/Fonts/Avenir Next.ttc').is_file(), 'pixel insets are tuned to Avenir Next (macOS)')
    def test_meter_columns_share_insets_and_percentage_baseline(self):
        for light,bg,accent in ((False,INK,NIGHT_ACCENTS[2]),(True,PAPER,DAY_ACCENTS[2])):
            for value in (0,2.4,17,99.9,99.99,100):
                with self.subTest(light=light,value=value):
                    im = Image.new('RGB',(1024,80),bg)
                    for cx in (171,512,853):
                        meter(im,cx,10,value,accent,light)
                    column_inks=[]
                    for cx in (171,512,853):
                        crop=im.crop((cx-170,10,cx+171,65))
                        ink=ImageChops.difference(crop,Image.new('RGB',crop.size,bg))
                        left,_,right,_=ink.getbbox()
                        self.assertLessEqual(abs(left-(341-right)),2)
                        self.assertGreaterEqual(min(left,341-right),23)
                        column_inks.append(ink)
                    for other in column_inks[1:]:
                        self.assertIsNone(ImageChops.difference(column_inks[0],other).getbbox())

    def test_service_summary_uses_each_available_provider_unit(self):
        readings = {
            'openai_api': {'metrics':{'spend':0}},
            'anthropic_api': {'metrics':{'spend':1.23}},
            'openrouter': {'metrics':{'balance':1.99}},
            'github': {'metrics':{'used_minutes':42}},
            'vercel': {'metrics':{'transfer_gb':3.5}},
            'elevenlabs': {'metrics':{'used':65,'remaining':35}},
        }
        windows=[[('Weekly',20,600,100,False)] for _ in range(3)]
        with patch.object(ImageDraw.ImageDraw,'text',autospec=True) as display:
            home(100,windows,readings,False,100)
        labels=('$0.00 this month','$1.23 this month','$1.99 left','42 min','3.5 GB','65 credits')
        footer={call.args[2]:call for call in display.call_args_list if call.args[2] in labels}
        self.assertEqual(set(footer),set(labels))
        self.assertEqual(len({call.args[1][1] for call in footer.values()}),1)
        for index,label in enumerate(labels):
            self.assertEqual(footer[label].args[1][0],round((index+.5)*1024/6))
            self.assertEqual(footer[label].kwargs['anchor'],'ms')

    def test_agent_names_and_meters_follow_the_portrait_centres(self):
        windows=[[('Weekly',value,900,100,False)] for value in (27,86,9)]
        windows[0].append(('Fable Weekly',26,1000,100,False))
        with patch.object(ImageDraw.ImageDraw,'text',autospec=True) as display:
            home(100,windows,{},False,100)
        calls=display.call_args_list
        anchors={call.args[2]:call.args[1][0] for call in calls}
        resets=[call for call in calls if call.args[2]=='Reset']
        durations=[call for call in calls if call.args[2]=='13m']
        self.assertEqual(len(resets),3)
        self.assertEqual(len(durations),3)
        for name,value,centre in (('Claude Code','27%',192),('Codex','86%',512),('Grok','9%',832)):
            with self.subTest(name=name):
                self.assertEqual(anchors[name],centre)
                self.assertEqual(anchors[value]-anchors[name],147)
        for centre,label,reading in zip((192,512,832),resets,durations, strict=False):
            self.assertEqual(label.args[1][0],centre-147)
            self.assertEqual(reading.args[1],(centre+147,label.args[1][1]))
            self.assertEqual((label.kwargs['anchor'],reading.kwargs['anchor']),('ls','rs'))
        model=next(call for call in calls if call.args[2]=='Fable weekly')
        share=next(call for call in calls if call.args[2]=='26%')
        self.assertEqual(model.args[1][0],resets[0].args[1][0])
        self.assertEqual(share.args[1],(durations[0].args[1][0],model.args[1][1]))
        self.assertEqual((model.kwargs['anchor'],share.kwargs['anchor']),('ls','rs'))
        self.assertGreater(model.args[1][1],resets[0].args[1][1])

    def test_claude_model_reading_has_optical_space_after_reset(self):
        for light,bg in ((False,INK),(True,PAPER)):
            cases=((17,6000,27,3,False,False),(91,6000,100,3,False,False),
                   (10,50,100,88,True,False),(100,6000,100,93,True,False),
                   (12,50,70,92,True,True))
            for weekly,reset,fable,session,alarm,stale in cases:
                with self.subTest(light=light,weekly=weekly,reset=reset,stale=stale):
                    windows=[[('Weekly',weekly,reset,99,stale),('Fable Weekly',fable,6800,99,stale),
                              ('Session',session,7800,99,False)],
                             [('Weekly',25,6000,99,False)],[('Team weekly',1.9,6000,99,False)]]
                    page=home(100,windows,{},light,100)
                    ink=ImageChops.difference(page,Image.new('RGB',page.size,bg))
                    bands=[]
                    for y in range(413,493):
                        if ink.crop((40,y,341,y+1)).getbbox():
                            if not bands or y>bands[-1][1]+1:
                                bands.append([y,y])
                            else:
                                bands[-1][1]=y
                    self.assertEqual(len(bands),3 if alarm else 2)
                    gap=bands[1][0]-bands[0][1]-1
                    self.assertGreaterEqual(gap,12)
                    if alarm:
                        self.assertGreaterEqual(bands[2][0]-bands[1][1]-1,2)
                        self.assertLess(bands[2][1],493)

    def test_home_keeps_photo_inset_and_live_reply_clear_even_with_all_alert_rows(self):
        rows=[[('Weekly',91,999,99,False),('Fable Weekly',100,999,99,False),('Session',90,999,99,False)],
              [('Weekly',100,999,99,False),('Session',84,999,99,False)],
              [('Team weekly',99.99,999,99,False)]]
        for light,bg in ((False,INK),(True,PAPER)):
            page=home(100,rows,{},light,100)
            flat=Image.new('RGB',page.size,bg)
            ink=ImageChops.difference(page,flat)
            self.assertIsNone(ink.crop((0,312,1024,328)).getbbox())
            for x in (16,358):
                self.assertIsNone(ink.crop((x,352,x+308,373)).getbbox())
            for x in (0,341,682):
                self.assertIsNotNone(ink.crop((x,328,x+341,351)).getbbox())
            self.assertIsNone(ink.crop((0,493,1024,496)).getbbox())
            self.assertIsNotNone(ink.crop((24,496,1001,497)).getbbox())

    def test_weekly_percentages_stand_alone_at_every_threshold(self):
        rows=[[('Weekly',100,999,99,False),('Session',85,999,99,False),('Fable Weekly',100,999,99,False)],
              [('Weekly',84,999,99,False),('Session',97,999,99,True)],
              [('Team weekly',84,50,99,False)]]
        for light in (False,True):
            with self.subTest(light=light):
                with patch.object(ImageDraw.ImageDraw,'text',autospec=True) as display:
                    home(100,rows,{},light,100)
                strings=[c.args[2] for c in display.call_args_list]
                self.assertEqual(strings.count('100%'),2)
                self.assertEqual(strings.count('84%'),2)
                self.assertIn('Fable weekly',strings)
                self.assertIn('Session 85%',strings)
                self.assertFalse(any('used' in s.lower() or 'limit' in s.lower()
                                     for s in strings))

    def test_home_reset_preserves_minutes_and_handles_missing_or_elapsed_windows(self):
        now=1_800_000_000
        cases=[
            (4*86400+11*3600+21*60,'4d 11h 21m'),
            (2*86400+49*60,'2d 49m'),
            (4*3600+12*60,'4h 12m'),
            (86400,'1d'),
            (1,'<1m'),
            (0,'Awaiting reset update'),
            (None,'Reset time unknown'),
        ]
        for seconds,label in cases:
            with self.subTest(seconds=seconds):
                reset=None if seconds is None else now+seconds
                windows=[[('Weekly',22,reset,now,False)] for _ in range(3)]
                with patch.object(ImageDraw.ImageDraw,'text',autospec=True) as display:
                    home(now,windows,{},False,now)
                strings=[c.args[2] for c in display.call_args_list]
                self.assertEqual(strings.count(label),3)
                self.assertEqual(strings.count('Reset'),3 if seconds is not None and seconds>0 else 0)

    def test_draws_separate_snapshot_and_countdown_and_home_destinations(self):
        seen_strings=[]
        real = ImageDraw.ImageDraw.text
        def recording(draw,xy,value,*args,**kwargs):
            seen_strings.append(value)
            return real(draw,xy,value,*args,**kwargs)
        stamp=1795970342
        windows = [[('Weekly',83,stamp+7200,stamp,False)],
                   [('Weekly',34,stamp+7200,stamp,False),('Session',9,stamp+86400,stamp,False)],
                   [('Team weekly',100,None,None,True)]]
        with patch.object(ImageDraw.ImageDraw,'text',recording):
            pages=create(stamp,windows,services={},include_directory=True,atelier=True,now=stamp+3600)
        self.assertEqual(len(pages),11)
        self.assertEqual(seen_strings.count('Home'),10)
        self.assertEqual(seen_strings.count('1h'),2)
        self.assertEqual(seen_strings.count('Resets in 1h'),2)
        self.assertIn('Last known · Reset time unknown',seen_strings)
        self.assertIn('Session 91%',seen_strings)
        self.assertIn('Near limit',seen_strings)
        self.assertEqual(seen_strings.count('29 Nov 17:39'),4)
        self.assertFalse(any(value.startswith('Snapshot') for value in seen_strings))
        self.assertIn('No reading',seen_strings)
        self.assertEqual([im.size for im in pages], [(1024,600)]*11)

    def test_older_firmware_still_selects_its_previous_views(self):
        rows = [[('Weekly',63,None,None,False)],[('Weekly',51,None,None,False)],
                [('Team weekly',96,None,None,False)]]
        pages=create(1795970342,rows,include_directory=True,services={})
        self.assertEqual(len(pages),11)
        self.assertNotEqual(pages[0].getpixel((500,120)),stage(False).getpixel((500,120)))


if __name__=='__main__':
    unittest.main()
