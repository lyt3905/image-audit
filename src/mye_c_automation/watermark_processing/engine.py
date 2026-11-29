"""Local, bounded inpainting only. No model client, job, network or product I/O."""
import cv2
import numpy as np
import hashlib
import json
import base64
from pathlib import Path


def _smooth_background(original,mask):
    """Return a local RGB plane only when the unmasked neighborhood supports it."""
    ys,xs = np.where(mask==0)
    if len(xs)<48 or len(xs)<.40*mask.size:
        return None
    height,width = mask.shape
    stride = max(1,len(xs)//4096)
    ys,xs = ys[::stride],xs[::stride]
    design = np.column_stack((np.ones(len(xs)),xs/width,ys/height))
    samples = original[ys,xs].astype(float)
    coefficients,_,rank,_ = np.linalg.lstsq(design,samples,rcond=None)
    if rank!=3 or np.percentile(np.abs(design@coefficients-samples).max(axis=1),95)>7:
        return None
    ys,xs = np.where(mask>0)
    target = np.column_stack((np.ones(len(xs)),xs/width,ys/height))
    candidate = original.copy()
    candidate[ys,xs] = np.clip(np.rint(target@coefficients),0,255).astype(np.uint8)
    return candidate


def _local_inpaint(original,mask,chosen,policy,lama,cache_dir):
    backend=(getattr(lama,'model_sha256',None) if chosen=='LAMA_INPAINT' else cv2.__version__)
    cache=None;key=None
    if cache_dir is not None and backend:
        from mye_c_automation.ai_judge.cache import ResultCache
        implementation=hashlib.sha256(b''.join(p.read_bytes() for p in sorted(Path(__file__).parent.glob('*.py')))+
            (Path(__file__).parents[1]/'image_repairs_v2.py').read_bytes()).hexdigest()
        binding=dict(source=hashlib.sha256(original.tobytes()).hexdigest(),mask=hashlib.sha256(mask.tobytes()).hexdigest(),
            shape=original.shape,algorithm=chosen,policy=policy,backend=backend,implementation=implementation)
        key=hashlib.sha256(json.dumps(binding,sort_keys=True).encode()).hexdigest();cache=ResultCache(cache_dir)
        try:
            saved=cache.get(key);raw=base64.b64decode(saved['pixels'],validate=True)
            if len(raw)!=original.size or hashlib.sha256(raw).hexdigest()!=saved['sha256']:raise ValueError('REPAIR_CACHE_CHANGED')
            return np.frombuffer(raw,dtype=np.uint8).reshape(original.shape).copy(),True,key
        except (ValueError,TypeError,KeyError,OSError):pass
    if chosen=='LAMA_INPAINT':
        if lama is None:raise RuntimeError('LAMA_UNAVAILABLE')
        candidate=lama(original.copy(),mask.copy())
    else:candidate=cv2.inpaint(original,mask,policy['radius'],cv2.INPAINT_TELEA if chosen=='OPENCV_TELEA' else cv2.INPAINT_NS)
    if not isinstance(candidate,np.ndarray) or candidate.shape!=original.shape or candidate.dtype!=np.uint8:raise ValueError('INVALID_INPAINT_OUTPUT')
    if cache is not None:
        raw=candidate.tobytes();cache.put(key,dict(pixels=base64.b64encode(raw).decode(),sha256=hashlib.sha256(raw).hexdigest()),lambda _:None)
    return candidate,False,key


class RepairRouter:
    def select(self,parsed,region,policy,algorithm=None,*,prefer_lama=False):
        mask=region['mask'];x0,y0,x1,y1=region['roi'];count=np.count_nonzero(mask)
        mask_area=float(count/mask.size);roi_area=(x1-x0)*(y1-y0)/mask.size
        translucent=any(m.get('opacity',1)<1 for m in region['marks'])
        overlap=any(m.get('subject_overlap') is True for m in region['marks'])
        background=parsed.request.get('background_complexity')
        simple=(not translucent and not overlap and mask_area<=policy['opencv_max_mask_area']
                and roi_area<=policy['opencv_max_roi_area'])
        if simple and background=='UNKNOWN' and algorithm in {'OPENCV_TELEA','OPENCV_NS'}:
            local_mask=mask[y0:y1,x0:x1].astype(np.uint8)
            ring=(cv2.dilate(local_mask,np.ones((7,7),np.uint8))>0) & (local_mask==0)
            samples=parsed.pixels[y0:y1,x0:x1][ring]
            if len(samples)>=32:
                low,high=np.percentile(samples,[5,95],axis=0)
                if np.all(high-low<=12):
                    background='SMOOTH'
        simple=simple and background=='SMOOTH'
        chosen='OPENCV_TELEA' if simple and not prefer_lama else 'LAMA_INPAINT'
        reason='SMALL_SIMPLE_BACKGROUND' if simple else 'COMPLEX_LARGE_TRANSLUCENT_OR_SUBJECT'
        if prefer_lama:
            reason='CONFIGURED_LAMA_PREFERRED'
        if algorithm is not None:
            if algorithm not in {'OPENCV_TELEA','OPENCV_NS','LAMA_INPAINT'}:raise ValueError('UNKNOWN_INPAINT_ALGORITHM')
            if not simple and algorithm!='LAMA_INPAINT':raise ValueError('UNSUITABLE_ALGORITHM')
            chosen=algorithm;reason='EXPLICIT_BOUNDED_WORKFLOW_ALTERNATE'
        return chosen,dict(reason=reason,mask_area=mask_area,roi_area=roi_area,mask_density=float(count/max(1,(x1-x0)*(y1-y0))),
            translucent=translucent,subject_overlap=overlap)


class InpaintingEngine:
    def __init__(self):self.records=[];self.expected_instances={}

    def run(self,parsed,regions,policy,*,lama=None,algorithm=None,cache_dir=None):
        output=parsed.pixels.copy();records=self.records;router=RepairRouter()
        union=np.maximum.reduce([r['mask'] for r in regions])
        summed=np.zeros_like(output,dtype=np.float32);weights=np.zeros(union.shape,np.float32)
        for r in regions:
            for instance in r['instance_ids']:self.expected_instances[instance]=self.expected_instances.get(instance,0)+1
        for region in regions:
            x0,y0,x1,y1=region['roi'];original=parsed.pixels[y0:y1,x0:x1].copy();mask=region['mask'][y0:y1,x0:x1].copy()
            core_count=int(np.count_nonzero(mask))
            if region.get('tiled'):mask=union[y0:y1,x0:x1].copy()
            background_trial = (algorithm is None and region.get('edge_recovered') and not region.get('tiled')
                and core_count <= policy['opencv_max_mask_area']*union.size
                and mask.size <= policy['opencv_max_roi_area']*union.size
                and all(mark.get('subject_overlap') is not True and mark.get('opacity',1)>=1
                        for mark in region['marks']))
            plane = _smooth_background(original,mask) if background_trial else None
            if plane is None:
                chosen,route=router.select(parsed,region,policy,algorithm,prefer_lama=lama is not None)
            else:
                chosen,route='LOCAL_BACKGROUND_PLANE',dict(reason='VERIFIED_LOCAL_SMOOTH_BACKGROUND',
                    mask_area=core_count/union.size,roi_area=mask.size/union.size)
            # Every batch starts from original context. Backend changes outside
            # its local mask are discarded, including all future instances.
            record=dict(region_id=region['region_id'],group_id=region['group_id'],instance_ids=region['instance_ids'],
                roi=region['roi'],algorithm=chosen,routing_reason=route,mask_pixels=core_count,
                context_mask_pixels=int(np.count_nonzero(mask)),tiled=bool(region.get('tiled')),
                parameters=dict(radius=policy['radius'],context_pixels=policy['context_pixels']),
                model_version=(getattr(lama,'model_sha256',None) or 'INJECTED_BACKEND') if chosen=='LAMA_INPAINT' else cv2.__version__,status='RUNNING')
            records.append(record)
            try:
                candidate,hit,key=(_local_inpaint(original,mask,chosen,policy,lama,cache_dir)
                                   if plane is None else (plane,False,None))
                hh,ww=mask.shape;yy,xx=np.indices(mask.shape)
                feather=np.minimum(np.minimum(xx+1,ww-xx),np.minimum(yy+1,hh-yy)).astype(np.float32)
                feather=np.minimum(feather/max(1,policy['tile_overlap_pixels']),1) if region.get('tiled') else np.ones(mask.shape,np.float32)
                feather[mask==0]=0
                summed[y0:y1,x0:x1]+=candidate.astype(np.float32)*feather[:,:,None]
                weights[y0:y1,x0:x1]+=feather
                record.update(status='PROCESSED',cache_hit=hit,cache_key=key)
                if chosen=='LAMA_INPAINT':record['model_version']=getattr(lama,'model_sha256',None) or 'INJECTED_BACKEND'
            except (ValueError,OSError,RuntimeError,ImportError,TypeError,cv2.error) as exc:
                record.update(status='FAILED',failure_reason=str(exc),error_type=type(exc).__name__);raise
        if np.any((union>0)&(weights==0)):raise ValueError('ROI_MASK_UNCOVERED')
        selected=weights>0
        output[selected]=np.clip(np.rint(summed[selected]/weights[selected,None]),0,255).astype(np.uint8)
        return output,records
