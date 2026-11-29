"""Reusable, lossless preparation for the approved watermark matcher."""
from functools import lru_cache
import hashlib
from importlib.metadata import PackageNotFoundError, version as package_version
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .job_manager import atomic_json


class ReferenceTemplates:
    """Hold verified crops for one audit. Save-time checks use a fresh instance."""

    def __init__(self):
        self.verified = set()

        @lru_cache(maxsize=8)
        def decode(path, digest):
            content = Path(path).read_bytes()
            if hashlib.sha256(content).hexdigest() != digest:
                raise ValueError('STYLE_REFERENCE_CHANGED')
            with Image.open(BytesIO(content)) as image:
                return image.convert('RGB')

        @lru_cache(maxsize=512)
        def crop(path, digest, box):
            image = decode(path, digest)
            return np.array(image.crop(tuple(round(v*n) for v,n in zip(box, image.size*2))))

        @lru_cache(maxsize=256)
        def resized(key, width, height):
            template = cv2.resize(crop(*key), (width, height))
            if template.std(axis=(0,1)).max() < 8:
                return None
            identity = (template.shape, hashlib.sha256(template.tobytes()).digest())
            return template, identity, template.sum(axis=(0,1), dtype=np.int64)

        self.crop = crop
        self.resized = resized

    def verify(self, path, digest):
        if (path, digest) not in self.verified:
            if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
                raise ValueError('STYLE_REFERENCE_CHANGED')
            self.verified.add((path, digest))


class ImageTemplateSearch:
    """Share search geometry but leave approval and overlap checks with each rule."""

    def __init__(self, image):
        self.image = image
        self.integral = None
        self.minimum = image.min(axis=(0,1)).astype(np.int64)
        self.maximum = image.max(axis=(0,1)).astype(np.int64)
        self.direct_hits = {}
        self.edge_hits = {}
        self.edges = None
        self.colour_hits = {}
        self.channels = None
        self.stroke_hits = {}
        self.directions = None
        self.palette_masks = {}
        self.scene_features = None
        self.scaled_hits = {}
        self.graphic_gray = None

    def framed_graphic(self, tile, sizes):
        from .framed_graphic import isolated_graphic, locate
        crop = isolated_graphic(tile)
        if crop is None:
            return ()
        if self.graphic_gray is None:
            self.graphic_gray = cv2.cvtColor(self.image, cv2.COLOR_RGB2GRAY)
        h, w = tile.shape[:2]
        return locate(self.image, self.graphic_gray, crop, [(tw/w, th/h) for tw, th in sizes])

    def _rectangle(self, x0, y0, x1, y1):
        integral = self.integral
        return integral[y1[:,None],x1]-integral[y0[:,None],x1]-integral[y1[:,None],x0]+integral[y0[:,None],x0]

    def _bounds(self, width, height):
        pixels_h, pixels_w = self.image.shape[:2]
        step_x, step_y = min(32,max(1,width//10)), min(32,max(1,height//10))
        # A dense grid would cost more than the scan it may reject.
        if step_x*step_y < 64 or pixels_h*pixels_w > 4_000_000:
            return None
        if self.integral is None:
            self.integral = cv2.integral(self.image, sdepth=cv2.CV_64F)
        x = np.arange(0,pixels_w-width+1,step_x)
        y = np.arange(0,pixels_h-height+1,step_y)
        last_x = np.minimum(x+step_x-1,pixels_w-width)
        last_y = np.minimum(y+step_y-1,pixels_h-height)
        # Every window contains the intersection and stays inside the union.
        # RGB channel sums bound its minimum possible L1 error by the triangle inequality.
        common = self._rectangle(last_x,last_y,x+width,y+height)
        union = self._rectangle(x,y,last_x+width,last_y+height)
        area = width*height
        intersection_area = (y+height-last_y)[:,None]*(x+width-last_x)
        union_area = (last_y+height-y)[:,None]*(last_x+width-x)
        low = np.maximum(common,union-(union_area-area)[:,:,None]*255)
        high = np.minimum(union,common+(area-intersection_area)[:,:,None]*255)
        return low,high

    def _color_possible(self, template, totals):
        area = template.shape[0]*template.shape[1]
        low,high = self.minimum*area,self.maximum*area
        if np.maximum(0,np.maximum(low-totals,totals-high)).sum() >= 12*template.size:
            return False
        bounds = self._bounds(template.shape[1],template.shape[0])
        if bounds is None:
            return True
        low,high = bounds
        return bool(np.any(np.maximum(0,np.maximum(low-totals,totals-high)).sum(axis=2) < 12*template.size))

    def direct(self, template, identity, totals):
        if identity not in self.direct_hits:
            self.direct_hits[identity] = tuple(self._direct(template)) if self._color_possible(template,totals) else ()
        return self.direct_hits[identity]

    def _direct(self, template):
        height,width = template.shape[:2]
        scores = cv2.matchTemplate(self.image,template,cv2.TM_CCOEFF_NORMED)
        if cv2.minMaxLoc(scores)[1] < .97:
            return
        flat = scores.ravel()
        indexes = np.flatnonzero(flat >= .97)
        order = indexes[np.argsort(-flat[indexes],kind='stable')]
        for index in order:
            if flat[index] < .97:
                continue
            y,x = divmod(int(index),scores.shape[1])
            if cv2.norm(self.image[y:y+height,x:x+width],template,cv2.NORM_L1) < 12*template.size:
                yield x,y
            # A high-scoring color mismatch suppressed neighbors in the original matcher as well.
            scores[max(0,y-height//2):y+height//2+1,max(0,x-width//2):x+width//2+1] = -1

    def edge(self, template, identity):
        if identity not in self.edge_hits:
            from .shop_template import locate
            if self.edges is None:
                self.edges = cv2.Canny(cv2.cvtColor(self.image,cv2.COLOR_RGB2GRAY),35,90)
            self.edge_hits[identity] = tuple(locate(self.image,template,self.edges))
        return self.edge_hits[identity]

    def strokes(self, template, identity):
        if identity not in self.stroke_hits:
            from .shop_template import locate_strokes, locate_single_ink, stroke_directions
            if self.directions is None:
                self.directions, _ = stroke_directions(cv2.cvtColor(self.image,cv2.COLOR_RGB2GRAY))
            self.stroke_hits[identity] = tuple(dict.fromkeys((*locate_strokes(template,self.directions),
                *locate_single_ink(self.image,template,self.palette_masks))))
        return self.stroke_hits[identity]

    def variable_scale(self, tile, identity):
        """Use feature correspondences to propose a size, then verify the entire isolated stamp."""
        from .shop_template import foreground
        if identity in self.scaled_hits:
            return self.scaled_hits[identity]
        self.scaled_hits[identity]=()
        h,w=tile.shape[:2]
        if min(h,w)<18 or max(h,w)<52 or foreground(tile) is None:
            return ()
        sift=cv2.SIFT_create(nfeatures=2400,contrastThreshold=.025)
        template=cv2.cvtColor(tile,cv2.COLOR_RGB2GRAY)
        points,descriptors=sift.detectAndCompute(template,None)
        if descriptors is None or len(points)<9:
            return ()
        if self.scene_features is None:
            gray=cv2.cvtColor(self.image,cv2.COLOR_RGB2GRAY)
            self.scene_features=sift.detectAndCompute(gray,None)
        scene,features=self.scene_features
        if features is None or len(scene)<2:
            return ()
        # Match scene descriptors against the single approved reference. Two
        # legitimate copies on the photo therefore do not compete in the ratio test.
        matcher = cv2.BFMatcher()
        pairs = matcher.knnMatch(features, descriptors, k=2)
        correspondences = {(a.trainIdx,a.queryIdx) for a,b in pairs if a.distance < .75*b.distance}
        forwards = matcher.knnMatch(descriptors,features,k=2)
        correspondences.update((a.queryIdx,a.trainIdx) for a,b in forwards if a.distance < .75*b.distance)
        ref = np.float32([points[i].pt for i,j in sorted(correspondences)])
        obs = np.float32([scene[j].pt for i,j in sorted(correspondences)])
        boxes = []
        for _ in range(8):
            if len(ref) < 7:
                break
            matrix,inliers = cv2.estimateAffinePartial2D(ref,obs,method=cv2.RANSAC,ransacReprojThreshold=1.6)
            if matrix is None or inliers.sum() < 7:
                break
            selected = inliers.ravel().astype(bool)
            box = self._verify_scale(tile,template,matrix,ref[selected])
            if box:
                boxes.append(box)
            ref,obs = ref[~selected],obs[~selected]
        self.scaled_hits[identity] = tuple(boxes)
        return self.scaled_hits[identity]

    def _verify_scale(self, tile, template, matrix, matched):
        from .shop_template import foreground
        h,w = tile.shape[:2]
        if np.ptp(matched[:,0])<.42*w or np.ptp(matched[:,1])<.20*h:
            return ()
        scale,turn=matrix[0,:2]
        if not .35<=scale<=2.8 or abs(turn)>.023*scale:
            return ()
        corners=cv2.transform(np.float32([[[0,0],[w,0],[0,h],[w,h]]]),matrix)[0]
        x,y=np.rint(corners.min(axis=0)).astype(int)
        r,b=np.rint(corners.max(axis=0)).astype(int)
        if min(x,y)<0 or r>self.image.shape[1] or b>self.image.shape[0] or min(r-x,b-y)<8:
            return ()
        observed=cv2.warpAffine(self.image,matrix,(w,h),flags=cv2.WARP_INVERSE_MAP|cv2.INTER_LINEAR)
        observed_edges=cv2.Canny(cv2.cvtColor(observed,cv2.COLOR_RGB2GRAY),30,82)
        expected_edges=cv2.Canny(template,35,90)>0
        distance=cv2.distanceTransform(255-observed_edges,cv2.DIST_L2,3)
        for band in np.array_split(np.arange(w),6):
            mask=expected_edges[:,band]
            if mask.sum()>=8 and (distance[:,band][mask]<=1.6).mean()<.90:
                return ()
        if expected_edges.sum()<30 or (distance[expected_edges]<=1.6).mean()<.96:
            return ()
        # Appearance as well as edge layout must agree on the letter cores.
        ref_ink=foreground(tile)
        core=cv2.erode(ref_ink,np.ones((3,3),np.uint8))>0
        if core.sum()<12:
            return ()
        delta=np.abs(observed.astype(np.int16)-tile.astype(np.int16)).max(axis=2)
        if np.quantile(delta[core],.72)>48:
            return ()
        return int(x), int(y), int(r), int(b)

    def colour(self, template, identity):
        if identity not in self.colour_hits:
            from .shop_template import locate_colour, strong_channels
            if self.channels is None:
                self.channels = strong_channels(self.image)
            self.colour_hits[identity] = tuple(locate_colour(self.image, template, self.channels))
        return self.colour_hits[identity]


class _VerifiedMatches:
    def __init__(self):
        self.hits = {}

    def get(self, source, cross_search):
        return self.hits.get((source, cross_search))

    def put(self, source, cross_search, hits):
        self.hits[(source, cross_search)] = hits


class VerificationMatchMemo:
    """Reuse fresh matches across references during one plan compilation."""

    def __init__(self):
        self.scopes = {}

    def for_rules(self, rules, source_store):
        serialized = json.dumps(rules, sort_keys=True, ensure_ascii=False).encode()
        scope = (hashlib.sha256(serialized).digest(), source_store)
        if scope not in self.scopes:
            self.scopes[scope] = _VerifiedMatches()
        return self.scopes[scope]


class MatchCache:
    """Share completed audit matches across jobs with identical inputs and matcher code."""

    def __init__(self, directory, rules, source_store):
        import PIL
        root = Path(__file__).parent
        dependencies = ('watermark_matching.py','global_styles.py','shop_lettering.py',
                        'shop_template.py','template_glyphs.py','ocr_runtime.py','supplier_text_locator.py','diagonal_colour.py',
                        'framed_graphic.py')
        assets = sorted((root/'assets').glob('global-*.png'))
        version = [hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in [*(root/name for name in dependencies),*assets]]
        ocr_packages = {}
        for name in ('rapidocr-onnxruntime','onnxruntime','onnxruntime-directml','onnxruntime-gpu'):
            try:
                ocr_packages[name] = package_version(name)
            except PackageNotFoundError:
                continue
        ocr_spec = find_spec('rapidocr_onnxruntime')
        if ocr_spec and ocr_spec.origin:
            ocr_root = Path(ocr_spec.origin).parent
            ocr_files = sorted(ocr_root.glob('*.yaml')) + sorted((ocr_root/'models').glob('*.onnx'))
            version.extend(hashlib.sha256(path.read_bytes()).hexdigest() for path in ocr_files)
        runtime = [cv2.__version__,np.__version__,PIL.__version__,ocr_packages]
        self.context = self._digest([rules,source_store,version,runtime])
        self.directory = Path(directory)
        self.directory.mkdir(parents=True,exist_ok=True)

    @staticmethod
    def _digest(value):
        return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def _path(self, source, cross_search):
        key = self._digest([self.context,source,cross_search])
        return self.directory/(key+'.json')

    def get(self, source, cross_search):
        path = self._path(source,cross_search)
        try:
            entry = json.loads(path.read_bytes())
            hits = entry['hits']
            if isinstance(hits,list) and entry['sha256'] == self._digest([path.stem,hits]):
                return hits
        except (OSError,ValueError,KeyError,TypeError):
            pass
        return None

    def put(self, source, cross_search, hits):
        path = self._path(source,cross_search)
        try:
            atomic_json(path,dict(hits=hits,sha256=self._digest([path.stem,hits])))
        except OSError:
            pass
