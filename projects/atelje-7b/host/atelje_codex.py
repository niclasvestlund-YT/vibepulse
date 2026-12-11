"""A small grounded roll of the glass Codex sculpture and its internal reflection."""
import cv2
import numpy as np
from PIL import Image

from paths import art_profile


class CodexMotion:
    box = (356, 25, 675, 300)

    def __init__(self, base):
        self.source = np.asarray(base.crop(self.box).convert("RGB"))
        h, w = self.source.shape[:2]
        self.y, self.x = np.mgrid[:h, :w].astype(np.float32)
        # The blue contact reflection belongs to the desk, not the glass.
        contour = [(384,148),(386,135),(396,117),(408,104),(425,94),(439,90),
                   (445,73),(455,59),(468,48),(486,41),(500,39),(513,41),
                   (530,48),(551,67),(571,67),(588,72),(603,82),(614,98),
                   (622,116),(624,132),(622,145),(633,162),(639,181),
                   (641,197),(637,214),(629,227),(617,240),(604,246),
                   (593,256),(578,267),(561,276),(541,282),(519,283),
                   (505,281),(491,276),(474,274),(455,273),(441,269),
                   (424,258),(414,247),(405,231),(402,213),(403,198),
                   (392,185),(385,170)]
        contour = art_profile().get('codex_contour', contour)
        self.silhouette = np.zeros((h,w),np.uint8)
        vertices = np.array(contour,np.int32)-np.array(self.box[:2],np.int32)
        cv2.fillPoly(self.silhouette,[vertices],255,lineType=cv2.LINE_AA)
        # Refine the traced envelope against the actual glass rim at this resolution.
        footprint = np.ones((11,11),np.uint8)
        init = np.where(self.silhouette>127,cv2.GC_PR_FGD,cv2.GC_PR_BGD).astype(np.uint8)
        init[cv2.erode(self.silhouette,footprint)>250] = cv2.GC_FGD
        init[cv2.dilate(self.silhouette,footprint)<5] = cv2.GC_BGD
        cv2.grabCut(self.source,init,None,np.zeros((1,65)),np.zeros((1,65)),2,cv2.GC_INIT_WITH_MASK)
        # Include the photographed anti-aliased blue fringe on the studio side
        # of the contour. Leaving even one bright pixel duplicates the old rim.
        rim = cv2.dilate((init%2*255).astype(np.uint8),np.ones((5,5),np.uint8))
        self.silhouette = cv2.GaussianBlur(rim,(3,3),.55)
        edge = cv2.dilate(self.silhouette,np.ones((7,7),np.uint8))
        self.back = cv2.inpaint(self.source,edge,5,cv2.INPAINT_TELEA)
        self.matte = self.silhouette.astype(np.float32)[:,:,None]/255
        self.texture = self.source.astype(np.float32)-self.back
        # Top of the crown crosses the home header. Taper all displacement to
        # zero before its patch edge; the photographed crown remains continuous.
        u = np.clip((self.y-24)/44,0,1)
        v = np.clip((254-self.y)/38,0,1)
        self.free = u*u*(3-2*u)*v*v*(3-2*v)
        self.old_glint = self.glint(141)

    def glint(self, center):
        skew = self.x + self.y*.34
        return np.exp(-((skew-center)/17)**2) * np.exp(-((self.y-90)/86)**2)

    def paint(self, frame, lean):
        lean = float(np.clip(lean,-1,1))
        if not lean:
            return
        # Slight lift, roll around the lower body, and a narrower reflection that
        # crosses the glass as the white terminal mark travels with the sculpture.
        mx = self.x - lean*(3.8+.065*(207-self.y))*self.free
        my = self.y + (4.5*abs(lean)-.065*lean*(self.x-158))*self.free
        result = cv2.remap(self.source,mx,my,cv2.INTER_CUBIC,borderMode=cv2.BORDER_REPLICATE)
        moved = cv2.remap(self.silhouette,mx,my,cv2.INTER_LINEAR)
        reflection = (self.glint(141+53*lean)-self.old_glint)*self.free*(moved/255)
        result = np.rint(np.clip(result.astype(np.float32)+reflection[:,:,None]*[21,25,31],0,255)).astype(np.uint8)
        delta = (result.astype(np.float32)-self.back)*(moved.astype(np.float32)[:,:,None]/255)
        result = np.rint(self.source+delta-self.texture*self.matte).clip(0,255).astype(np.uint8)
        frame.paste(Image.fromarray(result),self.box[:2],Image.fromarray(np.maximum(self.silhouette,moved)>0))
