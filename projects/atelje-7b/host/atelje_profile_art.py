"""Photographic poses for the three account portraits, in native page coordinates."""
import cv2
import numpy as np
from PIL import Image

from atelje_detail import SUBSCRIPTION_PHOTO_Y, compose_portrait, portrait_geometry
from atelje_surface import INK, PAPER


# JPEG MCU-aligned fields. All end before the account-copy and secondary quota rows.
PROFILE_BOXES = ((640,112,1008,384), (48,80,416,400), (16,96,448,464), (64,64,352,320))
DETAIL_TURN_STEPS = 4


def portrait_field(spread,box,light):
    x0,y0,x1,y1 = box
    field = Image.new('RGB',(x1-x0,y1-y0),PAPER if light else INK)
    field.paste(spread,(-x0,SUBSCRIPTION_PHOTO_Y-y0))
    return field


class PlantedMotion:
    """Roll the photographed sculpture around its contact point; the desk stays still."""

    def __init__(self, index, extended, box):
        source,left,(w,h) = portrait_geometry(index,extended)
        sx,sy = w/(source[2]-source[0]),h/(source[3]-source[1])
        # Contact centres in the original studio photograph.
        foot_x,foot_y = ((194,268),(512,281),(830,277))[index]
        self.foot_x = left+(foot_x-source[0])*sx-box[0]
        self.foot_y = SUBSCRIPTION_PHOTO_Y+(foot_y-source[1])*sy-box[1]
        self.y,self.x = np.indices((box[3]-box[1],box[2]-box[0]),dtype=np.float32)
        self.above = np.maximum(0,self.foot_y-self.y)
        # Displacement and its slope are zero at the base, including the cast shadow below.
        free = np.clip(self.above/(50*sy),0,1)
        self.free = free*free*(3-2*free)
        self.index = index
        self.scale = sy

    def paint(self, photo, lean):
        if not lean:
            return photo
        source = np.asarray(photo)
        angle = np.deg2rad((2.0,2.3,3.6)[self.index]*lean)
        offset = self.x-self.foot_x
        # Inverse rotation about the lower body, anchored by the contact attenuation.
        mx = self.x-self.free*(np.sin(angle)*self.above+(1-np.cos(angle))*offset)
        my = self.y-self.free*(np.sin(angle)*offset-(1-np.cos(angle))*self.above)
        if self.index==1:
            # The glass rises slightly as it tips. Its original terminal mark moves with it.
            my += self.free*(2.3*self.scale*abs(lean))
        moving = cv2.remap(source,mx.astype('float32'),my.astype('float32'),cv2.INTER_CUBIC,
                           borderMode=cv2.BORDER_REPLICATE)
        if self.index==1:
            # A small change of reflection restricted to the blue glass.
            red,green,blue = cv2.split(moving.astype('float32'))
            glass = np.clip((blue-np.maximum(red,green)-12)/80,0,1)
            diagonal = (offset+.38*(self.y-self.foot_y))/self.scale
            before = np.exp(-((diagonal+90)/24)**2)
            after = np.exp(-((diagonal+90-26*lean)/24)**2)
            glint = (glass*self.free*(after-before))[:,:,None]
            moving = np.rint(np.clip(moving+glint*[13,16,20],0,255)).astype('uint8')
        return Image.fromarray(moving)


def detail_poses(base, light_base, material, grok, outward, blink_steps):
    """Yield each dark/light pair in the order advertised by the native atlas header."""
    levels = [s/DETAIL_TURN_STEPS for s in range(1,DETAIL_TURN_STEPS+1)]
    for variant,(index,extended) in enumerate(((0,False),(1,False),(1,True),(2,False))):
        box = PROFILE_BOXES[variant]
        motion = PlantedMotion(index,extended,box)
        for light in (False,True):
            source = light_base if index==2 and light else base
            still = portrait_field(compose_portrait(index,light,source,extended),box,light)
            frames = [still]
            for direction in (1,-1):
                for level in levels:
                    photo = still
                    if index==2:
                        frame = base.copy()
                        # The two spherical projections hold their own ceramic reflections.
                        # Outward idle looks into the room; the other set is used for Codex.
                        head = outward.head if direction>0 else grok
                        head.paint(frame,.93*level)
                        if light:
                            material.paint(frame)
                        photo = portrait_field(compose_portrait(index,light,frame),box,light)
                    frames.append(motion.paint(photo,direction*level))
            if index==2:
                for step in range(1,blink_steps+1):
                    frame = base.copy()
                    grok.paint(frame,0,step/blink_steps)
                    if light:
                        material.paint(frame)
                    frames.append(portrait_field(compose_portrait(index,light,frame),box,light))
            yield box,frames
