"""Agent-specific studio spreads for the 7B account panel."""
from datetime import datetime
from functools import lru_cache
import json

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from paths import art_profile, bot_shares_path
from atelje_surface import (DAY_ACCENTS, DAY_GRAY, DAY_INK, GRAY, INK,
                            NIGHT_ACCENTS, PAPER, WHITE, display_label, lettering,
                            meter_value, stage, weekly_row, window_warning)
from usage import TZ, bot_head, display_font, fitted_display, names, reset_countdown, stamp, valid


# Traced in source-photo coordinates, including the gaps between the clay feet.
# The matte is supersampled so the glass rim is preserved on light paper.
SILHOUETTES = (
    ((104,81),(100,85),(97,95),(97,150),(96,151),(74,151),(67,155),(64,163),
     (64,191),(65,194),(70,197),(94,197),(97,200),(97,223),(98,227),(101,230),
     (109,231),(111,233),(112,262),(114,267),(119,269),(134,268),(138,265),
     (139,233),(141,230),(144,231),(145,264),(148,268),(165,268),(170,265),
     (173,259),(173,232),(174,231),(213,231),(215,233),(215,262),(218,267),
     (223,268),(237,268),(242,265),(242,233),(244,231),(248,232),(249,264),
     (251,268),(269,268),(274,265),(276,262),(276,233),(278,231),(282,231),
     (287,229),(289,226),(289,200),(292,197),(316,197),(319,196),(323,190),
     (323,164),(320,154),(318,152),(314,151),(291,151),(290,150),(290,96),
     (287,84),(283,80),(276,78),(111,78)),
    ((466,50),(451,64),(444,75),(440,86),(435,91),(424,94),(416,98),(409,103),
     (399,113),(391,125),(385,141),(384,146),(385,168),(390,181),(403,198),
     (404,223),(406,230),(412,242),(425,257),(442,267),(455,271),(468,273),
     (481,273),(498,278),(514,281),(532,281),(547,278),(563,273),(578,263),
     (594,248),(610,241),(618,235),(630,221),(636,209),(639,197),(638,174),
     (632,159),(622,145),(623,119),(621,110),(613,94),(599,79),(593,75),
     (576,68),(553,67),(536,51),(528,46),(518,42),(508,40),(492,40),(480,43)),
    ((812,64),(794,69),(783,74),(767,84),(747,103),(737,117),(729,133),(723,155),
     (722,177),(725,196),(732,215),(743,234),(761,254),(776,265),(797,274),(815,277),
     (832,278),(848,277),(861,275),(873,271),(883,266),(896,257),(915,239),(926,223),
     (932,208),(936,192),(938,181),(938,158),(935,142),(927,122),(913,101),(902,90),
     (886,78),(868,69),(844,63),(828,63)),
)


SILHOUETTES = tuple(tuple(map(tuple, s)) for s in art_profile().get('silhouettes', SILHOUETTES))


SUBSCRIPTION_PHOTO_Y = 69


def portrait_geometry(index, extended=False):
    source,cx=[((0,24,357,307),800),((348,6,684,308),228),((705,49,956,290),211)][index]
    h=243 if index==2 else 417 if extended else 342
    w=round((source[2]-source[0])*h/(source[3]-source[1]))
    return source,cx-w//2,(w,h)


@lru_cache(maxsize=8)
def photographic_spread(index,light,extended=False):
    return compose_portrait(index,light,stage(light if index==2 else False),extended)


def compose_portrait(index,light,frame,extended=False):
    source,left,(w,h)=portrait_geometry(index,extended)
    raw=frame.crop(source)
    matte=Image.new('L',(3*raw.width,3*raw.height))
    vertices=[(round((x-source[0]+.5)*3),round((y-source[1]+.5)*3))
              for x,y in SILHOUETTES[index]]
    ImageDraw.Draw(matte).polygon(vertices,fill=255)
    alpha=matte.resize((w,h),Image.Resampling.LANCZOS)
    field=Image.new('RGB',(432, h+12) if index==2 else (1024,h),PAPER if light else INK)
    foot_y=round(([268,281,277][index]-source[1])*h/raw.height)
    foot_x=round(left+([194,518,830][index]-source[0])*h/raw.height)
    # A soft cast and a smaller contact shadow replace only the old floor.
    shadows = (((15,75,4,34 if light else 45,5),(3,39,2,60 if light else 72,2.6))
               if index==2 else
               ((38,116,7,40 if light else 78,8),(4,83 if index==0 else 47,3,80 if light else 112,2.7)))
    for offset,radius,depth,opacity,blur in shadows:
        shadow=Image.new('L',field.size)
        x=foot_x+offset
        ImageDraw.Draw(shadow).ellipse((x-radius,foot_y-depth//2,x+radius,foot_y+depth),fill=opacity)
        alpha_shadow=shadow.filter(ImageFilter.GaussianBlur(blur))
        if index==2:
            taper=Image.new('L',(1,field.height))
            taper.putdata([round(255*max(0,min(1,(foot_y+10-y)/5))) for y in range(field.height)])
            alpha_shadow=ImageChops.multiply(alpha_shadow,taper.resize(field.size))
        field.paste('#2c2824' if light else '#050505',(0,0,*field.size),alpha_shadow)
    field.paste(raw.resize((w,h),Image.Resampling.LANCZOS),(left,0),alpha)
    return field


def figure(draw,x,y,value,tint,width=445,size=144):
    if value is None:
        lettering(draw,(x,y+25),'No reading',round(size*.44),tint,'medium',width=width)
        return
    number=meter_value(value)[:-1]
    percent=display_font(round(size*.43),'regular')
    large=fitted_display(number,size,width-percent.getlength('%')-12,'demi')
    first,_,end,_=large.getmask(number).getbbox()
    unit_bearing=percent.getmask('%').getbbox()[0]
    baseline=y+round(size*.77)
    draw.text((x-first,baseline),number,font=large,fill=tint,anchor='ls')
    draw.text((x+end-first+8-unit_bearing,baseline),'%',font=percent,fill=tint,anchor='ls')


def status(row,now):
    return 'Last known' if row[4] else window_warning(row,now)


def separate_read(seen,weekly_seen):
    return seen and (not weekly_seen or stamp(seen)!=stamp(weekly_seen))


def primary(draw,index,row,now,light,extended):
    x=40 if index==0 else 480
    width=444 if index==0 else 504
    _,used,reset,_,_=row
    fg=DAY_INK if light else WHITE
    heading_y=98 if extended else 82
    lettering(draw,(x,heading_y),'Weekly usage',32,fg,'serif')
    qualifier=status(row,now)
    if qualifier:
        lettering(draw,(x+width,heading_y+7),qualifier,20,'#814b18' if light else '#ffce91','demi','rt',180)
    figure(draw,x,157 if extended else 130,used,fg,width,194 if extended else 156)
    lettering(draw,(x,360 if extended else 289),reset_countdown(reset,now),45 if extended else 38,fg,'medium',width=width)


def secondary(draw,row,left,right,light,tint,now,weekly_seen):
    label,used,reset,seen,_=row
    fg=DAY_INK if light else WHITE
    muted=DAY_GRAY if light else GRAY
    lettering(draw,(left,385),display_label(label),31,fg,'serif',width=right-left-142)
    qualifier=status(row,now)
    if qualifier:
        lettering(draw,(right,390),qualifier,19,muted,'demi','rt',120)
    metric=meter_value(used) if used is not None else 'No reading'
    lettering(draw,(left,423),metric,67 if used is not None else 36,tint if used is not None else muted,'demi',width=right-left)
    lettering(draw,(left,492),reset_countdown(reset,now),27,fg,width=right-left)
    if separate_read(seen,weekly_seen):
        lettering(draw,(left,532),'Read  '+stamp(seen),20,muted,width=right-left)


def session(draw,row,light,tint,now,weekly_seen):
    _,used,reset,seen,_=row
    fg=DAY_INK if light else WHITE
    muted=DAY_GRAY if light else GRAY
    rule='#c1bbb3' if light else '#4a4743'
    if used is None and reset is None and seen is None:
        lettering(draw,(40,504),'Session',27,fg,'serif')
        lettering(draw,(172,504),'No reading',25,muted)
        return
    lettering(draw,(40,404),'Session',31,fg,'serif')
    if used is None:
        lettering(draw,(40,455),'No reading',31,muted)
    else:
        lettering(draw,(40,449),meter_value(used),66,tint,'demi')
    fields=[(349,'Reset',reset_countdown(reset,now))]
    if separate_read(seen,weekly_seen):
        fields.append((691,'Read',stamp(seen)))
    for x,title,value in fields:
        draw.line((x-24,418,x-24,531),fill=rule)
        lettering(draw,(x,419),title,20,muted)
        lettering(draw,(x,468),value,29,fg,width=305)
    qualifier=status(row,now)
    if qualifier:
        lettering(draw,(158,414),qualifier,17,muted,'demi')


def subscription(t,rows,index,light,header,now):
    background = PAPER if light else INK
    page=Image.new('RGB',(1024,600),background)
    main=weekly_row(rows)
    draw=header(page,names[index],snapshot=True,back='Home',reading_at=main[3])
    rest=[row for row in rows if row[0].casefold() not in ('weekly','team weekly')]
    accent=(DAY_ACCENTS if light else NIGHT_ACCENTS)[index]
    ready_session=next((r for r in rest if r[0].casefold()=='session'),('Session',None,None,None,False))
    extended=index==1 and all(value is None for value in ready_session[1:4])
    if index==1:
        # The panel and browser use this JPEG comment to align motion with the rendered cloud.
        page.info['comment'] = b'ATELJE-CX-2' if extended else b'ATELJE-CX-1'
    page.paste(photographic_spread(index,light,extended),(0,SUBSCRIPTION_PHOTO_Y))
    primary(draw,index,main,now,light,extended)
    rule='#cbc5bc' if light else '#48433e'
    if index==0:
        model=next((r for r in rest if r[0].casefold()!='session'),None)
        if model:
            secondary(draw,model,40,484,light,accent,now,main[3])
            draw.line((511,389,511,548),fill=rule)
            secondary(draw,ready_session,540,984,light,accent,now,main[3])
        else:
            session(draw,ready_session,light,accent,now,main[3])
    else:
        session(draw,ready_session,light,accent,now,main[3])
    draw.line((40,563,984,563),fill=rule)
    lettering(draw,(40,589),'Mac tokenserver',17,DAY_GRAY if light else GRAY,anchor='ls')
    lettering(draw,(984,589),'Subscription allowance',17,DAY_GRAY if light else GRAY,anchor='rs')
    return page


def read_bot_report():
    try:
        report=json.loads(bot_shares_path().read_text())
        observed=datetime.fromisoformat(report['reported_at']).astimezone(TZ)
        if not isinstance(report['shares'],list):
            return {},None
        return report,observed
    except (KeyError,TypeError,ValueError,OSError):
        return {},None


def grok(t,rows,light,header,now):
    fg,muted,rule=(DAY_INK,DAY_GRAY,'#c9c2ba') if light else (WHITE,GRAY,'#49453f')
    page=Image.new('RGB',(1024,600),PAPER if light else INK)
    row=weekly_row(rows)
    _,used,reset,seen,_=row
    draw=header(page,'Grok Bot',snapshot=True,back='Home',reading_at=seen)
    page.paste(photographic_spread(2,light),(0,69))
    lettering(draw,(32,327),'Team weekly usage',28,fg,'serif')
    figure(draw,32,357,used,fg,377,164)
    lettering(draw,(32,516),reset_countdown(reset,now),34,fg,width=365)
    qualifier=status(row,now)
    if qualifier:
        lettering(draw,(398,336),qualifier,16,'#814b18' if light else '#ffce91','demi','rt',120)
    report,reported=read_bot_report()
    lettering(draw,(464,90),'Share of weekly bot usage',34,fg,'serif',width=532)
    if reported:
        lettering(draw,(464,141),report.get('source','Grok Bot report')+' · '+
                  reported.strftime('%d %b %Y, %H:%M %Z'),18,muted,width=529)
    shares=report.get('shares',[])
    if not shares:
        lettering(draw,(464,246),'No bot report',30,muted)
    if shares:
        pitch=min(55,424//len(shares))
        for j,(name,share) in enumerate(shares):
            y=166+j*pitch
            size=min(46,pitch-5)
            try:
                bot_head(page,report['avatars'],name,464,y+1,size,light)
            except (KeyError,OSError,ValueError):
                pass
            lettering(draw,(528,y+35),name,25,fg,'demi','ls',width=327)
            lettering(draw,(984,y+35),meter_value(share) if valid(share) else '—',35,fg,'demi','rs',119)
            if j<len(shares)-1:
                draw.line((528,y+pitch-3,984,y+pitch-3),fill=rule)
    return page


def render(t,rows,index,light,header,now):
    if index==2:
        return grok(t,rows,light,header,now)
    return subscription(t,rows,index,light,header,now)
