"""Ateljé account views for the 1024 × 600 Waveshare display."""
from functools import lru_cache

from PIL import Image, ImageDraw

from usage import (narrow_font, display_font, fitted_display, names, pct, putlogo,
                   reset_countdown, service_view, stamp, wordmark, WORDMARKS)

from paths import ART
from demo_art import placeholder_stage
PAPER, INK = '#f6f2eb', '#1a1a1a'
WHITE, GRAY = '#f6f2ec', '#d3cec7'
DAY_INK, DAY_GRAY = '#262423', '#514c48'
DAY_ACCENTS = ('#94492c', '#404e94', '#252525')
NIGHT_ACCENTS = ('#f8b38f', '#c2c5ff', WHITE)


@lru_cache(maxsize=2)
def stage(light):
    # A text-free render of the original photograph. The RGB portrait patches
    # use the same pixels, including the floor glow and the edge of each head.
    try:
        photo = Image.open(ART/'atelje-stage.png').convert('RGB')
    except OSError:
        return placeholder_stage()
    if light and (ART/'atelje-light-stage.png').is_file():
        source = Image.open(ART/'atelje-light-stage.png').convert('RGB')
        grok = (700, 48, 963, 296)
        photo.paste(source.crop(grok), grok[:2])
    return photo


def lettering(draw, xy, value, size, color, style='medium', anchor='lt', width=None):
    face = fitted_display(value,size,width,style) if width else display_font(size,style)
    draw.text(xy, value, font=face, fill=color, anchor=anchor)


def weekly_row(rows):
    return next((r for r in rows if r[0].casefold() in ('weekly','team weekly')),
                ('Weekly',None,None,None,False))


def display_label(label):
    return label.replace(' Weekly',' weekly').replace('Team weekly','Weekly')


def window_warning(row, now):
    _, used, reset, _, stale = row
    if used is None or used < 80 or stale or (reset is not None and reset <= now):
        return None
    return 'Limit reached' if used >= 100 else 'Near limit'


def warnings(rows, now):
    return [f'{display_label(row[0])} {meter_value(row[1])}'
            for row in rows if window_warning(row, now)]


def meter_value(value):
    if 0 < value < .1:
        return '<0.1%'
    if 99.9 < value < 100:
        return '>99.9%'
    return pct(value)


def meter(page, cx, top, value, tint, light):
    draw = ImageDraw.Draw(page)
    fg, secondary = (DAY_INK, DAY_GRAY) if light else (WHITE, GRAY)
    if value is None:
        lettering(draw,(cx,top+34),'No reading',30,secondary,anchor='ms')
        return

    width, height, scale = 178, 22, 4
    scaled = (width*scale,height*scale)
    mask = Image.new('L',scaled)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,scaled[0]-1,scaled[1]-1),
                                           radius=scaled[1]//2,fill=255)
    track = Image.new('RGB',scaled,'#c7bfb6' if light else '#504b47')
    if value > 0:
        extent = max(1,min(scaled[0],round(scaled[0]*value/100)))
        track.paste(tint,(0,0,extent,scaled[1]))
    strip = Image.new('RGB',scaled,PAPER if light else INK)
    strip.paste(track,(0,0),mask)
    left = cx-147
    page.paste(strip.resize((width,height),Image.Resampling.LANCZOS),(left,top+9))

    right, baseline = cx+147, top+34
    value_label = meter_value(value)
    number_width = right-(left+width+8)
    number_face = fitted_display(value_label,45,number_width,'demi')
    if number_face.size < 41:
        # Longer readings retain their digit height inside the same optical inset.
        narrow = narrow_font(45)
        size = min(45,int(45*number_width/narrow.getlength(value_label)))
        number_face = narrow.font_variant(size=size)
    draw.text((right,baseline),value_label,font=number_face,fill=fg,anchor='rs')


def reset_line(draw, cx, duration, stale, color):
    baseline = 440
    status = 'Last known · '+duration if stale else duration
    width = 294
    if not stale and (duration[0].isdigit() or duration.startswith('<')):
        label = display_font(20)
        draw.text((cx-147,baseline),'Reset',font=label,fill=color,anchor='ls')
        width -= label.getlength('Reset')+12
    face = fitted_display(status,22,width)
    xy = (cx+147,baseline)
    draw.text(xy,status,font=face,fill=color,anchor='rs')
    return draw.textbbox(xy,status,font=face,anchor='rs')[3]


def model_window(draw, cx, top, row, tint, light, compact):
    label, value, _, _, stale = row
    secondary = DAY_GRAY if light else GRAY
    caption = display_label(label)
    reading = 'No reading' if value is None else meter_value(value)
    if stale and value is not None:
        reading += ' · last known'
    size = 16 if compact else 20
    label_face = fitted_display(caption,size,145)
    reading_face = fitted_display(reading,size,294-label_face.getlength(caption)-12,'demi')
    baseline = top-min(label_face.getbbox(caption,anchor='ls')[1],
                       reading_face.getbbox(reading,anchor='ls')[1])
    draw.text((cx-147,baseline),caption,font=label_face,fill=secondary,anchor='ls')
    draw.text((cx+147,baseline),reading,font=reading_face,
              fill=tint if value is not None else secondary,anchor='rs')


def theme_switch(draw, light):
    # Both themes put the control on the dark photo stage.
    label = 'Dark' if light else 'Light'
    right = 999
    x, y = round(right-display_font(20).getlength(label))-20, 29
    if light:
        # Overlapping arcs create a crescent without erasing the photographed pixels.
        draw.arc((x-9,y-10,x+10,y+9),54,282,fill=WHITE,width=2)
        draw.arc((x-3,y-13,x+10,y+7),72,234,fill=WHITE,width=2)
    else:
        draw.ellipse((x-5,y-5,x+5,y+5),outline=WHITE,width=2)
        for dx,dy in ((0,-1),(0,1),(1,0),(-1,0),(.7,.7),(.7,-.7),(-.7,.7),(-.7,-.7)):
            draw.line((x+dx*8,y+dy*8,x+dx*11,y+dy*11),fill=WHITE,width=2)
    lettering(draw,(right,19),label,20,WHITE,anchor='rt')


def home(snapshot, windows, services, light, now):
    bg, fg, secondary = (PAPER,DAY_INK,DAY_GRAY) if light else (INK,WHITE,GRAY)
    accents = DAY_ACCENTS if light else NIGHT_ACCENTS
    page = Image.new('RGB',(1024,600),bg)
    page.paste(stage(light),(0,0))
    draw = ImageDraw.Draw(page)
    lettering(draw,(26,13),'Weekly usage',35,WHITE,'serif')
    lettering(draw,(814,19),stamp(snapshot),18,GRAY,anchor='rt')
    theme_switch(draw,light)

    for i, rows in enumerate(windows):
        # Align each full column with the visible centre of its portrait on stage.
        cx = (192,512,832)[i]
        primary = weekly_row(rows)
        _, used, reset, _, stale = primary
        lettering(draw,(cx,328),names[i],28,fg,'demi','mt')
        # An actual reply uses x16/358, y352..372, between the name and reading.
        meter(page,cx,375,used,accents[i],light)
        duration = reset_countdown(reset,now,compact=True)
        model = next((r for r in rows if r[0].casefold() not in ('weekly','session')),None) if i==0 else None
        alerts = warnings([row for row in rows if row is not primary and row is not model],now)
        compact = bool(model and alerts)
        reset_bottom = reset_line(draw,cx,duration,stale,secondary)
        if model:
            model_top = reset_bottom+(12 if compact else 13)
            model_window(draw,cx,model_top,model,accents[i],light,compact)
        if alerts:
            # Windows with no reading row of their own still get a visible, named warning.
            color = '#8c3915' if light else '#ffce91'
            phrase = '  ·  '.join(alerts)
            warning_top, size = (478,16) if compact else (reset_bottom+12,17)
            lettering(draw,(cx,warning_top),phrase,size,color,'demi','mt',294)

    draw.line((24,496,1000,496),fill='#bbb4aa' if light else '#514b45')
    for ix, provider in enumerate(('openai_api','anthropic_api','openrouter','github','vercel','elevenlabs')):
        service = ix+3
        cx = round((ix+.5)*1024/6)
        if service in WORDMARKS:
            mark = {5:(133,30),7:(112,30),8:(137,28)}[service]
            wordmark(page,service,cx-mark[0]//2,521,*mark,light)
        else:
            label = names[service]
            face = display_font(20,'demi')
            left = round(cx - (face.getlength(label)+30)/2)
            putlogo(page,service,left,523,24,light)
            draw.text((left+30,525),label,font=face,fill=fg,anchor='lt')
        row = services.get(provider,{})
        _,amount,details,_ = service_view(provider,row)
        if provider=='elevenlabs' and amount=='—' and dict(details)['Credits left']!='—':
            line = dict(details)['Credits left']+' credits left'
        elif provider=='openrouter' and amount=='—' and dict(details)['Credit balance']!='—':
            line = dict(details)['Credit balance']+' left'
        elif amount!='—':
            units = {'openai_api':' this month','anthropic_api':' this month','openrouter':' total spent',
                     'github':' min','vercel':'','elevenlabs':' credits'}
            line = amount+units[provider]
        else:
            continue
        if row.get('state')=='stale':
            line += ' · last known'
        lettering(draw,(cx,575),line,20,secondary,anchor='ms',width=153)
    return page
