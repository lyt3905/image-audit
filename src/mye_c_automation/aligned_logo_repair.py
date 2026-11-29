"""Remove approved logos using verified white background or an aligned original."""
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .shop_template import strong_channels


def compare_regions(source, candidate, marks, *, magnify=False):
    with Image.open(source) as image:
        before = image.convert('RGB')
    with Image.open(candidate) as image:
        after = image.convert('RGB')
    width, height = before.size
    rows = []
    for mark in marks:
        left, top, right, bottom = AlignedLogoRepair._box(mark['bbox'], width, height)
        padding = max(24, round(.25 * max(right-left, bottom-top)))
        box = (max(0, left-padding), max(0, top-padding),
               min(width, right+padding), min(height, bottom+padding))
        pair = [photo.crop(box) for photo in (before, after)]
        for index, photo in enumerate(pair):
            if magnify:
                photo = photo.resize((photo.width*3,photo.height*3),Image.Resampling.NEAREST)
            photo.thumbnail((480, max(240, 1000 // len(marks))), Image.Resampling.LANCZOS)
            pair[index] = photo
        rows.append(pair)
    sheet = Image.new('RGB', (2*max(row[0].width for row in rows)+12,
                              sum(row[0].height+12 for row in rows)-12), '#d1d5db')
    y = 0
    for left, right in rows:
        sheet.paste(left, (0, y))
        sheet.paste(right, (sheet.width//2+6, y))
        y += left.height+12
    return sheet


def consensus_mask(tiles):
    if len(tiles) < 6:
        return None
    pixels = np.stack(tiles)
    # The 80% agreement excludes product pixels that vary behind the overlay.
    agreement = np.count_nonzero(pixels.min(axis=3) < 239, axis=0) >= .8 * len(tiles)
    median = np.median(pixels, axis=0).astype(np.uint8)
    channels = strong_channels(median)
    colours = np.bincount(channels[agreement & (channels >= 0)], minlength=3)
    if (np.count_nonzero(colours >= 24) < 2 or
            not .025 <= agreement.mean() <= .70 or (median.min(axis=2) >= 245).mean() < .25):
        return None
    return agreement.astype(np.uint8) * 255


def white_background(rgb, mask):
    """Require a neutral, near-white ring with no substantial dark pixels."""
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (29, 29))
    samples = rgb[(cv2.dilate(mask, kernel) > 0) & (mask == 0)]
    if not samples.size:
        return None
    low = samples.min(axis=1)
    neutral = (low >= 242) & (samples.max(axis=1) - low <= 12)
    if not np.any(low < 220) and neutral.mean() >= .995:
        return np.median(samples, axis=0).round().astype(np.uint8)
    return None


def residual_line(source, candidate, repaired, references, protected, *, diagnostics=None):
    """Remove a repeated one-pixel halo only through verified gaps in the print."""
    selected = np.zeros(repaired.shape, dtype=bool)
    log = diagnostics if diagnostics is not None else {}
    log.update(aligned_reference_count=len(references), background_candidates=0,
               protected_or_near_print=0, reference_confirmed=0)
    if len(references) < 3:
        log['reason']='INSUFFICIENT_ALIGNED_REFERENCES'
        return selected, candidate
    height, width = repaired.shape
    if width < 5:
        log['reason']='REGION_TOO_NARROW'
        return selected, candidate
    repaired = repaired.astype(bool) & np.any(source != candidate, axis=2)
    native = source.astype(np.int16)
    pixels = candidate.astype(np.int16)
    cleaned = candidate.copy()
    for y in range(3, height-5):
        repaired_above = repaired[y-3:y].any(axis=0)
        if not repaired_above.any():
            continue
        prior, following = pixels[y-2], pixels[y+1]
        background = (prior+following)/2
        # Nearby lettering and edges get a two-pixel horizontal safety margin.
        visible_print = (native[y-3:y+5].mean(axis=2) >= 82).any(axis=0)
        supported = repaired_above & ~repaired[y]
        supported &= (prior.max(axis=1) <= 53) & (following.max(axis=1) <= 63)
        supported &= np.abs(prior-following).max(axis=1) <= 30
        for row in (prior,following):
            neighborhood = np.lib.stride_tricks.sliding_window_view(row,5,axis=0)
            flat = np.ptp(neighborhood,axis=2).max(axis=1) <= 24
            supported &= np.pad(flat,(2,2),constant_values=False)
        supported &= np.all(source[y] == candidate[y], axis=1)
        supported &= (pixels[y]-background).mean(axis=1) >= 15
        supported &= pixels[y].max(axis=1) <= 105
        blocked = protected[y] | cv2.dilate(visible_print.astype(np.uint8)[None, :],
                                             np.ones((1,5),np.uint8))[0].astype(bool)
        log['background_candidates'] += int(supported.sum())
        log['protected_or_near_print'] += int((supported & blocked).sum())
        supported &= ~blocked
        if not supported.any():
            continue
        votes = np.zeros(repaired.shape[1], dtype=np.uint8)
        for reference in references:
            edge = reference[y]
            votes += ((reference[y-1].max(axis=1) <= 35)
                      & (edge.min(axis=1) >= 100) & (edge.max(axis=1) <= 230)
                      & (edge.max(axis=1)-edge.min(axis=1) <= 30)
                      & (reference[y+1:y+3].min(axis=(0,2)) >= 238))
        # A short slanted corner can resemble a line at one scan row.
        # Require a longer horizontal run in the reference, before masking out print.
        shared_line = cv2.morphologyEx((votes>=3).astype(np.uint8)[None,:],cv2.MORPH_OPEN,
                                       np.ones((1,17),np.uint8),borderType=cv2.BORDER_CONSTANT,
                                       borderValue=0)[0].astype(bool)
        supported &= shared_line & (votes >= 3)
        log['reference_confirmed'] += int(supported.sum())
        selected[y] = cv2.morphologyEx(supported.astype(np.uint8)[None,:], cv2.MORPH_OPEN,
                                        np.ones((1,3),np.uint8), borderType=cv2.BORDER_CONSTANT,
                                        borderValue=0)[0].astype(bool)
        cleaned[y,selected[y]] = np.round(background[selected[y]]).astype(np.uint8)
    log['reason'] = ('VERIFIED_RESIDUAL_LINE' if selected.any() else
                     'NO_SAFE_CONTIGUOUS_PIXELS' if log['reference_confirmed'] else
                     'NO_REFERENCE_AGREEMENT' if log['background_candidates'] > log['protected_or_near_print'] else
                     'TOUCHES_PROTECTED_PRINT' if log['background_candidates'] else 'NO_ELIGIBLE_RESIDUAL_LINE')
    return selected, cleaned


def _features(rgb, excluded):
    available = np.full(rgb.shape[:2], 255, np.uint8)
    for left, top, right, bottom in excluded:
        available[top:bottom, left:right] = 0
    detector = cv2.SIFT_create(nfeatures=1800)
    points, descriptors = detector.detectAndCompute(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), available)
    return np.asarray([point.pt for point in points], dtype=np.float32), descriptors


def _same_view_patch(target, mask, target_features, reference, reference_features, excluded):
    target_points, target_descriptors = target_features
    source_points, source_descriptors = reference_features
    if target_descriptors is None or source_descriptors is None or len(source_descriptors) < 2:
        return None
    neighbors = cv2.BFMatcher().knnMatch(target_descriptors, source_descriptors, k=2)
    pairs = [best for best, other in neighbors if best.distance < .72 * other.distance]
    if len(pairs) < 14:
        return None
    source = source_points[[pair.trainIdx for pair in pairs]]
    destination = target_points[[pair.queryIdx for pair in pairs]]
    matrix, inliers = cv2.estimateAffinePartial2D(source, destination, method=cv2.RANSAC,
                                                  ransacReprojThreshold=1.5)
    if matrix is None or float(inliers.mean()) < .70 or int(inliers.sum()) < 14:
        return None
    scale = np.hypot(matrix[0, 0], matrix[1, 0])
    if not .5 <= scale <= 2 or abs(matrix[1, 0]) > .035 * scale:
        return None
    x, y, w, h = cv2.boundingRect(mask)
    aligned_points = destination[inliers.ravel().astype(bool)]
    nearby = ((x-55 <= aligned_points[:, 0]) & (aligned_points[:, 0] <= x+w+55) &
              (y-55 <= aligned_points[:, 1]) & (aligned_points[:, 1] <= y+h+55))
    if nearby.sum() < 4:
        return None
    height, width = mask.shape
    clean = np.full(reference.shape[:2], 255, np.uint8)
    for left, top, right, bottom in excluded:
        clean[top:bottom, left:right] = 0
    valid = cv2.warpAffine(clean, matrix, (width, height), flags=cv2.INTER_NEAREST) > 0
    area = mask > 0
    if not valid[area].all():
        return None
    aligned = cv2.warpAffine(reference, matrix, (width, height), flags=cv2.INTER_LINEAR)
    rim = (cv2.dilate(mask, np.ones((31, 31), np.uint8)) > 0) & ~area
    subject = rim & (target.min(axis=2) < 210)
    if subject.sum() < 80 or not valid[subject].all():
        return None
    delta = np.abs(target[subject].astype(np.int16) - aligned[subject]).max(axis=1)
    if np.quantile(delta, .90) > 24:
        return None
    if np.mean(aligned[area].min(axis=1) < 210) < .01:
        return None
    return aligned


def subject_contacts(rgb, mask, marks):
    """Flag continuous dark structure touching the repair mask in the source."""
    height, width = mask.shape
    contacts = []
    # The mask extends five pixels past the observed logo. Inspect its outside edge.
    for mark in marks:
        left, top, right, bottom = AlignedLogoRepair._box(mark['bbox'], width, height)
        region = np.s_[max(0, top-10):min(height, bottom+10),
                       max(0, left-10):min(width, right+10)]
        patch = (mask[region] > 0).astype(np.uint8)
        band = (cv2.dilate(patch, np.ones((9, 9), np.uint8)) > 0) & (patch == 0)
        dark = band & (rgb[region].min(axis=2) < 96)
        _, _, stats, _ = cv2.connectedComponentsWithStats(dark.astype(np.uint8))
        if np.any(stats[1:, cv2.CC_STAT_AREA] >= max(24, .05 * min(height, width))):
            contacts.append(mark['watermark_id'])
    return contacts


class AlignedLogoRepair:
    method = 'ALIGNED_LOGO'

    def __init__(self, inventory, entries, options):
        self.options = options
        self.groups = defaultdict(dict)
        self.references = {}
        self.protected = {}
        if options.get('rights') != 'OWNED_OR_LICENSED':
            return
        for digest, entry in entries.items():
            if digest not in inventory['contents']:
                continue
            content = inventory['contents'][digest]
            self.protected[digest] = entry.get('protected_matches') or []
            scan = entry.get('overlay_scan') or {}
            if scan.get('status') == 'NONE' or scan.get('status') == 'PRESENT' and scan.get('regions'):
                regions = [r['bbox'] for r in scan.get('regions', [])]
                regions.extend(hit['bbox'] for hit in entry.get('approved_matches', []))
                height, width = content['height'], content['width']
                boxes = []
                for bbox in regions:
                    left, top, right, bottom = self._box(bbox, width, height)
                    boxes.append((max(0, left-12), max(0, top-12), min(width, right+12), min(height, bottom+12)))
                self.references[digest] = (content['file'], boxes)
            if entry.get('overlay_review_reason'):
                continue
            for hit in entry.get('approved_matches', []):
                if hit.get('content_type') != 'TEXT_AND_GRAPHIC' or not (hit.get('reference') or {}).get('path'):
                    continue
                if hit['reference'].get('manual_strokes'):
                    continue
                box = self._box(hit['bbox'], content['width'], content['height'])
                self.groups[hit['style']].setdefault(digest, []).append((content['file'], box))
        self._tiles = lru_cache(maxsize=8)(self._tiles)
        self.consensus = lru_cache(maxsize=24)(self._consensus)
        self.reference_features = lru_cache(maxsize=32)(self._reference_features)

    @staticmethod
    def _box(bbox, width, height):
        return tuple(round(value * length) for value, length in zip(bbox, (width, height) * 2))

    def _tiles(self, style, width, height):
        compatible = []
        for digest, occurrences in self.groups[style].items():
            closest = [(path, box) for path, box in occurrences
                       if abs(box[2] - box[0] - width) <= 2 and abs(box[3] - box[1] - height) <= 2]
            if len(closest) == 1:
                compatible.append((digest, *closest[0]))
        tiles = []
        for digest, path, (left, top, right, bottom) in sorted(compatible)[:32]:
            content = Path(path).read_bytes()
            if sha256(content).hexdigest() != digest:
                raise ValueError('ALIGNED_LOGO_SOURCE_CHANGED')
            with Image.open(BytesIO(content)) as photo:
                tile = np.array(photo.convert('RGB').crop((left, top, right, bottom)))
            tiles.append((digest, cv2.resize(tile, (width, height))))
        return tiles

    def _consensus(self, style, width, height):
        return consensus_mask([tile for _, tile in self._tiles(style,width,height)])

    def refine_residual(self, rgb, candidate, mask, mark, source_sha256, preserve_regions=(), *, diagnostics=None):
        height, width = mask.shape
        left, top, right, bottom = self._box(mark['bbox'], width, height)
        crop = np.s_[top:bottom,left:right]
        log = diagnostics if diagnostics is not None else {}
        delta = np.any(rgb[crop] != candidate[crop], axis=2)
        log['base_changed_pixels'] = int(delta.sum())
        if not delta.any() or not np.any(candidate[crop][delta].max(axis=1) <= 63):
            log['reason']='NO_DARK_REPAIRED_BACKGROUND'
            return mask, candidate, 0
        style = mark['watermark_id'].removeprefix('LIBRARY_GS_').rsplit('_',1)[0]
        tiles = [tile for digest,tile in self._tiles(style,right-left,bottom-top) if digest!=source_sha256]
        protected = np.zeros(delta.shape, dtype=np.uint8)
        from .ai_judge.image_action_decision import region
        for item in [*self.protected.get(source_sha256, []), *preserve_regions]:
            points = np.array([(round(x*width)-left,round(y*height)-top) for x,y in region(item)],dtype=np.int32)
            cv2.fillPoly(protected,[points],255)
        added, patch = residual_line(rgb[crop],candidate[crop],mask[crop],tiles,protected>0,diagnostics=log)
        count = int(added.sum())
        if not count or np.count_nonzero(mask)+count > self.options.get('max_mask_area',.25)*mask.size:
            if count:
                log['reason']='MASK_AREA'
            return mask, candidate, 0
        result = candidate.copy()
        combined = mask.copy()
        result[crop][added] = patch[added]
        combined[crop][added] = 255
        return combined, result, count

    def supports(self, mark):
        reference = mark.get('reference') or {}
        return (self.options.get('rights') == 'OWNED_OR_LICENSED'
                and mark.get('content_type') == 'TEXT_AND_GRAPHIC' and reference.get('path')
                and not reference.get('manual_strokes'))

    @staticmethod
    def _read_original(path, digest):
        content = Path(path).read_bytes()
        if sha256(content).hexdigest() != digest:
            raise ValueError('ALIGNED_LOGO_SOURCE_CHANGED')
        with Image.open(BytesIO(content)) as photo:
            return np.asarray(photo.convert('RGB'))

    def _reference_features(self, digest):
        path, boxes = self.references[digest]
        return _features(self._read_original(path, digest), boxes)

    def _find_reference(self, rgb, mask, source_sha256):
        if source_sha256 not in self.references:
            return None, None
        target_features = self.reference_features(source_sha256)
        for digest, (path, boxes) in sorted(self.references.items()):
            if digest == source_sha256:
                continue
            reference = self._read_original(path, digest)
            patch = _same_view_patch(rgb, mask, target_features, reference, self.reference_features(digest), boxes)
            if patch is not None:
                return patch, digest
        return None, None

    def propose(self, rgb, mark, source_sha256=None):
        style = mark['watermark_id'].removeprefix('LIBRARY_GS_').rsplit('_', 1)[0]
        if style not in self.groups:
            raise ValueError('ALIGNED_LOGO_MASK_UNPROVEN')
        height, width = rgb.shape[:2]
        left, top, right, bottom = self._box(mark['bbox'], width, height)
        ink = self.consensus(style, right-left, bottom-top)
        if ink is None:
            raise ValueError('ALIGNED_LOGO_MASK_UNPROVEN')
        mask = np.zeros((height, width), np.uint8)
        mask[top:bottom, left:right] = ink
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
        mask = cv2.dilate(mask, kernel)
        maximum_pixels = self.options.get('max_mask_area', .25) * mask.size
        if np.count_nonzero(mask) > maximum_pixels:
            raise ValueError('MASK_AREA')
        result = rgb.copy()
        background = white_background(rgb, mask)
        if background is not None:
            hull = cv2.convexHull(cv2.findNonZero(mask))
            expanded = cv2.fillConvexPoly(mask.copy(), hull, 255)
            added = (expanded > 0) & (mask == 0)
            # Cover pale compression halos only within the proven white area.
            if (np.count_nonzero(expanded) <= maximum_pixels and np.all(rgb[added] >= 220)
                    and white_background(rgb, expanded) is not None):
                mask = expanded
            result[mask > 0] = background
            return mask, result, None
        patch, reference_sha256 = self._find_reference(rgb, mask, source_sha256)
        if patch is None:
            raise ValueError('CLEAN_SAME_VIEW_REQUIRED')
        result[mask > 0] = patch[mask > 0]
        return mask, result, reference_sha256
