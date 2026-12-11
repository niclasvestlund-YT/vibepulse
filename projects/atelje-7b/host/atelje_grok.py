"""Animate the ceramic Grok portrait in the original 1024×600 atelier scene."""
import math

import cv2
import numpy as np
from PIL import Image
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import spsolve


def _ceramic(image, masked):
    """Extend the surrounding low-frequency light and its gradient into both eye sockets."""
    y, x = np.nonzero(masked)
    count = len(x)
    indices = np.full(masked.shape, -1, dtype=int)
    indices[y, x] = np.arange(count)
    smooth = cv2.GaussianBlur(image, (0, 0), 2.4).astype(float)
    rhs = np.zeros((count, 3), dtype=float)
    rows, columns, weights = [np.arange(count)], [np.arange(count)], [np.full(count, 20.)]
    # Biharmonic stencil matches slopes as well as colors across the removed features.
    stencil = [(dx, dy, -8.) for dx, dy in ((1,0),(-1,0),(0,1),(0,-1))]
    stencil += [(dx, dy, 2.) for dx, dy in ((1,1),(-1,1),(1,-1),(-1,-1))]
    stencil += [(dx, dy, 1.) for dx, dy in ((2,0),(-2,0),(0,2),(0,-2))]
    for dx, dy, weight in stencil:
        neighbor = indices[y+dy, x+dx]
        unknown = neighbor >= 0
        rows.append(np.flatnonzero(unknown))
        columns.append(neighbor[unknown])
        weights.append(np.full(unknown.sum(), weight))
        rhs[~unknown] -= weight*smooth[y[~unknown]+dy, x[~unknown]+dx]
    system = coo_matrix((np.concatenate(weights), (np.concatenate(rows), np.concatenate(columns))),
                        shape=(count,count)).tocsc()
    result = image.copy()
    result[y, x] = np.uint8(np.clip(np.rint(spsolve(system, rhs)), 0, 255))
    return result


class GrokMotion:
    """Paint a glance towards Codex and an independent blink on a PIL RGB frame."""

    box = (710, 52, 952, 288)

    def __init__(self, base):
        if base.size != (1024, 600):
            raise ValueError("GrokMotion requires the original 1024×600 panel coordinates")
        self.original = np.array(base.crop(self.box).convert("RGB"))
        x0, y0, _, _ = self.box
        height, width = self.original.shape[:2]
        self.y, self.x = np.indices((height, width), dtype=np.float32)
        self.cx, self.cy = 830.5-x0, 170.5-y0
        self.rx, self.ry = 108.5, 108.3
        self.u = (self.x-self.cx)/self.rx
        self.v = (self.y-self.cy)/self.ry
        radius_sq = self.u*self.u + self.v*self.v
        self.w = np.sqrt(np.maximum(0, 1-radius_sq))
        # Anchor the body at its contact shadow. The surroundings only move at the rim.
        taper = np.clip((1.10-np.sqrt(radius_sq))/.10, 0, 1)
        taper = taper*taper*(3-2*taper)
        self.lean = np.clip((278-y0-self.y)/204, 0, 1)*taper

        gray = cv2.cvtColor(self.original, cv2.COLOR_RGB2GRAY)
        self.eyes = []
        erase = np.zeros((height, width), np.uint8)
        for bounds in ((796, 115, 848, 181), (847, 93, 899, 157)):
            left, top, right, bottom = bounds
            in_eye = ((self.x>=left-x0) & (self.x<right-x0)
                      & (self.y>=top-y0) & (self.y<bottom-y0))
            dark = np.uint8((gray<95) & in_eye)*255
            contours = cv2.findContours(dark, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
            silhouette = np.zeros_like(dark)
            cv2.drawContours(silhouette, [max(contours, key=cv2.contourArea)], -1, 255, -1)
            points_y, points_x = np.nonzero(silhouette)
            coords = np.stack((points_x, points_y), axis=1)
            center = coords.mean(axis=0)
            axis = np.linalg.eigh(np.cov(coords.T))[1][:, -1]
            if axis[1] < 0:
                axis = -axis
            # Keep the dark rim, reflected light and contact shadow from the photograph.
            support = cv2.dilate(silhouette, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13)))
            erase = np.maximum(erase, cv2.dilate(silhouette, cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(23,23))))
            edge = cv2.GaussianBlur(support, (0, 0), .85).astype(np.float32)/255
            solid = cv2.GaussianBlur(silhouette, (0, 0), .85).astype(np.float32)/255
            self.eyes.append((center, axis, edge, solid))

        # A smooth underlying ceramic surface is revealed where the eye used to be.
        self.clean = _ceramic(self.original, erase)

    @staticmethod
    def _sample(image, x, y):
        return cv2.remap(image, x.astype(np.float32), y.astype(np.float32),
                         cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

    def paint(self, frame, turn=0.0, blink=0.0):
        """Mutate and return frame. At (0, 0), every pixel is left untouched."""
        turn = float(np.clip(turn, 0, 1))
        blink = float(np.clip(blink, 0, 1))
        if not (turn or blink):
            return frame

        # Inverse projection of yaw and pitch from the visible sphere to its source texture.
        yaw = math.radians(-42)*turn
        pitch = math.radians(14)*turn
        sin_y, cos_y = math.sin(yaw), math.cos(yaw)
        sin_p, cos_p = math.sin(pitch), math.cos(pitch)
        v = self.v*cos_p-self.w*sin_p
        depth = self.v*sin_p+self.w*cos_p
        u = self.u*cos_y-depth*sin_y
        on_front = (self.u*sin_y+depth*cos_y>0) & (self.w>0)
        source_x = self.cx+self.rx*u
        source_y = self.cy+self.ry*v
        rendered = self.clean.astype(np.float32)
        for center, axis, edge, solid in self.eyes:
            dx, dy = source_x-center[0], source_y-center[1]
            ax, ay = axis
            across = dx*ay-dy*ax
            along = dx*ax+dy*ay
            # The lid closes along the eye's own long axis into a shallow curved slit.
            lid = blink*(2.4-1.6*np.minimum(1, (across/12)**2))
            along = (along-lid)/(1-.92*blink)
            eye_x = center[0]+along*ax+across*ay
            eye_y = center[1]+along*ay-across*ax
            alpha = self._sample(edge, eye_x, eye_y)*on_front
            opaque = self._sample(solid, eye_x, eye_y)
            texture = self._sample(self.original, eye_x, eye_y).astype(np.float32)
            backdrop = self._sample(self.clean, eye_x, eye_y).astype(np.float32)
            # The glossy eye retains its black enamel; its soft rim takes the local light.
            texture += (self.clean-backdrop)*(1-opaque[:, :, None])
            rendered += (texture-rendered)*alpha[:, :, None]

        rendered = np.uint8(np.clip(np.rint(rendered), 0, 255))
        if turn:
            rendered = self._sample(rendered, self.x+3.2*turn*self.lean,
                                    self.y-1.75*turn*self.lean)
        changed = np.any(rendered != self.original, axis=2)
        frame.paste(Image.fromarray(rendered), self.box[:2], Image.fromarray(changed))
        return frame
