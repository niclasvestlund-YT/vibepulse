"""A small planted weight shift for the clay Claude portrait in Ateljé."""

import cv2
import numpy as np
from PIL import Image

from paths import art_profile


def smoothstep(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


class ClaudeMotion:
    box = (45, 58, 343, 275)
    eye_boxes = ((124,118,156,171),(231,118,263,171))

    def __init__(self, base: Image.Image):
        self._lids = []
        for index, box in enumerate(self.eye_boxes):
            x0,y0,x1,y1 = box
            eye = np.asarray(base.crop(box).convert("RGB"),dtype=np.float32)
            # Replace the socket with photographed clay from beside that eye.
            # A feathered patch preserves the lighting and original grain at the edge.
            shift = 30 if index == 0 else -30
            clay = np.asarray(base.crop((x0+shift,y0,x1+shift,y1)).convert("RGB"),dtype=np.float32)
            yy,xx = np.indices(eye.shape[:2],dtype=np.float32)
            edge_x = np.minimum(xx, x1-x0-1-xx)
            edge_y = np.minimum(yy, y1-y0-1-yy)
            feather = smoothstep(np.minimum(edge_x,edge_y)/5)
            clay = clay + np.median((eye-clay)[feather<.2],axis=0)
            socket = (eye-clay)*feather[:,:,None]
            self._lids.append((box,eye-socket,socket,xx,yy))
        self._pixels = np.array(base.crop(self.box).convert("RGB"))
        h, w = self._pixels.shape[:2]
        local_y, local_x = np.mgrid[:h, :w].astype(np.float32)
        self._x, self._y = local_x, local_y
        x = local_x + self.box[0]
        y = local_y + self.box[1]

        # The clay silhouette includes the outstretched arms and spaces between toes.
        outline = np.array([
            (97, 148), (97, 97), (98, 88), (101, 82), (108, 79),
            (116, 78), (273, 78), (283, 80), (289, 86), (291, 95),
            (291, 149), (314, 150), (321, 154), (324, 163),
            (324, 189), (321, 195), (315, 198), (291, 198),
            (290, 226), (286, 231), (279, 231), (277, 265),
            (273, 269), (252, 269), (248, 266), (248, 232),
            (242, 232), (242, 265), (238, 270), (219, 270),
            (216, 266), (214, 232), (173, 232), (172, 265),
            (168, 270), (147, 270), (144, 267), (144, 232),
            (139, 232), (138, 265), (135, 270), (115, 270),
            (111, 266), (110, 233), (101, 231), (97, 226),
            (96, 198), (71, 198), (65, 195), (63, 190),
            (63, 164), (65, 156), (71, 151), (96, 150),
        ], np.int32)
        custom = art_profile().get('claude_outline')
        if custom:
            outline = np.array(custom, np.int32)
        outline -= np.array(self.box[:2], np.int32)
        self._silhouette = np.zeros((h, w), np.uint8)
        cv2.fillPoly(self._silhouette, [outline], 255, lineType=cv2.LINE_AA)
        self._silhouette = cv2.dilate(self._silhouette,np.ones((3,3),np.uint8))
        self._edge = cv2.dilate(self._silhouette,np.ones((5,5),np.uint8))
        self._back = cv2.inpaint(self._pixels,self._edge,5,cv2.INPAINT_TELEA)
        self._matte = self._silhouette.astype(np.float32)[:,:,None]/255
        self._texture = self._pixels.astype(np.float32) - self._back
        body = smoothstep((270-y)/42)
        self._dx = (5.4 + .045*(232-y))*body
        self._roll = .034*(x-194)*body
        self._rise = 2.2*body
        # On either lean, the outside toe unloads first. The two supporting feet
        # remain anchored, and the motion blends back into the block above each leg.
        toes = smoothstep((y-223)/40)
        self._left = toes * (np.exp(-((x-125)/14)**4) + .32*np.exp(-((x-158)/13)**4))
        self._right = toes * (np.exp(-((x-263)/14)**4) + .32*np.exp(-((x-227)/13)**4))
        eyes = np.maximum(np.exp(-((x-140)/18)**4),np.exp(-((x-247)/18)**4))
        self._eyes = eyes*np.exp(-((y-144)/27)**4)

    def blink(self, frame: Image.Image, closed: float) -> None:
        if closed <= 0:
            return
        # Compress the actual dark inset and its rim into a slim horizontal slit.
        # The lower lid rises slightly less than the upper lid descends.
        for box,clay,socket,xx,yy in self._lids:
            centre = 144-box[1]
            source_y = centre+(yy-centre-3*closed)/(1-.875*closed)
            lid = cv2.remap(socket,xx,source_y,cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT)
            pixels = np.rint(clay+lid).clip(0,255).astype(np.uint8)
            frame.paste(Image.fromarray(pixels),box[:2])

    def paint(self, frame: Image.Image, lean: float) -> None:
        """Warp the original photographic pixels; zero leaves the frame untouched."""
        strength = float(np.clip(lean, -1.0, 1.0))
        if strength == 0.0:
            return
        toe = self._left if strength>0 else self._right
        mx = self._x-strength*(self._dx+4.8*toe+2.6*self._eyes)
        my = self._y-strength*self._roll+abs(strength)*(self._rise+4.9*toe)
        pixels = cv2.remap(self._pixels,mx,my,cv2.INTER_CUBIC,borderMode=cv2.BORDER_REPLICATE)
        moved = cv2.remap(self._silhouette,mx,my,cv2.INTER_LINEAR)
        # Reveal the still studio where a limb was; never drag part of the old
        # outline or its floor shadow alongside the moving foot.
        delta = (pixels.astype(np.float32)-self._back)*(moved.astype(np.float32)[:,:,None]/255)
        result = np.rint(self._pixels+delta-self._texture*self._matte).clip(0,255).astype(np.uint8)
        frame.paste(Image.fromarray(result),self.box[:2],Image.fromarray(np.maximum(self._silhouette,moved)>0))
