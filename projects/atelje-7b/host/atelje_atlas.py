"""Pack photo motion as MCU-aligned JPEG crops, decoded once into board PSRAM."""
import io
import math
from copy import copy

import cv2
import numpy as np
from PIL import Image

from paths import ART as BOARD
from atelje_claude import ClaudeMotion
from atelje_codex import CodexMotion
from atelje_grok import GrokMotion
from atelje_detail import SUBSCRIPTION_PHOTO_Y, portrait_geometry
from atelje_profile_art import DETAIL_TURN_STEPS, detail_poses
from usage import jpeg

BOXES = ((32, 48, 352, 288), (352, 48, 688, 304), (704, 48, 960, 288))
LEAN_STEPS = 6
CRAB_BLINK_STEPS = 2
# Unequal rests across six lean cycles, including an occasional second blink.
CRAB_BLINK_PERIOD = 582
CRAB_BLINK_STARTS = (30,89,138,225,268,332,416,470,476,555)
TURN_STEPS = 9
BLINK_STEPS = 3
OUTWARD_STEPS = 6


class GrokOutwardMotion:
    """A shorter yaw toward the room, using the original sockets, enamel and lighting."""
    def __init__(self, grok):
        # Reflect the yaw coordinate and its inverse projection, never the photograph.
        # This reuses the existing ceramic texture solve and keeps the same eyelids.
        self.head = copy(grok)
        self.head.u = -grok.u
        self.head.rx = -grok.rx
        self.head.lean = -grok.lean

    def paint(self, frame, strength, blink=0):
        return self.head.paint(frame, .56*float(np.clip(strength,0,1)), blink)


class LightCeramic:
    """Keep the photographed rim, light and eye reflections in the black finish."""
    def __init__(self, base):
        self.box = GrokMotion.box
        pixels = np.asarray(base.crop(self.box))
        luminance = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
        yy, xx = np.indices(luminance.shape)
        u, v = (xx + self.box[0] - 830.5) / 108.5, (yy + self.box[1] - 170.5) / 108.3
        radius = np.sqrt(u*u + v*v)
        edge = np.clip((1.004-radius)*108 / 1.3,0,1)
        self.alpha = (edge*edge*(3-2*edge))[:,:,None]
        self.face = (radius < .85) & (v < .24) & (v > -.88)

    def paint(self, frame):
        original = np.asarray(frame.crop(self.box)).astype(np.float32)
        luma = cv2.cvtColor(original,cv2.COLOR_RGB2GRAY)
        value = luma / 255.
        lacquer = 5 + 25*value**2 + 36*value**7 + 44*value**18
        eyes = ((luma < 98) & self.face).astype('uint8')
        eyes = cv2.morphologyEx(eyes,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
        eye = cv2.GaussianBlur(eyes.astype('float32'),(0,0),0.7)[:,:,None]
        color = lacquer[:,:,None] + np.array([0,.5,2])
        color += (np.clip(225+luma*.18,225,253)[:,:,None]-color)*eye
        result = original + (color-original)*self.alpha
        frame.paste(Image.fromarray(np.rint(result).clip(0,255).astype('uint8')),self.box[:2])


def claude_detail_blink(base, controller):
    source,left,(w,h) = portrait_geometry(0)
    top = SUBSCRIPTION_PHOTO_Y
    sx,sy = w/(source[2]-source[0]),h/(source[3]-source[1])
    eyes = controller.eye_boxes
    # Align with the page JPEG. Leave a vertical guard MCU and keep side edges well inside the clay.
    box = (16*math.floor((left+(min(b[0] for b in eyes)-source[0])*sx-4)/16),
           16*math.floor((top+(min(b[1] for b in eyes)-source[1])*sy)/16)-16,
           16*math.ceil((left+(max(b[2] for b in eyes)-source[0])*sx+4)/16),
           16*math.ceil((top+(max(b[3] for b in eyes)-source[1])*sy)/16)+16)
    local = (box[0]-left,box[1]-top,box[2]-left,box[3]-top)
    crops = []
    for step in range(CRAB_BLINK_STEPS+1):
        frame = base.copy()
        controller.blink(frame,step/CRAB_BLINK_STEPS)
        portrait = frame.crop(source).resize((w,h),Image.Resampling.LANCZOS)
        # Both studio finishes have the same fully opaque clay pixels inside this patch.
        crops.append(portrait.crop(local))
    return box,crops


def export(root, assets):
    with Image.open(BOARD/'atelje-stage.png') as source:
        if source.size != (1024,312):
            raise ValueError('Unexpected dimensions for the Ateljé studio photograph')
        base = Image.new('RGB',(1024,600))
        base.paste(source.convert('RGB'),(0,0))
    material = LightCeramic(base)
    light = base.copy()
    material.paint(light)
    light.save(root / 'atelje-light-stage.png')
    glass_blend = Image.fromarray(np.repeat(
        np.minimum(np.arange(256, dtype=np.float32)/13,1)[:,None]*255,336,axis=1
    ).astype(np.uint8))
    # The fixed crown of Codex leaves the theme and timestamp row untouched.
    controllers = (ClaudeMotion(base), CodexMotion(base), GrokMotion(base))
    outward = GrokOutwardMotion(controllers[2])
    starts = []
    sizes = []
    for group, agent in enumerate((0,1,2,2)):
        starts.append(len(assets))
        steps = ([(0,)] + [(s/LEAN_STEPS,) for s in range(1,LEAN_STEPS+1)]
                 + [(-s/LEAN_STEPS,) for s in range(1,LEAN_STEPS+1)]) if agent < 2 else (
                    [(0,0)] + [(s/TURN_STEPS,0) for s in range(1,TURN_STEPS+1)]
                    + [(0,s/BLINK_STEPS) for s in range(1,BLINK_STEPS+1)]
                    + [(-s/OUTWARD_STEPS,0) for s in range(1,OUTWARD_STEPS+1)])
        if agent == 0:
            steps += [(0,s/CRAB_BLINK_STEPS) for s in range(1,CRAB_BLINK_STEPS+1)]
        sizes.append(len(steps))
        for pose in steps:
            frame = base.copy()
            if agent == 0 and len(pose)==2:
                controllers[0].blink(frame,pose[1])
            elif agent == 2 and pose[0] < 0:
                outward.paint(frame,-pose[0])
            else:
                controllers[agent].paint(frame,*pose)
            if group == 3:
                material.paint(frame)
            crop = frame.crop(BOXES[agent])
            if agent == 1 and pose[0]:
                crop = Image.composite(crop,base.crop(BOXES[agent]),glass_blend)
            encoded = io.BytesIO()
            crop.save(encoded,'JPEG',quality=92,subsampling=2)
            assets.append(encoded.getvalue())
    detail_box,detail_frames = claude_detail_blink(base,controllers[0])
    starts.append(len(assets))
    sizes.append(len(detail_frames))
    assets.extend(jpeg(frame) for frame in detail_frames)
    boxes = [*BOXES,BOXES[2],detail_box]
    for box,frames in detail_poses(base,light,material,controllers[2],outward,BLINK_STEPS):
        starts.append(len(assets))
        sizes.append(len(frames))
        boxes.append(box)
        assets.extend(jpeg(frame) for frame in frames)
    lines = ['/* Generated by atelje_atlas.py. */',
             f'#define LEAN_STEPS {LEAN_STEPS}', f'#define CRAB_BLINK_STEPS {CRAB_BLINK_STEPS}',
             f'#define TURN_STEPS {TURN_STEPS}',
             f'#define BLINK_STEPS {BLINK_STEPS}', f'#define OUTWARD_STEPS {OUTWARD_STEPS}',
             '#define CLAUDE_DETAIL_GROUP 4',
             '#define CLAUDE_BODY_GROUP 5', '#define CODEX_BODY_GROUP 7',
             '#define CODEX_EXTENDED_GROUP 9', '#define GROK_BODY_GROUP 11',
             f'#define DETAIL_TURN_STEPS {DETAIL_TURN_STEPS}',
             f'#define CRAB_BLINK_PERIOD {CRAB_BLINK_PERIOD}',
             'static const unsigned crab_blink_starts[]={'+','.join(map(str,CRAB_BLINK_STARTS))+'};',
             f'#define MAX_ATELJE_FRAMES {max(sizes)}',
             'static const struct { int x, y, w, h, start, count; } photo_groups[] = {']
    for group, (x,y,r,b) in enumerate(boxes):
        lines.append(f'    {{{x},{y},{r-x},{b-y},{starts[group]},{sizes[group]}}},')
    (root/'atelje_atlas.h').write_text('\n'.join(lines+['};','']))
