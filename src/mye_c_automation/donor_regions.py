"""Repair a confirmed mark on a composite from complementary, aligned product photos."""
from functools import lru_cache

import cv2
import numpy as np

from .aligned_logo_repair import AlignedLogoRepair, _features


class DonorRegionRepair:
    def __init__(self, references):
        self.references = references
        self.features = lru_cache(maxsize=32)(self._features)
        self.registration = lru_cache(maxsize=256)(self._register)

    def _features(self, digest):
        path, excluded = self.references[digest]
        return _features(AlignedLogoRepair._read_original(path, digest), excluded)

    def _register(self, source_sha, donor_sha):
        target_points, target_desc = self.features(source_sha)
        donor_points, donor_desc = self.features(donor_sha)
        if donor_desc is None or target_desc is None or len(target_desc) < 2:
            return None
        matches = cv2.BFMatcher().knnMatch(donor_desc, target_desc, k=2)
        good = [a for a,b in matches if a.distance < .74*b.distance]
        if len(good) < 18:
            return None
        original = donor_points[[m.queryIdx for m in good]]
        aligned = target_points[[m.trainIdx for m in good]]
        matrix, kept = cv2.estimateAffinePartial2D(original, aligned, method=cv2.RANSAC,
                                                     ransacReprojThreshold=1.7, maxIters=3000)
        if matrix is None or kept.sum() < 18 or kept.mean() < .68:
            return None
        scale = np.linalg.norm(matrix[:,0])
        if not .25 <= scale <= 3 or abs(matrix[1,0]) > .08*scale:
            return None
        inliers = kept.ravel().astype(bool)
        predicted = original[inliers] @ matrix[:,:2].T + matrix[:,2]
        error = np.median(np.linalg.norm(predicted-aligned[inliers], axis=1))
        if error > .72:
            return None
        return matrix, aligned[inliers], float(error)

    def propose(self, original_rgb, source_sha, mark):
        height,width = original_rgb.shape[:2]
        x,y,r,b = AlignedLogoRepair._box(mark['bbox'],width,height)
        if source_sha not in self.references or min(b-y,r-x)<16:
            raise ValueError('COMPOSITE_REFERENCE_UNPROVEN')
        # The padding supports neighbourhood tests; writes remain inside the approved box.
        left,top,right,bottom = max(0,x-12),max(0,y-12),min(width,r+12),min(height,b+12)
        rgb = original_rgb[top:bottom,left:right]
        inside = np.zeros(rgb.shape[:2],bool)
        inside[y-top:b-top,x-left:r-left]=True
        subject = rgb.min(axis=2)<170
        best = np.full(inside.shape, np.inf, np.float32)
        gray = cv2.cvtColor(rgb,cv2.COLOR_RGB2GRAY).astype(np.float32)
        smooth = lambda values:cv2.blur(values,(13,13))
        mean = smooth(gray)
        variance = np.maximum(0,smooth(gray*gray)-mean*mean)
        owner = np.full(inside.shape, -1, np.int32)
        donor_white = np.zeros(inside.shape,bool)
        candidate = rgb.copy()
        evidence = []
        independent = []
        for donor_sha,(path,excluded) in self.references.items():
            if donor_sha == source_sha:
                continue
            fit = self.registration(source_sha,donor_sha)
            if fit is None:
                continue
            matrix,points,err = fit
            near = ((points[:,0]>=x-55)&(points[:,0]<=r+55)&
                    (points[:,1]>=y-55)&(points[:,1]<=b+55))
            if near.sum()<4:
                continue
            donor = AlignedLogoRepair._read_original(path,donor_sha)
            valid = np.full(donor.shape[:2],255,np.uint8)
            for l,t,u,v in excluded:
                valid[t:v,l:u]=0
            local = matrix.copy()
            local[:,2]-=(left,top)
            size=(right-left,bottom-top)
            valid=cv2.warpAffine(valid,local,size,flags=cv2.INTER_NEAREST)>0
            scale=np.linalg.norm(matrix[:,0])
            if scale<.8:
                donor=cv2.GaussianBlur(donor,(0,0),.45/scale)
            aligned=cv2.warpAffine(donor,local,size,flags=cv2.INTER_LINEAR)
            delta=np.abs(rgb.astype(np.int16)-aligned.astype(np.int16)).max(axis=2)
            cost=cv2.blur(np.minimum(delta,64).astype(np.float32),(11,11))
            agreement=cv2.blur((valid&(delta<=22)).astype(np.float32),(13,13))
            gray_donor=cv2.cvtColor(aligned,cv2.COLOR_RGB2GRAY).astype(np.float32)
            mean_donor=smooth(gray_donor)
            covariance=smooth(gray*gray_donor)-mean*mean_donor
            denominator=np.sqrt(variance*np.maximum(0,smooth(gray_donor*gray_donor)-mean_donor*mean_donor))
            # Semi-transparent lettering can shift every pixel in a neighbourhood
            # while leaving the underlying, registered material texture visible.
            texture=(denominator>160)&(covariance>.92*denominator)&(cost<37)&(agreement>.18)
            supported=valid & (((cost<23) & (agreement>.52)) | texture)
            # A thin overlay crossing a verified donor patch can break the
            # colour agreement along its strokes. Only bridge bounded gaps
            # within this particular registration and its verified clean area.
            bridged=cv2.morphologyEx(supported.astype(np.uint8),cv2.MORPH_CLOSE,
                                      cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(15,15)))>0
            supported |= valid & bridged & (cost<46) & (smooth(supported.astype(np.float32))>.18)
            support=supported & inside & subject
            if support.sum()<48 or (supported & ~inside & subject).sum()<32:
                continue
            if all((support & ~other).sum()>32 and (other & ~support).sum()>32 for other in independent):
                independent.append(support)
            sample_index=len(evidence)
            evidence.append(dict(sha256=donor_sha,inliers=len(points),nearby=int(near.sum()),
                                 reprojection_error_px=round(err,3),
                                 affine=matrix.tolist()))
            take=supported & (cost<best) & (delta<=92)
            residual = np.clip(rgb.astype(np.int16)-aligned.astype(np.int16),-20,20)
            correction=cv2.GaussianBlur(cv2.medianBlur((residual+20).astype(np.uint8),5).astype(np.float32)-20,(0,0),3)
            pixels=np.clip(aligned.astype(np.float32)+correction,0,255).round().astype(np.uint8)
            candidate[take]=pixels[take]
            owner[take]=sample_index
            donor_white[take]=(aligned.min(axis=2)>=246)[take]
            best[take]=cost[take]
        if len(independent)<2:
            raise ValueError('COMPLEMENTARY_SAME_VIEW_REFERENCES_REQUIRED')
        # Thin neutral strokes may traverse the white space *between* verified
        # objects. Require a white neighbourhood connected beyond the approved box.
        light=rgb.min(axis=2)
        white=(light>=248).astype(np.uint8)
        # A logo contour encloses white islands. Bridge only thin strokes
        # before checking connectivity to white pixels outside the mark.
        connected=cv2.morphologyEx(white,cv2.MORPH_CLOSE,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(9,9)))
        _,labels=cv2.connectedComponents(connected)
        exterior=np.unique(labels[(~inside)&(white>0)&(labels>0)])
        field=np.isin(labels,exterior)&(white>0)
        close_to_field=cv2.dilate(field.astype(np.uint8),np.ones((9,9),np.uint8))>0
        pale=(light>=154)&(np.ptp(rgb,axis=2)<16)
        thin=(cv2.blur(field.astype(np.float32),(13,13))>.33) | (connected>0)
        white_ink=inside & pale & (light<253) & thin & close_to_field
        # Tiny JPEG flecks or the antialiased rim of a product are insufficient
        # evidence for changing an otherwise clean composite.
        visible=white_ink & (owner<0) & (light<238)
        components=cv2.connectedComponentsWithStats(visible.astype(np.uint8))[2][1:]
        if not any(area>=max(22,.0015*(r-x)*(b-y)) and max(w,h)>=max(10,.09*min(r-x,b-y))
                   for _,_,w,h,area in components):
            raise ValueError('ISOLATED_OVERLAY_STROKES_UNPROVEN')
        # Mixed silhouette pixels can lack a clean donor because each photo has
        # its own backdrop. Keep these pixels unchanged. A continuous interior
        # without independent same-view support cannot be reconstructed.
        unsupported=(subject&inside)&(owner<0)
        interior=cv2.erode(unsupported.astype(np.uint8),np.ones((7,7),np.uint8))>0
        if interior.sum()>max(24,.018*(subject&inside).sum()):
            raise ValueError('COMPOSITE_SUBJECT_COVERAGE_UNPROVEN')
        uncovered=owner<0
        background=white_ink & (uncovered|donor_white)
        candidate[background]=255
        # Preserve hard object boundaries when a varying photographic background
        # would otherwise be copied onto the composite's white silhouette.
        boundary=cv2.morphologyEx(subject.astype(np.uint8),cv2.MORPH_GRADIENT,np.ones((3,3),np.uint8))>0
        delta=np.abs(candidate.astype(np.int16)-rgb.astype(np.int16)).max(axis=2)
        candidate[boundary&(delta>35)]=rgb[boundary&(delta>35)]
        changed=inside & (np.abs(candidate.astype(np.int16)-rgb.astype(np.int16)).max(axis=2)>2)
        if changed.sum()<32:
            raise ValueError('COMPOSITE_NO_SUPPORTED_DIFFERENCE')
        result=original_rgb.copy()
        result[top:bottom,left:right][changed]=candidate[changed]
        mask=np.zeros((height,width),np.uint8)
        mask[top:bottom,left:right][changed]=255
        donors=[]
        for index,row in enumerate(evidence):
            n=int(np.count_nonzero(changed & (owner==index)))
            if n:
                donors.append(dict(row,changed_pixels=n))
        return mask,result,dict(method='COMPLEMENTARY_SAME_VIEW_REGIONS',donors=donors,
                                white_pixels=int((changed&background).sum()))
